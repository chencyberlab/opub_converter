"""
Pure-Python FlatBuffers writer (backward builder) and minimal schema-less reader.

Each standalone FlatBuffer produced by Finish() is a standard FlatBuffers buffer:
  [u32 root_uoffset][... padding/vtable/table/strings ...]
with 4-byte alignment of length so buffers can be concatenated at aligned offsets.
"""
import struct


class FlatBufferBuilder:
    def __init__(self):
        self.buf = bytearray()  # current tail segment in final left-to-right order
        self.minalign = 1
        self.vtable = None
        self.vtable_sizes = None

    def Offset(self):
        return len(self.buf)

    def _prepend(self, data):
        self.buf[:0] = data

    def PreAlign(self, size_to_prepend, alignment):
        if alignment > self.minalign:
            self.minalign = alignment
        if alignment > 1:
            pad = (-(len(self.buf) + size_to_prepend)) % alignment
            if pad:
                self._prepend(b"\x00" * pad)

    # ---- Scalar prepends (used inside vectors / structs) ----
    def PrependUint8(self, v):
        self.PreAlign(1, 1)
        self._prepend(struct.pack("<B", v & 0xFF))

    def PrependUint16(self, v):
        self.PreAlign(2, 2)
        self._prepend(struct.pack("<H", v & 0xFFFF))

    def PrependUint32(self, v):
        self.PreAlign(4, 4)
        self._prepend(struct.pack("<I", v & 0xFFFFFFFF))

    def PrependFloat32(self, v):
        self.PreAlign(4, 4)
        self._prepend(struct.pack("<f", v))

    def PrependUOffsetTRelative(self, target_off):
        self.PreAlign(4, 4)
        rel = (len(self.buf) + 4) - target_off
        self._prepend(struct.pack("<I", rel))

    # ---- Objects ----
    def CreateString(self, s):
        raw = s.encode("utf-8") if isinstance(s, str) else bytes(s)
        # Final layout (low -> high address): [u32 length][utf8 bytes][0][trailing pad]
        self.PreAlign(len(raw) + 1, 4)
        self._prepend(b"\x00")
        self._prepend(raw)
        self.PrependUint32(len(raw))
        return self.Offset()

    def CreateByteVector(self, data):
        data = bytes(data)
        n = len(data)
        self.PreAlign(n + 4, 4)
        self._prepend(data)
        self.PrependUint32(n)
        return self.Offset()

    def CreateU16Vector(self, values):
        n = len(values)
        self.PreAlign(2 * n + 4, 4)
        for v in reversed(values):
            self.PrependUint16(v)
        self.PrependUint32(n)
        return self.Offset()

    def CreateOffsetVector(self, offsets):
        n = len(offsets)
        self.PreAlign(4 * n + 4, 4)
        for off in reversed(offsets):
            self.PrependUOffsetTRelative(off)
        self.PrependUint32(n)
        return self.Offset()

    # ---- Tables ----
    def StartTable(self, num_fields):
        self.vtable = [0] * num_fields
        self.vtable_sizes = [0] * num_fields

    def TrackField(self, slot, field_off_from_end, size):
        if slot >= len(self.vtable):
            extra = slot + 1 - len(self.vtable)
            self.vtable.extend([0] * extra)
            self.vtable_sizes.extend([0] * extra)
        self.vtable[slot] = field_off_from_end
        self.vtable_sizes[slot] = size

    def AddUint8(self, slot, value, default=0, force=False):
        if value == default and not force:
            return
        self.PrependUint8(value)
        self.TrackField(slot, self.Offset(), 1)

    def AddUint16(self, slot, value, default=0, force=False):
        if value == default and not force:
            return
        self.PrependUint16(value)
        self.TrackField(slot, self.Offset(), 2)

    def AddUint32(self, slot, value, default=0, force=False):
        if value == default and not force:
            return
        self.PrependUint32(value)
        self.TrackField(slot, self.Offset(), 4)

    def AddOffset(self, slot, target_off, force=False):
        if (not target_off) and not force:
            return
        self.PrependUOffsetTRelative(target_off)
        self.TrackField(slot, self.Offset(), 4)

    def AddTwoU32Struct(self, slot, a, b):
        self.PreAlign(8, 4)
        self._prepend(struct.pack("<II", a & 0xFFFFFFFF, b & 0xFFFFFFFF))
        self.TrackField(slot, self.Offset(), 8)

    def AddLengthStruct(self, slot, value, unit):
        self.PreAlign(8, 4)
        self._prepend(struct.pack("<fI", float(value), int(unit) & 0xFFFFFFFF))
        self.TrackField(slot, self.Offset(), 8)

    def EndTable(self):
        # Prepend 4-byte soffset placeholder (aligned to 4)
        self.PreAlign(4, 4)
        self._prepend(b"\x00\x00\x00\x00")
        table_off = self.Offset()  # distance from end of buffer to table start (soffset position)

        # Compute field offsets (fo) from table start: field start is f_off from end; table start is table_off from end.
        # In final layout table start is earlier (larger distance from end), so fo = table_off - f_off.
        fos = [0 if f_off == 0 else (table_off - f_off) for f_off in self.vtable]

        # Table inline size ts: max(fo + size) over present fields, aligned to 4 (safe superset)
        ts = 4
        for i, fo in enumerate(fos):
            if fo:
                ts = max(ts, fo + self.vtable_sizes[i])
        ts = (ts + 3) & ~3

        # Trim trailing absent vtable slots
        end = len(fos)
        while end > 0 and fos[end - 1] == 0:
            end -= 1
        fos_trim = fos[:end]
        vtsize = 4 + 2 * end

        # Build vtable bytes and prepend (aligned to 2 bytes relative to buffer end)
        vt_bytes = struct.pack("<HH", vtsize, ts) + b"".join(struct.pack("<H", fo) for fo in fos_trim)
        pad = (-(len(self.buf) + len(vt_bytes))) % 2
        if pad:
            self._prepend(b"\x00" * pad)
        self._prepend(vt_bytes)

        vt_off = self.Offset()  # distance from end to vtable start
        soffset = vt_off - table_off  # positive: table_pos - vt_pos == vt_off_from_end - table_off_from_end
        pos_in_buf = len(self.buf) - table_off  # index of table start (soffset slot) in self.buf
        struct.pack_into("<i", self.buf, pos_in_buf, soffset)

        self.vtable = None
        self.vtable_sizes = None
        return table_off

    def Finish(self, root_table_off):
        # Align total buffer length to minalign (at least 4), then write root uoffset at byte 0.
        ma = max(4, self.minalign)
        self.PreAlign(4, ma)
        self.PrependUOffsetTRelative(root_table_off)
        # Ensure total length is a multiple of 4 (pad at very front before root uoffset? Padding must NOT go at byte 0 because root uoffset is at byte 0).
        # PreAlign(4, ma) already guaranteed len(buf)+4 divisible by ma (multiple of 4), and PrependUOffsetTRelative did PreAlign(4,4) (pad=0 since len(buf)+4 was aligned). So len(buf) is a multiple of 4.
        assert len(self.buf) % 4 == 0
        return bytes(self.buf)


class Table:
    """Minimal read-only FlatBuffers table view (used for parsing style templates and verification)."""
    def __init__(self, buf, pos):
        self.buf = buf
        self.pos = pos
        if pos < 0 or pos + 4 > len(buf):
            raise ValueError(f"table offset {pos} out of range")
        vt = pos - struct.unpack_from("<i", buf, pos)[0]
        if vt < 0 or vt + 4 > len(buf):
            raise ValueError("bad vtable offset")
        vts, ts = struct.unpack_from("<HH", buf, vt)
        if vts < 4 or vts % 2 != 0 or ts < 4:
            raise ValueError("bad vtable/table size")
        self.vt = vt
        self.vts = vts
        self.ts = ts
        self.fos = [struct.unpack_from("<H", buf, vt + 4 + 2 * i)[0] for i in range((vts - 4) // 2)]
        for fo in self.fos:
            if fo and fo >= ts:
                raise ValueError("field offset >= ts")

    def addr(self, i):
        if i >= len(self.fos) or self.fos[i] == 0:
            return None
        return self.pos + self.fos[i]

    def string_field(self, i):
        a = self.addr(i)
        if a is None or a % 4 != 0 or a + 4 > len(self.buf):
            return None
        u = struct.unpack_from("<I", self.buf, a)[0]
        t = a + u
        if u < 4 or t + 4 > len(self.buf):
            return None
        n = struct.unpack_from("<I", self.buf, t)[0]
        if t + 4 + n >= len(self.buf) or self.buf[t + 4 + n] != 0:
            return None
        try:
            return self.buf[t + 4 : t + 4 + n].decode("utf-8")
        except UnicodeDecodeError:
            return None

    def table_field(self, i):
        a = self.addr(i)
        if a is None or a % 4 != 0 or a + 4 > len(self.buf):
            return None
        u = struct.unpack_from("<I", self.buf, a)[0]
        if u == 0 or u % 4 != 0:
            return None
        t = a + u
        try:
            return Table(self.buf, t)
        except ValueError:
            return None
