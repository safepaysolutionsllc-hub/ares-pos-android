#!/usr/bin/env node
/* Strip club mode's signing screen, in real browsers, against the real server (node 22+, no packages).

     python3.11 tools/import_release.py ... --dev                       (the pages and server under test)
     node tools/browser/signing_check.js /path/to/chrome [case ...] [--shots DIR]

   any Chromium from 57 up works: https://commondatastorage.googleapis.com/chromium-browser-snapshots/Linux_x64/<n>/
   (454471 = 58, 508578 = 63); these want HEADLESS=--headless.
   WIN=/path/to/AresPOS runs the Windows program as the main computer instead (its pages need Chromium 80+). Cases:
     app       a register on the main tablet's plain http address, the app's camera (assets/ares-page.js + a stand-in
               for PageCamera.kt that hands out test pictures, sideways like a portrait tablet's front camera)
     none      the same on a tablet without a camera            denied   ... where the camera was refused
     browser   the main tablet itself (127.0.0.1), the browser's own camera (a fake one; Chromium 60+)
   Each case: log in, turn strip club mode on, pay by card, sign with real mouse events, then look at the photo the
   server kept, make a dispute file and save it. The small proxy in here does what MainActivity.signingPage does. */
"use strict";
const { spawn } = require("child_process");
const http = require("http"), fs = require("fs"), os = require("os"), path = require("path");
const ROOT = path.join(__dirname, "..", "..");
const args = process.argv.slice(2), si = args.indexOf("--shots");
const SHOTS = si >= 0 ? args.splice(si, 2)[1] : "";
const CHROME = args.shift(), CASES = args.length ? args : ["app", "none", "denied", "browser"];
const PAGE_JS = fs.readFileSync(path.join(ROOT, "app/src/main/assets/ares-page.js"), "utf8");
const LAN = Object.values(os.networkInterfaces()).flat().find((x) => x.family === "IPv4" && !x.internal).address;
const BASE = 20000 + process.pid % 400 * 50;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const kids = [];
process.on("exit", () => kids.forEach((k) => { try { process.kill(-k.pid, "SIGKILL"); } catch (e) { /* gone */ } }));

/* window.AresAndroid as the app gives it. The pictures: red above, blue below when upright; sent a quarter turn off. */
function standIn(kind) {
  const A = window.top === window ? (window.__app = { id: 0, open: false, asked: 0, saved: [], failed: [] }) : window.top.__app;
  const shot = (n) => {
    const c = document.createElement("canvas"); c.width = 640; c.height = 360;
    const x = c.getContext("2d");
    x.fillStyle = "#d00000"; x.fillRect(0, 0, 320, 360); x.fillStyle = "#0000d0"; x.fillRect(320, 0, 320, 360);
    x.fillStyle = "#fff"; x.fillRect(20 + n % 40, 20, 40, 40);
    return c.toDataURL("image/jpeg", 0.8).split(",")[1];
  };
  let n = 0;
  window.AresAndroid = {
    camOpen: (f) => { A.open = true; A.facing = f; return ++A.id; },
    camFrame: (id) => id !== A.id ? "E:AbortError" : kind === "none" ? "E:NotFoundError" : kind === "denied" ? "E:NotAllowedError"
      : ++n % 3 ? "" : `${n}:90:${shot(n)}`,
    camClose: (id) => { if (id === A.id) A.open = false; },
    camAsk: () => { A.asked++; }, hasCamera: () => kind !== "none",
    save: (data, name, mime) => { A.saved.push({ name, mime, head: atob(data.slice(7, 19)) }); }, saveFailed: (m) => { A.failed.push(m); },
    begin: () => false, print: () => {}, printHtml: () => {},
  };
}

function proxy(port, to, kind) {
  return new Promise((ok) => {
    const srv = http.createServer((req, res) => {
      const up = http.request({ host: "127.0.0.1", port: to, path: req.url, method: req.method, headers: { ...req.headers, "accept-encoding": "identity" } }, (r) => {
        if (!/text\/html/.test(r.headers["content-type"] || "")) { res.writeHead(r.statusCode, r.headers); return r.pipe(res); }
        let b = ""; r.setEncoding("utf8"); r.on("data", (d) => b += d); r.on("end", () => {
          const signing = /^\/display(\.html)?(\?|$)/.test(req.url), local = /^(127\.|localhost)/.test(req.headers.host);
          const put = `<script>(${standIn})(${JSON.stringify(kind)})</script>`
            + (signing && !local ? `<script>${PAGE_JS}</script>` : "")
            + (signing ? "" : `<script>addEventListener("load",function(){${PAGE_JS}});</script>`);        // onPageFinished
          const h = { ...r.headers }; delete h["content-length"];
          res.writeHead(r.statusCode, h); res.end(b.replace("<head>", () => "<head>" + put));
        });
      });
      up.on("error", () => { res.writeHead(502); res.end(); });
      req.pipe(up);
    }).listen(port, "0.0.0.0", () => ok(srv));
  });
}

async function devtools(port) {
  for (let i = 0; i < 100; i++) {
    try {
      const t = (await (await fetch(`http://127.0.0.1:${port}/json/list`)).json()).find((x) => x.type === "page" && x.webSocketDebuggerUrl);
      if (t) {
        const ws = new WebSocket(t.webSocketDebuggerUrl), wait = new Map(), logs = [];
        await new Promise((r, j) => { ws.onopen = r; ws.onerror = j; });
        let id = 0;
        ws.onmessage = (e) => {
          const m = JSON.parse(e.data);
          if (m.id) { const w = wait.get(m.id); wait.delete(m.id); return m.error ? w[1](new Error(m.error.message)) : w[0](m.result); }
          if (m.method === "Runtime.exceptionThrown") { const d = m.params.exceptionDetails; logs.push((d.exception && d.exception.description) || d.text); }
        };
        const send = (method, params = {}) => new Promise((r, j) => { wait.set(++id, [r, j]); ws.send(JSON.stringify({ id, method, params })); });
        await send("Runtime.enable"); await send("Page.enable");
        // results come through window.__r: Chromium 52 can't wait for a promise in Runtime.evaluate
        const run = async (code) => {
          const r = await send("Runtime.evaluate", { returnByValue: true, expression: code });
          if (r.exceptionDetails || r.wasThrown) throw new Error("page: " + JSON.stringify(r.result.description || r.exceptionDetails));
          return r.result.value;
        };
        const later = async (promise) => {
          await run(`window.__r=null;(${promise}).then(function(v){window.__r={v:v===undefined?null:v};},function(e){window.__r={e:String(e&&e.message||e)};});0`);
          const r = await until(() => run("window.__r"), "an answer to " + promise.slice(0, 80));
          if (r.e) throw new Error(r.e);
          return r.v;
        };
        const until = async (f, what, ms = 15000) => {
          const end = Date.now() + ms;
          for (;;) { const v = await f(); if (v) return v; if (Date.now() > end) throw new Error("waited too long for " + what + " " + logs.join(" | ")); await sleep(150); }
        };
        return { send, run, later, until, logs, close: () => ws.close() };
      }
    } catch (e) { /* not up yet */ }
    await sleep(150);
  }
  throw new Error("the browser didn't start");
}

async function check(kind, i) {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), "ares-sign-")), port = BASE + i * 10, front = port + 1, dev = port + 2;
  const own = kind === "browser", url = `http://${own ? "127.0.0.1" : LAN}:${front}/`;
  const log = fs.openSync(path.join(home, "server.log"), "w");
  kids.push(spawn("python3.11", [path.join(ROOT, "tools/stress/role.py"), "--mode", process.env.WIN ? "winmain" : "main", "--home", home, "--port", String(port),
    "--release", process.env.WIN || path.join(ROOT, "build/release/python")], { detached: true, stdio: ["ignore", log, log] }));
  const p = await proxy(front, port, kind);
  kids.push(spawn(CHROME, ["--no-sandbox", "--no-first-run", "--disable-gpu", "--no-proxy-server", `--remote-debugging-port=${dev}`, `--user-data-dir=${home}/chrome`,
    "--window-size=1280,860", "--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream", ...(process.env.DISPLAY ? [] : [process.env.HEADLESS || "--headless=new"]), "about:blank"],
  { detached: true, stdio: "ignore" }));
  const b = await devtools(dev), done = [];
  const ok = (cond, what) => { if (!cond) throw new Error("NOT: " + what); done.push(what); };
  const shot = async (name) => { if (SHOTS) fs.writeFileSync(path.join(SHOTS, `${kind}-${name}.png`), Buffer.from((await b.send("Page.captureScreenshot")).data, "base64")); };
  const F = `document.querySelector(".guest-screen iframe").contentWindow`;
  try {
    await b.until(() => fetch(url + "api/settings").then((r) => r.ok, () => false), "the server", 30000);
    await b.send("Page.navigate", { url });
    await b.until(() => b.run(`document.readyState==="complete"&&!!document.querySelector("#login-keypad button")`).catch(() => 0), "the log-in screen");
    const major = +/Chrome\/(\d+)/.exec(await b.run("navigator.userAgent"))[1];
    await b.run(`"1234".split("").forEach(pinKey);pinKey("OK");0`);
    await b.until(() => b.run(`!!(S.token&&S.staff)`), "the log-in");
    await b.later(`api("PUT","/api/settings",{payments_need_drawer:"0"}).then(function(){return api("POST","/api/club/mode",{on:true});}).then(function(s){S.settings=s;clubNav();})`);
    ok(await b.run(`!document.querySelector("#nav-club").classList.contains("hidden")&&!document.querySelector("#nav-more")`), "Club tab shows, no More button");
    await b.run(`showView("club");0`);
    await b.until(() => b.run(`!!document.querySelector("#club-tv")`), "the stages board"); await shot("club");
    const paid = `(function(){var it=null;S.menu.forEach(function(c){c.items.forEach(function(x){if(!it&&x.price_cents>500&&!(x.groups||[]).length&&!(x.modifier_groups||[]).length)it=x;});});
      return api("POST","/api/orders",{order_type:"bar",customer_name:"Test guest"}).then(function(o){return api("POST","/api/orders/"+o.id+"/items",{item_id:it.id,seat:1});})
      .then(function(o){return api("POST","/api/orders/"+o.id+"/pay",{method:"card",amount_cents:o.totals.balance});}).then(function(o){S.order=o;showPaid(o);return {id:o.id,pid:o.payments[0].id};});})()`;
    const pay = await b.later(paid);
    await b.until(() => b.run(`!!document.querySelector(".guest-screen iframe")&&!!${F}.document.querySelector("#sig, #ask-body button")`), "the signing screen");
    ok(await b.run(`document.querySelector("#gs-skip").textContent==="Manager"`), "no Skip button");
    if (!(await b.run(`!!${F}.document.querySelector("#sig")`))) {
      await shot("tip");
      await b.run(`[].slice.call(${F}.document.querySelectorAll("#ask-body button")).filter(function(x){return /no tip/i.test(x.textContent);})[0].click();0`);
    }
    await b.until(() => b.run(`!!${F}.document.querySelector("#sig")`), "the signature box");
    const camera = kind === "app" || own;
    if (camera) await b.until(() => b.run(`(function(){var v=${F}.document.querySelector("#cam-box video");return !!v&&v.videoWidth>0&&v.currentTime>0.3;})()`), "the camera picture");
    else await b.until(() => b.run(`${F}.document.querySelector("#cam-box").classList.contains("off")`), "the camera to be given up");
    const r = await b.run(`(function(){var f=document.querySelector(".guest-screen iframe").getBoundingClientRect(),s=${F}.document.querySelector("#sig").getBoundingClientRect();return {x:f.left+s.left,y:f.top+s.top,w:s.width,h:s.height};})()`);
    const mouse = (type, x, y) => b.send("Input.dispatchMouseEvent", { type, x: Math.round(x), y: Math.round(y), button: "left", clickCount: 1, ...(major > 60 ? { buttons: 1 } : {}) });
    await mouse("mousePressed", r.x + r.w * .2, r.y + r.h * .5);
    for (let n = 1; n <= 12; n++) await mouse("mouseMoved", r.x + r.w * (.2 + n * .05), r.y + r.h * (n % 2 ? .3 : .7));
    await mouse("mouseReleased", r.x + r.w * .8, r.y + r.h * .7);
    await sleep(500); await shot("signing");
    if (kind === "app") ok(await b.run("__app.open&&__app.facing==='user'"), "front camera on while signing");
    await b.run(`${F}.document.querySelector("#sg-done").click();0`);
    await b.until(() => b.run(`!document.querySelector(".guest-screen")&&!!document.querySelector(".paid-modal .proof")`), "the paid screen", 25000);
    await shot("paid");
    const says = await b.run(`document.querySelector(".paid-modal .proof").textContent`);
    ok(camera ? /Signature and photo saved/.test(says) : kind === "none" ? /NO PHOTO.*has no camera/.test(says) : /NO PHOTO.*isn't allowed/.test(says), "paid screen says: " + says);
    if (kind === "app") ok(await b.run("!__app.open"), "camera off afterwards");
    // the dispute file, saved under its own name
    const d = await b.later(`api("POST","/api/disputes",{payment_id:${pay.pid},reason:"fraud",amount_cents:1000,respond_by:"",case_ref:"",note:""})`);
    await b.run(`closeModal();CLUB.tab="disputes";showView("club");0`); await b.until(() => b.run(`!!document.querySelector("#dp-new")`), "the disputes list");
    await b.run(`clubDispute(${d.id});0`); await b.until(() => b.run(`!!document.querySelector("#dd-pdf")`), "the dispute");
    if (camera) await b.until(() => b.run(`(function(){var i=document.querySelector(".dd-photos img");return !!i&&i.naturalWidth>0;})()`), "the photo in the dispute");
    await shot("dispute");
    await b.run(`document.querySelector("#dd-pdf").click();0`);
    const s = await b.until(() => b.run("__app.saved[0]||(__app.failed[0]&&{name:'failed '+__app.failed[0],head:''})"), "the PDF");
    ok(/\.pdf$/.test(s.name) && /^%PDF/.test(s.head), "dispute file saved as " + s.name);
    // the photo the main computer kept: upright, not mirrored
    const files = fs.existsSync(home + "/data/evidence") ? fs.readdirSync(home + "/data/evidence", { recursive: true }).filter((x) => /\.jpg$/.test(x)) : [];
    ok(camera ? files.length === 2 : files.length === 0, files.length + " photo files kept");
    if (kind === "app") {
      const jpg = fs.readFileSync(path.join(home, "data/evidence", files[0])).toString("base64");
      const px = await b.later(`new Promise(function(res){var i=new Image();i.onload=function(){var c=document.createElement("canvas");c.width=i.width;c.height=i.height;var x=c.getContext("2d");x.drawImage(i,0,0);
        res([i.width,i.height].concat([].slice.call(x.getImageData(180,160,1,1).data,0,3),[].slice.call(x.getImageData(180,600,1,1).data,0,3)));};i.src="data:image/jpeg;base64,${jpg}";})`);
      ok(px[0] === 360 && px[1] === 640 && px[2] > 150 && px[4] < 80 && px[5] < 80 && px[7] > 150, `photo upright (${px.join(",")})`);
    }
    // kitchen screen: its polling uses the same fills (Promise.finally, giving up on a hung call)
    await b.send("Page.navigate", { url: url + "kds.html" }); await sleep(800);
    await b.run(`localStorage.setItem("kds_token","");0`);
    const kds = await b.later(`api("POST","/api/login",{pin:"1234"}).then(function(r){K.token=r.token;return api("GET","/api/kds");}).then(function(r){return typeof r;})`);
    ok(kds === "object", "kitchen screen gets its tickets");
    console.log(`PASS  Chromium ${major}  ${kind}\n      ` + done.join("\n      ") + (b.logs.length ? "\n      page errors: " + b.logs.join(" | ") : ""));
    return true;
  } catch (e) {
    await shot("failed").catch(() => {});
    console.log(`FAIL  ${kind}: ${e.message}\n      passed before that: ${done.join("; ")}\n      page errors: ${b.logs.join(" | ")}\n      server log: ${home}/server.log`);
    return false;
  } finally { b.close(); p.close(); p.closeAllConnections(); }
}
Promise.all(CASES.map(check)).then((r) => process.exit(r.every(Boolean) ? 0 : 1), (e) => { console.error(e); process.exit(1); });
