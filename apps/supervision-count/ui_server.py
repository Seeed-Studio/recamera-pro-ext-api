"""supervision-count v0.2 LAN console (stdlib http.server, no extra deps).

Block-orchestration UI: live MJPEG + top-level stat cards + per-component
stat cards + preset templates + a full pipeline editor (enable switches,
per-component JSON params, add/remove, detector/tracker settings).

Endpoints:
  /                console page
  /stream.mjpg     condition-driven MJPEG (latest frame, no stale resend)
  /snapshot.jpg    single latest frame (JS polling fallback)
  /api/stats       engine stats snapshot (1s UI tick)
  /api/health      liveness
  /api/pipeline    GET current config + palette | POST apply (400 on error)
  /api/presets     GET preset list + full configs
  /api/preset      POST {"name": ...} apply a preset
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pipeline as pl

# JSON param templates offered by the UI when adding a new component.
TEMPLATES = {
    "line_counter": {"a": [0.88, 0.6], "b": [0.12, 0.6], "in": "right"},
    "zone_dwell": {"polygon": [[0.1, 0.62], [0.9, 0.62], [0.9, 0.98], [0.1, 0.98]]},
    "heatmap": {"cell": 32, "polygon": []},
    "speed": {"points": [[0.25, 0.7], [0.75, 0.7], [0.9, 0.95], [0.1, 0.95]],
              "width_m": 25.0, "height_m": 250.0, "history_s": 2.0},
    "geometry": {"lines": [], "polygons": []},
    "boxes": {"color": [0, 220, 0], "thickness": 2},
    "labels": {"color": [255, 255, 255], "include_dwell": True},
    "traces": {"length": 30, "color": [0, 220, 255]},
    "heat_overlay": {"opacity": 0.55},
    "hud": {"prefix": ""},
    "console": {},
    "stats": {"interval": 1.0},
    "csv": {"filename": "events.csv", "max_bytes": 1000000},
    "alert": {"metric": "people_now", "op": ">=", "threshold": 5,
              "url": "http://127.0.0.1:9/hook", "cooldown_s": 60},
}

PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>reCamera Pro - Supervision Blocks</title><style>
body{font-family:sans-serif;background:#111;color:#eee;margin:0;padding:14px}
h2{margin:4px 0 10px}img{max-width:100%;border:1px solid #333}
#stats,#compstats{display:flex;gap:10px;margin:10px 0;flex-wrap:wrap}
.card{background:#1c1c1c;padding:8px 14px;border-radius:8px;min-width:80px}
.card b{display:block;font-size:22px;color:#4fc3f7}small{color:#999}
button{background:#263238;color:#eee;border:1px solid #455a64;border-radius:6px;
padding:6px 12px;cursor:pointer;margin:2px}button:hover{background:#37474f}
button.primary{background:#1b5e20;border-color:#2e7d32}
select,input,textarea{background:#1c1c1c;color:#eee;border:1px solid #444;
border-radius:6px;padding:5px}textarea{width:96%;font-family:monospace;font-size:12px}
#err{background:#b71c1c;color:#fff;padding:8px;border-radius:6px;display:none;
margin:8px 0;white-space:pre-wrap}
#editor{display:none;margin-top:14px;border-top:1px solid #333;padding-top:10px}
.stage{margin:10px 0}.comp{background:#1a1a1a;border:1px solid #333;border-radius:8px;
padding:8px;margin:6px 0}.comp h4{margin:0 0 6px;display:inline}
.row{display:flex;gap:14px;flex-wrap:wrap}.col{flex:1;min-width:320px}
label{font-size:13px;color:#bbb}
.tag{font-size:11px;background:#37474f;border-radius:4px;padding:1px 6px;margin-left:6px}
</style></head><body>
<h2>Supervision Blocks <small>&mdash; 自由编排视觉流水线（detector &rarr; tracker &rarr; analyzers &rarr; annotators &rarr; sinks）</small></h2>
<div>
<label>Preset <select id="preset"></select></label>
<button onclick="applyPreset()">Apply preset</button>
<button onclick="toggleEditor()" id="edbtn">Edit pipeline &#9998;</button>
<button onclick="loadPipeline()">Reload</button>
</div>
<div id="err"></div>
<div id="stats"></div>
<div class="row"><div class="col">
<img id="view" src="/stream.mjpg" alt="live stream">
<p><small>Geometry is normalised [0,1] (x right, y down). Editing a component's
params resets only that component's counters. Red OSD text is burned in by
camera firmware, not this app.</small></p>
</div><div class="col"><div id="compstats"></div></div></div>
<div id="editor">
<div class="stage"><h3>Detector / Tracker</h3>
<label>classes (COCO ids) <input id="classes" size="14"></label>
<label>conf <input id="conf" type="number" step="0.05" min="0.05" max="0.95" size="5"></label>
<label>iou <input id="iou" type="number" step="0.05" min="0.05" max="0.95" size="5"></label>
<label>tracker JSON <textarea id="tracker" rows="2"></textarea></label>
</div>
<div class="stage"><h3>Analyzers <span class="tag">line_counter / zone_dwell / heatmap / speed</span></h3>
<div id="analyzers"></div><select id="add-analyzers"></select>
<button onclick="addComp('analyzers')">+ Add</button></div>
<div class="stage"><h3>Annotators <span class="tag">geometry / boxes / labels / traces / heat_overlay / hud</span></h3>
<div id="annotators"></div><select id="add-annotators"></select>
<button onclick="addComp('annotators')">+ Add</button></div>
<div class="stage"><h3>Sinks <span class="tag">console / stats / csv / alert</span></h3>
<div id="sinks"></div><select id="add-sinks"></select>
<button onclick="addComp('sinks')">+ Add</button></div>
<button class="primary" onclick="applyPipeline()">Apply pipeline &#10003;</button>
<small> POST /api/pipeline &middot; invalid configs are rejected with a message, nothing is applied.</small>
</div>
<script>
let CFG=null,PALETTE=null,PRESETS=null;
const $=id=>document.getElementById(id);
function showErr(m){const e=$('err');e.textContent=m;e.style.display=m?'block':'none';}
async function api(path,opt){const r=await fetch(path,opt);
 if(!r.ok){let t=await r.text();try{t=JSON.parse(t).error||t}catch(e){}
  throw new Error(t);}return r.json();}
async function loadPipeline(){try{const d=await api('/api/pipeline');
 CFG=d.config;PALETTE=d.palette;PRESETS=d.presets;render();showErr('');}catch(e){showErr(''+e);}}
function render(){
 $('preset').innerHTML=Object.keys(PRESETS).map(n=>`<option${n===CFG.preset_name?' selected':''}>${n}</option>`).join('');
 $('classes').value=(CFG.detector.classes||[]).join(',');
 $('conf').value=CFG.detector.conf;$('iou').value=CFG.detector.iou;
 $('tracker').value=JSON.stringify(CFG.tracker||{});
 for(const stage of ['analyzers','annotators','sinks']){
  const kinds=Object.entries(PALETTE).filter(([t,k])=>k===stage.slice(0,-1)).map(([t])=>t);
  $('add-'+stage).innerHTML=kinds.map(t=>`<option>${t}</option>`).join('');
  $(stage).innerHTML=(CFG[stage]||[]).map((c,i)=>`<div class="comp">
   <h4>${c.id}</h4><span class="tag">${c.type}</span>
   <label style="float:right"><input type="checkbox" ${c.enabled?'checked':''}
    onchange="CFG['${stage}'][${i}].enabled=this.checked"> enabled</label>
   <button style="float:right" onclick="CFG['${stage}'].splice(${i},1);render()">remove</button>
   <textarea rows="4" onchange="try{CFG['${stage}'][${i}].params=JSON.parse(this.value);showErr('')}catch(e){showErr('${c.id} params: '+e)}">${JSON.stringify(c.params,null,1)}</textarea>
  </div>`).join('')||'<small>none</small>';}}
function addComp(stage){const t=$('add-'+stage).value;
 const ids=new Set(Object.values(CFG).flat().filter(x=>x&&x.id).map(x=>x.id));
 let n=1;while(ids.has(t.slice(0,4)+n))n++;
 CFG[stage].push({id:t.slice(0,4)+n,type:t,enabled:true,params:JSON.parse(JSON.stringify(TEMPLATES[t]||{}))});render();}
function collect(){const cfg=JSON.parse(JSON.stringify(CFG));
 cfg.detector.classes=$('classes').value.split(',').map(s=>parseInt(s.trim())).filter(n=>!isNaN(n));
 cfg.detector.conf=parseFloat($('conf').value);cfg.detector.iou=parseFloat($('iou').value);
 try{cfg.tracker=JSON.parse($('tracker').value||'{}')}catch(e){throw new Error('tracker JSON: '+e)}
 return cfg;}
async function applyPipeline(){try{CFG=await api('/api/pipeline',{method:'POST',
 headers:{'Content-Type':'application/json'},body:JSON.stringify(collect())});
 render();showErr('');}catch(e){showErr(''+e);}}
async function applyPreset(){try{CFG=await api('/api/preset',{method:'POST',
 headers:{'Content-Type':'application/json'},body:JSON.stringify({name:$('preset').value})});
 render();showErr('');}catch(e){showErr(''+e);}}
function toggleEditor(){const e=$('editor');
 e.style.display=e.style.display==='block'?'none':'block';
 $('edbtn').textContent=e.style.display==='block'?'Hide editor':'Edit pipeline \\u270e';}
async function tick(){try{const s=await api('/api/stats');
 $('stats').innerHTML=[['IN',s.in_count],['OUT',s.out_count],['People',s.people_now],
 ['In zone',s.zone_now],['FPS',s.fps],['Stream',s.stream_w+'x'+s.stream_h],
 ['Uptime',Math.floor(s.uptime_s/60)+'m'],['RSS MB',s.rss_mb],['Preset',s.preset_name||'-']]
 .map(x=>`<div class="card"><b>${x[1]}</b><small>${x[0]}</small></div>`).join('');
 $('compstats').innerHTML=(s.components||[]).filter(c=>c.enabled&&Object.keys(c.stats||{}).length)
 .map(c=>`<div class="card"><b style="font-size:14px">${c.id}</b>
 <small>${c.type}</small><div style="font-size:12px;color:#ccc;margin-top:4px">${
 Object.entries(c.stats).map(([k,v])=>k+': '+(typeof v==='object'?JSON.stringify(v):v)).join('<br>')}</div></div>`).join('');
 }catch(e){}}
loadPipeline();tick();setInterval(tick,1000);
const v=$('view');let fb=false;
v.onerror=()=>{if(fb)return;fb=true;setInterval(()=>{v.src='/snapshot.jpg?t='+Date.now();},500);};
</script></body></html>"""


class _Hub:
    """Latest-frame hub: one producer (frame loop), N MJPEG consumers."""

    def __init__(self):
        self.cond = threading.Condition()
        self.jpeg = None
        self.seq = 0
        self.running = True

    def push(self, jpeg: bytes):
        with self.cond:
            self.jpeg = jpeg
            self.seq += 1
            self.cond.notify_all()

    def stop(self):
        with self.cond:
            self.running = False
            self.cond.notify_all()


class UiServer:
    def __init__(self, engine, port: int):
        self.engine = engine
        self.port = int(port)
        self.hub = _Hub()
        hub = self.hub
        eng = engine

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, code, ctype, body):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _json(self, code, obj):
                self._send(code, "application/json",
                           json.dumps(obj, ensure_ascii=False).encode())

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                if n <= 0 or n > 262144:
                    raise ValueError("body missing or too large")
                return json.loads(self.rfile.read(n))

            def do_GET(self):
                try:
                    path = self.path.split("?")[0]
                    if path == "/":
                        self._send(200, "text/html; charset=utf-8",
                                   PAGE.encode())
                    elif path == "/snapshot.jpg":
                        with hub.cond:
                            j = hub.jpeg
                        if j:
                            self._send(200, "image/jpeg", j)
                        else:
                            self._send(503, "text/plain", b"no frame yet")
                    elif path == "/api/stats":
                        self._json(200, eng.stats())
                    elif path == "/api/health":
                        st = eng.stats()
                        self._json(200, {"ok": not st["last_err"],
                                         "err": st["last_err"],
                                         "frames": st["frames"]})
                    elif path == "/api/pipeline":
                        pl._ensure_loaded()
                        self._json(200, {
                            "config": eng.config,
                            "palette": {t: c.kind
                                        for t, c in pl.REGISTRY.items()},
                            "presets": _preset_names(),
                            "templates": TEMPLATES})
                    elif path == "/api/presets":
                        self._json(200, _all_presets())
                    elif path == "/stream.mjpg":
                        self.send_response(200)
                        self.send_header("Content-Type",
                                         "multipart/x-mixed-replace; boundary=frame")
                        self.send_header("Cache-Control",
                                         "no-store, no-cache, must-revalidate")
                        self.send_header("Pragma", "no-cache")
                        self.send_header("Expires", "0")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        my_seq = -1
                        while True:
                            with hub.cond:
                                if my_seq == hub.seq:
                                    hub.cond.wait(timeout=5.0)
                                if not hub.running:
                                    break
                                j = hub.jpeg
                                my_seq = hub.seq
                            if j is None:
                                continue
                            self.wfile.write(
                                b"\r\n--frame\r\nContent-Type: image/jpeg\r\n"
                                b"Content-Length: " + str(len(j)).encode()
                                + b"\r\n\r\n" + j + b"\r\n")
                            self.wfile.flush()
                    else:
                        self._send(404, "text/plain", b"not found")
                except (BrokenPipeError, ConnectionResetError, TimeoutError):
                    pass
                except Exception:
                    pass

            def do_POST(self):
                try:
                    path = self.path.split("?")[0]
                    if path == "/api/pipeline":
                        cfg = self._body()
                        norm = eng.apply_config(cfg)
                        self._json(200, norm)
                    elif path == "/api/preset":
                        name = (self._body() or {}).get("name", "")
                        norm = eng.apply_preset(name)
                        self._json(200, norm)
                    else:
                        self._send(404, "text/plain", b"not found")
                except pl.ConfigError as e:
                    self._json(400, {"error": str(e)})
                except KeyError:
                    self._json(400, {"error": "unknown preset"})
                except (ValueError, TypeError) as e:
                    self._json(400, {"error": f"bad request: {e}"})
                except (BrokenPipeError, ConnectionResetError, TimeoutError):
                    pass
                except Exception as e:
                    self._json(500, {"error": str(e)})

        self._srv = ThreadingHTTPServer(("0.0.0.0", self.port), Handler)
        self._srv.daemon_threads = True
        self._thread = threading.Thread(target=self._srv.serve_forever,
                                        daemon=True)

    def start(self):
        self._thread.start()

    def push(self, jpeg: bytes):
        self.hub.push(jpeg)

    def stop(self):
        self.hub.stop()
        try:
            self._srv.shutdown()
            self._srv.server_close()
        except Exception:
            pass


def _preset_names():
    from presets import _PRESETS
    return list(_PRESETS)


def _all_presets():
    from presets import _PRESETS, get_preset_config
    return {n: get_preset_config(n) for n in _PRESETS}
