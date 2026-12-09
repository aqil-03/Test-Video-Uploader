/* Oppain Optimizer — client. Reads the MP4 boxes for the scan, then uploads the
   file to the local optimizer server and hands back the patched bytes.

   Small clips go in one request. Big clips use the resumable part uploader so
   a dropped part costs 5 MB rather than the whole video, and a finished job can
   be collected again with /api/optimize/job/<id> without re-uploading. */
(() => {
  "use strict";

  const $ = (s) => document.querySelector(s);
  const fileInput = $("#file");
  const drop = $("#drop");
  const scan = $("#scan");
  const runBtn = $("#run");
  const runLabel = $("#runLabel");
  const progress = $("#progress");
  const bar = $("#bar");
  const barFill = $("#barFill");
  const pPct = $("#pPct");
  const pStage = $("#pStage");
  const logEl = $("#log");
  const result = $("#result");

  let file = null;
  let meta = null;
  let health = null;
  let outUrl = "";
  let outName = "optimized.mp4";
  let busy = false;

  /* ------------------------------------------------------------------ util */
  const U32 = (b, o) => (b[o] << 24 | b[o + 1] << 16 | b[o + 2] << 8 | b[o + 3]) >>> 0;
  const U16 = (b, o) => (b[o] << 8 | b[o + 1]);
  const U64 = (b, o) => U32(b, o) * 4294967296 + U32(b, o + 4);
  const FCC = (b, o) => String.fromCharCode(b[o], b[o + 1], b[o + 2], b[o + 3]);
  const fmtBytes = (n) => {
    if (!Number.isFinite(n)) return "—";
    const u = ["B", "KB", "MB", "GB", "TB"];
    let i = 0;
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return (i === 0 ? n : n.toFixed(n < 10 ? 2 : 1)) + " " + u[i];
  };
  const fmtDur = (s) => {
    if (!s || !Number.isFinite(s)) return "—";
    const m = Math.floor(s / 60), r = Math.floor(s % 60);
    return m + ":" + String(r).padStart(2, "0");
  };
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  /* ------------------------------------------------------------- box parse */
  const CONTAINERS = new Set(["moov", "trak", "mdia", "minf", "stbl", "edts", "dinf", "udta", "tref"]);

  function parseBoxes(b, start, end) {
    const out = [];
    let p = start;
    while (p + 8 <= end) {
      let size = U32(b, p), hdr = 8;
      const type = FCC(b, p + 4);
      if (size === 1) { if (p + 16 > end) break; size = U64(b, p + 8); hdr = 16; }
      else if (size === 0) size = end - p;
      if (size < hdr || p + size > end) break;
      if (CONTAINERS.has(type)) out.push({ type, start: p, size, hdr, children: parseBoxes(b, p + hdr, p + size) });
      else out.push({ type, start: p, size, hdr, payload: p + hdr, payloadEnd: p + size });
      p += size;
    }
    return out;
  }
  const find = (nodes, t) => nodes && nodes.find((n) => n.type === t);
  const kids = (nodes, t) => (nodes || []).filter((n) => n.type === t);
  function down(node, ...types) {
    let cur = node;
    for (const t of types) {
      if (!cur || !cur.children) return null;
      cur = find(cur.children, t);
    }
    return cur;
  }

  async function locateMoov(f) {
    const size = f.size;
    const headLen = Math.min(size, 4 * 1024 * 1024);
    const head = new Uint8Array(await f.slice(0, headLen).arrayBuffer());
    let p = 0;
    while (p + 8 <= head.length) {
      let sz = U32(head, p), hdr = 8;
      const typ = FCC(head, p + 4);
      if (sz === 1) { if (p + 16 > head.length) break; sz = U64(head, p + 8); hdr = 16; }
      else if (sz === 0) sz = head.length - p;
      if (sz < hdr || p + sz > head.length) break;
      if (typ === "moov") return { start: p + hdr, size: sz - hdr };
      p += sz;
    }
    // moov at the end (normal for many exports)
    const tailLen = Math.min(size, 48 * 1024 * 1024);
    const tailStart = size - tailLen;
    const tail = new Uint8Array(await f.slice(tailStart).arrayBuffer());
    for (let i = 0; i + 8 <= tail.length; i++) {
      if (tail[i + 4] === 0x6d && tail[i + 5] === 0x6f && tail[i + 6] === 0x6f && tail[i + 7] === 0x76) {
        const sz = U32(tail, i);
        if (sz >= 8 && i + sz <= tail.length) return { start: tailStart + i + 8, size: sz - 8 };
      }
    }
    return null;
  }

  async function scanFile(f) {
    const moovPos = await locateMoov(f);
    if (!moovPos) throw new Error("Could not find the MP4 moov box. Is this a fragmented or non-MP4 file?");
    const buf = new Uint8Array(await f.slice(moovPos.start, moovPos.start + moovPos.size).arrayBuffer());
    const moov = { type: "moov", children: parseBoxes(buf, 0, buf.length) };
    const traks = kids(moov.children, "trak");
    const info = { w: 0, h: 0, fps: 0, dur: 0, codec: "", hasAudio: false, tracks: traks.length };
    for (const trak of traks) {
      const hdlr = down(trak, "mdia", "hdlr");
      let handler = "";
      if (hdlr) handler = FCC(buf, hdlr.payload + 8);
      const mdhd = down(trak, "mdia", "mdhd");
      let ts = 0, dur = 0;
      if (mdhd) {
        const v = buf[mdhd.payload];
        if (v === 1) { ts = U32(buf, mdhd.payload + 20); dur = U64(buf, mdhd.payload + 24); }
        else { ts = U32(buf, mdhd.payload + 12); dur = U32(buf, mdhd.payload + 16); }
      }
      if (handler === "soun") info.hasAudio = true;
      if (handler !== "vide") continue;

      const tkhd = find(trak.children, "tkhd");
      if (tkhd) {
        const v = buf[tkhd.payload];
        const off = tkhd.payload + (v === 1 ? 88 : 76);
        info.w = U32(buf, off) >>> 16;
        info.h = U32(buf, off + 4) >>> 16;
      }
      const stbl = down(trak, "mdia", "minf", "stbl");
      const stsd = stbl && find(stbl.children, "stsd");
      if (stsd) {
        info.codec = FCC(buf, stsd.payload + 12);
        if (!info.w || !info.h) {
          info.w = U16(buf, stsd.payload + 40);
          info.h = U16(buf, stsd.payload + 42);
        }
      }
      const stts = stbl && find(stbl.children, "stts");
      if (stts && ts) {
        const n = U32(buf, stts.payload + 4);
        let count = 0, ticks = 0;
        for (let i = 0; i < Math.min(n, 20000); i++) {
          const c = U32(buf, stts.payload + 8 + i * 8);
          const d = U32(buf, stts.payload + 12 + i * 8);
          count += c; ticks += c * d;
        }
        if (ticks) info.fps = count * ts / ticks;
      }
      if (ts && dur) info.dur = dur / ts;
    }
    return info;
  }

  /* ------------------------------------------------------------ scan view */
  function renderScan(f, m) {
    scan.hidden = false;
    $("#sSize").textContent = fmtBytes(f.size);
    $("#sRes").textContent = m.w && m.h ? m.w + "×" + m.h : "UNKNOWN";
    $("#sDur").textContent = fmtDur(m.dur);
    $("#sFps").textContent = m.fps ? (Math.round(m.fps * 100) / 100) + " fps" : "UNKNOWN";

    const healthEl = $("#sHealth");
    let label = "READY", cls = "ok";
    if (!m.w || !m.h) { label = "UNKNOWN SIZE"; cls = "warn"; }
    if (!m.hasAudio) { label = "NO AUDIO TRACK"; cls = "bad"; }
    if (!m.codec) { label = "NO VIDEO"; cls = "bad"; }
    if (label === "READY" && /hev|hvc/i.test(m.codec)) label = "READY · HEVC";
    healthEl.textContent = label;
    healthEl.className = "v " + cls;

    drop.classList.add("has-file");
    $("#dropTitle").textContent = f.name;
    $("#dropSub").textContent = fmtBytes(f.size) + " · " + (m.codec || "unknown codec") + " · click to change";
    runBtn.disabled = false;
    result.hidden = true;
    progress.hidden = true;
  }

  /* --------------------------------------------------------------- options */
  function bindToggle(id) {
    const label = $(id);
    const cb = label.querySelector("input");
    const sync = () => label.classList.toggle("on", cb.checked);
    cb.addEventListener("change", sync);
    sync();
  }
  bindToggle("#optAudio");
  bindToggle("#optDuration");
  bindToggle("#optConvert");

  /* ------------------------------------------------------------ profiles */
  const modeSelect = $("#modeSelect");
  const SIGNAL_IDS = ["#optAudio", "#optDuration"];

  function setSignalsEnabled(on) {
    for (const id of SIGNAL_IDS) {
      const label = $(id), cb = label.querySelector("input");
      cb.disabled = !on;
      label.classList.toggle("disabled", !on);
      label.classList.toggle("on", on && cb.checked);
    }
    $("#ghostSelect").disabled = !on;
    $("#ghostRow").style.opacity = on ? "1" : ".45";
  }

  function applyMode(mode) {
    const hevc = !!(meta && /^(hvc1|hev1|dvh1|dvhe)$/i.test(meta.codec));
    const clean = mode === "clean" || (mode === "auto" && hevc);
    if (clean) {
      $("#cbAudio").checked = false;
      $("#cbDuration").checked = false;
      $("#ghostSelect").value = "0";
    } else if (mode === "signals") {
      $("#cbAudio").checked = true;
      $("#cbDuration").checked = true;
    }
    $("#optAudio").classList.toggle("on", $("#cbAudio").checked);
    $("#optDuration").classList.toggle("on", $("#cbDuration").checked);
    setSignalsEnabled(!clean);
    const note = $("#profileNote");
    if (clean) {
      note.textContent = hevc
        ? "HEVC detected — clean remux keeps the HEVC codec"
        : "Clean remux — one audio track, real duration, standard isom header";
    } else if (mode === "signals") {
      note.textContent = "Metadata signals — alias audio track + unknown duration";
    } else {
      note.textContent = "Auto — HEVC uses a clean remux, H.264 uses the signals";
    }
  }

  modeSelect.addEventListener("change", () => applyMode(modeSelect.value));
  applyMode("auto");

  $("#cbConvert").addEventListener("change", (e) => {
    $("#presetSelect").hidden = !e.target.checked;
    $("#ghostRow").style.opacity = e.target.checked ? ".55" : "1";
  });

  /* --------------------------------------------------------------- picking */
  async function pick(f) {
    if (!f) return;
    const ok = /\.(mp4|mov|m4v)$/i.test(f.name) || /^video\//.test(f.type);
    if (!ok) { alert("Choose an MP4 or MOV file."); return; }
    file = f;
    meta = null;
    outUrl && URL.revokeObjectURL(outUrl);
    outUrl = "";
    scan.hidden = false;
    $("#sSize").textContent = fmtBytes(f.size);
    $("#sRes").textContent = "SCANNING…";
    $("#sDur").textContent = "SCANNING…";
    $("#sFps").textContent = "SCANNING…";
    $("#sHealth").textContent = "SCANNING…";
    $("#sHealth").className = "v";
    $("#dropTitle").textContent = f.name;
    $("#dropSub").textContent = fmtBytes(f.size) + " · reading container…";
    runBtn.disabled = true;
    try {
      meta = await scanFile(f);
      renderScan(f, meta);
      modeSelect.value = "auto";
      applyMode("auto");
      if (!meta.hasAudio) {
        $("#sHealth").textContent = "NO AUDIO — can't patch";
        $("#sHealth").className = "v bad";
        runBtn.disabled = true;
      }
    } catch (err) {
      $("#sHealth").textContent = "UNREADABLE";
      $("#sHealth").className = "v bad";
      $("#dropSub").textContent = err.message;
      runBtn.disabled = true;
    }
  }

  drop.addEventListener("click", () => fileInput.click());
  drop.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); fileInput.click(); }
  });
  fileInput.addEventListener("change", () => pick(fileInput.files && fileInput.files[0]));

  let dragDepth = 0;
  ["dragenter", "dragover"].forEach((ev) => drop.addEventListener(ev, (e) => {
    e.preventDefault(); dragDepth++; drop.classList.add("over");
  }));
  ["dragleave", "drop"].forEach((ev) => drop.addEventListener(ev, (e) => {
    e.preventDefault();
    if (ev === "drop" && e.dataTransfer.files && e.dataTransfer.files[0]) return pick(e.dataTransfer.files[0]);
    dragDepth = Math.max(0, dragDepth - 1);
    if (!dragDepth) drop.classList.remove("over");
  }));

  /* ---------------------------------------------------------------- status */
  async function loadHealth() {
    try {
      health = await (await fetch("/api/health", { cache: "no-store" })).json();
      $("#engineDot").classList.toggle("off", !health.ok);
      if (!health.ffmpeg) {
        $("#optConvert").classList.add("disabled");
        $("#cbConvert").disabled = true;
        $("#convertNote").textContent = "ffmpeg not found on PATH — lossless patch only. Install ffmpeg to enable HEVC→H.264.";
      } else {
        $("#convertNote").textContent = "ffmpeg detected. H.264 is the most reliable upload — but this step does re-encode.";
      }
    } catch (e) {
      $("#engineDot").classList.add("off");
      $("#engineState").lastChild.textContent = " Offline";
    }
  }

  /* --------------------------------------------------------------- process */
  function setStage(t) { pStage.textContent = t; }
  function setPct(n) { pPct.textContent = Math.round(n) + "%"; barFill.style.width = Math.max(0, Math.min(100, n)) + "%"; }
  function log(t) { logEl.innerHTML += (logEl.innerHTML ? "\n" : "") + t; logEl.scrollTop = logEl.scrollHeight; }
  function resetBar() { bar.classList.remove("indet"); barFill.style.width = "0%"; }
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function decodeReport(b64) {
    if (!b64) return {};
    try {
      return JSON.parse(decodeURIComponent(escape(atob(b64.replace(/-/g, "+").replace(/_/g, "/")))));
    } catch (e) { return {}; }
  }

  function randId() {
    const a = new Uint8Array(16);
    (crypto || window.msCrypto).getRandomValues(a);
    return Array.from(a, (b) => b.toString(16).padStart(2, "0")).join("");
  }

  const RESUME_THRESHOLD = 12 * 1024 * 1024;
  const PART_SIZE = 5 * 1024 * 1024;
  const PARTS_IN_FLIGHT = 3;
  const PART_TRIES = 8;

  // A soft 45→92% crawl while the server is encoding/patching and has not sent
  // response bytes yet. Returned function stops it.
  function softProgress(from) {
    bar.classList.add("indet");
    let v = from;
    const id = setInterval(() => { v = Math.min(92, v + 0.5); setPct(v); }, 400);
    return () => clearInterval(id);
  }

  // Single request: fine for small clips. The whole file is one body.
  function uploadSingleShot(q) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      let stopSoft = null;
      xhr.open("POST", "/api/optimize?" + q.toString(), true);
      xhr.responseType = "blob";
      xhr.setRequestHeader("Content-Type", "video/mp4");
      xhr.upload.onloadstart = () => setStage("Sending to local engine…");
      xhr.upload.onprogress = (e) => {
        if (e.lengthComputable) setPct(Math.min(45, (e.loaded / e.total) * 45));
      };
      xhr.upload.onload = () => {
        setStage($("#cbConvert").checked ? "Converting HEVC → H.264 (this takes a while)…" : "Patching the MP4 container…");
        stopSoft = softProgress(45);
      };
      xhr.onprogress = (e) => {
        if (e.lengthComputable && e.total) {
          if (stopSoft) { stopSoft(); stopSoft = null; }
          bar.classList.remove("indet");
          setPct(92 + (e.loaded / e.total) * 8);
          setStage("Downloading the optimized file…");
        }
      };
      xhr.onerror = () => { if (stopSoft) stopSoft(); reject(new Error("Network error — is server.py still running?")); };
      xhr.onabort = () => { if (stopSoft) stopSoft(); reject(new Error("Cancelled.")); };
      xhr.onload = async () => {
        if (stopSoft) stopSoft();
        bar.classList.remove("indet");
        if (xhr.status < 200 || xhr.status >= 300) {
          let msg = "The engine refused the file.";
          try { const j = JSON.parse(await xhr.response.text()); msg = j.error || msg; } catch (e) {}
          return reject(new Error(msg));
        }
        resolve({
          blob: xhr.response,
          report: decodeReport(xhr.getResponseHeader("X-Report")),
          jobId: xhr.getResponseHeader("X-Job-Id"),
        });
      };
      xhr.send(file);
    });
  }

  // One resumable part. The server writes it at X-Upload-Offset and answers
  // with the contiguous byte count it now holds.
  function postPart(id, offset, total, partSize, blob, isNew, onLive) {
    return new Promise((resolve, reject) => {
      const x = new XMLHttpRequest();
      x.open("POST", "/api/optimize/up/" + id, true);
      x.responseType = "json";
      x.timeout = 180000;
      x.setRequestHeader("Content-Type", "application/octet-stream");
      x.setRequestHeader("X-Upload-Offset", String(offset));
      x.setRequestHeader("X-Upload-Size", String(total));
      x.setRequestHeader("X-Upload-Part-Size", String(partSize));
      x.setRequestHeader("X-Filename", file.name.replace(/[^\x20-\x7E]/g, "_"));
      if (isNew) x.setRequestHeader("X-Upload-New", "1");
      x.upload.onprogress = (ev) => { if (ev.lengthComputable) onLive(ev.loaded); };
      x.onload = () => {
        if (x.status >= 200 && x.status < 300) { resolve(x.response || {}); return; }
        const body = x.response || {};
        reject({ status: x.status, text: body.error || ("Upload refused (" + x.status + ")"), received: body.received });
      };
      x.onerror = () => reject({ dropped: true });
      x.onabort = () => reject({ dropped: true });
      x.ontimeout = () => reject({ dropped: true });
      x.send(blob);
    });
  }

  // Collect a finished result by job id. Used when /finish died mid-air and as
  // a plain re-download. The server keeps it for 15 minutes.
  function fetchJobBlob(id) {
    return new Promise((resolve) => {
      let tries = 0;
      const attempt = () => {
        tries++;
        const x = new XMLHttpRequest();
        x.open("GET", "/api/optimize/job/" + id, true);
        x.responseType = "blob";
        x.timeout = 180000;
        x.onload = () => {
          if (x.status >= 200 && x.status < 300 && x.response && x.response.size) {
            bar.classList.remove("indet");
            setPct(100);
            resolve({ blob: x.response, report: decodeReport(x.getResponseHeader("X-Report")), jobId: id });
            return;
          }
          if ((x.status === 404 || x.status === 410 || x.status === 0) && tries < 120) {
            setTimeout(attempt, tries < 12 ? 1000 : 5000);
            return;
          }
          resolve(null);
        };
        x.onerror = () => { if (tries < 120) setTimeout(attempt, 2000); else resolve(null); };
        x.ontimeout = () => { if (tries < 120) setTimeout(attempt, 2000); else resolve(null); };
        x.onprogress = (ev) => {
          if (ev.lengthComputable && ev.total > 0) {
            bar.classList.remove("indet");
            setPct(92 + (ev.loaded / ev.total) * 8);
            setStage("Downloading your optimized file…");
          }
        };
        x.send();
      };
      attempt();
    });
  }

  function finishUpload(id, q) {
    return new Promise((resolve, reject) => {
      const x = new XMLHttpRequest();
      let stopSoft = null;
      x.open("POST", "/api/optimize/up/" + id + "/finish?" + q.toString(), true);
      x.responseType = "blob";
      x.setRequestHeader("Content-Type", "application/json");
      x.upload.onload = () => {
        setStage($("#cbConvert").checked ? "Converting HEVC → H.264 (this takes a while)…" : "Patching the MP4 container…");
        stopSoft = softProgress(45);
      };
      x.onprogress = (ev) => {
        if (ev.lengthComputable && ev.total > 0) {
          if (stopSoft) { stopSoft(); stopSoft = null; }
          bar.classList.remove("indet");
          setPct(92 + (ev.loaded / ev.total) * 8);
          setStage("Downloading " + fmtBytes(ev.loaded) + " / " + fmtBytes(ev.total));
        }
      };
      x.onload = async () => {
        if (stopSoft) stopSoft();
        bar.classList.remove("indet");
        if (x.status >= 200 && x.status < 300) {
          resolve({
            blob: x.response,
            report: decodeReport(x.getResponseHeader("X-Report")),
            jobId: x.getResponseHeader("X-Job-Id") || id,
          });
          return;
        }
        let msg = "Optimization failed (" + x.status + ")";
        try { const j = JSON.parse(await x.response.text()); msg = j.error || msg; } catch (e) {}
        reject(new Error(msg));
      };
      x.onerror = async () => {
        if (stopSoft) stopSoft();
        setStage("Collecting your finished video…");
        const got = await fetchJobBlob(id);
        if (got) resolve(got);
        else reject(new Error("Your file was patched, but it could not be collected yet. Press again — it is fetched without re-uploading."));
      };
      x.onabort = () => { if (stopSoft) stopSoft(); reject(new Error("Cancelled.")); };
      x.send("{}");
    });
  }

  // Big-file uploader: fixed 5 MB parts, 3 in flight, resumes from the parts
  // the server already holds. A part is re-sliced on every attempt.
  async function uploadParallel(q) {
    const id = randId();
    const total = file.size;
    const partSize = PART_SIZE;
    const totalParts = Math.max(1, Math.ceil(total / partSize));
    const doneSet = new Set();

    // A reloaded page finds its parts on the server and only sends the rest.
    try {
      const r = await fetch("/api/optimize/up/" + id, { cache: "no-store" });
      if (r.ok) {
        const d = await r.json();
        if (d && d.ok && d.partSize === partSize && Array.isArray(d.parts)) {
          for (const i of d.parts) if (i >= 0 && i < totalParts) doneSet.add(i);
        }
      }
    } catch (e) { /* first upload: nothing to resume */ }

    const live = new Map();
    let highWater = 0;
    function paint() {
      let sent = 0;
      doneSet.forEach((i) => { sent += Math.min(partSize, total - i * partSize); });
      live.forEach((v) => { sent += v; });
      if (sent > highWater) highWater = sent;
      setPct(Math.min(45, (highWater / total) * 45));
      setStage("Uploading " + fmtBytes(highWater) + " / " + fmtBytes(total));
    }
    const onLive = (offset, loaded) => { live.set(offset, loaded); paint(); };

    async function sendOne(index) {
      const offset = index * partSize;
      let tries = 0;
      while (true) {
        const blob = file.slice(offset, Math.min(offset + partSize, total));
        tries++;
        try {
          const d = await postPart(id, offset, total, partSize, blob,
            doneSet.size === 0 && index === 0,
            (loaded) => onLive(offset, loaded));
          if (!d || typeof d.part !== "number") {
            const e = new Error("no-part-mode");
            e.noPartMode = true;
            throw e;
          }
          live.delete(offset);
          doneSet.add(index);
          paint();
          return;
        } catch (e) {
          live.delete(offset);
          paint();
          if (e && e.noPartMode) throw e;
          if (e && e.status && e.status !== 409) throw new Error(e.text || ("Upload refused (" + e.status + ")"));
          if (tries >= PART_TRIES) {
            throw new Error("Upload keeps failing at " + fmtBytes(offset) + " of " + fmtBytes(total) + " — press again to resume.");
          }
          setStage("Reconnecting… " + fmtBytes(offset) + " / " + fmtBytes(total));
          await sleep(Math.min(1200 * tries, 4000));
        }
      }
    }

    const pending = [];
    for (let i = 0; i < totalParts; i++) if (!doneSet.has(i)) pending.push(i);
    paint();

    let fatal = null;
    async function worker() {
      while (!fatal) {
        const next = pending.shift();
        if (next === undefined) return;
        try { await sendOne(next); } catch (e) { fatal = fatal || e; return; }
      }
    }
    const slots = Math.max(1, Math.min(PARTS_IN_FLIGHT, pending.length));
    await Promise.all(Array.from({ length: slots }, worker));
    if (fatal) throw fatal;
    return finishUpload(id, q);
  }

  async function run() {
    if (!file || busy) return;
    busy = true;
    runBtn.disabled = true;
    runLabel.textContent = "Optimizing…";
    result.hidden = true;
    progress.hidden = false;
    logEl.textContent = "";
    resetBar();
    setPct(0);
    setStage("Reading container…");
    log("<b>engine</b> oppain local v1.0 · " + (meta ? meta.codec + " " + meta.w + "×" + meta.h : "file"));
    log("<b>input</b> " + file.name + " · " + fmtBytes(file.size));

    const q = new URLSearchParams({
      name: file.name,
      ghost: $("#ghostSelect").value,
      audio: $("#cbAudio").checked ? "1" : "0",
      duration: $("#cbDuration").checked ? "1" : "0",
      convert: $("#cbConvert").checked ? "1" : "0",
      preset: $("#presetSelect").value,
      crf: "17",
      profile: modeSelect.value,
    });

    const t0 = performance.now();
    try {
      const res = file.size > RESUME_THRESHOLD ? await uploadParallel(q) : await uploadSingleShot(q);
      bar.classList.remove("indet");
      setPct(100);
      setStage("Done.");
      log("<b>output</b> " + fmtBytes(res.blob.size) + " · " + ((performance.now() - t0) / 1000).toFixed(2) + "s");
      outUrl && URL.revokeObjectURL(outUrl);
      outUrl = URL.createObjectURL(res.blob);
      outName = res.report.download_name || ("optimized-" + file.name.replace(/\.[^.]+$/, "") + ".mp4");
      showResult(res.report, res.blob);
    } catch (e) {
      bar.classList.remove("indet");
      busy = false;
      runBtn.disabled = false;
      runLabel.textContent = "Optimize Video";
      setStage("Failed");
      setPct(0);
      log("<b style='color:#E5484D'>error</b> " + esc(e.message || e));
    }
  }

  runBtn.addEventListener("click", run);

  function showResult(rep, blob) {
    busy = false;
    result.hidden = false;
    runBtn.disabled = false;
    runLabel.textContent = "Optimize Video";
    const prof = rep.profile || "";
    const profLabel = prof === "clean-remux" ? "Clean remux"
      : prof === "clean-patch" ? "Clean patch"
      : prof === "signals" ? "Metadata signals" : "—";
    $("#resSub").textContent = prof === "clean-remux"
      ? "Clean stream-copy remux · no re-encode · one audio track"
      : "Optimized locally · " + (rep.steps ? rep.steps.length : 0) + " container changes";

    const cells = [
      ["Profile", profLabel],
      ["Codec", (rep.codec || "—").toUpperCase()],
      ["Resolution", rep.width && rep.height ? rep.width + "×" + rep.height : "—"],
      ["Frame rate", rep.fps ? (Math.round(rep.fps * 100) / 100) + " fps" : "—"],
      ["Duration", fmtDur(rep.duration)],
      ["Size", fmtBytes(rep.input_bytes) + " → " + fmtBytes(rep.output_bytes)],
    ];
    $("#resKv").innerHTML = cells.map(([k, v]) => `<div><div class="k">${k}</div><div class="v">${esc(v)}</div></div>`).join("");

    const steps = (rep.steps || []).slice();
    steps.push("Video/audio samples copied byte-for-byte");
    if (rep.ghost) steps.push("Ghost density ×" + rep.ghost + " (experimental)");
    $("#resSteps").innerHTML = steps.map((s) => `<li>${esc(s)}</li>`).join("");

    $("#download").onclick = () => {
      const a = document.createElement("a");
      a.href = outUrl;
      a.download = outName;
      document.body.appendChild(a);
      a.click();
      a.remove();
    };
    result.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  $("#again").addEventListener("click", () => {
    file = null;
    meta = null;
    fileInput.value = "";
    result.hidden = true;
    progress.hidden = true;
    scan.hidden = true;
    drop.classList.remove("has-file");
    $("#dropTitle").textContent = "Drop your video here";
    $("#dropSub").textContent = "or click to browse · MP4 / MOV — H.264 or H.265 (HEVC), with audio";
    runBtn.disabled = true;
    runLabel.textContent = "Optimize Video";
    modeSelect.value = "auto";
    applyMode("auto");
    if (outUrl) { URL.revokeObjectURL(outUrl); outUrl = ""; }
    window.scrollTo({ top: 0, behavior: "smooth" });
  });

  loadHealth();
})();
