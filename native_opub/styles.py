"""
ComputedStyle serialization and CSS-to-ComputedStyle mapping for native OPUB writer.
"""
import colorsys
import math
import re
from .fb import FlatBufferBuilder
from .templates import STYLE_TEMPLATES

# Field slots that are 1-byte unsigned scalars
U8_SLOTS = {2, 4, 6, 7, 8, 9, 10, 14, 16, 18, 19, 20, 22, 24, 26, 28, 30, 32, 34, 36, 40, 42, 44, 46, 47}
# Field slots that are inline Length structs {float value; uint32 unit;}
LEN_SLOTS = {5, 15, 17, 21, 23, 25, 27, 29, 31, 33, 35, 37, 41}

# Length unit codes (verified against all 42 Boox engine outputs):
# 1 = unitless number, 2 = px, 3 = em, 5 = percent, 6 = pt, 30 = auto
# Note: rem is mapped to UNIT_EM (unit 4 never appears in official Boox OPUB files).
UNIT_NUMBER = 1
UNIT_PX = 2
UNIT_EM = 3
UNIT_REM = 3
UNIT_PCT = 5
UNIT_PT = 6
UNIT_AUTO = 30

# Standard CSS3 named colors (147 entries; 'transparent' handled explicitly as None).
NAMED_COLORS = {
    'aliceblue': (240, 248, 255), 'antiquewhite': (250, 235, 215), 'aqua': (0, 255, 255),
    'aquamarine': (127, 255, 212), 'azure': (240, 255, 255), 'beige': (245, 245, 220),
    'bisque': (255, 228, 196), 'black': (0, 0, 0), 'blanchedalmond': (255, 235, 205),
    'blue': (0, 0, 255), 'blueviolet': (138, 43, 226), 'brown': (165, 42, 42),
    'burlywood': (222, 184, 135), 'cadetblue': (95, 158, 160), 'chartreuse': (127, 255, 0),
    'chocolate': (210, 105, 30), 'coral': (255, 127, 80), 'cornflowerblue': (100, 149, 237),
    'cornsilk': (255, 248, 220), 'crimson': (220, 20, 60), 'cyan': (0, 255, 255),
    'darkblue': (0, 0, 139), 'darkcyan': (0, 139, 139), 'darkgoldenrod': (184, 134, 11),
    'darkgray': (169, 169, 169), 'darkgreen': (0, 100, 0), 'darkgrey': (169, 169, 169),
    'darkkhaki': (189, 183, 107), 'darkmagenta': (139, 0, 139), 'darkolivegreen': (85, 107, 47),
    'darkorange': (255, 140, 0), 'darkorchid': (153, 50, 204), 'darkred': (139, 0, 0),
    'darksalmon': (233, 150, 122), 'darkseagreen': (143, 188, 143), 'darkslateblue': (72, 61, 139),
    'darkslategray': (47, 79, 79), 'darkslategrey': (47, 79, 79), 'darkturquoise': (0, 206, 209),
    'darkviolet': (148, 0, 211), 'deeppink': (255, 20, 147), 'deepskyblue': (0, 191, 255),
    'dimgray': (105, 105, 105), 'dimgrey': (105, 105, 105), 'dodgerblue': (30, 144, 255),
    'firebrick': (178, 34, 34), 'floralwhite': (255, 250, 240), 'forestgreen': (34, 139, 34),
    'fuchsia': (255, 0, 255), 'gainsboro': (220, 220, 220), 'ghostwhite': (248, 248, 255),
    'gold': (255, 215, 0), 'goldenrod': (218, 165, 32), 'gray': (128, 128, 128),
    'green': (0, 128, 0), 'greenyellow': (173, 255, 47), 'grey': (128, 128, 128),
    'honeydew': (240, 255, 240), 'hotpink': (255, 105, 180), 'indianred': (205, 92, 92),
    'indigo': (75, 0, 130), 'ivory': (255, 255, 240), 'khaki': (240, 230, 140),
    'lavender': (230, 230, 250), 'lavenderblush': (255, 240, 245), 'lawngreen': (124, 252, 0),
    'lemonchiffon': (255, 250, 205), 'lightblue': (173, 216, 230), 'lightcoral': (240, 128, 128),
    'lightcyan': (224, 255, 255), 'lightgoldenrodyellow': (250, 250, 210), 'lightgray': (211, 211, 211),
    'lightgreen': (144, 238, 144), 'lightgrey': (211, 211, 211), 'lightpink': (255, 182, 193),
    'lightsalmon': (255, 160, 122), 'lightseagreen': (32, 178, 170), 'lightskyblue': (135, 206, 250),
    'lightslategray': (119, 136, 153), 'lightslategrey': (119, 136, 153), 'lightsteelblue': (176, 196, 222),
    'lightyellow': (255, 255, 224), 'lime': (0, 255, 0), 'limegreen': (50, 205, 50),
    'linen': (250, 240, 230), 'magenta': (255, 0, 255), 'maroon': (128, 0, 0),
    'mediumaquamarine': (102, 205, 170), 'mediumblue': (0, 0, 205), 'mediumorchid': (186, 85, 211),
    'mediumpurple': (147, 112, 219), 'mediumseagreen': (60, 179, 113), 'mediumslateblue': (123, 104, 238),
    'mediumspringgreen': (0, 250, 154), 'mediumturquoise': (72, 209, 204), 'mediumvioletred': (199, 21, 133),
    'midnightblue': (25, 25, 112), 'mintcream': (245, 255, 250), 'mistyrose': (255, 228, 225),
    'moccasin': (255, 228, 181), 'navajowhite': (255, 222, 173), 'navy': (0, 0, 128),
    'oldlace': (253, 245, 230), 'olive': (128, 128, 0), 'olivedrab': (107, 142, 35),
    'orange': (255, 165, 0), 'orangered': (255, 69, 0), 'orchid': (218, 112, 214),
    'palegoldenrod': (238, 232, 170), 'palegreen': (152, 251, 152), 'paleturquoise': (175, 238, 238),
    'palevioletred': (219, 112, 147), 'papayawhip': (255, 239, 213), 'peachpuff': (255, 218, 185),
    'peru': (205, 133, 63), 'pink': (255, 192, 203), 'plum': (221, 160, 221),
    'powderblue': (176, 224, 230), 'purple': (128, 0, 128), 'rebeccapurple': (102, 51, 153),
    'red': (255, 0, 0), 'rosybrown': (188, 143, 143), 'royalblue': (65, 105, 225),
    'saddlebrown': (139, 69, 19), 'salmon': (250, 128, 114), 'sandybrown': (244, 164, 96),
    'seagreen': (46, 139, 87), 'seashell': (255, 245, 238), 'sienna': (160, 82, 45),
    'silver': (192, 192, 192), 'skyblue': (135, 206, 235), 'slateblue': (106, 90, 205),
    'slategray': (112, 128, 144), 'slategrey': (112, 128, 144), 'snow': (255, 250, 250),
    'springgreen': (0, 255, 127), 'steelblue': (70, 130, 180), 'tan': (210, 180, 140),
    'teal': (0, 128, 128), 'thistle': (216, 191, 216), 'tomato': (255, 99, 71),
    'turquoise': (64, 224, 208), 'violet': (238, 130, 238), 'wheat': (245, 222, 179),
    'white': (255, 255, 255), 'whitesmoke': (245, 245, 245), 'yellow': (255, 255, 0),
    'yellowgreen': (154, 205, 50),
}

FONT_SIZE_KEYWORDS = {
    'xx-small': (0.6, 3), 'x-small': (0.75, 3), 'small': (0.83, 3),
    'medium': (1.0, 3), 'large': (1.2, 3), 'x-large': (1.5, 3),
    'xx-large': (2.0, 3), 'smaller': (0.83, 3), 'larger': (1.2, 3),
}


def clone_style(d):
    # Style dict values are immutable (ints, floats, strs, and nested tuples like ('len', (val, unit))).
    # A shallow dict copy is exact and avoids millions of per-value tuple rebuilds on large books.
    return dict(d)


def base_style(name):
    return clone_style(STYLE_TEMPLATES[name])


def _build_dec_subtable(fb, v0, v1):
    fb.StartTable(2)
    if v1:
        fb.AddUint8(1, int(v1), 0)
    fb.AddUint8(0, int(v0), 0)
    return fb.EndTable()


def _build_bg_subtable(fb, argb):
    fb.StartTable(2)
    fb.AddUint32(1, int(argb) & 0xFFFFFFFF, 0, force=True)
    fb.AddUint8(0, 1, 0, force=True)
    return fb.EndTable()


def _make_hr_border_table_off(fb):
    # Four sides, each {slot0: u8 style=1, slot1: Length(1.0, px)} (1px solid line)
    fb.StartTable(2)
    fb.AddLengthStruct(1, 1.0, UNIT_PX)
    fb.AddUint8(0, 1, 0)
    side_off = fb.EndTable()
    fb.StartTable(8)
    # Same inline layout as Boox: fos = [4, 8, 5, 12, 6, 16, 7, 20], ts = 24
    for s in (7, 5, 3, 1):
        fb.AddOffset(s, side_off)
    for s in (6, 4, 2, 0):
        fb.AddUint8(s, 1, 0)
    return fb.EndTable()


def serialize_style_dict(style_d):
    """Serialize a style dict into a standalone FlatBuffers ComputStyle byte string."""
    fb = FlatBufferBuilder()
    # Prebuild all child tables BEFORE StartTable of the outer ComputStyle table.
    sub_offsets = {}
    has_hr_border = bool(style_d.get('hr_border', False))
    for slot, val in style_d.items():
        if not isinstance(slot, int):
            continue
        if slot == 11 and val[0] == 'dec':
            sub_offsets[11] = _build_dec_subtable(fb, val[1][0], val[1][1])
        elif slot == 45 and val[0] == 'bg':
            sub_offsets[45] = _build_bg_subtable(fb, val[1])
    if has_hr_border:
        sub_offsets[43] = _make_hr_border_table_off(fb)

    fb.StartTable(48)
    # Write slots in reverse order
    for slot in reversed(range(48)):
        if slot == 11:
            if 11 in sub_offsets:
                fb.AddOffset(11, sub_offsets[11])
            continue
        if slot == 45:
            if 45 in sub_offsets:
                fb.AddOffset(45, sub_offsets[45])
            continue
        if has_hr_border and slot in (42, 43):
            continue
        if slot not in style_d:
            continue
        tag, val = style_d[slot]
        if tag == 'u8':
            fb.AddUint8(slot, val, 0, force=True)
        elif tag == 'u32':
            fb.AddUint32(slot, val, 0, force=True)
        elif tag == 'len':
            fb.AddLengthStruct(slot, val[0], val[1])
    if has_hr_border:
        fb.AddUint8(42, 1, 0, force=True)
        fb.AddOffset(43, sub_offsets[43])
    t = fb.EndTable()
    return fb.Finish(t)


class StyleRegistry:
    """Interns ComputStyle FlatBuffers and returns 1-based style references into root f7."""

    def __init__(self):
        self.refs = {}  # bytes -> 1-based ref
        self.blobs = []  # list of FlatBuffers byte strings in f7 order

    def ref_for(self, style_d):
        blob = serialize_style_dict(style_d)
        r = self.refs.get(blob)
        if r is not None:
            return r
        self.blobs.append(blob)
        r = len(self.blobs)  # 1-based
        self.refs[blob] = r
        return r


# ---------------- CSS value parsing ----------------

def _parse_alpha(tok):
    """Parse CSS alpha token ('0.15', '.5', '15%') -> int 0..255, or None on error."""
    tok = tok.strip()
    if not tok:
        return None
    try:
        if tok.endswith('%'):
            a = float(tok[:-1]) / 100.0
        else:
            a = float(tok)
    except ValueError:
        return None
    if not math.isfinite(a):
        return None
    a = max(0.0, min(1.0, a))
    return int(round(a * 255.0))


def parse_color(s):
    """Parse CSS color string into 0xAARRGGBB uint32, or None if transparent/invalid/ignored."""
    if not s:
        return None
    s = s.strip().lower()
    if s in ('inherit', 'initial', 'unset', 'none', 'currentcolor', 'auto', 'transparent'):
        return None
    if s.startswith('#'):
        h = s[1:]
        try:
            if len(h) == 3:
                r = int(h[0] * 2, 16)
                g = int(h[1] * 2, 16)
                b = int(h[2] * 2, 16)
                return 0xFF000000 | (r << 16) | (g << 8) | b
            if len(h) == 4:
                r = int(h[0] * 2, 16)
                g = int(h[1] * 2, 16)
                b = int(h[2] * 2, 16)
                a = int(h[3] * 2, 16)
                if a == 0:
                    return None
                return (a << 24) | (r << 16) | (g << 8) | b
            if len(h) == 6:
                return 0xFF000000 | int(h, 16)
            if len(h) == 8:
                # #rrggbbaa -> aarrggbb
                a = int(h[6:8], 16)
                if a == 0:
                    return None
                return (a << 24) | int(h[0:6], 16)
        except ValueError:
            return None
        return None
    m = re.match(r'^rgba?\(([^)]+)\)$', s)
    if m:
        parts = [p for p in re.split(r'[,\s/]+', m.group(1).strip()) if p]
        if len(parts) not in (3, 4):
            return None
        try:
            vals = []
            for p in parts[:3]:
                if p.endswith('%'):
                    vals.append(max(0, min(255, int(round(float(p[:-1]) * 2.55)))))
                else:
                    vals.append(max(0, min(255, int(round(float(p))))))
            alpha = 255
            if len(parts) == 4:
                a_parsed = _parse_alpha(parts[3])
                if a_parsed is None:
                    return None
                alpha = a_parsed
                if alpha == 0:
                    return None
            return (alpha << 24) | (vals[0] << 16) | (vals[1] << 8) | vals[2]
        except ValueError:
            return None
    m = re.match(r'^hsla?\(([^)]+)\)$', s)
    if m:
        parts = [p for p in re.split(r'[,\s/]+', m.group(1).strip()) if p]
        if len(parts) not in (3, 4):
            return None
        try:
            h_tok = parts[0]
            if h_tok.endswith('deg'):
                h_deg = float(h_tok[:-3])
            elif h_tok.endswith('rad'):
                h_deg = math.degrees(float(h_tok[:-3]))
            elif h_tok.endswith('turn'):
                h_deg = float(h_tok[:-4]) * 360.0
            else:
                h_deg = float(h_tok)
            sat = float(parts[1].rstrip('%')) / 100.0
            lit = float(parts[2].rstrip('%')) / 100.0
            alpha = 255
            if len(parts) == 4:
                a_parsed = _parse_alpha(parts[3])
                if a_parsed is None:
                    return None
                alpha = a_parsed
                if alpha == 0:
                    return None
            rf, gf, bf = colorsys.hls_to_rgb((h_deg % 360.0) / 360.0, max(0.0, min(1.0, lit)), max(0.0, min(1.0, sat)))
            r, g, b = int(round(rf * 255)), int(round(gf * 255)), int(round(bf * 255))
            return (alpha << 24) | (r << 16) | (g << 8) | b
        except ValueError:
            return None
    if s in NAMED_COLORS:
        r, g, b = NAMED_COLORS[s]
        return 0xFF000000 | (r << 16) | (g << 8) | b
    return None


def _split_css_value_tokens(s):
    """Split CSS shorthand value by whitespace while keeping functional tokens like rgba(1, 2, 3, 0.5) intact."""
    toks = []
    cur = []
    depth = 0
    quote = None
    for ch in s:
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


def parse_length(s, default_unit=UNIT_PX, allow_auto=False, allow_normal=False, allow_font_keywords=False):
    if not s:
        return None
    s = s.strip().lower()
    if s in ('none', 'inherit', 'initial', 'unset'):
        return None
    if s == 'auto':
        return (0.0, UNIT_AUTO) if allow_auto else None
    if s == 'normal':
        return (0.0, UNIT_EM) if allow_normal else None
    if allow_font_keywords and s in FONT_SIZE_KEYWORDS:
        v, u = FONT_SIZE_KEYWORDS[s]
        return (float(v), int(u))
    m = re.match(r'^([-+]?(?:\d+\.?\d*|\.\d+))\s*(px|em|rem|%|pt|pc|cm|mm|in|ex|ch|vw|vh)?$', s)
    if not m:
        return None
    val = float(m.group(1))
    if not math.isfinite(val):
        return None
    u = m.group(2)
    if u is None:
        if default_unit == UNIT_NUMBER:
            return (val, UNIT_NUMBER)
        if val == 0.0:
            return (0.0, UNIT_EM)
        return None
    if u == 'px':
        return (val, UNIT_PX)
    if u == 'em':
        return (val, UNIT_EM)
    if u == 'rem':
        return (val, UNIT_EM)  # Boox OPUB does not use unit 4; map safely to em
    if u == '%':
        return (val, UNIT_PCT)
    if u == 'pt':
        return (val, UNIT_PT)
    if u in ('ex', 'ch'):
        return (val * 0.5, UNIT_EM)
    if u == 'vw':
        return (val * 4.8, UNIT_PX)
    if u == 'vh':
        return (val * 8.0, UNIT_PX)
    # Absolute physical units -> convert to px (96 dpi)
    conv = {'pc': 16.0, 'cm': 96.0 / 2.54, 'mm': 96.0 / 25.4, 'in': 96.0}
    if u in conv:
        return (val * conv[u], UNIT_PX)
    return None


def expand_box_shorthand(props):
    out = {}
    for k, v in props.items():
        if k in ('margin', 'padding'):
            parts = _split_css_value_tokens(v)
            if len(parts) == 1:
                t = r = b = l = parts[0]
            elif len(parts) == 2:
                t = b = parts[0]
                r = l = parts[1]
            elif len(parts) == 3:
                t, r, b = parts
                l = r
            elif len(parts) >= 4:
                t, r, b, l = parts[:4]
            else:
                continue
            out[f'{k}-top'] = t
            out[f'{k}-right'] = r
            out[f'{k}-bottom'] = b
            out[f'{k}-left'] = l
        elif k == 'border-width':
            out['__border_width'] = v
        else:
            out[k] = v
    return out


def parse_weight(v):
    v = v.strip().lower()
    if v == 'normal':
        return 1
    if v == 'bold' or v == 'bolder':
        return 2 if v == 'bold' else 3
    if v == 'lighter':
        return 1
    m = re.match(r'^(\d{3})\b', v)
    if m:
        w = int(m.group(1))
        return max(5, min(12, (w // 100) + 4))
    return None


def apply_css_to_style(style_d, css_props, is_block=False):
    """Apply CSS property dict onto a ComputStyle dict, returning a new dict."""
    d = clone_style(style_d)
    props = expand_box_shorthand(css_props)

    if 'font-size' in props:
        pl = parse_length(props['font-size'], UNIT_EM, allow_font_keywords=True)
        if pl is not None and pl[0] > 0:
            d[5] = ('len', pl)
    if 'font-weight' in props:
        w = parse_weight(props['font-weight'])
        if w is not None:
            d[7] = ('u8', w)
    if 'font-style' in props:
        fs = props['font-style'].strip().lower()
        if fs in ('normal', 'italic', 'oblique'):
            d[9] = ('u8', {'normal': 1, 'italic': 2, 'oblique': 3}[fs])
    if 'color' in props:
        c = parse_color(props['color'])
        if c is not None:
            d[3] = ('u32', c)
    if 'text-align' in props:
        ta = props['text-align'].strip().lower()
        if ta in ('left', 'start', 'right', 'end', 'center', 'justify'):
            d[19] = ('u8', {'left': 1, 'start': 1, 'right': 2, 'end': 2, 'center': 3, 'justify': 4}[ta])
    if 'line-height' in props:
        raw_lh = str(props['line-height']).strip().lower()
        if raw_lh == 'normal':
            d[17] = ('len', (1.4664, UNIT_EM))
        else:
            lh = parse_length(raw_lh, UNIT_NUMBER)
            if lh is not None and lh[0] > 0:
                d[17] = ('len', lh)
    if 'text-indent' in props:
        ti = parse_length(props['text-indent'], UNIT_EM)
        if ti is not None:
            d[21] = ('len', ti)
    if 'letter-spacing' in props:
        ls = parse_length(props['letter-spacing'], UNIT_EM, allow_normal=True)
        if ls is not None:
            d[15] = ('len', ls)

    margin_map = {'margin-top': 23, 'margin-right': 25, 'margin-bottom': 27, 'margin-left': 29}
    for prop, slot in margin_map.items():
        if prop in props:
            pl = parse_length(props[prop], UNIT_EM, allow_auto=True)
            if pl is not None:
                d[slot] = ('len', pl)

    pad_map = {'padding-top': 31, 'padding-right': 33, 'padding-bottom': 35, 'padding-left': 37}
    for prop, slot in pad_map.items():
        if prop in props:
            pl = parse_length(props[prop], UNIT_PX)
            if pl is not None:
                d[slot] = ('len', (max(0.0, pl[0]), pl[1]))

    if 'text-decoration' in props or 'text-decoration-line' in props:
        td = props.get('text-decoration-line', props.get('text-decoration', '')).lower().strip()
        if td == 'none':
            d[11] = ('dec', (1, 0))
        elif td and td not in ('inherit', 'initial', 'unset'):
            # Verified against Boox templates: u=(1,1), s=(1,4), plain=(1,0)
            mask = 0
            if 'underline' in td:
                mask |= 1
            if 'overline' in td:
                mask |= 2
            if 'line-through' in td:
                mask |= 4
            d[11] = ('dec', (1, mask))

    # Background color: only emit bg sub-table for real non-transparent colors.
    # 'background: transparent' or 'rgba(..., 0)' must NOT become opaque black.
    bg_val = None
    if 'background-color' in props:
        bg_val = props['background-color']
    elif 'background' in props:
        bg_val = props['background']
    if bg_val is not None:
        bg_val_s = str(bg_val).strip().lower()
        if bg_val_s in ('transparent', 'none'):
            d.pop(45, None)
            d.pop(44, None)
        elif bg_val_s not in ('inherit', 'initial', 'unset'):
            bgc = parse_color(bg_val_s)
            if bgc is None:
                # background shorthand: inspect paren-aware tokens (keeps rgba(...) intact)
                saw_transparent = False
                for tok in _split_css_value_tokens(bg_val_s):
                    if tok in ('transparent', 'none'):
                        saw_transparent = True
                        continue
                    if tok.startswith('url('):
                        continue
                    cand = parse_color(tok)
                    if cand is not None:
                        bgc = cand
                        break
                if bgc is None and saw_transparent:
                    d.pop(45, None)
                    d.pop(44, None)
            if bgc is not None and (bgc >> 24) > 0:
                d[44] = ('u8', 1)
                d[45] = ('bg', bgc)

    if is_block and 'border-top-style' in props:
        bts = props['border-top-style'].strip().lower()
        if bts not in ('none', 'hidden', '0', ''):
            d['hr_border'] = True

    # Note: slot 47 (paired with flag slot 46) is an element-kind id from Boox's templates
    # (p/block=3, li=5, table=12, td/th=13), NOT a CSS `display` enum — do not overwrite it from CSS `display`.

    return d
