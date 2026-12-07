import sys, os, struct, hashlib
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from optimizer import (parse_boxes, Node, child, children, descend, handler_of,
                       read_stts, read_stsz, read_stco, read_stsc, read_stss,
                       media_info, tkhd_size, codec_of, movie_timescale,
                       read_top_boxes, flatten_samples, u32)

def load(path):
    tops, total = read_top_boxes(path)
    d = {b.type: b for b in tops}
    with open(path, 'rb') as f:
        f.seek(d[b'moov'].start)
        buf = f.read(d[b'moov'].size)
    moov = Node(b'moov', None, parse_boxes(buf, d[b'moov'].hdr, len(buf)))
    return moov, d, total

def check(path):
    moov, tops, total = load(path)
    print(f"== {os.path.basename(path)} ({total} bytes)")
    print("  top:", ", ".join(f"{t.type.decode('latin1')}@{t.start}({t.size})" for t in tops.values()))
    mdat = tops.get(b'mdat')
    payload_start = mdat.start + mdat.hdr if mdat else 0
    payload_end = mdat.start + mdat.size if mdat else 0
    mdur = media_info(child(moov, b'trak'))  # not used
    mvhd = child(moov, b'mvhd')
    ts = u32(mvhd.payload, 12) if mvhd.payload[0] == 0 else u32(mvhd.payload, 20)
    dv = u32(mvhd.payload, 16) if mvhd.payload[0] == 0 else int.from_bytes(mvhd.payload[24:32], 'big')
    print(f"  mvhd ts={ts} dur={dv}")
    traks = children(moov, b'trak')
    print(f"  traks={len(traks)}")
    for i, tr in enumerate(traks):
        h = handler_of(tr)
        ts2, dur = media_info(tr)
        w, hgt = tkhd_size(tr)
        stbl = descend(tr, b'mdia', b'minf', b'stbl')
        stts = read_stts(child(stbl, b'stts'))
        sizes = read_stsz(child(stbl, b'stsz'))
        chunks = read_stco(child(stbl, b'stco') or child(stbl, b'co64'))
        table = read_stsc(child(stbl, b'stsc'))
        n = sum(c for c, d in stts)
        ticks = sum(c*d for c, d in stts)
        samples = flatten_samples(stbl)
        bad = 0
        if samples:
            for off, sz in samples:
                if off < payload_start or off + sz > payload_end or sz <= 0 and h == b'vide':
                    bad += 1
        print(f"  trak{i} {h.decode()} codec={codec_of(tr)!r} {w}x{hgt} ts={ts2} dur={dur} "
              f"({dur/ts2:.3f}s) stts_samples={n} sum={ticks} sizes={len(sizes)} chunks={len(chunks)} "
              f"stsc={len(table)} parsed_samples={len(samples) if samples else 'None'} bad_offsets={bad}")
        if h == b'vide':
            print(f"    fps={n*ts2/ticks if ticks else 0:.3f}  mdhd==stts:{dur==ticks}")
    # mdat non-empty
    print(f"  mdat payload={payload_end-payload_start} first bytes={open(path,'rb').read(0)}")

for p in sys.argv[1:]:
    check(p)
