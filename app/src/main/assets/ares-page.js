/* ARES POS for Android: what the app adds to every page of the POS, whichever computer it comes from (ES5, Chromium 52+).
   1. The camera on a plain http address. Browsers only give a page the camera on https or on the device itself, so a
      register or customer display that opens the main computer's address gets none. There the app's own camera
      (PageCamera.kt) stands in for navigator.mediaDevices.getUserMedia; the POS page notices no difference and the
      address stays the same (another address would lose the screen's station and display pairing).
      On the main tablet itself (127.0.0.1) the browser's own camera is used.
   2. The camera permission is asked while staff set the store up, not in front of the first guest who signs.
   3. Files made in the page (the dispute PDF, exports) are saved under the name the POS gave them. */
(function () {
  "use strict";
  var W = window, A = W.AresAndroid;
  if (!A || W.__aresPage) return;
  W.__aresPage = true;

  /* ---------------------------------------------------------------- 1. the camera */
  function err(name) { try { return new DOMException("", name); } catch (e) { var x = new Error(name); x.name = name; return x; } }

  function facing(video) {
    var f = video && video.facingMode;
    if (f && typeof f === "object" && !Array.isArray(f)) f = f.exact || f.ideal;
    if (Array.isArray(f)) f = f[0];
    return f === "environment" ? "environment" : "user";
  }

  function appCamera(want) {
    return new Promise(function (resolve, reject) {
      if (!want || !want.video) return reject(err("NotSupportedError"));
      var id = A.camOpen(facing(want.video)), seq = 0, stream = null, over = false, began = Date.now();
      var cv = document.createElement("canvas"), cx = cv.getContext("2d"), img = new Image(), turn = 0;
      function end() { if (over) return; over = true; A.camClose(id); W.removeEventListener("pagehide", end); }
      function fail(name) {
        end();
        if (!stream) return reject(err(name));
        stream.getTracks().forEach(function (t) { t.stop(); });     // lost half-way (unplugged, taken by another app)
      }
      function next(ms) { if (!over) setTimeout(look, ms); }
      function look() {
        if (over) return;
        var r = String(A.camFrame(id, seq) || "");
        if (!r) return !stream && Date.now() - began > 60000 ? fail("AbortError") : next(60);
        if (r.charAt(0) === "E") return fail(r.slice(2));
        var p = r.split(":");                                        // number : quarter turns in degrees : base64 JPEG
        seq = +p[0]; turn = +p[1];
        img.src = "data:image/jpeg;base64," + p[2];
      }
      img.onerror = function () { next(200); };
      img.onload = function () {
        if (over) return;
        var side = turn % 180 !== 0, w = side ? img.height : img.width, h = side ? img.width : img.height;
        if (cv.width !== w || cv.height !== h) { cv.width = w; cv.height = h; }
        cx.setTransform(1, 0, 0, 1, 0, 0);
        cx.translate(w / 2, h / 2); cx.rotate(turn * Math.PI / 180);
        cx.drawImage(img, -img.width / 2, -img.height / 2);
        if (!stream) {
          stream = cv.captureStream();
          stream.getTracks().forEach(function (t) {
            var stop = t.stop;
            t.stop = function () { end(); return stop.call(t); };
          });
          resolve(stream);
        }
        next(120);
      };
      W.addEventListener("pagehide", end);
      look();
    });
  }

  if (!W.isSecureContext && HTMLCanvasElement.prototype.captureStream) {
    var md = navigator.mediaDevices;
    if (md) { try { Object.defineProperty(md, "getUserMedia", { configurable: true, value: appCamera }); } catch (e) { md = null; } }
    if (!md) Object.defineProperty(navigator, "mediaDevices", { configurable: true, value: { getUserMedia: appCamera } });
  }

  /* ---------------------------------------------------------------- 3. files made in the page */
  var click = HTMLAnchorElement.prototype.click;
  HTMLAnchorElement.prototype.click = function () {
    if (!this.hasAttribute("download") || !/^blob:/.test(this.href)) return click.call(this);
    W.aresSaveUrl(this.href, this.download || "download", "");
  };
  function b64(blob) {
    return new Promise(function (res, rej) {
      var fr = new FileReader();
      fr.onload = function () { var s = String(fr.result); res(s.slice(s.indexOf(",") + 1)); };
      fr.onerror = function () { rej(fr.error); };
      fr.readAsDataURL(blob);
    });
  }
  /* Small files go to the app as one piece; big ones (backups) in 512 KB pieces, so the app never holds a whole backup
     in memory (a 32-bit tablet can't). Fetched in the page, which keeps the log-in. */
  W.aresSaveUrl = function (url, name, mime) {
    fetch(url, { credentials: "include" }).then(function (r) { return r.blob(); }).then(function (b) {
      mime = mime || b.type || "";
      if (b.size <= 4194304) return b64(b).then(function (s) { A.save("base64," + s, name, mime); });
      if (!A.begin(name, mime)) throw new Error("could not start the download");
      var i = 0, C = 524288;
      function step() {
        if (i >= b.size) { A.end(); return; }
        var part = b.slice(i, Math.min(i + C, b.size)); i += C;
        return b64(part).then(function (s) { A.append(s); }).then(step);
      }
      return Promise.resolve().then(step).catch(function (e) { A.abort(String(e)); throw e; });
    }).catch(function (e) { A.saveFailed(String(e)); });
  };

  /* ---------------------------------------------------------------- 2. the permission, ahead of time */
  if (W.top === W && !/kds|kiosk|owner/.test(location.pathname)) (function ask() {
    fetch("/api/settings").then(function (r) { return r.json(); }).then(function (s) {
      if (s && s.evidence_on === "1") A.camAsk(); else setTimeout(ask, 60000);
    }).catch(function () { setTimeout(ask, 60000); });
  })();
})();
