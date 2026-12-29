#!/usr/bin/env python3
"""
Inspect BOOX Picco .opub files (BFPE FlatBuffers container).

Pure Python 3 standard library. No third-party packages required.

Usage:
  python3 tools/opub_inspect.py book.opub [more.opub ...]
  python3 tools/opub_inspect.py book.opub --extract out_dir --text out_dir/book.txt
  python3 tools/opub_inspect.py --compare reference.opub candidate.opub
  python3 tools/opub_inspect.py book.opub --json
"""

import argparse
import json
import math
import struct
import sys
import zlib
from pathlib import Path


def u8(b, o):
    return b[o]


def u16(b, o):
    return struct.unpack_from("<H", b, o)[0]


def u32(b, o):
    return struct.unpack_from("<I", b, o)[0]


def i32(b, o):
    return struct.unpack_from("<i", b, o)[0]


class Table:
    """Lightweight schema-less FlatBuffers table view."""

    def __init__(self, buf, pos):
        self.buf = buf
        self.pos = pos
        if pos < 0 or pos + 4 > len(buf):
            raise ValueError(f"table offset {pos} out of range")
        vt = pos - i32(buf, pos)
        if vt < 0 or vt + 4 > len(buf):
            raise ValueError(f"invalid vtable pointer at {pos}")
        vts = u16(buf, vt)
        ts = u16(buf, vt + 2)
        if vts < 4 or vts > 2048 or vts % 2 != 0 or ts < 4 or ts > 65536:
            raise ValueError(f"implausible vtable/table size at {pos} (vts={vts}, ts={ts})")
        if vt + vts > len(buf) or pos + ts > len(buf):
            raise ValueError(f"table/vtable exceeds buffer at {pos}")
        self.vt = vt
        self.vts = vts
        self.ts = ts
        self.nfields = (vts - 4) // 2
        self.fos = [u16(buf, vt + 4 + 2 * i) for i in range(self.nfields)]
        for fo in self.fos:
            if fo and fo >= ts:
                raise ValueError(f"field offset {fo} >= table size {ts} at {pos}")

    def field_addr(self, index):
        if index < 0 or index >= self.nfields or self.fos[index] == 0:
            return None
        return self.pos + self.fos[index]

    def u8_field(self, index, default=None):
        a = self.field_addr(index)
        return self.buf[a] if a is not None else default

    def u32_field(self, index, default=None):
        a = self.field_addr(index)
        return u32(self.buf, a) if a is not None and a + 4 <= len(self.buf) else default

    def string_field(self, index):
        a = self.field_addr(index)
        if a is None or a % 4 != 0 or a + 4 > len(self.buf):
            return None
        return self.read_string_at(a)

    def table_field(self, index):
        a = self.field_addr(index)
        if a is None or a % 4 != 0 or a + 4 > len(self.buf):
            return None
        v = u32(self.buf, a)
        if v == 0 or v % 4 != 0:
            return None
        t = a + v
        try:
            return Table(self.buf, t)
        except ValueError:
            return None

    def span_field(self, index):
        a = self.field_addr(index)
        if a is None or a + 8 > len(self.buf):
            return None
        return (u32(self.buf, a), u32(self.buf, a + 4))

    def read_string_at(self, addr):
        """Read a FlatBuffers string via uoffset stored at addr (strict validation)."""
        b = self.buf
        if addr % 4 != 0 or addr + 4 > len(b):
            return None
        u = u32(b, addr)
        # Strings in FlatBuffers are 4-byte aligned; a real string uoffset is at least 4 (typically 8+).
        if u < 4 or u % 4 != 0:
            return None
        t = addr + u
        if t % 4 != 0 or t + 4 > len(b):
            return None
        n = u32(b, t)
        if n == 0 or n > 16 * 1024 * 1024 or t + 4 + n >= len(b):
            return None
        if b[t + 4 + n] != 0:
            return None
        try:
            s = b[t + 4 : t + 4 + n].decode("utf-8")
        except UnicodeDecodeError:
            return None
        for ch in s:
            if ord(ch) < 32 and ch not in "\t\n\r":
                return None
        return s


def open_root_table(b):
    """Return (table, layout_kind). Supports our FlatBuffers BFPE layout and flags other layouts."""
    if len(b) < 64:
        raise ValueError("file too small to be a BFPE OPUB container")
    if b[0:4] == b"BFPE":
        raise ValueError(
            "This file has raw 'BFPE' magic at byte 0 (different header variant, e.g. raw-magic container); "
            "this inspector expects the FlatBuffers-root BFPE layout used by booxtiles.com enginejs."
        )
    root = u32(b, 0)
    t = Table(b, root)
    a0 = t.field_addr(0)
    if a0 is None or b[a0 : a0 + 4] != b"BFPE":
        raise ValueError("root table field 0 is not inline 'BFPE' magic")
    return t


def span_list(b, root_t, field_index):
    sp = root_t.span_field(field_index)
    if sp is None:
        return []
    off, size = sp
    if off == 0 or size == 0:
        return []
    if off + size > len(b) or size % 8 != 0:
        raise ValueError(f"field {field_index} span ({off}, {size}) invalid for {size // 8} entries")
    out = []
    for k in range(size // 8):
        so, ss = struct.unpack_from("<II", b, off + k * 8)
        if so > 0 and so + ss <= len(b):
            out.append((so, ss))
    return out


def fb_at(b, off):
    """Open a standalone FlatBuffer buffer placed at absolute file offset `off`."""
    t = Table(b, off + u32(b, off))
    t._file_off = off  # keep reference for diagnostics
    return t


def vector_of_tables(t):
    a = t.field_addr(0)
    if a is None or a % 4 != 0:
        return []
    u = u32(t.buf, a)
    if u == 0 or u % 4 != 0:
        return []
    vec = a + u
    if vec + 4 > len(t.buf):
        return []
    n = u32(t.buf, vec)
    if n > 1_000_000 or vec + 4 + 4 * n > len(t.buf):
        return []
    out = []
    for i in range(n):
        ea = vec + 4 + 4 * i
        ev = u32(t.buf, ea)
        if ev == 0:
            continue
        try:
            out.append(Table(t.buf, ea + ev))
        except ValueError:
            pass
    return out


def png_chunk(tag, data):
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def write_gray_png(path, width, height, gray):
    if len(gray) != width * height:
        raise ValueError(f"pixel buffer size {len(gray)} != {width}x{height}")
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        raw.extend(gray[y * width : (y + 1) * width])
    png = (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
        + png_chunk(b"IDAT", zlib.compress(bytes(raw)))
        + png_chunk(b"IEND", b"")
    )
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_bytes(png)


def decode_image(b, off, size):
    t = fb_at(b, off)
    width = t.u32_field(4)
    height = t.u32_field(5)
    slot_type = t.u8_field(6)
    packed_flag = t.u8_field(7)
    wrap = t.table_field(1)
    data = b""
    if wrap is not None:
        a = wrap.field_addr(0)
        if a is not None and a % 4 == 0:
            u = u32(b, a)
            if u > 0 and u % 4 == 0:
                vec = a + u
                if vec + 4 <= len(b):
                    n = u32(b, vec)
                    if vec + 4 + n <= len(b):
                        data = b[vec + 4 : vec + 4 + n]

    w = width or 0
    h = height or 0
    pixels = None
    bpp = None
    if w > 0 and h > 0 and len(data) == w * h:
        bpp = 8
        pixels = data
    else:
        for candidate_bpp in (4, 2, 1):
            row_bytes = (w * candidate_bpp + 7) // 8
            if row_bytes * h == len(data) and w > 0 and h > 0:
                bpp = candidate_bpp
                max_val = (1 << candidate_bpp) - 1
                pixels = bytearray(w * h)
                for i in range(w * h):
                    bit_index = i * candidate_bpp
                    byte_idx = bit_index >> 3
                    shift = 8 - candidate_bpp - (bit_index & 7)
                    val = (data[byte_idx] >> shift) & max_val
                    # Empirically verified on booxtiles output: high sample value = white, 0 = black.
                    pixels[i] = round(255 * val / max_val)
                pixels = bytes(pixels)
                break

    return {
        "width": w,
        "height": h,
        "slot_type": slot_type,
        "packed_flag": packed_flag,
        "bpp": bpp,
        "data": data,
        "pixels": pixels,
    }


def _strict_table(b, t):
    try:
        return Table(b, t)
    except (ValueError, struct.error):
        return None


def _strict_str_at(b, addr, limit):
    """Strictly validate a string uoffset at inline address `addr` within record bound `limit`."""
    if addr % 4 != 0 or addr + 4 > limit:
        return None
    u = u32(b, addr)
    if u < 4 or u % 4 != 0:
        return None
    t = addr + u
    if t % 4 != 0 or t + 4 > limit:
        return None
    n = u32(b, t)
    if n == 0 or n > 16 * 1024 * 1024 or t + 4 + n >= limit:
        return None
    if b[t + 4 + n] != 0:
        return None
    try:
        s = b[t + 4 : t + 4 + n].decode("utf-8")
    except UnicodeDecodeError:
        return None
    for ch in s:
        if ord(ch) < 32 and ch not in "\t\n\r":
            return None
    return s, t + 4 + n + 1


def _block_kind_payload(b, t_pos, limit):
    tb = _strict_table(b, t_pos)
    if tb is None or not (t_pos < limit):
        return None, None, None
    kind = None
    payload_t = None
    for i in range(tb.nfields):
        fo = tb.fos[i]
        if not fo:
            continue
        p = tb.pos + fo
        if fo % 2 == 1 and kind is None:
            v = b[p]
            if 1 <= v <= 20:
                kind = v
        elif fo % 4 == 0 and payload_t is None:
            u = u32(b, p)
            if 4 <= u <= 4096 and u % 4 == 0 and p + u < limit and _strict_table(b, p + u) is not None:
                payload_t = p + u
    return tb, kind, payload_t


def _walk_record(b, t_pos, limit, visited, items, max_end_box, extra=None, image_mode=False):
    """Walk a FlatBuffer record's object graph, collecting text runs in reading order and measuring byte extent."""
    if t_pos in visited or t_pos + 4 > limit:
        return
    tb = _strict_table(b, t_pos)
    if tb is None:
        return
    visited.add(t_pos)
    max_end_box[0] = max(max_end_box[0], t_pos + tb.ts, tb.vt + tb.vts)

    # TextRun table shape: f0 (fo=4) string, f1 (fo=8) small scalar style_id
    if not image_mode and tb.nfields >= 2 and tb.fos[0] == 4 and tb.fos[1] == 8:
        sinfo = _strict_str_at(b, t_pos + 4, limit)
        if sinfo is not None:
            s, s_end = sinfo
            v1 = u32(b, t_pos + 8)
            is_scalar = v1 < 1_000_000
            if is_scalar and v1 >= 4 and v1 % 4 == 0:
                if _strict_table(b, t_pos + 8 + v1) is not None or _strict_str_at(b, t_pos + 8, limit) is not None:
                    is_scalar = False
            if is_scalar:
                item = {"kind": 1, "text": s, "style_id": v1}
                if extra:
                    item.update(extra)
                items.append(item)
                max_end_box[0] = max(max_end_box[0], s_end)
                return

    for i in range(tb.nfields):
        fo = tb.fos[i]
        if not fo:
            continue
        p = tb.pos + fo
        higher = [f for f in tb.fos if f > fo]
        span = (min(higher) - fo) if higher else (tb.ts - fo)
        max_end_box[0] = max(max_end_box[0], p + min(span, 8))
        if fo % 4 != 0 or span < 4:
            continue  # inline u8/u16 scalar
        u = u32(b, p)
        if u == 0 or u % 4 != 0:
            continue
        tgt = p + u
        if tgt < t_pos or tgt + 4 > limit:
            continue
        sub = _strict_table(b, tgt)
        if sub is not None:
            _walk_record(b, tgt, limit, visited, items, max_end_box, extra=extra, image_mode=image_mode)
        else:
            sinfo = _strict_str_at(b, p, limit)
            if sinfo is not None:
                max_end_box[0] = max(max_end_box[0], sinfo[1])
            else:
                # vector<uint8> payload (used by embedded bitmap tables when encountered)
                n = u32(b, tgt)
                if 8 <= n <= 8_000_000 and tgt + 4 + n <= limit:
                    max_end_box[0] = max(max_end_box[0], tgt + 4 + n)


def extract_section_items_exact(b, sec_table, stream_off, stream_len):
    """
    Exact section stream reader using the Section's R3 chunk table (`(offset, size)` per chunk).
    Returns None if the section uses a different Section layout so caller can fall back.
    """
    try:
        base = u32(b, sec_table.pos + 12) if sec_table.fos[3] == 12 else None
        w20 = u32(b, sec_table.pos + 20) if sec_table.fos[4] == 20 else None
        w44 = u32(b, sec_table.pos + 44) if len(sec_table.fos) > 7 and sec_table.fos[7] == 44 else None
        n8 = u32(b, sec_table.pos + 52) if len(sec_table.fos) > 8 and sec_table.fos[8] == 52 else None
        n9 = u32(b, sec_table.pos + 56) if len(sec_table.fos) > 9 and sec_table.fos[9] == 56 else None
        if base is None or base != stream_off or w20 != stream_len or w44 is None or n8 is None or n9 is None:
            return None
        if not (0 <= n9 <= 5_000_000 and 0 <= n8 <= 5_000_000):
            return None
        r3_pos = base + w44
        if r3_pos < 0 or r3_pos + 8 * n9 > len(b):
            return None
        r3 = []
        cur_d = 0
        for k in range(n9):
            boff, bsz = struct.unpack_from("<II", b, r3_pos + 8 * k)
            if boff + bsz > stream_len or boff % 8 != 0:
                return None
            r3.append((boff, bsz))
        items = []
        for k, (boff, bsz) in enumerate(r3):
            absp = base + boff
            try:
                tb = Table(b, absp + u32(b, absp))
            except Exception:
                return None
            if tb.nfields < 2 or tb.fos[0] != 7:
                return None
            kind = b[tb.pos + 7]
            inner = tb.table_field(1)
            if kind == 1 and inner is not None:
                s = inner.string_field(0)
                if s is not None:
                    items.append({"kind": 1, "text": s, "style_id": u32(b, inner.field_addr(1)) if inner.field_addr(1) else 0})
            elif kind == 2 and inner is not None:
                img_idx = u32(b, inner.field_addr(0)) if inner.field_addr(0) else None
                items.append({"kind": 2, "image_index": img_idx})
            elif kind == 3:
                param = inner.u32_field(0) if inner is not None else 0
                items.append({"kind": 3, "param": param or 0})
            elif kind == 4 and inner is not None:
                href = inner.string_field(8)
                # Text link records have slot 0 u8 == 1 and child TextRun at slot 1
                s0 = b[inner.field_addr(0)] if inner.field_addr(0) is not None else 0
                ct = inner.table_field(1) if inner.fos[1] % 4 == 0 else None
                if s0 == 1 and ct is not None and ct.string_field(0) is not None:
                    items.append({
                        "kind": 1,
                        "text": ct.string_field(0),
                        "style_id": u32(b, ct.field_addr(1)) if ct.field_addr(1) else 0,
                        "href": href,
                        "from_link": True,
                    })
                elif s0 == 2 and ct is not None:
                    img_idx = u32(b, ct.field_addr(0)) if ct.field_addr(0) else None
                    items.append({"kind": 2, "image_index": img_idx, "href": href, "from_link": True})
                else:
                    items.append({"kind": 4, "param": 0, "href": href})
        return items
    except Exception:
        return None


def extract_text_runs_from_stream(b, stream_off, stream_len):
    """
    Walk a section's block stream of standalone FlatBuffers Block records.

    Outer Block table: { kind: u8 (odd inline offset), payload: table (uoffset) }.
      kind 1 -> text run(s) inside payload ({text, style_id})
      kind 2 -> inline image reference: payload.f0 is index into root f8 image vector
      kind 3 -> separator / divider record (<hr>-like)
      kind 4 -> hyperlink: payload holds child text run(s) plus an href string field
    Record byte length is derived from the maximum extent of its reachable FlatBuffer graph
    (verified against the section's stored record count in field 9 across all sample books).
    """
    items = []
    limit = min(len(b), stream_off + stream_len)
    pos = stream_off
    while pos + 16 <= limit:
        u = u32(b, pos)
        t_pos = pos + u if 4 <= u <= 4096 and u % 4 == 0 else -1
        tb, kind, payload_t = _block_kind_payload(b, t_pos, limit) if t_pos > 0 else (None, None, None)
        if kind is None or payload_t is None or tb is None:
            pos += 4
            continue

        rec_items = []
        max_end_box = [pos + 4, t_pos + tb.ts]
        visited = set()

        if kind == 2:
            img_inner = _strict_table(b, payload_t)
            img_idx = img_inner.u32_field(0) if img_inner is not None else None
            rec_items.append({"kind": 2, "image_index": img_idx})
            visited.add(payload_t)
            max_end_box[0] = max(max_end_box[0], payload_t + (img_inner.ts if img_inner else 8))
        elif kind == 3:
            div_inner = _strict_table(b, payload_t)
            param = div_inner.u32_field(0) if div_inner is not None else 0
            rec_items.append({"kind": 3, "param": param or 0})
            visited.add(payload_t)
            max_end_box[0] = max(max_end_box[0], payload_t + (div_inner.ts if div_inner else 8))
        else:
            extra = None
            if kind == 4:
                # Find hyperlink target string inside payload table
                link_inner = _strict_table(b, payload_t)
                if link_inner is not None:
                    href = None
                    for i in range(link_inner.nfields):
                        s = link_inner.string_field(i)
                        if s and ("/" in s or "." in s or "#" in s or s.endswith("html") or s.endswith("xhtml")):
                            href = s
                            break
                    extra = {"href": href}
            # Walk payload contents (and root table string fields only for extent)
            _walk_record(b, payload_t, limit, visited, rec_items, max_end_box, extra=extra)
            # Root table extent (inline fields)
            for i in range(tb.nfields):
                a = tb.field_addr(i)
                if a is not None:
                    max_end_box[0] = max(max_end_box[0], a + min(tb.ts - tb.fos[i], 8))

        items.extend(rec_items)
        next_pos = (max(max_end_box[0], pos + 12) + 3) & ~3
        if next_pos <= pos:
            pos += 4
        else:
            pos = next_pos
    return items


def parse_opub(path):
    b = Path(path).read_bytes()
    root = open_root_table(b)

    meta = {}
    f4_span = root.span_field(4)
    if f4_span and f4_span[1] > 0:
        mtable = fb_at(b, f4_span[0])
        for kv in vector_of_tables(mtable):
            k = kv.string_field(0)
            v = kv.string_field(1)
            if k is not None:
                meta[k] = v

    toc = []
    for so, ss in span_list(b, root, 5):
        try:
            t = fb_at(b, so)
            title = t.string_field(0) or ""
            href = t.string_field(1) or ""
            toc.append({"title": title, "href": href})
        except ValueError:
            toc.append({"title": "", "href": "", "error": f"bad table at {so}"})

    images = []
    for so, ss in span_list(b, root, 8):
        images.append(decode_image(b, so, ss))

    sections = []
    for so, ss in span_list(b, root, 6):
        t = fb_at(b, so)
        sec_id = t.string_field(0) or ""
        sec_title = t.string_field(1) or ""
        stream_off = t.u32_field(3)
        stream_len = t.u32_field(4)
        items = []
        if stream_off is not None and stream_len is not None and 0 <= stream_off < len(b) and stream_off + stream_len <= len(b):
            items = extract_section_items_exact(b, t, stream_off, stream_len)
            if items is None:
                items = extract_text_runs_from_stream(b, stream_off, stream_len)
        sections.append(
            {
                "id": sec_id,
                "title": sec_title,
                "stream_offset": stream_off,
                "stream_bytes": stream_len,
                "text_run_count": sum(1 for x in items if x["kind"] == 1),
                "items": items,
            }
        )

    return {
        "path": str(path),
        "file_size": len(b),
        "metadata": meta,
        "toc": toc,
        "sections": sections,
        "images": images,
        "style_count": len(span_list(b, root, 7)),
    }


def summarize(book, max_toc=12, max_sections=8, include_text=False):
    images_summary = []
    for im in book["images"]:
        images_summary.append(
            {
                "width": im["width"],
                "height": im["height"],
                "slot_type": im["slot_type"],
                "bpp": im["bpp"],
                "bytes": len(im["data"]),
            }
        )
    sections_summary = []
    for s in book["sections"]:
        d = {
            "id": s["id"],
            "title": s["title"],
            "stream_offset": s["stream_offset"],
            "stream_bytes": s["stream_bytes"],
            "text_run_count": s["text_run_count"],
        }
        if include_text:
            d["texts"] = [x["text"] for x in s["items"] if x["kind"] == 1]
        sections_summary.append(d)
    return {
        "path": book["path"],
        "file_size": book["file_size"],
        "metadata": book["metadata"],
        "toc_entry_count": len(book["toc"]),
        "toc_preview": book["toc"][:max_toc],
        "section_count": len(book["sections"]),
        "style_count": book["style_count"],
        "image_count": len(book["images"]),
        "sections": sections_summary[:max_sections] if not include_text else sections_summary,
        "images_preview": images_summary[:16],
    }


def compare_books(ref, cand):
    diffs = []
    same_notes = []

    # Compare metadata except randomly generated per-run bookId UUID.
    m1 = {k: v for k, v in ref["metadata"].items() if k != "bookId"}
    m2 = {k: v for k, v in cand["metadata"].items() if k != "bookId"}
    for k in sorted(set(m1) | set(m2)):
        if m1.get(k) != m2.get(k):
            diffs.append(f"metadata[{k!r}]: ref={m1.get(k)!r} vs candidate={m2.get(k)!r}")
    if ref["metadata"].get("bookId") != cand["metadata"].get("bookId"):
        same_notes.append("bookId differs (expected: engine generates a fresh random UUID per conversion)")

    if ref["toc"] != cand["toc"]:
        diffs.append(f"TOC differs: ref has {len(ref['toc'])} entries, candidate has {len(cand['toc'])} entries")
        for i, (a, b_) in enumerate(zip(ref["toc"], cand["toc"])):
            if a != b_:
                diffs.append(f"  first differing TOC entry [{i}]: ref={a} vs cand={b_}")
                break
    else:
        same_notes.append(f"TOC identical ({len(ref['toc'])} entries)")

    if len(ref["sections"]) != len(cand["sections"]):
        diffs.append(f"section count differs: ref={len(ref['sections'])} vs candidate={len(cand['sections'])}")
    else:
        same_notes.append(f"spine section count identical ({len(ref['sections'])})")

    # Compare full ordered stream of text runs, inline images, dividers and link wrappers per section
    for idx, (s1, s2) in enumerate(zip(ref["sections"], cand["sections"])):
        items1 = [
            (x["kind"], x.get("text") if x["kind"] == 1 else (x.get("image_index") if x["kind"] == 2 else x.get("param")))
            for x in s1["items"]
        ]
        items2 = [
            (x["kind"], x.get("text") if x["kind"] == 1 else (x.get("image_index") if x["kind"] == 2 else x.get("param")))
            for x in s2["items"]
        ]
        if items1 != items2 or s1["id"] != s2["id"]:
            diffs.append(
                f"section[{idx}] ({s1['id']!r}) content items differ: ref={len(items1)} items vs cand={len(items2)} items"
            )
            for j, (a, b_) in enumerate(zip(items1, items2)):
                if a != b_:
                    diffs.append(f"  first diff item {j}: ref={str(a)[:100]} vs cand={str(b_)[:100]}")
                    break

    # Compare decoded images by dimensions and pixel data
    if len(ref["images"]) != len(cand["images"]):
        diffs.append(f"image count differs: ref={len(ref['images'])} vs candidate={len(cand['images'])}")
    else:
        img_diffs = 0
        for i, (im1, im2) in enumerate(zip(ref["images"], cand["images"])):
            p1 = im1["pixels"] if im1["pixels"] is not None else im1["data"]
            p2 = im2["pixels"] if im2["pixels"] is not None else im2["data"]
            if (im1["width"], im1["height"]) != (im2["width"], im2["height"]) or p1 != p2:
                img_diffs += 1
                if img_diffs <= 5:
                    diffs.append(
                        f"image[{i}] pixels differ: ref={im1['width']}x{im1['height']} ({len(p1)}B) vs cand={im2['width']}x{im2['height']} ({len(p2)}B)"
                    )
        if img_diffs == 0:
            same_notes.append(f"all {len(ref['images'])} images byte-identical after decoding")

    total_chars_ref = sum(len(x["text"]) for s in ref["sections"] for x in s["items"] if x["kind"] == 1)
    total_chars_cand = sum(len(x["text"]) for s in cand["sections"] for x in s["items"] if x["kind"] == 1)
    if total_chars_ref == total_chars_cand:
        same_notes.append(f"total extracted body text character count identical ({total_chars_ref} chars)")

    return {"identical_content": len(diffs) == 0, "notes": same_notes, "differences": diffs}


def main():
    ap = argparse.ArgumentParser(description="Inspect and compare BOOX Picco .opub files")
    ap.add_argument("files", nargs="*", help=".opub file(s) to inspect")
    ap.add_argument("--compare", nargs=2, metavar=("REFERENCE", "CANDIDATE"), help="compare two .opub files")
    ap.add_argument("--json", action="store_true", help="output full summary as JSON")
    ap.add_argument("--extract", metavar="DIR", help="extract embedded images as PNGs into DIR/<book_stem>/")
    ap.add_argument("--text", metavar="FILE", help="write extracted plain body text to FILE (single input only)")
    ap.add_argument("--all-text", action="store_true", help="include full text lists in --json output")
    args = ap.parse_args()

    if args.compare:
        ref = parse_opub(args.compare[0])
        cand = parse_opub(args.compare[1])
        rep = compare_books(ref, cand)
        if args.json:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
        else:
            print(f"Reference: {args.compare[0]} ({ref['file_size']} bytes)")
            print(f"Candidate: {args.compare[1]} ({cand['file_size']} bytes)")
            for n in rep["notes"]:
                print(f"  [OK] {n}")
            for d in rep["differences"]:
                print(f"  [DIFF] {d}")
            print("RESULT:", "CONTENT IDENTICAL" if rep["identical_content"] else "DIFFERENCES FOUND")
        sys.exit(0 if rep["identical_content"] else 1)

    if not args.files:
        ap.print_help()
        sys.exit(2)

    for f in args.files:
        book = parse_opub(f)
        if args.json:
            print(json.dumps(summarize(book, include_text=args.all_text), ensure_ascii=False, indent=2))
        else:
            m = book["metadata"]
            print(f"=== {f} ({book['file_size']:,} bytes) ===")
            print(f"  Title:     {m.get('title', '')}")
            print(f"  Creator:   {m.get('creator', '')}")
            print(f"  Language:  {m.get('language', '')}")
            print(f"  ISBN/ID:   {m.get('isbn', '')}  (bookId: {m.get('bookId', '')})")
            print(f"  MD5(meta): {m.get('md5sum', '')}")
            print(f"  TOC entries: {len(book['toc'])}, Spine sections: {len(book['sections'])}, Styles: {book['style_count']}, Images: {len(book['images'])}")
            print("  TOC preview:")
            for t in book["toc"][:8]:
                print(f"    - {t['title']}  ->  {t['href']}")
            if len(book["toc"]) > 8:
                print(f"    ... ({len(book['toc']) - 8} more)")
            print("  First sections:")
            for s in book["sections"][:4]:
                sample_texts = [x["text"][:40] for x in s["items"] if x["kind"] == 1][:2]
                print(f"    - id={s['id']!r} title={s['title']!r} runs={s['text_run_count']} sample={sample_texts}")
            covers = []
            for k in ("cover-origin", "cover-middle", "cover-small", "cover-tiny"):
                if k in m:
                    try:
                        idx = int(m[k])
                        if 0 <= idx < len(book["images"]):
                            im = book["images"][idx]
                            covers.append(f"{k}=#{idx}({im['width']}x{im['height']}, {im['bpp']}bpp)")
                    except ValueError:
                        pass
            if covers:
                print("  Covers:    " + ", ".join(covers))

        if args.extract:
            stem = Path(f).stem
            out_dir = Path(args.extract) / stem
            out_dir.mkdir(parents=True, exist_ok=True)
            for i, im in enumerate(book["images"]):
                if im["pixels"] is not None:
                    write_gray_png(out_dir / f"img_{i:04d}_{im['width']}x{im['height']}.png", im["width"], im["height"], im["pixels"])
            print(f"  Extracted {len(book['images'])} images to {out_dir}" if not args.json else "", end="" if args.json else "\n")

    if args.text:
        if len(args.files) != 1:
            print("--text requires exactly one input .opub file", file=sys.stderr)
            sys.exit(2)
        book = parse_opub(args.files[0])
        lines = []
        for s in book["sections"]:
            for x in s["items"]:
                if x["kind"] == 1:
                    lines.append(x["text"])
        Path(args.text).parent.mkdir(parents=True, exist_ok=True)
        Path(args.text).write_text("\n\n".join(lines) + "\n", encoding="utf-8")
        print(f"Wrote extracted text to {args.text} ({len(lines)} text runs)")


if __name__ == "__main__":
    main()
