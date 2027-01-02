#!/usr/bin/env python3
"""
Tests for the local web GUI (opub_gui.py): queue, output files, previews, request checks, and process cleanup.

Stdlib only, no internet, no Boox engine needed.  Run: python3 tests/test_gui.py
"""
import http.client
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO_ROOT), str(REPO_ROOT / 'tests')]

import opub_gui  # noqa: E402
from test_native import build_test_epub  # noqa: E402

# A stand-in for an engine that starts a program of its own, the way the official engine starts Chrome
SPAWNER = (
    "import subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "print('progress', __import__('os').getpid(), child.pid, flush=True)\n"  # process ids, sent as progress numbers
    "time.sleep(60)\n"
)


def alive(pid):
    r = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True)
    return bool(r.stdout.strip()) and not r.stdout.strip().startswith('Z')


def wait_until(check, seconds=20):
    end = time.time() + seconds
    while time.time() < end:
        if check():
            return True
        time.sleep(0.05)
    return False


class GuiTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.app = opub_gui.App(self.dir / 'out', self.dir / 'no-engine')
        self.addCleanup(self.app.close)
        self.server = opub_gui.make_server(self.app)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.epub = self.dir / 'book.epub'
        build_test_epub(str(self.epub))

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_address[1], timeout=20)
        try:
            conn.request(method, path, body, {'X-Token': self.server.token, **(headers or {})})
            res = conn.getresponse()
            data = res.read()
            return res.status, json.loads(data) if 'json' in res.getheader('Content-Type') else data
        finally:
            conn.close()

    def add(self, name='book.epub', extra=b''):
        # Bytes in front of a zip are allowed, so `extra` makes a different file that is still the same valid book
        status, r = self.request('POST', '/api/books?name=' + urllib.parse.quote(name), extra + self.epub.read_bytes())
        self.assertEqual(status, 200, r)
        return r['id']

    def convert(self, **body):
        status, r = self.request('POST', '/api/convert', json.dumps({'method': 'native', **body}))
        self.assertEqual(status, 200, r)
        self.assertTrue(wait_until(lambda: not self.app.running))
        return {b['id']: b['results'].get('native', {}) for b in self.app.state()['books']}


class ConversionTests(GuiTest):
    def test_convert_and_preview(self):
        book = self.add()
        self.assertEqual(self.app.state()['books'][0]['title'], 'Native Test Book')
        self.assertEqual(self.app.state()['books'][0]['creator'], 'Test Writer, Second Author')
        self.assertEqual(self.convert()[book]['status'], 'done')
        self.assertEqual([p.name for p in (self.dir / 'out').iterdir()], ['book-native.opub'])

        facts = self.request('GET', f'/api/facts?book={book}')[1]['native']
        self.assertEqual(facts['problems'], [])
        shown = 0
        for i in range(len(facts['sections'])):
            section = self.request('GET', f'/api/section?book={book}&method=native&index={i}')[1]
            shown += sum(len(r.get('text', '')) for b in section['blocks'] for r in b['runs'] if r.get('text') != '\n')
        self.assertEqual(shown, facts['chars'])
        png = self.request('GET', f'/api/image?book={book}&method=native&index={facts["cover"]}')[1]
        self.assertTrue(png.startswith(b'\x89PNG'))
        self.assertEqual(self.request('GET', f'/api/section?book={book}&method=native&index=999')[0], 404)

    def test_preview_shows_text_with_control_characters(self):
        """The official engine writes raw JPEG bytes as text for image-only books. It must not look like a blank page."""
        book = self.add()
        self.convert()
        data = (self.dir / 'out' / 'book-native.opub').read_bytes()
        first = opub_gui.read_section(data, 0)
        text = next(r['text'] for b in first['blocks'] for r in b['runs'] if len(r.get('text', '')) > 3)
        damaged = data.replace(text.encode(), b'\x01' * len(text.encode()))
        runs = [r.get('text', '') for b in opub_gui.read_section(damaged, 0)['blocks'] for r in b['runs']]
        self.assertIn('\x01' * len(text.encode()), runs)
        self.assertTrue(book)

    def test_one_book_at_a_time(self):
        for i in range(4):
            self.add(f'book{i}.epub', b' ' * i)
        now, most, lock, real = [0], [0], threading.Lock(), self.app.run

        def counted(*args):
            with lock:
                now[0] += 1
                most[0] = max(most[0], now[0])
            try:
                return real(*args)
            finally:
                with lock:
                    now[0] -= 1

        self.app.run = counted
        self.assertEqual({r['status'] for r in self.convert().values()}, {'done'})
        self.assertEqual(most[0], 1)

    def test_progress_counts_chapters(self):
        book, seen, real = self.add(), [], self.app.run

        def watched(cmd, kind, on_progress=None):
            def note(done, total):
                on_progress(done, total)
                seen.append(self.app.state()['books'][0]['results']['native']['progress'])
            code, lines = real(cmd, kind, note)
            self.assertFalse([line for line in lines if line.startswith('progress')])  # kept out of error messages
            return code, lines

        self.app.run = watched
        self.assertEqual(self.convert()[book]['status'], 'done')
        self.assertGreater(len(seen), 1)
        self.assertEqual(seen, sorted(seen))
        self.assertEqual((seen[0], seen[-1]), (0, 1))

    def test_existing_files_are_kept_unless_replaced(self):
        out = self.dir / 'out' / 'book-native.opub'
        out.parent.mkdir()
        out.write_bytes(b'mine')
        book = self.add()
        self.assertEqual(self.convert()[book]['status'], 'kept')
        self.assertEqual(out.read_bytes(), b'mine')
        self.assertIn('unreadable', self.request('GET', f'/api/facts?book={book}')[1]['native'])
        self.assertEqual(self.convert(replace=True)[book]['status'], 'done')
        self.assertNotEqual(out.read_bytes(), b'mine')

    def test_file_that_appears_during_conversion_is_kept(self):
        out, real = self.dir / 'out' / 'book-native.opub', self.app.run

        def run(*args):
            out.parent.mkdir()
            out.write_bytes(b'mine')
            return real(*args)

        self.app.run = run
        book = self.add()
        self.assertEqual(self.convert()[book]['status'], 'kept')
        self.assertEqual(out.read_bytes(), b'mine')

    def test_damaged_book_fails_and_the_queue_continues(self):
        bad = self.request('POST', '/api/books?name=bad.epub', b'not a zip')[1]['id']
        good = self.add()
        results = self.convert()
        self.assertEqual(results[bad]['status'], 'failed')
        self.assertIn('damaged', results[bad]['error'])
        self.assertEqual(results[good]['status'], 'done')

    def test_stop_ends_the_current_book_and_the_rest_of_the_queue(self):
        ids = [self.add(f'book{i}.epub', b' ' * i) for i in range(3)]
        real = self.app.run
        self.app.run = lambda cmd, kind, on_progress=None: real([sys.executable, '-c', SPAWNER], kind)
        self.request('POST', '/api/convert', '{"method": "native"}')
        self.assertTrue(wait_until(lambda: self.app.procs))
        started = time.time()
        self.request('POST', '/api/stop', '{}')
        self.assertTrue(wait_until(lambda: not self.app.running))
        self.assertLess(time.time() - started, 10)
        self.assertEqual([self.app.books[i]['results']['native']['status'] for i in ids], ['stopped'] * 3)
        self.assertFalse((self.dir / 'out').exists())

    def test_theme_is_remembered_with_the_folder(self):
        self.app.settings = self.dir / 'settings.json'
        folder = str((self.dir / 'elsewhere').resolve())
        self.request('POST', '/api/folder/set', json.dumps({'folder': folder}))
        self.assertIn(b'"theme": "epaper"', self.request('GET', '/')[1])
        look = {'theme': 'win95', 'dark': {'modern': True, 'win95': False}}
        self.assertEqual(self.request('POST', '/api/look', json.dumps(look)), (200, look))
        for bad in ({'theme': "x'><script>", 'dark': {}}, {'theme': 'modern'}, {'theme': 'modern', 'dark': [1]}, {'theme': ['modern'], 'dark': {}}):
            self.assertEqual(self.request('POST', '/api/look', json.dumps(bad))[0], 400, bad)
        extra = {'theme': 'win95', 'dark': {'modern': "'><b>", 'other': True}}
        self.assertEqual(self.request('POST', '/api/look', json.dumps(extra))[1], {'theme': 'win95', 'dark': {'modern': False}})
        self.assertIn(b'"theme": "win95"', self.request('GET', '/')[1])
        self.assertEqual(json.loads(self.app.settings.read_text()), {'outDir': folder, 'look': {'theme': 'win95', 'dark': {'modern': False}}})
        later = opub_gui.App(self.dir / 'out', self.dir, self.app.settings)
        later.restore_out_dir()
        self.assertEqual((later.look['theme'], str(later.out_dir)), ('win95', folder))
        later.close()
        self.app.settings.write_text('[1]')
        fresh = opub_gui.App(self.dir / 'out', self.dir, self.app.settings)
        self.assertEqual(fresh.look, {'theme': 'epaper', 'dark': {}})
        fresh.close()

    def test_all_themes_and_dark_only_handling(self):
        html = opub_gui.PAGE.read_text(encoding='utf-8')
        self.assertGreaterEqual(len(opub_gui.THEMES), 8)
        self.assertTrue(opub_gui.DARK_ONLY_THEMES.issubset(opub_gui.THEMES))
        for name in opub_gui.THEMES:
            self.assertIn(f'<style id="{name}">', html)
            self.assertIn(f'<option value="{name}">', html)
            res_status, saved = self.request('POST', '/api/look', json.dumps({'theme': name, 'dark': {name: True}}))
            self.assertEqual(res_status, 200, name)
            self.assertEqual(saved['theme'], name)
            if name in opub_gui.DARK_ONLY_THEMES:
                self.assertNotIn(name, saved['dark'])
            else:
                self.assertIs(saved['dark'][name], True)
        # Dark-only themes ignore persisted light/dark flags while keeping flags for light/dark themes
        status, saved = self.request('POST', '/api/look', json.dumps({
            'theme': 'dracula',
            'dark': {'dracula': False, 'terminal': False, 'macos': True, 'catppuccin': False, 'gruvbox': True},
        }))
        self.assertEqual((status, saved), (200, {
            'theme': 'dracula',
            'dark': {'macos': True, 'catppuccin': False, 'gruvbox': True},
        }))

    def test_clear_empties_the_list_but_keeps_converted_files(self):
        ids = [self.add(f'book{i}.epub', b' ' * i) for i in range(2)]
        self.convert()
        copies = [self.app.books[i]['path'] for i in ids]
        files = lambda: {p.name: p.read_bytes() for p in (self.dir / 'out').iterdir()}
        made = files()
        self.assertEqual(len(made), 2)
        self.app.running = True
        self.assertEqual(self.request('POST', '/api/clear', '{}')[0], 409)
        self.app.running = False
        self.assertEqual(len(self.app.books), 2)
        status, state = self.request('POST', '/api/clear', '{}')
        self.assertEqual((status, state['books']), (200, []))
        self.assertFalse([p for p in copies if p.exists()])
        self.assertEqual(files(), made)
        self.add()  # the same book can be added again

    def test_file_names(self):
        a = self.add('../../same.epub')
        self.assertEqual(self.app.books[a]['path'].name, 'same.epub')
        self.assertIn(self.app.work, self.app.books[a]['path'].parents)
        self.assertEqual(self.add('renamed.epub'), a)  # the same file again is not listed twice
        self.assertEqual(self.app.books[self.add('Same.epub', b' ')]['path'].name, 'Same (2).epub')
        self.assertEqual(self.app.books[self.add('..\\a:b?.EPUB', b'  ')]['path'].name, 'a_b_.epub')
        long = self.app.books[self.add('書' * 120 + '.epub', b'   ')]['path'].name
        self.assertLessEqual(len(long.encode()), 210)
        self.assertEqual(self.request('POST', '/api/books?name=x.exe', b'MZ')[0], 400)


class OutputFolderTests(GuiTest):
    def folder(self, path):
        return self.request('POST', '/api/folder/set', json.dumps({'folder': str(path)}))

    def test_change_folder_then_convert_again(self):
        book = self.add()
        self.convert()
        new = (self.dir / 'other place').resolve()
        self.assertEqual(self.folder(new)[1]['outDir'], str(new))
        self.assertEqual(self.app.state()['books'][0]['results'], {})  # not converted in this folder yet
        self.assertEqual(self.convert()[book]['status'], 'done')
        self.assertEqual([p.name for p in new.iterdir()], ['book-native.opub'])
        self.assertTrue((self.dir / 'out' / 'book-native.opub').exists())

    def test_unusable_folders_are_refused(self):
        before = self.app.out_dir
        for bad in ('', 'relative/folder', self.epub, self.epub / 'below a file'):
            self.assertEqual(self.folder(bad)[0], 400, bad)
        self.app.running = True
        self.assertEqual(self.folder(self.dir / 'new')[0], 409)
        self.assertEqual(self.request('POST', '/api/folder/choose', '{}')[0], 409)
        self.app.running = False
        self.assertEqual(self.app.out_dir, before)

    def test_choice_is_remembered(self):
        self.app.settings = self.dir / 'settings.json'
        new = (self.dir / 'chosen').resolve()
        self.folder(new)
        later = opub_gui.App(self.dir / 'out', self.dir, self.app.settings)
        self.addCleanup(later.close)
        later.restore_out_dir()
        self.assertEqual((later.out_dir, later.out_note), (new, ''))
        new.rmdir()  # a drive that is no longer connected
        gone = opub_gui.App(self.dir / 'out', self.dir, self.app.settings)
        self.addCleanup(gone.close)
        gone.restore_out_dir()
        self.assertEqual(gone.out_dir, (self.dir / 'out').resolve())
        self.assertIn(str(new), gone.out_note)

    def test_unplugged_folder_fails_and_is_not_recreated(self):
        drive = self.dir / 'drive'
        book = self.add()
        self.folder(drive / 'BOOX TILE')
        shutil.rmtree(drive)
        self.assertEqual(self.convert()[book]['status'], 'failed')
        self.assertFalse(drive.exists())

    def test_folder_window_answers(self):
        picked = (self.dir / 'picked').resolve()
        picked.mkdir()
        before = str(self.app.out_dir)
        for code, lines, status, folder in (
            (1, ['0:1: execution error: User canceled. (-128)'], 200, before),
            (0, [''], 200, before),
            (1, ['ModuleNotFoundError: No module named tkinter'], 501, before),
            (0, ['Gtk-WARNING: something', f'{picked}/'], 200, str(picked)),
        ):
            self.app.run = lambda cmd, kind, on_progress=None: (code, lines)
            if sys.platform.startswith('linux') and shutil.which('zenity') and status == 501:
                continue  # zenity uses this exit code for Cancel
            self.assertEqual(self.request('POST', '/api/folder/choose', '{}')[0], status, lines)
            self.assertEqual(str(self.app.out_dir), folder)


class SetupTests(GuiTest):
    def test_first_time_setup_steps(self):
        self.app.run = lambda cmd, kind, on_progress=None: (0, ['v18.19.0'])
        self.addCleanup(setattr, opub_gui, 'find_node', opub_gui.find_node)
        opub_gui.find_node = lambda: None
        self.app.check_official()
        self.assertEqual(self.app.official['steps'], {'node': False, 'browser': None, 'engine': None})
        opub_gui.find_node = lambda: 'node'
        self.app.check_official()
        self.assertEqual((self.app.official['state'], self.app.official['steps']['node']), ('setup', False))
        self.assertEqual(self.request('POST', '/api/official/download', '{}')[0], 409)

        for probe, state in (('{"chrome": true, "engine": false}', 'setup'), ('{"chrome": true, "engine": true}', 'ready')):
            self.app.run = lambda cmd, kind, on_progress=None: (0, ['v22.1.0' if '--version' in cmd else probe])
            self.app.check_official()
            self.assertEqual(self.app.official['state'], state)

    def test_official_refused_until_ready(self):
        self.add()
        self.assertEqual(self.request('POST', '/api/convert', '{"method": "official"}')[0], 409)


class RequestTests(GuiTest):
    def test_other_websites_are_refused(self):
        self.assertEqual(self.request('GET', '/api/state', headers={'Host': 'evil.example'})[0], 403)
        self.assertEqual(self.request('POST', '/api/convert', '{}', {'X-Token': 'guess'})[0], 403)
        self.assertEqual(self.server.server_address[0], '127.0.0.1')
        self.assertEqual(self.request('GET', '/../opub_gui.py')[0], 404)


@unittest.skipIf(os.name == 'nt', 'uses POSIX signals')
class CleanupTests(unittest.TestCase):
    def test_engines_end_however_the_server_ends(self):
        """Includes SIGKILL, where the server gets no chance to clean up."""
        server = (
            "import sys, opub_gui, tempfile\n"
            "app = opub_gui.App(tempfile.gettempdir(), tempfile.gettempdir())\n"
            f"app.run([sys.executable, '-c', {SPAWNER!r}], 'convert', lambda *ids: print(*ids, flush=True))\n"
        )
        for sig in (signal.SIGKILL, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(sig=sig), tempfile.TemporaryDirectory() as tmp:
                p = subprocess.Popen([sys.executable, '-c', server], cwd=REPO_ROOT, stdout=subprocess.PIPE, text=True,
                                     env=dict(os.environ, TMPDIR=tmp))
                pids = [int(x) for x in p.stdout.readline().split()]
                self.assertEqual([alive(x) for x in pids], [True, True])
                p.send_signal(sig)
                p.wait(10)
                p.stdout.close()
                self.assertTrue(wait_until(lambda: not any(alive(x) for x in pids), 10), f'{sig!r} left {pids} running')

    def test_close_ends_engines_and_removes_work_folder(self):
        app = opub_gui.App(tempfile.gettempdir(), tempfile.gettempdir())
        seen = []
        t = threading.Thread(target=app.run, args=([sys.executable, '-c', SPAWNER], 'convert', lambda *ids: seen.extend(ids)))
        t.start()
        self.assertTrue(wait_until(lambda: seen))
        app.close()
        t.join(10)
        self.assertTrue(wait_until(lambda: not any(alive(x) for x in seen), 10))
        self.assertFalse(app.work.exists())

    def test_next_start_deletes_only_abandoned_work_folders(self):
        killed = (
            "import opub_gui, sys, time\n"
            "app = opub_gui.App('out', 'engine')\n"
            "(app.work / 'books').mkdir()\n"
            "(app.work / 'books' / 'copy.epub').write_bytes(b'copy')\n"
            "print(app.work, flush=True)\n"
            "time.sleep(60)\n"
        )
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(tempfile, 'tempdir', tmp):
            p = subprocess.Popen([sys.executable, '-c', killed], cwd=REPO_ROOT, stdout=subprocess.PIPE, text=True,
                                 env=dict(os.environ, TMPDIR=tmp, TEMP=tmp, TMP=tmp))
            abandoned = Path(p.stdout.readline().strip())
            own = opub_gui.App(tmp, tmp)
            keep = {name: Path(tmp) / name for name in ('opub-gui-no-claim', 'opub-gui-half-claimed', 'my-books')}
            for folder in keep.values():
                folder.mkdir()
                (folder / 'book.epub').write_bytes(b'mine')
            (keep['opub-gui-half-claimed'] / opub_gui.IN_USE).touch()
            os.symlink(abandoned, Path(tmp) / 'opub-gui-link')

            self.assertEqual(opub_gui.remove_abandoned(), 0)  # both GUIs are still running
            self.assertTrue((abandoned / 'books' / 'copy.epub').exists())
            p.kill()
            p.wait(10)
            p.stdout.close()
            self.assertTrue(abandoned.exists())
            self.assertEqual(opub_gui.remove_abandoned(), 1)
            self.assertFalse(abandoned.exists())
            self.assertTrue(own.work.exists())
            for folder in keep.values():
                self.assertEqual((folder / 'book.epub').read_bytes(), b'mine')
            own.close()
            self.assertFalse(own.work.exists())


if __name__ == '__main__':
    unittest.main()
