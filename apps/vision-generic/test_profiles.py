"""Unit tests for output profiles, async FIFO MQTT worker, and contract validators."""
from __future__ import annotations

import importlib.util, json, os, sys, threading, time
from pathlib import Path

import numpy as np
import pytest

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from config_bridge import build_vb_config
from preview_server import FrameStore
from profiles import build_profile, register_profile
from profiles.base import BoundedMqttPublisher, FrameContext, OutputProfile


def _load_validator(env_key: str, default_path: str, name: str):
    path = Path(os.environ.get(env_key, default_path))
    if not path.is_file():
        pytest.skip(f"external contract validator not checked out at {path} (set {env_key})")
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class FakeMqttClient:
    def __init__(self, host, port, **kwargs):
        self.will_payload = kwargs.get("will_payload", b"")
        self.on_connect, self.on_message = kwargs.get("on_connect"), kwargs.get("on_message")
        self.subs, self.published = [], []
        self.connected = False
        self.blocking_calls = []
        self.fail_on_call: set[int] = set()
        self.publish_attempts = 0
        self.disconnected = False
        self.block_event: threading.Event | None = None
        self.entered_publish = threading.Event()

    def subscribe(self, topic, qos=0):
        self.subs.append((topic, qos))

    def connect(self, blocking=True):
        self.blocking_calls.append(blocking)
        if self.connected and self.on_connect:
            self.on_connect(self)

    def simulate_connect(self):
        self.connected = True
        if self.on_connect:
            self.on_connect(self)

    def publish(self, topic, payload, qos=0, retain=False):
        self.publish_attempts += 1
        self.entered_publish.set()
        if self.block_event is not None:
            self.block_event.wait(timeout=2.0)
        if not self.connected or self.publish_attempts in self.fail_on_call:
            return False
        self.published.append((topic, payload, qos, retain))
        return True

    def disconnect(self):
        self.disconnected = True


def _ctx(seq=1, t=1.0, dets=(), tracks=(), events=(), states=None):
    return FrameContext(
        frame_id=seq, src_w=1280, src_h=720, wall_ms=1700000000000 + int(t * 1000),
        t_mono_s=t, inference_ms=12.5, pipeline_ms=18.2,
        detections=list(dets), tracks=list(tracks), removed=[], events=list(events),
        states=states or {},
        health={"fps": 10.0, "decode": "hw", "backend": "rknn-scheduled", "fallback_active": False},
    )


def test_mqtt_async_nonblocking_fifo_and_reconnect_race():
    clients = []
    pub = BoundedMqttPublisher(
        host="127.0.0.1", max_queue=10, max_queue_bytes=64,
        client_factory=lambda *a, **kw: clients.append(FakeMqttClient(*a, **kw)) or clients[-1],
    )
    pub.connect()
    cli = clients[0]
    try:
        assert cli.blocking_calls == [False]
        pub.publish("t", b"A" * 10, qos=1)
        pub.publish("t", b"B" * 10, qos=1)
        pub.publish("t", b"C" * 10, qos=1)
        assert cli.published == []
        # Fail on B -> A sent, B & C retained in strict FIFO order without tail drop.
        cli.fail_on_call = {2}
        cli.simulate_connect()
        deadline = time.monotonic() + 1.0
        while pub.published < 1 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert [p[1] for p in cli.published] == [b"A" * 10]
        # N1: Slow broker blocks worker only; caller publish() returns immediately!
        cli.fail_on_call.clear()
        cli.block_event = threading.Event()
        cli.entered_publish.clear()
        cli.simulate_connect()
        assert cli.entered_publish.wait(timeout=1.0)
        t0 = time.monotonic()
        pub.publish("t", b"D" * 10, qos=1)  # N2: queued behind blocked B & C
        assert (time.monotonic() - t0) < 0.1
        cli.block_event.set()
        assert pub.flush(timeout=1.5)
        assert [p[1] for p in cli.published] == [b"A" * 10, b"B" * 10, b"C" * 10, b"D" * 10]
        # R3 Major 1 + Minor 2: reconnect during blocked failed send must NOT lose new generation,
        # and flush() must return False while send is in flight.
        cli.fail_on_call = {cli.publish_attempts + 1}
        cli.block_event = threading.Event()
        cli.entered_publish.clear()
        pub.publish("t", b"E" * 10, qos=1)
        assert cli.entered_publish.wait(timeout=1.0)
        assert pub.flush(timeout=0.05) is False
        cli.simulate_connect()  # new generation arrives while E is still failing in flight
        cli.block_event.set()
        assert pub.flush(timeout=1.5)
        assert cli.published[-1][1] == b"E" * 10
        # R3 Major 2 + R4 M2 + R5-M1: transient A & B; A fails in flight -> BOTH dropped immediately
        # BEFORE reconnect so offline-eligible items cannot be displaced.
        pub_small_drops = pub.dropped
        cli.fail_on_call = {cli.publish_attempts + 1}
        cli.block_event = threading.Event()
        cli.entered_publish.clear()
        pub.publish("t", b"STALE_A", qos=0, queue_offline=False)
        assert cli.entered_publish.wait(timeout=1.0)
        pub.publish("t", b"STALE_B", qos=0, queue_offline=False)
        cli.block_event.set()
        deadline = time.monotonic() + 1.0
        while (pub.dropped - pub_small_drops) < 2 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert pub.dropped == pub_small_drops + 2
        with pub._cond:
            assert len(pub._queue) == 0
        cli.fail_on_call.clear()
        cli.simulate_connect()
        assert pub.flush(timeout=1.0)
        sent_bodies = [p[1] for p in cli.published]
        assert b"STALE_A" not in sent_bodies and b"STALE_B" not in sent_bodies
        # R5-m1: oversized payload returns False and increments dropped cleanly under byte cap.
        prev_drops = pub.dropped
        cli.connected = False
        with pub._cond:
            pub._connected = False
        assert pub.publish("t", b"X" * 100, qos=1) is False
        assert pub.dropped == prev_drops + 1
        cli.simulate_connect()
        # R4 M3: if goodbye waits behind a blocked send past disconnect timeout, skip graceful DISCONNECT.
        cli.block_event = threading.Event()
        cli.entered_publish.clear()
        pub.publish("t", b"HOLD", qos=1)
        assert cli.entered_publish.wait(timeout=1.0)
        pub.mark_closing()
        pub.publish("status", b'{"online":false}', qos=1, retain=True, queue_offline=False, allow_closing=True, is_goodbye=True)
        pub.disconnect(timeout=0.05)
        assert cli.disconnected is False
        cli.block_event.set()
        pub._worker.join(timeout=1.0)
    finally:
        pub.disconnect()


def test_fire_smoke_profile_matches_upstream_validator_and_clears_labels():
    fs_val = _load_validator("FIRE_SMOKE_VALIDATOR", "/home/harvest/project/fire-smoke-vision/contracts/validate_payload.py", "fs_validate")
    clients = []
    cfg = build_vb_config({"profile": "fire_smoke_v1", "device_id": "fs-01", "mqtt_host": "127.0.0.1"})
    prof = build_profile("fire_smoke_v1", vb_config=cfg,
                         client_factory=lambda *a, **kw: clients.append(FakeMqttClient(*a, **kw)) or clients[-1])
    prof.connect()
    clients[0].simulate_connect()
    dets = [
        {"class_id": 1, "label": "fire", "score": 0.88, "frame_norm": [0.5, 0.5, 0.2, 0.3]},
        {"class_id": 0, "label": "smoke", "score": 0.55, "frame_norm": [0.2, 0.3, 0.1, 0.2]},
    ]
    out = prof.emit_frame(_ctx(t=1.0, dets=dets, states={"temporal_debounce": {"active": True, "consecutive_hits": 5}}))
    assert len(out) == 1 and fs_val.check(out[0][1]) == []
    assert prof.emit_frame(_ctx(seq=2, t=1.2, dets=dets)) == []
    cfg_empty = build_vb_config({"profile": "fire_smoke_v1", "device_id": "fs-01"})
    cfg_empty["app"]["options"]["labels"] = {}
    prof.on_config_reload(cfg_empty)
    assert prof.labels == {}
    prof.shutdown()
    assert clients[0].disconnected is True


def test_esk_hub_controls_ack_budget_and_clean_exit(monkeypatch):
    import preview_server
    monkeypatch.setattr(preview_server, "encode_jpeg", lambda rgb, max_bytes=204800: b"\xff\xd8\xff\xd9")
    esk_val = _load_validator("ESK_VALIDATOR", "/home/harvest/project/edge-security-kit/contracts/validate_payload.py", "esk_validate")
    clients, conf_calls = [], []
    store = FrameStore()
    store.put(np.full((64, 64, 3), 120, dtype=np.uint8))
    cfg = build_vb_config({
        "profile": "esk_hub_v1", "device_id": "sec-01", "mqtt_host": "127.0.0.1",
        "preview_port": 8099, "preview_bind": "127.0.0.1", "preview_advertise_host": "192.168.1.10",
    })
    prof = build_profile(
        "esk_hub_v1", vb_config=cfg, frame_store=store,
        on_set_conf=lambda sid, v: conf_calls.append((sid, v)) or True,
        client_factory=lambda *a, **kw: clients.append(FakeMqttClient(*a, **kw)) or clients[-1],
    )
    prof.connect()
    cli = clients[0]
    cli.simulate_connect()
    assert prof.mqtt.flush(timeout=1.0)
    esk_val.validate_status(json.loads(cli.published[0][1]))
    esk_val.validate_status(json.loads(cli.will_payload))

    out = prof.emit_frame(_ctx(tracks=[{"track_id": 7, "class_id": 0, "score": 0.91, "misses": 0, "frame_norm": [0.5, 0.5, 0.2, 0.4]}]))
    esk_val.validate_detection(out[0][1])

    # M4 + N8 + R9-m3: valid base command mutated by exactly one invalid field per case.
    base_cmd = {
        "schema": "sensecraft.command/1", "timestamp": 1700000000000,
        "device_id": "sec-01", "request_id": "base-1",
        "command": "set_conf_threshold", "params": {"stream_id": "cam-0", "conf_threshold": 0.1},
    }
    for mut in (
        {"device_id": "OTHER"},
        {"schema": None},
        {"request_id": ""},
    ):
        bad = {k: v for k, v in {**base_cmd, **mut}.items() if v is not None}
        cli.on_message(prof.topic_cmd_control, json.dumps(bad).encode())
    assert conf_calls == []
    cli.on_message(prof.topic_cmd_control, b" " * 5000)
    assert conf_calls == []
    assert prof._handle_snapshot({"event_id": "bad/id+#", "stream_id": "cam-0"}) is False
    assert prof._handle_snapshot({"event_id": "../escape", "stream_id": "cam-0"}) is False
    assert prof._handle_snapshot({"event_id": "x" * 201, "stream_id": "cam-0"}) is False

    # Valid add_stream & deduped set_conf_threshold (R9-M1: exact /cmd/ack topic, QoS 1, retain=False)
    cli.on_message(prof.topic_cmd_control, json.dumps({
        "schema": "sensecraft.command/1", "timestamp": 1700000000000, "request_id": "r1",
        "device_id": "sec-01", "command": "add_stream", "params": {"stream_id": "c2", "source": "rtsp://x"},
    }).encode())
    assert prof.mqtt.flush(timeout=1.0)
    ack_topic, ack_raw, ack_qos, ack_retain = cli.published[-1]
    assert ack_topic.endswith("/cmd/ack") and ack_qos == 1 and ack_retain is False
    ack = json.loads(ack_raw)
    assert ack["ok"] is False and ack["error"] == "single-stream device"
    esk_val.validate_ack(ack)

    # R9-m2: whitespace-only non-empty request_id accepted to match validate_command().
    ws_ack = prof._handle_control({
        "schema": "sensecraft.command/1", "timestamp": 1700000000000, "request_id": " ",
        "device_id": "sec-01", "command": "add_stream", "params": {"stream_id": "c3", "source": "rtsp://x"},
    })
    assert ws_ack is not None and ws_ack["request_id"] == " "
    esk_val.validate_ack(ws_ack)

    # R10-m1: >64-char request_id within control byte budget succeeds and emits valid ACK.
    long_rid = "r" * 65
    long_ack = prof._handle_control({
        "schema": "sensecraft.command/1", "timestamp": 1700000000000, "request_id": long_rid,
        "device_id": "sec-01", "command": "add_stream", "params": {"stream_id": "c4", "source": "rtsp://x"},
    })
    assert long_ack is not None and long_ack["request_id"] == long_rid
    esk_val.validate_ack(long_ack)
    cmd = json.dumps({
        "schema": "sensecraft.command/1", "timestamp": 1700000000001, "request_id": "r2",
        "device_id": "sec-01", "command": "set_conf_threshold", "params": {"stream_id": "cam-0", "conf_threshold": 0.5},
    }).encode()
    cli.on_message(prof.topic_cmd_control, cmd)
    assert prof.mqtt.flush(timeout=1.0)
    fresh_pub = cli.published[-1]
    fresh_ack = json.loads(fresh_pub[1])
    assert fresh_ack["ok"] is True and fresh_ack["applied"]["persisted"] is False
    esk_val.validate_ack(fresh_ack)
    # R11-m1: assert redelivery emits exactly ONE additional identical ACK publication.
    before_dup = len(cli.published)
    cli.on_message(prof.topic_cmd_control, cmd)
    assert prof.mqtt.flush(timeout=1.0)
    assert len(cli.published) == before_dup + 1
    dup_pub = cli.published[-1]
    assert dup_pub == fresh_pub
    assert json.loads(dup_pub[1])["applied"]["persisted"] is False
    esk_val.validate_ack(json.loads(dup_pub[1]))
    assert conf_calls == [("cam-0", 0.5)]
    # R11-M2 + R12-m1: 9 distinct 3,900..4,096 byte UTF-8 commands must NOT evict the first.
    calls_before_long = len(conf_calls)
    first_rid = "a" + ("\u4e2d" * 1280)
    first_cmd = json.dumps({
        "schema": "sensecraft.command/1", "timestamp": 1700000000010, "request_id": first_rid,
        "device_id": "sec-01", "command": "set_conf_threshold", "params": {"stream_id": "cam-0", "conf_threshold": 0.1},
    }, ensure_ascii=False).encode("utf-8")
    assert 3900 <= len(first_cmd) <= 4096
    cli.on_message(prof.topic_cmd_control, first_cmd)
    for idx in range(8):
        rid_i = f"{idx}" + ("\u4e2d" * 1280)
        raw_i = json.dumps({
            "schema": "sensecraft.command/1", "timestamp": 1700000000011 + idx, "request_id": rid_i,
            "device_id": "sec-01", "command": "set_conf_threshold", "params": {"stream_id": "cam-0", "conf_threshold": 0.8},
        }, ensure_ascii=False).encode("utf-8")
        assert 3900 <= len(raw_i) <= 4096
        cli.on_message(prof.topic_cmd_control, raw_i)
    assert prof.mqtt.flush(timeout=1.0)
    assert len(conf_calls) == calls_before_long + 9 and conf_calls[-1] == ("cam-0", 0.8)
    before_replay = len(cli.published)
    cli.on_message(prof.topic_cmd_control, first_cmd)
    assert prof.mqtt.flush(timeout=1.0)
    assert len(cli.published) == before_replay + 1
    assert len(conf_calls) == calls_before_long + 9  # first_cmd was NOT reapplied!
    replay_ack = json.loads(cli.published[-1][1])
    assert replay_ack["request_id"] == first_rid and replay_ack["applied"]["conf_threshold"] == 0.1
    esk_val.validate_ack(replay_ack)
    # R3 Minor 4: 400-digit integer conf_threshold returns negative ACK instead of OverflowError.
    cli.on_message(prof.topic_cmd_control, (
        '{"schema":"sensecraft.command/1","timestamp":1700000000002,"request_id":"r_big",'
        '"device_id":"sec-01","command":"set_conf_threshold","params":{"stream_id":"cam-0","conf_threshold":'
        + ("9" * 400) + "}}"
    ).encode())
    assert prof.mqtt.flush(timeout=1.0)
    big_ack = json.loads(cli.published[-1][1])
    assert big_ack["ok"] is False and "conf_threshold" in big_ack["error"]
    esk_val.validate_ack(big_ack)

    base_calls = list(conf_calls)
    # R7-m3: missing/invalid timestamp rejected before calling on_set_conf.
    for bad_ts in (None, -1, True, 1.5, "123"):
        bad_cmd = {"schema": "sensecraft.command/1", "device_id": "sec-01", "request_id": "tsbad",
                   "command": "set_conf_threshold", "params": {"stream_id": "cam-0", "conf_threshold": 0.2}}
        if bad_ts is not None:
            bad_cmd["timestamp"] = bad_ts
        assert prof._handle_control(bad_cmd) is None
    assert conf_calls == base_calls
    # R8-m1: padded command name must be rejected without applying threshold.
    assert prof._handle_control({
        "schema": "sensecraft.command/1", "timestamp": 1700000000004,
        "device_id": "sec-01", "request_id": "padcmd", "command": " set_conf_threshold ",
        "params": {"stream_id": "cam-0", "conf_threshold": 0.3},
    }) is None
    assert conf_calls == base_calls
    # R8-m2: distinct whitespace-padded request_id values must NOT collide in ACK cache.
    a1 = prof._handle_control({
        "schema": "sensecraft.command/1", "timestamp": 1700000000005,
        "device_id": "sec-01", "request_id": "x", "command": "set_conf_threshold",
        "params": {"stream_id": "cam-0", "conf_threshold": 0.1},
    })
    a2 = prof._handle_control({
        "schema": "sensecraft.command/1", "timestamp": 1700000000006,
        "device_id": "sec-01", "request_id": " x ", "command": "set_conf_threshold",
        "params": {"stream_id": "cam-0", "conf_threshold": 0.2},
    })
    assert a1 is not None and a2 is not None
    assert a1["request_id"] == "x" and a1["applied"]["conf_threshold"] == 0.1
    assert a2["request_id"] == " x " and a2["applied"]["conf_threshold"] == 0.2
    esk_val.validate_ack(a1)
    esk_val.validate_ack(a2)
    assert conf_calls == base_calls + [("cam-0", 0.1), ("cam-0", 0.2)]
    # R7-m2: unsupported command produces no invalid ACK.
    assert prof._handle_control({
        "schema": "sensecraft.command/1", "timestamp": 1700000000003,
        "device_id": "sec-01", "request_id": "unk1", "command": "other", "params": {},
    }) is None
    # N8 + R13-M5: bounded ACK cache (1024 entries / 256 KiB); future-dated rejected command must NOT poison valid commands.
    assert prof._handle_control({
        "schema": "sensecraft.command/1", "timestamp": 2000000000000, "request_id": "bad-future",
        "device_id": "sec-01", "command": "set_conf_threshold", "params": {"stream_id": "cam-1", "conf_threshold": 0.5},
    })["ok"] is False
    for i in range(1050):
        prof._handle_control({
            "schema": "sensecraft.command/1", "timestamp": 1700000000100 + i,
            "device_id": "sec-01", "request_id": f"k{i:04d}", "command": "add_stream",
            "params": {"stream_id": f"s{i}", "source": "rtsp://x"},
        })
    assert len(prof._ack_cache) == 1024 and prof._ack_bytes <= 256 * 1024
    # Within the 1024-entry window, conf-0 is deduplicated and NOT reapplied.
    t0 = 1700000010000
    old_conf_req = {
        "schema": "sensecraft.command/1", "timestamp": t0, "request_id": "conf-0",
        "device_id": "sec-01", "command": "set_conf_threshold", "params": {"stream_id": "cam-0", "conf_threshold": 0.1},
    }
    assert prof._handle_control(old_conf_req)["ok"] is True
    for i in range(1, 130):
        assert prof._handle_control({
            "schema": "sensecraft.command/1", "timestamp": t0 + i, "request_id": f"conf-{i}",
            "device_id": "sec-01", "command": "set_conf_threshold", "params": {"stream_id": "cam-0", "conf_threshold": 0.8},
        })["ok"] is True
    calls_129 = len(conf_calls)
    r_still = prof._handle_control(old_conf_req)
    assert r_still["ok"] is True and r_still["applied"]["conf_threshold"] == 0.1 and len(conf_calls) == calls_129
    # Evicting past 1024 entries keeps bounded memory; rejected future command never blocks newer valid commands.
    for i in range(130, 1050):
        prof._handle_control({
            "schema": "sensecraft.command/1", "timestamp": t0 + i, "request_id": f"conf-{i}",
            "device_id": "sec-01", "command": "set_conf_threshold", "params": {"stream_id": "cam-0", "conf_threshold": 0.8},
        })
    assert prof._handle_control({
        "schema": "sensecraft.command/1", "timestamp": t0 + 1051, "request_id": "conf-after-future",
        "device_id": "sec-01", "command": "set_conf_threshold", "params": {"stream_id": "cam-0", "conf_threshold": 0.7},
    })["ok"] is True
    assert len(prof._ack_cache) == 1024 and prof._ack_bytes <= 256 * 1024
    # R13-m1: drain queued ACKs before simulated disconnect so snapshot assertions are deterministic.
    assert prof.mqtt.flush(timeout=2.0)

    cli.connected = False
    with prof.mqtt._cond:
        prof.mqtt._connected = False
    assert prof._handle_snapshot({"event_id": "evt-1", "stream_id": "cam-0"}) is False
    assert prof.snapshot_count == 0
    cli.simulate_connect()
    assert prof._handle_snapshot({"event_id": "evt-2", "stream_id": "cam-0"}) is True
    assert prof.snapshot_count == 1

    # R9-m1: 66-char composite hub event_id accepted.
    long_eid = "d" * 44 + "-cam-0-1700000000000-1"
    assert len(long_eid) > 64
    assert prof._handle_snapshot({"event_id": long_eid, "stream_id": "cam-0"}) is True
    assert prof.snapshot_count == 2
    prof.shutdown()
    goodbye = json.loads(cli.published[-1][1])
    assert goodbye["online"] is False and "streams" not in goodbye
    esk_val.validate_status(goodbye)
    prof.publish_status(online=True)
    assert json.loads(cli.published[-1][1])["online"] is False


def test_esk_device_vb_default_label_clear_and_parking_hook(monkeypatch):
    # R9-M2: native libvb_algo_c dwell_start maps to ESK loitering event.
    import preview_server
    monkeypatch.setattr(preview_server, "encode_jpeg", lambda rgb, max_bytes=204800: b"\xff\xd8\xff\xd9")
    esk_val = _load_validator("ESK_VALIDATOR", "/home/harvest/project/edge-security-kit/contracts/validate_payload.py", "esk_validate_dev")
    clients_dev, clients_vb = [], []
    dev_store = FrameStore()
    dev_store.put(np.full((64, 64, 3), 100, dtype=np.uint8))
    cfg_dev = build_vb_config({"profile": "esk_device_v1", "device_id": "sec-02", "mqtt_host": "127.0.0.1"})
    dev = build_profile("esk_device_v1", vb_config=cfg_dev, frame_store=dev_store,
                        client_factory=lambda *a, **kw: clients_dev.append(FakeMqttClient(*a, **kw)) or clients_dev[-1])
    dev.connect()
    clients_dev[0].simulate_connect()
    assert dev.mqtt.flush(timeout=1.0)
    out = dev.emit_frame(_ctx(
        tracks=[{"track_id": 2, "frame_norm": [0.4, 0.5, 0.1, 0.2]}],
        events=[
            {"type": "zone_enter", "track_id": 2, "fields": {"zone_id": "Z1", "class_id": 0, "score": 0.8}},
            {"type": "zone_dwell", "track_id": 2, "fields": {"zone_id": "Z1", "dwell_s": 5.5, "class_id": 0, "score": 0.8}},
            {"type": "line_cross", "track_id": 2, "fields": {"line_id": "L1", "direction": "forward", "class_id": 0, "score": 0.8}},
        ],
    ))
    assert len(out) == 3
    for _t, p in out:
        assert p["origin"] == "device"
        esk_val.validate_event(p)
    assert dev.mqtt.flush(timeout=1.0)
    # R9-M3 + R10-m3: unsolicited raw JPEG snapshots match emitted event IDs 1:1 with exact topic root.
    snaps = [p for p in clients_dev[0].published if "/snapshot/" in p[0]]
    expected_topics = [f"{dev.topic_snapshot}/{p['event_id']}" for _t, p in out]
    assert [p[0] for p in snaps] == expected_topics
    assert len({p[0] for p in snaps}) == len(expected_topics)
    assert all(p[1].startswith(b"\xff\xd8") and p[2] == 1 and p[3] is False for p in snaps)
    # R9-M2: native libvb_algo_c dwell_start maps to ESK loitering event.
    from vb_algo_ctypes import VbPipeline, load_library
    try:
        load_library()
    except OSError as exc:
        pytest.skip(f"bundled libvb_algo_c.so unavailable on this host arch: {exc}")
    dwell_cfg = build_vb_config({
        "profile": "esk_device_v1", "device_id": "sec-dwell",
        "analyzers_json": json.dumps([{"name": "dwell", "config": {"min_dwell_s": 1.0, "radius": 0.2}}]),
    })
    pipe = VbPipeline(dwell_cfg)
    try:
        det = [{"cx": 0.5, "cy": 0.5, "w": 0.2, "h": 0.4, "score": 0.9, "class_id": 0}]
        r1 = pipe.step(seq=1, wall_ms=1000.0, t_mono_s=0.0, src_w=640, src_h=640, model_w=640, model_h=640, detections=det)
        r2 = pipe.step(seq=2, wall_ms=2500.0, t_mono_s=1.5, src_w=640, src_h=640, model_w=640, model_h=640, detections=det)
        assert any(e["type"] == "dwell_start" for e in r2["events"])
        loit_out = dev.emit_frame(_ctx(
            seq=2, t=1.5,
            tracks=[{**tr, "frame_norm": [tr["cx"], tr["cy"], tr["w"], tr["h"]]} for tr in r2["tracks"]],
            events=r2["events"],
        ))
        assert len(loit_out) == 1 and loit_out[0][1]["event_type"] == "loitering"
        esk_val.validate_event(loit_out[0][1])
        assert r1 is not None
    finally:
        pipe.close()
    # R11-M1 + R12-M1..M4: native libvb_algo_c bottom-center vs ESK centroid + finite segment + gap + safeguards + reload.
    from config_checks import ConfigError, verify_profile_model_compatibility
    bad_lc_cfg = build_vb_config({
        "profile": "esk_device_v1", "device_id": "sec-lc",
        "analyzers_json": json.dumps([{"name": "line_cross", "config": {
            "lines": [{"id": "L", "a": [0.3, 0.5], "b": [0.7, 0.5]}], "segment_margin": 0.05,
        }}]),
    })
    with pytest.raises(ConfigError, match="segment_margin=0.0"):
        verify_profile_model_compatibility(bad_lc_cfg, ["person"])
    # R13-M1 + R13-M2: reject unsupported nested line keys and negative line_chain_gap_ms.
    for bad_an in (
        {"lines": [{"id": "L", "a": [0.0, 0.5], "b": [1.0, 0.5], "direction": "forward"}]},
        {"lines": [{"id": "L", "a": [0.0, 0.5], "b": [1.0, 0.5]}], "line_chain_gap_ms": -1},
    ):
        bc = build_vb_config({"profile": "esk_device_v1", "device_id": "sec-lc", "analyzers_json": json.dumps([{"name": "line_cross", "config": bad_an}])})
        with pytest.raises(ConfigError):
            verify_profile_model_compatibility(bc, ["person"])
    lc_cfg = build_vb_config({
        "profile": "esk_device_v1", "device_id": "sec-lc",
        "analyzers_json": json.dumps([{"name": "line_cross", "config": {
            "lines": [{"id": "L_mid", "a": [0.0, 0.5], "b": [1.0, 0.5]}],
            "min_track_frames": 3, "segment_margin": 0.0,
        }}]),
    })
    dev_lc = build_profile("esk_device_v1", vb_config=lc_cfg,
                           client_factory=lambda *a, **kw: clients_dev.append(FakeMqttClient(*a, **kw)) or clients_dev[-1])
    pipe_lc = VbPipeline(lc_cfg)
    try:
        native_fired_early = False
        esk_before_centroid = []
        for idx, cy in enumerate((0.36, 0.38, 0.39, 0.41)):
            det = [{"cx": 0.5, "cy": cy, "w": 0.1, "h": 0.2, "score": 0.9, "class_id": 0}]
            res = pipe_lc.step(seq=idx + 1, wall_ms=1000.0 + idx * 100, t_mono_s=idx * 0.1,
                               src_w=640, src_h=640, model_w=640, model_h=640, detections=det)
            if any(e["type"] == "line_cross" for e in res["events"]):
                native_fired_early = True
            esk_before_centroid.extend(dev_lc.emit_frame(_ctx(
                seq=idx + 1, t=idx * 0.1,
                tracks=[{**tr, "frame_norm": [tr["cx"], tr["cy"], tr["w"], tr["h"]]} for tr in res["tracks"]],
                events=res["events"],
            )))
        assert native_fired_early is True and esk_before_centroid == []
        # side == 0 frame must NOT fire; crossing to 0.52 fires exactly one backward crossing.
        r_zero = pipe_lc.step(seq=5, wall_ms=1400.0, t_mono_s=0.4, src_w=640, src_h=640, model_w=640, model_h=640,
                              detections=[{"cx": 0.5, "cy": 0.50, "w": 0.1, "h": 0.2, "score": 0.9, "class_id": 0}])
        assert dev_lc.emit_frame(_ctx(seq=5, t=0.4, tracks=[{**tr, "frame_norm": [tr["cx"], tr["cy"], tr["w"], tr["h"]]} for tr in r_zero["tracks"]], events=r_zero["events"])) == []
        r_cross = pipe_lc.step(seq=6, wall_ms=1500.0, t_mono_s=0.5, src_w=640, src_h=640, model_w=640, model_h=640,
                               detections=[{"cx": 0.5, "cy": 0.52, "w": 0.1, "h": 0.2, "score": 0.9, "class_id": 0}])
        lc_out = dev_lc.emit_frame(_ctx(seq=6, t=0.5, tracks=[{**tr, "frame_norm": [tr["cx"], tr["cy"], tr["w"], tr["h"]]} for tr in r_cross["tracks"]], events=r_cross["events"]))
        assert len(lc_out) == 1 and lc_out[0][1]["event_type"] == "line_cross" and lc_out[0][1]["direction"] == "backward"
        esk_val.validate_event(lc_out[0][1])
    finally:
        pipe_lc.close()
    # R12-M1 (finite endpoint miss), M2 (chain gap expiry), M3 (min_track_frames=8), M4 (state preserved on reload).
    seg_cfg = build_vb_config({
        "profile": "esk_device_v1", "device_id": "sec-seg",
        "analyzers_json": json.dumps([{"name": "line_cross", "config": {
            "lines": [{"id": "L_seg", "a": [0.3, 0.5], "b": [0.7, 0.5]}],
            "min_track_frames": 3, "segment_margin": 0.0, "line_chain_gap_ms": 1000,
        }}]),
    })
    d_seg = build_profile("esk_device_v1", vb_config=seg_cfg)
    for i, cy in enumerate((0.47, 0.48, 0.52)):
        assert d_seg.emit_frame(_ctx(seq=i + 1, t=i * 0.1, tracks=[{"track_id": 1, "class_id": 0, "score": 0.9, "misses": 0, "frame_norm": [0.71, cy, 0.1, 0.1]}])) == []
    d_gap = build_profile("esk_device_v1", vb_config=seg_cfg)
    for i, (ts, cy) in enumerate(((0.0, 0.47), (0.1, 0.48), (2.0, 0.52))):
        assert d_gap.emit_frame(_ctx(seq=i + 1, t=ts, tracks=[{"track_id": 1, "class_id": 0, "score": 0.9, "misses": 0, "frame_norm": [0.5, cy, 0.1, 0.1]}])) == []
    # R13-M2: line_chain_gap_ms=0 must still expire chains (never disable expiry).
    gap0_cfg = build_vb_config({
        "profile": "esk_device_v1", "device_id": "sec-gap0",
        "analyzers_json": json.dumps([{"name": "line_cross", "config": {
            "lines": [{"id": "L_g0", "a": [0.0, 0.5], "b": [1.0, 0.5]}], "line_chain_gap_ms": 0, "min_track_frames": 1,
        }}]),
    })
    d_gap0 = build_profile("esk_device_v1", vb_config=gap0_cfg)
    for i, (ts, cy) in enumerate(((0.0, 0.47), (0.1, 0.48), (2.0, 0.52))):
        assert d_gap0.emit_frame(_ctx(seq=i + 1, t=ts, tracks=[{"track_id": 1, "class_id": 0, "score": 0.9, "misses": 0, "frame_norm": [0.5, cy, 0.1, 0.1]}])) == []
    # R13-M3: coasting frame counts toward min_track_frames=3 without injecting a synthetic centroid.
    coast_cfg = build_vb_config({
        "profile": "esk_device_v1", "device_id": "sec-coast",
        "analyzers_json": json.dumps([{"name": "line_cross", "config": {
            "lines": [{"id": "L_c", "a": [0.0, 0.5], "b": [1.0, 0.5]}], "min_track_frames": 3,
        }}]),
    })
    d_coast = build_profile("esk_device_v1", vb_config=coast_cfg)
    assert d_coast.emit_frame(_ctx(seq=1, t=0.0, tracks=[{"track_id": 1, "class_id": 0, "score": 0.9, "misses": 0, "frame_norm": [0.5, 0.49, 0.1, 0.016]}])) == []
    assert d_coast.emit_frame(_ctx(seq=2, t=0.1, tracks=[{"track_id": 1, "class_id": 0, "score": 0.9, "misses": 1, "frame_norm": [0.5, 0.52, 0.1, 0.016]}])) == []
    coast_out = d_coast.emit_frame(_ctx(seq=3, t=0.2, tracks=[{"track_id": 1, "class_id": 0, "score": 0.9, "misses": 0, "frame_norm": [0.5, 0.51, 0.1, 0.016]}]))
    assert len(coast_out) == 1 and coast_out[0][1]["direction"] == "backward"
    # R14-M1: expired observation chain during track rebirth must NOT inherit stale side.
    rb_cfg = build_vb_config({
        "profile": "esk_device_v1", "device_id": "sec-rb", "track_max_lost": 0.35,
        "analyzers_json": json.dumps([{"name": "line_cross", "config": {
            "lines": [{"id": "L_rb", "a": [0.0, 0.5], "b": [1.0, 0.5]}],
            "line_chain_gap_ms": 300, "min_track_frames": 3, "reborn_window_s": 1.5, "reborn_dist": 0.1,
        }}]),
    })
    d_rb = build_profile("esk_device_v1", vb_config=rb_cfg)
    assert d_rb.emit_frame(_ctx(seq=1, t=0.0, tracks=[{"track_id": 1, "class_id": 0, "score": 0.9, "misses": 0, "frame_norm": [0.5, 0.47, 0.1, 0.05]}])) == []
    assert d_rb.emit_frame(_ctx(seq=2, t=0.1, tracks=[{"track_id": 1, "class_id": 0, "score": 0.9, "misses": 0, "frame_norm": [0.5, 0.48, 0.1, 0.05]}])) == []
    b1 = d_rb.emit_frame(_ctx(seq=3, t=0.2, tracks=[{"track_id": 1, "class_id": 0, "score": 0.9, "misses": 0, "frame_norm": [0.5, 0.51, 0.1, 0.05]}]))
    assert len(b1) == 1 and b1[0][1]["direction"] == "backward"
    assert d_rb.emit_frame(_ctx(seq=4, t=0.6, tracks=[], events=[])) == []  # remove happens at 0.6s
    d_rb._centroid_lc.step([], [1], 0.6)
    assert d_rb.emit_frame(_ctx(seq=5, t=0.7, tracks=[{"track_id": 2, "class_id": 0, "score": 0.9, "misses": 0, "frame_norm": [0.5, 0.50, 0.1, 0.05]}])) == []
    assert d_rb.emit_frame(_ctx(seq=6, t=0.8, tracks=[{"track_id": 2, "class_id": 0, "score": 0.9, "misses": 0, "frame_norm": [0.5, 0.50, 0.1, 0.05]}])) == []
    assert d_rb.emit_frame(_ctx(seq=7, t=0.9, tracks=[{"track_id": 2, "class_id": 0, "score": 0.9, "misses": 0, "frame_norm": [0.5, 0.48, 0.1, 0.05]}])) == []
    mtf_cfg = build_vb_config({
        "profile": "esk_device_v1", "device_id": "sec-mtf",
        "analyzers_json": json.dumps([{"name": "line_cross", "config": {
            "lines": [{"id": "L_mtf", "a": [0.0, 0.5], "b": [1.0, 0.5]}], "min_track_frames": 8,
        }}]),
    })
    d_mtf = build_profile("esk_device_v1", vb_config=mtf_cfg)
    assert d_mtf.emit_frame(_ctx(seq=1, t=0.0, tracks=[{"track_id": 1, "class_id": 0, "score": 0.9, "misses": 0, "frame_norm": [0.5, 0.48, 0.1, 0.1]}])) == []
    assert d_mtf.emit_frame(_ctx(seq=2, t=0.1, tracks=[{"track_id": 1, "class_id": 0, "score": 0.9, "misses": 0, "frame_norm": [0.5, 0.52, 0.1, 0.1]}])) == []
    d_rel = build_profile("esk_device_v1", vb_config=seg_cfg)
    for i, cy in enumerate((0.46, 0.47, 0.48)):
        assert d_rel.emit_frame(_ctx(seq=i + 1, t=i * 0.1, tracks=[{"track_id": 1, "class_id": 0, "score": 0.9, "misses": 0, "frame_norm": [0.5, cy, 0.1, 0.1]}])) == []
    rel_cfg = json.loads(json.dumps(seg_cfg))
    rel_cfg["app"]["options"]["labels"] = {"0": "human"}
    d_rel.on_config_reload(rel_cfg)
    rel_out = d_rel.emit_frame(_ctx(seq=4, t=0.3, tracks=[{"track_id": 1, "class_id": 0, "score": 0.9, "misses": 0, "frame_norm": [0.5, 0.52, 0.1, 0.1]}]))
    assert len(rel_out) == 1 and rel_out[0][1]["direction"] == "backward"
    dev.shutdown()
    assert json.loads(clients_dev[0].published[-1][1])["online"] is False

    cfg_v6 = build_vb_config({"profile": "esk_hub_v1", "device_id": "sec-v6", "preview_port": 8099, "preview_bind": "::1", "preview_advertise_host": "::1"})
    prof_startup = build_profile("esk_hub_v1", vb_config=cfg_v6, stream_state_fn=lambda: "starting")
    esk_val.validate_status(prof_startup.status_payload(online=True))
    assert prof_startup.status_payload(online=True)["streams"][0]["state"] == "reconnecting"
    prof_dev_startup = build_profile("esk_device_v1", vb_config=cfg_dev, stream_state_fn=lambda: "starting")
    esk_val.validate_status(prof_dev_startup._status_payload(True))
    assert prof_dev_startup._status_payload(True)["streams"][0]["state"] == "reconnecting"
    prof_v6 = build_profile("esk_hub_v1", vb_config=cfg_v6)
    assert prof_v6.preview_url == "http://[::1]:8099/preview/cam-0.jpg"
    assert prof_v6.live_url == "http://[::1]:8099/live/cam-0"
    cfg_vb = build_vb_config({"profile": "vb_default", "device_id": "vb-01", "mqtt_host": "127.0.0.1", "labels_json": '{"0":"box"}'})
    vbd = build_profile("vb_default", vb_config=cfg_vb,
                        client_factory=lambda *a, **kw: clients_vb.append(FakeMqttClient(*a, **kw)) or clients_vb[-1])
    vbd.connect()
    clients_vb[0].simulate_connect()
    assert vbd.mqtt.flush(timeout=1.0)
    assert vbd.labels == {"0": "box"}
    cfg_vb["app"]["options"]["labels"] = {}
    vbd.on_config_reload(cfg_vb)
    assert vbd.labels == {}
    vbd.shutdown()
    assert json.loads(clients_vb[0].published[-1][1])["online"] is False
    assert build_profile("edge_security_v1", vb_config=build_vb_config({"profile": "edge_security_v1"})).name == "esk_hub_v1"

    class DummyParking(OutputProfile):
        name = "parking_test_hook"
        def connect(self): pass
        def emit_frame(self, ctx): return []
        def shutdown(self): pass

    register_profile("parking_test_hook", lambda **kw: DummyParking())
    assert build_profile("parking_test_hook", vb_config=cfg_vb).name == "parking_test_hook"


def test_mqtt_transient_failed_gen_purges_before_offline_eviction():
    clients = []
    pub = BoundedMqttPublisher(
        host="127.0.0.1", max_queue=2, max_queue_bytes=128,
        client_factory=lambda *a, **kw: clients.append(FakeMqttClient(*a, **kw)) or clients[-1],
    )
    pub.connect()
    cli = clients[0]
    try:
        cli.simulate_connect()
        cli.fail_on_call = {1}
        cli.block_event = threading.Event()
        cli.entered_publish.clear()
        assert pub.publish("t", b"STALE_1", qos=0, queue_offline=False) is True
        assert cli.entered_publish.wait(timeout=1.0)
        assert pub.publish("t", b"STALE_2", qos=0, queue_offline=False) is True
        cli.block_event.set()
        deadline = time.monotonic() + 1.0
        while pub.dropped < 2 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert pub.dropped == 2
        # Queue has full capacity (2) again because STALE_2 was purged when STALE_1 failed.
        assert pub.publish("t", b"OFF_1", qos=1, queue_offline=True) is True
        assert pub.publish("t", b"OFF_2", qos=1, queue_offline=True) is True
        assert pub.dropped == 2
        cli.fail_on_call.clear()
        cli.simulate_connect()
        assert pub.flush(timeout=1.0)
        assert [p[1] for p in cli.published] == [b"OFF_1", b"OFF_2"]
    finally:
        pub.disconnect()


def test_mqtt_transient_cannot_cross_reconnect_generation():
    class ConnObj:
        def __init__(self, name):
            self.name, self.published = name, []
        def publish(self, topic, data, retain=False, qos=0):
            self.published.append((topic, data, qos, retain))

    class ConnAwareClient:
        def __init__(self, *a, on_connect=None, **kw):
            self.on_connect = on_connect
            self._lock = threading.Lock()
            self._conn = ConnObj("conn1")
            self._gen = 1
        def subscribe(self, topic, qos=0): pass
        def connect(self, blocking=False): pass
        def _drop(self, conn):
            with self._lock:
                if self._conn is conn:
                    self._conn = None
        def disconnect(self): pass

    clients = []
    pub = BoundedMqttPublisher(
        host="127.0.0.1", max_queue=4, max_queue_bytes=128,
        client_factory=lambda *a, **kw: clients.append(ConnAwareClient(*a, **kw)) or clients[-1],
    )
    pub.connect()
    cli = clients[0]
    conn2 = ConnObj("conn2")
    orig_send = pub._send_now
    swapped = threading.Event()

    def racing_send(topic, data, qos=0, retain=False, expected_conn=None, expected_client_gen=-1, *, is_goodbye=False):
        if data == b"OLD_T" and not swapped.is_set():
            swapped.set()
            # Reconnect replaces _conn BEFORE _handle_connect even runs!
            with cli._lock:
                cli._conn = conn2
        return orig_send(topic, data, qos, retain, expected_conn, expected_client_gen, is_goodbye=is_goodbye)

    pub._send_now = racing_send
    try:
        cli.on_connect(cli)
        assert pub.publish("t", b"OLD_T", qos=0, queue_offline=False) is True
        deadline = time.monotonic() + 1.0
        while pub.dropped < 1 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert swapped.is_set() and pub.dropped == 1
        assert conn2.published == []
        cli.on_connect(cli)
        assert pub.publish("t", b"NEW_T", qos=0, queue_offline=False) is True
        assert pub.flush(timeout=1.0)
        assert [p[1] for p in conn2.published] == [b"NEW_T"]
    finally:
        pub.disconnect()

    # FakeMqttClient without _conn: _tx_lock serializes transient publish against _handle_connect.
    fakes = []
    pub2 = BoundedMqttPublisher(
        host="127.0.0.1", max_queue=4, max_queue_bytes=128,
        client_factory=lambda *a, **kw: fakes.append(FakeMqttClient(*a, **kw)) or fakes[-1],
    )
    pub2.connect()
    fcli = fakes[0]
    try:
        fcli.block_event = threading.Event()
        fcli.entered_publish.clear()
        fcli.simulate_connect()
        gen_before = pub2._conn_gen
        assert pub2.publish("t", b"TRANS", qos=0, queue_offline=False) is True
        assert fcli.entered_publish.wait(timeout=1.0)
        reconnected = threading.Event()
        t = threading.Thread(target=lambda: (fcli.simulate_connect(), reconnected.set()))
        t.start()
        assert reconnected.wait(timeout=0.05) is False
        assert pub2._conn_gen == gen_before
        fcli.block_event.set()
        t.join(timeout=1.0)
        assert reconnected.is_set() and pub2._conn_gen == gen_before + 1
    finally:
        pub2.disconnect()


def test_mqtt_unconfirmed_goodbye_aborts_real_client_without_disconnect():
    import socket

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]
    state = {"conns": 0, "packets": [], "eof": threading.Event()}

    def broker():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                break
            state["conns"] += 1
            conn.settimeout(2.0)
            try:
                while True:
                    hdr = conn.recv(1)
                    if not hdr:
                        break
                    rem = conn.recv(1)
                    if not rem:
                        break
                    n = rem[0]
                    body = b""
                    while len(body) < n:
                        chunk = conn.recv(n - len(body))
                        if not chunk:
                            break
                        body += chunk
                    state["packets"].append(hdr[0])
                    if (hdr[0] >> 4) == 1:  # CONNECT
                        conn.sendall(b"\x20\x02\x00\x00")
                    elif (hdr[0] >> 4) == 8:  # SUBSCRIBE
                        conn.sendall(b"\x90\x03" + body[:2] + b"\x00")
            except OSError:
                pass
            finally:
                state["eof"].set()
                conn.close()

    bt = threading.Thread(target=broker, daemon=True)
    bt.start()
    pub = BoundedMqttPublisher(host="127.0.0.1", port=port, client_id="vg-abort-test", keepalive=10)
    gate = threading.Event()
    entered_hold = threading.Event()
    orig_send = pub._send_now

    def gated_send(topic, data, qos=0, retain=False, expected_conn=None, expected_client_gen=-1, *, is_goodbye=False):
        if data == b"HOLD":
            entered_hold.set()
            gate.wait(timeout=2.0)
        return orig_send(topic, data, qos, retain, expected_conn, expected_client_gen, is_goodbye=is_goodbye)

    pub._send_now = gated_send
    try:
        pub.connect()
        deadline = time.monotonic() + 2.0
        while not pub._client.is_connected() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert pub._client.is_connected()
        assert pub.publish("t", b"HOLD", qos=1) is True
        assert entered_hold.wait(timeout=1.0)
        pub.mark_closing()
        assert pub.publish("status", b'{"online":false}', qos=1, retain=True, queue_offline=False, allow_closing=True, is_goodbye=True) is True
        pub.disconnect(timeout=0.05)
        assert state["eof"].wait(timeout=1.0)
        assert 0xE0 not in state["packets"]
        assert pub._client._stop.is_set() is True
        assert pub._client._conn is None
        assert pub._client._thread is None
        assert state["conns"] == 1
    finally:
        gate.set()
        if pub._worker is not None:
            pub._worker.join(timeout=1.0)
        srv.close()
        bt.join(timeout=1.0)


def test_mqtt_mixed_transient_and_offline_failure_preserves_offline_events():
    for mq, mb, a, s, b in ((2, 128, b"OFF1", b"STALE", b"OFF2"), (10, 12, b"123456", b"SSSSSS", b"ABCDEF")):
        clients = []
        pub = BoundedMqttPublisher(
            host="127.0.0.1", max_queue=mq, max_queue_bytes=mb,
            client_factory=lambda *ar, **kw: clients.append(FakeMqttClient(*ar, **kw)) or clients[-1],
        )
        pub.connect()
        cli = clients[0]
        try:
            cli.simulate_connect()
            cli.fail_on_call = {1}
            cli.block_event = threading.Event()
            cli.entered_publish.clear()
            assert pub.publish("t", a, qos=1, queue_offline=True) is True
            assert cli.entered_publish.wait(timeout=1.0)
            assert pub.publish("t", s, qos=0, queue_offline=False) is True
            assert pub.publish("t", b, qos=1, queue_offline=True) is True
            cli.block_event.set()
            deadline = time.monotonic() + 1.0
            while pub.dropped < 1 and time.monotonic() < deadline:
                time.sleep(0.005)
            assert pub.dropped == 1
            with pub._cond:
                assert [it[1] for it in pub._queue] == [a, b]
            cli.fail_on_call.clear()
            cli.simulate_connect()
            assert pub.flush(timeout=1.0)
            assert [p[1] for p in cli.published] == [a, b]
        finally:
            pub.disconnect()


def test_mqtt_failed_goodbye_publish_never_sends_disconnect_packet():
    from kit.adapters.mqtt_sink import _MqttConnection

    ops = []

    class FaultySock:
        def __init__(self):
            self.fail_publish = True
        def sendall(self, data):
            ops.append(data)
            if self.fail_publish and (data[0] >> 4) == 3:
                self.fail_publish = False
                raise TimeoutError("simulated PUBLISH timeout")
        def shutdown(self, how):
            ops.append(("shutdown", how))
        def close(self):
            ops.append("close")

    class ClientStub:
        def __init__(self, *a, on_connect=None, **kw):
            self.on_connect = on_connect
            self._lock = threading.Lock()
            self._lifecycle = threading.Lock()
            self._stop = threading.Event()
            self._connected = threading.Event()
            self._connected.set()
            self._gen = 1
            self._thread = None
            conn = _MqttConnection("127.0.0.1", 1883, client_id="g")
            conn._sock = FaultySock()
            self._conn = conn
        def subscribe(self, topic, qos=0): pass
        def connect(self, blocking=False): pass
        def _drop(self, conn):
            with self._lock:
                if self._conn is conn:
                    self._conn = None
            conn.close()
        def disconnect(self):
            ops.append("graceful_disconnect")

    clients = []
    pub = BoundedMqttPublisher(
        host="127.0.0.1", will_topic="status", will_payload=b'{"online":false}',
        max_queue=4, max_queue_bytes=128,
        client_factory=lambda *a, **kw: clients.append(ClientStub(*a, **kw)) or clients[-1],
    )
    pub.connect()
    cli = clients[0]
    try:
        cli.on_connect(cli)
        pub.mark_closing()
        assert pub.publish("status", b'{"online":false}', qos=1, retain=True, queue_offline=False, allow_closing=True, is_goodbye=True) is True
        deadline = time.monotonic() + 1.0
        while pub.dropped < 1 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert pub.dropped == 1
        assert pub._goodbye_sent is False
        pub.disconnect(timeout=0.2)
        assert b"\xe0\x00" not in ops
        assert "graceful_disconnect" not in ops
        assert any(isinstance(op, tuple) and op[0] == "shutdown" for op in ops)
        assert "close" in ops
        assert cli._stop.is_set() is True and cli._conn is None
    finally:
        pub.disconnect()


def test_mqtt_r7_reader_drop_and_prior_failure_never_send_disconnect():
    from kit.adapters.mqtt_sink import _MqttConnection

    def _run_case(mode: str):
        ops = []
        entered_pub = threading.Event()
        release_pub = threading.Event()
        drop_waiting_lock = threading.Event()
        drop_tid: list[int] = []

        class NotifyingLock:
            def __init__(self):
                self._inner = threading.Lock()
            def acquire(self, blocking=True, timeout=-1):
                if threading.get_ident() in drop_tid:
                    drop_waiting_lock.set()
                return self._inner.acquire(blocking, timeout)
            def release(self):
                return self._inner.release()
            def __enter__(self):
                self.acquire()
                return self
            def __exit__(self, *exc):
                self.release()

        class FaultySock:
            def __init__(self):
                self.failed = False
            def sendall(self, data):
                ops.append(data)
                if not self.failed and (data[0] >> 4) == 3:
                    self.failed = True
                    entered_pub.set()
                    release_pub.wait(timeout=1.0)
                    raise TimeoutError("simulated publish timeout")
            def shutdown(self, how):
                ops.append(("shutdown", how))
            def close(self):
                ops.append("close")

        class ClientStub:
            def __init__(self, *a, on_connect=None, **kw):
                self.on_connect = on_connect
                self._lock = threading.Lock()
                self._lifecycle = threading.Lock()
                self._stop = threading.Event()
                self._connected = threading.Event()
                self._connected.set()
                self._gen = 1
                self._thread = None
                conn = _MqttConnection("127.0.0.1", 1883, client_id=mode)
                conn._send_lock = NotifyingLock()
                conn._sock = FaultySock()
                self._conn = conn
            def subscribe(self, topic, qos=0): pass
            def connect(self, blocking=False): pass
            def publish(self, topic, payload, qos=0, retain=False):
                with self._lock:
                    conn = self._conn
                if conn is None:
                    return False
                try:
                    conn.publish(topic, bytes(payload), retain=retain, qos=qos)
                    return True
                except Exception:
                    self._drop(conn)
                    return False
            def _drop(self, conn):
                with self._lock:
                    if self._conn is conn:
                        self._conn = None
                        self._connected.clear()
                conn.close()
            def disconnect(self):
                ops.append("graceful_disconnect")

        clients = []
        pub = BoundedMqttPublisher(
            host="127.0.0.1", will_topic="status", will_payload=b'{"online":false}',
            max_queue=4, max_queue_bytes=128,
            client_factory=lambda *a, **kw: clients.append(ClientStub(*a, **kw)) or clients[-1],
        )
        pub.connect()
        cli = clients[0]
        conn = cli._conn
        try:
            cli.on_connect(cli)
            if mode == "reader_during_goodbye":
                pub.mark_closing()
                assert pub.publish("status", b'{"online":false}', qos=1, retain=True, queue_offline=False, allow_closing=True, is_goodbye=True) is True
                assert entered_pub.wait(timeout=1.0)
                rt = threading.Thread(target=lambda: (drop_tid.append(threading.get_ident()), cli._drop(conn)))
                rt.start()
                assert drop_waiting_lock.wait(timeout=1.0)
                release_pub.set()
                rt.join(timeout=1.0)
            elif mode == "drop_before_closing":
                # R8-M1 + R9-m4: deterministically prove reader entered _send_lock wait BEFORE mark_closing().
                assert pub.publish("t", b"PRIOR", qos=1, queue_offline=True) is True
                assert entered_pub.wait(timeout=1.0)
                rt = threading.Thread(target=lambda: (drop_tid.append(threading.get_ident()), cli._drop(conn)))
                rt.start()
                assert drop_waiting_lock.wait(timeout=1.0)
                pub.mark_closing()
                assert pub.publish("status", b'{"online":false}', qos=1, retain=True, queue_offline=False, allow_closing=True, is_goodbye=True) is True
                release_pub.set()
                rt.join(timeout=1.0)
            else:
                q_off = mode == "offline_before_goodbye"
                assert pub.publish("t", b"PRIOR", qos=1, queue_offline=q_off) is True
                assert entered_pub.wait(timeout=1.0)
                pub.mark_closing()
                assert pub.publish("status", b'{"online":false}', qos=1, retain=True, queue_offline=False, allow_closing=True, is_goodbye=True) is True
                release_pub.set()
            deadline = time.monotonic() + 1.0
            while pub._connected and time.monotonic() < deadline:
                time.sleep(0.005)
            pub.disconnect(timeout=0.2)
            assert b"\xe0\x00" not in ops, f"{mode}: sent DISCONNECT: {ops!r}"
            assert "graceful_disconnect" not in ops
            assert pub._goodbye_sent is False
            assert any(isinstance(op, tuple) and op[0] == "shutdown" for op in ops)
            assert "close" in ops
        finally:
            release_pub.set()
            pub.disconnect()

    for m in ("reader_during_goodbye", "drop_before_closing", "offline_before_goodbye", "transient_before_goodbye"):
        _run_case(m)


def test_esk_device_snapshots_never_evict_durable_events(monkeypatch):
    import preview_server
    big_jpeg = b"\xff\xd8" + (b"\x01" * (200 * 1024 - 4)) + b"\xff\xd9"
    monkeypatch.setattr(preview_server, "encode_jpeg", lambda rgb, max_bytes=204800: big_jpeg)
    clients = []
    store = FrameStore()
    store.put(np.full((64, 64, 3), 90, dtype=np.uint8))
    cfg = build_vb_config({"profile": "esk_device_v1", "device_id": "sec-burst", "mqtt_host": "127.0.0.1"})
    dev = build_profile("esk_device_v1", vb_config=cfg, frame_store=store,
                        client_factory=lambda *a, **kw: clients.append(FakeMqttClient(*a, **kw)) or clients[-1])
    dev.connect()
    cli = clients[0]
    try:
        cli.block_event = threading.Event()
        cli.entered_publish.clear()
        cli.simulate_connect()
        assert dev.mqtt.flush(timeout=0.05) is False
        assert cli.entered_publish.wait(timeout=1.0)
        events = [
            {"type": "zone_enter", "track_id": i + 1, "fields": {"zone_id": "Z1", "class_id": 0, "score": 0.9}}
            for i in range(21)
        ]
        tracks = [{"track_id": i + 1, "frame_norm": [0.5, 0.5, 0.1, 0.2]} for i in range(21)]
        out = dev.emit_frame(_ctx(tracks=tracks, events=events))
        assert len(out) == 21
        expected_eids = [p["event_id"] for _t, p in out]
        with dev.mqtt._cond:
            assert dev.mqtt._queued_bytes <= dev.mqtt.max_queue_bytes
            queued_events = [json.loads(it[1])["event_id"] for it in dev.mqtt._queue if "/events/" in it[0]]
            assert queued_events == expected_eids
        cli.block_event.set()
        assert dev.mqtt.flush(timeout=2.0)
        pub_events = [json.loads(p[1])["event_id"] for p in cli.published if "/events/" in p[0]]
        pub_snaps = [p[0] for p in cli.published if "/snapshot/" in p[0]]
        assert pub_events == expected_eids
        assert 1 <= len(pub_snaps) <= 20
        # R15-M2: offline heartbeats must never accumulate or evict durable events.
        cli.connected = False
        with dev.mqtt._cond:
            dev.mqtt._connected = False
        dev.mqtt.publish(dev.topic_events, b'{"keep":1}', qos=1, retain=False, queue_offline=True)
        for _ in range(260):
            dev.publish_status(online=True)
        with dev.mqtt._cond:
            assert [it[1] for it in dev.mqtt._queue] == [b'{"keep":1}']
    finally:
        if cli.block_event is not None:
            cli.block_event.set()
        dev.shutdown()


def test_saturated_queue_reconnect_retries_online_status_for_all_profiles(monkeypatch):
    for profile_name in ("esk_hub_v1", "esk_device_v1", "vb_default"):
        # R18-m2: disabled MQTT skips periodic status construction completely.
        health_hits = []
        dis_cfg = build_vb_config({"profile": profile_name, "device_id": f"dis-{profile_name}", "mqtt_host": ""})
        dis_prof = build_profile(profile_name, vb_config=dis_cfg, health_fn=lambda: health_hits.append(1) or {"fps": 0.0, "decode": "sw", "backend": "rknn", "fallback_active": False})
        for _ in range(10):
            dis_prof.publish_status_if_due()
        assert health_hits == []

        clients = []
        cfg = build_vb_config({"profile": profile_name, "device_id": f"sat-{profile_name}", "mqtt_host": "127.0.0.1", "status_interval": 300})
        prof = build_profile(profile_name, vb_config=cfg,
                             client_factory=lambda *a, **kw: clients.append(FakeMqttClient(*a, **kw)) or clients[-1])
        cli = clients[0]
        try:
            # R19-m2: verify publish_status_if_due() retries immediately at monotonic uptime 0.25s (< 300s) after failed enqueue.
            orig_latest = prof.mqtt.publish_status_latest
            latest_calls = []
            monkeypatch.setattr(time, "monotonic", lambda: 0.25)
            prof.mqtt.publish_status_latest = lambda *a, **kw: False
            prof.publish_status(online=True)
            assert prof._last_status == float("-inf")
            prof.mqtt.publish_status_latest = lambda *a, **kw: (latest_calls.append(1), True)[1]
            prof.publish_status_if_due()
            assert len(latest_calls) == 1
            prof.publish_status_if_due()
            assert len(latest_calls) == 1
            prof.mqtt.publish_status_latest = orig_latest
            monkeypatch.undo()

            # R19-m1: fill all 256 durable slots + populate pending status + inject transient BEFORE starting worker thread.
            for i in range(256):
                assert prof.mqtt.publish("evt/t", f"{i}".encode(), qos=1, retain=False, queue_offline=True) is True
            cli.simulate_connect()
            with prof.mqtt._cond:
                assert prof.mqtt._pending_status is not None
                assert len(prof.mqtt._queue) == 256
            assert prof.mqtt.publish("trans/t", b"drop-me", qos=0, retain=False, queue_offline=False) is False
            with prof.mqtt._cond:
                assert prof.mqtt._pending_status is not None
                assert len(prof.mqtt._queue) == 256
            prof.connect()
            assert prof.mqtt.flush(timeout=2.0)
            dur = [p for p in cli.published if p[0] == "evt/t"]
            statuses = [json.loads(p[1]) for p in cli.published if p[0] == prof.topic_status]
            assert len(dur) == 256
            assert any(s.get("online") is True for s in statuses)
        finally:
            monkeypatch.undo()
            prof.shutdown()


def test_parking_state_ordering_recovery_and_rollover_portable(tmp_path, monkeypatch):
    """Portable (no native .so / external checkout required) parking contract & durability tests."""
    import profiles.parking as parking_mod
    from config_checks import ConfigError

    monkeypatch.setenv("APPMGR_APPDATA_DIR", str(tmp_path / "appdata"))
    day_box = {"d": "2026-12-23"}
    mono_box = {"t": 10.0}
    last_frame = {"t": 10.0}
    monkeypatch.setattr(time, "monotonic", lambda: mono_box["t"])
    lc_an = json.dumps([{"name": "line_cross", "config": {"lines": [{"id": "gate", "a": [0.0, 0.5], "b": [1.0, 0.5]}]}}])
    pc_cfg = build_vb_config({
        "profile": "parking_counting_v1", "site_id": "lot-a", "stream_id": "gate-1",
        "mqtt_host": "127.0.0.1", "capacity": 10, "initial_occupancy": 2,
        "entry_direction": "backward", "analyzers_json": lc_an,
    })

    # M4 + M10: default state_dir persists inside appdata/<app>/parking-state/<site>/<stream>.
    clients = []
    prof = build_profile(
        "parking_counting_v1", vb_config=pc_cfg, today_fn=lambda: day_box["d"],
        client_factory=lambda *a, **kw: clients.append(FakeMqttClient(*a, **kw)) or clients[-1],
    )
    assert prof._state_dir == (tmp_path / "appdata" / "vision-generic" / "parking-state" / "lot-a" / "gate-1").resolve()

    # M5: failed seq.json write must NOT advance _reserved or mutate occupancy.
    orig_write = parking_mod._atomic_write_json
    fail_once = {"hit": False}

    def _boom_write(path, data, *, root):
        if Path(path).name == "seq.json" and not fail_once["hit"]:
            fail_once["hit"] = True
            raise OSError("disk full")
        return orig_write(path, data, root=root)

    monkeypatch.setattr(parking_mod, "_atomic_write_json", _boom_write)
    with pytest.raises(OSError, match="disk full"):
        prof.emit_frame(_ctx(seq=1, t=10.0, events=[
            {"type": "line_cross", "track_id": 1, "fields": {"direction": "backward", "class_id": 2, "score": 0.9}},
        ]))
    assert prof._seq._reserved == 0 and prof._seq._seq == 0 and prof.occupancy == 2
    monkeypatch.setattr(parking_mod, "_atomic_write_json", orig_write)

    # M6: reconnect boot snapshot enqueues FIFO behind offline events (strictly increasing seq!).
    prof.connect()
    cli = clients[0]
    prof.emit_frame(_ctx(seq=2, t=10.1, events=[
        {"type": "line_cross", "track_id": 2, "fields": {"direction": "backward", "class_id": 2, "score": 0.9}},
    ]))
    cli.simulate_connect()
    assert prof.mqtt.flush(timeout=1.0)
    seqs = [json.loads(p[1])["seq"] for p in cli.published]
    # Event 1 (retained across disk-full error!) + Event 2 + reconnect boot = [0,1,2,3,4], occ=4.
    assert seqs == [0, 1, 2, 3, 4] and prof.occupancy == 4

    # m1: midnight rollover fires on heartbeat even with no frames arriving.
    day_box["d"] = "2026-12-24"
    prof.publish_status_if_due()
    assert prof.mqtt.flush(timeout=1.0)
    roll = json.loads(cli.published[-1][1])
    assert roll["reason"] == "daily_rollover" and roll["in_today"] == 0 and roll["occupancy"] == 4
    prof.shutdown()

    # M9 + M10: corrupt seq.json / list JSON / partial occupancy / wrong site_id fail closed.
    seq_file = prof._state_dir / "seq.json"
    seq_file.write_text("[1,2,3]", encoding="utf-8")
    with pytest.raises(ConfigError, match="JSON object"):
        build_profile("parking_counting_v1", vb_config=pc_cfg)
    seq_file.write_text(json.dumps({"site_id": "other-site", "camera_id": "gate-1", "reserved": 64}), encoding="utf-8")
    with pytest.raises(ConfigError, match="identity mismatch"):
        build_profile("parking_counting_v1", vb_config=pc_cfg)
    seq_file.write_text(json.dumps({"site_id": "lot-a", "camera_id": "gate-1", "reserved": 64}), encoding="utf-8")
    occ_file = prof._state_dir / "occupancy.json"
    occ_file.write_text(json.dumps({"site_id": "lot-a", "camera_id": "gate-1", "occupancy": 5, "in_today": -1, "out_today": 0, "day": "2026-12-24"}), encoding="utf-8")
    with pytest.raises(ConfigError, match="in_today"):
        build_profile("parking_counting_v1", vb_config=pc_cfg)
    occ_file.write_text(json.dumps({"site_id": "lot-a", "camera_id": "gate-1", "occupancy": 5, "in_today": 1, "out_today": 0, "day": "2026-12-24"}), encoding="utf-8")

    # R2-B1 + R3-B1: occupancy.json without seq.json fails closed for BOTH counting AND slots profiles.
    seq_file.unlink()
    with pytest.raises(ConfigError, match="without seq.json"):
        build_profile("parking_counting_v1", vb_config=pc_cfg)
    ps_same_cfg = build_vb_config({
        "profile": "parking_slots_v1", "site_id": "lot-a", "stream_id": "gate-1",
        "analyzers_json": json.dumps([{"name": "slot_coverage", "config": {"slots": [{"id": "s1", "polygon": [[0.1, 0.2], [0.5, 0.2], [0.5, 0.8], [0.1, 0.8]]}]}}]),
    })
    with pytest.raises(ConfigError, match="without seq.json"):
        build_profile("parking_slots_v1", vb_config=ps_same_cfg)
    seq_file.write_text(json.dumps({"site_id": "lot-a", "camera_id": "gate-1", "reserved": 64}), encoding="utf-8")

    # R2-M5: failed seq.json write on midnight rollover leaves day/in_today intact so next heartbeat retries.
    day_box["d"] = "2026-12-25"
    prof_r = build_profile(
        "parking_counting_v1", vb_config=pc_cfg, today_fn=lambda: day_box["d"],
        client_factory=lambda *a, **kw: clients.append(FakeMqttClient(*a, **kw)) or clients[-1],
    )
    prof_r._seq._seq = prof_r._seq._reserved  # exhaust reservation
    prof_r.connect()
    clients[-1].simulate_connect()
    prof_r.mqtt.flush(timeout=1.0)
    # After connect boot (which ran rollover if day differed) set day forward to 2026-12-26 cleanly:
    day_box["d"] = "2026-12-26"
    prof_r._seq._seq = prof_r._seq._reserved
    prof_r.in_today = 7
    def _fail_seq(path, data, *, root):
        if Path(path).name == "seq.json":
            raise OSError("seq disk full")
        return orig_write(path, data, root=root)
    monkeypatch.setattr(parking_mod, "_atomic_write_json", _fail_seq)
    with pytest.raises(OSError, match="seq disk full"):
        prof_r.publish_status_if_due()
    # Failed seq.json write leaves persisted day="2026-12-24" and in_today=7 intact!
    assert prof_r.day == "2026-12-24" and prof_r.in_today == 7
    monkeypatch.setattr(parking_mod, "_atomic_write_json", orig_write)
    prof_r.publish_status_if_due()
    assert prof_r.mqtt.flush(timeout=1.0)
    assert prof_r.day == "2026-12-26" and prof_r.in_today == 0
    assert json.loads(clients[-1].published[-1][1])["reason"] == "daily_rollover"

    # R2-M7: failed occupancy.json write on crossing leaves in-memory counters untouched.
    occ_before = prof_r.occupancy
    def _fail_occ(path, data, *, root):
        if Path(path).name == "occupancy.json":
            raise OSError("occ disk full")
        return orig_write(path, data, root=root)
    monkeypatch.setattr(parking_mod, "_atomic_write_json", _fail_occ)
    with pytest.raises(OSError, match="occ disk full"):
        prof_r.emit_frame(_ctx(seq=99, t=15.0, events=[
            {"type": "line_cross", "track_id": 5, "fields": {"direction": "backward", "class_id": 2, "score": 0.9}},
        ]))
    assert prof_r.occupancy == occ_before and prof_r.in_today == 0
    monkeypatch.setattr(parking_mod, "_atomic_write_json", orig_write)
    # R3-M6: dir fsync failure after os.replace reconciles memory with visible disk state (no double count).
    orig_fsync_dir = parking_mod._fsync_dir
    def _boom_dir_fsync(directory):
        raise OSError(5, "EIO dir fsync")
    occ_pre_eio = prof_r.occupancy
    monkeypatch.setattr(parking_mod, "_fsync_dir", _boom_dir_fsync)
    with pytest.raises(OSError, match="EIO dir fsync"):
        prof_r.emit_frame(_ctx(seq=100, t=15.1, events=[
            {"type": "line_cross", "track_id": 6, "fields": {"direction": "backward", "class_id": 2, "score": 0.9}},
        ]))
    assert prof_r.occupancy == occ_pre_eio + 1
    assert json.loads((prof_r._state_dir / "occupancy.json").read_text(encoding="utf-8"))["occupancy"] == occ_pre_eio + 1
    # Pending event 99 was committed/popped (never double-counted); event 100 stays safely queued for retry.
    assert len(prof_r._pending) == 1 and prof_r._pending[0][2]["track_id"] == 6
    monkeypatch.setattr(parking_mod, "_fsync_dir", orig_fsync_dir)
    prof_r.publish_status_if_due()
    assert prof_r.occupancy == occ_pre_eio + 2 and len(prof_r._pending) == 0
    # R4-M2: 257th pending crossing raises ENOSPC explicitly instead of silently evicting oldest event.
    monkeypatch.setattr(parking_mod, "_atomic_write_json", _fail_occ)
    for idx in range(256):
        with pytest.raises(OSError, match="occ disk full"):
            prof_r.emit_frame(_ctx(seq=200 + idx, t=20.0 + idx * 0.1, events=[
                {"type": "line_cross", "track_id": 200 + idx, "fields": {"direction": "backward", "class_id": 2, "score": 0.9}},
            ]))
    with pytest.raises(OSError, match="queue full"):
        prof_r.emit_frame(_ctx(seq=500, t=50.0, events=[
            {"type": "line_cross", "track_id": 500, "fields": {"direction": "backward", "class_id": 2, "score": 0.9}},
        ]))
    assert len(prof_r._pending) == 256 and prof_r.pending_overflow_count == 1
    assert prof_r._pending[0][2]["track_id"] == 200  # oldest event preserved!
    monkeypatch.setattr(parking_mod, "_atomic_write_json", orig_write)
    prof_r.shutdown()

    # R4-M3 + R5-M1: Dec 23 23:59:59.999 wall_ms crossing processed after midnight on Dec 24 credits Dec 23, then rolls Dec 24 to 0.
    import datetime as _dt
    day_m3 = {"d": "2026-12-23"}
    dec23_end_ms = int(_dt.datetime(2026, 12, 23, 23, 59, 59, 999000).timestamp() * 1000)
    m3_clients = []
    pc_m3 = build_vb_config({
        "profile": "parking_counting_v1", "site_id": "lot-m3", "stream_id": "gate-m3",
        "mqtt_host": "127.0.0.1", "capacity": 10, "initial_occupancy": 0,
        "entry_direction": "backward", "analyzers_json": lc_an,
    })
    prof_m3 = build_profile(
        "parking_counting_v1", vb_config=pc_m3, today_fn=lambda: day_m3["d"],
        client_factory=lambda *a, **kw: m3_clients.append(FakeMqttClient(*a, **kw)) or m3_clients[-1],
    )
    prof_m3.connect()
    m3_clients[0].simulate_connect()
    dec23_ctx = FrameContext(
        frame_id=1, src_w=1280, src_h=720, wall_ms=dec23_end_ms, t_mono_s=1.0,
        inference_ms=10.0, pipeline_ms=12.0, detections=[], tracks=[], removed=[],
        events=[{"type": "line_cross", "track_id": 1, "fields": {"direction": "backward", "class_id": 2, "score": 0.9}}],
        states={}, health={},
    )
    day_m3["d"] = "2026-12-24"  # pipeline finished just after midnight!
    prof_m3.emit_frame(dec23_ctx)
    assert prof_m3.mqtt.flush(timeout=1.0)
    msgs_m3 = [json.loads(p[1]) for p in m3_clients[0].published]
    occ_cross = [m for m in msgs_m3 if m.get("reason") == "crossing"][-1]
    occ_roll = [m for m in msgs_m3 if m.get("reason") == "daily_rollover"][-1]
    assert occ_cross["in_today"] == 1 and occ_cross["occupancy"] == 1
    assert occ_roll["in_today"] == 0 and occ_roll["occupancy"] == 1
    # R6-m2: rollover timestamp uses processing day, not previous frame's Dec 23 timestamp.
    assert occ_roll["ts"] != dec23_end_ms
    prof_m3.shutdown()

    # R6-M1: heartbeat-first midnight rollover keeps Dec 24 in_today=0 when Dec 23 crossing finishes late.
    day_hb = {"d": "2026-12-23"}
    hb_clients = []
    pc_hb = build_vb_config({
        "profile": "parking_counting_v1", "site_id": "lot-hb", "stream_id": "gate-hb",
        "mqtt_host": "127.0.0.1", "capacity": 10, "initial_occupancy": 0,
        "entry_direction": "backward", "analyzers_json": lc_an,
    })
    prof_hb = build_profile(
        "parking_counting_v1", vb_config=pc_hb, today_fn=lambda: day_hb["d"],
        client_factory=lambda *a, **kw: hb_clients.append(FakeMqttClient(*a, **kw)) or hb_clients[-1],
    )
    prof_hb.connect()
    hb_clients[0].simulate_connect()
    day_hb["d"] = "2026-12-24"
    prof_hb.publish_status_if_due()  # heartbeat advances self.day to Dec 24 first
    prof_hb.emit_frame(dec23_ctx)    # delayed Dec 23 crossing arrives after rollover
    assert prof_hb.day == "2026-12-24" and prof_hb.occupancy == 1 and prof_hb.in_today == 0
    prof_hb.shutdown()

    # Different site_id with same stream_id gets isolated directory & starts fresh at initial_occupancy.
    pc_site_b = build_vb_config({
        "profile": "parking_counting_v1", "site_id": "lot-b", "stream_id": "gate-1",
        "initial_occupancy": 0, "analyzers_json": lc_an,
    })
    prof_b = build_profile("parking_counting_v1", vb_config=pc_site_b)
    assert prof_b.occupancy == 0 and prof_b._state_dir != prof._state_dir
    prof_b.shutdown()

    # B3 + M7: frame-first recovery restores unchanged occupied slot; unknown_after_s uses last_frame_mono_fn directly.
    slot_an = json.dumps([{"name": "slot_coverage", "config": {
        "slots": [{"id": "s1", "polygon": [[0.1, 0.2], [0.5, 0.2], [0.5, 0.8], [0.1, 0.8]]}],
    }}])
    ps_cfg = build_vb_config({
        "profile": "parking_slots_v1", "site_id": "lot-a", "stream_id": "bay-1",
        "mqtt_host": "127.0.0.1", "unknown_after_s": 1.0, "analyzers_json": slot_an,
    })
    s_clients = []
    prof_sl = build_profile(
        "parking_slots_v1", vb_config=ps_cfg,
        stream_state_fn=lambda: "running",  # simulates app.py still reporting "running" during 5s grace
        last_frame_mono_fn=lambda: last_frame["t"],
        client_factory=lambda *a, **kw: s_clients.append(FakeMqttClient(*a, **kw)) or s_clients[-1],
    )
    prof_sl.connect()
    scli = s_clients[0]
    scli.simulate_connect()
    out1 = prof_sl.emit_frame(_ctx(seq=1, t=10.0, events=[
        {"type": "slot_change", "fields": {"slot_id": "s1", "state": "occupied", "coverage": 0.8}},
    ]))
    assert out1[0][1]["occupied"] == 1
    mono_box["t"] = 11.2  # 1.2s after last_frame even while stream_state_fn() says "running"
    prof_sl.publish_status_if_due()
    assert prof_sl.mqtt.flush(timeout=1.0)
    assert json.loads(scli.published[-1][1])["stream_ok"] is False
    # Resume with NO slot_change event: emit_frame() must still restore s1=occupied & publish!
    # R2-M6: failed seq.json write during stale/recovery transition must NOT consume the transition.
    last_frame["t"] = mono_box["t"] = 12.0
    prof_sl._seq._seq = prof_sl._seq._reserved
    def _fail_slot_seq(path, data, *, root):
        if Path(path).name == "seq.json":
            raise OSError("slot seq disk full")
        return orig_write(path, data, root=root)
    monkeypatch.setattr(parking_mod, "_atomic_write_json", _fail_slot_seq)
    with pytest.raises(OSError, match="slot seq disk full"):
        prof_sl.emit_frame(_ctx(seq=2, t=12.0, events=[]))
    assert prof_sl._stream_ok is False and prof_sl._saved_states is not None
    monkeypatch.setattr(parking_mod, "_atomic_write_json", orig_write)
    # R3-M5 + R3-m1: native slot_change lost during failed seq write is retained in _pending_updates
    # and emitted on next event-free frame; recovery reports restored slot ID in changed[].
    rec = prof_sl.emit_frame(_ctx(seq=2, t=12.0, events=[]))
    assert len(rec) == 1 and rec[0][1]["stream_ok"] is True and rec[0][1]["occupied"] == 1
    assert rec[0][1]["changed"] == ["s1"]
    assert rec[0][1]["slots"][0]["state"] == "occupied" and rec[0][1]["slots"][0]["cover"] == 0.8
    prof_sl._seq._seq = prof_sl._seq._reserved
    monkeypatch.setattr(parking_mod, "_atomic_write_json", _fail_slot_seq)
    with pytest.raises(OSError, match="slot seq disk full"):
        prof_sl.emit_frame(_ctx(seq=3, t=12.1, events=[
            {"type": "slot_change", "fields": {"slot_id": "s1", "state": "free", "coverage": 0.0}},
        ]))
    monkeypatch.setattr(parking_mod, "_atomic_write_json", orig_write)
    retried = prof_sl.emit_frame(_ctx(seq=4, t=12.2, events=[]))
    assert len(retried) == 1 and retried[0][1]["free"] == 1 and retried[0][1]["changed"] == ["s1"]
    prof_sl.shutdown()


def test_parking_counting_and_slots_native_and_contracts(tmp_path, monkeypatch):
    park_val = _load_validator(
        "PARKING_VALIDATOR",
        "/home/harvest/project/edge-parking-vision/contracts/validate_payload.py",
        "parking_validate",
    )
    from vb_algo_ctypes import VbPipeline, load_library
    try:
        load_library()
    except OSError as exc:
        pytest.skip(f"bundled libvb_algo_c.so unavailable on this host arch: {exc}")

    monkeypatch.setenv("APPMGR_APPDATA_DIR", str(tmp_path / "appdata"))
    # 1) parking_counting_v1 over native libvb_algo_c line_cross + rollover + persistence.
    import datetime as _dt
    day_box = {"d": _dt.date.fromtimestamp(1700000000).isoformat()}
    state_dir = "custom-park"
    lc_an = json.dumps([{"name": "line_cross", "config": {
        "lines": [{"id": "gate", "a": [0.0, 0.5], "b": [1.0, 0.5]}],
        "min_track_frames": 3, "segment_margin": 0.0,
    }}])
    pc_cfg = build_vb_config({
        "profile": "parking_counting_v1", "site_id": "lot-a", "stream_id": "gate-1",
        "mqtt_host": "127.0.0.1", "capacity": 20, "initial_occupancy": 2,
        "entry_direction": "backward", "state_dir": state_dir, "analyzers_json": lc_an,
    })
    clients = []
    prof_cnt = build_profile(
        "parking_counting_v1", vb_config=pc_cfg, today_fn=lambda: day_box["d"],
        client_factory=lambda *a, **kw: clients.append(FakeMqttClient(*a, **kw)) or clients[-1],
    )
    prof_cnt.connect()
    cli = clients[0]
    cli.simulate_connect()
    assert prof_cnt.mqtt.flush(timeout=1.0)
    boot_occ = json.loads(cli.published[0][1])
    assert boot_occ["reason"] == "boot" and boot_occ["occupancy"] == 2
    assert park_val.validate("occupancy", boot_occ) == []

    pipe_lc = VbPipeline(pc_cfg)
    try:
        emitted = []
        # Vehicle (class 2 = car) bottom-center moves 0.42 -> 0.46 -> 0.54 (backward => entry_direction="in").
        # Non-vehicle (class 0 = person) crosses too and must be filtered out by line_cross.classes=[2,3,5,7].
        for i, cy in enumerate((0.32, 0.36, 0.44)):
            dets = [
                {"cx": 0.5, "cy": cy, "w": 0.2, "h": 0.2, "score": 0.91, "class_id": 2},
                {"cx": 0.2, "cy": cy, "w": 0.1, "h": 0.2, "score": 0.95, "class_id": 0},
            ]
            res = pipe_lc.step(seq=i + 1, wall_ms=1700000000000 + i * 100, t_mono_s=i * 0.1,
                               src_w=640, src_h=640, model_w=640, model_h=640, detections=dets)
            emitted.extend(prof_cnt.emit_frame(_ctx(seq=i + 1, t=i * 0.1, events=res["events"])))
        assert len(emitted) == 2
        cross_topic, cross_msg = emitted[0]
        occ_topic, occ_msg = emitted[1]
        assert cross_topic == "lot-a/parking/gate-1/crossing"
        assert occ_topic == "lot-a/parking/gate-1/occupancy"
        assert cross_msg["direction"] == "in" and cross_msg["vehicle_class"] == "car"
        assert cross_msg["occupancy_after"] == 3 and cross_msg["free_after"] == 17
        assert occ_msg["in_today"] == 1 and occ_msg["out_today"] == 0 and occ_msg["reason"] == "crossing"
        assert park_val.validate("crossing", cross_msg) == []
        assert park_val.validate("occupancy", occ_msg) == []
        # Rollover resets daily counters while keeping occupancy.
        day_box["d"] = "2026-12-24"
        roll = prof_cnt.emit_frame(_ctx(seq=4, t=1.0, events=[]))
        assert len(roll) == 1 and roll[0][1]["reason"] == "daily_rollover"
        assert roll[0][1]["occupancy"] == 3 and roll[0][1]["in_today"] == 0
        assert park_val.validate("occupancy", roll[0][1]) == []
        # Guard against malformed bool class_id / NaN score.
        assert prof_cnt.emit_frame(_ctx(seq=5, t=1.1, events=[
            {"type": "line_cross", "track_id": 9, "fields": {"direction": "forward", "class_id": True, "score": 0.9}},
        ])) == []
        nan_out = prof_cnt.emit_frame(_ctx(seq=6, t=1.2, events=[
            {"type": "line_cross", "track_id": 10, "fields": {"direction": "forward", "class_id": 7, "score": float("nan")}},
        ]))
        assert nan_out[0][1]["vehicle_class"] == "truck" and nan_out[0][1]["confidence"] == 0.0
        assert park_val.validate("crossing", nan_out[0][1]) == []
    finally:
        pipe_lc.close()
        prof_cnt.shutdown()

    # Restart restores persisted occupancy & high-water seq.
    prof_cnt2 = build_profile("parking_counting_v1", vb_config=pc_cfg, today_fn=lambda: day_box["d"])
    assert prof_cnt2.occupancy == 2  # 3 - 1 truck out
    assert prof_cnt2._seq.next() >= 64
    prof_cnt2.shutdown()

    # 2) parking_slots_v1 over native libvb_algo_c slot_coverage + unknown_after_s stall/restore.
    slot_an = json.dumps([{"name": "slot_coverage", "config": {
        "occupied_ratio": 0.35, "free_ratio": 0.15, "hold_s": 0.0,
        "slots": [{"id": "s1", "polygon": [[0.1, 0.2], [0.5, 0.2], [0.5, 0.8], [0.1, 0.8]]}],
    }}])
    ps_cfg = build_vb_config({
        "profile": "parking_slots_v1", "site_id": "lot-a", "stream_id": "bay-1",
        "mqtt_host": "127.0.0.1", "unknown_after_s": 1.0, "analyzers_json": slot_an,
    })
    s_clients, st_box, mono_box = [], {"s": "running"}, {"t": 10.0}
    monkeypatch.setattr(time, "monotonic", lambda: mono_box["t"])
    prof_sl = build_profile(
        "parking_slots_v1", vb_config=ps_cfg, stream_state_fn=lambda: st_box["s"],
        client_factory=lambda *a, **kw: s_clients.append(FakeMqttClient(*a, **kw)) or s_clients[-1],
    )
    prof_sl.connect()
    scli = s_clients[0]
    scli.simulate_connect()
    assert prof_sl.mqtt.flush(timeout=1.0)
    assert park_val.validate("slots", json.loads(scli.published[0][1])) == []

    pipe_sl = VbPipeline(ps_cfg)
    try:
        r_occ = pipe_sl.step(
            seq=1, wall_ms=1700000001000.0, t_mono_s=10.0, src_w=640, src_h=640, model_w=640, model_h=640,
            detections=[{"cx": 0.3, "cy": 0.5, "w": 0.4, "h": 0.6, "score": 0.9, "class_id": 2}],
        )
        out_occ = prof_sl.emit_frame(_ctx(seq=1, t=10.0, events=r_occ["events"]))
        assert len(out_occ) == 1
        assert out_occ[0][0] == "lot-a/parking/bay-1/slots"
        assert out_occ[0][1]["occupied"] == 1 and out_occ[0][1]["changed"] == ["s1"]
        assert park_val.validate("slots", out_occ[0][1]) == []
        # Stall beyond unknown_after_s marks stream_ok=False & slot unknown; recovery restores occupied.
        st_box["s"] = "reconnecting"
        prof_sl.publish_status_if_due()
        mono_box["t"] = 11.5
        prof_sl.publish_status_if_due()
        assert prof_sl.mqtt.flush(timeout=1.0)
        stale_msg = json.loads(scli.published[-1][1])
        assert stale_msg["stream_ok"] is False and stale_msg["unknown"] == 1
        assert park_val.validate("slots", stale_msg) == []
        st_box["s"] = "running"
        mono_box["t"] = 12.0
        prof_sl.publish_status_if_due()
        assert prof_sl.mqtt.flush(timeout=1.0)
        rec_msg = json.loads(scli.published[-1][1])
        assert rec_msg["stream_ok"] is True and rec_msg["occupied"] == 1
        assert park_val.validate("slots", rec_msg) == []
        # Unknown slot_id event is ignored; non-finite coverage is clamped to 0.0.
        assert prof_sl.emit_frame(_ctx(seq=2, t=12.1, events=[
            {"type": "slot_change", "fields": {"slot_id": "rogue", "state": "occupied", "coverage": 0.9}},
        ])) == []
        r_free = pipe_sl.step(seq=2, wall_ms=1700000002000.0, t_mono_s=12.2, src_w=640, src_h=640, model_w=640, model_h=640, detections=[])
        out_free = prof_sl.emit_frame(_ctx(seq=2, t=12.2, events=r_free["events"]))
        assert len(out_free) == 1 and out_free[0][1]["free"] == 1
        assert park_val.validate("slots", out_free[0][1]) == []
    finally:
        pipe_sl.close()
        prof_sl.shutdown()
