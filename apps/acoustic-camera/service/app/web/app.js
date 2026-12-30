"use strict";
const $ = (id) => document.getElementById(id);
const minHz = Number($("low").min),
  maxHz = Number($("high").max),
  stepHz = Number($("low").step),
  spanHz = maxHz - minHz;
const defaults = {
  low: 4000,
  high: 12000,
  threshold: -100,
  gate: 5,
  denoise: false,
};
const palette = [
  "081525",
  "174683",
  "008cb1",
  "26c99e",
  "e1e862",
  "ff8f36",
  "fc474a",
].map((hex) => hex.match(/../g).map((x) => parseInt(x, 16)));
const colors = Array.from({ length: 256 }, (_, j) => {
  const p = (j / 255) * 6,
    i = Math.min(5, Math.floor(p));
  return palette[i].map((v, k) =>
    Math.round(v + (palette[i + 1][k] - v) * (p - i)),
  );
});
let data = null,
  heat = null,
  socket,
  timer,
  stale,
  paused = false,
  editing = false,
  pending = {};
const decoder = new TextDecoder();
const layer = document.createElement("canvas");
layer.width = layer.height = 81;
const lctx = layer.getContext("2d"),
  pixels = lctx.createImageData(81, 81);
const clamp = (x, a, b) => Math.max(a, Math.min(b, x));
const sign = (x) => (x > 0 ? "+" : "") + x.toFixed(1);
function canvas(id) {
  const c = $(id),
    w = c.clientWidth,
    h = c.clientHeight,
    r = Math.min(devicePixelRatio || 1, 2);
  if (c.width !== Math.round(w * r) || c.height !== Math.round(h * r)) {
    c.width = Math.round(w * r);
    c.height = Math.round(h * r);
  }
  const ctx = c.getContext("2d");
  ctx.setTransform(r, 0, 0, r, 0, 0);
  ctx.clearRect(0, 0, w, h);
  ctx.font = "11px system-ui";
  ctx.textBaseline = "middle";
  return [ctx, w, h];
}
function line(ctx, x, y, u, v, color, width = 1) {
  ctx.strokeStyle = color;
  ctx.lineWidth = width;
  ctx.beginPath();
  ctx.moveTo(x, y);
  ctx.lineTo(u, v);
  ctx.stroke();
}
function map() {
  if (fusion.enabled) {
    fusion.paint();
    return;
  }
  const [c, w, h] = canvas("map"),
    x = 36,
    y = 12,
    a = w - 52,
    b = h - 38;
  if (a < 1 || b < 1) return;
  const px = (v) => x + (a * (80 + v)) / 160,
    py = (v) => y + (b * (80 - v)) / 160;
  c.fillStyle = "#081523";
  c.fillRect(x, y, a, b);
  if (heat?.length) {
    for (let i = 0; i < 6561; i++) {
      const j = (80 - Math.floor(i / 81)) * 81 + (i % 81);
      const rgb = colors[heat[j]];
      pixels.data[i * 4] = rgb[0];
      pixels.data[i * 4 + 1] = rgb[1];
      pixels.data[i * 4 + 2] = rgb[2];
      pixels.data[i * 4 + 3] = 255;
    }
    lctx.putImageData(pixels, 0, 0);
    c.imageSmoothingEnabled = true;
    c.drawImage(layer, 0.5, 0.5, 80, 80, x, y, a, b);
  }
  for (let v = -80; v <= 80; v += 20) {
    const col = v ? "#afcfea25" : "#bce2ff63";
    line(c, px(v), y, px(v), y + b, col);
    line(c, x, py(v), x + a, py(v), col);
    if (w < 450 && v % 40) continue;
    c.fillStyle = "#92a7bb";
    c.textAlign = "center";
    c.fillText(v + "°", px(v), y + b + 14);
    c.textAlign = "right";
    c.fillText(v + "°", x - 6, py(v));
  }
  c.strokeStyle = "#53768f77";
  c.strokeRect(x, y, a, b);
  c.fillStyle = "#b0c4d8";
  c.textAlign = "left";
  c.fillText(i18n.text("elevation") + " ↑", x + 9, y + 15);
  c.textAlign = "right";
  c.fillText(i18n.text("azimuth") + " →", x + a - 9, y + b - 14);
  const peak = data?.peak;
  if (peak) {
    const X = px(peak.az),
      Y = py(peak.el);
    c.strokeStyle = "white";
    c.lineWidth = 1.8;
    c.beginPath();
    c.arc(X, Y, 9, 0, Math.PI * 2);
    c.stroke();
    c.fillStyle = "#fff";
    c.beginPath();
    c.arc(X, Y, 2, 0, Math.PI * 2);
    c.fill();
    const left = X + 134 > x + a ? X - 131 : X + 16,
      top = clamp(Y - 23, y + 4, y + b - 50);
    c.fillStyle = "#06101ae8";
    c.beginPath();
    c.roundRect(left, top, 115, 46, 7);
    c.fill();
    c.textAlign = "center";
    c.font = "600 14px system-ui";
    c.fillStyle = "#e3fff9";
    c.fillText(peak.db.toFixed(1) + " dBFS", left + 57, top + 13);
    c.fillStyle = "#ffbf69";
    c.font = "600 13px system-ui";
    c.fillText((peak.hz / 1000).toFixed(2) + " kHz", left + 57, top + 32);
  } else {
    const X = px(0),
      Y = py(0);
    c.strokeStyle = "#63829c88";
    for (let r of [8, 18]) {
      c.beginPath();
      c.arc(X, Y, r, 0, 2 * Math.PI);
      c.stroke();
    }
    c.textAlign = "center";
    c.fillStyle = "#91aec5";
    c.font = "12px system-ui";
    c.fillText($("state").textContent, X, Y + 38);
  }
}
function spectrum(frame = data) {
  const [c, w, h] = canvas("spectrum"),
    x = 43,
    y = 12,
    a = w - 65,
    b = h - 42;
  if (a <= 0 || b <= 0) return;
  const px = (f) => x + (a * f) / maxHz,
    py = (v) => y + b * clamp((-v - 30) / 120, 0, 1);
  const l = px(+$("low").value),
    r = px(+$("high").value);
  c.fillStyle = "#15383e";
  c.fillRect(l, y, r - l, b);
  for (let d = -30; d >= -150; d -= 30) {
    line(c, x, py(d), x + a, py(d), "#98b3cf29");
    c.textAlign = "right";
    c.fillStyle = "#91a6bc";
    c.fillText(d, x - 7, py(d));
  }
  for (let f = 0; f <= maxHz; f += maxHz / 5) {
    const u = px(f);
    line(c, u, y, u, y + b, "#98b3cf22");
    c.textAlign = "center";
    c.fillText(f === maxHz ? maxHz / 1000 + " kHz" : f / 1000, u, y + b + 15);
  }
  if (frame?.spectrum) {
    const g = c.createLinearGradient(0, y, 0, y + b);
    g.addColorStop(0, "#54ebdba0");
    g.addColorStop(1, "#2ad2bd03");
    c.beginPath();
    frame.spectrum.forEach((v, i) => c.lineTo(px(i * 50), py(v)));
    c.strokeStyle = "#62e7ce";
    c.lineWidth = 1.15;
    c.stroke();
    c.lineTo(x + a, y + b);
    c.lineTo(x, y + b);
    c.closePath();
    c.fillStyle = g;
    c.fill();
    if (frame.peak) {
      const z = px(frame.peak.hz);
      line(c, z, y, z, y + b, "#ffbf69", 1.4);
    }
  }
  for (const u of [l, r]) line(c, u, y, u, y + b, "#69edd58c");
}
function settings() {
  const s = {};
  for (const id of Object.keys(defaults))
    s[id] = id === "denoise" ? $(id).checked : +$(id).value;
  return s;
}
function controls(s) {
  for (const [id, v] of Object.entries(s)) {
    if (id === "denoise") $(id).checked = v;
    else $(id).value = v;
  }
  const { low, high, threshold, gate } = settings();
  $("band").textContent =
    (low / 1000).toFixed(1) + " – " + (high / 1000).toFixed(1) + " kHz";
  $("thresholdV").textContent = threshold + " dBFS";
  $("gateV").textContent = gate + " dB";
  const scale = (v) => (100 * (v - minHz)) / spanHz;
  $("track").style.left = scale(low) + "%";
  $("track").style.width = scale(high) - scale(low) + "%";
  $("threshold").parentNode.style.setProperty(
    "--percent",
    (100 * (threshold + 120)) / 120 + "%",
  );
  $("gate").parentNode.style.setProperty("--percent", 5 * gate + "%");
  for (const el of document.querySelectorAll("[data-band]"))
    el.classList.toggle("selected", el.dataset.band === low + "," + high);
  if (editing) spectrum();
}
function apply(patch) {
  if (socket?.readyState !== 1) return;
  Object.assign(pending, patch);
  controls(patch);
  socket.send(JSON.stringify(patch));
}
for (const el of document.querySelectorAll("#tools input[type=range]")) {
  el.oninput = () => {
    editing = true;
    if (el.id === "low") el.value = Math.min(+el.value, +$("high").value - 500);
    if (el.id === "high") el.value = Math.max(+el.value, +$("low").value + 500);
    controls({});
  };
  el.onchange = () => {
    editing = false;
    apply({ [el.id]: +el.value });
  };
  el.onblur = el.onpointercancel = () => {
    editing = false;
  };
}
for (const el of document.querySelectorAll("[data-band]"))
  el.onclick = () => {
    const [low, high] = el.dataset.band.split(",").map(Number);
    apply({ low, high });
  };
$("denoise").onchange = () => apply({ denoise: $("denoise").checked });
$("reset").onclick = () => apply(defaults);
function notice(name = "") {
  $("notice").hidden = !name;
  i18n.label($("notice"), name);
}
function pauseLabel() {
  const label = i18n.text(paused ? "resume" : "pause");
  $("pause").title = label;
  $("pause").setAttribute("aria-label", label);
}
function render() {
  const shown = fusion.enabled ? fusion.sample()?.d : data;
  const frame = shown || data;
  const p = shown?.peak;
  $("span").textContent = shown?.span ? "−" + shown.span.toFixed(1) : "−20";
  $("state").textContent = i18n.text(
    paused ? "paused" : shown?.state || "sampling",
  );
  $("state").className = p ? "ok" : "";
  $("level").textContent = p ? p.db.toFixed(1) : "—";
  $("freq").textContent = p ? (p.hz / 1000).toFixed(2) : "—";
  $("az").textContent = p ? sign(p.az) : "—";
  $("el").textContent = p ? sign(p.el) : "—";
  $("rms").textContent = frame?.level?.toFixed(1) ?? "—";
  $("actual").textContent = frame?.contrast
    ? i18n.text("measured") + " " + frame.contrast.toFixed(1) + " dB"
    : "";
  $("gateMark").hidden = $("rmsMark").hidden = !frame?.settings;
  if (frame?.settings) {
    $("gateMark").style.left = clamp(frame.contrast * 5, 0, 100) + "%";
    $("rmsMark").style.left =
      clamp(((frame.level + 120) * 100) / 120, 0, 100) + "%";
    $("learn").textContent = data.learn
      ? i18n.text("learning") + " · " + (data.learn / 10).toFixed(1) + " s"
      : data.settings.denoise
        ? i18n.text("enabled")
        : i18n.text("learnHint");
    $("metrics").textContent = [
      "16 ch / 96 kHz",
      i18n.text("processing") + " " + data.ms.toFixed(1) + " ms",
      "CPU " + data.cpu + "%",
      i18n.text("memory") + " " + data.ram + " MB",
      i18n.text("drops") + " " + data.drops,
      i18n.text("errors") + " " + data.errors,
    ].join(" · ");
  } else {
    $("metrics").textContent = i18n.text("noData");
    $("learn").textContent = i18n.text("learnHint");
  }
  map();
  spectrum(frame);
}
function status(msg, ok = false) {
  i18n.label($("live"), ok ? null : msg, msg);
  $("live").className = ok ? "ok" : "";
  $("tools").disabled = $("reset").disabled = !ok;
}
function connect() {
  clearTimeout(timer);
  if (paused) return;
  status("connecting");
  const ws = (socket = new WebSocket("ws://" + location.host + "/ws"));
  ws.binaryType = "arraybuffer";
  ws.onopen = () => {
    stale = setTimeout(() => ws.close(), 6000);
  };
  ws.onmessage = (e) => {
    if (ws !== socket || paused) return;
    clearTimeout(stale);
    stale = setTimeout(() => ws.close(), 4000);
    const raw = new Uint8Array(e.data),
      i = raw.indexOf(10);
    data = JSON.parse(decoder.decode(raw.subarray(0, i)));
    heat = raw.subarray(i + 1);
    fusion.feed(data, heat);
    if (data.state === "error" || data.state === "detecting") {
      notice(data.code || "captureRetry");
      status(data.state === "detecting" ? "connecting" : "failed");
    } else {
      notice();
      status(data.fps.toFixed(1) + " FPS", true);
      if (Object.entries(pending).every(([k, v]) => v === data.settings[k]))
        pending = {};
      if (!editing) controls({ ...data.settings, ...pending });
    }
    render();
  };
  ws.onclose = () => {
    if (ws !== socket || paused) return;
    clearTimeout(stale);
    pending = {};
    editing = false;
    data = heat = null;
    fusion.stop();
    render();
    status("reconnecting");
    timer = setTimeout(connect, 1600);
  };
}
$("pause").onclick = () => {
  fusion.beforePause();
  paused = !paused;
  pauseLabel();
  $("pauseIcon").setAttribute(
    "d",
    paused ? "M6 4L15 10L6 16Z" : "M7 5v10M13 5v10",
  );
  if (paused) {
    pending = {};
    editing = false;
    clearTimeout(stale);
    socket?.close();
    fusion.stop(true);
    status("paused");
    render();
  } else connect();
};
window.addEventListener("resize", render);
window.addEventListener("pagehide", () => {
  fusion.stop();
  socket?.close();
});
window.addEventListener("pageshow", (e) => {
  if (e.persisted) connect();
});
i18n.init(() => {
  pauseLabel();
  render();
});
pauseLabel();
fusion.init();
controls(defaults);
render();
connect();

// A touch anywhere on the frequency rail selects the nearest edge.
// Drag the interior of a wide selection to shift it without changing its width.
const rail = document.querySelector(".dual");
let drag = null;
function railHz(e) {
  const r = rail.getBoundingClientRect();
  return clamp(
    minHz +
      Math.round(
        ((e.clientX - r.left - 9.5) * spanHz) / ((r.width - 19) * stepHz),
      ) *
        stepHz,
    minHz,
    maxHz,
  );
}
rail.addEventListener(
  "pointerdown",
  (e) => {
    if ($("tools").disabled || drag || !e.isPrimary) return;
    e.preventDefault();
    const { low, high } = settings(),
      start = railHz(e);
    const gap = (spanHz * 15) / (rail.clientWidth - 19);
    const part =
      start > low + gap && start < high - gap
        ? "both"
        : start < (high + low) / 2
          ? "low"
          : "high";
    drag = { low, high, start, part, id: e.pointerId };
    rail.setPointerCapture(e.pointerId);
    editing = true;
    moveBand(e);
  },
  true,
);
function moveBand(e) {
  if (!drag || e.pointerId !== drag.id) return;
  const { low, high, start, part } = drag,
    v = railHz(e);
  if (part === "both") {
    const shift = clamp(v - start, minHz - low, maxHz - high);
    controls({ low: low + shift, high: high + shift });
  } else if (part === "low") controls({ low: Math.min(high - 500, v) });
  else controls({ high: Math.max(low + 500, v) });
}
rail.onpointermove = moveBand;
rail.onlostpointercapture = () => {
  if (!drag) return;
  editing = false;
  drag = null;
  const { low, high } = settings();
  if (!$("tools").disabled) apply({ low, high });
};
