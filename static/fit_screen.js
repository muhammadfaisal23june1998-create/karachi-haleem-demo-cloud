/* Karachi Haleem POS — Auto Screen Fit + Fullscreen helper
 * Note: Browsers do not allow websites to change the OS display resolution.
 * This adapts layout density/scale to ANY screen resolution so the UI fits,
 * and can open fullscreen on user click so the POS feels like a desktop app.
 */
(function () {
  "use strict";

  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

  function getManualExit() {
    try { return sessionStorage.getItem("kh_fs_manual_exit") === "1"; } catch (e) { return false; }
  }
  function setManualExit(v) {
    try { sessionStorage.setItem("kh_fs_manual_exit", v ? "1" : "0"); } catch (e) {}
  }

  // Root scale + density classes for full software pages (sidebar + .main)
  function scaleForViewport(w, h) {
    if (w <= 768) return { font: 13.5, mode: "mobile" };
    var s = Math.min(w / 1600, h / 860);
    s = clamp(s, 0.78, 1.10);
    var mode = (w < 1280 || h < 760) ? "tight" : ((w < 1480 || h < 830) ? "compact" : "normal");
    return { font: Math.round(16 * s * 100) / 100, mode: mode };
  }

  function applyRootFit(w, h) {
    if (!document.body || !document.body.classList.contains("fit-root")) return;
    w = w || window.innerWidth || document.documentElement.clientWidth || 1366;
    h = h || window.innerHeight || document.documentElement.clientHeight || 768;
    var r = scaleForViewport(w, h);
    document.documentElement.style.fontSize = r.font + "px";
    document.body.classList.toggle("compact-fit", r.mode === "compact");
    document.body.classList.toggle("tight-fit", r.mode === "tight");
    document.body.classList.toggle("icon-rail", w > 768 && w <= 960);
    document.body.setAttribute("data-fit-mode", r.mode);
  }

  // Wrap wide tables in horizontal-scroll containers on software pages so
  // no page ever overflows sideways on smaller monitors/tablets.
  function wrapTables() {
    if (!document.body || !document.body.classList.contains("fit-root")) return;
    var tables = document.querySelectorAll(".main table");
    for (var i = 0; i < tables.length; i++) {
      var t = tables[i];
      if (t.closest(".table-responsive") || t.closest("[data-no-twrap]")) continue;
      if (t.closest(".modal")) continue;
      var d = document.createElement("div");
      d.className = "table-responsive";
      t.parentNode.insertBefore(d, t);
      d.appendChild(t);
    }
  }

  // Fit standalone cards (.console / .wrap) inside viewport without clipping
  function fitBox(box, w, h, topPad, botPad) {
    if (!box) return 1;
    w = w || window.innerWidth || document.documentElement.clientWidth || 1366;
    h = h || window.innerHeight || document.documentElement.clientHeight || 768;
    topPad = topPad != null ? topPad : 18;
    botPad = botPad != null ? botPad : 18;

    box.style.zoom = "";
    box.style.transform = "";
    box.style.transformOrigin = "";

    var bw = box.offsetWidth || 1;
    var bh = box.offsetHeight || 1;
    var availW = Math.max(200, w - 16);
    var availH = Math.max(240, h - topPad - botPad);

    var phone = (w < 768);
    function applyZ(val) {
      z = Math.round(val * 1000) / 1000;
      if (z < 0.999) {
        if (window.CSS && CSS.supports && CSS.supports("zoom", "1")) {
          box.style.zoom = String(z);
        } else {
          box.style.transform = "scale(" + z + ")";
          box.style.transformOrigin = "top center";
        }
      } else {
        box.style.zoom = "";
        box.style.transform = "";
      }
    }

    var z;
    if (phone) {
      // Phones (portrait): keep text crisp & full size; fit width, allow vertical scroll
      z = clamp(Math.min(1, availW / bw), 0.65, 1);
      applyZ(z);
    } else {
      // Desktop / laptop / landscape tablet: fit whole screen inside one view.
      // Refine up to 4 passes because applying zoom can slightly change text wrapping.
      z = clamp(Math.min(1, availW / bw, availH / bh), 0.62, 1);
      applyZ(z);
      for (var pass = 0; pass < 4; pass++) {
        var r = box.getBoundingClientRect();
        if (!r.width || !r.height) break;
        var need = Math.min(1, availW / r.width, availH / r.height);
        var nz = clamp(z * need, 0.62, 1);
        if (Math.abs(nz - z) < 0.004) break;
        applyZ(nz);
      }
    }
    box.setAttribute("data-fit-zoom", String(z));
    return z;
  }

  function applyAllBoxes(w, h) {
    var boxes = document.querySelectorAll("[data-fit-box]");
    for (var i = 0; i < boxes.length; i++) {
      var b = boxes[i];
      var tp = parseFloat(b.getAttribute("data-fit-top") || "18");
      var bp = parseFloat(b.getAttribute("data-fit-bottom") || "18");
      fitBox(b, w, h, tp, bp);
    }
  }

  // Fullscreen helpers (only triggered from real user gestures)
  function isFS() {
    return !!(document.fullscreenElement || document.webkitFullscreenElement);
  }

  function enterFS() {
    if (isFS()) return Promise.resolve(true);
    var el = document.documentElement;
    var fn = el.requestFullscreen || el.webkitRequestFullscreen;
    if (!fn) return Promise.resolve(false);
    try {
      var p = fn.call(el, { navigationUI: "hide" });
      if (p && typeof p.catch === "function") {
        // Some browsers reject options object -> retry without options
        return p.then(function () { return true; }).catch(function () {
          try {
            var p2 = fn.call(el);
            if (p2 && typeof p2.catch === "function") return p2.then(function () { return true; }).catch(function () { return false; });
            return Promise.resolve(true);
          } catch (e2) { return Promise.resolve(false); }
        });
      }
      return Promise.resolve(true);
    } catch (e) {
      try {
        var p3 = fn.call(el);
        if (p3 && typeof p3.catch === "function") return p3.then(function () { return true; }).catch(function () { return false; });
        return Promise.resolve(true);
      } catch (e3) { return Promise.resolve(false); }
    }
  }

  function toggleFS() {
    if (isFS()) {
      setManualExit(true);
      var ex = document.exitFullscreen || document.webkitExitFullscreen;
      if (ex) { try { ex.call(document); } catch (e) {} }
      return Promise.resolve(false);
    }
    setManualExit(false);
    return enterFS();
  }

  function paintFSButtons() {
    var btns = document.querySelectorAll("[data-fs-toggle]");
    for (var i = 0; i < btns.length; i++) {
      btns[i].innerHTML = isFS()
        ? "&#x26F6; Exit Full Screen"
        : "&#x26F6; Full Screen";
    }
  }

  document.addEventListener("fullscreenchange", function () {
    if (!isFS()) setManualExit(true);
    else setManualExit(false);
    paintFSButtons();
    setTimeout(function () { applyRootFit(); applyAllBoxes(); }, 120);
  });

  function bind() {
    applyRootFit();
    // On phones, default software pages to full width (menu available via top-left button)
    // unless the user already explicitly chose a sidebar preference.
    try {
      if (document.body && document.body.classList.contains("fit-root") &&
          (window.innerWidth || 1366) <= 640 && localStorage.getItem("sidehide") === null) {
        document.body.classList.add("sidehide");
      }
    } catch (e) {}
    wrapTables();
    applyAllBoxes();
    paintFSButtons();

    // Buttons with data-fs-enter enter fullscreen on click (e.g. Start Demo button)
    document.addEventListener("click", function (e) {
      var t = e.target && e.target.closest ? e.target.closest("[data-fs-enter]") : null;
      if (t) { setManualExit(false); enterFS(); }
      var tg = e.target && e.target.closest ? e.target.closest("[data-fs-toggle]") : null;
      if (tg) { e.preventDefault(); e.stopPropagation(); toggleFS(); }
    }, true);

    // On pages marked data-auto-fs, enter fullscreen on first user tap/click
    if (document.body && document.body.getAttribute("data-auto-fs") === "1") {
      var handler = function (ev) {
        // Ignore clicks on the Full Screen toggle button itself (handled separately)
        if (ev.target && ev.target.closest && ev.target.closest("[data-fs-toggle]")) return;
        if (!getManualExit() && !isFS()) {
          enterFS().then(function (ok) {
            if (ok) document.removeEventListener("pointerdown", handler, true);
          });
        } else {
          document.removeEventListener("pointerdown", handler, true);
        }
      };
      document.addEventListener("pointerdown", handler, true);
    }

    var rT = null;
    function refit() { applyRootFit(); applyAllBoxes(); }
    window.addEventListener("resize", function () {
      clearTimeout(rT);
      rT = setTimeout(refit, 80);
    });
    window.addEventListener("orientationchange", function () {
      setTimeout(refit, 250);
    });
    window.addEventListener("load", function () { setTimeout(refit, 50); });
    var imgs = document.querySelectorAll("img");
    for (var i = 0; i < imgs.length; i++) {
      if (!imgs[i].complete) imgs[i].addEventListener("load", function () { applyAllBoxes(); }, { once: true });
    }
    // Fallback refit after web fonts / late layout settle
    setTimeout(refit, 600);
  }

  window.KHFit = {
    scaleForViewport: scaleForViewport,
    applyRootFit: applyRootFit,
    fitBox: fitBox,
    applyAllBoxes: applyAllBoxes,
    enterFS: enterFS,
    toggleFS: toggleFS
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bind);
  } else {
    bind();
  }
})();
