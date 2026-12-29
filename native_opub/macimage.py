"""
Fast bitmap decoding through macOS's built-in ImageIO / CoreGraphics (via ctypes, no subprocess, no downloads).

Decodes JPEG/PNG/GIF/TIFF/WEBP/BMP and scales to the target box in one native step. Everything here is optional:
on other platforms, or if anything fails, `decode_fit` returns None and callers use the portable decoders.
"""
import ctypes
import ctypes.util
import sys

_libs = None


class _CGRect(ctypes.Structure):
    _fields_ = [(n, ctypes.c_double) for n in ('x', 'y', 'w', 'h')]


def _load():
    global _libs
    if _libs is None:
        _libs = False
        if sys.platform == 'darwin':
            try:
                fw = '/System/Library/Frameworks/%s.framework/%s'
                cf = ctypes.CDLL(fw % (('CoreFoundation',) * 2))
                cg = ctypes.CDLL(fw % (('CoreGraphics',) * 2))
                io = ctypes.CDLL(fw % (('ImageIO',) * 2))
                ptr, size, dbl, u32 = ctypes.c_void_p, ctypes.c_size_t, ctypes.c_double, ctypes.c_uint32
                for lib, name, res, args in (
                    (cf, 'CFDataCreate', ptr, [ptr, ctypes.c_char_p, ctypes.c_long]),
                    (cf, 'CFRelease', None, [ptr]),
                    (io, 'CGImageSourceCreateWithData', ptr, [ptr, ptr]),
                    (io, 'CGImageSourceCreateImageAtIndex', ptr, [ptr, size, ptr]),
                    (cg, 'CGImageGetWidth', size, [ptr]),
                    (cg, 'CGImageGetHeight', size, [ptr]),
                    (cg, 'CGColorSpaceCreateDeviceRGB', ptr, []),
                    (cg, 'CGBitmapContextCreate', ptr, [ptr, size, size, size, size, ptr, u32]),
                    (cg, 'CGContextSetInterpolationQuality', None, [ptr, ctypes.c_int]),
                    (cg, 'CGContextSetRGBFillColor', None, [ptr, dbl, dbl, dbl, dbl]),
                    (cg, 'CGContextFillRect', None, [ptr, _CGRect]),
                    (cg, 'CGContextDrawImage', None, [ptr, _CGRect, ptr]),
                    (cg, 'CGContextFlush', None, [ptr]),
                ):
                    fn = getattr(lib, name)
                    fn.restype, fn.argtypes = res, args
                _libs = (cf, cg, io)
            except (OSError, AttributeError):
                _libs = False
    return _libs


_LUT = None


def rgb_planes_to_gray(r, g, b):
    """Rec.601 luma from three equal-length byte planes."""
    global _LUT
    if _LUT is None:
        _LUT = tuple([k * v for v in range(256)] for k in (299, 587, 114))
    lr, lg, lb = _LUT
    return bytes([(lr[x] + lg[y] + lb[z]) // 1000 for x, y, z in zip(r, g, b)])


def decode_fit(data, box_w, box_h):
    """Decode `data`, composite on white, shrink to fit the box -> (w, h, gray bytes), or None if unavailable."""
    libs = _load()
    if not libs:
        return None
    cf, cg, io = libs
    held = []

    def hold(ref):
        if ref:
            held.append(ref)
        return ref

    try:
        cfdata = hold(cf.CFDataCreate(None, bytes(data), len(data)))
        src = cfdata and hold(io.CGImageSourceCreateWithData(cfdata, None))
        img = src and hold(io.CGImageSourceCreateImageAtIndex(src, 0, None))
        if not img:
            return None
        w, h = cg.CGImageGetWidth(img), cg.CGImageGetHeight(img)
        if not w or not h:
            return None
        scale = min(1.0, box_w / w, box_h / h)
        nw, nh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
        buf = ctypes.create_string_buffer(nw * nh * 4)
        space = hold(cg.CGColorSpaceCreateDeviceRGB())
        ctx = hold(cg.CGBitmapContextCreate(buf, nw, nh, 8, nw * 4, space, 5))  # 5 = RGBX (no alpha)
        if not ctx:
            return None
        rect = _CGRect(0, 0, nw, nh)
        cg.CGContextSetInterpolationQuality(ctx, 3)
        cg.CGContextSetRGBFillColor(ctx, 1, 1, 1, 1)
        cg.CGContextFillRect(ctx, rect)
        cg.CGContextDrawImage(ctx, rect, img)
        cg.CGContextFlush(ctx)
        px = buf.raw
        return nw, nh, rgb_planes_to_gray(px[0::4], px[1::4], px[2::4])
    finally:
        for ref in reversed(held):
            cf.CFRelease(ref)
