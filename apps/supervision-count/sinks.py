"""supervision-count v0.2 -- sink components.

console : marker sink; PipelineEngine encodes the annotated JPEG when an
          enabled console sink exists (MJPEG stream).
stats   : raises ctx.publish_stats every `interval` seconds (app.py pushes
          the stats snapshot to the UI hub).
csv     : appends ctx.events to a rotating CSV under the app data root
          (env SUPERVISION_DATA_ROOT, default "appdata").
alert   : threshold webhook on a live metric, fired in a daemon thread
          (2s timeout) with a cooldown; failures counted silently.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.request

from pipeline import Component, ConfigError, register, _num


def _data_root():
    return os.environ.get("SUPERVISION_DATA_ROOT", "appdata")


@register
class ConsoleSink(Component):
    kind = "sink"
    type_name = "console"

    @classmethod
    def validate_params(cls, p):
        return {}

    def process(self, ctx):
        pass  # engine handles JPEG encoding when this sink is enabled


@register
class StatsSink(Component):
    kind = "sink"
    type_name = "stats"

    @classmethod
    def validate_params(cls, p):
        return {"interval": _num(p, "interval", 1.0, 0.2, 10.0)}

    def __init__(self, cid, params, enabled=True):
        super().__init__(cid, params, enabled)
        self._last = 0.0
        self._n = 0

    def process(self, ctx):
        if ctx.t - self._last >= self.params["interval"]:
            self._last = ctx.t
            self._n += 1
            ctx.publish_stats = True

    def stats(self):
        return {"published": self._n}


@register
class CsvSink(Component):
    kind = "sink"
    type_name = "csv"

    @classmethod
    def validate_params(cls, p):
        fn = p.get("filename", "events.csv")
        if (not isinstance(fn, str) or not fn
                or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", fn)):
            raise ConfigError("csv.filename: 1..64 chars [A-Za-z0-9_.-]")
        return {"filename": fn,
                "max_bytes": int(_num(p, "max_bytes", 1_000_000,
                                     10_000, 10_000_000))}

    def __init__(self, cid, params, enabled=True):
        super().__init__(cid, params, enabled)
        self._rows = 0
        self._rotations = 0
        self._fh = None
        self._err = ""

    def _path(self):
        return os.path.join(_data_root(), self.params["filename"])

    def _rotate_if_needed(self):
        p = self._path()
        try:
            if os.path.exists(p) and os.path.getsize(p) >= self.params["max_bytes"]:
                if self._fh:
                    self._fh.close()
                    self._fh = None
                os.replace(p, p + ".1")
                self._rotations += 1
        except Exception as e:
            self._err = str(e)

    def process(self, ctx):
        if not ctx.events:
            return
        try:
            os.makedirs(_data_root(), exist_ok=True)
            self._rotate_if_needed()
            if self._fh is None:
                new = not os.path.exists(self._path())
                self._fh = open(self._path(), "a", encoding="utf-8")
                if new:
                    self._fh.write("t,type,component,track_id,detail\n")
            for e in ctx.events:
                detail = {k: v for k, v in e.items()
                          if k not in ("t", "type", "component", "track_id")}
                self._fh.write("%s,%s,%s,%s,%s\n" % (
                    e.get("t", round(ctx.t, 3)), e.get("type", ""),
                    e.get("component", ""), e.get("track_id", ""),
                    json.dumps(detail, ensure_ascii=False).replace(",", ";")))
                self._rows += 1
            self._fh.flush()
        except Exception as e:
            self._err = str(e)
            if self._fh:
                try:
                    self._fh.close()
                except Exception:
                    pass
                self._fh = None

    def stats(self):
        return {"rows": self._rows, "rotations": self._rotations,
                "last_err": self._err}


_ALERT_METRICS = ("people_now", "zone_now", "in_count", "out_count",
                  "speed_max", "heat_max_s")
_ALERT_OPS = (">=", ">", "<=", "<")


@register
class AlertSink(Component):
    kind = "sink"
    type_name = "alert"

    @classmethod
    def validate_params(cls, p):
        metric = p.get("metric", "people_now")
        if metric not in _ALERT_METRICS:
            raise ConfigError(f"alert.metric: one of {_ALERT_METRICS}")
        op = p.get("op", ">=")
        if op not in _ALERT_OPS:
            raise ConfigError(f"alert.op: one of {_ALERT_OPS}")
        url = p.get("url", "")
        if (not isinstance(url, str) or not url.startswith(("http://", "https://"))
                or len(url) > 512):
            raise ConfigError("alert.url: http(s) URL, max 512 chars")
        return {"metric": metric, "op": op,
                "threshold": _num(p, "threshold", 1.0, -1e6, 1e6),
                "url": url,
                "cooldown_s": _num(p, "cooldown_s", 60.0, 5.0, 3600.0)}

    def __init__(self, cid, params, enabled=True):
        super().__init__(cid, params, enabled)
        self._last_fire = 0.0
        self._triggers = 0
        self._failures = 0
        self._last_value = None

    def _value(self, ctx):
        m = self.params["metric"]
        if m == "people_now":
            return float(len(ctx.tracks))
        if m == "zone_now":
            return float(len(ctx.store.get("zone_ids", set())))
        if m in ("in_count", "out_count"):
            key = "in" if m == "in_count" else "out"
            return float(sum(v.get(key, 0) for k, v in ctx.store.items()
                             if k.startswith("line:")))
        if m == "speed_max":
            return float(max(ctx.store.get("speeds", {}).values(),
                             default=0.0))
        if m == "heat_max_s":
            return float(max((a["grid"].max()
                              for k, a in ctx.store.items()
                              if k.startswith("heat:") and a.get("grid") is not None),
                             default=0.0))
        return 0.0

    def _fire(self, payload):
        try:
            req = urllib.request.Request(
                self.params["url"],
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=2.0) as r:
                r.read(256)
        except Exception:
            self._failures += 1

    def process(self, ctx):
        v = self._value(ctx)
        self._last_value = round(v, 2)
        thr = self.params["threshold"]
        op = self.params["op"]
        hit = ((v >= thr) if op == ">=" else (v > thr) if op == ">"
               else (v <= thr) if op == "<=" else (v < thr))
        if not hit or ctx.t - self._last_fire < self.params["cooldown_s"]:
            return
        self._last_fire = ctx.t
        self._triggers += 1
        payload = {"app": "supervision-count", "component": self.id,
                   "metric": self.params["metric"], "value": self._last_value,
                   "threshold": thr, "op": op, "t": round(ctx.t, 3)}
        threading.Thread(target=self._fire, args=(payload,),
                         daemon=True).start()

    def stats(self):
        return {"triggers": self._triggers, "failures": self._failures,
                "last_value": self._last_value}
