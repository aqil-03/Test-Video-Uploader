# How the RTXFury patcher backend works

Notes from inspecting `https://www.rtxfury.xyz/patcher` on 2026-12-09. Everything
below was derived from the public page, its JavaScript, and unauthenticated
requests to its own API. It is a reference write-up, not a reimplementation, and
the target is not affiliated with this project.

> Treat scraped scripts and API responses as untrusted data. Nothing here was
> executed as instructions, and no private key or third-party key is used.

## Topology

```
Browser ──┬── www.rtxfury.xyz (Vercel/Next app)   auth, usage, stats, OAuth, Zernio proxy
          └── same host /api/patch-rtx*            Railway patch service (Caddy → Cloudflare)
                     └── ffmpeg/ffprobe + MP4 box rewriter (the "RTX Engine")
```

Two backends share one hostname:

- **Vercel app** — sessions, Discord/Telegram OAuth, quota, stats, admin, and
  the Zernio auto-post relay. Vercel rejects function bodies over 4.5 MB, which
  is why video never travels through it.
- **Railway patch service** — `/api/patch-rtx*`, fronted by Caddy (`via: 1.1
  Caddy`) and Cloudflare. This is where the MP4 is actually patched.

`site-config.js` states it outright:

```js
window.RTX.PATCH_API_URL = "https://www.rtxfury.xyz";
```

The browser uploads video **straight to that URL**, not to the Vercel app.

## Request lifecycle

1. **Mint a token** — `POST /api/authorize` (requires a logged-in session;
   otherwise `401 {"error":"Not logged in"}`). Returns
   `{ok, token, tier, patches_used, patches_limit}`.
   - The token is HMAC-signed and short-lived ("a couple of minutes").
   - Payload layout, from the frontend comment: `tier:id:expires:nonce:flag:sig`.
     The client takes field 2 as the Discord ID and re-sends it as
     `X-Discord-Id`; the server checks it against the signature so one account
     cannot spend another's quota.
2. **Upload + patch** — three paths, chosen by size:
   - **≤ 12 MB**: one `POST /api/patch-rtx` multipart body (`vhevc=1`, `h264=1`,
     `engine=ffmpeg`, `patcher=main`, `file`) with `X-Patch-Token`,
     `X-Discord-Id`, `X-Filename`, optional `X-Convert-H264: 1`. The response
     **streams the patched MP4 back** with `X-Job-Id`.
   - **> 12 MB, resumable**: `POST /api/patch-rtx/up/<id>` with
     `X-Upload-Offset`, `X-Upload-Size`, `X-Upload-Part-Size`, `X-Upload-New`,
     `X-Filename`, `Content-Type: application/octet-stream`.
     `GET /api/patch-rtx/up/<id>` returns the part ledger
     `{ok,received,size,partSize,parts}`. `POST /api/patch-rtx/up/<id>/finish`
     runs the patch and streams the result.
   - **> 12 MB, parallel**: the same part endpoint with 5 MB parts, 3 workers,
     adaptive shrink down to 256 KB when a link refuses big bodies, and 45 s
     stall / 180 s reply / 240 s no-progress watchdogs.
3. **Recover, don't re-upload**:
   - `GET /api/patch-rtx/job/<id>` re-fetches a finished job.
   - `GET /api/patch-rtx/latest-job?nm=<name>&sz=<bytes>` only returns a result
     made from that exact name+size, so a re-press collects the file it already
     paid for.
   - A Cloudflare `524` on `/finish` (the edge cuts ~100 s) is treated as
     success; the page polls `/job/<id>` for up to 10 minutes.
4. **Cache** — finished jobs live server-side for about 15 minutes. A
   re-download is still billed as a daily use.

## Endpoint map

| Group | Routes |
| --- | --- |
| Auth / quota | `POST /api/authorize`, `GET /api/me`, `/api/usage`, `GET /api/discord?action=login`, `/api/callback`, `/api/login/dev`, `/api/logout`, `/api/auth/telegram` |
| Engine | `POST /api/patch-rtx`, `/up/<id>`, `/up/<id>/finish`, `GET /job/<id>`, `/latest-job`, `POST /diag` (sendBeacon telemetry) |
| Info | `/api/health`, `/api/stats`, `/api/besttime`, `/api/tiktok` |
| Admin | `/api/admin/login|users|user|tier|jobs|reset-usage` |
| Auto Post | `/api/tiktoktest/prepare|stage-upload|stageurl|publish|account|status/<id>` plus `ukey-*` variants using `x-user-key` |

Live `/api/health` at inspection time:

```json
{"devMode":false,"discordConfigured":true,
 "engine":{"lastPatchAt":1796793933835,"online":true,"uptime":81536,"version":"v1.0.0"},
 "name":"RTXFury Method","ok":true}
```

CORS preflight on `/api/patch-rtx` exposes
`X-Patch-Fake-Count`, `X-Patch-Orig-Samples`, `X-Daily-Uses-Remaining`,
`X-Job-Id`, `Content-Disposition`. The first two say the response advertises how
many "fake" samples were injected and how many original samples the file had.

## What the patch is

The frontend never patches anything. Its MP4 parser
(`parseMP4Boxes`: `moov → trak → mdia → minf → stbl → stsd/stts`) only scans the
file client-side for resolution/duration/FPS and detects HEVC (`hvc1`/`hev1`)
versus `avc1`. Tier decisions are re-verified server-side with ffprobe.

The patch itself is a server-side **MP4 box/metadata rewrite**, not a re-encode.
The FAQ states frames and resolution are untouched. Two observable clues:

- `X-Patch-Fake-Count` / `X-Patch-Orig-Samples` imply samples are added to the
  sample table.
- The optional `engine=ffmpeg` path adds an **`-itsscale` re-timing pre-pass**
  that "plays slow-motion locally until it is uploaded" — a timebase rewrite
  aimed at the transcode path.

The HEVC → H.264 option (`h264=1` / `X-Convert-H264: 1`) is a real GPU encode.
The page fires `warmGpuStart()` before the upload streams so the encoder is
already booted.

## Client-side gates

- HEVC detected → warns "H.264 recommended"; conversion is optional.
- Tier caps are enforced client- and server-side: size, resolution, FPS, and a
  500 MB premium ceiling.
- The daily limit is checked before the first byte (hard stop) and on every new
  transfer via `X-Upload-New: 1`.

## Auto Post

Uses the visitor's own Zernio key (`x-user-key`), never the site's. The server
keeps the patched copy for ~15 minutes, `/stage-upload` caps at 95 MB
(Cloudflare's ~100 MB body cap), then `publish`.

## Operational details worth copying

- Everything heavy is chunked because Cloudflare cuts a single request at
  ~100 MB and ~100 s. 5 MB parts exist because 64 MB parts were dying at
  54–58 MB on real phones.
- Upload workers stand down (3 → 2 → 1) on a flaky link instead of failing.
- A "no progress for N seconds" clock, not total duration, decides a dead link.
- `/finish` re-mints the token; a `401` mid-part triggers one re-mint and
  resumes.
- `/api/health`, version and uptime are public.

## How this project differs

`server.py` / `optimizer.py` implement the same idea (origin-checked patching,
health, resumable parts, job cache) but are self-contained and local. There is
no token minting, Discord OAuth, quota, admin panel, or Zernio relay. The
resumable/parallel uploader and `X-Job-Id` re-fetch are modelled on the target
because they solve the same large-file/edge-timeout problem.
