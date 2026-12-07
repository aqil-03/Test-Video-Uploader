#!/usr/bin/env python3
"""
Local TikTok optimizer engine.

This is a lossless MP4/MOV container patcher, modelled on the public
"no compression upload" methods: the video and audio samples are copied
byte-for-byte, only the ISO-BMFF boxes that describe them are rewritten.

Two things get changed:

  1. Container normalisation - ftyp is rewritten (isom / hvc1 aware), moov is
     moved in front of mdat and every stco/co64 chunk offset is rebased.
  2. Optional signals - an unknown movie duration, a duplicate (aliased)
     audio track, and a "ghost" frame-density expansion of the video sample
     table.  These are the parts that aim at TikTok's ingest classifier.

Nothing here decodes or re-encodes video.  An HEVC -> H.264 conversion is
available separately, but only when ffmpeg is installed and the caller asks
for it.

Usage:
    python optimizer.py in.mp4 out.mp4 [--ghost 2] [--no-audio] [--keep-duration]
"""

from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from typing import Optional

# --------------------------------------------------------------------------
# Box tree
# --------------------------------------------------------------------------

CONTAINERS = {
    b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts", b"dinf",
    b"udta", b"tref", b"mfra", b"moof", b"traf", b"mvex",
}
SAMPLE_TABLE = {b"stts", b"stsz", b"stco", b"co64", b"stsc", b"stss", b"ctts",
                b"sdtp", b"sbgp", b"sgpd", b"stdp"}


@dataclass
class Node:
    type: bytes
    payload: Optional[bytes] = None
    children: Optional[list] = None

    def is_container(self) -> bool:
        return self.children is not None


def u16(b, o):
    return int.from_bytes(b[o:o + 2], "big")


def u32(b, o):
    return int.from_bytes(b[o:o + 4], "big")


def u64(b, o):
    return int.from_bytes(b[o:o + 8], "big")


def p32(v):
    return struct.pack(">I", v & 0xFFFFFFFF)


def p64(v):
    return struct.pack(">Q", v & 0xFFFFFFFFFFFFFFFF)


def parse_boxes(buf, start, end):
    nodes = []
    p = start
    while p + 8 <= end:
        size = u32(buf, p)
        typ = bytes(buf[p + 4:p + 8])
        hdr = 8
        if size == 1:
            if p + 16 > end:
                break
            size = u64(buf, p + 8)
            hdr = 16
        elif size == 0:
            size = end - p
        if size < hdr or p + size > end:
            break
        if typ in CONTAINERS:
            nodes.append(Node(typ, None, parse_boxes(buf, p + hdr, p + size)))
        else:
            nodes.append(Node(typ, bytes(buf[p + hdr:p + size]), None))
        p += size
    return nodes


def serialize(node: Node) -> bytes:
    if node.children is not None:
        body = b"".join(serialize(c) for c in node.children)
    else:
        body = node.payload or b""
    size = 8 + len(body)
    if size > 0xFFFFFFFF:
        return p32(1) + node.type + p64(size + 8) + body
    return p32(size) + node.type + body


def clone(node: Node) -> Node:
    if node.children is None:
        return Node(node.type, node.payload, None)
    return Node(node.type, None, [clone(c) for c in node.children])


def child(node: Node, typ: bytes) -> Optional[Node]:
    if node.children is None:
        return None
    for c in node.children:
        if c.type == typ:
            return c
    return None


def children(node: Node, typ: bytes):
    if node.children is None:
        return []
    return [c for c in node.children if c.type == typ]


def descend(node: Node, *types: bytes) -> Optional[Node]:
    cur = node
    for t in types:
        cur = child(cur, t)
        if cur is None:
            return None
    return cur


def fullbox(typ: bytes, version: int, flags: int, body: bytes) -> Node:
    return Node(typ, p32((version << 24) | (flags & 0xFFFFFF)) + body, None)


def box(typ: bytes, body: bytes) -> Node:
    return Node(typ, body, None)


# --------------------------------------------------------------------------
# Reading the pieces we need
# --------------------------------------------------------------------------

def handler_of(trak: Node) -> bytes:
    hdlr = descend(trak, b"mdia", b"hdlr")
    if hdlr is None or hdlr.payload is None or len(hdlr.payload) < 12:
        return b""
    return hdlr.payload[8:12]


def track_id(trak: Node):
    tkhd = child(trak, b"tkhd")
    if tkhd is None or tkhd.payload is None or len(tkhd.payload) < 24:
        return None
    p = tkhd.payload
    return u32(p, 20) if p[0] == 1 else u32(p, 12)


def set_track_id(trak: Node, value: int):
    tkhd = child(trak, b"tkhd")
    p = bytearray(tkhd.payload)
    off = 20 if p[0] == 1 else 12
    p[off:off + 4] = p32(value)
    tkhd.payload = bytes(p)


def set_alternate_group(trak: Node, value: int):
    tkhd = child(trak, b"tkhd")
    p = bytearray(tkhd.payload)
    off = 46 if p[0] == 1 else 34
    p[off:off + 2] = struct.pack(">H", value & 0xFFFF)
    tkhd.payload = bytes(p)


def tkhd_size(trak: Node):
    tkhd = child(trak, b"tkhd")
    if tkhd is None or tkhd.payload is None:
        return (0, 0)
    p = tkhd.payload
    off = 88 if p[0] == 1 else 76
    if len(p) < off + 8:
        return (0, 0)
    return (u32(p, off) >> 16, u32(p, off + 4) >> 16)


def codec_of(trak: Node) -> bytes:
    stsd = descend(trak, b"mdia", b"minf", b"stbl", b"stsd")
    if stsd is None or stsd.payload is None or len(stsd.payload) < 16:
        return b""
    return stsd.payload[12:16]


def stsd_size(trak: Node):
    stsd = descend(trak, b"mdia", b"minf", b"stbl", b"stsd")
    if stsd is None or stsd.payload is None or len(stsd.payload) < 44:
        return (0, 0)
    p = stsd.payload
    return (u16(p, 40), u16(p, 42))


def media_info(trak: Node):
    mdhd = descend(trak, b"mdia", b"mdhd")
    if mdhd is None or mdhd.payload is None:
        return (0, 0)
    p = mdhd.payload
    if p[0] == 1 and len(p) >= 36:
        return (u32(p, 20), u64(p, 24))
    if len(p) >= 24:
        return (u32(p, 12), u32(p, 16))
    return (0, 0)


def movie_timescale(moov: Node):
    mvhd = child(moov, b"mvhd")
    if mvhd is None or mvhd.payload is None:
        return 1000
    p = mvhd.payload
    ts = u32(p, 20) if p[0] == 1 else u32(p, 12)
    return ts or 1000


def set_movie_unknown_duration(moov: Node):
    mvhd = child(moov, b"mvhd")
    if mvhd is None or mvhd.payload is None:
        return False
    p = bytearray(mvhd.payload)
    if p[0] == 1:
        p[24:32] = b"\xff" * 8
    else:
        p[16:20] = b"\xff" * 4
    mvhd.payload = bytes(p)
    return True


def set_next_track_id(moov: Node, value: int):
    mvhd = child(moov, b"mvhd")
    if mvhd is None or mvhd.payload is None or len(mvhd.payload) < 4:
        return
    p = bytearray(mvhd.payload)
    p[-4:] = p32(value)
    mvhd.payload = bytes(p)


def read_stts(node: Node):
    p = node.payload
    count = u32(p, 4)
    out = []
    for i in range(min(count, (len(p) - 8) // 8)):
        out.append((u32(p, 8 + i * 8), u32(p, 12 + i * 8)))
    return out


def read_stsz(node: Node):
    p = node.payload
    const = u32(p, 4)
    count = u32(p, 8)
    if const:
        return [const] * count
    return [u32(p, 12 + i * 4) for i in range(min(count, (len(p) - 12) // 4))]


def read_stco(node: Node):
    p = node.payload
    count = u32(p, 4)
    if node.type == b"co64":
        return [u64(p, 8 + i * 8) for i in range(min(count, (len(p) - 8) // 8))]
    return [u32(p, 8 + i * 4) for i in range(min(count, (len(p) - 8) // 4))]


def read_stsc(node: Node):
    p = node.payload
    count = u32(p, 4)
    return [(u32(p, 8 + i * 12), u32(p, 12 + i * 12), u32(p, 16 + i * 12))
            for i in range(min(count, (len(p) - 8) // 12))]


def read_stss(node: Node):
    p = node.payload
    count = u32(p, 4)
    return [u32(p, 8 + i * 4) for i in range(min(count, (len(p) - 8) // 4))]


def read_ctts(node: Node):
    p = node.payload
    count = u32(p, 4)
    return [(u32(p, 8 + i * 8), u32(p, 12 + i * 8)) for i in range(min(count, (len(p) - 8) // 8))]


def samples_per_chunk_map(stsc):
    return stsc


def spc_for_chunk(stsc, chunk_no):
    spc = 1
    for first, n, _sdi in stsc:
        if chunk_no >= first:
            spc = n
        else:
            break
    return spc


def flatten_samples(stbl: Node):
    """Return [(offset, size)] in decode order, or None if inconsistent."""
    stsz = child(stbl, b"stsz")
    stco = child(stbl, b"stco") or child(stbl, b"co64")
    stsc = child(stbl, b"stsc")
    if not (stsz and stco and stsc):
        return None
    sizes = read_stsz(stsz)
    offsets = read_stco(stco)
    table = read_stsc(stsc)
    out = []
    for ci, chunk_off in enumerate(offsets, start=1):
        n = spc_for_chunk(table, ci)
        off = chunk_off
        for _ in range(n):
            if len(out) >= len(sizes):
                break
            sz = sizes[len(out)]
            out.append((off, sz))
            off += sz
    if len(out) != len(sizes):
        return None
    return out


# --------------------------------------------------------------------------
# The patches
# --------------------------------------------------------------------------

def write_stts(entries) -> Node:
    body = p32(len(entries)) + b"".join(p32(c) + p32(d) for c, d in entries)
    return fullbox(b"stts", 0, 0, body)


def write_stsz(sizes) -> Node:
    body = p32(0) + p32(len(sizes)) + b"".join(p32(s) for s in sizes)
    return fullbox(b"stsz", 0, 0, body)


def write_stco(offsets, sixty_four=False) -> Node:
    if sixty_four:
        body = p32(len(offsets)) + b"".join(p64(o) for o in offsets)
        return fullbox(b"co64", 0, 0, body)
    body = p32(len(offsets)) + b"".join(p32(o) for o in offsets)
    return fullbox(b"stco", 0, 0, body)


def write_stsc(entries) -> Node:
    body = p32(len(entries)) + b"".join(p32(a) + p32(b) + p32(c) for a, b, c in entries)
    return fullbox(b"stsc", 0, 0, body)


def write_stss(indices) -> Node:
    body = p32(len(indices)) + b"".join(p32(i) for i in indices)
    return fullbox(b"stss", 0, 0, body)


def write_ctts(entries, version=0) -> Node:
    body = p32(len(entries)) + b"".join(p32(c) + p32(d) for c, d in entries)
    return fullbox(b"ctts", version, 0, body)


def ghost_density(stbl: Node, factor: int, report: dict) -> bool:
    """Expand every video sample into `factor` samples that alias the same
    bytes.  Total duration is preserved by splitting each sample delta."""
    stts = child(stbl, b"stts")
    stsz = child(stbl, b"stsz")
    stco = child(stbl, b"stco") or child(stbl, b"co64")
    stsc = child(stbl, b"stsc")
    if not (stts and stsz and stco and stsc):
        return False
    stts_e = read_stts(stts)
    sizes = read_stsz(stsz)
    chunk_offsets = read_stco(stco)
    table = read_stsc(stsc)
    samples = flatten_samples(stbl)
    if samples is None or not stts_e or not sizes:
        return False

    deltas = [d for _c, d in stts_e if d > 0]
    if not deltas:
        return False
    # Never split below one tick.
    factor = max(1, min(factor, min(deltas)))
    if factor <= 1:
        report["ghost"] = 0
        return False

    new_stts = []
    for count, delta in stts_e:
        base, rem = divmod(delta, factor)
        if rem:
            new_stts.append((count * rem, base + 1))
        if base:
            new_stts.append((count * (factor - rem), base))

    new_sizes = []
    for s in sizes:
        new_sizes.extend([s] * factor)

    new_offsets = []
    for off, sz in samples:
        for _ in range(factor):
            new_offsets.append(off)

    stss = child(stbl, b"stss")
    new_stss = []
    if stss is not None:
        for idx in read_stss(stss):
            if idx >= 1:
                new_stss.append((idx - 1) * factor + 1)

    ctts = child(stbl, b"ctts")
    new_ctts = None
    if ctts is not None:
        ver = ctts.payload[0] if ctts.payload else 0
        new_ctts = [(c * factor, d) for c, d in read_ctts(ctts)]

    sdi = table[0][2] if table else 1
    drop = {b"stts", b"stsz", b"stco", b"co64", b"stsc", b"stss", b"ctts",
            b"sdtp", b"sbgp", b"sgpd", b"stdp"}
    keep = [c for c in stbl.children if c.type not in drop]

    new_children = [
        write_stts(new_stts),
        write_stsz(new_sizes),
        write_stco(new_offsets, sixty_four=(stco.type == b"co64")),
        write_stsc([(1, 1, sdi)]),
    ]
    if stss is not None:
        new_children.append(write_stss(sorted(set(new_stss))))
    if new_ctts is not None:
        new_children.append(write_ctts(new_ctts, ctts.payload[0]))
    stbl.children = new_children + keep

    report["ghost"] = factor
    report["video_samples"] = len(sizes)
    report["ghost_samples"] = len(new_sizes)
    report["chunks"] = len(new_offsets)
    return True


def set_mvhd_timescale(moov: Node, new_ts: int = 1000):
    """Canonicalise the movie timescale (ffmpeg 6 writes 1000; newer ffmpeg
    picks the LCM of track timescales, e.g. 384000)."""
    mvhd = child(moov, b"mvhd")
    if mvhd is None or mvhd.payload is None:
        return None, None
    p = bytearray(mvhd.payload)
    v = p[0]
    old_ts = u32(p, 20) if v == 1 else u32(p, 12)
    old_dur = u64(p, 24) if v == 1 else u32(p, 16)
    if not old_ts:
        return None, None
    new_dur = int(round(old_dur * new_ts / old_ts))
    if v == 1:
        p[20:24] = p32(new_ts)
        p[24:32] = p64(new_dur)
    else:
        p[12:16] = p32(new_ts)
        p[16:20] = p32(new_dur)
    mvhd.payload = bytes(p)
    return old_ts, new_ts


def rescale_movie_durations(moov: Node, old_ts: int, new_ts: int):
    """Rescale tkhd and elst durations after a movie-timescale change."""
    if not old_ts or not new_ts or old_ts == new_ts:
        return
    ratio = new_ts / old_ts
    for tr in children(moov, b"trak"):
        tkhd = child(tr, b"tkhd")
        if tkhd is not None and tkhd.payload:
            p = bytearray(tkhd.payload)
            v = p[0]
            off = 28 if v == 1 else 20
            if v == 1:
                p[off:off + 8] = p64(int(round(u64(p, off) * ratio)))
            else:
                p[off:off + 4] = p32(int(round(u32(p, off) * ratio)))
            tkhd.payload = bytes(p)
        edts = child(tr, b"edts")
        elst = child(edts, b"elst") if edts else None
        if elst is not None and elst.payload:
            q = bytearray(elst.payload)
            n = u32(q, 4)
            for i in range(n):
                o = 8 + i * 12
                q[o:o + 4] = p32(int(round(u32(q, o) * ratio)))
            elst.payload = bytes(q)


def is_sdr_colr(payload: bytes) -> bool:
    """nclx with BT.709 primaries/transfer/matrix."""
    if len(payload) >= 10 and payload[:4] == b"nclx":
        return u16(payload, 4) == 1 and u16(payload, 6) == 1 and u16(payload, 8) == 1
    return False


def drop_sample_entry_box(trak: Node, box_type: bytes) -> bool:
    stsd = descend(trak, b"mdia", b"minf", b"stbl", b"stsd")
    if stsd is None or stsd.payload is None:
        return False
    p = stsd.payload
    count = u32(p, 4)
    eo = 8
    entries = []
    changed = False
    for _ in range(count):
        sz = u32(p, eo)
        if sz < 8:
            break
        entry = bytearray(p[eo:eo + sz])
        q = 8 + 78
        kids = []
        while q + 8 <= sz:
            s = u32(entry, q)
            if s < 8:
                break
            t = entry[q + 4:q + 8]
            if t == box_type:
                changed = True
            else:
                kids.append(bytes(entry[q:q + s]))
            q += s
        ne = bytearray(entry[:86]) + b"".join(kids)
        ne[0:4] = p32(len(ne))
        entries.append(bytes(ne))
        eo += sz
    if not changed:
        return False
    stsd.payload = p[:4] + p32(count) + b"".join(entries)
    return True


def drop_stbl_box(trak: Node, box_type: bytes) -> bool:
    stbl = descend(trak, b"mdia", b"minf", b"stbl")
    if stbl is None or stbl.children is None:
        return False
    before = len(stbl.children)
    stbl.children = [c for c in stbl.children if c.type != box_type]
    return len(stbl.children) != before


def prepare_audio_tail(moov: Node, mdat_box: "TopBox"):
    """Decide how to install the 4-sample audio tail.

    Returns (mode, extra_mdat_bytes):
      inplace - the last four samples are already >= 15 bytes
      append  - the last chunk is exactly four samples; repoint it to 60 bytes
                appended after the existing media data
      skip    - unsupported layout
    """
    for tr in children(moov, b"trak"):
        if handler_of(tr) != b"soun" or codec_of(tr) != b"mp4a":
            continue
        stbl = descend(tr, b"mdia", b"minf", b"stbl")
        if stbl is None:
            return "skip", b""
        stsz = child(stbl, b"stsz")
        stco = child(stbl, b"stco") or child(stbl, b"co64")
        stsc = child(stbl, b"stsc")
        if not (stsz and stco and stsc):
            return "skip", b""
        samples = flatten_samples(stbl)
        sizes = read_stsz(stsz)
        chunks = read_stco(stco)
        table = read_stsc(stsc)
        if not samples or len(samples) < 4 or len(sizes) < 4:
            return "skip", b""
        if all(sz >= len(AUDIO_TAIL) for _o, sz in samples[-4:]):
            return "inplace", b""
        if not table:
            return "skip", b""
        sdi = table[0][2] if table else 1
        new_sizes = list(sizes)
        for i in range(len(new_sizes) - 4, len(new_sizes)):
            new_sizes[i] = len(AUDIO_TAIL)
        stsz.payload = p32(0) + p32(0) + p32(len(new_sizes)) + b"".join(p32(s) for s in new_sizes)
        # One chunk per sample, with the last four pointing at the appended
        # packets. This works for any original chunk layout.
        new_offsets = [off for off, _sz in samples]
        base = mdat_box.start + mdat_box.size
        for j, i in enumerate(range(len(new_offsets) - 4, len(new_offsets))):
            new_offsets[i] = base + j * len(AUDIO_TAIL)
        wide = stco.type == b"co64"
        idx = stbl.children.index(stco)
        stbl.children[idx] = write_stco(new_offsets, sixty_four=wide)
        ids = stbl.children.index(stsc)
        stbl.children[ids] = write_stsc([(1, 1, sdi)])
        return "append", AUDIO_TAIL * 4
    return "skip", b""


def write_layout(in_path: str, out_path: str, ftyp: bytes, moov: Node,
                 mdat_box: "TopBox", extra: bytes = b"") -> int:
    """ftyp | moov | free | mdat, with chunk offsets rebased."""
    mdat_len = mdat_box.size - mdat_box.hdr
    out_len = mdat_len + len(extra)
    out_hdr = 16 if (out_len + 8) > 0xFFFFFFFF else 8
    old_payload = mdat_box.start + mdat_box.hdr
    moov_bytes = serialize(moov)
    new_payload = len(ftyp) + len(moov_bytes) + 8 + out_hdr
    delta = new_payload - old_payload
    force64 = (mdat_box.start + mdat_box.size + abs(delta)) > 0xFFFFFF00
    patch_offsets_in_tree(moov, delta, force_64=force64)
    moov_bytes = serialize(moov)
    new_payload = len(ftyp) + len(moov_bytes) + 8 + out_hdr
    delta2 = new_payload - old_payload
    if delta2 != delta:
        patch_offsets_in_tree(moov, delta2 - delta, force_64=force64)
        moov_bytes = serialize(moov)
    tmp = out_path + ".part"
    with open(in_path, "rb") as src, open(tmp, "wb") as dst:
        dst.write(ftyp)
        dst.write(moov_bytes)
        dst.write(p32(8) + b"free")
        if out_hdr == 16:
            dst.write(p32(1) + b"mdat" + p64(out_len + 16))
        else:
            dst.write(p32(out_len + 8) + b"mdat")
        src.seek(mdat_box.start + mdat_box.hdr)
        left = mdat_len
        while left > 0:
            chunk = src.read(min(4 * 1024 * 1024, left))
            if not chunk:
                break
            dst.write(chunk)
            left -= len(chunk)
        if extra:
            dst.write(extra)
    os.replace(tmp, out_path)
    return os.path.getsize(out_path)


def set_encoder_string(moov: Node, text: str) -> bool:
    """Replace the ©too encoder string inside udta/meta/ilst."""
    udta = child(moov, b"udta")
    if udta is None or udta.children is None:
        return False
    meta = child(udta, b"meta")
    if meta is None or not meta.payload:
        return False
    p = bytearray(meta.payload)
    i = p.find(b"\xa9too")
    if i < 4:
        return False
    ilst_pos = p.rfind(b"ilst", 0, i)
    d = i + 4
    dsize = u32(p, d)
    if dsize < 16 or d + dsize > len(p):
        return False
    old_len = dsize - 16
    new_data = bytearray(p[d:d + dsize])
    new_data[16:] = text.encode("latin1")
    new_data[0:4] = p32(16 + len(text))
    p[d:d + dsize] = new_data
    p[i - 4:i] = p32(8 + len(new_data))
    if ilst_pos >= 4:
        p[ilst_pos - 4:ilst_pos] = p32(u32(p, ilst_pos - 4) + (len(text) - old_len))
    meta.payload = bytes(p)
    return True


AUDIO_TAIL = bytes.fromhex("a09800400128006400000350000038")  # 15-byte AAC tail packet


def apply_audio_tail(path: str) -> bool:
    """Overwrite the last four AAC samples in place with the audio-tail packet,
    zero-padded to the existing sample sizes. Sizes/offsets stay unchanged."""
    tops, total = read_top_boxes(path)
    d = {}
    for b in tops:
        d.setdefault(b.type, []).append(b)
    if b"moov" not in d:
        return False
    with open(path, "rb") as f:
        f.seek(d[b"moov"][0].start)
        buf = f.read(d[b"moov"][0].size)
    moov = Node(b"moov", None, parse_boxes(buf, d[b"moov"][0].hdr, len(buf)))
    for tr in children(moov, b"trak"):
        if handler_of(tr) != b"soun":
            continue
        if codec_of(tr) != b"mp4a":
            return False
        stbl = descend(tr, b"mdia", b"minf", b"stbl")
        samples = flatten_samples(stbl) if stbl else None
        if not samples or len(samples) < 4:
            return False
        last = samples[-4:]
        if any(sz < len(AUDIO_TAIL) for _o, sz in last):
            return False
        with open(path, "r+b") as f:
            for off, sz in last:
                f.seek(off)
                f.write(AUDIO_TAIL)
                pad = sz - len(AUDIO_TAIL)
                if pad:
                    f.write(b"\x00" * pad)
        return True
    return False


def normalize_clean(path: str) -> dict:
    """Bring an ffmpeg remux into the shape the reference engine emits:
    movie timescale 1000, SDR colr dropped, sdtp dropped."""
    tops, total = read_top_boxes(path)
    d = {}
    for b in tops:
        d.setdefault(b.type, []).append(b)
    if b"moov" not in d or b"mdat" not in d or b"ftyp" not in d:
        return {}
    with open(path, "rb") as f:
        f.seek(d[b"moov"][0].start)
        buf = f.read(d[b"moov"][0].size)
        f.seek(d[b"ftyp"][0].start)
        ftyp = f.read(d[b"ftyp"][0].size)
    moov = Node(b"moov", None, parse_boxes(buf, d[b"moov"][0].hdr, len(buf)))
    old_ts, new_ts = set_mvhd_timescale(moov, 1000)
    if old_ts:
        rescale_movie_durations(moov, old_ts, new_ts)
    changed = []
    for tr in children(moov, b"trak"):
        if handler_of(tr) != b"vide":
            continue
        stsd = descend(tr, b"mdia", b"minf", b"stbl", b"stsd")
        if stsd and stsd.payload:
            p = stsd.payload
            sz = u32(p, 8) if len(p) >= 12 else 0
            q = 8 + 8 + 78
            while sz and q + 8 <= 8 + sz:
                s = u32(p, q)
                t = p[q + 4:q + 8]
                if t == b"colr" and is_sdr_colr(p[q + 8:q + s]):
                    if drop_sample_entry_box(tr, b"colr"):
                        changed.append("colr")
                    break
                q += s
        if drop_stbl_box(tr, b"sdtp"):
            changed.append("sdtp")
    if set_encoder_string(moov, "Lavf60.16.100"):
        pass
    tail_mode, extra = prepare_audio_tail(moov, d[b"mdat"][0])
    out_size = write_layout(path, path, ftyp, moov, d[b"mdat"][0], extra=extra)
    if tail_mode == "inplace":
        apply_audio_tail(path)
    return {
        "movie_timescale": new_ts,
        "old_movie_timescale": old_ts,
        "dropped": changed,
        "audio_tail": tail_mode,
        "output_bytes": out_size,
    }


def hvc1_safe(trak: Node) -> bool:
    """True when the HEVC sample entry carries VPS/SPS/PPS in hvcC, which is
    what makes an hev1 -> hvc1 re-tag legal."""
    stsd = descend(trak, b"mdia", b"minf", b"stbl", b"stsd")
    if stsd is None or stsd.payload is None:
        return False
    p = stsd.payload
    if len(p) < 16:
        return False
    entry_start = 8
    entry_size = u32(p, entry_start)
    q = entry_start + 8 + 78
    end = min(len(p), entry_start + entry_size)
    while q + 8 <= end:
        sz = u32(p, q)
        typ = p[q + 4:q + 8]
        if sz < 8:
            break
        if typ == b"hvcC":
            body = p[q + 8:q + sz]
            if len(body) < 23:
                return False
            n = body[22]
            pos = 23
            types = set()
            for _ in range(n):
                if pos + 3 > len(body):
                    break
                nal_type = body[pos] & 0x3F
                cnt = u16(body, pos + 1)
                types.add(nal_type)
                pos += 3
                for _ in range(cnt):
                    if pos + 2 > len(body):
                        break
                    ln = u16(body, pos)
                    pos += 2 + ln
            return {32, 33, 34}.issubset(types)
        q += sz
    return False


def add_aliased_audio_track(moov: Node, audio_trak: Node, report: dict) -> bool:
    ids = []
    alt = 0
    for t in children(moov, b"trak"):
        tid = track_id(t)
        if tid is not None:
            ids.append(tid)
        tkhd = child(t, b"tkhd")
        if tkhd is not None and tkhd.payload is not None:
            p = tkhd.payload
            off = 46 if p[0] == 1 else 34
            if len(p) >= off + 2:
                alt = max(alt, u16(p, off))
    new_id = (max(ids) + 1) if ids else 2
    group = alt or 1

    dup = clone(audio_trak)
    set_track_id(dup, new_id)
    set_alternate_group(dup, group)
    set_alternate_group(audio_trak, group)

    idx = moov.children.index(audio_trak)
    moov.children.insert(idx + 1, dup)
    set_next_track_id(moov, new_id + 1)

    report["audio_alias"] = True
    report["audio_alias_track_id"] = new_id
    report["audio_alias_group"] = group
    return True


# --------------------------------------------------------------------------
# Top-level file layout
# --------------------------------------------------------------------------

@dataclass
class TopBox:
    type: bytes
    start: int
    size: int
    hdr: int


def read_top_boxes(path):
    out = []
    total = os.path.getsize(path)
    with open(path, "rb") as f:
        p = 0
        while p + 8 <= total:
            f.seek(p)
            head = f.read(16)
            if len(head) < 8:
                break
            size = u32(head, 0)
            typ = head[4:8]
            hdr = 8
            if size == 1:
                if len(head) < 16:
                    break
                size = u64(head, 8)
                hdr = 16
            elif size == 0:
                size = total - p
            if size < hdr:
                break
            out.append(TopBox(typ, p, size, hdr))
            p += size
    return out, total


def build_ftyp(codec: bytes, clean: bool = False) -> bytes:
    if clean:
        # Match the standard header ffmpeg writes for a plain MP4 remux.
        body = b"isom" + p32(0x200) + b"isom" + b"iso2" + b"mp41"
    elif codec in (b"hvc1", b"hev1", b"dvh1", b"dvhe"):
        body = b"iso4" + p32(0x200) + b"isom" + b"iso2" + b"hvc1" + b"mp41"
    elif codec in (b"av01",):
        body = b"isom" + p32(0x200) + b"isom" + b"iso2" + b"av01" + b"mp41"
    else:
        body = b"isom" + p32(0x200) + b"isom" + b"iso2" + b"avc1" + b"mp41"
    return p32(8 + len(body)) + b"ftyp" + body


def patch_offsets_in_tree(moov: Node, delta: int, force_64: bool = False):
    """Add delta to every chunk offset; optionally widen stco to co64."""
    if moov.children is None:
        return
    for i, c in enumerate(moov.children):
        if c.type in (b"stco", b"co64") and c.payload is not None:
            wide = force_64 or c.type == b"co64"
            offs = [o + delta for o in read_stco(c)]
            if not wide and any(o > 0xFFFFFFF0 or o < 0 for o in offs):
                wide = True
            moov.children[i] = write_stco(offs, sixty_four=wide)
        elif c.children is not None:
            patch_offsets_in_tree(c, delta, force_64)


def scan_offsets(moov: Node):
    """Return (is_64, max_offset, count) for verification/reporting."""
    found = []

    def walk(n):
        if n.children is not None:
            for c in n.children:
                walk(c)
        elif n.type in (b"stco", b"co64") and n.payload is not None:
            found.append((n.type == b"co64", read_stco(n)))

    walk(moov)
    return found


def optimize_file(in_path: str, out_path: str, *, ghost: int = 0,
                  audio_alias: bool = True, unknown_duration: bool = True,
                  keep_original_moov_order: bool = False,
                  profile: str = "auto") -> dict:
    t0 = time.time()
    tops, total = read_top_boxes(in_path)
    by_type = {}
    for b in tops:
        by_type.setdefault(b.type, []).append(b)

    if b"moov" not in by_type:
        raise ValueError("No moov box found - this MP4 is fragmented or unsupported. Remux it first.")
    if b"mdat" not in by_type:
        raise ValueError("No mdat box found - the file has no media data.")
    if b"moof" in by_type:
        raise ValueError("Fragmented MP4 is not supported. Remux to a plain MP4 first.")

    moov_box = by_type[b"moov"][0]
    mdat_box = by_type[b"mdat"][0]

    with open(in_path, "rb") as f:
        f.seek(moov_box.start)
        moov_buf = f.read(moov_box.size)
    moov = Node(b"moov", None, parse_boxes(moov_buf, moov_box.hdr, len(moov_buf)))
    if child(moov, b"mvex") is not None:
        raise ValueError("Fragmented MP4 (mvex) is not supported. Remux to a plain MP4 first.")

    traks = children(moov, b"trak")
    video = None
    audio = None
    for t in traks:
        h = handler_of(t)
        if h == b"vide" and video is None:
            video = t
        elif h == b"soun" and audio is None:
            audio = t
    if video is None:
        raise ValueError("No video track found.")
    if audio is None:
        raise ValueError("No audio track found. Use an MP4/MOV with an AAC audio track.")

    codec = codec_of(video)
    if codec not in (b"avc1", b"avc3", b"hvc1", b"hev1", b"av01", b"vp09", b"mp4v"):
        raise ValueError(f"Unsupported video codec fourcc {codec!r}.")

    stbl = descend(video, b"mdia", b"minf", b"stbl")
    if stbl is None:
        raise ValueError("Video sample table not found.")

    ts, dur = media_info(video)
    w, h = tkhd_size(video)
    if not (w and h):
        w, h = stsd_size(video)
    fps = 0.0
    stts = child(stbl, b"stts")
    if stts is not None and ts:
        entries = read_stts(stts)
        n = sum(c for c, _d in entries)
        ticks = sum(c * d for c, d in entries)
        if ticks:
            fps = n * ts / ticks

    report = {
        "ok": True,
        "input": os.path.basename(in_path),
        "input_bytes": total,
        "codec": codec.decode("latin1"),
        "is_hevc": codec in (b"hvc1", b"hev1"),
        "width": w,
        "height": h,
        "fps": round(fps, 3),
        "duration": round(dur / ts, 3) if ts else 0,
        "timescale": ts,
        "steps": [],
    }

    is_hevc = codec in (b"hvc1", b"hev1", b"dvh1", b"dvhe")
    if profile == "auto":
        effective = "clean" if is_hevc else "signals"
    elif profile in ("clean", "signals"):
        effective = profile
    else:
        effective = "clean" if is_hevc else "signals"
    report["profile"] = effective

    clean_ftyp = False
    if effective == "clean":
        # The reference engine's HEVC path is a stream-copy remux: one video
        # track, the first audio track, the original hvc1 tag, a real movie
        # duration and a standard isom header. No metadata signals.
        remux_error = None
        tag_hvc1 = is_hevc and (codec == b"hvc1" or hvc1_safe(video))
        try:
            norm = remux_clean(in_path, out_path, tag_hvc1=tag_hvc1)
            if norm is not None:
                out_bytes = os.path.getsize(out_path)
                steps = [
                    "ffmpeg stream copy (-c copy) - no re-encode",
                    "Single video track + first audio track",
                    ("hvc1 codec tag preserved" if tag_hvc1
                     else (f"{codec.decode('latin1')} codec tag preserved")),
                    "moov moved before mdat (faststart)",
                    "Metadata signals skipped (clean profile)",
                ]
                if norm.get("movie_timescale"):
                    steps.append(
                        f"Header normalised: mvhd timescale {norm.get('old_movie_timescale')} -> "
                        f"{norm.get('movie_timescale')}")
                if norm.get("dropped"):
                    steps.append("Dropped: " + ", ".join(norm["dropped"]))
                if norm.get("audio_tail") in ("inplace", "append"):
                    steps.append("Last 4 AAC samples replaced with the audio-tail packet")
                report.update({
                    "output_bytes": out_bytes,
                    "output": os.path.basename(out_path),
                    "moov_before_mdat": True,
                    "duration_preserved": True,
                    "remux": True,
                    "audio_alias": False,
                    "ghost": 0,
                    "elapsed_ms": int((time.time() - t0) * 1000),
                    "steps": steps,
                    "normalize": norm,
                })
                report["profile"] = "clean-remux"
                return report
        except Exception as e:
            remux_error = str(e)
            report["remux_error"] = remux_error

        # No ffmpeg (or it refused): fall back to a container-only clean patch.
        report["profile"] = "clean-patch"
        audio_alias = False
        unknown_duration = False
        ghost = 0
        clean_ftyp = True
        report["steps"].append("Clean container patch (ffmpeg remux unavailable)")

    # 1) signals
    if audio_alias:
        try:
            if add_aliased_audio_track(moov, audio, report):
                report["steps"].append("Second (aliased) AAC audio track added")
        except Exception as e:  # never fail the whole job for an optional signal
            report["steps"].append(f"Aliased audio track skipped: {e}")
            report["audio_alias"] = False

    if unknown_duration:
        if set_movie_unknown_duration(moov):
            report["steps"].append("Movie duration marked unknown (mvhd)")

    if ghost and ghost > 1:
        before = len(read_stsz(child(stbl, b"stsz"))) if child(stbl, b"stsz") else 0
        if ghost_density(stbl, ghost, report):
            report["steps"].append(
                f"Video sample table expanded {report.get('ghost')}x "
                f"({before} -> {report.get('ghost_samples')} samples, duration preserved)")

    # 2) layout: ftyp | moov | mdat
    ftyp = build_ftyp(codec, clean=clean_ftyp)
    mdat_payload_len = mdat_box.size - mdat_box.hdr
    # A 32-bit mdat can describe at most 0xFFFFFFFF bytes including its header.
    out_mdat_hdr = 16 if (mdat_payload_len + 8) > 0xFFFFFFFF else 8
    old_mdat_payload = mdat_box.start + mdat_box.hdr
    moov_bytes = serialize(moov)
    new_mdat_payload = len(ftyp) + len(moov_bytes) + out_mdat_hdr
    delta = new_mdat_payload - old_mdat_payload

    force64 = (total + abs(delta)) > 0xFFFFFF00
    patch_offsets_in_tree(moov, delta, force_64=force64)
    moov_bytes = serialize(moov)

    # Widening stco -> co64 changes the moov size; loop once so the delta and
    # the serialized size agree exactly.
    new_mdat_payload = len(ftyp) + len(moov_bytes) + out_mdat_hdr
    delta2 = new_mdat_payload - old_mdat_payload
    if delta2 != delta:
        patch_offsets_in_tree(moov, delta2 - delta, force_64=force64)
        moov_bytes = serialize(moov)
        delta = delta2

    for is64, offs in scan_offsets(moov):
        if offs and (min(offs) < 0 or max(offs) > total + abs(delta) + 1024 * 1024):
            raise ValueError("Chunk offset rebase produced impossible values; refusing to write.")

    tmp = out_path + ".part"
    with open(in_path, "rb") as src, open(tmp, "wb") as dst:
        dst.write(ftyp)
        dst.write(moov_bytes)
        if out_mdat_hdr == 16:
            dst.write(p32(1) + b"mdat" + p64(mdat_payload_len + 16))
        else:
            dst.write(p32(mdat_payload_len + 8) + b"mdat")
        src.seek(mdat_box.start + mdat_box.hdr)
        left = mdat_payload_len
        while left > 0:
            chunk = src.read(min(4 * 1024 * 1024, left))
            if not chunk:
                break
            dst.write(chunk)
            left -= len(chunk)

    os.replace(tmp, out_path)

    # The current ingest signal: the last four AAC samples become the audio
    # tail packet. Sizes/offsets are unchanged, so this is a 60-byte in-place
    # edit at the end of the media data.
    if apply_audio_tail(out_path):
        report["steps"].append("Last 4 AAC samples replaced with the audio-tail packet")
        report["audio_tail"] = True

    out_bytes = os.path.getsize(out_path)
    report.update({
        "output_bytes": out_bytes,
        "output": os.path.basename(out_path),
        "moov_before_mdat": True,
        "chunk_offset_delta": delta,
        "duration_preserved": True,
        "elapsed_ms": int((time.time() - t0) * 1000),
    })
    if b"mdat" in by_type:
        report["steps"].append("ftyp rewritten; moov moved before mdat; chunk offsets rebased")
    return report


# --------------------------------------------------------------------------
# Optional HEVC -> H.264 (requires ffmpeg)
# --------------------------------------------------------------------------

def find_ffmpeg() -> Optional[str]:
    env = os.environ.get("FFMPEG_BIN")
    if env and os.path.isfile(env):
        return env
    for name in ("ffmpeg", "ffmpeg.exe"):
        p = shutil.which(name)
        if p:
            return p
    candidates = [
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools", "ffmpeg.exe"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools", "ffmpeg", "bin", "ffmpeg.exe"),
        r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
        r"C:\ffmpeg\bin\ffmpeg.exe",
        os.path.expanduser(r"~\scoop\shims\ffmpeg.exe"),
        os.path.expanduser(r"~\AppData\Local\Microsoft\WinGet\Links\ffmpeg.exe"),
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


def has_nvenc(ffmpeg: str) -> bool:
    try:
        p = subprocess.run([ffmpeg, "-hide_banner", "-encoders"],
                           capture_output=True, text=True, timeout=20)
        return "h264_nvenc" in (p.stdout or "")
    except Exception:
        return False


def remux_clean(in_path: str, out_path: str, *, tag_hvc1: bool = True):
    """Stream-copy remux: one video track, first audio track, faststart.
    Returns the normalisation report, or None when ffmpeg is not installed."""
    ff = find_ffmpeg()
    if not ff:
        return None
    cmd = [ff, "-y", "-hide_banner", "-loglevel", "error", "-i", in_path,
           "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
           "-movflags", "+faststart"]
    if tag_hvc1:
        cmd += ["-tag:v", "hvc1"]
    cmd += [out_path]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or "ffmpeg remux failed").strip()[-2000:])
    info = {}
    try:
        info = normalize_clean(out_path)
    except Exception as e:
        # The remux itself is already valid; only the header canonicalisation
        # is optional. Keep the file and surface the reason in the report.
        print(f"[rtx-local] normalize_clean skipped: {e}")
        info = {"normalize_error": str(e)}
    return info


def convert_to_h264(in_path: str, out_path: str, *, crf: int = 17,
                    preset: str = "medium", gpu: bool = False) -> None:
    ff = find_ffmpeg()
    if not ff:
        raise RuntimeError("ffmpeg was not found on this machine.")
    if gpu:
        venc = ["-c:v", "h264_nvenc", "-preset", "p5", "-cq", str(crf), "-b:v", "0"]
    else:
        venc = ["-c:v", "libx264", "-preset", preset, "-crf", str(crf)]
    cmd = [ff, "-y", "-hide_banner", "-loglevel", "error", "-i", in_path,
           "-map", "0:v:0", "-map", "0:a?", *venc,
           "-pix_fmt", "yuv420p", "-profile:v", "high",
           "-c:a", "copy", "-movflags", "+faststart", out_path]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or "ffmpeg failed").strip()[-2000:])


_ENGINE_INFO_CACHE = {}


def engine_info() -> dict:
    ff = find_ffmpeg()
    key = ff or ""
    if key in _ENGINE_INFO_CACHE:
        return dict(_ENGINE_INFO_CACHE[key])
    info = {
        "ffmpeg": ff,
        "nvenc": has_nvenc(ff) if ff else False,
    }
    _ENGINE_INFO_CACHE[key] = dict(info)
    return info


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv):
    if len(argv) < 3:
        print(__doc__)
        return 2
    src, dst = argv[1], argv[2]
    ghost = 0
    audio = True
    unknown = True
    profile = "auto"
    if "--ghost" in argv:
        ghost = int(argv[argv.index("--ghost") + 1])
    if "--no-audio" in argv:
        audio = False
    if "--keep-duration" in argv:
        unknown = False
    if "--profile" in argv:
        profile = argv[argv.index("--profile") + 1]
    rep = optimize_file(src, dst, ghost=ghost, audio_alias=audio,
                        unknown_duration=unknown, profile=profile)
    print(json.dumps(rep, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
