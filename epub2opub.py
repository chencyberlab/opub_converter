#!/usr/bin/env python3
"""
Native EPUB -> BOOX OPUB converter (pure Python 3 standard library).

NO Boox engine, NO browser, NO internet — works completely offline from the very first run.

Usage:
  python3 epub2opub.py book.epub [more.epub ...]
  python3 epub2opub.py book.epub -o output/
  python3 epub2opub.py path/to/epub_folder/ -o output/

Only DRM-free EPUB files are supported.
"""
import argparse
import os
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from native_opub.writer import convert_epub_to_opub  # noqa: E402


def collect_epubs(inputs):
    found = []
    for item in inputs:
        p = Path(item)
        if p.is_dir():
            for sub in sorted(p.rglob('*')):
                if sub.is_file() and sub.suffix.lower() == '.epub' and not sub.name.startswith('.'):
                    found.append(sub)
        elif p.is_file():
            if p.suffix.lower() != '.epub':
                print(f'Warning: skipping non-EPUB file {p}', file=sys.stderr)
                continue
            found.append(p)
        else:
            print(f'Warning: input not found: {p}', file=sys.stderr)
    # Deduplicate preserving order
    seen = set()
    uniq = []
    for p in found:
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            uniq.append(p)
    return uniq


def print_progress():
    """A callback that prints "progress <done> <total>" each time the whole-number percentage changes."""
    shown = -1

    def on_progress(done, total):
        nonlocal shown
        if total and done * 100 // total != shown:
            shown = done * 100 // total
            print(f'progress {done} {total}', flush=True)

    return on_progress


def convert_one(epub_path, out_path, verbose, progress=False):
    """Convert one book. Never raises: returns (info or None, error message, traceback, seconds)."""
    t0 = time.time()
    try:
        info = convert_epub_to_opub(
            epub_path, out_path, on_log=print if verbose else None, on_progress=print_progress() if progress else None)
        return info, '', '', time.time() - t0
    except Exception as e:
        return None, f'{type(e).__name__}: {e}', traceback.format_exc(), time.time() - t0


def main():
    ap = argparse.ArgumentParser(
        description='Native EPUB to BOOX Picco OPUB converter (pure Python stdlib, 100% offline, no Boox engine required).'
    )
    ap.add_argument('inputs', nargs='+', help='EPUB file(s) or directory containing EPUB files')
    ap.add_argument('-o', '--out-dir', default='output', help='Output directory for .opub files (default: output/)')
    ap.add_argument(
        '--suffix',
        default='',
        help='Suffix to append to output filenames (e.g. --suffix native -> book-native.opub). '
             'Recommended when copying to a Picco that already has books with the same filenames on its shelf.',
    )
    ap.add_argument('--force', action='store_true', help='Overwrite existing .opub files in output directory')
    ap.add_argument('-q', '--quiet', action='store_true', help='Less verbose output')
    ap.add_argument(
        '-j', '--jobs', type=int, default=0,
        help='Books to convert in parallel (default: automatic, up to 8 and at most half the CPU cores)',
    )
    ap.add_argument(
        '--progress', action='store_true',
        help='Also print "progress <chapters done> <total>" lines (used by the GUI; converts one book at a time)',
    )
    args = ap.parse_args()

    epubs = collect_epubs(args.inputs)
    if not epubs:
        print('No .epub files found to convert.', file=sys.stderr)
        sys.exit(2)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    failed = 0
    converted = 0
    t_all = time.time()
    suffix = args.suffix if not args.suffix or args.suffix.startswith(('-', '_')) else '-' + args.suffix
    todo = []
    taken = set()
    for ep in epubs:
        out_path = out_dir / (ep.stem + suffix + '.opub')
        if str(out_path).lower() in taken:
            failed += 1
            print(f'  -> FAILED {ep}: another input already writes {out_path.name}', file=sys.stderr)
            continue
        taken.add(str(out_path).lower())
        if out_path.exists() and not args.force:
            if not args.quiet:
                print(f'Skip (exists, use --force to overwrite): {out_path}')
            continue
        todo.append((ep, out_path))

    jobs = args.jobs if args.jobs > 0 else min(8, max(1, (os.cpu_count() or 2) // 2))
    jobs = 1 if args.progress else min(jobs, len(todo)) or 1

    def report(n, ep, out_path, result):
        nonlocal failed, converted
        info, err, tb, dt = result
        if info is None:
            failed += 1
            print(f'  -> FAILED {ep.name}: {err}', file=sys.stderr)
            if not args.quiet:
                print(tb, file=sys.stderr)
            return
        converted += 1
        print(
            f'[{n}/{len(todo)}] OK {out_path} ({info["size"] / 1024 / 1024:.2f} MB, {info["sections"]} sections, '
            f'{info["styles"]} styles in {dt:.2f}s)',
            flush=True,
        )
        if info['warnings']:
            print(f'     ({len(info["warnings"])} warning(s), first few:)')
            for w in info['warnings'][:5]:
                print(f'       - {w}')

    if jobs == 1:
        for n, (ep, out_path) in enumerate(todo, 1):
            if not args.quiet:
                print(f'[{n}/{len(todo)}] Converting {ep.name} ({ep.stat().st_size / 1024 / 1024:.2f} MB) natively ...')
            report(n, ep, out_path, convert_one(str(ep), str(out_path), not args.quiet, args.progress))
    else:
        if not args.quiet:
            print(f'Converting {len(todo)} books with {jobs} parallel jobs ...', flush=True)
        with ProcessPoolExecutor(max_workers=jobs) as pool:
            futures = [pool.submit(convert_one, str(ep), str(o), False) for ep, o in todo]
            for n, ((ep, out_path), fut) in enumerate(zip(todo, futures), 1):
                try:
                    result = fut.result()
                except Exception as e:  # a worker process died (e.g. out of memory)
                    result = (None, f'{type(e).__name__}: {e}', '', 0.0)
                report(n, ep, out_path, result)

    total_dt = time.time() - t_all
    if not args.quiet:
        print(f'Done: {converted} converted, {failed} failed in {total_dt:.2f}s. Outputs in {out_dir.resolve()}')
    if failed:
        sys.exit(1)


if __name__ == '__main__':
    main()
