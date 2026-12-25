"use strict";
// All timing comparisons use reCamera's monotonic clock. No browser clock sync required.
const fusion = (() => {
  const alignmentStorageKey = "mic16.alignment";
  const base = {
    hfov: 108,
    yaw: 0,
    pitch: 0,
    roll: 0,
    mirror: true,
    opacity: 75,
    delay: 120,
    sourceMode: "auto",
  };
  const config = { ...base };
  let ws = null,
    retry,
    watch,
    stream,
    mediaURL,
    mode,
    stamp = 0,
    lastMove = 0,
    lastTime = -1;
  let enabled = true,
    history = [],
    signature = "",
    freeze = null;
  const raster = document.createElement("canvas");
  raster.width = 320;
  raster.height = 180;
  const ctx = raster.getContext("2d"),
    image = ctx.createImageData(320, 180);
  let lut = null,
    drawn = null;
  const deg = Math.PI / 180;
  // Same rotation convention as the Mac camera. Coordinates are normalized to width.
  function transform(cfg) {
    const { hfov, yaw, pitch, roll, mirror } = cfg;
    const [a, b, c] = [yaw, pitch, roll].map((v) => v * deg);
    const [ca, cb, cc] = [a, b, c].map(Math.cos),
      [sa, sb, sc] = [a, b, c].map(Math.sin);
    const f = 0.5 / Math.tan((hfov * deg) / 2),
      m = mirror ? -1 : 1;
    return {
      ray(u, v) {
        const x = (u - 0.5) / f,
          y = ((0.5 - v) * 9) / 16 / f;
        const p = m * (cc * x - sc * y),
          q = sc * x + cc * y;
        const r = cb - sb * q;
        const X = ca * p + sa * r,
          Z = ca * r - sa * p;
        return [
          Math.atan2(X, Z) / deg,
          Math.atan2(cb * q + sb, Math.hypot(X, Z)) / deg,
        ];
      },
      project(az, el) {
        const theta = az * deg - a,
          phi = el * deg;
        const x = Math.sin(theta) * Math.cos(phi) * m,
          y = Math.sin(phi),
          z = Math.cos(theta) * Math.cos(phi);
        const q = y * cb - z * sb,
          r = y * sb + z * cb;
        if (r <= 0) return null;
        const u = 0.5 + (f * (x * cc + q * sc)) / r,
          v = 0.5 - (f * (q * cc - x * sc) * 16) / 9 / r;
        return u >= 0 && u <= 1 && v >= 0 && v <= 1 ? [u, v] : null;
      },
    };
  }
  function buildLut() {
    const model = transform(config);
    const index = new Int16Array(320 * 180),
      dx = new Float32Array(index.length),
      dy = new Float32Array(index.length);
    for (let j = 0; j < index.length; j++) {
      const [a, b] = model.ray(
        ((j % 320) + 0.5) / 320,
        (Math.floor(j / 320) + 0.5) / 180,
      );
      if (Math.max(Math.abs(a), Math.abs(b)) > 80) {
        index[j] = -1;
        continue;
      }
      const x = 40 + a / 2,
        y = 40 + b / 2,
        i = Math.min(79, Math.floor(x)),
        k = Math.min(79, Math.floor(y));
      index[j] = k * 81 + i;
      dx[j] = x - i;
      dy[j] = y - k;
    }
    return { index, dx, dy, model };
  }
  function colorize(arr) {
    const { index, dx, dy } = lut,
      pix = image.data;
    for (let j = 0; j < index.length; j++) {
      const i = index[j],
        k = j * 4;
      if (i < 0) {
        pix[k + 3] = 0;
        continue;
      }
      const x = dx[j],
        y = dy[j];
      const t = Math.round(
        (arr[i] * (1 - x) + arr[i + 1] * x) * (1 - y) +
          (arr[i + 81] * (1 - x) + arr[i + 82] * x) * y,
      );
      const rgb = colors[t];
      pix[k] = rgb[0];
      pix[k + 1] = rgb[1];
      pix[k + 2] = rgb[2];
      pix[k + 3] = Math.max(0, t - 24) * 1.1;
    }
    ctx.putImageData(image, 0, 0);
  }
  function sample() {
    if (paused) return freeze;
    if (!stamp || performance.now() - lastMove > 450) return null;
    const v = $("video"),
      ranges = v.buffered;
    const buffered =
      mode === "main" && ranges.length
        ? Math.max(0, ranges.end(ranges.length - 1) - v.currentTime) * 1000
        : 0;
    if (buffered > 1200) return null;
    const target = stamp - buffered - config.delay;
    let match = null,
      dist = 140;
    for (const frame of history) {
      const delta = Math.abs(frame.d.center_ms - target);
      if (delta < dist) {
        match = frame;
        dist = delta;
      }
    }
    return match;
  }
  function paint() {
    const [c, w, h] = canvas("map"),
      s = sample();
    if (!s) {
      if (!paused)
        $("state").textContent = i18n.text(
          data?.state === "error" ? "error" : stamp ? "sync" : "waitingVideo",
        );
      return;
    }
    if (!s.d.peak || !s.arr.length) return;
    if (!lut) lut = buildLut();
    const p = s.d.peak,
      point = lut.model.project(p.az, p.el);
    if (!point) {
      if (!paused) $("state").textContent = i18n.text("outside");
      $("state").className = "";
      return;
    }
    if (!config.opacity) return;
    if (drawn !== s) {
      colorize(s.arr);
      drawn = s;
    }
    c.globalAlpha = config.opacity / 100;
    c.drawImage(raster, 0, 0, w, h);
    c.globalAlpha = 1;
    const x = w * point[0],
      y = h * point[1];
    c.shadowBlur = 4;
    c.shadowColor = "#0009";
    c.strokeStyle = "#fff";
    c.lineWidth = 1.8;
    c.beginPath();
    c.arc(x, y, 9, 0, Math.PI * 2);
    c.stroke();
    c.fillStyle = "#fff";
    c.beginPath();
    c.arc(x, y, 2, 0, Math.PI * 2);
    c.fill();
    c.shadowBlur = 0;
    const l = x > w - 134 ? x - 129 : x + 14,
      t = clamp(y - 23, 43, h - 49);
    c.fillStyle = "#04131ff0";
    c.beginPath();
    c.roundRect(l, t, 115, 46, 7);
    c.fill();
    c.textAlign = "center";
    c.fillStyle = "#eafffb";
    c.font = "600 14px system-ui";
    c.fillText(p.db.toFixed(1) + " dBFS", l + 57, t + 13);
    c.fillStyle = "#ffc378";
    c.font = "600 13px system-ui";
    c.fillText((p.hz / 1000).toFixed(2) + " kHz", l + 57, t + 32);
  }
  function message(msg) {
    i18n.label($("waiting"), msg);
    $("waiting").hidden = !msg;
  }
  function mark(t, label) {
    stamp = t;
    lastMove = performance.now();
    i18n.label($("resolution"), mode === "sub" ? "subResolution" : null, label);
    $("stage").classList.toggle("mainVideo", mode === "main");
    $("stage").classList.toggle("jpgVideo", mode === "sub");
    message("");
  }
  function release() {
    clearInterval(watch);
    clearTimeout(retry);
    retry = null;
    const old = ws;
    ws = null;
    old?.close();
    const v = $("video");
    v.onerror = null;
    v.pause();
    v.removeAttribute("src");
    v.load();
    if (mediaURL) URL.revokeObjectURL(mediaURL);
    stream = mediaURL = null;
    stamp = 0;
    lastTime = -1;
    $("stage").classList.remove("mainVideo", "jpgVideo");
  }
  function stop(hold = false) {
    if (hold && enabled && stamp) {
      freeze = sampleBeforePause;
      if (mode === "main" && $("video").readyState >= 2)
        $("jpeg").getContext("2d").drawImage($("video"), 0, 0, 640, 360);
    } else freeze = null;
    const keep = hold && enabled && !!stamp;
    release();
    history = [];
    drawn = null;
    if (keep) {
      $("stage").classList.add("jpgVideo");
      i18n.label($("resolution"), "paused");
    } else message("waitingVideo");
  }
  function start(forceSub = false) {
    if (!enabled || paused || !data || ws || retry) return;
    const v = $("video"),
      MS = window.ManagedMediaSource || window.MediaSource;
    mode =
      forceSub ||
      config.sourceMode === "sub" ||
      !MS?.isTypeSupported('video/mp4; codecs="hvc1.1.6.L153.B0"')
        ? "sub"
        : "main";
    message(mode === "main" ? "connectingMain" : "connectingSub");
    i18n.label($("resolution"), null, "reCamera Pro");
    const conn = (ws = new WebSocket("ws://" + location.host + "/video"));
    conn.binaryType = "arraybuffer";
    let sb = null,
      codec,
      queue = [],
      decoding = false,
      tail = 0,
      started = performance.now();
    const fail = () => {
      if (conn !== ws) return;
      const fallback = mode === "main";
      release();
      message(fallback ? "fallback" : "videoRetry");
      retry = setTimeout(
        () => {
          retry = null;
          start(true);
        },
        fallback ? 100 : 1700,
      );
    };
    conn.onclose = fail;
    conn.onerror = fail;
    conn.onopen = () => {
      if (conn === ws) {
        conn.send(mode);
      }
    };
    function append() {
      if (conn !== ws || sb?.updating) return;
      try {
        if (!sb) {
          if (!codec || stream?.readyState !== "open") return;
          sb = stream.addSourceBuffer(codec);
          sb.onerror = fail;
          sb.onupdateend = () => {
            if (conn !== ws) return;
            if (tail && sb.buffered.length) {
              stamp = tail;
              const end = sb.buffered.end(sb.buffered.length - 1),
                gap = end - v.currentTime;
              if (gap > 0.55) v.currentTime = Math.max(0, end - 0.16);
              v.playbackRate = gap > 0.3 ? 1.05 : 1;
              if (v.paused) v.play().catch(fail);
            }
            append();
          };
        }
        if (queue.length > 90) {
          fail();
          return;
        }
        if (sb.buffered.length && v.currentTime - sb.buffered.start(0) > 10) {
          sb.remove(0, v.currentTime - 4);
          return;
        }
        if (queue.length) {
          const part = queue.shift();
          tail = part.t;
          sb.appendBuffer(part.bytes);
        }
      } catch {
        fail();
      }
    }
    if (mode === "main") {
      try {
        stream = new MS();
        stream.addEventListener("sourceopen", append);
        v.muted = true;
        v.disableRemotePlayback = true;
        v.onerror = fail;
        mediaURL = URL.createObjectURL(stream);
        v.src = mediaURL;
      } catch {
        fail();
        return;
      }
    }
    conn.onmessage = async (e) => {
      if (conn !== ws) return;
      if (typeof e.data === "string") {
        const msg = JSON.parse(e.data);
        if (msg.type === "mse") {
          codec = msg.value;
          append();
        }
        return;
      }
      const t = new DataView(e.data).getFloat64(0),
        bytes = new Uint8Array(e.data, 8);
      if (mode === "main") {
        queue.push({ t, bytes });
        append();
        return;
      }
      if (decoding) return;
      decoding = true;
      try {
        const pic = await createImageBitmap(
          new Blob([bytes], { type: "image/jpeg" }),
        );
        if (conn === ws) {
          $("jpeg").getContext("2d").drawImage(pic, 0, 0, 640, 360);
          mark(t);
        }
        pic.close();
      } catch {
        fail();
      } finally {
        decoding = false;
      }
    };
    // Allow for the server's 12 s keyframe wait plus browser decoding.
    const startupMs = mode === "main" ? 14000 : 7200;
    watch = setInterval(() => {
      if (ws !== conn) return;
      if (
        mode === "main" &&
        stamp &&
        v.readyState >= 2 &&
        v.currentTime !== lastTime
      ) {
        lastTime = v.currentTime;
        mark(stamp, v.videoWidth + " × " + v.videoHeight);
      }
      if (stamp && performance.now() - lastMove > 500 && lastMove >= started) {
        message("videoLag");
        map();
      }
      if (
        performance.now() - Math.max(lastMove, started) >
        (lastMove >= started ? 2400 : startupMs)
      )
        fail();
    }, 80);
  }
  let sampleBeforePause = null;
  function feed(d, arr) {
    freeze = null;
    const sig = JSON.stringify(d.settings);
    if (sig !== signature || d.state === "error") {
      history = [];
      signature = sig;
    }
    if (d.settings) history.push({ d, arr });
    if (history.length > 34) history.shift();
    start();
  }
  function beforePause() {
    sampleBeforePause = sample();
  }
  function zoom(on) {
    $("stage").classList.toggle("large", on);
    document.body.classList.toggle("zoom", on);
    render();
  }
  function view(value) {
    enabled = value;
    $("field").classList.toggle("fusion", value);
    $("camera").setAttribute("aria-pressed", String(value));
    $("acoustic").setAttribute("aria-pressed", String(!value));
    if (!enabled) {
      release();
      zoom(false);
    } else start();
    render();
  }
  function init() {
    let saved = {};
    try {
      saved =
        JSON.parse(localStorage.getItem(alignmentStorageKey) || "{}") || {};
    } catch {}
    function setControls(values) {
      for (const [id, v] of Object.entries(base)) {
        const el = $(id),
          n = values[id] ?? v;
        if (id === "mirror") el.checked = typeof n === "boolean" ? n : v;
        else if (id === "sourceMode") el.value = n === "sub" ? n : "auto";
        else el.value = Number.isFinite(n) ? clamp(n, +el.min, +el.max) : v;
        config[id] =
          id === "mirror"
            ? el.checked
            : id === "sourceMode"
              ? el.value
              : +el.value;
      }
      $("alpha").textContent = config.opacity + "%";
      $("opacity").style.setProperty("--alpha", config.opacity + "%");
    }
    setControls(saved);
    for (const id of Object.keys(base)) {
      const el = $(id);
      el[id === "opacity" ? "oninput" : "onchange"] = () => {
        const val =
          id === "mirror"
            ? el.checked
            : id === "sourceMode"
              ? el.value
              : el.valueAsNumber;
        setControls({ ...config, [id]: val });
        localStorage.setItem(alignmentStorageKey, JSON.stringify(config));
        lut = drawn = null;
        if (id === "sourceMode") {
          release();
          start();
        }
        render();
      };
    }
    $("resetView").onclick = () => {
      setControls(base);
      localStorage.removeItem(alignmentStorageKey);
      lut = drawn = null;
      release();
      start();
      render();
    };
    $("tune").onclick = () => {
      $("cal").hidden = !$("cal").hidden;
      $("tune").setAttribute("aria-expanded", String(!$("cal").hidden));
      render();
    };
    $("camera").onclick = () => view(true);
    $("acoustic").onclick = () => view(false);
    $("expand").onclick = () => zoom(!$("stage").classList.contains("large"));
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") zoom(false);
    });
    new ResizeObserver(() => map()).observe($("stage"));
  }
  return {
    init,
    stop,
    beforePause,
    paint,
    sample,
    feed,
    transform,
    get enabled() {
      return enabled;
    },
  };
})();
