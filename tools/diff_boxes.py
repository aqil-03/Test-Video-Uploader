import sys, os, json, hashlib
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from optimizer import (parse_boxes, Node, child, children, descend, handler_of,
                       codec_of, media_info, read_top_boxes, u16, u32, u64,
                       read_stts, read_stsz, read_stco, read_stsc, read_stss, read_ctts)

def load(path):
    tops, total = read_top_boxes(path)
    d = {b.type: b for b in tops}
    with open(path, 'rb') as f:
        f.seek(d[b'moov'].start)
        buf = f.read(d[b'moov'].size)
    moov = Node(b'moov', None, parse_boxes(buf, d[b'moov'].hdr, len(buf)))
    return tops, d, total, moov

def h(b):
    return hashlib.sha256(b).hexdigest()[:12] if b else None

def dump_node(n, depth, out):
    pad = "  " * depth
    if n.children is not None:
        out.append(f"{pad}{n.type.decode('latin1')} children={len(n.children)}")
        for c in n.children:
            dump_node(c, depth + 1, out)
        return
    p = n.payload or b""
    extra = ""
    t = n.type
    if t in (b'stts',):
        e = read_stts(n); extra = f" runs={len(e)} samples={sum(c for c,_ in e)} ticks={sum(c*d for c,d in e)} first={e[:2]}"
    elif t == b'stsz':
        s = read_stsz(n); extra = f" n={len(s)} sum={sum(s)} first={s[:3]}"
    elif t in (b'stco', b'co64'):
        o = read_stco(n); extra = f" n={len(o)} first={o[:3]} hash={h(b''.join(x.to_bytes(8,'big') for x in o))}"
    elif t == b'stsc':
        e = read_stsc(n); extra = f" n={len(e)} first={e[:3]} last={e[-2:]}"
    elif t == b'stss':
        e = read_stss(n); extra = f" n={len(e)} first={e[:3]}"
    elif t == b'ctts':
        e = read_ctts(n); extra = f" n={len(e)} first={e[:3]}"
    elif t == b'mvhd':
        v = p[0]; ts = u32(p,20) if v==1 else u32(p,12); du = u64(p,24) if v==1 else u32(p,16)
        extra = f" v{v} ts={ts} dur={du} next={u32(p,len(p)-4)}"
    elif t == b'mdhd':
        v = p[0]; ts = u32(p,20) if v==1 else u32(p,12); du = u64(p,24) if v==1 else u32(p,16)
        extra = f" v{v} ts={ts} dur={du}"
    elif t == b'tkhd':
        v = p[0]; tid = u32(p,20) if v==1 else u32(p,12); du = u64(p,24) if v==1 else u32(p,16)
        ag = u16(p,46) if v==1 else u16(p,34)
        extra = f" v{v} flags={u32(p,0)&0xffffff:#x} tid={tid} dur={du} alt={ag} size={len(p)}"
    elif t == b'elst':
        nent = u32(p,4); ents=[]
        for i in range(min(nent,10)):
            d = u32(p, 8+i*12); mt = u32(p,12+i*12); rate = u32(p,16+i*12)
            ents.append((d,mt,rate))
        extra = f" n={nent} {ents}"
    elif t == b'stsd':
        nent = u32(p,4); eo=8; ents=[]
        for i in range(nent):
            sz=u32(p,eo); typ=p[eo+4:eo+8].decode('latin1'); ents.append((typ,sz)); eo+=sz
        extra = f" n={nent} {ents}"
    elif t == b'colr':
        extra = f" {p.hex()}"
    elif t == b'pasp':
        extra = f" {u32(p,0)}/{u32(p,4)}"
    elif t == b'btrt':
        extra = f" buf={u32(p,0)} max={u32(p,4)} avg={u32(p,8)}"
    elif t == b'fiel':
        extra = f" {p.hex()}"
    elif t == b'hvcC':
        extra = f" len={len(p)} prof={p[1]&0x1f} level={p[12] if len(p)>12 else None} arrays={p[22] if len(p)>22 else None}"
    elif t == b'hdlr':
        extra = f" handler={p[8:12].decode('latin1','replace')}"
    out.append(f"{pad}{t.decode('latin1')} size={8+len(p)}{extra} sha={h(p)}")

def dump(path):
    tops, d, total, moov = load(path)
    out = [f"FILE {os.path.basename(path)} total={total}"]
    for t in tops:
        if t.type == b'mdat':
            out.append(f"mdat start={t.start} size={t.size}")
        elif t.type == b'free':
            out.append(f"free start={t.start} size={t.size}")
        elif t.type == b'ftyp':
            with open(path,'rb') as f: f.seek(t.start); raw=f.read(t.size)
            out.append(f"ftyp {raw[8:12].decode()} minor={u32(raw,12):#x} compat={[raw[i:i+4].decode() for i in range(16,len(raw)-3,4)]}")
    dump_node(moov, 0, out)
    return out

a = dump(sys.argv[1])
b = dump(sys.argv[2])
print("=== A:", os.path.basename(sys.argv[1]))
print("\n".join(a))
print("\n=== B:", os.path.basename(sys.argv[2]))
print("\n".join(b))
print("\n=== DIFF (line compare)")
import difflib
for line in difflib.unified_diff(a, b, lineterm='', n=1):
    print(line)
