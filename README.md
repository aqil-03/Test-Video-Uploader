# RTX Local — TikTok Optimizer (localhost)

A local rebuild of the RTXFury TikTok Optimizer page. Same idea, same workflow,
same dark/green look — but everything runs on your machine, there is no login,
no Discord, no quota and no resolution/FPS gate.

<p align="center"><b>Unlimited · 4K · 120 FPS · no upload · no account</b></p>

---

## Run it

```bat
python server.py
```

Then open the URL it prints, normally:

```
http://127.0.0.1:8000
```

If port 8000 is blocked by Windows (Hyper-V excluded ranges), the server
automatically tries 8080, 8787, 5173, 3000 and 8081. You can also request one:

```bat
python server.py 8787
```

Only the Python standard library is required. Python 3.10+ recommended
(tested on 3.15).

**ffmpeg is bundled** at `tools\ffmpeg.exe` (Windows x64, ~105 MB). It powers
the HEVC clean remux and the optional HEVC → H.264 conversion. You can also put
ffmpeg on `PATH` or set `FFMPEG_BIN`. Without it the app falls back to a
container-only clean patch (still no re-encode).

---

## What it does

The optimizer works in one of two profiles:

### HEVC → clean stream-copy remux (default)

This is what the reference engine actually does. It is **not** a metadata
trick:

```bat
ffmpeg -i in.mp4 -map 0:v:0 -map 0:a:0? -c copy -tag:v hvc1 -movflags +faststart out.mp4
```

- one video track, **one** audio track (extra tracks dropped)
- original `hvc1` HEVC codec tag preserved
- real movie duration (no `0xFFFFFFFF`)
- standard `isom` / `iso2` / `mp41` header
- movie timescale canonicalised to 1000
- SDR `colr` and `sdtp` removed
- **the last four AAC samples are overwritten with the 15-byte audio-tail
  packet** (`a09800400128006400000350000038`), zero-padded to the existing
  sample sizes
- no duplicate audio track, no ghost samples

That last step is the actual ingest signal. With it, the engine's output for the
same 3.2 s clip is **byte-identical** (SHA-256 `596b8252…`) to the reference
file that TikTok served untouched.

**Confirmed 2026-11-29:** the byte-identical output was uploaded manually in
Edge at tiktok.com and TikTok kept it as **1080p HEVC** — same result as the
reference file. The previous build, which lacked the audio tail, was
transcoded to 540p H.264.

This is the shape TikTok preserves as HEVC. Our earlier output added the H.264
signals to an HEVC file, and TikTok responded by transcoding it to H.264.

### H.264 → metadata signals (default for AVC)

For H.264 the optimizer is a lossless container patcher. Video and audio
samples are copied byte-for-byte; only the boxes that describe them change.

1. **`ftyp` rewritten** — `isom` (with `avc1` compatible brand).
2. **Faststart** — `moov` moved in front of `mdat`.
3. **Chunk offsets rebased** — every `stco` / `co64` entry rewritten for the
   new layout (widened to 64-bit above 4 GB).
4. **Optional signals** — aliased audio track, unknown `mvhd` duration,
   ghost frame density.

| Signal | Box | Why |
| --- | --- | --- |
| Second audio track (aliased) | new `trak` + `tkhd` | Points at the same AAC bytes, same `alternate_group`. Produced byte-identical TikTok returns for H.264 in the Nov 2026 public test. |
| Unknown movie duration | `mvhd` | `0xFFFFFFFF`. Worked alone until Nov 2026; kept as a second signal. |
| Ghost frame density (off) | `stts` / `stsz` / `stco` / `stsc` / `ctts` / `stss` | Experimental: expands each video sample into N aliased samples, keeping the real duration. Some decoders warn on duplicate POC. |
| HEVC → H.264 (off) | ffmpeg | The only path that re-encodes. |

The **Profile** selector in the UI can force `Clean remux` for any codec or
force `Metadata signals` on HEVC for experiments. `Auto` picks clean for HEVC
and signals for H.264.

The report lists exactly what was written for each job.

### Why HEVC is not a free pass

TikTok accepts HEVC, but it only *keeps* HEVC when the upload is a clean HEVC
MP4. A second audio track or an unreadable duration pushes its ingest to the
H.264 transcode path — which is exactly what the first local build did. The
codec is not the bypass; the container shape decides whether the codec
survives.

### Why 4K 120 FPS is free

Nothing is decoded. Cost scales with the number of samples in the index, not
with resolution. A 26 MB / 35 s 1080p60 HEVC remux takes under 100 ms. The only
slow path is the optional HEVC → H.264 conversion.

---

## Files

```
server.py            local HTTP server + upload endpoint
optimizer.py         the MP4 box engine (also a CLI)
static/index.html    optimizer page
static/howto.html    step-by-step page
static/style.css     design system
static/app.js        client-side MP4 scan + upload/download
tools/ffmpeg.exe     bundled ffmpeg (HEVC remux / conversion)
tools/validate.py    structural validator for patched files
tools/inspect_boxes.py  box-level inspector / profile comparison
tools/e2e.mjs        CDP end-to-end test (scan -> optimize -> result)
testdata/            small H.264 / HEVC / mdat-first fixtures
docs/rtxfury-backend.md  how the reference patcher's backend is built
```

### Resumable uploads

Clips over 12 MB use 5 MB parts (3 in flight) and resume from whatever the
server already holds, instead of sending the whole file in one request. The
server keeps a finished result for 15 minutes, so a dropped download is
re-collected from `/api/optimize/job/<id>` without re-uploading or re-patching.
This matters behind nginx/Cloudflare, which cap a single request at ~100 MB and
~100 s.

| Endpoint | Purpose |
| --- | --- |
| `POST /api/optimize/up/<id>` | send one part (`X-Upload-Offset`, `X-Upload-Size`, `X-Upload-Part-Size`) |
| `GET /api/optimize/up/<id>` | part ledger `{received,size,partSize,parts}` |
| `POST /api/optimize/up/<id>/finish` | patch the assembled upload and stream the result |
| `GET /api/optimize/job/<id>` | re-fetch a finished result (15 min TTL) |
| `GET /api/optimize/latest-job?nm=&sz=` | re-fetch by original name + size |

### CLI

```bat
python optimizer.py input.mp4 output.mp4
python optimizer.py input.mp4 output.mp4 --profile clean
python optimizer.py input.mp4 output.mp4 --profile signals --ghost 5
```

### Tests

```bat
python tools\validate.py testdata\out_h264.mp4
node tools\e2e.mjs testdata\hevc_faststart.mp4 shot.png
```

`tools/e2e.mjs` expects Chrome running with `--remote-debugging-port=9223` and
the server up on 8787.

---

## Verification (do this before trusting it)

1. Upload one patched clip and one unpatched copy of the same export, same
   account, minutes apart, visibility **Everyone**.
2. Download what TikTok serves and compare the **per-stream MD5**, not just the
   resolution:

   ```bat
   ffmpeg -i served.mp4 -map 0:v -c copy -f md5 -
   ffmpeg -i uploaded.mp4 -map 0:v -c copy -f md5 -
   ```

3. A matching hash means no re-encode. A 576p return means the ingest
   re-encoded it — try the other signal toggles, another route, or a cleaner
   export.

---

## Honest limits

This targets undocumented TikTok ingest behaviour. It has changed more than
once in 2026 (the `mvhd`-only trick stopped working on 15 Nov 2026) and it can
change again at any time. Results vary by account, region and upload route.
Nothing here is affiliated with TikTok, ByteDance or RTXFury.

**Upload path matters more than the patch:**

- post from `tiktok.com` / TikTok Studio on a desktop browser;
- turn **Upload HD** on;
- set visibility to **Everyone**, not “Only me”;
- do **not** trim, add a sound, or apply a filter after optimizing;
- do not pass the file through WhatsApp / iMessage / most Discord tiers.

Everything is local: the server listens on all interfaces so a reverse proxy can
reach it, temporary files are deleted after each job, and the only optional
network user is ffmpeg. For pure-local use, firewall the port so only this
machine can reach it.

---

## Deploy to AWS EC2 + Cloudflare

The optimizer runs a small local Python server (`server.py`, port 8787 by
default via the `rtx-local.service` systemd unit). For remote hosting, put it
behind nginx on an EC2 instance and proxy through Cloudflare for HTTPS.

### 1. AWS EC2

1. Launch an Ubuntu EC2 instance (t2.micro / t3.micro is plenty).
2. Security group inbound rules: SSH (22) from your IP, HTTP (80) and/or HTTPS (443) open.
3. Install and set up:

```bat
sudo apt update && sudo apt install -y nginx python3 git ffmpeg certbot python3-certbot-nginx
sudo git clone https://github.com/aqil-03/Test-Video-Uploader.git /opt/rtx-local
cd /opt/rtx-local
sudo cp rtx-local.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now rtx-local
sudo ln -s /opt/rtx-local/nginx/rtx-local.conf /etc/nginx/sites-available/rtx-local
sudo ln -s /etc/nginx/sites-available/rtx-local /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
```

### 2. Cloudflare

1. Add an A record for your domain → EC2 public IP, **Proxy ON**.
2. SSL/TLS mode: **Full (strict)** once nginx has a Let's Encrypt cert
   (e.g. `sudo certbot --nginx -d yourdomain.com`), otherwise **Flexible**.

### 3. Traffic flow

```
Browser → Cloudflare (TLS terminated) → EC2 nginx (TLS + proxy) → python server.py (127.0.0.1:8787)
```
