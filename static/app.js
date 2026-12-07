/* RTX Local — client. Reads the MP4 boxes for the scan, then posts the file
   to the local optimizer server and hands back the patched bytes. */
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

  runBtn.addEventListener("click", () => {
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
    log("<b>engine</b> rtx-local v1.0 · " + (meta ? meta.codec + " " + meta.w + "×" + meta.h : "file"));
    log("<b>input</b> " + file.name + " · " + fmtBytes(file.size));

    const convert = $("#cbConvert").checked;
    const q = new URLSearchParams({
      name: file.name,
      ghost: $("#ghostSelect").value,
      audio: $("#cbAudio").checked ? "1" : "0",
      duration: $("#cbDuration").checked ? "1" : "0",
      convert: convert ? "1" : "0",
      preset: $("#presetSelect").value,
      crf: "17",
      profile: modeSelect.value,
    });

    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/optimize?" + q.toString(), true);
    xhr.responseType = "blob";
    xhr.setRequestHeader("Content-Type", "video/mp4");
    const t0 = performance.now();
    let stageTimer = null;

    xhr.upload.onloadstart = () => setStage("Sending to local engine…");
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) setPct(Math.min(45, (e.loaded / e.total) * 45));
    };
    xhr.upload.onload = () => {
      setStage(convert ? "Converting HEVC → H.264 (this takes a while)…" : "Patching the MP4 container…");
      bar.classList.add("indet");
      let fake = 48;
      stageTimer = setInterval(() => {
        fake = Math.min(92, fake + 0.6);
        setPct(fake);
        if (convert) setStage("Encoding H.264 · " + ((performance.now() - t0) / 1000).toFixed(0) + "s elapsed…");
      }, 400);
    };
    xhr.onprogress = (e) => {
      if (e.lengthComputable && e.total) {
        bar.classList.remove("indet");
        setPct(92 + (e.loaded / e.total) * 8);
        setStage("Downloading the optimized file…");
      }
    };
    xhr.onerror = () => finishErr("Network error — is server.py still running?");
    xhr.onabort = () => finishErr("Cancelled.");
    xhr.onload = async () => {
      clearInterval(stageTimer);
      if (xhr.status !== 200) {
        let msg = "The engine refused the file.";
        try { const j = JSON.parse(await xhr.response.text()); msg = j.error || msg; } catch (e) {}
        return finishErr(msg);
      }
      try {
        const repB64 = xhr.getResponseHeader("X-Report");
        const rep = repB64 ? JSON.parse(decodeURIComponent(escape(atob(repB64.replace(/-/g, "+").replace(/_/g, "/"))))) : {};
        const blob = xhr.response;
        outUrl && URL.revokeObjectURL(outUrl);
        outUrl = URL.createObjectURL(blob);
        outName = rep.download_name || ("optimized-" + file.name.replace(/\.[^.]+$/, "") + ".mp4");
        bar.classList.remove("indet");
        setPct(100);
        setStage("Done.");
        log("<b>output</b> " + fmtBytes(blob.size) + " · " + ((performance.now() - t0) / 1000).toFixed(2) + "s");
        showResult(rep, blob);
      } catch (e) {
        finishErr("Could not read the engine report: " + e.message);
      }
    };
    xhr.send(file);

    function finishErr(msg) {
      clearInterval(stageTimer);
      bar.classList.remove("indet");
      busy = false;
      runBtn.disabled = false;
      runLabel.textContent = "Optimize Video";
      setStage("Failed");
      setPct(0);
      log("<b style='color:#E5484D'>error</b> " + esc(msg));
    }
  });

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

  /* ------------------------------------------------------------------ faq */
  document.querySelectorAll(".qa button").forEach((btn) => {
    btn.addEventListener("click", () => btn.closest(".qa").classList.toggle("open"));
  });

  loadHealth();
})();
