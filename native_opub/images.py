"""
Image decoding: macOS ImageIO when available, else pure-Python PNG/BMP with Pillow / sips / ImageMagick / ffmpeg
fallbacks for JPEG, GIF, WEBP. SVG is rendered by whichever local renderer exists.
Includes grayscale conversion, aspect-preserving resizing, and 1-bpp ordered dithering for cover thumbnails.
"""
import html
import itertools
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib

from .macimage import decode_fit, rgb_planes_to_gray


def decode_png(data):
    if not data.startswith(b'\x89PNG\r\n\x1a\n'):
        raise ValueError('Not a PNG file')
    pos = 8
    width = height = 0
    bit_depth = color_type = interlace = 0
    plte = []
    trns = b''
    idat = bytearray()
    while pos + 8 <= len(data):
        length = struct.unpack_from('>I', data, pos)[0]
        ctype = data[pos + 4 : pos + 8]
        cdata = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b'IHDR':
            width, height, bit_depth, color_type, comp, filt, interlace = struct.unpack('>IIBBBBB', cdata)
            if comp != 0 or filt != 0:
                raise ValueError('Unsupported PNG compression/filter method')
        elif ctype == b'PLTE':
            plte = [tuple(cdata[i : i + 3]) for i in range(0, len(cdata) - 2, 3)]
        elif ctype == b'tRNS':
            trns = bytes(cdata)
        elif ctype == b'IDAT':
            idat.extend(cdata)
        elif ctype == b'IEND':
            break

    if width <= 0 or height <= 0 or width * height > 50_000_000:
        raise ValueError(f'Invalid PNG dimensions {width}x{height}')

    if interlace != 0:
        # Interlaced PNG: delegate to external decoder via fallback path
        return _decode_via_external(data, 'png')

    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color_type)
    if channels is None:
        raise ValueError(f'Unsupported PNG color type {color_type}')
    if bit_depth not in (1, 2, 4, 8, 16):
        raise ValueError(f'Unsupported PNG bit depth {bit_depth}')
    if bit_depth < 8 and color_type not in (0, 3):
        raise ValueError('Sub-8-bit depth only supported for gray/palette PNG')

    raw = zlib.decompress(bytes(idat))
    bits_per_px = channels * bit_depth
    stride = (width * bits_per_px + 7) // 8
    bpp_filt = max(1, (bits_per_px + 7) // 8)
    expected = (stride + 1) * height
    if len(raw) < expected:
        raise ValueError('PNG decompressed data truncated')

    # Unfilter scanlines
    recon = bytearray(stride * height)
    prev_row = bytearray(stride)
    bpp = bpp_filt
    for y in range(height):
        base = y * (stride + 1)
        ftype = raw[base]
        row = bytearray(raw[base + 1 : base + 1 + stride])
        if ftype == 1:
            for ch in range(bpp):
                row[ch::bpp] = bytes([v & 0xFF for v in itertools.accumulate(row[ch::bpp])])
        elif ftype == 2:
            row = bytearray([(v + p) & 0xFF for v, p in zip(row, prev_row)])
        elif ftype == 3:
            for x in range(min(bpp, stride)):
                row[x] = (row[x] + (prev_row[x] >> 1)) & 0xFF
            for x in range(bpp, stride):
                row[x] = (row[x] + ((row[x - bpp] + prev_row[x]) >> 1)) & 0xFF
        elif ftype == 4:
            for ch in range(min(bpp, stride)):
                # Paeth predictor, one channel at a time (a = left, b = up, c = up-left)
                a = c = 0
                out = []
                for v, b in zip(row[ch::bpp], prev_row[ch::bpp]):
                    pa = b - c
                    pb = a - c
                    pc = pa + pb
                    if pa < 0:
                        pa = -pa
                    if pb < 0:
                        pb = -pb
                    if pc < 0:
                        pc = -pc
                    if pa <= pb and pa <= pc:
                        a = (v + a) & 0xFF
                    elif pb <= pc:
                        a = (v + b) & 0xFF
                    else:
                        a = (v + c) & 0xFF
                    c = b
                    out.append(a)
                row[ch::bpp] = bytes(out)
        elif ftype != 0:
            raise ValueError(f'Unknown PNG filter type {ftype}')
        recon[y * stride : (y + 1) * stride] = row
        prev_row = row

    # Fast whole-plane paths for the common 8-bit formats
    if bit_depth == 8 and not trns:
        if color_type == 0:
            return width, height, bytes(recon)
        if color_type == 2:
            return width, height, rgb_planes_to_gray(recon[0::3], recon[1::3], recon[2::3])
        if color_type in (4, 6):
            luma = recon[0::2] if color_type == 4 else rgb_planes_to_gray(recon[0::4], recon[1::4], recon[2::4])
            alpha = recon[1::2] if color_type == 4 else recon[3::4]
            return width, height, bytes([(v * a + 255 * (255 - a)) // 255 for v, a in zip(luma, alpha)])
    if bit_depth == 8 and color_type == 3:
        lut = bytearray(b'\xff' * 256)
        for i, (r, g, b) in enumerate(plte[:256]):
            luma = (299 * r + 587 * g + 114 * b) // 1000
            a = trns[i] if i < len(trns) else 255
            lut[i] = (luma * a + 255 * (255 - a)) // 255
        return width, height, bytes(recon).translate(bytes(lut))

    # Transparent gray / RGB from tRNS
    trns_gray = None
    trns_rgb = None
    if trns and color_type == 0 and len(trns) >= 2:
        trns_gray = struct.unpack('>H', trns[:2])[0]
        if bit_depth == 16:
            trns_gray = trns_gray >> 8
    if trns and color_type == 2 and len(trns) >= 6:
        vals = struct.unpack('>HHH', trns[:6])
        if bit_depth == 16:
            trns_rgb = tuple(v >> 8 for v in vals)
        else:
            trns_rgb = tuple(vals)

    gray = bytearray(width * height)
    max_samp = (1 << bit_depth) - 1 if bit_depth < 8 else 255

    for y in range(height):
        roff = y * stride
        row = recon[roff : roff + stride]
        out_off = y * width
        if color_type == 0:
            # Grayscale
            if bit_depth == 8:
                for x in range(width):
                    v = row[x]
                    a = 0 if (trns_gray is not None and v == trns_gray) else 255
                    gray[out_off + x] = (v * a + 255 * (255 - a)) // 255 if a != 255 else v
            elif bit_depth == 16:
                for x in range(width):
                    v = row[2 * x]
                    if trns_gray is not None and v == trns_gray:
                        v = 255
                    gray[out_off + x] = v
            else:
                for x in range(width):
                    bit_pos = x * bit_depth
                    byte_idx = bit_pos >> 3
                    shift = 8 - bit_depth - (bit_pos & 7)
                    samp = (row[byte_idx] >> shift) & max_samp
                    v = (samp * 255) // max_samp
                    a = 0 if (trns_gray is not None and samp == trns_gray) else 255
                    gray[out_off + x] = (v * a + 255 * (255 - a)) // 255 if a != 255 else v
        elif color_type == 3:
            # Indexed palette
            for x in range(width):
                if bit_depth == 8:
                    idx = row[x]
                else:
                    bit_pos = x * bit_depth
                    byte_idx = bit_pos >> 3
                    shift = 8 - bit_depth - (bit_pos & 7)
                    idx = (row[byte_idx] >> shift) & max_samp
                if idx >= len(plte):
                    r = g = b = 255
                else:
                    r, g, b = plte[idx]
                luma = (299 * r + 587 * g + 114 * b) // 1000
                a = trns[idx] if idx < len(trns) else 255
                gray[out_off + x] = (luma * a + 255 * (255 - a)) // 255 if a != 255 else luma
        elif color_type == 2:
            # RGB
            for x in range(width):
                step = 6 if bit_depth == 16 else 3
                p = x * step
                if bit_depth == 16:
                    r, g, b = row[p], row[p + 2], row[p + 4]
                else:
                    r, g, b = row[p], row[p + 1], row[p + 2]
                luma = (299 * r + 587 * g + 114 * b) // 1000
                if trns_rgb is not None and (r, g, b) == trns_rgb:
                    luma = 255
                gray[out_off + x] = luma
        elif color_type == 4:
            # Gray + alpha
            step = 4 if bit_depth == 16 else 2
            for x in range(width):
                p = x * step
                g = row[p]
                a = row[p + 2] if bit_depth == 16 else row[p + 1]
                gray[out_off + x] = (g * a + 255 * (255 - a)) // 255
        elif color_type == 6:
            # RGBA
            step = 8 if bit_depth == 16 else 4
            for x in range(width):
                p = x * step
                if bit_depth == 16:
                    r, g, b, a = row[p], row[p + 2], row[p + 4], row[p + 6]
                else:
                    r, g, b, a = row[p], row[p + 1], row[p + 2], row[p + 3]
                luma = (299 * r + 587 * g + 114 * b) // 1000
                gray[out_off + x] = (luma * a + 255 * (255 - a)) // 255
    return width, height, bytes(gray)


def decode_bmp(data):
    if len(data) < 54 or data[:2] != b'BM':
        raise ValueError('Not a BMP file')
    pix_off = struct.unpack_from('<I', data, 10)[0]
    dib_size = struct.unpack_from('<I', data, 14)[0]
    width, height = struct.unpack_from('<ii', data, 18)
    bpp = struct.unpack_from('<H', data, 28)[0]
    comp = struct.unpack_from('<I', data, 30)[0]
    top_down = height < 0
    height = abs(height)
    if comp != 0 and not (comp == 3 and bpp == 32):
        raise ValueError(f'Unsupported BMP compression {comp}')
    if width <= 0 or height <= 0:
        raise ValueError('Invalid BMP size')

    palette = []
    if bpp <= 8:
        clr_used = struct.unpack_from('<I', data, 46)[0]
        n_colors = clr_used or (1 << bpp)
        pstart = 14 + dib_size
        for i in range(n_colors):
            o = pstart + i * 4
            b, g, r = data[o], data[o + 1], data[o + 2]
            palette.append((r, g, b))

    row_bytes = ((width * bpp + 31) // 32) * 4
    gray = bytearray(width * height)
    # For 32-bpp BMP, detect whether alpha channel is actually populated (non-all-zero)
    has_alpha_32 = False
    if bpp == 32:
        for y in range(height):
            roff = pix_off + y * row_bytes
            for x in range(width):
                a = data[roff + x * 4 + 3]
                if a != 0:
                    has_alpha_32 = True
                    break
            if has_alpha_32:
                break

    for y in range(height):
        src_y = y if top_down else (height - 1 - y)
        roff = pix_off + src_y * row_bytes
        for x in range(width):
            if bpp == 24:
                o = roff + x * 3
                b, g, r = data[o], data[o + 1], data[o + 2]
                luma = (299 * r + 587 * g + 114 * b) // 1000
            elif bpp == 32:
                o = roff + x * 4
                b, g, r, a = data[o], data[o + 1], data[o + 2], data[o + 3]
                luma = (299 * r + 587 * g + 114 * b) // 1000
                if has_alpha_32 and a != 255:
                    luma = (luma * a + 255 * (255 - a)) // 255
            elif bpp == 8:
                idx = data[roff + x]
                r, g, b = palette[idx] if idx < len(palette) else (255, 255, 255)
                luma = (299 * r + 587 * g + 114 * b) // 1000
            elif bpp == 4:
                byte_v = data[roff + (x >> 1)]
                idx = (byte_v >> 4) if (x & 1) == 0 else (byte_v & 0xF)
                r, g, b = palette[idx] if idx < len(palette) else (255, 255, 255)
                luma = (299 * r + 587 * g + 114 * b) // 1000
            elif bpp == 1:
                byte_v = data[roff + (x >> 3)]
                idx = (byte_v >> (7 - (x & 7))) & 1
                r, g, b = palette[idx] if idx < len(palette) else (255, 255, 255)
                luma = (299 * r + 587 * g + 114 * b) // 1000
            else:
                luma = 255
            gray[y * width + x] = luma
    return width, height, bytes(gray)


def _decode_with_pillow(data):
    import io
    from PIL import Image, ImageOps

    im = Image.open(io.BytesIO(data))
    im = ImageOps.exif_transpose(im)
    im = im.convert('RGBA')
    bg = Image.new('RGBA', im.size, (255, 255, 255, 255))
    bg.alpha_composite(im)
    g = bg.convert('L')
    w, h = g.size
    return w, h, g.tobytes()


def _decode_via_external(data, hint_ext):
    # Try Pillow first
    try:
        return _decode_with_pillow(data)
    except Exception:
        pass

    # macOS built-in sips fallback
    if sys.platform == 'darwin' and shutil.which('sips'):
        fd_in, p_in = tempfile.mkstemp(suffix='.' + (hint_ext or 'img'))
        fd_out, p_out = tempfile.mkstemp(suffix='.png')
        os.close(fd_in)
        os.close(fd_out)
        try:
            with open(p_in, 'wb') as f:
                f.write(data)
            r = subprocess.run(['sips', '-s', 'format', 'png', p_in, '--out', p_out],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
            if r.returncode == 0 and os.path.getsize(p_out) > 0:
                with open(p_out, 'rb') as f:
                    png_bytes = f.read()
                return decode_png(png_bytes)
        finally:
            for p in (p_in, p_out):
                try:
                    os.unlink(p)
                except OSError:
                    pass

    # Linux ImageMagick / ffmpeg fallback
    for cmd_name, cmd_builder in [
        ('magick', lambda a, b: ['magick', a, '-background', 'white', '-flatten', b]),
        ('convert', lambda a, b: ['convert', a, '-background', 'white', '-flatten', b]),
        ('ffmpeg', lambda a, b: ['ffmpeg', '-y', '-i', a, b]),
    ]:
        if shutil.which(cmd_name):
            fd_in, p_in = tempfile.mkstemp(suffix='.' + (hint_ext or 'img'))
            fd_out, p_out = tempfile.mkstemp(suffix='.png')
            os.close(fd_in)
            os.close(fd_out)
            try:
                with open(p_in, 'wb') as f:
                    f.write(data)
                r = subprocess.run(cmd_builder(p_in, p_out), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
                if r.returncode == 0 and os.path.exists(p_out) and os.path.getsize(p_out) > 0:
                    with open(p_out, 'rb') as f:
                        return decode_png(f.read())
            finally:
                for p in (p_in, p_out):
                    try:
                        os.unlink(p)
                    except OSError:
                        pass
    raise ValueError('No decoder available for this image format (install Pillow or use PNG/BMP on non-macOS)')


def load_image_gray(data, filename=''):
    ext = os.path.splitext(filename.lower())[1]
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        try:
            return decode_png(data)
        except Exception:
            return _decode_via_external(data, 'png')
    if data.startswith(b'BM'):
        try:
            return decode_bmp(data)
        except Exception:
            return _decode_via_external(data, 'bmp')
    if ext in ('.jpg', '.jpeg'):
        hint = 'jpg'
    elif ext in ('.gif', '.webp', '.tif', '.tiff', '.jp2', '.jxl', '.svg'):
        hint = ext.lstrip('.')
    else:
        hint = 'jpg'
    return _decode_via_external(data, hint)


def load_fit_gray(data, filename='', box_w=480, box_h=800):
    """Decode any bitmap and shrink it to fit the box -> (w, h, gray). Uses macOS ImageIO when present."""
    try:
        res = decode_fit(data, box_w, box_h)
    except Exception:
        res = None
    if res is not None:
        return res
    return make_body_bitmap(*load_image_gray(data, filename), box_w, box_h)


_SVG_ROOT_RE = re.compile(r'<(?:[\w.-]+:)?svg\b[^>]*>', re.S)


def _svg_len(val):
    m = re.match(r'^\s*(\d*\.?\d+)\s*(px|pt|in|cm|mm|pc|em)?\s*$', val or '')
    if not m:
        return None  # missing or percentage
    unit = {'pt': 96 / 72, 'in': 96.0, 'cm': 96 / 2.54, 'mm': 96 / 25.4, 'pc': 16.0, 'em': 16.0}.get(m.group(2), 1.0)
    return float(m.group(1)) * unit or None


def _sized_svg(text, box_w, box_h):
    """Return standalone SVG source with explicit pixel width/height fitting the box, or None if it is not usable."""
    m = _SVG_ROOT_RE.search(text)
    if not m:
        return None
    root = m.group(0)

    def attr(name):
        am = re.search(r'\s%s\s*=\s*(["\'])(.*?)\1' % name, root, re.S | re.I)
        return am.group(2) if am else None

    vb = [float(x) for x in re.findall(r'[-+]?\d*\.?\d+(?:e[-+]?\d+)?', attr('viewBox') or '', re.I)]
    vb = vb if len(vb) == 4 and vb[2] > 0 and vb[3] > 0 else None
    w, h = _svg_len(attr('width')), _svg_len(attr('height'))
    if vb:
        if w and not h:
            h = w * vb[3] / vb[2]
        elif h and not w:
            w = h * vb[2] / vb[3]
        elif not w:
            w, h = vb[2], vb[3]
    w, h = w or 300.0, h or 150.0
    scale = min(1.0, box_w / w, box_h / h)
    pw, ph = max(1, round(w * scale)), max(1, round(h * scale))
    new_root = re.sub(r'\s(?:width|height)\s*=\s*(["\']).*?\1', '', root, flags=re.S | re.I)
    extra = f' width="{pw}" height="{ph}"'
    if not vb:
        extra += f' viewBox="0 0 {w:g} {h:g}"'
    # Fragments cut out of XHTML may rely on namespaces declared on <html>
    if 'xmlns:xlink' not in root:
        extra += ' xmlns:xlink="http://www.w3.org/1999/xlink"'
    pm = re.match(r'<([\w.-]+):svg', root)
    ns = f'xmlns:{pm.group(1)}' if pm else 'xmlns'
    if not re.search(r'\s%s\s*=' % re.escape(ns), root):
        extra += f' {ns}="http://www.w3.org/2000/svg"'
    end = -2 if new_root.endswith('/>') else -1
    body = text[m.end():]
    # Named HTML entities are undefined in standalone XML
    body = re.sub(r'&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)([A-Za-z]\w*);', lambda e: html.unescape(e.group(0)), body)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + new_root[:end] + extra + new_root[end:] + body


def rasterize_svg(data, box_w=480, box_h=800):
    """Render SVG with a locally installed renderer (rsvg-convert, macOS sips, ImageMagick) -> (w, h, gray) or None."""
    text = data if isinstance(data, str) else bytes(data).decode('utf-8', errors='replace')
    src = _sized_svg(text, box_w, box_h)
    if src is None:
        return None
    tools = [('rsvg-convert', lambda a, b: ['rsvg-convert', '-o', b, a])]
    if sys.platform == 'darwin':
        tools.append(('sips', lambda a, b: ['sips', '-s', 'format', 'png', a, '--out', b]))
    tools.append(('magick', lambda a, b: ['magick', a, '-background', 'white', '-flatten', b]))
    for name, cmd in tools:
        if not shutil.which(name):
            continue
        with tempfile.TemporaryDirectory() as td:
            p_in, p_out = os.path.join(td, 'in.svg'), os.path.join(td, 'out.png')
            with open(p_in, 'w', encoding='utf-8') as f:
                f.write(src)
            try:
                r = subprocess.run(cmd(p_in, p_out), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
                if r.returncode == 0 and os.path.exists(p_out):
                    with open(p_out, 'rb') as f:
                        return load_fit_gray(f.read(), 'out.png', box_w, box_h)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                continue
    return None


def _resize_with_pillow(src_w, src_h, gray, dst_w, dst_h):
    from PIL import Image

    im = Image.frombytes('L', (src_w, src_h), bytes(gray))
    resample = getattr(getattr(Image, 'Resampling', Image), 'LANCZOS', Image.BILINEAR)
    return im.resize((dst_w, dst_h), resample).tobytes()


def _downscale_plan_1d(src_n, dst_n):
    """Precompute O(1)-per-output-pixel exact box-average intervals for prefix-sum downscaling."""
    scale = src_n / dst_n
    inv = 1.0 / scale
    plan = []
    for d in range(dst_n):
        s0 = d * scale
        s1 = (d + 1) * scale
        i0 = int(s0)
        i1 = min(src_n - 1, int(s1 - 1e-9))
        if i0 == i1:
            plan.append((i0, i0, 1.0, 0.0, 1.0))
        else:
            plan.append((i0, i1, (i0 + 1 - s0) * inv, (s1 - i1) * inv, inv))
    return plan


def _upscale_plan_1d(src_n, dst_n):
    scale = src_n / dst_n
    plan = []
    for d in range(dst_n):
        f = (d + 0.5) * scale - 0.5
        if f <= 0.0:
            plan.append((0, 0, 1.0, 0.0))
        elif f >= src_n - 1:
            plan.append((src_n - 1, src_n - 1, 1.0, 0.0))
        else:
            i0 = int(f)
            t = f - i0
            plan.append((i0, i0 + 1, 1.0 - t, t))
    return plan


def resize_gray(src_w, src_h, gray, dst_w, dst_h):
    if dst_w <= 0 or dst_h <= 0:
        raise ValueError('resize target must be positive')
    if src_w == dst_w and src_h == dst_h:
        return bytes(gray)

    # Fast C path when Pillow is available
    try:
        return _resize_with_pillow(src_w, src_h, gray, dst_w, dst_h)
    except Exception:
        pass

    # Pure-Python separable 2-pass resampling using C-speed itertools.accumulate prefix sums
    # for exact area/box averaging when downscaling (crisp e-ink text/lineart, O(1) per output pixel).
    accumulate = itertools.accumulate
    if dst_w < src_w:
        xplan = _downscale_plan_1d(src_w, dst_w)
        tmp_rows = []
        for y in range(src_h):
            row = gray[y * src_w : (y + 1) * src_w]
            psum = [0, *accumulate(row)]
            out_r = [0.0] * dst_w
            for dx, (i0, i1, wl, wr, inv) in enumerate(xplan):
                if i0 == i1:
                    out_r[dx] = float(row[i0])
                else:
                    out_r[dx] = row[i0] * wl + (psum[i1] - psum[i0 + 1]) * inv + row[i1] * wr
            tmp_rows.append(out_r)
    elif dst_w > src_w:
        xplan = _upscale_plan_1d(src_w, dst_w)
        tmp_rows = []
        for y in range(src_h):
            row = gray[y * src_w : (y + 1) * src_w]
            tmp_rows.append([row[i0] * w0 + row[i1] * w1 for i0, i1, w0, w1 in xplan])
    else:
        tmp_rows = [list(gray[y * src_w : (y + 1) * src_w]) for y in range(src_h)]

    if dst_h < src_h:
        yplan = _downscale_plan_1d(src_h, dst_h)
        out = bytearray(dst_w * dst_h)
        for dy, (i0, i1, wl, wr, inv) in enumerate(yplan):
            orow = dy * dst_w
            r0 = tmp_rows[i0]
            if i0 == i1:
                for dx in range(dst_w):
                    v = int(r0[dx] + 0.5)
                    out[orow + dx] = 0 if v < 0 else (255 if v > 255 else v)
            else:
                r1 = tmp_rows[i1]
                acc = [r0[dx] * wl + r1[dx] * wr for dx in range(dst_w)]
                for sy in range(i0 + 1, i1):
                    rs = tmp_rows[sy]
                    for dx in range(dst_w):
                        acc[dx] += rs[dx] * inv
                for dx in range(dst_w):
                    v = int(acc[dx] + 0.5)
                    out[orow + dx] = 0 if v < 0 else (255 if v > 255 else v)
        return bytes(out)
    elif dst_h > src_h:
        yplan = _upscale_plan_1d(src_h, dst_h)
        out = bytearray(dst_w * dst_h)
        for dy, (i0, i1, w0, w1) in enumerate(yplan):
            orow = dy * dst_w
            r0 = tmp_rows[i0]
            r1 = tmp_rows[i1]
            for dx in range(dst_w):
                v = int(r0[dx] * w0 + r1[dx] * w1 + 0.5)
                out[orow + dx] = 0 if v < 0 else (255 if v > 255 else v)
        return bytes(out)

    out = bytearray(dst_w * dst_h)
    for y, r in enumerate(tmp_rows):
        orow = y * dst_w
        for dx, fv in enumerate(r):
            v = int(fv + 0.5)
            out[orow + dx] = 0 if v < 0 else (255 if v > 255 else v)
    return bytes(out)


BAYER4 = (
    (0, 8, 2, 10),
    (12, 4, 14, 6),
    (3, 11, 1, 9),
    (15, 7, 13, 5),
)


def gray_to_1bpp_packed(w, h, gray):
    """Pack 8-bpp grayscale into 1bpp MSB-first bits (1 = white, 0 = black) with Bayer 4x4 dithering."""
    row_bytes = (w + 7) // 8
    out = bytearray(row_bytes * h)
    thresholds = [[(BAYER4[by][bx] + 0.5) * 16.0 for bx in range(4)] for by in range(4)]
    for y in range(h):
        thr_row = thresholds[y & 3]
        goff = y * w
        roff = y * row_bytes
        for x in range(w):
            if gray[goff + x] >= thr_row[x & 3]:
                out[roff + (x >> 3)] |= (1 << (7 - (x & 7)))
    return bytes(out)


def make_body_bitmap(w, h, gray, box_w=480, box_h=800):
    """Fit inside box without upscaling (matches Boox bookImageOptions behavior)."""
    scale = min(1.0, box_w / w, box_h / h)
    nw = max(1, int(round(w * scale)))
    nh = max(1, int(round(h * scale)))
    g = resize_gray(w, h, gray, nw, nh) if (nw, nh) != (w, h) else bytes(gray)
    return nw, nh, g


def make_cover_thumb_1bpp(w, h, gray, tw, th):
    """Render cover thumbnail at exact (tw, th) on a white canvas, 1bpp Bayer dithered."""
    scale = min(tw / w, th / h)
    nw = max(1, min(tw, int(round(w * scale))))
    nh = max(1, min(th, int(round(h * scale))))
    resized = resize_gray(w, h, gray, nw, nh) if (nw, nh) != (w, h) else bytes(gray)
    canvas = bytearray(b'\xff' * (tw * th))
    ox = (tw - nw) // 2
    oy = (th - nh) // 2
    for y in range(nh):
        src_row = y * nw
        dst_off = (oy + y) * tw + ox
        canvas[dst_off : dst_off + nw] = resized[src_row : src_row + nw]
    packed = gray_to_1bpp_packed(tw, th, bytes(canvas))
    return tw, th, packed
