"""
Pure-Python EPUB reader (OPF, spine, nav/NCX TOC, XHTML tree, CSS and image lookup).
Uses only the Python standard library.
"""
import posixpath
import re
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from html.parser import HTMLParser


def localname(tag):
    if not tag:
        return ''
    if '}' in tag:
        tag = tag.split('}', 1)[1]
    if ':' in tag:
        tag = tag.split(':', 1)[1]
    return tag.lower()


def _strip_leading_dotslash(p):
    while p.startswith('./'):
        p = p[2:]
    return p


def resolve_path(base_file, href):
    """Resolve href relative to base_file (zip-internal posix path), stripping query, keeping fragment separate."""
    if not href:
        return '', ''
    href = href.strip().replace('\\', '/')
    if '#' in href:
        path_part, frag = href.split('#', 1)
    else:
        path_part, frag = href, ''
    frag = urllib.parse.unquote(frag)
    if '?' in path_part:
        path_part = path_part.split('?', 1)[0]
    path_part = urllib.parse.unquote(path_part)
    base_dir = posixpath.dirname(base_file)
    if path_part == '':
        full = base_file
    elif path_part.startswith('/'):
        full = posixpath.normpath(path_part.lstrip('/'))
    else:
        full = posixpath.normpath(posixpath.join(base_dir, path_part))
    return _strip_leading_dotslash(full), frag


VOID_TAGS = {
    'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta',
    'param', 'source', 'track', 'wbr',
}

BLOCK_TAGS = {
    'address', 'article', 'aside', 'blockquote', 'body', 'caption', 'center', 'col',
    'colgroup', 'dd', 'details', 'dialog', 'dir', 'div', 'dl', 'dt', 'fieldset',
    'figcaption', 'figure', 'footer', 'form', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
    'header', 'hgroup', 'hr', 'html', 'li', 'main', 'menu', 'nav', 'ol', 'p', 'pre',
    'section', 'summary', 'table', 'tbody', 'td', 'tfoot', 'th', 'thead', 'tr', 'ul',
}

CLOSES_P = BLOCK_TAGS | {'h1', 'h2', 'h3', 'h4', 'h5', 'h6'}

# Font obfuscation algorithms allowed by EPUB spec (NOT DRM)
FONT_OBFUSCATION_ALGS = {
    'http://www.idpf.org/2008/embedding',
    'http://ns.adobe.com/pdf/enc#rc',
}
FONT_EXTS = ('.ttf', '.otf', '.woff', '.woff2', '.ttc', '.eot')


def _clean_toc_title(s):
    if not s:
        return ''
    # Remove zero-width spaces / BOM that can render as tofu boxes on e-ink fonts
    s = s.replace('\u200b', '').replace('\ufeff', '')
    return re.sub(r'\s+', ' ', s).strip()


class HTMLNode:
    __slots__ = ('tag', 'attrs', 'children', 'parent', '_parent_css', '_inline_css', 'svg_source')

    def __init__(self, tag, attrs=None, parent=None):
        self.tag = tag
        self.attrs = attrs or {}
        self.children = []
        self.parent = parent
        self._parent_css = None
        self._inline_css = None
        self.svg_source = None  # verbatim markup, outermost <svg> only

    def is_elem(self):
        return True


_SVG_SCAN_RE = re.compile(r'<!--.*?-->|<!\[CDATA\[.*?\]\]>|<(/?)(?:[\w.-]+:)?svg\b(?:[^>"\']|"[^"]*"|\'[^\']*\')*>', re.S | re.I)


def _outer_svg_sources(text):
    """Verbatim source of each outermost <svg> element, in document order (the DOM lowercases names, SVG is case-sensitive)."""
    out = []
    depth = start = 0
    for m in _SVG_SCAN_RE.finditer(text):
        tok = m.group(0)
        if tok.startswith('<!'):
            continue
        if m.group(1):
            depth -= 1
            if depth == 0:
                out.append(text[start:m.end()])
            depth = max(0, depth)
        elif tok.endswith('/>'):
            if depth == 0:
                out.append(tok)
        else:
            if depth == 0:
                start = m.start()
            depth += 1
    return out


MAX_DOM_DEPTH = 200


class XHTMLTreeParser(HTMLParser):
    def __init__(self, svg_sources=()):
        super().__init__(convert_charrefs=True)
        self._svg_iter = iter(svg_sources)
        self.root = HTMLNode('#root', {})
        self.stack = [self.root]
        self.in_head = False
        self.head_title_parts = []
        self.head_style_parts = []
        self.head_link_css = []  # raw href strings (non-alternate stylesheets)
        self.head_link_entries = []  # full dicts: {href, rel, title, media}

    def _top(self):
        return self.stack[-1]

    def _pop_until(self, tags, stop_tags=('body', 'html', '#root')):
        for i in range(len(self.stack) - 1, 0, -1):
            t = self.stack[i].tag
            if t in tags:
                del self.stack[i:]
                return True
            if t in stop_tags:
                break
        return False

    @staticmethod
    def _norm_tag(tag):
        tag = tag.lower()
        # Strip XML namespace prefix (e.g. svg:image -> image, xhtml:p -> p, epub:switch -> switch)
        if ':' in tag:
            tag = tag.split(':', 1)[1]
        return tag

    def handle_starttag(self, tag, attrs):
        tag = self._norm_tag(tag)
        ad = {}
        for k, v in attrs:
            k = k.lower()
            if ':' in k and k not in ('xml:lang', 'xml:space'):
                lk = k.split(':', 1)[1]
                if lk not in ad:
                    ad[lk] = v if v is not None else ''
            ad[k] = v if v is not None else ''

        if tag == 'head':
            self.in_head = True
            return
        if tag == 'html':
            # Mark root as 'html' so CSS selectors like `html`, `html body`, `:root` match accurately
            self.root.tag = 'html'
            self.root.attrs.update(ad)
            return
        if tag == 'body':
            self.in_head = False
            n = HTMLNode('body', ad, self.root)
            self.root.children.append(n)
            self.stack = [self.root, n]
            return

        if tag == 'title' and self.in_head:
            self.stack.append(HTMLNode('title', ad, self._top()))
            return

        if tag == 'style':
            # Collect <style> blocks in both <head> and <body>
            n = HTMLNode('style', ad, self._top())
            self.stack.append(n)
            return

        if self.in_head:
            if tag == 'link':
                rel = (ad.get('rel') or '').lower()
                href = ad.get('href')
                title = (ad.get('title') or '').strip()
                media = (ad.get('media') or '').strip()
                rel_tokens = rel.split()
                is_stylesheet = ('stylesheet' in rel_tokens) or (not rel_tokens and bool(href) and href.lower().endswith('.css'))
                if href and is_stylesheet:
                    entry = {'href': href, 'rel': rel, 'title': title, 'media': media}
                    self.head_link_entries.append(entry)
                    if 'alternate' not in rel_tokens:
                        self.head_link_css.append(href)
            return

        # Implicit closing rules (respect HTML scope boundaries)
        if tag in CLOSES_P:
            self._pop_until({'p'})
        if tag == 'li':
            self._pop_until({'li'}, stop_tags=('ul', 'ol', 'menu', 'body', 'html', '#root'))
        if tag in ('dt', 'dd'):
            self._pop_until({'dt', 'dd'}, stop_tags=('dl', 'body', 'html', '#root'))
        if tag == 'tr':
            self._pop_until({'tr'}, stop_tags=('table', 'body', 'html', '#root'))
        if tag in ('td', 'th'):
            self._pop_until({'td', 'th'}, stop_tags=('tr', 'table', 'body', 'html', '#root'))

        while len(self.stack) > 1 and tag in CLOSES_P and self.stack[-1].tag == 'p':
            self.stack.pop()

        # Like browsers, cap tree depth (malformed books can nest unclosed tags thousands deep)
        if len(self.stack) >= MAX_DOM_DEPTH:
            self.stack.pop()
        parent = self._top()
        node = HTMLNode(tag, ad, parent)
        if tag == 'svg' and not any(n.tag == 'svg' for n in self.stack):
            node.svg_source = next(self._svg_iter, None)
        parent.children.append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        nt = self._norm_tag(tag)
        self.handle_starttag(tag, attrs)
        if nt == 'head':
            self.in_head = False
            return
        if nt not in VOID_TAGS:
            if self.stack and self.stack[-1].tag == nt:
                self.stack.pop()

    def handle_endtag(self, tag):
        tag = self._norm_tag(tag)
        if tag == 'head':
            self.in_head = False
            self.stack = [self.root]
            return
        if tag == 'style':
            if self.stack and self.stack[-1].tag == 'style':
                self.stack.pop()
            return
        if self.in_head:
            if self.stack and self.stack[-1].tag == tag:
                self.stack.pop()
            return
        if tag == 'body':
            for i in range(len(self.stack) - 1, 0, -1):
                if self.stack[i].tag == 'body':
                    del self.stack[i:]
                    return
            self.stack = [self.root]
            return
        if tag in VOID_TAGS:
            return
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return
            if tag not in BLOCK_TAGS and self.stack[i].tag in BLOCK_TAGS:
                return

    def handle_data(self, data):
        if not data:
            return
        if '\r' in data:
            data = data.replace('\r\n', '\n').replace('\r', '\n')
        top_tag = self.stack[-1].tag if self.stack else ''
        if top_tag == 'style':
            self.head_style_parts.append(data)
            return
        if self.in_head:
            if top_tag == 'title':
                self.head_title_parts.append(data)
            return
        self._top().children.append(data)

    def unknown_decl(self, data):
        # Handle XML <![CDATA[ ... ]]> sections (e.g. inside <style> or <pre>)
        if data.startswith('CDATA['):
            self.handle_data(data[6:])

    def close(self):
        super().close()


def parse_xhtml(data_bytes):
    """Decode bytes and parse into HTMLNode tree, returning (root, info_dict)."""
    raw = bytes(data_bytes)
    enc = 'utf-8'
    m = re.search(br'encoding=["\']([a-zA-Z0-9-]+)["\']', raw[:256])
    if m:
        enc = m.group(1).decode('ascii', errors='ignore').lower()
    else:
        m2 = re.search(br'charset=["\']?([a-zA-Z0-9-]+)', raw[:1024], re.I)
        if m2:
            enc = m2.group(1).decode('ascii', errors='ignore').lower()
    try:
        text = raw.decode(enc, errors='replace')
    except LookupError:
        text = raw.decode('utf-8', errors='replace')
    # Strip UTF-8 BOM and normalize CRLF / CR line endings to LF (per HTML5 spec)
    if text.startswith('\ufeff'):
        text = text[1:]
    if '\r' in text:
        text = text.replace('\r\n', '\n').replace('\r', '\n')
    p = XHTMLTreeParser(_outer_svg_sources(text) if 'svg' in text else ())
    p.feed(text)
    p.close()
    title = ''.join(p.head_title_parts).strip()
    style_text = '\n'.join(p.head_style_parts)
    return p.root, {
        'title': title,
        'style_css': style_text,
        'link_css': p.head_link_css,
        'link_entries': p.head_link_entries,
    }


def node_text(node, skip_tags=('ol', 'ul')):
    parts = []

    def rec(n):
        if isinstance(n, str):
            parts.append(n)
            return
        if n.tag in skip_tags or n.tag in ('script', 'style'):
            return
        if n.tag == 'br':
            parts.append(' ')
            return
        for c in n.children:
            rec(c)

    rec(node)
    return ''.join(parts)


def _find_first_link_or_span(li_node):
    """Find first <a> (even wrapped inside <p>/<span>) or fallback <span> in <li> without entering nested lists."""
    first_span = None

    def rec(node):
        nonlocal first_span
        for c in node.children:
            if not isinstance(c, HTMLNode):
                continue
            if c.tag in ('ol', 'ul'):
                continue
            if c.tag == 'a':
                return c
            if c.tag == 'span' and first_span is None:
                first_span = c
            found = rec(c)
            if found is not None:
                return found
        return None

    a_node = rec(li_node)
    if a_node is not None:
        return a_node, a_node.attrs.get('href')
    return first_span, None


def _walk_ol(ol_node, level, nav_dir, out):
    for child in ol_node.children:
        if not isinstance(child, HTMLNode) or child.tag != 'li':
            continue
        label_node, href_raw = _find_first_link_or_span(child)
        title = _clean_toc_title(node_text(label_node if label_node is not None else child))
        resolved, frag = ('', '')
        if href_raw:
            base_fake = posixpath.join(nav_dir, '_nav_.xhtml')
            resolved, frag = resolve_path(base_fake, href_raw)
        if title or href_raw:
            out.append({
                'level': level,
                'title': title,
                'href': href_raw or '',
                'resolved_path': resolved,
                'fragment': frag,
            })
        for sub in child.children:
            if isinstance(sub, HTMLNode) and sub.tag == 'ol':
                _walk_ol(sub, level + 1, nav_dir, out)


def _parse_nav(nav_bytes, nav_full_path):
    """Parse EPUB 3 <nav epub:type='toc'> -> (entries, nav_heading_title)."""
    root, _ = parse_xhtml(nav_bytes)
    nav_dir = posixpath.dirname(nav_full_path)
    navs = []

    def find_navs(n):
        if isinstance(n, str):
            return
        if n.tag == 'nav':
            navs.append(n)
        for c in n.children:
            find_navs(c)

    find_navs(root)
    chosen = None
    for n in navs:
        t = (n.attrs.get('epub:type') or n.attrs.get('type') or '').lower()
        if 'toc' in t.split():
            chosen = n
            break
    if chosen is None and navs:
        for n in navs:
            if any(isinstance(c, HTMLNode) and c.tag == 'ol' for c in n.children):
                chosen = n
                break
        if chosen is None:
            chosen = navs[0]

    nav_heading = ''
    out = []
    if chosen is not None:
        # Heading strictly inside the chosen toc <nav> (not from a sibling <nav epub:type="landmarks">)
        for c in chosen.children:
            if isinstance(c, HTMLNode) and c.tag in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6'):
                nav_heading = _clean_toc_title(node_text(c))
                break
            if isinstance(c, HTMLNode) and c.tag == 'header':
                for hc in c.children:
                    if isinstance(hc, HTMLNode) and hc.tag in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6'):
                        nav_heading = _clean_toc_title(node_text(hc))
                        break
                if nav_heading:
                    break
        for c in chosen.children:
            if isinstance(c, HTMLNode) and c.tag == 'ol':
                _walk_ol(c, 1, nav_dir, out)
    return out, nav_heading


def _parse_ncx(ncx_bytes, ncx_full_path):
    """Parse EPUB 2 NCX -> (entries, doc_title, is_prefixed)."""
    raw_text = ncx_bytes.decode('utf-8', errors='replace')
    is_prefixed = bool(re.search(r'<[a-zA-Z_][\w.-]*:navPoint\b', raw_text))
    try:
        root = ET.fromstring(ncx_bytes)
    except ET.ParseError:
        fixed = re.sub(r'&(?!(amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)', '&amp;', raw_text)
        try:
            root = ET.fromstring(fixed.encode('utf-8'))
        except ET.ParseError:
            return [], '', is_prefixed

    doc_title = ''
    for el in root.iter():
        if localname(el.tag) == 'doctitle':
            parts = []
            for t in el.iter():
                if localname(t.tag) == 'text' and t.text:
                    parts.append(t.text)
            doc_title = _clean_toc_title(''.join(parts))
            break

    out = []

    def walk_navmap(parent, level):
        for np in list(parent):
            if localname(np.tag) != 'navpoint':
                continue
            title = ''
            src = ''
            for sub in list(np):
                ln = localname(sub.tag)
                if ln == 'navlabel':
                    for t in sub.iter():
                        if localname(t.tag) == 'text' and t.text:
                            title += t.text
                elif ln == 'content':
                    src = sub.attrib.get('src', '')
            title = _clean_toc_title(title)
            if not src.strip():
                # Boox skips NCX navPoints that have no <content src> (pure grouping headers)
                # and promotes their child navPoints by one level to keep hierarchy flat and linkable.
                walk_navmap(np, level)
                continue
            full, frag = resolve_path(ncx_full_path, src)
            out.append({'level': level, 'title': title, 'href': src, 'resolved_path': full, 'fragment': frag})
            walk_navmap(np, level + 1)

    for el in root.iter():
        if localname(el.tag) == 'navmap':
            walk_navmap(el, 1)
            break
    return out, doc_title, is_prefixed


class EpubBook:
    def __init__(self, path):
        self.path = str(path)
        with open(self.path, 'rb') as f:
            self.raw_bytes = f.read()
        self.zf = zipfile.ZipFile(self.path, 'r')
        self._norm_to_actual = {}
        for name in self.zf.namelist():
            if name.endswith('/'):
                continue
            norm = _strip_leading_dotslash(posixpath.normpath(urllib.parse.unquote(name.replace('\\', '/'))))
            self._norm_to_actual[norm] = name

        self._check_drm()

        # container.xml
        opf_full = None
        try:
            cont = ET.fromstring(self.read_bytes('META-INF/container.xml'))
            for el in cont.iter():
                if localname(el.tag) == 'rootfile':
                    opf_full = el.attrib.get('full-path')
                    break
        except Exception:
            pass
        if not opf_full:
            for norm in self._norm_to_actual:
                if norm.lower().endswith('.opf'):
                    opf_full = norm
                    break
        if not opf_full:
            raise ValueError('Could not find OPF file in EPUB container')
        self.opf_path = _strip_leading_dotslash(posixpath.normpath(opf_full.replace('\\', '/')))
        self.opf_dir = posixpath.dirname(self.opf_path)

        opf_root = ET.fromstring(self.zf.read(self._actual(self.opf_path)))
        self.metadata = self._parse_metadata(opf_root)
        self.manifest, self.cover_meta_id = self._parse_manifest(opf_root)
        self.spine, self.ncx_id = self._parse_spine(opf_root)
        self.css_files = {}  # full_path -> css text
        self._load_css()
        self.toc, self.has_ncx = self._load_toc()
        self._cover_path_cache = None

    def _check_drm(self):
        """Reject DRM-encrypted content files while allowing standard EPUB font obfuscation."""
        if not self.has_file('META-INF/encryption.xml'):
            return
        try:
            enc_root = ET.fromstring(self.read_bytes('META-INF/encryption.xml'))
        except Exception:
            return
        for ed in enc_root.iter():
            if localname(ed.tag) != 'encrypteddata':
                continue
            alg = ''
            uri = ''
            for sub in ed.iter():
                ln = localname(sub.tag)
                if ln == 'encryptionmethod':
                    alg = (sub.attrib.get('Algorithm') or sub.attrib.get('algorithm') or '').strip().lower()
                elif ln == 'cipherreference':
                    uri = (sub.attrib.get('URI') or sub.attrib.get('uri') or '').strip()
            if alg in FONT_OBFUSCATION_ALGS:
                continue
            if uri.lower().endswith(FONT_EXTS):
                continue
            if uri:
                raise ValueError(
                    f'DRM-encrypted EPUB is not supported (encrypted resource: {uri}, algorithm: {alg or "unknown"})'
                )

    def close(self):
        try:
            self.zf.close()
        except Exception:
            pass

    def _actual(self, full_path):
        norm = _strip_leading_dotslash(posixpath.normpath(full_path.replace('\\', '/')))
        if norm in self._norm_to_actual:
            return self._norm_to_actual[norm]
        low = norm.lower()
        for k, v in self._norm_to_actual.items():
            if k.lower() == low:
                return v
        raise KeyError(f'File not found in EPUB zip: {full_path}')

    def has_file(self, full_path):
        try:
            self._actual(full_path)
            return True
        except KeyError:
            return False

    def read_bytes(self, full_path):
        return self.zf.read(self._actual(full_path))

    def _parse_metadata(self, opf_root):
        meta = {'title': '', 'creator': '', 'language': '', 'identifier': '', 'publisher': ''}
        unique_id_attr = opf_root.attrib.get('unique-identifier', '')
        md_node = None
        for el in list(opf_root):
            if localname(el.tag) == 'metadata':
                md_node = el
                break
        if md_node is None:
            md_node = opf_root

        creators = []
        meta_fallbacks = {}
        for el in md_node.iter():
            ln = localname(el.tag)
            txt = (el.text or '').strip()
            if not txt:
                continue
            if ln == 'creator':
                if txt not in creators:
                    creators.append(txt)
            elif ln == 'identifier':
                if unique_id_attr and el.attrib.get('id') == unique_id_attr:
                    meta['identifier'] = txt
                elif not meta['identifier']:
                    meta['identifier'] = txt
            elif ln in ('title', 'language', 'publisher'):
                if not meta[ln]:
                    meta[ln] = txt
            elif ln == 'meta':
                prop = (el.attrib.get('property') or '').strip().lower()
                if prop in ('dcterms:creator', 'dc:creator'):
                    meta_fallbacks.setdefault('creator', []).append(txt)
                elif prop in ('dcterms:publisher', 'dc:publisher') and 'publisher' not in meta_fallbacks:
                    meta_fallbacks['publisher'] = txt
                elif prop in ('dcterms:title', 'dc:title') and 'title' not in meta_fallbacks:
                    meta_fallbacks['title'] = txt

        if creators:
            meta['creator'] = ','.join(creators)
        elif meta_fallbacks.get('creator'):
            uniq_fb = list(dict.fromkeys(meta_fallbacks['creator']))
            meta['creator'] = ','.join(uniq_fb)
        if not meta['publisher'] and meta_fallbacks.get('publisher'):
            meta['publisher'] = meta_fallbacks['publisher']
        if not meta['title'] and meta_fallbacks.get('title'):
            meta['title'] = meta_fallbacks['title']
        return meta

    def _parse_manifest(self, opf_root):
        manifest = {}
        cover_meta_id = None
        for el in opf_root.iter():
            ln = localname(el.tag)
            if ln == 'item':
                iid = el.attrib.get('id', '')
                href = el.attrib.get('href', '')
                full, _ = resolve_path(self.opf_path, href)
                manifest[iid] = {
                    'id': iid,
                    'href': href,
                    'full_path': full,
                    'media_type': el.attrib.get('media-type', '').lower(),
                    'properties': el.attrib.get('properties', '').lower(),
                }
            elif ln == 'meta':
                name = (el.attrib.get('name') or '').lower()
                if name == 'cover':
                    cover_meta_id = el.attrib.get('content')
        return manifest, cover_meta_id

    def _parse_spine(self, opf_root):
        spine = []
        ncx_id = None
        for el in opf_root.iter():
            if localname(el.tag) == 'spine':
                ncx_id = el.attrib.get('toc')
                for sub in list(el):
                    if localname(sub.tag) == 'itemref':
                        idref = sub.attrib.get('idref', '')
                        if idref in self.manifest:
                            it = self.manifest[idref]
                            spine.append({
                                'idref': idref,
                                'full_path': it['full_path'],
                                'orig_href': it['href'],
                                'linear': (sub.attrib.get('linear') or 'yes').lower(),
                            })
        return spine, ncx_id

    def _load_css(self):
        for it in self.manifest.values():
            if it['media_type'] == 'text/css' or it['full_path'].lower().endswith('.css'):
                try:
                    self.css_files[it['full_path']] = self.read_bytes(it['full_path']).decode('utf-8', errors='replace')
                except Exception:
                    pass

    def _load_toc(self):
        has_ncx = False
        ncx_full = None
        if self.ncx_id and self.ncx_id in self.manifest:
            ncx_full = self.manifest[self.ncx_id]['full_path']
            has_ncx = True
        else:
            for it in self.manifest.values():
                if it['media_type'] == 'application/x-dtbncx+xml':
                    ncx_full = it['full_path']
                    has_ncx = True
                    break

        nav_full = None
        nav_item = None
        for it in self.manifest.values():
            if 'nav' in it['properties'].split():
                nav_full = it['full_path']
                nav_item = it
                break

        toc = []
        self.toc_source_path = ''
        self.toc_source_kind = ''
        self.toc_nav_title = ''
        self.toc_doc_title = ''

        ncx_entries, ncx_doc_title, ncx_prefixed = ([], '', False)
        if ncx_full and self.has_file(ncx_full):
            ncx_entries, ncx_doc_title, ncx_prefixed = _parse_ncx(self.read_bytes(ncx_full), ncx_full)

        nav_entries, nav_heading = ([], '')
        if nav_full and self.has_file(nav_full):
            nav_entries, nav_heading = _parse_nav(self.read_bytes(nav_full), nav_full)

        # Match Boox's TOC source selection:
        # - Prefer NAV if NCX is missing/empty, if NCX uses XML namespace prefixes (`<ncx:navPoint>`),
        #   or if NAV item has id="toc" (verified across all 27 dual-TOC IDPF EPUB 3 samples).
        prefer_nav = bool(nav_entries) and (
            not ncx_entries
            or ncx_prefixed
            or (nav_item is not None and nav_item['id'].lower() == 'toc')
        )
        if prefer_nav:
            toc = nav_entries
            self.toc_source_path = nav_full
            self.toc_source_kind = 'nav'
            self.toc_nav_title = nav_heading
        elif ncx_entries:
            toc = ncx_entries
            self.toc_source_path = ncx_full
            self.toc_source_kind = 'ncx'
            self.toc_doc_title = ncx_doc_title
        elif nav_entries:
            toc = nav_entries
            self.toc_source_path = nav_full
            self.toc_source_kind = 'nav'
            self.toc_nav_title = nav_heading
        return toc, has_ncx

    @staticmethod
    def _is_raster_image_item(it):
        mt = it['media_type']
        fp = it['full_path'].lower()
        if mt == 'image/svg+xml' or fp.endswith('.svg'):
            return False
        return mt.startswith('image/') or fp.endswith(('.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp'))

    def cover_image_path(self):
        if self._cover_path_cache is not None:
            return self._cover_path_cache or None
        # 1. properties="cover-image" (raster preferred)
        for it in self.manifest.values():
            if 'cover-image' in it['properties'].split():
                if self.has_file(it['full_path']) and self._is_raster_image_item(it):
                    self._cover_path_cache = it['full_path']
                    return self._cover_path_cache
        # 2. <meta name="cover"> (by manifest id, or fallback by href/path in older EPUB 2 tools)
        if self.cover_meta_id:
            if self.cover_meta_id in self.manifest:
                it = self.manifest[self.cover_meta_id]
                if self.has_file(it['full_path']) and self._is_raster_image_item(it):
                    self._cover_path_cache = it['full_path']
                    return self._cover_path_cache
            else:
                cand, _ = resolve_path(self.opf_path, self.cover_meta_id)
                if cand and self.has_file(cand) and not cand.lower().endswith('.svg'):
                    self._cover_path_cache = cand
                    return self._cover_path_cache
        # 3. spine item whose id/href mentions cover -> first raster image inside
        for s in self.spine:
            if 'cover' in s['idref'].lower() or 'cover' in posixpath.basename(s['full_path']).lower():
                if not s['full_path'].lower().endswith('.svg') and any(
                    s['full_path'].lower().endswith(e) for e in ('.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp')
                ):
                    if self.has_file(s['full_path']):
                        self._cover_path_cache = s['full_path']
                        return self._cover_path_cache
                try:
                    root, _ = parse_xhtml(self.read_bytes(s['full_path']))
                except Exception:
                    continue
                found = self._first_img_in_node(root, s['full_path'])
                if found and self.has_file(found) and not found.lower().endswith('.svg'):
                    self._cover_path_cache = found
                    return found
        # 4. any raster image file with 'cover' in filename
        for it in self.manifest.values():
            base = posixpath.basename(it['full_path']).lower()
            if self._is_raster_image_item(it) and 'cover' in base and self.has_file(it['full_path']):
                self._cover_path_cache = it['full_path']
                return self._cover_path_cache
        self._cover_path_cache = ''
        return None

    @staticmethod
    def _first_img_in_node(node, base_file):
        if isinstance(node, str):
            return None
        if node.tag in ('img', 'image'):
            src = node.attrs.get('src') or node.attrs.get('href') or node.attrs.get('xlink:href')
            if src and not src.strip().lower().startswith('data:'):
                full, _ = resolve_path(base_file, src)
                return full
        for c in node.children:
            r = EpubBook._first_img_in_node(c, base_file)
            if r:
                return r
        return None
