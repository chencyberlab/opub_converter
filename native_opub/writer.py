"""
Native EPUB -> OPUB writer (pure Python stdlib only).

Builds the BFPE FlatBuffers container from scratch:
  - 256-byte root header (FlatBuffers root table with inline "BFPE" magic and absolute Span structs)
  - Per-section data regions (block stream + R2 logical-paragraph table + R3 chunk offset table)
    followed immediately by Section descriptor FlatBuffers
  - TOC TocEntry FlatBuffers and span array
  - ComputedStyle FlatBuffers (interned) and span array
  - Image FlatBuffers (8-bpp grayscale and 1-bpp dithered bitmaps) and span array
  - Metadata key/value FlatBuffer
  - Global paragraph index (section_idx, local_para_idx) pairs
"""
import base64
import hashlib
import os
import posixpath
import re
import struct
import urllib.parse
import uuid
from pathlib import Path

from . import schemas
from .css import (
    CSSRuleIndex,
    compute_css_with_own,
    extract_css_imports,
    matches_media_query,
    parse_css,
    parse_declarations,
)
from .epub_reader import EpubBook, HTMLNode, parse_xhtml, resolve_path
from .images import load_fit_gray, make_cover_thumb_1bpp, rasterize_svg
from .styles import apply_css_to_style, base_style, clone_style, StyleRegistry, UNIT_EM
from .templates import DEFAULT_COVER_ORIGIN, DEFAULT_COVER_THUMBS_1BPP

HEADING_TAGS = {'h1': (2, 'h1'), 'h2': (3, 'h2'), 'h3': (4, 'h3'), 'h4': (5, 'h4'), 'h5': (6, 'h5'), 'h6': (7, 'h6')}

# Tags treated as block-level boundaries when flowing inline content
FLOW_BLOCK_TAGS = {
    'p', 'div', 'section', 'article', 'header', 'footer', 'aside', 'main', 'nav',
    'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'ul', 'ol', 'dl', 'li', 'dt', 'dd',
    'blockquote', 'pre', 'table', 'thead', 'tbody', 'tfoot', 'tr', 'figure', 'figcaption', 'hgroup', 'object',
    'hr', 'form', 'fieldset', 'address',
}

# Tags whose contents are never visible body text (including SVG non-rendered metadata/defs/desc)
SKIP_CONTENT_TAGS = {'script', 'style', 'head', 'meta', 'link', 'title', 'template', 'noscript', 'defs', 'desc', 'metadata'}

MAX_CHUNK_STR_BYTES = 200

# CSS display values that start/end on their own line even on inline tags such as <span>
BLOCK_DISPLAYS = {'block', 'list-item', 'table', 'table-row', 'flex', 'grid', 'flow-root'}

INLINE_DISPLAYS = {'inline', 'inline-block', 'contents'}

SVG_SHAPE_TAGS = {'path', 'rect', 'circle', 'ellipse', 'line', 'polyline', 'polygon', 'use'}

OL_TYPE_ATTR_MAP = {
    '1': 'decimal',
    'a': 'lower-alpha',
    'A': 'upper-alpha',
    'i': 'lower-roman',
    'I': 'upper-roman',
}


def _to_alpha(n, upper=False):
    if n <= 0:
        return str(n)
    chars = []
    base = ord('A') if upper else ord('a')
    while n > 0:
        n -= 1
        chars.append(chr(base + (n % 26)))
        n //= 26
    return ''.join(reversed(chars))


def _to_roman(n, upper=False):
    if n <= 0 or n >= 4000:
        return str(n)
    table = (
        (1000, 'm'), (900, 'cm'), (500, 'd'), (400, 'cd'),
        (100, 'c'), (90, 'xc'), (50, 'l'), (40, 'xl'),
        (10, 'x'), (9, 'ix'), (5, 'v'), (4, 'iv'), (1, 'i'),
    )
    out = []
    for val, sym in table:
        while n >= val:
            out.append(sym)
            n -= val
    res = ''.join(out)
    return res.upper() if upper else res


def _format_list_marker(ordered, counter, lst_type):
    lt = (lst_type or '').lower().strip()
    if lt == 'none':
        return ''
    if lt in ('lower-alpha', 'lower-latin'):
        return f'{_to_alpha(counter, upper=False)}. '
    if lt in ('upper-alpha', 'upper-latin'):
        return f'{_to_alpha(counter, upper=True)}. '
    if lt == 'lower-roman':
        return f'{_to_roman(counter, upper=False)}. '
    if lt == 'upper-roman':
        return f'{_to_roman(counter, upper=True)}. '
    if lt == 'decimal-leading-zero':
        return f'{counter:02d}. '
    if lt == 'decimal':
        return f'{counter}. '
    if lt == 'square':
        return '▪ '
    if lt == 'circle':
        return '○ '
    if lt == 'disc':
        return '• '
    return f'{counter}. ' if ordered else '• '


def _split_utf8_max(s, max_bytes=MAX_CHUNK_STR_BYTES):
    """Split string into segments each <= max_bytes UTF-8 bytes, on codepoint (and preferably word) boundaries."""
    if len(s.encode('utf-8')) <= max_bytes:
        return [s] if s else []
    out = []
    cur = []
    cur_bytes = 0
    last_space_idx = -1  # index in cur after last space

    def flush_upto(count):
        nonlocal cur, cur_bytes, last_space_idx
        if count <= 0:
            return
        seg = ''.join(cur[:count])
        rest = cur[count:]
        out.append(seg)
        cur = rest
        cur_bytes = sum(len(ch.encode('utf-8')) for ch in cur)
        last_space_idx = -1
        for i, ch in enumerate(cur):
            if ch == ' ':
                last_space_idx = i + 1

    for ch in s:
        cb = len(ch.encode('utf-8'))
        while cur and cur_bytes + cb > max_bytes:
            if last_space_idx > 0:
                flush_upto(last_space_idx)
            else:
                flush_upto(len(cur))
            if not cur:
                break
        cur.append(ch)
        cur_bytes += cb
        if ch == ' ':
            last_space_idx = len(cur)
    if cur:
        out.append(''.join(cur))

    # Hard safety pass: guarantee every returned segment is strictly <= max_bytes UTF-8 bytes.
    final = []
    for seg in out:
        bseg = seg.encode('utf-8')
        if len(bseg) <= max_bytes:
            if seg:
                final.append(seg)
            continue
        piece = []
        pbytes = 0
        for ch in seg:
            cb = len(ch.encode('utf-8'))
            if piece and pbytes + cb > max_bytes:
                final.append(''.join(piece))
                piece = []
                pbytes = 0
            piece.append(ch)
            pbytes += cb
        if piece:
            final.append(''.join(piece))
    return final


def _has_visible_content(runs):
    """
    True if runs contain an image or non-whitespace text. Line breaks alone do NOT count: Boox does not emit
    `<br>`-only paragraphs, and a section with nothing visible makes Picco fail to open the book.
    """
    return any(r['type'] in ('img', 'img_link') or (r['type'] == 'text' and r['text'].strip()) for r in runs)


def _filter_css_for_ua(css_props, own_keys, ua_props):
    """
    Strip inherited keys in `ua_props` unless explicitly specified on the element itself (`own_keys`),
    so UA semantic defaults (e.g. <h1> size, <strong> bold, <a> color) override inherited body defaults
    while still respecting author CSS rules targeting the element directly.
    """
    if not css_props:
        return {}
    return {k: v for k, v in css_props.items() if (k not in ua_props) or (k in own_keys)}


class BookConverter:
    def __init__(self, epub_path, on_log=None, on_progress=None):
        self.on_log = on_log or (lambda msg: None)
        self.on_progress = on_progress or (lambda done, total: None)  # chapters: nearly all of the conversion time
        self.book = EpubBook(epub_path)
        self.style_reg = StyleRegistry()
        self.warnings = []

        # Pre-intern common base styles for stable references
        self.ref_text_base = self.style_reg.ref_for(base_style('text_base'))
        self._style_ref_cache = {}

        # Body image storage (f8 order: body images first, covers appended at end)
        self.f8_images = []  # list of dicts {w, h, pixels, bpp (8 or 1), slot_type}
        self.body_img_map = {}  # full image path or data-URI hash -> f8 index (0-based)
        self.img_block_style_ref = self._intern_style(base_style('img_inline_style'))

        # Per-CSS-file parse cache & per-chapter rule-index cache (avoids re-parsing on large books)
        self._css_parsed_cache = {}  # css_full_path -> (rules, imports)
        self._rule_index_cache = {}  # (tuple_of_css_paths, inline_css_str) -> CSSRuleIndex

        # Chapter data accumulated for Section packing
        self.sections = []
        # Global anchor map: (chapter_full_path, fragment_id) -> (section_global_idx, local_para_idx)
        self.anchors = {}
        # Per-chapter first section index and start paragraph index for plain chapter links
        self.chapter_target = {}

    def close(self):
        self.book.close()

    def _intern_style(self, style_d):
        key = frozenset(style_d.items())
        r = self._style_ref_cache.get(key)
        if r is not None:
            return r
        r = self.style_reg.ref_for(style_d)
        self._style_ref_cache[key] = r
        return r

    # ---------- Chapter stylesheet resolution (linked CSS + recursive @import + <style>) ----------
    def _parse_css_file_cached(self, css_full_path):
        cached = self._css_parsed_cache.get(css_full_path)
        if cached is not None:
            return cached
        css_text = self.book.css_files.get(css_full_path)
        if css_text is None and self.book.has_file(css_full_path):
            try:
                css_text = self.book.read_bytes(css_full_path).decode('utf-8', errors='replace')
            except Exception:
                css_text = ''
        if not css_text:
            cached = ([], [])
        else:
            cached = (parse_css(css_text), extract_css_imports(css_text))
        self._css_parsed_cache[css_full_path] = cached
        return cached

    def _expand_css_file(self, css_full_path, visited):
        if css_full_path in visited:
            return []
        visited.add(css_full_path)
        rules, imports = self._parse_css_file_cached(css_full_path)
        out = []
        for imp_href, imp_media in imports:
            if imp_media and not matches_media_query(imp_media):
                continue
            if imp_href.lower().startswith(('http:', 'https:', 'data:')):
                continue
            imp_full, _ = resolve_path(css_full_path, imp_href)
            if imp_full:
                out.extend(self._expand_css_file(imp_full, visited))
        out.extend(rules)
        return out

    def _build_chapter_rule_index(self, chapter_path, info):
        """
        Build a CSSRuleIndex strictly for stylesheets active on this chapter:
        - Honors HTML5 preferred stylesheet title (ignores `rel="alternate stylesheet"` and
          secondary titled stylesheets such as night-mode themes).
        - Evaluates `<link media="...">` and `@media` queries for Picco 480x800 portrait display.
        - Recursively resolves `@import` statements in cascade order.
        """
        preferred_title = None
        active_css_paths = []
        for entry in info.get('link_entries', []):
            rel_tokens = (entry.get('rel') or '').lower().split()
            if 'alternate' in rel_tokens:
                continue
            media = entry.get('media') or ''
            if media and not matches_media_query(media):
                continue
            title = entry.get('title') or ''
            if title:
                if preferred_title is None:
                    preferred_title = title
                elif title != preferred_title:
                    continue
            href = entry.get('href') or ''
            if not href or href.lower().startswith(('http:', 'https:', 'data:')):
                continue
            css_full, _ = resolve_path(chapter_path, href)
            if css_full:
                active_css_paths.append(css_full)

        inline_css_str = info.get('style_css', '') or ''
        cache_key = (tuple(active_css_paths), inline_css_str)
        cached_idx = self._rule_index_cache.get(cache_key)
        if cached_idx is not None:
            return cached_idx

        ch_rules = []
        visited = set()
        for css_full in active_css_paths:
            ch_rules.extend(self._expand_css_file(css_full, visited))
        if inline_css_str:
            ch_rules.extend(parse_css(inline_css_str))

        idx = CSSRuleIndex(ch_rules)
        if len(self._rule_index_cache) > 512:
            self._rule_index_cache.clear()
        self._rule_index_cache[cache_key] = idx
        return idx

    # ---------- Image handling ----------
    def _decode_and_store_body_image(self, cache_key, raw, filename_hint):
        res = None
        if filename_hint.lower().endswith('.svg'):
            bitmap = rasterize_svg(raw)
            if bitmap is None:
                txt = self._try_extract_svg_text(raw)
                self.warnings.append(f'SVG image {filename_hint} not rasterized; extracted text={len(txt)} chars')
                res = ('svg_text', txt) if txt else None
        else:
            try:
                bitmap = load_fit_gray(raw, filename_hint)
            except Exception as e:
                bitmap = None
                self.warnings.append(f'Could not decode image {filename_hint}: {e}')
        if bitmap is not None:
            bw, bh, pixels = bitmap
            res = len(self.f8_images)
            self.f8_images.append({'w': bw, 'h': bh, 'pixels': pixels, 'bpp': 8, 'slot_type': 1})
        self.body_img_map[cache_key] = res  # failures are cached too, so repeated icons warn once
        return res

    def _inline_svg_index(self, elem):
        """
        Rasterize pure-vector inline/spine <svg>. SVGs with text keep reflowable text, and wrappers around a
        bitmap <image> keep the bitmap itself (both handled by walking the children).
        """
        if not elem.svg_source or self._contains_tag(elem, 'text') or self._contains_tag(elem, 'image'):
            return None
        if not any(self._contains_tag(elem, t) for t in SVG_SHAPE_TAGS):
            return None
        key = 'svg:' + hashlib.md5(elem.svg_source.encode('utf-8', errors='ignore')).hexdigest()
        if key not in self.body_img_map:
            self._decode_and_store_body_image(key, elem.svg_source, 'inline.svg')
        res = self.body_img_map[key]
        return res if isinstance(res, int) else None

    def get_data_uri_image_index(self, data_uri):
        m = re.match(r'^data:image/([a-zA-Z0-9.+-]+)((?:;[^,]*)?),(.*)$', data_uri.strip(), re.S | re.I)
        if not m:
            return None
        subtype = m.group(1).lower()
        params = [p.strip().lower() for p in (m.group(2) or '').split(';') if p.strip()]
        is_b64 = 'base64' in params
        payload = m.group(3)
        ext = {'jpeg': '.jpg', 'svg+xml': '.svg', 'x-ms-bmp': '.bmp'}.get(subtype, '.' + subtype)
        cache_key = 'data:' + hashlib.md5(data_uri.encode('utf-8', errors='ignore')).hexdigest()
        if cache_key in self.body_img_map:
            return self.body_img_map[cache_key]
        try:
            raw = base64.b64decode(payload) if is_b64 else urllib.parse.unquote_to_bytes(payload)
        except Exception as e:
            self.warnings.append(f'Invalid data URI image: {e}')
            return None
        return self._decode_and_store_body_image(cache_key, raw, 'inline' + ext)

    def get_body_image_index(self, full_img_path):
        if full_img_path in self.body_img_map:
            return self.body_img_map[full_img_path]
        if not self.book.has_file(full_img_path):
            self.warnings.append(f'Image missing in EPUB: {full_img_path}')
            return None
        raw = self.book.read_bytes(full_img_path)
        return self._decode_and_store_body_image(full_img_path, raw, full_img_path)

    @staticmethod
    def _try_extract_svg_text(raw):
        s = raw if isinstance(raw, str) else raw.decode('utf-8', errors='ignore')
        texts = re.findall(r'<text[^>]*>(.*?)</text>', s, re.S)
        cleaned = [re.sub(r'<[^>]+>', '', t).strip() for t in texts]
        return ' '.join(t for t in cleaned if t).strip()

    # ---------- Inline collection ----------
    def _apply_text_transform(self, txt, text_transform):
        if not text_transform:
            return txt
        tt = text_transform.lower()
        if tt == 'uppercase':
            return txt.upper()
        if tt == 'lowercase':
            return txt.lower()
        if tt == 'capitalize':
            return (txt[:1].upper() + txt[1:]) if txt else txt
        return txt

    def _compute_elem_css(self, elem, rules, parent_css):
        elem._inline_css = parse_declarations(elem.attrs.get('style', '')) if elem.attrs.get('style') else {}
        return compute_css_with_own(elem, rules, parent_css=parent_css)

    def _collect_inline_children(self, container, parent_css, style_d, link_href, runs, anchors_out, chapter_path, rules, preserve_ws=False, text_transform='', in_sup=False):
        """Collect inline runs from all children of `container` given `container`'s computed CSS (`parent_css`)."""
        tt_here = parent_css.get('text-transform', text_transform) if parent_css else text_transform
        for child in container.children:
            if isinstance(child, str):
                txt = child if preserve_ws else re.sub(r'[ \t\r\n]+', ' ', child)
                txt = self._apply_text_transform(txt, tt_here)
                if not txt:
                    continue
                if not preserve_ws and txt.isspace() and not runs:
                    continue
                runs.append({'type': 'text', 'text': txt, 'style': clone_style(style_d), 'href': link_href})
                continue
            if not isinstance(child, HTMLNode) or child.tag in SKIP_CONTENT_TAGS:
                continue
            child_css, child_own = self._compute_elem_css(child, rules, parent_css or {})
            self._collect_inline_element(child, child_css, child_own, style_d, link_href, runs, anchors_out, chapter_path, rules, preserve_ws, tt_here, in_sup)

    def _collect_hidden_anchors(self, node, out):
        """Collect id/name anchor targets from a display:none subtree (pagebreak ids etc.) without rendering text."""
        if isinstance(node, HTMLNode):
            for aid in (node.attrs.get('id'), node.attrs.get('name') if node.tag == 'a' else None):
                if aid and aid not in out:
                    out.append(aid)
            for ch in node.children:
                self._collect_hidden_anchors(ch, out)

    @staticmethod
    def _soft_break(runs):
        """Line break at a block boundary inside inline flow; dropped later if it is leading, trailing or redundant."""
        if runs and runs[-1]['type'] != 'br':
            runs.append({'type': 'br', 'soft': True})

    def _collect_inline_element(self, elem, elem_css, elem_own, parent_style, link_href, runs, *rest):
        """Collect one element's runs, keeping block-level content nested in inline flow on its own line."""
        display = (elem_css or {}).get('display')
        blockish = display in BLOCK_DISPLAYS or (
            elem.tag in FLOW_BLOCK_TAGS and elem.tag != 'object' and display not in INLINE_DISPLAYS
        )
        if not blockish and elem.tag == 'li':
            runs.append({'type': 'text', 'text': ' ', 'style': parent_style, 'href': None})  # separates inline list items
        if blockish:
            self._soft_break(runs)
        self._collect_inline_element_inner(elem, elem_css, elem_own, parent_style, link_href, runs, *rest)
        if blockish:
            self._soft_break(runs)

    def _collect_inline_element_inner(self, elem, elem_css, elem_own, parent_style, link_href, runs, anchors_out, chapter_path, rules, preserve_ws, text_transform, in_sup):
        tag = elem.tag
        ct_transform = (elem_css or {}).get('text-transform', text_transform)
        parent_css = elem_css or {}

        eid = elem.attrs.get('id')
        if eid and eid not in anchors_out:
            anchors_out.append(eid)
        if tag == 'a' and elem.attrs.get('name'):
            nm = elem.attrs['name']
            if nm not in anchors_out:
                anchors_out.append(nm)

        # Respect CSS display:none (e.g. `*[epub|type='pagebreak'] { display: none }`): hide text,
        # keep id/name anchors so links to hidden pagebreak ids still land on the right paragraph.
        if elem_css and elem_css.get('display') == 'none':
            self._collect_hidden_anchors(elem, anchors_out)
            return

        if tag == 'br':
            runs.append({'type': 'br'})
            return

        if tag in ('img', 'image'):
            src = elem.attrs.get('src') or elem.attrs.get('href') or elem.attrs.get('xlink:href')
            if src:
                src_s = src.strip()
                if src_s.lower().startswith('data:'):
                    res = self.get_data_uri_image_index(src_s)
                else:
                    full_img, _ = resolve_path(chapter_path, src_s)
                    res = self.get_body_image_index(full_img)
                cls = (elem.attrs.get('class') or '').lower()
                is_in_link = bool(link_href)
                # Suppress inline footnote icons (e.g. <sup><a><img/></a></sup> or explicit footnote classes),
                # while keeping regular <img> inside <sup> or non-footnote links.
                is_footnote_icon = (
                    (in_sup and is_in_link)
                    or ('epub-footnote' in cls)
                    or ('duokan-footnote' in cls)
                    or (elem.attrs.get('zy-footnote') is not None)
                )
                if isinstance(res, int) and not is_footnote_icon:
                    runs.append({'type': 'img_link' if is_in_link else 'img', 'img_index': res, 'img_style_ref': self.img_block_style_ref, 'href': link_href})
                elif isinstance(res, tuple) and res[0] == 'svg_text' and res[1] and not is_footnote_icon:
                    runs.append({'type': 'text', 'text': res[1], 'style': clone_style(parent_style), 'href': link_href})
            return

        if tag == 'svg':
            idx = self._inline_svg_index(elem)
            if idx is not None:
                runs.append({'type': 'img_link' if link_href else 'img', 'img_index': idx, 'img_style_ref': self.img_block_style_ref, 'href': link_href})
                return

        if tag == 'object':
            obj_type = (elem.attrs.get('type') or '').lower()
            obj_data = (elem.attrs.get('data') or '').strip()
            if obj_type.startswith('image/') and obj_data:
                if obj_data.lower().startswith('data:'):
                    res = self.get_data_uri_image_index(obj_data)
                else:
                    full_img, _ = resolve_path(chapter_path, obj_data)
                    res = self.get_body_image_index(full_img)
                if isinstance(res, int):
                    runs.append({'type': 'img_link' if link_href else 'img', 'img_index': res, 'img_style_ref': self.img_block_style_ref, 'href': link_href})
                    return
            # Otherwise render fallback children inside <object>
            self._collect_inline_children(elem, parent_css, parent_style, link_href, runs, anchors_out, chapter_path, rules, preserve_ws, ct_transform, in_sup)
            return

        if tag in FLOW_BLOCK_TAGS and tag not in ('hr',):
            self._collect_inline_children(elem, parent_css, parent_style, link_href, runs, anchors_out, chapter_path, rules, preserve_ws, ct_transform, in_sup)
            return

        if tag == 'ruby':
            # Boox renders ruby annotations inline as base(rt) (e.g. 山路(やまみち)) and skips <rp> parens.
            def _plain_text(n):
                parts = []
                for ch in n.children:
                    if isinstance(ch, str):
                        parts.append(ch)
                    elif isinstance(ch, HTMLNode) and ch.tag not in ('rp', 'script', 'style'):
                        parts.append(_plain_text(ch))
                return ''.join(parts)

            base_parts = []
            rt_parts = []
            for ch in elem.children:
                if isinstance(ch, str):
                    base_parts.append(ch)
                elif isinstance(ch, HTMLNode):
                    if ch.tag == 'rt':
                        rt_parts.append(_plain_text(ch).strip())
                    elif ch.tag == 'rp':
                        continue
                    else:
                        base_parts.append(_plain_text(ch))
            base_txt = ''.join(base_parts)
            rt_txt = ''.join(p for p in rt_parts if p)
            disp = (base_txt + '(' + rt_txt + ')') if rt_txt else base_txt
            st = apply_css_to_style(clone_style(parent_style), elem_css or {}, is_block=False)
            if disp:
                runs.append({'type': 'text', 'text': disp, 'style': st, 'href': link_href})
            return

        if tag == 'a':
            href = (elem.attrs.get('href') or '').strip()
            if href == '#':
                href = ''
            if href:
                new_style = base_style('a_text')
                # Preserve inherited typography from enclosing heading / pre / sup / bold / italic
                if 5 in parent_style:
                    new_style[5] = parent_style[5]
                if 15 in parent_style:
                    new_style[15] = parent_style[15]
                if 17 in parent_style:
                    new_style[17] = parent_style[17]
                if parent_style.get(7, ('u8', 1))[1] >= 2:
                    new_style[7] = parent_style[7]
                if parent_style.get(9, ('u8', 1))[1] in (2, 3):
                    new_style[9] = parent_style[9]
                # UA default color (blue) & underline override inherited body color, unless author styles <a> directly
                eff_css = _filter_css_for_ua(elem_css, elem_own, {'color', 'text-decoration', 'text-decoration-line', 'font-size', 'font-weight', 'font-style'})
                new_style = apply_css_to_style(new_style, eff_css, is_block=False)
                new_link = href
            else:
                new_style = apply_css_to_style(clone_style(parent_style), _filter_css_for_ua(elem_css, elem_own, {'font-size', 'font-weight', 'font-style'}), is_block=False)
                new_link = link_href
            self._collect_inline_children(elem, parent_css, new_style, new_link, runs, anchors_out, chapter_path, rules, preserve_ws, ct_transform, in_sup)
            return

        new_style = clone_style(parent_style)
        ua_override_keys = set()
        if tag in ('strong', 'b'):
            new_style[7] = ('u8', 3)
            ua_override_keys.add('font-weight')
        elif tag in ('em', 'i', 'cite', 'dfn', 'var'):
            new_style[9] = ('u8', 2)
            ua_override_keys.add('font-style')
        elif tag in ('u', 'ins'):
            new_style[11] = ('dec', (1, 1))
            ua_override_keys.update(('text-decoration', 'text-decoration-line'))
        elif tag in ('s', 'del', 'strike'):
            new_style[11] = ('dec', (1, 4))
            ua_override_keys.update(('text-decoration', 'text-decoration-line'))
        elif tag in ('sup', 'sub', 'small'):
            new_style[5] = ('len', (0.83, UNIT_EM))
            ua_override_keys.add('font-size')
        elif tag in ('code', 'kbd', 'samp', 'tt'):
            code_tmpl = base_style('code')
            if 5 in code_tmpl:
                new_style[5] = code_tmpl[5]
                ua_override_keys.add('font-size')

        # Don't let inherited ancestor font-weight/font-style/font-size wipe out parent_style (e.g. <span> inside <strong> or <h1>)
        ua_override_keys.update(('font-size', 'font-weight', 'font-style'))
        eff_css = _filter_css_for_ua(elem_css, elem_own, ua_override_keys)
        new_style = apply_css_to_style(new_style, eff_css, is_block=False)
        next_in_sup = in_sup or (tag == 'sup')
        self._collect_inline_children(elem, parent_css, new_style, link_href, runs, anchors_out, chapter_path, rules, preserve_ws, ct_transform, next_in_sup)

    def _collect_inline(self, node, style_d, link_href, runs, anchors_out, chapter_path, rules, preserve_ws=False, text_transform='', in_sup=False, node_css=None):
        """Convenience: collect inline runs from node's children with given node_css."""
        self._collect_inline_children(node, node_css or {}, style_d, link_href, runs, anchors_out, chapter_path, rules, preserve_ws, text_transform, in_sup)

    @staticmethod
    def _merge_and_clean_runs(runs):
        """
        Merge adjacent runs of equal style and collapse whitespace the way CSS does: across run boundaries, at
        paragraph edges and around line breaks. (Indented source otherwise yields thousands of ' '-only chunks.)
        """
        out = []

        def rstrip_last():
            if out and out[-1]['type'] == 'text':
                out[-1]['text'] = out[-1]['text'].rstrip(' ')
                if not out[-1]['text']:
                    out.pop()

        at_space = True  # previous output ends with collapsible space, or we are at a line start
        for r in runs:
            if r['type'] == 'text':
                txt = r['text'].lstrip(' ') if at_space else r['text']
                if not txt:
                    continue
                at_space = txt.endswith(' ')
                prev = out[-1] if out else None
                if prev and prev['type'] == 'text' and prev['href'] == r.get('href') and prev['style'] == r['style']:
                    prev['text'] += txt
                else:
                    out.append({'type': 'text', 'text': txt, 'style': r['style'], 'href': r.get('href')})
            elif r['type'] == 'br':
                rstrip_last()
                at_space = True
                if r.get('soft') and (not out or out[-1]['type'] == 'br'):
                    continue
                out.append(dict(r))
            else:
                at_space = False
                out.append(dict(r))
        rstrip_last()
        while out and out[-1].get('soft'):
            out.pop()
            rstrip_last()
        return out

    # ---------- Block tree walking ----------
    def _has_block_children(self, node):
        for c in node.children:
            if isinstance(c, HTMLNode) and (c.tag in FLOW_BLOCK_TAGS or c.tag in ('ul', 'ol', 'dl', 'table')):
                return True
        return False

    def _paragraph_from_inline_runs(self, runs, anchors, a_kind, block_style_d, extra_margin_style=None):
        runs = self._merge_and_clean_runs(runs)
        if extra_margin_style:
            block_style_d = clone_style(block_style_d)
            for k, v in extra_margin_style.items():
                block_style_d[k] = v
        # Never emit whitespace-only paragraphs (official books have 0 of these; a blank `' '`-only page
        # right after cover on Picco caused layout/open crashes on page swipe).
        if not _has_visible_content(runs):
            return None
        bref = self._intern_style(block_style_d)
        return {'a': a_kind, 'bref': bref, 'runs': runs, 'anchors': list(anchors)}

    def _walk_container(self, node, chapter_path, container_css, book_rules, out_blocks, deferred_anchors, list_depth=0, extra_margins=None, in_nav=False, is_root=False):
        """Walk children of a container node with its computed CSS (`container_css`)."""
        inline_buf = []
        inline_anchors = []
        inline_base = self._node_base_inline_style(container_css, node.tag)
        pend = deferred_anchors
        nav_here = in_nav or (node.tag == 'nav')

        def flush_buf():
            nonlocal inline_buf, inline_anchors
            if inline_buf:
                anc = list(pend) + list(inline_anchors)
                p = self._paragraph_from_inline_runs(inline_buf, anc, 1, self._div_block_style(container_css), extra_margins)
                inline_buf = []
                inline_anchors = []
                if p is not None:
                    pend.clear()
                    out_blocks.append(p)
                else:
                    del pend[:]
                    pend.extend(anc)
            elif inline_anchors:
                for aid in inline_anchors:
                    if aid not in pend:
                        pend.append(aid)
                inline_anchors = []

        for child in node.children:
            if isinstance(child, str):
                txt = re.sub(r'[ \t\r\n]+', ' ', child)
                txt = self._apply_text_transform(txt, container_css.get('text-transform', '') if container_css else '')
                if txt.strip() or (txt and inline_buf):  # keep the space in `<a>x</a> <a>y</a>`
                    s = clone_style(inline_base)
                    inline_buf.append({'type': 'text', 'text': txt, 'style': s, 'href': None})
                continue
            if not isinstance(child, HTMLNode) or child.tag in SKIP_CONTENT_TAGS:
                continue
            tag = child.tag
            child_css, child_own = self._compute_elem_css(child, book_rules, container_css)

            eid = child.attrs.get('id')
            child_anchors = [eid] if eid else []
            if tag == 'a' and child.attrs.get('name'):
                child_anchors.append(child.attrs['name'])

            if child_css and child_css.get('display') == 'none':
                hid = list(child_anchors)
                self._collect_hidden_anchors(child, hid)
                for aid in hid:
                    if aid not in pend:
                        pend.append(aid)
                continue

            is_block = (tag in FLOW_BLOCK_TAGS) or (tag in ('ul', 'ol', 'dl', 'table'))
            if not is_block:
                self._collect_inline_element(child, child_css, child_own, inline_base, None, inline_buf, inline_anchors, chapter_path, book_rules, False, container_css.get('text-transform', '') if container_css else '', False)
                continue

            flush_buf()
            anc_for_block = list(pend) + child_anchors
            pend.clear()

            if tag == 'hr':
                bstyle = apply_css_to_style(base_style('hr_block'), child_css, is_block=True)
                bref = self._intern_style(bstyle)
                out_blocks.append({'a': 11, 'bref': bref, 'runs': [], 'anchors': anc_for_block, 'is_hr': True})
                continue

            if tag in HEADING_TAGS:
                a_kind, hname = HEADING_TAGS[tag]
                eff_h_css = _filter_css_for_ua(child_css, child_own, {'font-size', 'font-weight'})
                bstyle = apply_css_to_style(base_style(f'{hname}_block'), eff_h_css, is_block=True)
                tbase = apply_css_to_style(base_style(f'{hname}_text'), eff_h_css, is_block=False)
                runs, a2 = [], []
                self._collect_inline(child, tbase, None, runs, a2, chapter_path, book_rules, False, node_css=child_css)
                p = self._paragraph_from_inline_runs(runs, anc_for_block + a2, a_kind, bstyle, extra_margins)
                if p is not None:
                    out_blocks.append(p)
                else:
                    pend.extend(anc_for_block + a2)
                continue

            if tag == 'p':
                bstyle = apply_css_to_style(base_style('p_block'), child_css, is_block=True)
                tbase = apply_css_to_style(self._node_base_inline_style(child_css, 'p'), child_css, is_block=False)
                runs, a2 = [], []
                self._collect_inline(child, tbase, None, runs, a2, chapter_path, book_rules, False, node_css=child_css)
                p = self._paragraph_from_inline_runs(runs, anc_for_block + a2, 1, bstyle, extra_margins)
                if p is not None:
                    out_blocks.append(p)
                else:
                    pend.extend(anc_for_block + a2)
                continue

            if tag == 'pre':
                eff_pre_css = _filter_css_for_ua(child_css, child_own, {'font-size'})
                bstyle = apply_css_to_style(base_style('pre_block'), eff_pre_css, is_block=True)
                tbase = apply_css_to_style(base_style('pre_text'), eff_pre_css, is_block=False)
                pre_default_sref = self._intern_style(tbase)
                # Walk pre children so links, semantic styles, and anchors inside <pre> are preserved.
                # Boox sets kind=3 <pre> newline `param` to the 1-based style_ref of the <pre> text run
                # (NOT a hardcoded constant like 50, which would be out-of-bounds when len(f7) < 50!).
                pre_runs = []
                a2 = []
                self._collect_pre_runs(child, pre_runs, a2, tbase, child_css, chapter_path, book_rules)
                runs = []
                for part in pre_runs:
                    if part['type'] == 'text':
                        part_sref = self._intern_style(part['style'])
                        lines = part['text'].split('\n')
                        for li_i, ln in enumerate(lines):
                            if li_i > 0:
                                runs.append({'type': 'br', 'param': part_sref})
                            if ln:
                                runs.append({'type': 'text', 'text': ln, 'style': part['style'], 'href': part.get('href')})
                    elif part['type'] == 'br':
                        runs.append({'type': 'br', 'param': part.get('param') or pre_default_sref})
                    else:
                        runs.append(part)
                while runs and runs[0]['type'] == 'br':
                    runs.pop(0)
                while runs and runs[-1]['type'] == 'br':
                    runs.pop()
                if _has_visible_content(runs):
                    out_blocks.append({'a': 40, 'bref': self._intern_style(bstyle), 'runs': runs, 'anchors': anc_for_block + a2})
                else:
                    pend.extend(anc_for_block + a2)
                continue

            if tag in ('ul', 'ol'):
                self._emit_list(child, tag == 'ol', chapter_path, book_rules, out_blocks, anc_for_block, pend, list_depth, extra_margins, child_css, child_own, nav_here)
                continue

            if tag == 'table':
                self._emit_table(child, chapter_path, book_rules, out_blocks, anc_for_block, pend, extra_margins, child_css)
                continue

            if tag == 'object':
                obj_type = (child.attrs.get('type') or '').lower()
                obj_data = (child.attrs.get('data') or '').strip()
                if obj_type.startswith('image/') and obj_data:
                    if obj_data.lower().startswith('data:'):
                        res = self.get_data_uri_image_index(obj_data)
                    else:
                        full_img, _ = resolve_path(chapter_path, obj_data)
                        res = self.get_body_image_index(full_img)
                    if isinstance(res, int):
                        bstyle = apply_css_to_style(base_style('div_block'), child_css, is_block=True)
                        runs = [{'type': 'img', 'img_index': res, 'img_style_ref': self.img_block_style_ref, 'href': None}]
                        p = self._paragraph_from_inline_runs(runs, anc_for_block, 1, bstyle, extra_margins)
                        if p is not None:
                            out_blocks.append(p)
                            continue

            if self._has_block_children(child):
                sub_margins = dict(extra_margins or {})
                if tag == 'blockquote':
                    bq_t = base_style('bq_block')
                    for mk in (25, 29):
                        if mk in bq_t:
                            sub_margins[mk] = bq_t[mk]
                sub_margins.update(self._margins_from_css(child_css))
                # Pass a nested pending list and forward any unconsumed anchors back to `pend`
                # (never silently drop or mis-attach empty-container anchors to the previous block!).
                sub_pend = list(anc_for_block)
                self._walk_container(child, chapter_path, child_css, book_rules, out_blocks, sub_pend, list_depth, sub_margins, in_nav=nav_here, is_root=False)
                if sub_pend:
                    for aid in sub_pend:
                        if aid not in pend:
                            pend.append(aid)
            else:
                if tag == 'div':
                    tmpl_name = 'div_block'
                elif tag == 'dt':
                    tmpl_name = 'dt_block'
                elif tag == 'dd':
                    tmpl_name = 'dd_block'
                elif tag == 'figcaption':
                    tmpl_name = 'cap_block'
                elif tag == 'blockquote':
                    tmpl_name = 'bq_block'
                else:
                    tmpl_name = 'div_block'
                bstyle = apply_css_to_style(base_style(tmpl_name), child_css, is_block=True)
                if tag == 'dd' and (29 not in bstyle or bstyle[29][1][0] == 0):
                    bstyle[29] = ('len', (2.0, UNIT_EM))
                tbase = self._node_base_inline_style(child_css, tag)
                tbase = apply_css_to_style(tbase, child_css, is_block=False)
                runs, a2 = [], []
                self._collect_inline(child, tbase, None, runs, a2, chapter_path, book_rules, False, node_css=child_css)
                p = self._paragraph_from_inline_runs(runs, anc_for_block + a2, 1, bstyle, extra_margins)
                if p is not None:
                    out_blocks.append(p)
                else:
                    pend.extend(anc_for_block + a2)

        flush_buf()
        # Only attach trailing unconsumed anchors to the last emitted block at the chapter root
        if is_root and pend and out_blocks:
            out_blocks[-1].setdefault('anchors', []).extend(pend)
            pend.clear()

    def _collect_pre_runs(self, node, out_runs, anchors_out, tbase, node_css, chapter_path, book_rules):
        """Collect runs inside <pre> preserving raw text, semantic tags, anchors, font-size inheritance, and newlines."""
        for c in node.children:
            if isinstance(c, str):
                if c:
                    out_runs.append({'type': 'text', 'text': c, 'style': clone_style(tbase), 'href': None})
            elif isinstance(c, HTMLNode) and c.tag not in SKIP_CONTENT_TAGS:
                eid = c.attrs.get('id')
                if eid and eid not in anchors_out:
                    anchors_out.append(eid)
                if c.tag == 'a' and c.attrs.get('name') and c.attrs['name'] not in anchors_out:
                    anchors_out.append(c.attrs['name'])
                ccss, cown = self._compute_elem_css(c, book_rules, node_css)
                if ccss and ccss.get('display') == 'none':
                    self._collect_hidden_anchors(c, anchors_out)
                    continue
                if c.tag == 'br':
                    out_runs.append({'type': 'br', 'param': self._intern_style(tbase)})
                else:
                    st = clone_style(tbase)
                    ua_keys = {'font-size', 'font-weight', 'font-style'}
                    if c.tag in ('strong', 'b'):
                        st[7] = ('u8', 3)
                    elif c.tag in ('em', 'i'):
                        st[9] = ('u8', 2)
                    elif c.tag in ('u', 'ins'):
                        st[11] = ('dec', (1, 1))
                        ua_keys.update(('text-decoration', 'text-decoration-line'))
                    elif c.tag in ('s', 'del', 'strike'):
                        st[11] = ('dec', (1, 4))
                        ua_keys.update(('text-decoration', 'text-decoration-line'))
                    st = apply_css_to_style(st, _filter_css_for_ua(ccss, cown, ua_keys), is_block=False)
                    href = (c.attrs.get('href') or '').strip() if c.tag == 'a' else None
                    if href == '#':
                        href = None
                    start_i = len(out_runs)
                    self._collect_pre_runs(c, out_runs, anchors_out, st, ccss, chapter_path, book_rules)
                    if href:
                        for r in out_runs[start_i:]:
                            if r['type'] == 'text':
                                r['href'] = href

    def _margins_from_css(self, child_css):
        tmp = apply_css_to_style({}, child_css, is_block=True)
        return {k: v for k, v in tmp.items() if k in (23, 25, 27, 29)}

    def _node_base_inline_style(self, elem_css, tag):
        d = base_style('text_base')
        inherit_keys = ('color', 'font-size', 'font-style', 'font-weight', 'letter-spacing', 'line-height')
        sub_css = {k: elem_css[k] for k in inherit_keys if k in elem_css}
        if sub_css:
            d = apply_css_to_style(d, sub_css, is_block=False)
        return d

    def _div_block_style(self, container_css):
        b = base_style('div_block')
        keep = {k: v for k, v in (container_css or {}).items() if k in ('text-align', 'margin-left', 'margin-right', 'padding-top', 'padding-bottom', 'line-height', 'text-indent')}
        return apply_css_to_style(b, keep, is_block=True)

    def _is_inline_list(self, list_node, book_rules, parent_css):
        """True for lists styled to run on within a line, e.g. page locators in a book index."""
        css, _ = self._compute_elem_css(list_node, book_rules, parent_css)
        items = [c for c in list_node.children if isinstance(c, HTMLNode) and c.tag == 'li']
        return bool(items) and all(
            self._compute_elem_css(c, book_rules, css)[0].get('display') in INLINE_DISPLAYS for c in items
        )

    def _emit_list(self, list_node, ordered, chapter_path, book_rules, out_blocks, initial_anchors, pend, list_depth, extra_margins, list_css, list_own, in_nav=False):
        try:
            counter = int(list_node.attrs.get('start', 1))
        except (ValueError, TypeError):
            counter = 1

        # Determine list-level default marker type (EPUB 3 <nav> lists default to 'none' unless CSS sets otherwise)
        ol_type_attr = OL_TYPE_ATTR_MAP.get(list_node.attrs.get('type', '')) if ordered else None
        if 'list-style-type' in list_own:
            list_default_lt = list_css['list-style-type']
        elif ol_type_attr:
            list_default_lt = ol_type_attr
        elif in_nav:
            list_default_lt = 'none'
        elif 'list-style-type' in list_css:
            list_default_lt = list_css['list-style-type']
        else:
            list_default_lt = 'decimal' if ordered else 'disc'

        carry_anc = list(initial_anchors) + list(pend)
        pend.clear()

        for child in list_node.children:
            if not isinstance(child, HTMLNode) or child.tag in SKIP_CONTENT_TAGS:
                continue
            if child.tag in ('ul', 'ol'):
                # Direct nested list without wrapping <li>
                nl_css, nl_own = self._compute_elem_css(child, book_rules, list_css)
                if nl_css and nl_css.get('display') == 'none':
                    self._collect_hidden_anchors(child, carry_anc)
                    continue
                self._emit_list(child, child.tag == 'ol', chapter_path, book_rules, out_blocks, carry_anc, pend, list_depth + 1, extra_margins, nl_css, nl_own, in_nav)
                carry_anc = []
                continue
            if child.tag != 'li':
                continue

            li = child
            li_css, li_own = self._compute_elem_css(li, book_rules, list_css)
            li_id = li.attrs.get('id')
            if li_id and li_id not in carry_anc:
                carry_anc.append(li_id)

            if li_css and li_css.get('display') == 'none':
                self._collect_hidden_anchors(li, carry_anc)
                continue

            if ordered and li.attrs.get('value'):
                try:
                    counter = int(li.attrs['value'])
                except ValueError:
                    pass

            bstyle = apply_css_to_style(base_style('li_block'), li_css, is_block=True)
            cur_ml = bstyle.get(29, ('len', (0.0, UNIT_EM)))[1][0]
            indent_em = 1.5 + list_depth * 1.5
            if cur_ml < indent_em:
                bstyle[29] = ('len', (indent_em, UNIT_EM))

            lst_type = li_css['list-style-type'] if 'list-style-type' in li_own else list_default_lt
            marker_text = _format_list_marker(ordered, counter, lst_type)
            counter += 1

            tbase = apply_css_to_style(
                base_style('li_text'),
                {k: li_css[k] for k in ('color', 'font-size', 'font-style', 'font-weight', 'letter-spacing', 'line-height') if k in li_css},
                is_block=False,
            )

            nested_lists = [
                c for c in li.children
                if isinstance(c, HTMLNode) and c.tag in ('ul', 'ol') and not self._is_inline_list(c, book_rules, li_css)
            ]
            view_children = [c for c in li.children if c not in nested_lists]
            holder = type('NodeView', (), {'tag': 'li', 'attrs': li.attrs, 'children': view_children, 'parent': li.parent})()

            # Check if <li> has multiple block children (e.g. multiple <p>s, <pre>, <table>)
            block_kids = [c for c in view_children if isinstance(c, HTMLNode) and (c.tag in FLOW_BLOCK_TAGS or c.tag in ('dl', 'table'))]
            emitted_for_li = False
            if len(block_kids) > 1 or any(c.tag in ('pre', 'table', 'blockquote', 'hr', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6') for c in block_kids):
                li_blocks = []
                li_pend = list(carry_anc)
                carry_anc = []
                li_margins = dict(extra_margins or {})
                li_margins[29] = bstyle[29]
                self._walk_container(holder, chapter_path, li_css, book_rules, li_blocks, li_pend, list_depth + 1, li_margins, in_nav=in_nav, is_root=False)
                if li_blocks:
                    if marker_text and li_blocks[0].get('a') != 11 and li_blocks[0].get('runs') is not None:
                        li_blocks[0]['runs'].insert(0, {'type': 'text', 'text': marker_text, 'style': base_style('li_bullet'), 'href': None})
                    out_blocks.extend(li_blocks)
                    emitted_for_li = True
                if li_pend:
                    carry_anc.extend(li_pend)
            else:
                runs = []
                anc_local = list(carry_anc)
                carry_anc = []
                self._collect_inline_children(holder, li_css, tbase, None, runs, anc_local, chapter_path, book_rules, False, li_css.get('text-transform', ''))
                while runs and runs[-1]['type'] == 'br':
                    runs.pop()
                runs = self._merge_and_clean_runs(runs)
                if _has_visible_content(runs):
                    if marker_text:
                        runs.insert(0, {'type': 'text', 'text': marker_text, 'style': base_style('li_bullet'), 'href': None})
                    bref = self._intern_style(bstyle)
                    out_blocks.append({'a': 1, 'bref': bref, 'runs': runs, 'anchors': anc_local})
                    emitted_for_li = True
                else:
                    carry_anc.extend(anc_local)

            for nl in nested_lists:
                nl_css, nl_own = self._compute_elem_css(nl, book_rules, li_css)
                if nl_css and nl_css.get('display') == 'none':
                    self._collect_hidden_anchors(nl, carry_anc)
                    continue
                self._emit_list(nl, nl.tag == 'ol', chapter_path, book_rules, out_blocks, carry_anc, pend, list_depth + 1, extra_margins, nl_css, nl_own, in_nav)
                carry_anc = []

        if carry_anc:
            for aid in carry_anc:
                if aid not in pend:
                    pend.append(aid)

    def _emit_table(self, table_node, chapter_path, book_rules, out_blocks, initial_anchors, pend, extra_margins, table_css):
        captions = []
        rows = []
        carry_anc = list(initial_anchors) + list(pend)
        pend.clear()

        def collect_table_parts(n, cur_css):
            for c in n.children:
                if not isinstance(c, HTMLNode) or c.tag in SKIP_CONTENT_TAGS:
                    continue
                c_css, _ = self._compute_elem_css(c, book_rules, cur_css)
                cid = c.attrs.get('id')
                if c_css and c_css.get('display') == 'none':
                    if cid and cid not in carry_anc:
                        carry_anc.append(cid)
                    self._collect_hidden_anchors(c, carry_anc)
                    continue
                if c.tag == 'caption':
                    captions.append((c, c_css))
                elif c.tag == 'tr':
                    rows.append((c, c_css))
                elif c.tag in ('thead', 'tbody', 'tfoot', 'table'):
                    if cid and cid not in carry_anc:
                        carry_anc.append(cid)
                    collect_table_parts(c, c_css)

        collect_table_parts(table_node, table_css)

        # Emit <caption> blocks before table rows (preserves caption text, links, and anchors)
        for cap_node, cap_css in captions:
            cap_anc = list(carry_anc)
            carry_anc = []
            cid = cap_node.attrs.get('id')
            if cid and cid not in cap_anc:
                cap_anc.append(cid)
            bstyle = apply_css_to_style(base_style('cap_block'), cap_css, is_block=True)
            tbase = apply_css_to_style(self._node_base_inline_style(cap_css, 'caption'), cap_css, is_block=False)
            runs, a2 = [], []
            self._collect_inline(cap_node, tbase, None, runs, a2, chapter_path, book_rules, False, node_css=cap_css)
            p = self._paragraph_from_inline_runs(runs, cap_anc + a2, 1, bstyle, extra_margins)
            if p is not None:
                out_blocks.append(p)
            else:
                carry_anc.extend(cap_anc + a2)

        tbl_style = apply_css_to_style(base_style('table_block'), table_css, is_block=True)
        tbl_bref = self._intern_style(tbl_style)

        for tr, tr_css in rows:
            anc = list(carry_anc)
            carry_anc = []
            tr_id = tr.attrs.get('id')
            if tr_id and tr_id not in anc:
                anc.append(tr_id)
            runs = []
            cells = [c for c in tr.children if isinstance(c, HTMLNode) and c.tag in ('td', 'th')]
            vis_cell_i = 0
            for cell in cells:
                cell_css, cell_own = self._compute_elem_css(cell, book_rules, tr_css)
                cell_id = cell.attrs.get('id')
                if cell_id and cell_id not in anc:
                    anc.append(cell_id)
                if cell_css and cell_css.get('display') == 'none':
                    self._collect_hidden_anchors(cell, anc)
                    continue
                if vis_cell_i > 0:
                    # Cell gap: extend the previous run when possible instead of spending a chunk per cell
                    if runs and runs[-1]['type'] == 'text' and not runs[-1].get('href'):
                        runs[-1]['text'] += '  '
                    else:
                        runs.append({'type': 'text', 'text': '  ', 'style': base_style('td_text'), 'href': None})
                vis_cell_i += 1
                cstyle = base_style('th_text') if cell.tag == 'th' else base_style('td_text')
                ua_keys = {'font-weight'} if cell.tag == 'th' else set()
                cstyle = apply_css_to_style(cstyle, _filter_css_for_ua(cell_css, cell_own, ua_keys), is_block=False)
                self._collect_inline(cell, cstyle, None, runs, anc, chapter_path, book_rules, False, node_css=cell_css)
            runs = self._merge_and_clean_runs(runs)
            if _has_visible_content(runs):
                out_blocks.append({'a': 1, 'bref': tbl_bref, 'runs': runs, 'anchors': anc})
            else:
                carry_anc.extend(anc)

        if carry_anc:
            for aid in carry_anc:
                if aid not in pend:
                    pend.append(aid)

    # ---------- Chapter -> logical blocks & sections ----------
    def build_all_sections(self):
        book = self.book
        total_spine = len(book.spine)
        idref_mt = {k: (v.get('media_type') or '') for k, v in book.manifest.items()}
        # Track skipped empty spine items (e.g. blank white separator page in page-blanche) so their
        # chapter_target and anchors forward cleanly to the next non-empty section.
        deferred_empty_chapters = []  # list of (chapter_path, list_of_anchor_ids)

        def bind_deferred_empty(sec_idx):
            nonlocal deferred_empty_chapters
            for ep_path, ep_ancs in deferred_empty_chapters:
                self.chapter_target.setdefault(ep_path, (sec_idx, 0))
                for aid in ep_ancs:
                    if aid:
                        self.anchors.setdefault((ep_path, aid), (sec_idx, 0))
                        self.anchors.setdefault(('#global_id#', aid), (sec_idx, 0))
            deferred_empty_chapters = []

        for sp_idx, sp in enumerate(book.spine):
            self.on_progress(sp_idx, total_spine)
            chapter_path = sp['full_path']
            mt = idref_mt.get(sp['idref'], '')
            ext_img = chapter_path.lower().endswith(('.jpg', '.jpeg', '.png', '.gif', '.bmp', '.webp'))
            is_svg_spine = mt == 'image/svg+xml' or chapter_path.lower().endswith('.svg')
            # EPUB 3 allows bitmap/SVG images directly in spine. Never feed raw binary JPEG/PNG bytes into
            # the HTML parser (Boox's own engine emits binary gibberish text on those). Render the image directly.
            if (mt.startswith('image/') or ext_img) and not is_svg_spine:
                res = self.get_body_image_index(chapter_path)
                if not isinstance(res, int):
                    deferred_empty_chapters.append((chapter_path, []))
                    continue
                chapter_title = book.metadata.get('title') or sp['idref']
                bref = self._intern_style(base_style('div_block'))
                chunk_specs = [{'kind': 2, 'img_index': res, 'sref': self.img_block_style_ref, 'href': None}]
                sec_idx = len(self.sections)
                bind_deferred_empty(sec_idx)
                self.sections.append({
                    'id': sp['idref'],
                    'title': chapter_title,
                    'r2_specs': [{'a': 1, 'bref': bref, 'c': 0, 'd': 0, 'e': len(chunk_specs), 'chunks': chunk_specs}],
                    'n8': 1,
                    'n9': len(chunk_specs),
                    'chapter_path': chapter_path,
                })
                self.chapter_target[chapter_path] = (sec_idx, 0)
                self.on_log(f'  Parsed image spine item {sp_idx + 1}/{total_spine} ({posixpath.basename(chapter_path)}): 1 image block')
                continue

            try:
                raw = book.read_bytes(chapter_path)
            except Exception as e:
                self.warnings.append(f'Could not read spine item {chapter_path}: {e}')
                continue
            dom_root, info = parse_xhtml(raw)
            chapter_title = info.get('title') or book.metadata.get('title') or sp['idref']

            ch_rules = self._build_chapter_rule_index(chapter_path, info)

            # Compute <html> and <body> CSS unconditionally (not only when inline style="..." is present!)
            html_css = {}
            if dom_root.tag == 'html':
                html_css, _ = self._compute_elem_css(dom_root, ch_rules, {})

            body_node = None
            for c in dom_root.children:
                if isinstance(c, HTMLNode) and c.tag == 'body':
                    body_node = c
                    break
            if body_node is None:
                body_node = dom_root
                body_css = html_css
            else:
                body_css, _ = self._compute_elem_css(body_node, ch_rules, html_css)

            out_blocks = []
            pend = []
            if body_node.attrs.get('id'):
                pend.append(body_node.attrs['id'])
            self._walk_container(body_node, chapter_path, body_css, ch_rules, out_blocks, pend, 0, None, in_nav=False, is_root=True)

            # Skip documents with nothing visible (blank separator pages, undecodable art). A blank section crashes
            # Picco's paginator, so its anchors are forwarded to the next section instead.
            if not any(b['a'] != 11 for b in out_blocks):
                hr_anchors = [aid for b in out_blocks for aid in b.get('anchors', [])]
                deferred_empty_chapters.append((chapter_path, hr_anchors + list(pend)))
                self.on_log(f'  Skipped empty spine item {sp_idx + 1}/{total_spine} ({posixpath.basename(chapter_path)})')
                continue

            # Convert logical blocks into chunk descriptors (before FlatBuffers serialization so links resolve)
            for blk in out_blocks:
                chunks = []
                if blk.get('is_hr') or blk['a'] == 11:
                    blk['chunk_specs'] = []
                    continue
                for r in blk['runs']:
                    if r['type'] == 'text':
                        sref = self._intern_style(r['style'])
                        for seg in _split_utf8_max(r['text'], MAX_CHUNK_STR_BYTES):
                            if seg:
                                chunks.append({'kind': 4 if r.get('href') else 1, 'text': seg, 'sref': sref, 'href': r.get('href')})
                    elif r['type'] == 'br':
                        chunks.append({'kind': 3, 'param': r.get('param', 0)})
                    elif r['type'] == 'img':
                        chunks.append({'kind': 2, 'img_index': r['img_index'], 'sref': r['img_style_ref'], 'href': r.get('href')})
                    elif r['type'] == 'img_link':
                        chunks.append({'kind': 4, 'img_index': r['img_index'], 'sref': r['img_style_ref'], 'href': r.get('href')})
                blk['chunk_specs'] = chunks

            chapter_first_sec_idx = len(self.sections)
            bind_deferred_empty(chapter_first_sec_idx)
            r2_specs = []
            d_cursor = 0
            for local_p_idx, blk in enumerate(out_blocks):
                for aid in blk.get('anchors', []):
                    if aid:
                        self.anchors[(chapter_path, aid)] = (chapter_first_sec_idx, local_p_idx)
                        self.anchors.setdefault(('#global_id#', aid), (chapter_first_sec_idx, local_p_idx))
                e_count = len(blk['chunk_specs'])
                r2_specs.append({'a': blk['a'], 'bref': blk['bref'], 'c': 0, 'd': d_cursor, 'e': e_count, 'chunks': blk['chunk_specs']})
                d_cursor += e_count

            n8 = len(r2_specs)
            n9 = d_cursor
            self.sections.append({
                'id': sp['idref'],
                'title': chapter_title,
                'r2_specs': r2_specs,
                'n8': n8,
                'n9': n9,
                'chapter_path': chapter_path,
            })
            self.chapter_target[chapter_path] = (chapter_first_sec_idx, 0)
            self.on_log(f'  Parsed chapter {sp_idx + 1}/{total_spine} ({posixpath.basename(chapter_path)}): {len(out_blocks)} blocks')

        self.on_progress(total_spine, total_spine)
        # If trailing empty spine items remained, point them to the last valid section (or synthesize 1 section if book was entirely empty)
        if not self.sections:
            book_title = (book.metadata.get('title') or '').strip() or 'Untitled'
            chunk_specs = [{'kind': 1, 'text': _split_utf8_max(book_title)[0], 'sref': self.ref_text_base, 'href': None}]
            self.sections.append({
                'id': book.spine[0]['idref'] if book.spine else 'sec0',
                'title': book.metadata.get('title') or 'Untitled',
                'r2_specs': [{'a': 1, 'bref': self.ref_text_base, 'c': 0, 'd': 0, 'e': 1, 'chunks': chunk_specs}],
                'n8': 1,
                'n9': 1,
                'chapter_path': book.spine[0]['full_path'] if book.spine else '',
            })
        if deferred_empty_chapters:
            bind_deferred_empty(len(self.sections) - 1)

    @staticmethod
    def _contains_tag(node, target_tag):
        if not isinstance(node, HTMLNode):
            return False
        if node.tag == target_tag:
            return True
        return any(BookConverter._contains_tag(c, target_tag) for c in node.children)

    def _build_chunk_fb(self, chunk, sec_idx, current_chapter_path):
        kind = chunk['kind']
        if kind == 1:
            return schemas.build_text_block(chunk['text'], chunk['sref'])
        if kind == 3:
            return schemas.build_br_block(chunk.get('param', 0))
        if kind == 2:
            return schemas.build_image_block(chunk['img_index'], chunk['sref'])
        if kind == 4:
            lp = 0
            href = chunk['href'] or ''
            target_full, frag = resolve_path(current_chapter_path, href)
            if frag and target_full == current_chapter_path:
                t = self.anchors.get((current_chapter_path, frag))
                if t is not None and t[0] == sec_idx:
                    lp = t[1]
            target_type = 3 if href.lower().startswith(('http:', 'https:', 'mailto:', 'ftp:')) else 1
            if 'img_index' in chunk:
                return schemas.build_image_link_block(chunk['img_index'], chunk['sref'], href, lp, target_type=target_type, sec_idx=sec_idx)
            return schemas.build_link_block(chunk['text'], chunk['sref'], href, lp, target_type=target_type, sec_idx=sec_idx)
        return schemas.build_text_block('', self.ref_text_base)

    # ---------- TOC ----------
    def build_toc_entries(self):
        book = self.book
        title = book.metadata.get('title') or 'Untitled'
        entries = []  # list of (title, href_for_f1, level, sec_idx, para_idx)

        # Entry 0 matches Boox:
        # - NCX source -> (NCX <docTitle> or book title, ncx path rel to OPF, 0, 0, 0)
        # - Nav source -> (heading inside toc <nav> or '', nav path rel to OPF, 0, nav_sec_idx_if_in_spine, 0)
        src_kind = getattr(book, 'toc_source_kind', '')
        src_path = getattr(book, 'toc_source_path', '')
        rel_src = (posixpath.relpath(src_path, book.opf_dir) if book.opf_dir else src_path) if src_path else ''
        if src_kind == 'ncx':
            ncx_title = getattr(book, 'toc_doc_title', '') or title
            entries.append((ncx_title, rel_src, 0, 0, 0))
        elif src_kind == 'nav':
            nav_title = getattr(book, 'toc_nav_title', '')
            nav_sec_i, nav_par_i = self.chapter_target.get(src_path, (0, 0))
            entries.append((nav_title, rel_src, 0, nav_sec_i, nav_par_i))
        else:
            entries.append((title, '', 0, 0, 0))

        nav_default_target = self.chapter_target.get(src_path, (0, 0)) if src_kind == 'nav' else (0, 0)
        for item in book.toc:
            rpath = item['resolved_path']
            frag = item['fragment']
            sec_idx, para_idx = nav_default_target if not rpath else (0, 0)
            if rpath:
                if frag and (rpath, frag) in self.anchors:
                    sec_idx, para_idx = self.anchors[(rpath, frag)]
                elif rpath in self.chapter_target:
                    sec_idx, para_idx = self.chapter_target[rpath]
                elif frag and ('#global_id#', frag) in self.anchors:
                    sec_idx, para_idx = self.anchors[('#global_id#', frag)]
            href_str = item.get('href') or ''  # Boox keeps the source href verbatim
            lvl = max(1, min(65535, int(item.get('level') or 1)))
            entries.append((item['title'] or href_str, href_str, lvl, sec_idx, para_idx))
        return entries

    # ---------- Pack full file ----------
    def build_opub_bytes(self):
        book = self.book
        self.build_all_sections()
        self.on_log(f'Total sections: {len(self.sections)}; interned styles: {len(self.style_reg.blobs)}')

        # Metadata
        md = []
        md.append(('bookId', f'urn:uuid:{uuid.uuid4()}'))
        md.append(('md5sum', hashlib.md5(book.raw_bytes).hexdigest()))
        isbn = book.metadata.get('identifier') or ('urn:opub:' + hashlib.md5(book.raw_bytes).hexdigest()[:16])
        md.append(('isbn', isbn))
        if book.metadata.get('creator'):
            md.append(('creator', book.metadata['creator']))
        if book.metadata.get('publisher'):
            md.append(('publisher', book.metadata['publisher']))
        md.append(('title', book.metadata.get('title') or 'Untitled'))
        md.append(('language', book.metadata.get('language') or 'en'))

        # Cover images (append to f8 AFTER body images)
        cover_idx_map = {}
        cover_path = book.cover_image_path()
        book_cover_gray = None
        if cover_path and book.has_file(cover_path):
            try:
                book_cover_gray = load_fit_gray(book.read_bytes(cover_path), cover_path)
            except Exception as e:
                self.warnings.append(f'Could not decode cover image {cover_path}: {e}')

        def add_f8_image(w, h, pixels, bpp, slot_type):
            idx = len(self.f8_images)
            self.f8_images.append({'w': w, 'h': h, 'pixels': pixels, 'bpp': bpp, 'slot_type': slot_type})
            return idx

        if book_cover_gray is not None:
            ow, oh, og = book_cover_gray
            cover_idx_map['cover-origin'] = add_f8_image(ow, oh, og, 8, 1)
            # Downscale cover thumbnails from the already-fit 480x800 cover-origin (much faster on large covers)
            cover_idx_map['cover-middle'] = add_f8_image(*make_cover_thumb_1bpp(ow, oh, og, 256, 384), bpp=1, slot_type=2)
            cover_idx_map['cover-small'] = add_f8_image(*make_cover_thumb_1bpp(ow, oh, og, 176, 264), bpp=1, slot_type=3)
            cover_idx_map['cover-tiny'] = add_f8_image(*make_cover_thumb_1bpp(ow, oh, og, 128, 192), bpp=1, slot_type=4)

        ow, oh, og = DEFAULT_COVER_ORIGIN
        cover_idx_map['external-cover-origin'] = add_f8_image(ow, oh, og, 8, 1)
        for key, slot_t in [('middle', 2), ('small', 3), ('tiny', 4)]:
            dims_for = {'middle': (256, 384), 'small': (176, 264), 'tiny': (128, 192)}[key]
            pix = DEFAULT_COVER_THUMBS_1BPP[dims_for]
            cover_idx_map[f'external-cover-{key}'] = add_f8_image(dims_for[0], dims_for[1], pix, 1, slot_t)

        for k in ('cover-origin', 'cover-middle', 'cover-small', 'cover-tiny'):
            if k in cover_idx_map:
                md.append((k, str(cover_idx_map[k])))
        for k in ('external-cover-origin', 'external-cover-middle', 'external-cover-small', 'external-cover-tiny'):
            md.append((k, str(cover_idx_map[k])))

        # ---- Serialize sections & layout file ----
        HEADER_SIZE = 256
        file_buf = bytearray(b'\x00' * HEADER_SIZE)

        def align_buf(align):
            pad = (-len(file_buf)) % align
            if pad:
                file_buf.extend(b'\x00' * pad)

        sec_span_entries = []  # (so, ss) of Section descriptor FlatBuffers
        for si, sec in enumerate(self.sections):
            chunk_blobs = []
            for r2 in sec['r2_specs']:
                for c in r2['chunks']:
                    chunk_blobs.append(self._build_chunk_fb(c, si, sec['chapter_path']))

            stream = bytearray()
            r3_pairs = []
            for cb in chunk_blobs:
                pad = (-len(stream)) % 8
                if pad:
                    stream.extend(b'\x00' * pad)
                off = len(stream)
                bsz = len(cb)
                assert bsz % 4 == 0
                r3_pairs.append((off, bsz))
                stream.extend(cb)
            w20 = len(stream)
            assert not r3_pairs or (r3_pairs[-1][0] + r3_pairs[-1][1] == w20)

            r2_bytes = bytearray()
            for r2 in sec['r2_specs']:
                r2_bytes.extend(struct.pack('<5I', r2['a'], r2['bref'], r2['c'], r2['d'], r2['e']))
            w24 = len(r2_bytes)
            assert w24 == 20 * sec['n8']

            w36 = w20 + w24
            w44 = (w36 + 7) & ~7
            w48 = 8 * sec['n9']
            w16 = w44 + w48

            sec_data = bytes(stream) + bytes(r2_bytes) + (b'\x00' * (w44 - w36))
            r3_raw = bytearray()
            for off, bsz in r3_pairs:
                r3_raw.extend(struct.pack('<II', off, bsz))
            sec_data += bytes(r3_raw)
            assert len(sec_data) == w16

            align_buf(8)
            base_abs = len(file_buf)
            assert base_abs % 8 == 0
            file_buf.extend(sec_data)
            so = len(file_buf)
            assert so == base_abs + w16

            sec_fb = schemas.build_section_table(
                sec['id'], sec['title'], base_abs, w16, w20, w24, w36, w44, w48, sec['n8'], sec['n9']
            )
            ss = len(sec_fb)
            file_buf.extend(sec_fb)
            sec_span_entries.append((so, ss))

        # ---- TOC entries + f5 span array ----
        align_buf(4)
        toc_entries = self.build_toc_entries()
        toc_spans = []
        for title_s, href_s, lvl, sec_i, para_i in toc_entries:
            align_buf(4)
            fb_bytes = schemas.build_toc_entry(title_s, href_s, lvl, sec_i, para_i)
            to = len(file_buf)
            file_buf.extend(fb_bytes)
            toc_spans.append((to, len(fb_bytes)))

        align_buf(4)
        t5_off = len(file_buf)
        for so, ss in toc_spans:
            file_buf.extend(struct.pack('<II', so, ss))
        t5_size = len(toc_spans) * 8

        # ---- Styles + f7 span array ----
        align_buf(8)
        style_spans = []
        for blob in self.style_reg.blobs:
            align_buf(8)
            so = len(file_buf)
            file_buf.extend(blob)
            style_spans.append((so, len(blob)))
        align_buf(4)
        st7_off = len(file_buf)
        for so, ss in style_spans:
            file_buf.extend(struct.pack('<II', so, ss))
        st7_size = len(style_spans) * 8

        # ---- Images + f8 span array ----
        align_buf(16)
        img_spans = []
        for im in self.f8_images:
            align_buf(16)
            ib = schemas.build_image_table(im['w'], im['h'], im['pixels'], im['slot_type'], im['bpp'] == 1)
            so = len(file_buf)
            file_buf.extend(ib)
            img_spans.append((so, len(ib)))
        align_buf(4)
        i8_off = len(file_buf)
        for so, ss in img_spans:
            file_buf.extend(struct.pack('<II', so, ss))
        i8_size = len(img_spans) * 8

        # ---- Metadata f4 ----
        align_buf(4)
        meta_fb = schemas.build_metadata_table(md)
        m_off = len(file_buf)
        file_buf.extend(meta_fb)
        m_size = len(meta_fb)

        # ---- Global paragraph index f11 ----
        align_buf(4)
        f11_buf = bytearray()
        for si, sec in enumerate(self.sections):
            for pi in range(sec['n8']):
                f11_buf.extend(struct.pack('<II', si, pi))
        i11_off = len(file_buf)
        file_buf.extend(f11_buf)
        i11_size = len(f11_buf)

        # ---- Section span array f6 ----
        align_buf(4)
        s6_off = len(file_buf)
        for so, ss in sec_span_entries:
            file_buf.extend(struct.pack('<II', so, ss))
        s6_size = len(sec_span_entries) * 8

        # ---- End marker and 16-byte file alignment ----
        align_buf(16)
        file_len = len(file_buf)

        # ---- Build 256-byte root header ----
        header = bytearray(256)
        struct.pack_into('<I', header, 0, 36)  # root table uoffset = 36
        # vtable at byte 8: vtsize=28, tsize=68, 12 u16 field offsets
        fos = [8, 6, 60, 5, 12, 20, 28, 36, 44, 0, 0, 52]
        struct.pack_into('<HH', header, 8, 28, 68)
        for i, fo in enumerate(fos):
            struct.pack_into('<H', header, 12 + 2 * i, fo)
        # root table at byte 36: soffset = 36 - 8 = 28
        struct.pack_into('<i', header, 36, 28)
        # Match Boox's exact root-table inline bytes 40..43 (f3 u8=1 at +5, f1 u8=0 at +6, format byte 0x03 at +7).
        # Picco's loader rejects files when byte 43 is 0 instead of 3 (observed in on-device testing).
        header[40:44] = bytes([0x00, 0x01, 0x00, 0x03])
        header[44:48] = b'BFPE'
        # Spans at root + fo:
        # f4 metadata @ +12 (byte 48), f5 TOC spans @ +20 (byte 56), f6 sections @ +28 (byte 64),
        # f7 styles @ +36 (byte 72), f8 images @ +44 (byte 80), f11 para index @ +52 (byte 88), f2 end @ +60 (byte 96)
        struct.pack_into('<II', header, 48, m_off, m_size)
        struct.pack_into('<II', header, 56, t5_off, t5_size)
        struct.pack_into('<II', header, 64, s6_off, s6_size)
        struct.pack_into('<II', header, 72, st7_off, st7_size)
        struct.pack_into('<II', header, 80, i8_off, i8_size)
        struct.pack_into('<II', header, 88, i11_off, i11_size)
        struct.pack_into('<II', header, 96, file_len, 0)  # f2 end marker

        file_buf[0:256] = header
        assert len(file_buf) == file_len
        return bytes(file_buf)


def convert_epub_to_opub(epub_path, out_path, on_log=None, on_progress=None):
    conv = BookConverter(epub_path, on_log=on_log, on_progress=on_progress)
    try:
        data = conv.build_opub_bytes()
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        # Write-then-rename so an interrupted run never leaves a truncated .opub to copy onto the device
        tmp_path = out_path.with_name(f'.{out_path.name}.{os.getpid()}.part')
        try:
            tmp_path.write_bytes(data)
            os.replace(tmp_path, out_path)
        finally:
            tmp_path.unlink(missing_ok=True)
        return {
            'out_path': str(out_path),
            'size': len(data),
            'warnings': conv.warnings,
            'styles': len(conv.style_reg.blobs),
            'sections': len(conv.sections),
        }
    finally:
        conv.close()
