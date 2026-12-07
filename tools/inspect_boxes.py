import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from optimizer import (parse_boxes, Node, child, children, descend, handler_of,
                       read_stts, read_stsz, read_stco, read_stsc, read_stss,
                       media_info, tkhd_size, codec_of, read_top_boxes,
                       flatten_samples, u16, u32, u64)

def load(path):
    tops, total = read_top_boxes(path)
    d = {b.type: b for b in tops}
    moov = None
    if b'moov' in d:
        with open(path, 'rb') as f:
            f.seek(d[b'moov'].start)
            buf = f.read(d[b'moov'].size)
        moov = Node(b'moov', None, parse_boxes(buf, d[b'moov'].hdr, len(buf)))
    return tops, d, total, moov

def name_of(p):
    return os.path.basename(p)

def dump(path):
    tops, d, total, moov = load(path)
    print("=" * 78)
    print(f"{name_of(path)}  {total:,} bytes")
    print("  top:", ", ".join(f"{t.type.decode('latin1')}@{t.start}" for t in tops))
    if b'ftyp' in d:
        b = d[b'ftyp']
        with open(path, 'rb') as f:
            f.seek(b.start); raw = f.read(b.size)
        major = raw[8:12].decode('latin1')
        compat = []
        for i in range(16, len(raw) - 3, 4):
            compat.append(raw[i:i+4].decode('latin1'))
        print(f"  ftyp major={major!r} minor={u32(raw,12):#x} compat={compat}")
    if not moov:
        return
    mvhd = child(moov, b'mvhd')
    if mvhd:
        p = mvhd.payload; v = p[0]
        ts = u32(p, 20) if v == 1 else u32(p, 12)
        du = u64(p, 24) if v == 1 else u32(p, 16)
        nid = u32(p, len(p)-4)
        print(f"  mvhd v{v} timescale={ts} duration={du} ({(du/ts if ts else 0):.3f}s) next_track_id={nid}")
    for i, tr in enumerate(children(moov, b'trak')):
        h = handler_of(tr)
        ts, dur = media_info(tr)
        w, hgt = tkhd_size(tr)
        tkhd = child(tr, b'tkhd'); p = tkhd.payload; v = p[0]
        tid = u32(p, 20) if v == 1 else u32(p, 12)
        ag = u16(p, 46) if v == 1 else u16(p, 34)
        flags = u32(p, 0) & 0xFFFFFF
        stbl = descend(tr, b'mdia', b'minf', b'stbl')
        stsd = child(stbl, b'stsd')
        entries = []
        if stsd:
            n = u32(stsd.payload, 4)
            eo = 8
            for k in range(n):
                sz = u32(stsd.payload, eo)
                typ = stsd.payload[eo+4:eo+8].decode('latin1')
                entries.append(typ)
                eo += sz
        sizes = read_stsz(child(stbl, b'stsz'))
        chunks = read_stco(child(stbl, b'stco') or child(stbl, b'co64'))
        stsc = read_stsc(child(stbl, b'stsc'))
        stts = read_stts(child(stbl, b'stts'))
        n = sum(c for c, _ in stts); ticks = sum(c*d for c, d in stts)
        special = [b.type.decode('latin1') for b in stbl.children
                   if b.type in (b'stss', b'ctts', b'sdtp', b'sbgp', b'sgpd', b'pasp', b'colr', b'btrt', b'clap')]
        print(f"  trak{i} {h.decode():4s} tid={tid} alt={ag} flags={flags:#x} {w}x{hgt} ts={ts} dur={dur} ({dur/ts if ts else 0:.3f}s)")
        print(f"        stsd={entries} samples={len(sizes)} chunks={len(chunks)} stsc={len(stsc)} stts_runs={len(stts)} fps={n*ts/ticks if ticks else 0:.3f}")
        print(f"        stbl extras={special}")
        if stsd and entries and entries[0] in ('hvc1','hev1','dvh1','dvhe'):
            eo = 8 + 8  # stsd header + first entry header
            ep = stsd.payload
            # VisualSampleEntry fixed fields, then child boxes
            base = eo + 78
            # walk child boxes of the sample entry
            end = u32(ep, 8)
            q = base
            subs = []
            while q + 8 <= end:
                sz = u32(ep, q); typ = ep[q+4:q+8].decode('latin1')
                subs.append(typ)
                if typ == 'hvcC':
                    body = ep[q+8:q+sz]
                    ver = body[0]
                    profile_space = body[1] >> 6
                    profile_idc = body[1] & 0x1f
                    level = body[12] if len(body) > 12 else None
                    num_arrays = body[22] if len(body) > 22 else None
                    print(f"        hvcC ver={ver} profile_space={profile_space} profile_idc={profile_idc} level={level} numArrays={num_arrays} len={len(body)}")
                q += sz
            print(f"        sample-entry children={subs}")
    # search hvcC / colr / pasp anywhere in moov
    found = {}
    def walk(nd):
        if nd.children is not None:
            for c in nd.children: walk(c)
        else:
            found[nd.type.decode('latin1')] = found.get(nd.type.decode('latin1'), 0) + 1
    walk(moov)
    print("  moov leaf box counts:", dict(sorted(found.items())))

for p in sys.argv[1:]:
    try:
        dump(p)
    except Exception as e:
        print("ERR", p, e)
