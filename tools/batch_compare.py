#!/usr/bin/env python3
"""
Batch differential validator & comparator: native pure-Python OPUBs vs official Boox-engine OPUBs.

Usage:
  # When native outputs use `-native` suffix in output/ and official outputs live alongside as <stem>.opub:
  python3 tools/batch_compare.py
  python3 tools/batch_compare.py --nat-dir output --off-dir output --suffix=-native
  python3 tools/batch_compare.py --details <stem>

Reports are written to .tmp/compare_report.json (never inside the clean .opub output folder).

Stdlib only. Never modifies OPUB files or makes network requests.
"""
import argparse
import collections
import json
import math
import re
import struct
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from native_opub.fb import Table  # noqa: E402
from native_opub.styles import LEN_SLOTS  # noqa: E402

U32 = '<I'
U16 = '<H'


def u32(buf, o):
    return struct.unpack_from('<I', buf, o)[0]


def u16(buf, o):
    return struct.unpack_from('<H', buf, o)[0]


def spans_of(b, root_t, idx):
    a = root_t.addr(idx)
    if not a:
        return []
    o, sz = struct.unpack_from('<II', b, a)
    if not o or not sz:
        return []
    return [struct.unpack_from('<II', b, o + 8 * k) for k in range(sz // 8)]


def norm_text(s):
    return re.sub(r'\s+', '', s)


def shingles(s, size=30, stride=15):
    ns = norm_text(s)
    if len(ns) < size:
        return [ns] if ns else []
    return [ns[i:i + size] for i in range(0, len(ns) - size + 1, stride)]


def parse_file(path, strict=False):
    b = Path(path).read_bytes()
    errs = []
    if strict:
        if b[40:44] != b'\x00\x01\x00\x03':
            errs.append(f'bad header 40..43: {b[40:44].hex()}')
        if b[44:48] != b'BFPE':
            errs.append('missing BFPE magic')
    root_t = Table(b, u32(b, 0))
    f5 = spans_of(b, root_t, 5)
    f6 = spans_of(b, root_t, 6)
    f7 = spans_of(b, root_t, 7)
    f8 = spans_of(b, root_t, 8)
    n_sty, n_img = len(f7), len(f8)

    # Style & image tables sanity
    bg_cnt = 0
    for k, (so, ss) in enumerate(f7):
        st = Table(b, so + u32(b, so))
        for s in LEN_SLOTS:
            a = st.addr(s)
            if a is not None:
                fv, uv = struct.unpack_from('<fI', b, a)
                if not math.isfinite(fv):
                    errs.append(f'sty[{k}] slot {s} non-finite length {fv}')
                if s == 5 and fv <= 0:
                    errs.append(f'sty[{k}] font-size <= 0: {(fv, uv)}')
                if s == 17 and fv <= 0:
                    errs.append(f'sty[{k}] line-height <= 0: {(fv, uv)}')
                if s in (31, 33, 35, 37) and fv < 0:
                    errs.append(f'sty[{k}] negative padding slot {s}: {(fv, uv)}')
                if strict and uv == 4:
                    errs.append(f'sty[{k}] slot {s} uses unsupported unit 4 (rem)')
        if strict and st.addr(11) is not None:
            dt = st.table_field(11)
            if dt is not None and dt.addr(1) is not None and b[dt.addr(1)] not in (0, 1, 2, 3, 4, 5, 6, 7):
                errs.append(f'sty[{k}] unexpected dec bitmask {b[dt.addr(1)]}')
        if st.addr(45) is not None:
            bg_cnt += 1
            if strict:
                bgt = st.table_field(45)
                if bgt is None or bgt.addr(1) is None:
                    errs.append(f'sty[{k}] bad bg sub-table')
                else:
                    bgc = u32(b, bgt.addr(1))
                    bg_alpha = (bgc >> 24) & 0xFF
                    tc = u32(b, st.addr(3)) if st.addr(3) else 0xFF000000
                    if bg_alpha == 0:
                        errs.append(f'sty[{k}] zero-alpha transparent bg sub-table {hex(bgc)}')
                    elif bg_alpha >= 200 and (bgc & 0xFFFFFF) == (tc & 0xFFFFFF):
                        errs.append(f'sty[{k}] opaque bg equals text color {hex(tc)} (invisible text)!')
                    elif bgc == 0xFF000000:
                        # Opaque black background is only a problem when paired with dark/absent text color
                        # (white text on black background, e.g. captions, is legitimate).
                        r_c, g_c, b_c = (tc >> 16) & 0xFF, (tc >> 8) & 0xFF, tc & 0xFF
                        if max(r_c, g_c, b_c) < 160:
                            errs.append(f'sty[{k}] opaque black bg with dark/absent text color {hex(tc)}!')

    img_dims = []
    img_types = []
    for k, (iso, iss) in enumerate(f8):
        it = Table(b, iso + u32(b, iso))
        w, h = u32(b, it.addr(4)), u32(b, it.addr(5))
        img_dims.append((w, h))
        img_types.append((b[it.addr(6)], b[it.addr(7)]))
        if strict and (w <= 0 or h <= 0 or w > 8192 or h > 8192):
            errs.append(f'img[{k}] suspicious dims {(w, h)}')

    a5 = root_t.addr(11)
    f11_off, f11_sz = struct.unpack_from('<II', b, a5) if a5 else (0, 0)

    sec_infos = []
    sec_n8 = []
    total_n8 = 0
    kinds = collections.Counter()
    r2_a = collections.Counter()
    link_s0 = collections.Counter()
    ref_body_img_dims = collections.Counter()  # multiset of dimensions of images referenced by body chunks (dedup-invariant)
    ws_paras = 0
    nbsp_blocks = 0
    blank_blocks = 0  # no image, link or visible text (e.g. only <br>)
    blank_secs = []
    text_parts = []

    for si, (so, ss) in enumerate(f6):
        t = Table(b, so + u32(b, so))
        base = u32(b, t.addr(3))
        w16 = u32(b, t.pos + 16)
        slen = u32(b, t.addr(4))
        w24 = u32(b, t.pos + 24)
        w36 = u32(b, t.addr(6))
        w44 = u32(b, t.addr(7))
        w48 = u32(b, t.pos + 48)
        n8 = u32(b, t.addr(8))
        n9 = u32(b, t.addr(9))
        if strict:
            if base % 8 != 0 or base + w16 != so or so + ss > len(b):
                errs.append(f'sec[{si}] base/w16/span mismatch')
            if not (w24 == 20 * n8 and w36 == slen + w24 and w44 == ((w36 + 7) & ~7) and w48 >= 8 * n9 and w16 == w44 + w48):
                errs.append(f'sec[{si}] section layout sizes inconsistent')
            if n8 < 1 or n9 < 1:
                errs.append(f'sec[{si}] n8={n8} n9={n9} < 1')

        r2 = [struct.unpack_from('<5I', b, base + slen + 20 * k) for k in range(n8)]
        dc = 0
        for r in r2:
            if strict and (r[3] != dc or not (1 <= r[1] <= n_sty)):
                errs.append(f'sec[{si}] R2 d/bref invariant failed: d={r[3]} dc={dc} bref={r[1]}')
            r2_a[r[0]] += 1
            dc += r[4]
        if strict and dc != n9:
            errs.append(f'sec[{si}] sum(e)={dc} != n9={n9}')

        ctxt = []
        ckind = []
        k_para = {}
        for r_i, r in enumerate(r2):
            for kk in range(r[3], min(n9, r[3] + r[4])):
                k_para[kk] = r_i

        max_c_end = 0
        for k in range(n9):
            boff, bsz = struct.unpack_from('<II', b, base + w44 + 8 * k)
            max_c_end = max(max_c_end, boff + bsz)
            absp = base + boff
            if strict and (boff % 8 != 0 or boff + bsz > slen or bsz % 4 != 0):
                errs.append(f'sec[{si}] chunk[{k}] offset/size out of stream bounds')
                ckind.append(-1)
                ctxt.append('')
                continue
            tb = Table(b, absp + u32(b, absp))
            kind = b[tb.addr(0)]
            kinds[kind] += 1
            inner = tb.table_field(1)
            ckind.append(kind)
            if strict and inner is None:
                errs.append(f'sec[{si}] chunk[{k}] kind={kind} missing inner payload')
                ctxt.append('')
                continue

            if kind == 1:
                s = inner.string_field(0) or ''
                if strict and (not s or len(s.encode('utf-8')) > 200 or not (1 <= u32(b, inner.addr(1)) <= n_sty)):
                    errs.append(f'sec[{si}] chunk[{k}] bad TextRun (len={len(s)}, sref={u32(b, inner.addr(1)) if inner.addr(1) else None})')
                if strict and '\r' in s:
                    errs.append(f'sec[{si}] chunk[{k}] stray CR (\\r) in TextRun')
                ctxt.append(s)
            elif kind == 2:
                im = u32(b, inner.addr(0))
                if strict and not (0 <= im < n_img and 1 <= u32(b, inner.addr(1)) <= n_sty):
                    errs.append(f'sec[{si}] chunk[{k}] bad image chunk ref')
                if 0 <= im < n_img:
                    ref_body_img_dims[img_dims[im]] += 1
                ctxt.append('')
            elif kind == 3:
                param = u32(b, inner.addr(0)) if inner.addr(0) else 0
                if strict:
                    # Official uses param=0 outside <pre> and 1-based style_ref (1..n_sty) inside <pre>.
                    if param is None or param > n_sty:
                        errs.append(f'sec[{si}] chunk[{k}] br param {param} out of f7 style bounds (0..{n_sty})')
                ctxt.append('')
            elif kind == 4:
                s0 = b[inner.addr(0)]
                link_s0[s0] += 1
                if strict and (inner.ts != 24 or tuple(inner.fos) != (4, 16, 5, 6, 8, 10, 12, 14, 20)):
                    errs.append(f'sec[{si}] chunk[{k}] Link inner ts/fos mismatch')
                ct = inner.table_field(1)
                if ct is None:
                    if strict:
                        errs.append(f'sec[{si}] chunk[{k}] Link missing child table')
                    ctxt.append('')
                elif s0 == 1:
                    s = ct.string_field(0) or ''
                    if strict and (not s or not (1 <= u32(b, ct.addr(1)) <= n_sty)):
                        errs.append(f'sec[{si}] chunk[{k}] bad Link TextRun')
                    ctxt.append(s)
                elif s0 == 2:
                    im = u32(b, ct.addr(0))
                    if strict and not (0 <= im < n_img and 1 <= u32(b, ct.addr(1)) <= n_sty):
                        errs.append(f'sec[{si}] chunk[{k}] bad Link ImageRef')
                    if 0 <= im < n_img:
                        ref_body_img_dims[img_dims[im]] += 1
                    ctxt.append('')
                else:
                    if strict:
                        errs.append(f'sec[{si}] chunk[{k}] unexpected Link s0={s0}')
                    ctxt.append('')
                if strict:
                    href = inner.string_field(8)
                    tt = b[inner.addr(2)] if inner.addr(2) else None
                    if not href or tt not in (1, 3):
                        errs.append(f'sec[{si}] chunk[{k}] Link href/target_type invalid')
                    else:
                        v3 = u16(b, inner.addr(3))
                        if v3 != (si if tt == 1 else 0):
                            errs.append(f'sec[{si}] chunk[{k}] Link v3={v3} != expected {si if tt == 1 else 0}')
                        v4, v5 = u16(b, inner.addr(4)), u16(b, inner.addr(5))
                        v6, v7 = u16(b, inner.addr(6)), u16(b, inner.addr(7))
                        if v4 != v5 or v4 >= max(1, n8) or v6 != v7:
                            errs.append(f'sec[{si}] chunk[{k}] Link u16 pair invariant failed')
            else:
                if strict:
                    errs.append(f'sec[{si}] chunk[{k}] unknown kind {kind}')
                ctxt.append('')

        if strict and n9 > 0 and max_c_end != slen:
            errs.append(f'sec[{si}] last chunk end {max_c_end} != stream_bytes {slen}')

        visible = 0
        for r in r2:
            a_, _, _, d_, e_ = r
            if a_ == 11:
                continue
            if any(kd in (2, 4) for kd in ckind[d_:d_ + e_]) or ''.join(ctxt[d_:d_ + e_]).strip():
                visible += 1
            else:
                blank_blocks += 1
            row_kinds = ckind[d_:d_ + e_]
            row_txt = ''.join(ctxt[d_:d_ + e_])
            if row_kinds and all(kd == 1 for kd in row_kinds):
                if not row_txt.strip(' \t\r\n'):
                    if row_txt.strip() == '':
                        ws_paras += 1
                    else:
                        nbsp_blocks += 1

        if not visible:
            blank_secs.append(si)
        sec_txt = ''.join(ctxt)
        text_parts.append(sec_txt)
        sec_n8.append(n8)
        total_n8 += n8
        sec_infos.append({
            'id': t.string_field(0) or '',
            'title': t.string_field(1) or '',
            'n8': n8,
            'n9': n9,
            'text': sec_txt,
        })

    if strict:
        if blank_blocks:
            errs.append(f'blank paragraphs (no visible content): {blank_blocks}')
        if blank_secs:
            errs.append(f'blank sections (crash Picco paginator): {blank_secs[:8]}')
        if ws_paras:
            errs.append(f'whitespace-only text paragraphs: {ws_paras}')
        if f11_sz != 8 * total_n8:
            errs.append(f'f11 size {f11_sz} != 8*total_n8 ({8 * total_n8})')
        else:
            idx = 0
            f11_bad = False
            for si, n8 in enumerate(sec_n8):
                for ri in range(n8):
                    if struct.unpack_from('<II', b, f11_off + 8 * idx) != (si, ri):
                        f11_bad = True
                    idx += 1
            if f11_bad:
                errs.append('f11 pairs mismatch (section_index, local_para_index) sequence')
        for k, (to, ts) in enumerate(f5):
            tt = Table(b, to + u32(b, to))
            sec_i = u16(b, tt.addr(3)) if tt.addr(3) else 0
            par_i = u16(b, tt.addr(4)) if tt.addr(4) else 0
            if sec_i >= len(f6) or par_i >= max(1, sec_n8[sec_i] if sec_i < len(sec_n8) else 0):
                errs.append(f'toc[{k}] out-of-bounds target sec={sec_i} par={par_i}')

    # Metadata
    meta = {}
    m_a = root_t.addr(4)
    if m_a:
        m_off, m_sz = struct.unpack_from('<II', b, m_a)
        mt = Table(b, m_off + u32(b, m_off))
        vec_a = mt.addr(0)
        if vec_a:
            vec = vec_a + u32(b, vec_a)
            nn = u32(b, vec)
            for i in range(nn):
                kv = Table(b, vec + 4 + 4 * i + u32(b, vec + 4 + 4 * i))
                kk = kv.string_field(0)
                vv = kv.string_field(1)
                if kk and vv is not None:
                    meta[kk] = vv
    if strict:
        for k, v in meta.items():
            if k.startswith(('cover-', 'external-cover-')) and v.isdigit():
                ci = int(v)
                if not (0 <= ci < n_img):
                    errs.append(f'metadata {k}={ci} out of image bounds')
                elif img_dims[ci][0] <= 0 or img_dims[ci][1] <= 0:
                    errs.append(f'metadata {k}={ci} points to zero-size image')

    # TOC list
    toc_list = []
    for to, ts in f5:
        tt = Table(b, to + u32(b, to))
        toc_list.append((
            tt.string_field(0) or '',
            tt.string_field(1) or '',
            u16(b, tt.addr(2)) if tt.addr(2) else 0,
            u16(b, tt.addr(3)) if tt.addr(3) else 0,
            u16(b, tt.addr(4)) if tt.addr(4) else 0,
        ))

    return {
        'path': str(path),
        'size': len(b),
        'errs': errs,
        'secs': len(f6),
        'sty': n_sty,
        'img': n_img,
        'tocs': len(f5),
        'kinds': dict(kinds),
        'r2_a': dict(r2_a),
        'link_s0': dict(link_s0),
        'bg_cnt': bg_cnt,
        'ws_paras': ws_paras,
        'nbsp_blocks': nbsp_blocks,
        'max_img_mp': round(max((w * h for w, h in img_dims), default=0) / 1e6, 3),
        'ref_body_img_dims': ref_body_img_dims,
        'sec_infos': sec_infos,
        'toc_list': toc_list,
        'meta': meta,
    }


def compare_pair(nat_path, off_path):
    N = parse_file(nat_path, strict=True)
    O = parse_file(off_path, strict=False)

    # Global text shingle recall (sampled to <=4000 shingles so 6 MB books compare in <0.2s)
    nat_secs_norm = [norm_text(s['text']) for s in N['sec_infos']]
    nat_text_norm = ''.join(nat_secs_norm)
    uniq_sh = list(set(s for si in O['sec_infos'] for s in shingles(si['text']) if s))
    if uniq_sh:
        step = max(1, len(uniq_sh) // 4000)
        sample_sh = uniq_sh[::step][:4000]
        hit = sum(1 for s in sample_sh if s in nat_text_norm)
        recall = hit / len(sample_sh)
    else:
        recall = 1.0

    # Per-section text coverage against candidate matching native sections (fast local haystacks)
    nat_id_to_idx = {}
    for i, s in enumerate(N['sec_infos']):
        nat_id_to_idx.setdefault(s['id'], i)
    weak_secs = []
    for si, s in enumerate(O['sec_infos']):
        sh = list(set(s for s in shingles(s['text'], size=25, stride=25) if s))
        if len(sh) < 3:
            continue
        if len(sh) > 60:
            sh = sh[::max(1, len(sh) // 60)][:60]
        cand = {si, si - 1, si + 1}
        if s['id'] in nat_id_to_idx:
            cand.add(nat_id_to_idx[s['id']])
        haystack = ''.join(nat_secs_norm[j] for j in sorted(cand) if 0 <= j < len(nat_secs_norm))
        h = sum(1 for x in sh if x in haystack)
        r = h / len(sh)
        if r < 0.90:
            # Confirm against whole-book text to avoid false positives from cross-section block flow
            h2 = sum(1 for x in sh if x in nat_text_norm)
            r2 = h2 / len(sh)
            if r2 < 0.90:
                weak_secs.append((si, s['id'], round(r2, 3), len(s['text'])))

    # Image multiset comparison (dims referenced in body)
    o_imgs = O['ref_body_img_dims']
    n_imgs = N['ref_body_img_dims']
    img_matched = sum(min(c, n_imgs.get(dim, 0)) for dim, c in o_imgs.items())
    img_off_total = sum(o_imgs.values())
    img_nat_total = sum(n_imgs.values())
    img_recall = (img_matched / img_off_total) if img_off_total else 1.0

    # TOC title/level positional agreement
    o_t = O['toc_list']
    n_t = N['toc_list']
    t_pair_n = min(len(o_t), len(n_t))
    t_title_match = sum(1 for i in range(t_pair_n) if o_t[i][0] == n_t[i][0])
    t_lvl_match = sum(1 for i in range(t_pair_n) if o_t[i][2] == n_t[i][2])

    return {
        'stem': Path(nat_path).name,
        'size_nat': N['size'],
        'size_off': O['size'],
        'errors': N['errs'][:15],
        'err_count': len(N['errs']),
        'secs': (O['secs'], N['secs']),
        'styles': (O['sty'], N['sty']),
        'imgs_f8': (O['img'], N['img']),
        'max_img_mp': (O['max_img_mp'], N['max_img_mp']),
        'kinds_off': O['kinds'],
        'kinds_nat': N['kinds'],
        'r2_a_off': O['r2_a'],
        'r2_a_nat': N['r2_a'],
        'links_s0_off': O['link_s0'],
        'links_s0_nat': N['link_s0'],
        'bg_cnt': (O['bg_cnt'], N['bg_cnt']),
        'nbsp_blocks': N['nbsp_blocks'],
        'text_recall': round(recall, 4),
        'weak_secs': weak_secs[:8],
        'body_img_recall': round(img_recall, 4),
        'body_imgs_used': (img_off_total, img_nat_total),
        'toc_n': (len(o_t), len(n_t)),
        'toc_title_match_pct': round(100.0 * t_title_match / max(1, len(o_t)), 1),
        'toc_lvl_match_pct': round(100.0 * t_lvl_match / max(1, len(o_t)), 1),
        'cover_meta_keys_match': set(k for k in N['meta'] if k.startswith('cover-')) == set(k for k in O['meta'] if k.startswith('cover-')),
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--nat-dir', default='output')
    ap.add_argument('--off-dir', default='output')
    ap.add_argument('--suffix', default='-native')
    ap.add_argument('--report', default='.tmp/compare_report.json', help='JSON report path (default: .tmp/compare_report.json; empty string disables)')
    ap.add_argument('--details', default='', help='Print full comparison details for a specific stem')
    args = ap.parse_args()

    nat_dir = Path(args.nat_dir)
    off_dir = Path(args.off_dir)
    nat_files = sorted(nat_dir.glob(f'*{args.suffix}.opub'))
    results = []
    unmatched_off = []

    for nf in nat_files:
        stem = nf.name[: -len(f'{args.suffix}.opub')]
        of = off_dir / f'{stem}.opub'
        if not of.exists():
            unmatched_off.append(stem)
            continue
        try:
            r = compare_pair(nf, of)
        except Exception as e:
            import traceback
            r = {'stem': stem, 'fatal': f'{type(e).__name__}: {e}', 'trace': traceback.format_exc(), 'errors': [str(e)], 'err_count': 999}
        results.append(r)

    if args.details:
        for r in results:
            if args.details in r['stem']:
                print(json.dumps(r, indent=2, ensure_ascii=False))
        return

    print(f'Compared {len(results)} book pairs ({len(unmatched_off)} native outputs have no official counterpart: {unmatched_off})')
    print()
    n_clean = 0
    for r in sorted(results, key=lambda x: (x.get('err_count', 0) == 0, x.get('text_recall', 0))):
        if 'fatal' in r:
            print(f"[FATAL] {r['stem']}: {r['fatal']}")
            continue
        clean = r['err_count'] == 0
        if clean:
            n_clean += 1
        flag = 'OK  ' if clean else 'ISSU'
        print(
            f"[{flag}] {r['stem'][:30]:30s} | secs {r['secs'][0]:3d}/{r['secs'][1]:3d} | "
            f"txtRec={r['text_recall']:.4f} | imgRec={r['body_img_recall']:.3f} ({r['body_imgs_used'][0]}/{r['body_imgs_used'][1]}) | "
            f"links {r['links_s0_off']} vs {r['links_s0_nat']} | toc {r['toc_n'][0]}/{r['toc_n'][1]} (lvl {r['toc_lvl_match_pct']:.0f}%) | "
            f"errs={r['err_count']}"
        )
        if r['errors']:
            for e in r['errors'][:3]:
                print(f"        ERR: {e}")
        if r['text_recall'] < 0.98 and r['weak_secs']:
            print(f"        weak_secs (off_sec, id, recall, chars): {r['weak_secs'][:3]}")
        if r['body_img_recall'] < 0.95:
            print(f"        img mismatch: f8 count off/nat={r['imgs_f8']} max_mp={r['max_img_mp']}")
    print()
    print(f'Native strict-clean books: {n_clean}/{len(results)}')

    if args.report:
        out_json = Path(args.report)
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding='utf-8')
        print(f'Full JSON report: {out_json}')


if __name__ == '__main__':
    main()
