"""
Lightweight CSS parser and selector matcher (pure Python stdlib).

Supports typical EPUB stylesheets: tag/class/id selectors, attribute selectors
(including namespaced epub|type), :not(), structural pseudo-classes, descendant/child/sibling
combinators, @media evaluation for Picco 480x800 portrait display, @import extraction,
specificity, cascade, inheritance, and indexed rule lookup.
"""
import re

COMMENT_RE = re.compile(r'/\*.*?\*/', re.S)
IMPORT_RE = re.compile(
    r'@import\s+(?:url\(\s*(?:"([^"]*)"|\'([^\']*)\'|([^)\s]+))\s*\)|"([^"]*)"|\'([^\']*)\')([^;]*);',
    re.I,
)

# Default viewport dimensions for BOOX Picco (480x800 portrait @ 96 dpi)
DEFAULT_VIEWPORT_W = 480.0
DEFAULT_VIEWPORT_H = 800.0

LIST_STYLE_TYPES = (
    'none', 'disc', 'circle', 'square', 'decimal', 'decimal-leading-zero',
    'lower-alpha', 'upper-alpha', 'lower-latin', 'upper-latin',
    'lower-roman', 'upper-roman',
)


def extract_css_imports(text):
    """Return list of (href, media_query) from @import statements in a stylesheet."""
    text = COMMENT_RE.sub('', text or '')
    out = []
    for m in IMPORT_RE.finditer(text):
        href = next((g for g in m.groups()[:5] if g is not None), '').strip()
        media = (m.group(6) or '').strip()
        if href:
            out.append((href, media))
    return out


def _parse_media_len_px(val_str):
    m = re.match(r'^(\d+(?:\.\d+)?|\.\d+)\s*(px|em|rem|pt|cm|mm|in)?$', val_str.strip().lower())
    if not m:
        return None
    v = float(m.group(1))
    u = m.group(2) or 'px'
    if u == 'px':
        return v
    if u in ('em', 'rem'):
        return v * 16.0
    if u == 'pt':
        return v * (96.0 / 72.0)
    if u == 'in':
        return v * 96.0
    if u == 'cm':
        return v * (96.0 / 2.54)
    if u == 'mm':
        return v * (96.0 / 25.4)
    return None


def matches_media_query(query, width=DEFAULT_VIEWPORT_W, height=DEFAULT_VIEWPORT_H):
    """Evaluate a CSS media query list for a 480x800 portrait light-mode e-ink screen."""
    q = (query or '').strip()
    if not q:
        return True
    # Comma-separated media query list: matches if ANY item matches
    for item in q.split(','):
        part = item.strip().lower()
        if not part:
            continue
        neg = False
        if part.startswith('not '):
            neg = True
            part = part[4:].strip()
        elif part.startswith('only '):
            part = part[5:].strip()

        ok = True
        # Check media type if present before first '('
        lead = part.split('(', 1)[0].strip()
        if lead:
            # Strip trailing 'and'
            mtype = lead.split()[0]
            if mtype not in ('all', 'screen', 'and'):
                # Skip print, speech, aural, tv, braille, embossed, projection, tty, amzn-mobi, amzn-kf8, etc.
                ok = False

        if ok:
            for fm in re.finditer(r'\(([^)]+)\)', part):
                expr = fm.group(1).strip()
                if ':' in expr:
                    fk, fv = [x.strip() for x in expr.split(':', 1)]
                    if fk in ('min-width', 'min-device-width'):
                        px = _parse_media_len_px(fv)
                        if px is not None and width < px:
                            ok = False
                            break
                    elif fk in ('max-width', 'max-device-width'):
                        px = _parse_media_len_px(fv)
                        if px is not None and width > px:
                            ok = False
                            break
                    elif fk in ('min-height', 'min-device-height'):
                        px = _parse_media_len_px(fv)
                        if px is not None and height < px:
                            ok = False
                            break
                    elif fk in ('max-height', 'max-device-height'):
                        px = _parse_media_len_px(fv)
                        if px is not None and height > px:
                            ok = False
                            break
                    elif fk == 'orientation':
                        cur_ori = 'portrait' if height >= width else 'landscape'
                        if fv != cur_ori:
                            ok = False
                            break
                    elif fk == 'prefers-color-scheme':
                        if fv == 'dark':
                            ok = False
                            break
                else:
                    if expr in ('color',):
                        pass  # allow generic (color)
                    elif expr in ('amzn-mobi', 'amzn-kf8'):
                        ok = False
                        break

        if neg:
            ok = not ok
        if ok:
            return True
    return False


def _split_tokens_paren_aware(val):
    toks = []
    cur = []
    depth = 0
    quote = None
    for ch in val:
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
            cur.append(ch)
            continue
        if ch == '(':
            depth += 1
            cur.append(ch)
        elif ch == ')':
            depth = max(0, depth - 1)
            cur.append(ch)
        elif ch.isspace() and depth == 0:
            if cur:
                toks.append(''.join(cur))
                cur = []
        else:
            cur.append(ch)
    if cur:
        toks.append(''.join(cur))
    return toks


def parse_declarations(block):
    props = {}
    # Split on ';' not inside parentheses or quotes
    parts = []
    cur = []
    depth = 0
    quote = None
    for ch in block:
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
            cur.append(ch)
            continue
        if ch == '(':
            depth += 1
        elif ch == ')' and depth > 0:
            depth -= 1
        if ch == ';' and depth == 0:
            parts.append(''.join(cur))
            cur = []
        else:
            cur.append(ch)
    if cur:
        parts.append(''.join(cur))

    for part in parts:
        if ':' not in part:
            continue
        k, v = part.split(':', 1)
        k = k.strip().lower()
        v = v.strip()
        if not k or not v:
            continue
        # Strip !important (kept as high priority via '!' prefix marker)
        imp = False
        m_imp = re.search(r'!\s*important\s*$', v, re.I)
        if m_imp:
            v = v[:m_imp.start()].strip()
            imp = True
        if not v:
            continue
        pk = '!' if imp else ''

        if k in ('margin', 'padding'):
            toks = _split_tokens_paren_aware(v)
            if 1 <= len(toks) <= 4:
                if len(toks) == 1:
                    t_ = r_ = b_ = l_ = toks[0]
                elif len(toks) == 2:
                    t_, b_ = toks[0], toks[0]
                    r_, l_ = toks[1], toks[1]
                elif len(toks) == 3:
                    t_, r_, b_, l_ = toks[0], toks[1], toks[2], toks[1]
                else:
                    t_, r_, b_, l_ = toks[0], toks[1], toks[2], toks[3]
                props[f'{pk}{k}-top'] = t_
                props[f'{pk}{k}-right'] = r_
                props[f'{pk}{k}-bottom'] = b_
                props[f'{pk}{k}-left'] = l_
                continue

        if k == 'font':
            # Parse CSS `font` shorthand: [style] [variant] [weight] size[/line-height] family
            # Note: do NOT use `\b` after `%` because `%` is non-word!
            m_fs = re.search(
                r'(?:^|[\s])(\d+(?:\.\d+)?(?:px|em|rem|%|pt|pc|cm|mm|in)|xx-small|x-small|small|medium|large|x-large|xx-large|smaller|larger)(?:\s*/\s*([^\s,]+))?(?=[\s,;]|$)',
                v,
                re.I,
            )
            if m_fs:
                props[f'{pk}font-size'] = m_fs.group(1)
                if m_fs.group(2):
                    props[f'{pk}line-height'] = m_fs.group(2)
                prefix_part = v[:m_fs.start()].lower()
                if 'italic' in prefix_part:
                    props[f'{pk}font-style'] = 'italic'
                elif 'oblique' in prefix_part:
                    props[f'{pk}font-style'] = 'oblique'
                m_fw = re.search(r'\b(bold|bolder|lighter|[1-9]00)\b', prefix_part)
                if m_fw:
                    props[f'{pk}font-weight'] = m_fw.group(1)
            else:
                vl = v.lower()
                if 'italic' in vl:
                    props[f'{pk}font-style'] = 'italic'
                elif 'oblique' in vl:
                    props[f'{pk}font-style'] = 'oblique'

        if k == 'list-style':
            val_toks = v.lower().split()
            for lt in LIST_STYLE_TYPES:
                if lt in val_toks:
                    props[f'{pk}list-style-type'] = lt
                    break

        props[f'{pk}{k}'] = v
    return props


def _extract_blocks(text):
    """Yield (prelude, body) for each CSS rule block at top level, honoring quotes and @media."""
    i = 0
    n = len(text)
    while i < n:
        while i < n and (text[i].isspace() or text[i] == ';'):
            i += 1
        if i >= n:
            break
        if text[i] == '}':
            i += 1
            continue

        # Scan for next top-level '{' or ';' outside quotes/parens
        j = i
        quote = None
        found_char = None
        while j < n:
            ch = text[j]
            if quote:
                if ch == '\\' and j + 1 < n:
                    j += 2
                    continue
                if ch == quote:
                    quote = None
                j += 1
                continue
            if ch in ('"', "'"):
                quote = ch
                j += 1
                continue
            if ch in ('{', ';'):
                found_char = ch
                break
            j += 1

        if found_char is None:
            break
        if found_char == ';':
            # At-rule statement like @import, @charset, @namespace
            i = j + 1
            continue

        brace = j
        prelude = text[i:brace].strip()

        # Find matching closing '}' respecting quotes and escapes
        depth = 1
        k = brace + 1
        quote = None
        while k < n and depth > 0:
            ch = text[k]
            if quote:
                if ch == '\\' and k + 1 < n:
                    k += 2
                    continue
                if ch == quote:
                    quote = None
            elif ch in ('"', "'"):
                quote = ch
            elif ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
            k += 1
        body = text[brace + 1 : k - 1]
        i = k

        low = prelude.lower()
        if low.startswith('@media'):
            mq = prelude[6:].strip()
            if matches_media_query(mq):
                for sub in _extract_blocks(body):
                    yield sub
        elif low.startswith('@supports'):
            for sub in _extract_blocks(body):
                yield sub
        elif low.startswith('@'):
            continue  # @font-face, @page, @keyframes etc.
        else:
            yield prelude, body


def parse_css(text):
    """Return list of (selector_group_list, props_dict) rules."""
    text = COMMENT_RE.sub('', text or '')
    rules = []
    for prelude, body in _extract_blocks(text):
        props = parse_declarations(body)
        if not props:
            continue
        sels = []
        for s in _split_selector_group(prelude):
            sl = s.strip()
            if not sl:
                continue
            low = sl.lower()
            if '::' in low or re.search(r':(before|after|first-letter|first-line|selection)\b', low):
                continue
            sels.append(sl)
        if sels:
            rules.append((sels, props))
    return rules


def _split_selector_group(prelude):
    parts = []
    cur = []
    depth_b = 0
    depth_p = 0
    quote = None
    for ch in prelude:
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
            cur.append(ch)
            continue
        if ch == '[':
            depth_b += 1
        elif ch == ']':
            depth_b = max(0, depth_b - 1)
        elif ch == '(':
            depth_p += 1
        elif ch == ')':
            depth_p = max(0, depth_p - 1)
        if ch == ',' and depth_b == 0 and depth_p == 0:
            parts.append(''.join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if cur:
        s = ''.join(cur).strip()
        if s:
            parts.append(s)
    return parts


def _read_balanced_parens(s, start_idx):
    """Given s[start_idx] == '(', return (inner_str, end_idx_exclusive) or (None, -1)."""
    depth = 0
    quote = None
    j = start_idx
    n = len(s)
    while j < n:
        ch = s[j]
        if quote:
            if ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
        elif ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
            if depth == 0:
                return s[start_idx + 1 : j], j + 1
        j += 1
    return None, -1


def _parse_compound(comp):
    """
    Parse one compound selector like 'p.foo#bar[data-x="1"]:not(.baz)' into a matcher spec.
    STRICT rule: any unrecognized or malformed token returns None so the whole selector is rejected
    (never silently dropped, which would turn narrow selectors into match-all selectors).
    Returns (tag, classes, id_val, attrs, pseudos) or None.
    """
    tag = None
    classes = []
    id_val = None
    attrs = []
    pseudos = []
    i = 0
    n = len(comp)
    # Leading tag or universal selector (*), possibly with namespace prefix (epub|p)
    m = re.match(r'^(\*|[\w-]+)(?:\|(\*|[\w-]+))?', comp)
    if m and not (m.group(0).startswith(':')):
        raw_t = m.group(2) if m.group(2) is not None else m.group(1)
        t = raw_t.lower()
        if t != '*':
            tag = t
        i = m.end()
    while i < n:
        ch = comp[i]
        if ch == '.':
            m = re.match(r'^\.([\w-]+)', comp[i:])
            if not m:
                return None
            classes.append(m.group(1))
            i += m.end()
        elif ch == '#':
            m = re.match(r'^#([\w-]+)', comp[i:])
            if not m:
                return None
            id_val = m.group(1)
            i += m.end()
        elif ch == '[':
            j = i + 1
            q = None
            end = -1
            while j < n:
                cj = comp[j]
                if q:
                    if cj == q:
                        q = None
                elif cj in ('"', "'"):
                    q = cj
                elif cj == ']':
                    end = j
                    break
                j += 1
            if end == -1:
                return None
            body = comp[i + 1 : end].strip()
            am = re.match(
                r'^([\w|:-]+)\s*(?:([~|^$*]?=)\s*(["\'])(.*?)\3|([~|^$*]?=)\s*([^\s"\'\]]+))?\s*(?:([iIsS]))?$',
                body,
            )
            if not am:
                return None
            aname = am.group(1).lower().replace('|', ':')
            aop = am.group(2) or am.group(5)
            aval = am.group(4) if am.group(4) is not None else am.group(6)
            ci_flag = (am.group(7) or '').lower() == 'i'
            attrs.append((aname, aop, aval, ci_flag))
            i = end + 1
        elif ch == ':':
            if comp[i:i + 2] == '::':
                return None
            m = re.match(r'^:([\w-]+)', comp[i:])
            if not m:
                return None
            pname = m.group(1).lower()
            next_i = i + m.end()
            parg = None
            if next_i < n and comp[next_i] == '(':
                parg, next_i = _read_balanced_parens(comp, next_i)
                if parg is None:
                    return None
            if pname in ('first-child', 'last-child', 'only-child', 'first-of-type', 'last-of-type', 'only-of-type', 'empty', 'root'):
                if parg is not None:
                    return None
                pseudos.append((pname, None))
            elif pname in ('nth-child', 'nth-of-type', 'nth-last-child', 'nth-last-of-type'):
                if parg is None:
                    return None
                expr = parg.strip().lower()
                if not re.match(r'^(?:odd|even|[+-]?\d+|[+-]?(?:\d+)?n(?:\s*[+-]\s*\d+)?)$', expr):
                    return None
                pseudos.append((pname, expr))
            elif pname in ('link', 'any-link'):
                if parg is not None:
                    return None
                pseudos.append(('link', None))
            elif pname == 'lang':
                if not parg:
                    return None
                pseudos.append(('lang', parg.strip().strip('"\'')))
            elif pname == 'not':
                if not parg or not parg.strip():
                    return None
                neg_specs = []
                for sub_sel in _split_selector_group(parg):
                    sub_s = sub_sel.strip()
                    if not sub_s:
                        continue
                    # Support compound selector inside :not(...)
                    sub_comp = _parse_compound(sub_s)
                    if sub_comp is None:
                        return None
                    neg_specs.append(sub_comp)
                if not neg_specs:
                    return None
                pseudos.append(('not', neg_specs))
            else:
                # :hover, :visited, :active, :focus, :target, etc. -> reject rather than match broadly
                return None
            i = next_i
        else:
            return None
    return (tag, classes, id_val, attrs, pseudos)


def _tokenize_complex(sel):
    """Split selector into list of (combinator, compound_str). First has combinator None."""
    tokens = []
    i = 0
    n = len(sel)
    comb = None
    cur = []
    depth = 0
    quote = None
    while i < n:
        ch = sel[i]
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            cur.append(ch)
            i += 1
            continue
        if ch in '[(':
            depth += 1
            cur.append(ch)
            i += 1
            continue
        if ch in '])':
            depth = max(0, depth - 1)
            cur.append(ch)
            i += 1
            continue
        if depth == 0:
            if ch in '>+~':
                if cur:
                    tokens.append((comb, ''.join(cur).strip()))
                    cur = []
                comb = ch
                i += 1
                while i < n and sel[i].isspace():
                    i += 1
                continue
            if ch.isspace():
                if cur:
                    tokens.append((comb, ''.join(cur).strip()))
                    cur = []
                    comb = ' '
                elif comb is None:
                    comb = ' '
                while i < n and sel[i].isspace():
                    i += 1
                if i < n and sel[i] in '>+~':
                    comb = sel[i]
                    i += 1
                    while i < n and sel[i].isspace():
                        i += 1
                continue
        cur.append(ch)
        i += 1
    if cur:
        tokens.append((comb, ''.join(cur).strip()))
    tokens = [(c, s) for (c, s) in tokens if s]
    return tokens


def _element_siblings(elem, of_type=False):
    p = getattr(elem, 'parent', None)
    if p is None or not hasattr(p, 'children'):
        return [elem]
    sibs = [c for c in p.children if hasattr(c, 'tag') and not str(c.tag).startswith('#')]
    if of_type:
        sibs = [s for s in sibs if s.tag == elem.tag]
    return sibs or [elem]


def _matches_nth(idx, expr):
    """1-based index against CSS An+B / odd / even / integer expression."""
    e = expr.replace(' ', '')
    if e == 'odd':
        return idx % 2 == 1
    if e == 'even':
        return idx % 2 == 0
    m = re.match(r'^([+-]?\d*)n(?:([+-]\d+))?$|^([+-]?\d+)$', e)
    if not m:
        return False
    if m.group(3) is not None:
        return idx == int(m.group(3))
    a_s = m.group(1)
    a = -1 if a_s == '-' else (1 if a_s in ('', '+') else int(a_s))
    b = int(m.group(2)) if m.group(2) else 0
    if a == 0:
        return idx == b
    return (idx - b) * a >= 0 and (idx - b) % a == 0


def _matches_compound(elem, spec):
    if elem is None or not hasattr(elem, 'tag'):
        return False
    tag, classes, id_val, attrs = spec[:4]
    pseudos = spec[4] if len(spec) > 4 else []
    if tag is not None:
        et = elem.tag.lower()
        if et != tag and not (tag == 'html' and et == '#root'):
            return False
    if classes:
        el_classes = (elem.attrs.get('class') or '').split()
        for c in classes:
            if c not in el_classes:
                return False
    if id_val is not None and elem.attrs.get('id') != id_val:
        return False
    for attr_tup in attrs:
        aname, aop, aval = attr_tup[0], attr_tup[1], attr_tup[2]
        ci = attr_tup[3] if len(attr_tup) > 3 else False
        avalue = elem.attrs.get(aname)
        if avalue is None and ':' in aname:
            avalue = elem.attrs.get(aname.split(':', 1)[1])
        if avalue is None:
            return False
        if aop is None:
            continue
        if ci and aval is not None:
            av_cmp, target_cmp = avalue.lower(), aval.lower()
        else:
            av_cmp, target_cmp = avalue, aval
        if aop == '=' and av_cmp != target_cmp:
            return False
        if aop == '~=' and target_cmp not in av_cmp.split():
            return False
        if aop == '|=' and not (av_cmp == target_cmp or av_cmp.startswith(target_cmp + '-')):
            return False
        if aop == '^=' and not av_cmp.startswith(target_cmp):
            return False
        if aop == '$=' and not av_cmp.endswith(target_cmp):
            return False
        if aop == '*=' and target_cmp not in av_cmp:
            return False
    for pname, parg in pseudos:
        if pname == 'link':
            if elem.tag != 'a' or not elem.attrs.get('href'):
                return False
        elif pname == 'root':
            if elem.tag not in ('html', '#root'):
                return False
        elif pname == 'empty':
            for ch in getattr(elem, 'children', []):
                if hasattr(ch, 'tag') or (isinstance(ch, str) and ch != ''):
                    return False
        elif pname == 'lang':
            cur = elem
            found_lang = None
            while cur is not None and hasattr(cur, 'attrs'):
                lv = cur.attrs.get('xml:lang') or cur.attrs.get('lang')
                if lv:
                    found_lang = lv.lower()
                    break
                cur = getattr(cur, 'parent', None)
            if found_lang is None or not found_lang.startswith((parg or '').lower()):
                return False
        elif pname == 'not':
            if any(_matches_compound(elem, ns) for ns in parg):
                return False
        else:
            sibs = _element_siblings(elem, of_type=('of-type' in pname))
            if not sibs:
                return False
            try:
                pos_from_start = [i for i, s in enumerate(sibs) if s is elem][0] + 1
            except IndexError:
                return False
            if pname == 'first-child' or pname == 'first-of-type':
                if pos_from_start != 1:
                    return False
            elif pname == 'last-child' or pname == 'last-of-type':
                if pos_from_start != len(sibs):
                    return False
            elif pname == 'only-child' or pname == 'only-of-type':
                if len(sibs) != 1:
                    return False
            elif pname == 'nth-child' or pname == 'nth-of-type':
                if not _matches_nth(pos_from_start, parg):
                    return False
            elif pname == 'nth-last-child' or pname == 'nth-last-of-type':
                if not _matches_nth(len(sibs) - pos_from_start + 1, parg):
                    return False
            else:
                return False
    return True


def _compound_specificity(spec):
    tag, classes, id_val, attrs, pseudos = spec
    ids = 1 if id_val is not None else 0
    cls = len(classes) + len(attrs)
    tags = 1 if tag is not None else 0
    for pname, parg in pseudos:
        if pname == 'not':
            # CSS Selectors spec: specificity of :not(S) is the max specificity of S
            best = (0, 0, 0)
            for ns in parg:
                sp = _compound_specificity(ns)
                if sp > best:
                    best = sp
            ids += best[0]
            cls += best[1]
            tags += best[2]
        else:
            cls += 1
    return (ids, cls, tags)


_SEL_COMPILE_CACHE = {}


def _compile_selector(selector):
    """Pre-parse selector string into (specs, specificity) once; cache result (or None if invalid/unsupported)."""
    if selector in _SEL_COMPILE_CACHE:
        return _SEL_COMPILE_CACHE[selector]
    tokens = _tokenize_complex(selector)
    res = None
    if tokens:
        specs = []
        ok = True
        for comb, comp_str in tokens:
            spec = _parse_compound(comp_str)
            if spec is None:
                ok = False
                break
            specs.append((comb, spec))
        if ok and specs:
            id_cnt = cls_cnt = tag_cnt = 0
            for _, s in specs:
                a, b, c = _compound_specificity(s)
                id_cnt += a
                cls_cnt += b
                tag_cnt += c
            res = (specs, (id_cnt, cls_cnt, tag_cnt))
    if len(_SEL_COMPILE_CACHE) > 50000:
        _SEL_COMPILE_CACHE.clear()
    _SEL_COMPILE_CACHE[selector] = res
    return res


def _matches_compiled(elem, specs):
    if not _matches_compound(elem, specs[-1][1]):
        return False

    def prev_element_siblings(node):
        p = getattr(node, 'parent', None)
        if p is None or not hasattr(p, 'children'):
            return []
        out = []
        for ch in p.children:
            if ch is node:
                break
            if hasattr(ch, 'tag') and not str(ch.tag).startswith('#'):
                out.append(ch)
        return out

    def rec(right_idx, node):
        if right_idx == 0:
            return True
        comb_before_right = specs[right_idx][0]
        target_spec = specs[right_idx - 1][1]
        if comb_before_right == '>':
            p = getattr(node, 'parent', None)
            if p is not None and hasattr(p, 'tag') and _matches_compound(p, target_spec):
                return rec(right_idx - 1, p)
            return False
        if comb_before_right in ('+', '~'):
            prev_sibs = prev_element_siblings(node)
            if comb_before_right == '+':
                return bool(prev_sibs) and _matches_compound(prev_sibs[-1], target_spec) and rec(right_idx - 1, prev_sibs[-1])
            for ps in reversed(prev_sibs):
                if _matches_compound(ps, target_spec) and rec(right_idx - 1, ps):
                    return True
            return False
        # descendant ' ' or default
        p = getattr(node, 'parent', None)
        while p is not None and hasattr(p, 'tag'):
            if _matches_compound(p, target_spec):
                if rec(right_idx - 1, p):
                    return True
            p = getattr(p, 'parent', None)
        return False

    return rec(len(specs) - 1, elem)


def matches_selector(elem, selector):
    compiled = _compile_selector(selector)
    if compiled is None:
        return None
    specs, spec_tuple = compiled
    if _matches_compiled(elem, specs):
        return spec_tuple
    return None


class CSSRuleIndex:
    """Fast bucketed index over parsed CSS rules (buckets by rightmost id/class/tag/universal)."""

    def __init__(self, rules):
        self.by_id = {}
        self.by_class = {}
        self.by_tag = {}
        self.universal = []
        self.count = len(rules)
        for order, (sels, props) in enumerate(rules):
            # Pre-split props into (is_imp, prop_name, value) once
            items = []
            for k, v in props.items():
                if k.startswith('!'):
                    items.append((1, k[1:], v))
                else:
                    items.append((0, k, v))
            if not items:
                continue
            for sel in sels:
                compiled = _compile_selector(sel)
                if compiled is None:
                    continue
                specs, spec_tuple = compiled
                entry = (order, specs, spec_tuple, items)
                last_spec = specs[-1][1]
                tag, classes, id_val = last_spec[0], last_spec[1], last_spec[2]
                if id_val is not None:
                    self.by_id.setdefault(id_val, []).append(entry)
                elif classes:
                    self.by_class.setdefault(classes[0], []).append(entry)
                elif tag is not None:
                    self.by_tag.setdefault(tag, []).append(entry)
                else:
                    self.universal.append(entry)

    def candidates_for(self, elem):
        out = []
        if self.universal:
            out.extend(self.universal)
        et = elem.tag.lower()
        t_list = self.by_tag.get(et)
        if t_list:
            out.extend(t_list)
        if et == '#root':
            h_list = self.by_tag.get('html')
            if h_list:
                out.extend(h_list)
        cls_str = elem.attrs.get('class')
        if cls_str:
            for c in cls_str.split():
                c_list = self.by_class.get(c)
                if c_list:
                    out.extend(c_list)
        eid = elem.attrs.get('id')
        if eid:
            i_list = self.by_id.get(eid)
            if i_list:
                out.extend(i_list)
        return out


INHERITED_CSS_KEYS = (
    'color', 'font-size', 'font-style', 'font-weight', 'line-height',
    'text-align', 'letter-spacing', 'text-indent', 'text-transform', 'list-style-type',
)


def compute_css_with_own(elem, rules, parent_css=None, inherited_keys=INHERITED_CSS_KEYS):
    """
    Compute (merged_css_dict, own_keys_set) for an element given parent's CSS and rules (list or CSSRuleIndex).
    `own_keys_set` lists CSS properties explicitly declared by author rules or inline style on `elem` itself
    (as opposed to inherited from ancestors), so UA element defaults (e.g. <h1> size, <strong> bold, <a> blue)
    can take precedence over inherited ancestor properties while still yielding to author rules on `elem`.
    """
    if parent_css is None:
        parent_css = getattr(elem, '_parent_css', None) or {}
    inherited = {k: parent_css[k] for k in inherited_keys if k in parent_css}

    matched = []  # (is_important, specificity_tuple, order, prop, value)
    if isinstance(rules, CSSRuleIndex):
        for order, specs, spec_tuple, items in rules.candidates_for(elem):
            if _matches_compiled(elem, specs):
                for imp, kk, v in items:
                    matched.append((imp, spec_tuple, order, kk, v))
        next_order = rules.count
    else:
        next_order = 0
        for sels, props in rules:
            best_spec = None
            for s in sels:
                sp = matches_selector(elem, s)
                if sp is not None and (best_spec is None or sp > best_spec):
                    best_spec = sp
            if best_spec is not None:
                for k, v in props.items():
                    imp = 1 if k.startswith('!') else 0
                    kk = k[1:] if imp else k
                    matched.append((imp, best_spec, next_order, kk, v))
            next_order += 1

    # Inline style attribute (highest priority besides !important)
    inline_css = getattr(elem, '_inline_css', None) or {}
    for k, v in inline_css.items():
        imp = 1 if k.startswith('!') else 0
        kk = k[1:] if imp else k
        matched.append((imp, (1000, 0, 0), next_order, kk, v))
        next_order += 1

    if not matched:
        return inherited, set()

    matched.sort(key=lambda x: (x[0], x[1], x[2]))
    out = dict(inherited)
    own_keys = set()
    for _, _, _, k, v in matched:
        own_keys.add(k)
        if isinstance(v, str) and v.strip().lower() == 'inherit':
            if k in parent_css:
                out[k] = parent_css[k]
            else:
                out.pop(k, None)
        else:
            out[k] = v
    return out, own_keys


def compute_css_for(elem, rules, parent_css=None, inherited_keys=INHERITED_CSS_KEYS):
    """Compute merged CSS property dict for an element given parent's CSS and stylesheet rules (list or CSSRuleIndex)."""
    out, _ = compute_css_with_own(elem, rules, parent_css=parent_css, inherited_keys=inherited_keys)
    return out
