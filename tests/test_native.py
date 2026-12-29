#!/usr/bin/env python3
"""
Self-contained tests for the native pure-Python EPUB -> OPUB converter.

Requires only Python 3 stdlib — no Boox engine, no Chrome, no internet, and no sample books.
Run: python3 tests/test_native.py
"""
import base64
import hashlib
import re
import struct
import sys
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / 'tools'))

from native_opub.css import matches_media_query, parse_css, parse_declarations  # noqa: E402
from native_opub.fb import Table  # noqa: E402
from native_opub.images import decode_png, resize_gray  # noqa: E402
from native_opub.styles import (  # noqa: E402
    UNIT_AUTO,
    UNIT_EM,
    UNIT_NUMBER,
    UNIT_PCT,
    apply_css_to_style,
    base_style,
    parse_color,
    parse_length,
)
from native_opub.writer import convert_epub_to_opub  # noqa: E402
import opub_inspect  # noqa: E402


def _make_solid_png(w=16, h=16, rgb=(0x90, 0x90, 0x90)):
    def png_chunk(tag, data):
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data) & 0xFFFFFFFF)

    px = bytes(rgb)
    raw = b''.join(b'\x00' + px * w for _ in range(h))
    return (
        b'\x89PNG\r\n\x1a\n'
        + png_chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0))
        + png_chunk(b'IDAT', zlib.compress(raw))
        + png_chunk(b'IEND', b'')
    )


def build_test_epub(path):
    container = '''<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>'''
    opf = '''<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="bookid">urn:uuid:aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee</dc:identifier>
    <dc:title>Native Test Book</dc:title>
    <dc:creator>Test Writer</dc:creator>
    <dc:creator>Second Author</dc:creator>
    <dc:language>zh-CN</dc:language>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
    <item id="daycss" href="Styles/day.css" media-type="text/css"/>
    <item id="impcss" href="Styles/imported.css" media-type="text/css"/>
    <item id="nightcss" href="Styles/night.css" media-type="text/css"/>
    <item id="chap1" href="Text/ch 1.xhtml" media-type="application/xhtml+xml"/>
    <item id="blank" href="Text/blank.xhtml" media-type="application/xhtml+xml"/>
    <item id="chap2" href="Text/ch2.xhtml" media-type="application/xhtml+xml"/>
    <item id="ad" href="ad.xhtml" media-type="application/xhtml+xml"/>
    <item id="adimg" href="ad.png" media-type="image/png"/>
  </manifest>
  <spine toc="ncx">
    <itemref idref="chap1"/>
    <itemref idref="blank"/>
    <itemref idref="chap2"/>
    <itemref idref="ad"/>
  </spine>
</package>'''
    nav = '''<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><head><title>Nav</title></head>
<body><nav epub:type="toc"><ol>
<li><a href="Text/ch 1.xhtml">Chapter One</a><ol><li><a href="Text/ch 1.xhtml#secB">Section B</a></li></ol></li>
<li><a href="Text/ch2.xhtml">Chapter Two</a></li>
</ol></nav></body></html>'''
    ncx = '''<?xml version="1.0" encoding="UTF-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1"><head><meta name="dtb:uid" content="x"/></head>
<docTitle><text>Native Test Book NCX</text></docTitle><navMap>
<navPoint id="1" playOrder="1"><navLabel><text>Chapter One</text></navLabel><content src="Text/ch 1.xhtml"/>
<navPoint id="2" playOrder="2"><navLabel><text>Section B</text></navLabel><content src="Text/ch 1.xhtml#secB"/></navPoint></navPoint>
<navPoint id="3" playOrder="3"><navLabel><text>Chapter Two</text></navLabel><content src="Text/ch2.xhtml"/></navPoint>
</navMap></ncx>'''
    day_css = '''
@import url("imported.css");
* { background: transparent; }
body { font-weight: normal; font-style: normal; color: #222222; }
pre { font-size: 85%; }
.quoted-brace::after { content: "}"; }
.semi { background: rgba(70, 129, 115, 0.15) no-repeat; color: #468173; }
.zero-alpha { background: rgba(0, 0, 0, 0); }
p:not(.keep) { text-indent: 1em; }
@media print { .print-hidden { display: none; } }
@media (prefers-color-scheme: dark) { body { background: #000000; color: #ffffff; } }
'''
    imp_css = '''.imported-italic { font-style: italic; }'''
    night_css = '''body { background-color: #000000; color: #ffffcc; } p { display: none; }'''
    inline_png_b64 = base64.b64encode(_make_solid_png(8, 8, (0x40, 0x40, 0x40))).decode('ascii')

    ch1 = (
        '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Chapter One</title>'
        '<link rel="stylesheet" type="text/css" href="../Styles/day.css" title="day"/>'
        '<link rel="alternate stylesheet" type="text/css" href="../Styles/night.css" title="night"/>'
        '<link rel="stylesheet" type="text/css" href="../Styles/night.css" title="night"/>'
        '<style><![CDATA[ .cdata-rule { font-weight: bold; } ]]></style>'
        '</head><body>\r\n'
        '<h1><a href="ch2.xhtml">第一章 标题</a></h1>\r\n'
        '<p class="print-hidden keep">这是第一段正文，包含<strong>加粗</strong>和<em>斜体</em>文字，'
        '以及<a href="ch2.xhtml">指向第二章的链接</a>和<a href="https://example.com">外部链接</a>还有<a href="#secB">本章跳转</a>。</p>\r\n'
        '<nav><ol><li>目录项无编号</li></ol></nav>\r\n'
        '<ol><li>有序第一项</li><li id="li2">有序第二项</li></ol>\r\n'
        '<ol type="a"><li>Alpha One</li><li>Alpha Two</li></ol>\r\n'
        '<ol type="I" start="4"><li>Roman Four</li></ol>\r\n'
        '<pre>alpha line\r\nbeta line\r\ngamma line</pre>\r\n'
        '<table class="semi"><caption>Table Caption <a href="#li2">Ref Li2</a></caption>'
        '<tr><td id="td1">Cell A</td><td>Cell B</td></tr></table>\r\n'
        '<section id="emptyWrap"><div></div></section>\r\n'
        '<p id="secB" class="zero-alpha">Section B 目标段落。<a href="#td1">Jump TD</a> '
        '<a href="#emptyWrap">Jump EmptyWrap</a></p>\r\n'
        '<svg xmlns="http://www.w3.org/2000/svg"><defs><text>HIDDEN_DEF</text></defs><desc>HIDDEN_DESC</desc></svg>\r\n'
        f'<p><img src="data:image/png;base64,{inline_png_b64}" alt="Inline"/></p>\r\n'
        '</body></html>'
    )
    blank = '''<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Blank</title></head><body><div class="empty"></div></body></html>'''
    ch2 = '''<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Chapter Two</title></head><body>
<h1>第二章</h1><p>第二章第一段文字。</p><hr/><p>最后一段。</p>
</body></html>'''
    ad_xhtml = '''<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Ad Page</title></head><body>
<figure><a href="https://example.com"><img src="ad.png" alt="Ad"/></a></figure>
</body></html>'''

    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('mimetype', 'application/epub+zip', compress_type=zipfile.ZIP_STORED)
        z.writestr('META-INF/container.xml', container)
        z.writestr('OEBPS/content.opf', opf)
        z.writestr('OEBPS/nav.xhtml', nav)
        z.writestr('OEBPS/toc.ncx', ncx)
        z.writestr('OEBPS/Styles/day.css', day_css)
        z.writestr('OEBPS/Styles/imported.css', imp_css)
        z.writestr('OEBPS/Styles/night.css', night_css)
        z.writestr('OEBPS/Text/ch 1.xhtml', ch1)
        z.writestr('OEBPS/Text/blank.xhtml', blank)
        z.writestr('OEBPS/Text/ch2.xhtml', ch2)
        z.writestr('OEBPS/ad.xhtml', ad_xhtml)
        z.writestr('OEBPS/ad.png', _make_solid_png(16, 16))


class StyleAndCssUnitTests(unittest.TestCase):
    def test_color_parsing_alpha_and_hsl(self):
        self.assertIsNone(parse_color('transparent'))
        self.assertIsNone(parse_color('rgba(0, 0, 0, 0)'))
        self.assertIsNone(parse_color('#0000'))
        self.assertIsNone(parse_color('#00000000'))
        self.assertEqual(parse_color('rgba(70, 129, 115, 0.15)'), 0x26468173)
        self.assertEqual(parse_color('#46817326'), 0x26468173)
        self.assertEqual(parse_color('hsl(0, 100%, 50%)'), 0xFFFF0000)
        self.assertIsNone(parse_color('hsla(120, 100%, 50%, 0)'))
        self.assertEqual(parse_color('rebeccapurple'), 0xFF663399)

    def test_length_and_style_safety_guards(self):
        # line-height: normal must NOT become 0.0 em
        st = apply_css_to_style(base_style('p_block'), {'line-height': 'normal'})
        self.assertGreater(st[17][1][0], 1.0)
        # font-size <= 0 / auto / normal must be ignored (keep positive default)
        for bad_fs in ('0', '0px', '-1em', 'auto', 'normal'):
            st2 = apply_css_to_style(base_style('text_base'), {'font-size': bad_fs})
            self.assertGreater(st2[5][1][0], 0.0)
        # rem maps safely to UNIT_EM (3), never unsupported unit 4
        self.assertEqual(parse_length('1.5rem'), (1.5, UNIT_EM))
        # auto margins map to UNIT_AUTO (30)
        self.assertEqual(parse_length('auto', allow_auto=True), (0.0, UNIT_AUTO))
        # negative padding clamped to 0
        st3 = apply_css_to_style(base_style('p_block'), {'padding-left': '-12px'})
        self.assertEqual(st3[37][1][0], 0.0)
        # background shorthand with rgba(...) parses alpha cleanly, rgba(..., 0) emits no f45
        st4 = apply_css_to_style(base_style('p_block'), {'background': 'rgba(70, 129, 115, 0.15) no-repeat'})
        self.assertEqual(st4[45], ('bg', 0x26468173))
        st5 = apply_css_to_style(base_style('p_block'), {'background': 'rgba(0, 0, 0, 0)'})
        self.assertNotIn(45, st5)
        # text-decoration bitmask
        st6 = apply_css_to_style(base_style('text_base'), {'text-decoration': 'line-through'})
        self.assertEqual(st6[11], ('dec', (1, 4)))
        st7 = apply_css_to_style(base_style('a_text'), {'text-decoration': 'none'})
        self.assertEqual(st7[11], ('dec', (1, 0)))

    def test_css_shorthand_and_media_queries(self):
        decl = parse_declarations('font: italic bold 120%/1.5 Georgia, serif; list-style: lower-alpha inside;')
        self.assertEqual(decl['font-style'], 'italic')
        self.assertEqual(decl['font-weight'], 'bold')
        self.assertEqual(decl['font-size'], '120%')
        self.assertEqual(decl['line-height'], '1.5')
        self.assertEqual(decl['list-style-type'], 'lower-alpha')

        # Media query evaluation for Picco 480x800 portrait light e-ink
        self.assertTrue(matches_media_query('screen'))
        self.assertTrue(matches_media_query('all and (max-width: 480px)'))
        self.assertTrue(matches_media_query('(orientation: portrait)'))
        self.assertFalse(matches_media_query('print'))
        self.assertFalse(matches_media_query('speech'))
        self.assertFalse(matches_media_query('screen and (min-width: 640px)'))
        self.assertFalse(matches_media_query('(orientation: landscape)'))
        self.assertFalse(matches_media_query('(prefers-color-scheme: dark)'))

        # Quoted closing brace in CSS string must not corrupt subsequent rules
        rules = parse_css('.a::after { content: "}"; } .b { color: red; }')
        self.assertTrue(any('.b' in sels and props.get('color') == 'red' for sels, props in rules))

    def test_image_area_downscale_and_upscale(self):
        # Uniform gray stays exact across downscale and upscale
        src = bytes([128] * (40 * 30))
        self.assertEqual(resize_gray(40, 30, src, 13, 9), bytes([128] * (13 * 9)))
        self.assertEqual(resize_gray(10, 10, bytes([200] * 100), 25, 25), bytes([200] * 625))
        # Exact 2x box average of alternating 0 and 200 -> 100
        checker = bytearray()
        for y in range(4):
            for x in range(4):
                checker.append(0 if (x + y) % 2 == 0 else 200)
        self.assertEqual(resize_gray(4, 4, bytes(checker), 2, 2), bytes([100, 100, 100, 100]))
        # PNG roundtrip
        w, h, g = decode_png(_make_solid_png(10, 6, (100, 100, 100)))
        self.assertEqual((w, h, len(g)), (10, 6, 60))


class NativeConverterTests(unittest.TestCase):
    def test_roundtrip_structure_and_text(self):
        with tempfile.TemporaryDirectory() as td:
            epub_p = Path(td) / 'test.epub'
            out_p = Path(td) / 'test.opub'
            build_test_epub(epub_p)
            info = convert_epub_to_opub(str(epub_p), str(out_p))

            b = out_p.read_bytes()
            self.assertGreater(len(b), 1024)
            self.assertEqual(b[44:48], b'BFPE')
            self.assertEqual(struct.unpack_from('<I', b, 0)[0], 36)
            self.assertEqual(struct.unpack_from('<i', b, 36)[0], 28)
            self.assertEqual(struct.unpack_from('<HH', b, 8), (28, 68))
            self.assertEqual(b[40:44], b'\x00\x01\x00\x03')

            rt = Table(b, 36)

            def span_list(idx):
                a = rt.addr(idx)
                self.assertIsNotNone(a)
                off, sz = struct.unpack_from('<II', b, a)
                self.assertTrue(off % 4 == 0)
                self.assertLessEqual(off + sz, len(b))
                if sz == 0:
                    return []
                self.assertEqual(sz % 8, 0)
                return [struct.unpack_from('<II', b, off + 8 * k) for k in range(sz // 8)]

            secs = span_list(6)
            styles = span_list(7)
            imgs = span_list(8)
            tocs = span_list(5)
            # Empty blank.xhtml spine item is skipped cleanly -> 3 real sections
            self.assertEqual(len(secs), 3)
            self.assertGreater(len(styles), 3)
            self.assertGreaterEqual(len(imgs), 6)  # inline data-URI png + ad.png + 4 fallback covers

            n_styles = len(styles)
            # Verify no opaque black bg / zero-alpha bg, and verify rgba(70,129,115,0.15) produced 0x26468173
            bg_vals = []
            for so, ss in styles:
                st = Table(b, so + struct.unpack_from('<I', b, so)[0])
                if st.addr(45) is not None:
                    bgt = st.table_field(45)
                    bgc = struct.unpack_from('<I', b, bgt.addr(1))[0]
                    bg_vals.append(bgc)
                    self.assertNotEqual(bgc >> 24, 0, 'zero-alpha transparent bg must not be emitted')
                    self.assertNotEqual(bgc, 0xFF000000, 'transparent/night bg must not emit opaque black')
            self.assertIn(0x26468173, bg_vals)

            sec_n8 = []
            full_text = []
            link_hrefs = {}
            pre_params = []
            normal_br_params = []
            h1_a_seen = False
            h1_link_font_size = None
            ws_para_count = 0
            img_link_count = 0
            inline_img_count = 0
            bold_seen = False
            italic_seen = False
            for si, (so, ss) in enumerate(secs):
                t = Table(b, so + struct.unpack_from('<I', b, so)[0])
                self.assertEqual(t.string_field(0), ('chap1', 'chap2', 'ad')[si])
                base = struct.unpack_from('<I', b, t.addr(3))[0]
                w16 = struct.unpack_from('<I', b, t.pos + 16)[0]
                slen = struct.unpack_from('<I', b, t.addr(4))[0]
                n8 = struct.unpack_from('<I', b, t.addr(8))[0]
                n9 = struct.unpack_from('<I', b, t.addr(9))[0]
                w44 = struct.unpack_from('<I', b, t.addr(7))[0]
                self.assertEqual(base % 8, 0)
                self.assertEqual(base + w16, so)

                sec_n8.append(n8)
                dc = 0
                for k in range(n8):
                    a, bref, c, d, e = struct.unpack_from('<5I', b, base + slen + 20 * k)
                    self.assertEqual(d, dc)
                    dc += e
                    self.assertTrue(1 <= bref <= n_styles)
                self.assertEqual(dc, n9)

                k_enclosing_a = {}
                chunk_kinds = []
                chunk_txts = []
                for kk in range(n9):
                    boff_t, bsz_t = struct.unpack_from('<II', b, base + w44 + 8 * kk)
                    absp_t = base + boff_t
                    tb_t = Table(b, absp_t + struct.unpack_from('<I', b, absp_t)[0])
                    kd_t = b[tb_t.addr(0)]
                    inner_t = tb_t.table_field(1)
                    chunk_kinds.append(kd_t)
                    chunk_txts.append((inner_t.string_field(0) or '') if kd_t == 1 else '')
                for k_row in range(n8):
                    ra, rbref, rc, rd, re_cnt = struct.unpack_from('<5I', b, base + slen + 20 * k_row)
                    if ra == 2:
                        h1_a_seen = True
                    if ra != 11 and all(kd == 1 for kd in chunk_kinds[rd:rd + re_cnt]):
                        if not ''.join(chunk_txts[rd:rd + re_cnt]).strip():
                            ws_para_count += 1
                    for kk in range(rd, rd + re_cnt):
                        k_enclosing_a[kk] = ra

                for k in range(n9):
                    boff, bsz = struct.unpack_from('<II', b, base + w44 + 8 * k)
                    self.assertEqual(boff % 8, 0)
                    self.assertEqual(bsz % 4, 0)
                    absp = base + boff
                    blk = Table(b, absp + struct.unpack_from('<I', b, absp)[0])
                    kind = b[blk.addr(0)]
                    inner = blk.table_field(1)
                    self.assertIsNotNone(inner)
                    if kind == 1:
                        s = inner.string_field(0)
                        self.assertIsNotNone(s)
                        self.assertNotIn('\r', s, 'CR must be normalized away')
                        self.assertLessEqual(len(s.encode('utf-8')), 200)
                        sref = struct.unpack_from('<I', b, inner.addr(1))[0]
                        st_so = styles[sref - 1][0]
                        st_t = Table(b, st_so + struct.unpack_from('<I', b, st_so)[0])
                        if s == '加粗' and b[st_t.addr(7)] >= 2:
                            bold_seen = True
                        if s == '斜体' and b[st_t.addr(9)] == 2:
                            italic_seen = True
                        full_text.append(s)
                    elif kind == 2:
                        inline_img_count += 1
                        im_idx = struct.unpack_from('<I', b, inner.addr(0))[0]
                        self.assertTrue(0 <= im_idx < len(imgs))
                    elif kind == 3:
                        self.assertEqual(inner.ts, 8)
                        param = struct.unpack_from('<I', b, inner.addr(0))[0]
                        self.assertLessEqual(param, n_styles, f'br param {param} out of f7 style bounds (n_styles={n_styles})')
                        if k_enclosing_a.get(k) == 40:
                            pre_params.append(param)
                        else:
                            normal_br_params.append(param)
                    elif kind == 4:
                        self.assertEqual(inner.ts, 24)
                        self.assertEqual(tuple(inner.fos), (4, 16, 5, 6, 8, 10, 12, 14, 20))
                        s0 = b[inner.addr(0)]
                        self.assertIn(s0, (1, 2))
                        if s0 == 2:
                            img_link_count += 1
                            ct = inner.table_field(1)
                            self.assertIsNotNone(ct)
                            self.assertEqual(ct.ts, 12)
                            im_idx = struct.unpack_from('<I', b, ct.addr(0))[0]
                            im_sref = struct.unpack_from('<I', b, ct.addr(1))[0]
                            self.assertTrue(0 <= im_idx < len(imgs))
                            self.assertTrue(1 <= im_sref <= n_styles)
                            self.assertTrue(inner.string_field(8))
                            tt = b[inner.addr(2)]
                            v3 = struct.unpack_from('<H', b, inner.addr(3))[0]
                            self.assertEqual(v3, si if tt == 1 else 0)
                            continue
                        ct = inner.table_field(1)
                        self.assertIsNotNone(ct)
                        ltxt = ct.string_field(0)
                        self.assertTrue(ltxt)
                        lsref = struct.unpack_from('<I', b, ct.addr(1))[0]
                        self.assertTrue(1 <= lsref <= n_styles)
                        if ltxt == '第一章 标题':
                            st_so = styles[lsref - 1][0]
                            st_t = Table(b, st_so + struct.unpack_from('<I', b, st_so)[0])
                            h1_link_font_size = struct.unpack_from('<fI', b, st_t.addr(5))[0]
                        href = inner.string_field(8)
                        self.assertTrue(href)
                        tt = b[inner.addr(2)]
                        v3 = struct.unpack_from('<H', b, inner.addr(3))[0]
                        v4 = struct.unpack_from('<H', b, inner.addr(4))[0]
                        v5 = struct.unpack_from('<H', b, inner.addr(5))[0]
                        v6 = struct.unpack_from('<H', b, inner.addr(6))[0]
                        v7 = struct.unpack_from('<H', b, inner.addr(7))[0]
                        self.assertEqual(v4, v5)
                        self.assertEqual(v6, v7)
                        self.assertLess(v4, n8)
                        if tt == 1:
                            self.assertEqual(v3, si)
                        else:
                            self.assertEqual(tt, 3)
                            self.assertEqual(v3, 0)
                        link_hrefs[href] = (tt, v3, v4, ltxt)
                        full_text.append(ltxt)

            self.assertTrue(h1_a_seen, 'h1 should map to R2.a == 2')
            self.assertIsNotNone(h1_link_font_size)
            self.assertAlmostEqual(h1_link_font_size, 2.0, places=2, msg='<a> inside <h1> must inherit 2.0em font-size')
            self.assertTrue(bold_seen, '<strong> must remain bold even with body { font-weight: normal }')
            self.assertTrue(italic_seen, '<em> must remain italic even with body { font-style: normal }')
            self.assertEqual(ws_para_count, 0, 'whitespace-only text paragraphs must never be emitted')
            self.assertGreaterEqual(img_link_count, 1, 'linked image should be emitted as s0=2 image link chunk')
            self.assertGreaterEqual(inline_img_count, 1, 'data-URI PNG image should be decoded and emitted as kind=2')
            # <pre> br param must be a valid 1-based style_ref into f7 (NOT hardcoded 50!)
            self.assertTrue(pre_params and all(1 <= p <= n_styles for p in pre_params), f'pre breaks param={pre_params}')
            self.assertTrue(any(t == 3 and v3 == 0 for t, v3, _, _ in link_hrefs.values()), 'external link wrong')
            # Anchors on <li id="li2">, <td id="td1">, and empty nested <section id="emptyWrap"> must resolve > 0
            self.assertGreater(link_hrefs['#li2'][2], 0, '<li id> anchor must resolve')
            self.assertGreater(link_hrefs['#td1'][2], 0, '<td id> anchor must resolve')
            self.assertEqual(link_hrefs['#emptyWrap'][2], link_hrefs['#secB'][2], 'empty container anchor must forward to next block')

            # TOC entry 0 uses NCX <docTitle> and all TOC targets are in bounds
            toc0 = Table(b, tocs[0][0] + struct.unpack_from('<I', b, tocs[0][0])[0])
            self.assertEqual(toc0.string_field(0), 'Native Test Book NCX')
            for to, ts in tocs:
                tt = Table(b, to + struct.unpack_from('<I', b, to)[0])
                self.assertIsNotNone(tt.string_field(0))
                sec_i = struct.unpack_from('<H', b, tt.addr(3))[0] if tt.addr(3) else 0
                par_i = struct.unpack_from('<H', b, tt.addr(4))[0] if tt.addr(4) else 0
                self.assertLess(sec_i, len(secs))
                self.assertLess(par_i, sec_n8[sec_i])

            # Check body text features
            joined = ''.join(full_text)
            norm_joined = re.sub(r'\s+', '', joined)
            self.assertIn('这是第一段正文', joined)  # @media print did NOT hide .print-hidden!
            self.assertIn('加粗', joined)
            self.assertIn('SectionB目标段落', norm_joined)
            self.assertIn('1.有序第一项', norm_joined)
            self.assertNotIn('1.目录项无编号', norm_joined)  # <nav><ol> defaults to list-style-type: none
            self.assertIn('a.AlphaOne', norm_joined)
            self.assertIn('b.AlphaTwo', norm_joined)
            self.assertIn('IV.RomanFour', norm_joined)
            self.assertIn('TableCaption', norm_joined)  # <caption> preserved
            self.assertIn('RefLi2', norm_joined)  # link inside <caption> preserved
            self.assertNotIn('HIDDEN_DEF', joined)  # SVG <defs> skipped
            self.assertNotIn('HIDDEN_DESC', joined)  # SVG <desc> skipped
            self.assertIn('第二章第一段文字', joined)

            # Inspector parses cleanly, multi-author joined with ',', MD5 matches
            parsed = opub_inspect.parse_opub(str(out_p))
            self.assertEqual(parsed['metadata']['title'], 'Native Test Book')
            self.assertEqual(parsed['metadata']['creator'], 'Test Writer,Second Author')
            self.assertEqual(parsed['metadata']['md5sum'], hashlib.md5(epub_p.read_bytes()).hexdigest())
            self.assertEqual(info['sections'], 3)

    def test_drm_epub_rejected_but_font_obfuscation_allowed(self):
        with tempfile.TemporaryDirectory() as td:
            base_epub = Path(td) / 'base.epub'
            build_test_epub(base_epub)

            # 1. Font obfuscation encryption.xml -> MUST succeed
            obf_epub = Path(td) / 'obf.epub'
            with zipfile.ZipFile(base_epub, 'r') as zin, zipfile.ZipFile(obf_epub, 'w') as zout:
                for item in zin.infolist():
                    zout.writestr(item, zin.read(item.filename))
                zout.writestr(
                    'META-INF/encryption.xml',
                    '''<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container"
                        xmlns:enc="http://www.w3.org/2001/04/xmlenc#">
                      <enc:EncryptedData>
                        <enc:EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/>
                        <enc:CipherData><enc:CipherReference URI="OEBPS/Fonts/myfont.otf"/></enc:CipherData>
                      </enc:EncryptedData>
                    </encryption>''',
                )
            convert_epub_to_opub(str(obf_epub), str(Path(td) / 'obf.opub'))

            # 2. Content DRM encryption.xml -> MUST raise ValueError
            drm_epub = Path(td) / 'drm.epub'
            with zipfile.ZipFile(base_epub, 'r') as zin, zipfile.ZipFile(drm_epub, 'w') as zout:
                for item in zin.infolist():
                    zout.writestr(item, zin.read(item.filename))
                zout.writestr(
                    'META-INF/encryption.xml',
                    '''<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container"
                        xmlns:enc="http://www.w3.org/2001/04/xmlenc#">
                      <enc:EncryptedData>
                        <enc:EncryptionMethod Algorithm="http://www.w3.org/2001/04/xmlenc#aes128-cbc"/>
                        <enc:CipherData><enc:CipherReference URI="OEBPS/Text/ch2.xhtml"/></enc:CipherData>
                      </enc:EncryptedData>
                    </encryption>''',
                )
            with self.assertRaises(ValueError):
                convert_epub_to_opub(str(drm_epub), str(Path(td) / 'drm.opub'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
