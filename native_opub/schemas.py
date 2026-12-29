"""
FlatBuffers schemas (built with our pure-Python builder) for the OPUB BFPE container.
All field slot indices and inline struct layouts were verified against Boox's engine output.
"""
import functools
import struct

from .fb import FlatBufferBuilder


def _build_text_block(text, style_ref):
    """kind=1 Block: outer {u8 kind=1, uoffset payload} -> TextRun {string text, u32 style_ref}."""
    fb = FlatBufferBuilder()
    s_off = fb.CreateString(text)
    fb.StartTable(2)
    fb.AddUint32(1, int(style_ref), 0)
    fb.AddOffset(0, s_off)
    inner = fb.EndTable()
    fb.StartTable(2)
    fb.AddOffset(1, inner)
    fb.AddUint8(0, 1, 0)
    outer = fb.EndTable()
    return fb.Finish(outer)


_TEXT_HEAD = {}


def build_text_block(text, style_ref):
    """Same bytes as `_build_text_block`; the fixed-size head is cached since books hold 100k+ of these records."""
    raw = text.encode('utf-8')
    head = _TEXT_HEAD.get(style_ref)
    if head is None:
        head = _TEXT_HEAD[style_ref] = _build_text_block('', style_ref)[:-8]  # minus empty string: u32 len + NUL + pad
    return b''.join((head, struct.pack('<I', len(raw)), raw, b'\0' * (4 - len(raw) % 4)))


def build_image_block(image_index, style_ref):
    """kind=2 Block -> inner {u32 image_index (slot0), u32 style_ref (slot1)}."""
    fb = FlatBufferBuilder()
    fb.StartTable(2)
    fb.AddUint32(1, int(style_ref), 0, force=True)
    fb.AddUint32(0, int(image_index), 0, force=True)
    inner = fb.EndTable()
    fb.StartTable(2)
    fb.AddOffset(1, inner)
    fb.AddUint8(0, 2, 0)
    outer = fb.EndTable()
    return fb.Finish(outer)


@functools.lru_cache(maxsize=4096)
def build_br_block(param=0):
    """kind=3 Block (line break / <br>) -> inner {u32 param (slot0)} (ts=8, fos=[4])."""
    fb = FlatBufferBuilder()
    fb.StartTable(1)
    fb.AddUint32(0, int(param), 0, force=True)
    inner = fb.EndTable()
    fb.StartTable(2)
    fb.AddOffset(1, inner)
    fb.AddUint8(0, 3, 0)
    outer = fb.EndTable()
    return fb.Finish(outer)


def _clamp_u16(val):
    return max(0, min(0xFFFF, int(val)))


def build_link_block(text, text_style_ref, href, local_para_idx, target_type=1, sec_idx=0, sub_loc=0, end_para_idx=None, end_sub_loc=None):
    """
    kind=4 Block -> Link inner table with Boox's exact byte layout (ts=24, fos=[4, 16, 5, 6, 8, 10, 12, 14, 20]):
      offset 4  (slot 0): u8  = 1 (text link; Boox uses 2 for <img>-wrapped links)
      offset 5  (slot 2): u8  = target_type (1 = internal link, 2 = same-section footnote popup, 3 = external URI)
      offset 6  (slot 3): u16 = sec_idx (source section index when target_type in (1, 2), else 0)
      offset 8  (slot 4): u16 = local_para_idx (start target paragraph index for same-section links, else 0)
      offset 10 (slot 5): u16 = end_para_idx (end target paragraph index; equals slot 4 for normal links)
      offset 12 (slot 6): u16 = sub_loc (start chunk offset within target paragraph, 0 default)
      offset 14 (slot 7): u16 = end_sub_loc (end chunk offset within target paragraph; equals slot 6 for normal links)
      offset 16 (slot 1): uoffset -> TextRun {string text, u32 style_ref}
      offset 20 (slot 8): uoffset -> href string
    """
    if end_para_idx is None:
        end_para_idx = local_para_idx
    if end_sub_loc is None:
        end_sub_loc = sub_loc
    tt = int(target_type)
    fb = FlatBufferBuilder()
    s_off = fb.CreateString(text or ' ')
    fb.StartTable(2)
    fb.AddUint32(1, int(text_style_ref), 0)
    fb.AddOffset(0, s_off)
    tr_off = fb.EndTable()

    href_off = fb.CreateString(href or '')
    fb.StartTable(9)
    # Prepend from highest memory offset to lowest to reproduce ts=24, fos=[4, 16, 5, 6, 8, 10, 12, 14, 20]
    fb.AddOffset(8, href_off)
    fb.AddOffset(1, tr_off)
    fb.AddUint16(7, _clamp_u16(end_sub_loc), 0, force=True)
    fb.AddUint16(6, _clamp_u16(sub_loc), 0, force=True)
    fb.AddUint16(5, _clamp_u16(end_para_idx), 0, force=True)
    fb.AddUint16(4, _clamp_u16(local_para_idx), 0, force=True)
    fb.AddUint16(3, _clamp_u16(sec_idx) if tt in (1, 2) else 0, 0, force=True)
    fb.AddUint8(2, tt, 0, force=True)
    fb.AddUint8(0, 1, 0, force=True)
    link_off = fb.EndTable()

    fb.StartTable(2)
    fb.AddOffset(1, link_off)
    fb.AddUint8(0, 4, 0)
    outer = fb.EndTable()
    return fb.Finish(outer)


def build_image_link_block(image_index, style_ref, href, local_para_idx=0, target_type=1, sec_idx=0):
    """
    kind=4 image-wrapped link (`<a href=...><img .../></a>`) -> Link table with `slot 0 = 2` (s0=2):
      Same exact `ts=24, fos=[4, 16, 5, 6, 8, 10, 12, 14, 20]` layout as text Link, except:
        slot 0 (u8 @4) = 2 (image link tag — tells Picco to read slot 1 as ImageRef instead of TextRun)
        slot 1 (uoffset @16) -> ImageRef table `{u32 image_index (fo=4), u32 style_ref (fo=8)}` (ts=12, fos=[4, 8])
    Verified byte-identical to Boox's official `spi_ad` chunk payload (120/124 bytes identical; outer tsize 12 vs 14 is ignored).
    """
    tt = int(target_type)
    fb = FlatBufferBuilder()
    fb.StartTable(2)
    fb.AddUint32(1, int(style_ref), 0, force=True)
    fb.AddUint32(0, int(image_index), 0, force=True)
    imgref_off = fb.EndTable()

    href_off = fb.CreateString(href or '')
    fb.StartTable(9)
    fb.AddOffset(8, href_off)
    fb.AddOffset(1, imgref_off)
    fb.AddUint16(7, 0, 0, force=True)
    fb.AddUint16(6, 0, 0, force=True)
    fb.AddUint16(5, _clamp_u16(local_para_idx), 0, force=True)
    fb.AddUint16(4, _clamp_u16(local_para_idx), 0, force=True)
    fb.AddUint16(3, _clamp_u16(sec_idx) if tt in (1, 2) else 0, 0, force=True)
    fb.AddUint8(2, tt, 0, force=True)
    fb.AddUint8(0, 2, 0, force=True)
    link_off = fb.EndTable()

    fb.StartTable(2)
    fb.AddOffset(1, link_off)
    fb.AddUint8(0, 4, 0)
    outer = fb.EndTable()
    return fb.Finish(outer)


def build_image_table(width, height, pixels, slot_type=1, is_1bpp=False):
    """f8 Image table: 9 fields (see verified schema)."""
    fb = FlatBufferBuilder()
    vec_off = fb.CreateByteVector(pixels)
    fb.StartTable(1)
    fb.AddOffset(0, vec_off)
    wrap_off = fb.EndTable()

    fb.StartTable(9)
    fb.AddUint8(8, 1, 0, force=True)
    fb.AddUint8(7, 1 if is_1bpp else 4, 0, force=True)
    fb.AddUint8(6, int(slot_type), 0, force=True)
    fb.AddUint32(5, int(height), 0, force=True)
    fb.AddUint32(4, int(width), 0, force=True)
    fb.AddUint8(3, 1, 0, force=True)
    fb.AddUint8(2, 1, 0, force=True)
    fb.AddOffset(1, wrap_off)
    fb.AddUint8(0, 2, 0, force=True)
    t = fb.EndTable()
    return fb.Finish(t)


def build_section_table(sec_id, sec_title, base_abs, w16, w20, w24, w36, w44, w48, n8, n9, tail_count=0):
    """
    Section descriptor table (slots 0..9; slot 2 and 10 absent; slot 11 omitted since tail_count=0).
      slot 0: string id
      slot 1: string title
      slot 3: struct {u32 data_abs_offset, u32 data_total_size}  (base_abs, w16)
      slot 4: struct {u32 stream_bytes, u32 r2_bytes}            (w20, w24)
      slot 5: struct {u32 rel=0, u32 stream_bytes}               (0, w20)
      slot 6: struct {u32 rel=w36, u32 =0}                       (w36, 0)
      slot 7: struct {u32 r3_rel_offset, u32 r3_seg_bytes}       (w44, w48)
      slot 8: u32 n8 (R2 logical paragraph count)
      slot 9: u32 n9 (stream chunk count)
    """
    fb = FlatBufferBuilder()
    id_off = fb.CreateString(sec_id or '')
    title_off = fb.CreateString(sec_title or '') if sec_title else None

    fb.StartTable(12)
    # Order verified to give exact Boox fos [4, 8, 0, 12, 20, 28, 36, 44, 52, 56] and ts=60
    if tail_count:
        fb.AddUint32(11, int(tail_count), 0, force=True)
    fb.AddUint32(9, int(n9), 0, force=True)
    fb.AddUint32(8, int(n8), 0, force=True)
    fb.AddTwoU32Struct(7, int(w44), int(w48))
    fb.AddTwoU32Struct(6, int(w36), 0)
    fb.AddTwoU32Struct(5, 0, int(w20))
    fb.AddTwoU32Struct(4, int(w20), int(w24))
    fb.AddTwoU32Struct(3, int(base_abs), int(w16))
    if title_off is not None:
        fb.AddOffset(1, title_off)
    fb.AddOffset(0, id_off)
    t = fb.EndTable()
    return fb.Finish(t)


def build_toc_entry(title, href, level, section_index, para_index):
    """
    TocEntry table:
      slot 0: string title
      slot 1: string href
      slot 2: u16 level (1-based TOC depth; omitted when 0)
      slot 3: u16 section_index (0-based index into root f6 Section list; omitted when 0)
      slot 4: u16 para_index (0-based local R2 paragraph index within that Section; omitted when 0)
    """
    fb = FlatBufferBuilder()
    title_off = fb.CreateString(title or '')
    href_off = fb.CreateString(href or '')
    fb.StartTable(5)
    # Match Boox layout order: slot1, slot0, then u16 slots 4,3,2
    fb.AddOffset(1, href_off)
    fb.AddOffset(0, title_off)
    if para_index:
        fb.AddUint16(4, _clamp_u16(para_index), 0)
    if section_index:
        fb.AddUint16(3, _clamp_u16(section_index), 0)
    if level:
        fb.AddUint16(2, _clamp_u16(level), 0)
    t = fb.EndTable()
    return fb.Finish(t)


def build_metadata_table(kv_pairs):
    """
    Metadata FlatBuffer: root table { slot0: vector of KeyValue tables }, KeyValue { slot0: key str, slot1: value str }.
    kv_pairs: list of (key, value) strings in desired order.
    """
    fb = FlatBufferBuilder()
    kv_offsets = []
    for k, v in kv_pairs:
        ko = fb.CreateString(str(k))
        vo = fb.CreateString(str(v))
        fb.StartTable(2)
        fb.AddOffset(1, vo)
        fb.AddOffset(0, ko)
        kv_offsets.append(fb.EndTable())
    vec_off = fb.CreateOffsetVector(kv_offsets)
    fb.StartTable(1)
    fb.AddOffset(0, vec_off)
    root_t = fb.EndTable()
    return fb.Finish(root_t)
