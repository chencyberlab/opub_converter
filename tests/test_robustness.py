#!/usr/bin/env python3
"""
Regression tests for inputs that crashed BOOX Picco or the converter: blank pages/paragraphs, vector SVG pages,
indented markup, and damaged EPUBs. Stdlib only.  Run: python3 tests/test_robustness.py
"""
import itertools
import random
import struct
import sys
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO_ROOT), str(REPO_ROOT / 'tools')]

from batch_compare import parse_file  # noqa: E402
from native_opub import images, macimage, schemas, writer  # noqa: E402

SVG_PAGE = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 200"><path d="M10 10H90V190H10Z"/></svg>'


def html(body, head=''):
    return f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>{head}</head><body>{body}</body></html>'


def convert(pages, extra=None, missing=()):
    """pages: {filename: content} in spine order. Returns the strict-validated parse of the converted book."""
    items = ''.join(
        f'<item id="i{n}" href="{name}" media-type="{"image/svg+xml" if name.endswith(".svg") else "application/xhtml+xml"}"/>'
        for n, name in enumerate(pages)
    )
    refs = ''.join(f'<itemref idref="i{n}"/>' for n in range(len(pages)))
    opf = (
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f'<dc:title>Book</dc:title></metadata><manifest>{items}</manifest><spine>{refs}</spine></package>'
    )
    with tempfile.TemporaryDirectory() as td:
        src, out = Path(td, 'b.epub'), Path(td, 'b.opub')
        with zipfile.ZipFile(src, 'w') as z:
            z.writestr('META-INF/container.xml', '<container><rootfiles><rootfile full-path="c.opf"/></rootfiles></container>')
            z.writestr('c.opf', opf)
            for name, data in {**pages, **(extra or {})}.items():
                if name not in missing:
                    z.writestr(name, data)
        writer.convert_epub_to_opub(str(src), str(out))
        assert [p.name for p in Path(td).iterdir() if p.suffix == '.part'] == []
        return parse_file(out, strict=True)


class BlankContentTests(unittest.TestCase):
    def check(self, book, secs, texts=None):
        self.assertEqual(book['errs'], [])
        self.assertEqual(book['secs'], secs)
        if texts is not None:
            self.assertEqual([s['text'] for s in book['sec_infos']], texts)

    def test_blank_paragraphs_are_dropped(self):
        body = '<p>a</p><p><br/></p><p>&#160;</p><div> <br/> <br/></div><pre>\n \n</pre><table><tr><td><br/></td></tr></table><p>b</p>'
        book = convert({'a.html': html(body)})
        self.check(book, 1, ['ab'])
        self.assertEqual(book['sec_infos'][0]['n8'], 2)

    def test_blank_pages_are_skipped_and_links_survive(self):
        blank = html('<p id="x">&#160;</p><hr/>')
        self.check(convert({'a.html': blank, 'b.html': html('<p>b</p>'), 'c.html': blank}), 1, ['b'])

    def test_entirely_blank_book_still_has_visible_text(self):
        self.check(convert({'a.html': html('<p><br/></p>')}), 1, ['Book'])

    def test_vector_svg_page_never_yields_blank_section(self):
        pages = {'v.svg': SVG_PAGE, 'h.html': html(SVG_PAGE), 'b.html': html('<p>b</p>')}
        with mock.patch.object(writer, 'rasterize_svg', lambda raw, *a: None):
            self.check(convert(pages), 1, ['b'])
        with mock.patch.object(writer, 'rasterize_svg', lambda raw, *a: (10, 20, b'\x80' * 200)):
            book = convert(pages)
        self.check(book, 3)
        self.assertEqual(book['kinds'][2], 2)

    def test_svg_sizing(self):
        sized = images._sized_svg('<svg width="100%" viewBox="0 0 1000 1000"><g>&nbsp;</g></svg>', 480, 800)
        self.assertIn('width="480" height="480"', sized)
        self.assertIn('xmlns="http://www.w3.org/2000/svg"', sized)
        self.assertNotIn('&nbsp;', sized)


class InlineFlowTests(unittest.TestCase):
    def text_and_kinds(self, body, head=''):
        book = convert({'a.html': html(body, head)})
        self.assertEqual(book['errs'], [])
        return book['sec_infos'][0], book['kinds']

    def test_whitespace_collapses_across_runs(self):
        info, kinds = self.text_and_kinds('<p>\n  <b> one </b>\n  <i> two </i> <br/> three\n</p>')
        self.assertEqual(info['text'], 'one two' + 'three')
        self.assertEqual(kinds, {1: 3, 3: 1})

    def test_space_between_bare_inline_elements(self):
        self.assertEqual(self.text_and_kinds('<b>x</b> <i>y</i>')[0]['text'], 'x y')

    def test_display_block_spans_break_lines(self):
        info, kinds = self.text_and_kinds(
            '<p><span>l1</span><span>l2</span></p>', '<style>span{display:block}</style>')
        self.assertEqual((info['text'], info['n8'], kinds[3]), ('l1l2', 1, 1))

    def test_inline_locator_list_stays_on_entry(self):
        info, _ = self.text_and_kinds(
            '<ul><li>Term, <ul class="l"><li>1</li><li>2</li></ul></li></ul>', '<style>.l,.l li{display:inline}</style>')
        self.assertEqual((info['text'], info['n8']), ('• Term, 1 2', 1))


class DamagedInputTests(unittest.TestCase):
    def test_missing_and_corrupt_resources(self):
        book = convert(
            {'gone.html': '', 'a.html': html('<p>ok<img src="bad.png"/><img src="none.jpg"/><img src="e.gif"/></p>')},
            {'bad.png': b'\x89PNG\r\n\x1a\nJUNK', 'e.gif': b''}, missing=('gone.html',))
        self.assertEqual((book['errs'], book['secs']), ([], 1))

    def test_deeply_nested_markup(self):
        for tag in ('div', 'span', 'blockquote'):
            book = convert({'a.html': html(f'<{tag}>' * 3000 + 'deep' + f'</{tag}>' * 3000)})
            self.assertEqual((book['errs'], book['sec_infos'][0]['text']), ([], 'deep'))


class CodecTests(unittest.TestCase):
    def test_text_block_fast_path_is_identical(self):
        for text, ref in itertools.product(['', 'a', 'ab', 'abc', 'abcd', '中é', 'x' * 200], (1, 255, 70000)):
            self.assertEqual(schemas.build_text_block(text, ref), schemas._build_text_block(text, ref))

    def test_png_filters_all_color_types(self):
        """Encode random pixels with every filter type; decoding must reproduce them exactly."""
        rnd = random.Random(1)
        w, h = 13, 10
        for ctype, ch in ((0, 1), (2, 3), (4, 2), (6, 4)):
            rows = [bytes(rnd.randrange(256) for _ in range(w * ch)) for _ in range(h)]
            raw, prev = b'', bytes(w * ch)
            for y, row in enumerate(rows):
                f, line = y % 5, bytearray()
                for x, v in enumerate(row):
                    a, b, c = (row[x - ch], prev[x], prev[x - ch]) if x >= ch else (0, prev[x], 0)
                    p = a + b - c
                    paeth = min((abs(p - a), 0, a), (abs(p - b), 1, b), (abs(p - c), 2, c))[2]
                    line.append((v - (0, a, b, (a + b) >> 1, paeth)[f]) & 255)
                raw += bytes([f]) + line
                prev = row
            png = b'\x89PNG\r\n\x1a\n' + b''.join(
                struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t + d))
                for t, d in ((b'IHDR', struct.pack('>IIBBBBB', w, h, 8, ctype, 0, 0, 0)), (b'IDAT', zlib.compress(raw)), (b'IEND', b'')))
            want = []
            for row in rows:
                for x in range(w):
                    px = row[x * ch:x * ch + ch]
                    v = px[0] if ch < 3 else (299 * px[0] + 587 * px[1] + 114 * px[2]) // 1000
                    want.append((v * px[-1] + 255 * (255 - px[-1])) // 255 if ch in (2, 4) else v)
            self.assertEqual(images.decode_png(png), (w, h, bytes(want)))
            native = macimage.decode_fit(png, 480, 800)
            if native is not None:
                self.assertEqual(native[:2], (w, h))
                self.assertLess(max(abs(a - b) for a, b in zip(native[2], want)), 6)


if __name__ == '__main__':
    unittest.main(verbosity=2)
