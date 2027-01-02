#!/usr/bin/env python3
"""
Local web GUI for both converters (pure Python 3 standard library; macOS, Windows, Linux).

Usage:
  python3 opub_gui.py                 # opens the page in your browser; Ctrl+C stops it
  python3 opub_gui.py -o output/ --port 8000 --no-browser

The page is served to this computer only (127.0.0.1). You pick one engine, and books go through a queue strictly one at
a time, so memory use stays low on any computer. Each book is converted in its own process by the same command-line tools
you can run yourself (epub2opub.py and bin/opub.mjs), so a crash or Stop never affects another book. When this server
ends for any reason, gui/guard.py ends whatever engine is still running.
"""
import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import webbrowser
import zipfile
import zlib
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt

REPO_ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(REPO_ROOT), str(REPO_ROOT / 'tools')]

import batch_compare  # noqa: E402
import opub_inspect  # noqa: E402
from batch_compare import spans_of, u32  # noqa: E402
from native_opub.epub_reader import EpubBook  # noqa: E402
from native_opub.fb import Table  # noqa: E402

PAGE = REPO_ROOT / 'gui' / 'index.html'
SETTINGS = REPO_ROOT / 'gui' / 'settings.json'  # remembers the output folder and theme (gitignored)
THEMES = ('epaper', 'modern', 'win95', 'macos', 'catppuccin', 'gruvbox', 'dracula', 'terminal')  # style sheets in gui/index.html
DARK_ONLY_THEMES = frozenset(('dracula', 'terminal'))  # themes with no light mode; the dark toggle stays hidden for these
GUARD = REPO_ROOT / 'gui' / 'guard.py'  # ends an engine and its children if this server disappears
WORK_PREFIX, IN_USE = 'opub-gui-', 'in-use'  # our temporary folders, and the file each GUI keeps locked in its own
SUFFIX = {'native': '-native', 'official': ''}  # same names as the README's side-by-side convention
MIN_NODE = 22
ENGINE_SOURCE = 'https://www.booxtiles.com'
ENGINE_BYTES = 68_400_000  # approximate, only for the progress bar
MAX_PREVIEW_BLOCKS = 400
MAX_PREVIEW_RUNS = 2000

# Asks the official converter's own modules whether they can run, so the rules live in one place.
PROBE_JS = """
import { findChrome } from './src/chrome.mjs';
import { verifyEngineCache } from './src/engine-fetch.mjs';
let chrome = true;
try { findChrome(); } catch { chrome = false; }
const engine = await verifyEngineCache(process.argv[1]);
console.log(JSON.stringify({ chrome, engine: engine.ok }));
"""

PICKER_TITLE = 'Choose where to save .opub files'
TK_PICKER = """
import sys, tkinter
from tkinter import filedialog
root = tkinter.Tk()
root.withdraw()
root.attributes('-topmost', True)
print(filedialog.askdirectory(parent=root, initialdir=sys.argv[1], title=sys.argv[2], mustexist=True) or '')
"""


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------- reading finished .opub files


@lru_cache(maxsize=4)
def _read(path, _mtime):
    return Path(path).read_bytes()


def read_opub(path):
    return _read(str(path), path.stat().st_mtime_ns)


@lru_cache(maxsize=64)
def _describe(path, _mtime, strict):
    p = batch_compare.parse_file(path, strict=strict)
    cover = p['meta'].get('cover-origin') or p['meta'].get('external-cover-origin') or ''
    return {
        'size': p['size'],
        'sections': [s['id'] for s in p['sec_infos']],
        'toc': p['tocs'],
        'images': sum(p['ref_body_img_dims'].values()),
        'chars': sum(len(s['text']) for s in p['sec_infos']),
        'cover': int(cover) if cover.isdigit() and int(cover) < p['img'] else None,
        'problems': p['errs'][:5] if strict else None,
    }


def describe(path, method):
    return _describe(str(path), path.stat().st_mtime_ns, method == 'native')


def read_section(data, index):
    """
    One section as paragraphs of runs, grouped by the section's own paragraph table.

    Reads chunks directly instead of using opub_inspect's strict reader, which rejects text holding control characters.
    The official engine writes such text for some books, and the preview has to show it.
    """
    spans = spans_of(data, Table(data, u32(data, 0)), 6)
    if not 0 <= index < len(spans):
        raise ApiError(404, 'No such section')
    sec = Table(data, spans[index][0] + u32(data, spans[index][0]))
    base, rows = u32(data, sec.addr(3)), u32(data, sec.addr(8))
    paragraphs, chunks = base + u32(data, sec.addr(4)), base + u32(data, sec.addr(7))

    def read_run(k):
        pos = base + u32(data, chunks + 8 * k)
        block = Table(data, pos + u32(data, pos))
        kind, inner = data[block.addr(0)], block.table_field(1)
        link = kind == 4
        if link:
            kind, inner = data[inner.addr(0)], inner.table_field(1)
        if kind == 1:
            return {'text': inner.string_field(0) or '', 'link': link}
        return {'image': u32(data, inner.addr(0))} if kind == 2 else {'text': '\n', 'link': False}

    blocks, total = [], 0
    for row in range(rows):
        if len(blocks) >= MAX_PREVIEW_BLOCKS or total >= MAX_PREVIEW_RUNS:
            return {'blocks': blocks, 'more': True}
        kind, _, _, first, count = struct.unpack_from('<5I', data, paragraphs + 20 * row)
        blocks.append({'kind': kind, 'runs': [read_run(k) for k in range(first, first + min(count, MAX_PREVIEW_RUNS))]})
        total += count
    return {'blocks': blocks, 'more': total > MAX_PREVIEW_RUNS}


def image_png(data, index):
    spans = opub_inspect.span_list(data, opub_inspect.open_root_table(data), 8)
    if not 0 <= index < len(spans):
        raise ApiError(404, 'No such image')
    im = opub_inspect.decode_image(data, *spans[index])
    if im['pixels'] is None:
        raise ApiError(404, 'Unsupported image format')
    w, h, px = im['width'], im['height'], im['pixels']
    rows = b''.join(b'\0' + px[y * w:(y + 1) * w] for y in range(h))
    chunk = opub_inspect.png_chunk
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 0, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(rows, 1)) + chunk(b'IEND', b''))


# ---------------------------------------------------------------- books, conversions, engine setup


def safe_name(name):
    """A browser-supplied file name reduced to a plain .epub file name that is valid on every platform."""
    name = re.sub(r'[\x00-\x1f<>:"|?*]', '_', re.split(r'[/\\]', name)[-1])
    stem, ext = os.path.splitext(name)
    if ext.lower() != '.epub':
        raise ApiError(400, f'{name} is not an EPUB file')
    # Leave room for "-native.opub" and temporary suffixes within the usual 255-byte limit
    stem = stem.encode('utf-8', 'replace')[:200].decode('utf-8', 'ignore').strip(' .')
    return (stem or 'book') + '.epub'


def failure_text(lines):
    failed = [m.group(1) for m in (re.search(r'-> FAILED .*?\.epub: (.*)', line, re.I) for line in lines) if m]
    text = (failed or [line for line in reversed(lines) if line.strip()] or ['The engine stopped without a message'])[0]
    return re.sub(r'^(Error: )+', '', text.strip())


def find_node():
    """Node.js from PATH, or from where its installers put it (PATH only updates for programs started afterwards)."""
    usual = [Path(os.environ.get('ProgramFiles', 'C:/Program Files'), 'nodejs', 'node.exe')] if os.name == 'nt' else [
        Path('/opt/homebrew/bin/node'), Path('/usr/local/bin/node')]
    return shutil.which('node') or next((str(p) for p in usual if p.is_file()), None)


def picker_command(start):
    """The system's own folder window: a web page is never told real folder paths, but this server can ask for one."""
    if sys.platform == 'darwin':
        choose = f'POSIX path of (choose folder with prompt "{PICKER_TITLE}" default location (POSIX file (item 1 of argv)))'
        script = ['on run argv', 'tell current application to activate', choose, 'end run']
        return ['osascript', *(x for line in script for x in ('-e', line)), start]
    if os.name != 'nt' and shutil.which('zenity'):
        return ['zenity', '--file-selection', '--directory', f'--title={PICKER_TITLE}', f'--filename={start}/']
    return [sys.executable, '-c', TK_PICKER, start, PICKER_TITLE]


# ---------------------------------------------------------------- temporary folders


def open_locked(path, mode):
    """Open a file and lock it until it is closed. The system releases the lock if this process dies, however it dies."""
    f = open(path, mode)
    try:
        if fcntl:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        f.close()
        raise
    return f


def claim(folder):
    """Mark a work folder as ours while we run. Written after locking, so a half-made claim never looks abandoned."""
    try:
        f = open_locked(folder / IN_USE, 'wb')
        f.write(b'claimed')
        f.flush()
        return f
    except OSError:
        return None  # no locks on this disk: the folder is then never treated as abandoned


def remove_abandoned():
    """
    Delete the work folders of GUIs that were cut off (crash, force-quit, power cut). Returns how many.

    They hold only our copies of books and half-made output. A folder is deleted only when its owner had claimed it and
    the claim is no longer locked, which proves that GUI is gone. Anything else is left alone.
    """
    removed = 0
    for folder in Path(tempfile.gettempdir()).glob(WORK_PREFIX + '*'):
        try:
            if folder.is_symlink() or (hasattr(os, 'getuid') and folder.stat().st_uid != os.getuid()):
                continue
            with open_locked(folder / IN_USE, 'r+b') as f:
                abandoned = f.read() == b'claimed'
        except OSError:
            continue
        if abandoned:
            shutil.rmtree(folder, ignore_errors=True)
            removed += not folder.exists()
    return removed


def checked_look(look):
    """The page's theme choice, {'theme': name, 'dark': {name: bool}}, or None if it is anything else."""
    if not isinstance(look, dict) or look.get('theme') not in THEMES or not isinstance(look.get('dark'), dict):
        return None
    return {'theme': look['theme'], 'dark': {
        name: look['dark'][name] is True for name in THEMES if name in look['dark'] and name not in DARK_ONLY_THEMES
    }}


class App:
    def __init__(self, out_dir, engine_dir, settings=None):
        self.out_dir = Path(out_dir).resolve()
        self.out_note = ''
        self.settings = settings
        self.look = checked_look(self.read_settings().get('look')) or {'theme': THEMES[0], 'dark': {}}
        self.picking = False
        self.engine_dir = Path(engine_dir).resolve()
        self.work = Path(tempfile.mkdtemp(prefix=WORK_PREFIX))
        self.claim = claim(self.work)
        self.lock = threading.RLock()
        self.books = {}
        self.next_id = 1
        self.procs = {}  # running child process -> 'convert', 'download', 'check' or 'dialog'
        self.running = False
        self.stop_requested = False
        self.closed = False
        self.node = None
        self.download_cancelled = False
        self.official = {'state': 'checking', 'steps': {}, 'message': ''}

    # -- child processes

    def run(self, cmd, kind, on_progress=None):
        # Chrome's throwaway profile goes in our work folder, so it is removed even if the process has to be killed.
        env = dict(os.environ, PYTHONIOENCODING='utf-8', **dict.fromkeys(('TMPDIR', 'TEMP', 'TMP'), str(self.work)))
        own_group = ({'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {'start_new_session': True})
        proc = subprocess.Popen(
            [sys.executable, str(GUARD), *cmd], cwd=REPO_ROOT, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, encoding='utf-8', errors='replace', **own_group,
        )
        with self.lock:
            self.procs[proc] = kind
            too_late = self.closed or (kind == 'convert' and self.stop_requested)
        if too_late:
            self.kill(proc)
        lines = []
        try:
            for line in proc.stdout:
                line = line.rstrip()
                if line.startswith('progress '):
                    if on_progress:
                        on_progress(*map(int, line.split()[1:]))
                else:
                    lines.append(line)
            return proc.wait(), lines
        finally:
            proc.stdout.close()
            proc.stdin.close()
            with self.lock:
                del self.procs[proc]

    @staticmethod
    def kill(proc):
        """End a child and everything it started (the official converter starts Chrome)."""
        try:
            if os.name == 'nt':
                subprocess.run(['taskkill', '/F', '/T', '/PID', str(proc.pid)], capture_output=True)
            else:
                os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass

    def close(self):
        with self.lock:
            self.closed = self.stop_requested = True
            procs = list(self.procs)
        for p in procs:
            self.kill(p)
        for p in procs:
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                pass
        if self.claim:
            self.claim.close()  # Windows cannot delete an open file
        shutil.rmtree(self.work, ignore_errors=True)

    # -- official engine: first-time setup

    def check_official(self, message=''):
        """Work out which setup steps are done. A step is True, False, or None when an earlier step decides it."""
        steps = {'node': False, 'browser': None, 'engine': None}
        found = ''
        self.node = find_node()
        if self.node:
            try:
                found = self.run([self.node, '--version'], 'check')[1][0]
                steps['node'] = int(re.match(r'v(\d+)', found).group(1)) >= MIN_NODE
                if steps['node']:
                    cmd = [self.node, '--input-type=module', '-e', PROBE_JS, str(self.engine_dir)]
                    probe = json.loads(self.run(cmd, 'check')[1][-1])
                    steps['browser'], steps['engine'] = probe['chrome'], probe['engine']
            except Exception as e:
                message = f'Could not check Node.js: {e}'
        with self.lock:
            self.official = {'state': 'ready' if all(steps.values()) else 'setup', 'steps': steps, 'message': message,
                             'nodeVersion': found}

    def download_engine(self):
        """Mirror Boox's engine. Its engine-info.json is written last, so a broken download never counts as done."""
        cmd = [self.node, 'bin/opub.mjs', 'fetch-engine', '--progress', '--source', ENGINE_SOURCE,
               '--engine-dir', str(self.engine_dir)]

        def on_progress(done):
            self.official['got'] = done

        try:
            self.download_cancelled = False
            code, lines = self.run(cmd, 'download', on_progress)
        except OSError as e:
            code, lines = 1, [str(e)]
        if self.download_cancelled:
            self.check_official('Download cancelled.')
        elif code:
            self.check_official(f'Download failed: {failure_text(lines)}. Check your internet connection and try again.')
        else:
            self.check_official()

    def cancel_download(self):
        self.download_cancelled = True
        self.kill_all('download')

    # -- book list

    def add_book(self, name, stream, length):
        name = safe_name(name)
        with self.lock:
            book_id = str(self.next_id)
            self.next_id += 1
        folder = self.work / 'books' / book_id
        folder.mkdir(parents=True)
        path = folder / name
        digest = hashlib.sha256()
        with open(path, 'wb') as f:
            while length > 0:
                block = stream.read(min(length, 1 << 20))
                if not block:
                    break
                digest.update(block)
                f.write(block)
                length -= len(block)
        if length:
            shutil.rmtree(folder, ignore_errors=True)
            raise ApiError(400, f'{name} did not arrive completely')

        title = creator = note = ''
        try:
            epub = EpubBook(path)
            title, creator = epub.metadata['title'], re.sub(r',(?=\S)', ', ', epub.metadata['creator'])
            epub.close()
        except zipfile.BadZipFile:
            note = 'This file is damaged or is not really an EPUB'
        except Exception as e:  # still listed: the engines give the final word on whether it works
            note = str(e) or type(e).__name__

        with self.lock:
            for b in self.books.values():
                if b['digest'] == digest.digest():
                    shutil.rmtree(folder, ignore_errors=True)
                    return {'id': b['id'], 'duplicate': True}
            # Two different books with one file name would overwrite each other's output
            taken = {b['path'].stem.lower() for b in self.books.values()}
            stem, n = path.stem, 2
            while path.stem.lower() in taken:
                path = path.replace(path.with_name(f'{stem} ({n}).epub'))
                n += 1
            self.books[book_id] = {
                'id': book_id, 'path': path, 'digest': digest.digest(), 'size': path.stat().st_size,
                'title': title, 'creator': creator, 'note': note, 'results': {},
            }
        return {'id': book_id, 'duplicate': False}

    def remove_book(self, book_id):
        with self.lock:
            book = self._book(book_id)
            if any(r['status'] in ('waiting', 'working') for r in book['results'].values()):
                raise ApiError(409, 'This book is being converted')
            del self.books[book_id]
        shutil.rmtree(book['path'].parent, ignore_errors=True)

    def clear_books(self):
        """Empty the list. Like remove_book, this deletes only our working copies, never EPUBs or converted files."""
        with self.lock:
            if self.running:
                raise ApiError(409, 'Stop the conversion before clearing the list')
            books = list(self.books.values())
            self.books.clear()
        for book in books:
            shutil.rmtree(book['path'].parent, ignore_errors=True)

    def _book(self, book_id):
        if book_id not in self.books:
            raise ApiError(404, 'That book is no longer in the list')
        return self.books[book_id]

    # -- settings kept for next time

    def read_settings(self):
        try:
            saved = json.loads(self.settings.read_text(encoding='utf-8'))
            return saved if isinstance(saved, dict) else {}
        except (AttributeError, OSError, ValueError):  # AttributeError: no settings file in use
            return {}

    def remember(self, **values):
        with self.lock:
            if self.settings:
                try:
                    self.settings.write_text(json.dumps({**self.read_settings(), **values}), encoding='utf-8')
                except OSError:
                    pass  # still used now, just not remembered

    def set_look(self, look):
        look = checked_look(look)
        if not look:
            raise ApiError(400, 'No such theme')
        self.look = look
        self.remember(look=look)

    # -- output folder

    def set_out_dir(self, folder, remember=True):
        folder = Path(folder.strip().strip('"')).expanduser() if folder.strip() else None
        if not folder or not folder.is_absolute():
            raise ApiError(400, 'Enter the full path of a folder')
        try:
            folder = folder.resolve()
            folder.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryFile(dir=folder):
                pass
        except OSError as e:
            raise ApiError(400, f'Cannot save files in {folder}: {e.strerror or e}')
        with self.lock:
            if self.running:
                raise ApiError(409, 'Wait for the conversion to finish, or stop it, before changing the folder')
            self.out_dir, self.out_note = folder, ''
            # Books saved somewhere else count as not converted here, so Convert can put them in the new folder
            for b in self.books.values():
                b['results'] = {m: r for m, r in b['results'].items() if 'path' not in r or r['path'].parent == folder}
        if remember:
            self.remember(outDir=str(folder))

    def restore_out_dir(self):
        """Use the folder chosen last time, unless it is gone (for example a Picco that is not plugged in)."""
        try:
            last = Path(self.read_settings()['outDir'])
        except (KeyError, TypeError):
            return
        if last.is_dir():
            self.out_dir = last
        else:
            self.out_note = f'The folder you chose before is not available now: {last}'

    def choose_out_dir(self):
        with self.lock:
            if self.picking:
                raise ApiError(409, 'The folder window is already open. It may be behind this one.')
            if self.running:
                raise ApiError(409, 'Wait for the conversion to finish, or stop it, before changing the folder')
            self.picking = True
        try:
            cmd = picker_command(str(next(p for p in (self.out_dir, *self.out_dir.parents) if p.is_dir())))
            code, lines = self.run(cmd, 'dialog')
        finally:
            self.picking = False
        picked = [line for line in lines if os.path.isabs(line) and os.path.isdir(line)]  # skips toolkit warnings
        if picked:
            self.set_out_dir(picked[-1])
        elif code and '(-128)' not in ' '.join(lines) and not (cmd[0] == 'zenity' and code == 1):  # those mean Cancel
            raise ApiError(501, 'This computer could not open a folder window. Type the folder instead.')

    # -- converting

    def start(self, method, replace):
        with self.lock:
            if self.running:
                raise ApiError(409, 'A conversion is already running')
            if method not in SUFFIX:
                raise ApiError(400, 'Choose an engine')
            if method == 'official' and self.official['state'] != 'ready':
                raise ApiError(409, 'The official engine is not ready')
            queue = [b for b in self.books.values()
                     if replace or b['results'].get(method, {}).get('status') not in ('done', 'kept')]
            for b in queue:
                b['results'][method] = {'status': 'waiting'}
            self.running, self.stop_requested = bool(queue), False
        if queue:
            threading.Thread(target=self._run_queue, args=(queue, method, replace), daemon=True).start()

    def _run_queue(self, queue, method, replace):
        for book in queue:  # one at a time on purpose: works the same on small and large computers
            self._convert(book, method, replace)
        with self.lock:
            self.running = False

    def _convert(self, book, method, replace):
        def finish(status, **extra):
            with self.lock:
                book['results'][method] = {'status': status, **extra}

        def on_progress(done, total):
            with self.lock:
                book['results'][method]['progress'] = done / total if total else 0

        if self.stop_requested:
            return finish('stopped')
        finish('working')
        try:
            epub = book['path']
            out = self.out_dir / f'{epub.stem}{SUFFIX[method]}.opub'
            if out.exists() and not replace:
                return finish('kept', path=out, size=out.stat().st_size)
            with tempfile.TemporaryDirectory(dir=self.work, prefix='out-') as tmp:
                if method == 'native':
                    cmd = [sys.executable, 'epub2opub.py', str(epub), '-o', tmp, '--suffix', 'native', '-q', '--progress']
                else:
                    cmd = [self.node, 'bin/opub.mjs', 'convert', str(epub), '--out-dir', tmp,
                           '--engine-dir', str(self.engine_dir), '--progress']
                code, lines = self.run(cmd, 'convert', on_progress)
                made = list(Path(tmp).glob('*.opub'))
                if self.stop_requested and (code or not made):
                    return finish('stopped')
                if code or not made:
                    return finish('failed', error=book['note'] or failure_text(lines), log='\n'.join(lines)[-6000:])
                if out.exists() and not replace:  # it appeared while we were converting; never overwrite unasked
                    return finish('kept', path=out, size=out.stat().st_size)
                # Copy then rename, so the output folder never holds a half-written book
                self.out_dir.mkdir(exist_ok=True)  # not its parents: an unplugged drive must fail, not be recreated
                part = out.with_name(f'.{out.name}.part')
                try:
                    shutil.copyfile(made[0], part)
                    os.replace(part, out)
                finally:
                    part.unlink(missing_ok=True)
            warnings = [line[9:] for line in lines if line.startswith('       - ')]
            finish('done', path=out, size=out.stat().st_size, warnings=warnings)
        except Exception as e:
            finish('failed', error=f'{type(e).__name__}: {e}', log='')

    def stop(self):
        with self.lock:
            self.stop_requested = True
        self.kill_all('convert')

    def kill_all(self, kind):
        with self.lock:
            procs = [p for p, k in self.procs.items() if k == kind]
        for p in procs:
            self.kill(p)

    # -- what the page shows

    def state(self):
        official = dict(self.official, engineDir=str(self.engine_dir), source=urllib.parse.urlsplit(ENGINE_SOURCE).netloc)
        if official['state'] == 'downloading':
            official.update(got=min(official.get('got', 0), ENGINE_BYTES), total=ENGINE_BYTES)
        with self.lock:
            return {
                'official': official,
                'running': self.running,
                'outDir': str(self.out_dir),
                'outNote': self.out_note,
                'books': [{
                    'id': b['id'], 'name': b['path'].name, 'title': b['title'] or b['path'].stem, 'creator': b['creator'],
                    'size': b['size'], 'note': b['note'],
                    'results': {m: {k: v for k, v in r.items() if k != 'path'} for m, r in b['results'].items()},
                } for b in self.books.values()],
            }

    def output(self, book_id, method):
        with self.lock:
            path = self._book(book_id)['results'].get(method, {}).get('path')
        if not path or not path.is_file():
            raise ApiError(404, 'That .opub file is no longer in the output folder')
        return path

    def facts(self, book_id):
        with self.lock:
            paths = {m: r['path'] for m, r in self._book(book_id)['results'].items() if r.get('path')}
        out = {}
        for m, path in paths.items():
            try:
                out[m] = describe(path, m)
            except Exception as e:
                out[m] = {'unreadable': f'{type(e).__name__}: {e}'}
        return out

    def reveal(self, path):
        folder = self.out_dir
        folder.mkdir(exist_ok=True)
        if sys.platform == 'darwin':
            cmd = ['open', '-R', str(path)] if path else ['open', str(folder)]
        elif os.name == 'nt':
            cmd = f'explorer /select,"{path}"' if path else ['explorer', str(folder)]
        else:
            cmd = ['xdg-open', str(folder)]
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            raise ApiError(500, f'Could not open a file window. The folder is {folder}')


# ---------------------------------------------------------------- HTTP


class Handler(BaseHTTPRequestHandler):
    server_version = 'opub-gui'

    def log_message(self, *args):
        pass

    def reply(self, body, content_type='application/json', status=200, headers=()):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode('utf-8', 'replace')
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def handle_request(self, route):
        try:
            # Other websites open in the same browser must not be able to read or drive this server.
            port = self.server.server_address[1]
            if self.headers.get('Host') not in (f'127.0.0.1:{port}', f'localhost:{port}'):
                raise ApiError(403, 'Wrong host')
            url = urllib.parse.urlsplit(self.path)
            route(url.path, dict(urllib.parse.parse_qsl(url.query)))
        except ApiError as e:
            self.reply({'error': str(e)}, status=e.status)
        except ConnectionError:
            pass
        except Exception as e:
            self.reply({'error': f'{type(e).__name__}: {e}'}, status=500)

    def do_GET(self):
        self.handle_request(self.route_get)

    def do_POST(self):
        self.handle_request(self.route_post)

    def route_get(self, path, q):
        app = self.server.app
        if path == '/':
            token = self.server.token
            csp = (f"default-src 'none'; script-src 'nonce-{token}'; style-src 'unsafe-inline'; img-src 'self' data:; "
                   "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
            page = PAGE.read_text(encoding='utf-8').replace('{{TOKEN}}', token).replace('{{LOOK}}', json.dumps(app.look))
            return self.reply(page.encode('utf-8'), 'text/html; charset=utf-8', headers=[('Content-Security-Policy', csp)])
        if path == '/api/state':
            return self.reply(app.state())
        if path == '/api/facts':
            return self.reply(app.facts(q.get('book')))
        if path in ('/api/section', '/api/image'):
            data = read_opub(app.output(q.get('book'), q.get('method')))
            index = int(q['index']) if q.get('index', '').isdigit() else -1
            if path == '/api/section':
                return self.reply(read_section(data, index))
            return self.reply(image_png(data, index), 'image/png')
        raise ApiError(404, 'Not found')

    def route_post(self, path, q):
        app = self.server.app
        if not secrets.compare_digest(self.headers.get('X-Token', ''), self.server.token):
            raise ApiError(403, 'Reload the page and try again')
        length = int(self.headers.get('Content-Length') or 0)
        if path == '/api/books':
            return self.reply(app.add_book(q.get('name', ''), self.rfile, length))
        body = json.loads(self.rfile.read(length) or b'{}')
        if path == '/api/look':
            app.set_look(body)
            return self.reply(app.look)
        if path == '/api/clear':
            app.clear_books()
            return self.reply(app.state())
        if path == '/api/remove':
            app.remove_book(body.get('book'))
        elif path == '/api/convert':
            app.start(body.get('method'), bool(body.get('replace')))
        elif path == '/api/stop':
            app.stop()
        elif path == '/api/reveal':
            app.reveal(app.output(body['book'], body.get('method')) if body.get('book') else None)
        elif path == '/api/folder/choose':
            app.choose_out_dir()
        elif path == '/api/folder/set':
            app.set_out_dir(str(body.get('folder') or ''))
        elif path == '/api/official/cancel':
            app.cancel_download()
        elif path in ('/api/official/check', '/api/official/download'):
            download = path.endswith('download')
            with app.lock:
                if app.official['state'] in ('checking', 'downloading'):
                    raise ApiError(409, 'Setup is already busy')
                if download and not app.official['steps']['node']:
                    raise ApiError(409, 'Install Node.js first')
                app.official = dict(app.official, state='downloading' if download else 'checking', message='')
            threading.Thread(target=app.download_engine if download else app.check_official, daemon=True).start()
        else:
            raise ApiError(404, 'Not found')
        self.reply(app.state())


def make_server(app, port=0):
    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    server.daemon_threads = True
    server.app = app
    server.token = secrets.token_urlsafe(24)
    return server


def main():
    ap = argparse.ArgumentParser(description='Local web GUI for the native and official EPUB to OPUB converters.')
    ap.add_argument('-o', '--out-dir', help='Folder for .opub files (default: the one last chosen on the page, or output/)')
    ap.add_argument('--engine-dir', default=str(REPO_ROOT / 'engine-cache'), help='Official engine mirror (default: engine-cache/)')
    ap.add_argument('--port', type=int, default=0, help='Port on 127.0.0.1 (default: any free port)')
    ap.add_argument('--no-browser', action='store_true', help='Print the address instead of opening a browser')
    args = ap.parse_args()

    if remove_abandoned():
        print('Deleted temporary files left by an earlier run that was cut off.')
    app = App(REPO_ROOT / 'output', args.engine_dir, SETTINGS)
    if args.out_dir:
        try:
            app.set_out_dir(os.path.abspath(args.out_dir), remember=False)
        except ApiError as e:
            app.close()
            sys.exit(str(e))
    else:
        app.restore_out_dir()

    def quit_cleanly(*_):
        raise KeyboardInterrupt

    for name in ('SIGTERM', 'SIGHUP'):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), quit_cleanly)
    try:
        server = make_server(app, args.port)
        url = f'http://127.0.0.1:{server.server_address[1]}/'
        print(f'OPUB converter is running at {url}\nPress Ctrl+C to stop.', flush=True)
        threading.Thread(target=app.check_official, daemon=True).start()
        if not args.no_browser:
            webbrowser.open(url)
        server.serve_forever()
    except KeyboardInterrupt:
        print('\nStopped.')
    except OSError as e:
        sys.exit(f'Could not start on port {args.port}: {e}')
    finally:
        app.close()


if __name__ == '__main__':
    main()
