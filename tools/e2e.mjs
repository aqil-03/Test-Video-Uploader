// Local E2E: drive the optimizer page with CDP, inject a real File, click Run,
// then read the result panel. No external deps (Node 22+ has WebSocket).
import fs from "node:fs";

const FILE = process.argv[2];
const OUT = process.argv[3] || "shot.png";
const PORT = process.argv[4] || "9223";
const URL = process.argv[5] || "http://127.0.0.1:8787/";

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const list = await (await fetch(`http://127.0.0.1:${PORT}/json`)).json();
const page = list.find((t) => t.type === "page");
if (!page) throw new Error("no page target");
const ws = new WebSocket(page.webSocketDebuggerUrl);
await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });

let id = 0;
const pending = new Map();
const logs = [];
ws.onmessage = (ev) => {
  const m = JSON.parse(ev.data);
  if (m.id && pending.has(m.id)) {
    const { resolve, reject } = pending.get(m.id);
    pending.delete(m.id);
    m.error ? reject(new Error(JSON.stringify(m.error))) : resolve(m.result);
  } else if (m.method === "Runtime.exceptionThrown") {
    logs.push("EXC " + JSON.stringify(m.params.exceptionDetails.exception?.description || m.params.exceptionDetails.text));
  } else if (m.method === "Runtime.consoleAPICalled") {
    logs.push("CON " + m.params.type + " " + m.params.args.map((a) => a.value ?? a.description).join(" "));
  }
};
const send = (method, params = {}) => new Promise((resolve, reject) => {
  const mid = ++id;
  pending.set(mid, { resolve, reject });
  ws.send(JSON.stringify({ id: mid, method, params }));
});
const evalJs = async (expr) => {
  const r = await send("Runtime.evaluate", { expression: expr, awaitPromise: true, returnByValue: true });
  if (r.exceptionDetails) throw new Error(JSON.stringify(r.exceptionDetails));
  return r.result.value;
};
const shot = async (path) => {
  const r = await send("Page.captureScreenshot", { format: "png", captureBeyondViewport: false });
  fs.writeFileSync(path, Buffer.from(r.data, "base64"));
};

await send("Runtime.enable");
await send("Page.enable");
await send("Network.enable");
await send("Network.setCacheDisabled", { cacheDisabled: true });
await send("Emulation.setDeviceMetricsOverride", { width: 1280, height: 1000, deviceScaleFactor: 1, mobile: false });
await send("Page.navigate", { url: URL });
await sleep(1200);

const b64 = fs.readFileSync(FILE).toString("base64");
const name = FILE.split(/[\\/]/).pop();
const inject = `(() => {
  const bin = atob(${JSON.stringify(b64)});
  const u8 = new Uint8Array(bin.length);
  for (let i=0;i<bin.length;i++) u8[i]=bin.charCodeAt(i);
  const f = new File([u8], ${JSON.stringify(name)}, {type:'video/mp4'});
  const dt = new DataTransfer(); dt.items.add(f);
  const el = document.querySelector('#file');
  el.files = dt.files;
  el.dispatchEvent(new Event('change', {bubbles:true}));
  return f.size;
})()`;
console.log("inject size:", await evalJs(inject));
await sleep(1800);

const scan = await evalJs(`JSON.stringify({
  size: document.querySelector('#sSize').textContent,
  res: document.querySelector('#sRes').textContent,
  dur: document.querySelector('#sDur').textContent,
  fps: document.querySelector('#sFps').textContent,
  health: document.querySelector('#sHealth').textContent,
  sub: document.querySelector('#dropSub').textContent,
  mode: document.querySelector('#modeSelect').value,
  note: document.querySelector('#profileNote').textContent,
  signalsDisabled: document.querySelector('#cbAudio').disabled,
  runDisabled: document.querySelector('#run').disabled
})`);
console.log("scan:", scan);
await shot(OUT.replace(/\.png$/, "-scan.png"));

await evalJs(`document.querySelector('#run').click()`);
await sleep(2500);

const result = await evalJs(`JSON.stringify({
  visible: !document.querySelector('#result').hidden,
  stage: document.querySelector('#pStage').textContent,
  pct: document.querySelector('#pPct').textContent,
  kv: document.querySelector('#resKv').innerText,
  steps: document.querySelector('#resSteps').innerText,
  log: document.querySelector('#log').innerText
})`);
console.log("result:", result);
await evalJs(`document.querySelector('#result').scrollIntoView({block:'center'})`);
await sleep(400);
await shot(OUT);

console.log("console:", logs.join("\n"));
ws.close();
