"""Offline unit tests for `kit.adapters.reliable_upload`."""
from __future__ import annotations

import errno
import hashlib
import os
import random
import threading
import time
from pathlib import Path

import pytest

from kit.adapters import reliable_upload as RU
from kit.adapters.reliable_upload import (
    ReliableUploadQueue,
    UploadItem,
    default_upload_queue_dir,
)
from kit.errors import ConfigurationError, InputValidationError, TransportError


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self._now = start
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, delta: float) -> None:
        with self._lock:
            self._now += delta


def test_default_upload_queue_dir_respects_appdata_env(monkeypatch, tmp_path):
    """R2 B02 regression: reject whitespace-padded '..' / '.' and path escapes before any FS touch."""
    monkeypatch.setenv("APPMGR_APPDATA_DIR", str(tmp_path))
    assert default_upload_queue_dir("my-alert-app") == (tmp_path / "my-alert-app" / "upload-queue").resolve()
    for bad in ("", " ", ".", " . ", "..", " .. ", "a/b", "a\\b", "bad\x00name"):
        with pytest.raises(ConfigurationError):
            default_upload_queue_dir(bad)
        with pytest.raises(ConfigurationError):
            default_upload_queue_dir("my-alert-app", bad)


def test_atomic_persistence_survives_restart_with_attachment(tmp_path):
    qdir = tmp_path / "alerts" / "queue"
    jpeg = b"\xff\xd8\xff\xe0" + b"fake-jpeg-data" * 32 + b"\xff\xd9"

    q1 = ReliableUploadQueue(qdir)
    id1 = q1.enqueue(
        {"event": "fall", "confidence": 0.94},
        attachment=jpeg,
        attachment_name="frame-1.jpg",
        attachment_content_type="image/jpeg",
        priority=10,
    )
    id2 = q1.enqueue({"event": "heartbeat"}, priority=0)
    assert id1 is not None and id2 is not None
    assert q1.pending_count == 2 and q1.pending_bytes > len(jpeg)

    delivered: list[UploadItem] = []
    q2 = ReliableUploadQueue(qdir, sender=delivered.append)
    assert q2.pending_count == 2 and q2.pending_bytes == q1.pending_bytes

    assert q2.process_one() is True
    assert q2.process_one() is True
    assert q2.process_one() is False
    assert q2.pending_count == 0 and q2.pending_bytes == 0

    assert [item.item_id for item in delivered] == [id1, id2]
    assert delivered[0].payload == {"event": "fall", "confidence": 0.94}
    assert delivered[0].attachment == jpeg
    assert delivered[0].attachment_sha256 == hashlib.sha256(jpeg).hexdigest()
    assert delivered[1].attachment is None
    assert [p.name for p in qdir.iterdir() if p.name != "corrupt"] == []


def test_transient_io_error_preserves_valid_alerts_instead_of_quarantining(monkeypatch, tmp_path):
    """B04 regression: EIO during delivery read MUST NOT quarantine or drop a valid alert."""
    qdir = tmp_path / "queue"
    clock = _FakeClock(start=100.0)
    q = ReliableUploadQueue(qdir, base_backoff_sec=2.0, jitter_ratio=0.0, clock=clock)
    item_id = q.enqueue({"event": "critical"}, attachment=b"jpeg-payload", priority=10)
    assert item_id is not None

    orig_read_bytes = Path.read_bytes
    injected = {"fail": True}

    def flaky_read(self: Path):
        if injected["fail"] and self.name.endswith(".blob"):
            injected["fail"] = False
            raise OSError(errno.EIO, "transient I/O error")
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", flaky_read)

    delivered: list[UploadItem] = []
    assert q.process_one(sender=delivered.append) is False
    # Record MUST still be on disk and accounted for, NOT quarantined.
    assert q.pending_count == 1
    assert q.stats()["corrupt_quarantined"] == 0
    assert list(qdir.glob(f"*-{item_id}.json"))
    assert list(qdir.glob(f"*-{item_id}.blob"))

    # Before backoff expires, not retried; after backoff expires, recovers cleanly.
    assert q.process_one(sender=delivered.append) is False
    clock.advance(2.5)
    assert q.process_one(sender=delivered.append) is True
    assert [i.item_id for i in delivered] == [item_id]
    assert delivered[0].attachment == b"jpeg-payload"


def test_corrupt_entries_quarantined_within_bounded_quarantine_budget(tmp_path):
    """M12 regression: corrupt/ files are quarantined without blocking and pruned to max_quarantine_bytes."""
    qdir = tmp_path / "queue"
    q1 = ReliableUploadQueue(qdir)
    good_id = q1.enqueue({"event": "healthy"}, attachment=b"good-img", priority=5)
    tampered_id = q1.enqueue({"event": "tampered"}, attachment=b"orig-img" * 20, priority=5)
    assert good_id is not None and tampered_id is not None

    (qdir / ".pending-deadbeef.tmp").write_bytes(b"half written")
    (qdir / "00000000000000000099-00000000-0000-4000-8000-000000000099.json").write_bytes(b"{corrupt json")
    (qdir / "00000000000000000098-00000000-0000-4000-8000-000000000098.blob").write_bytes(b"O" * 120)
    for blob in qdir.glob(f"*-{tampered_id}.blob"):
        blob.write_bytes(b"X" * len(b"orig-img" * 20))

    delivered: list[UploadItem] = []
    q2 = ReliableUploadQueue(qdir, sender=delivered.append, max_quarantine_bytes=150)
    assert q2.pending_count == 1
    assert q2.stats()["corrupt_quarantined"] >= 3
    assert q2.stats()["quarantine_bytes"] <= 150
    assert not (qdir / ".pending-deadbeef.tmp").exists()

    assert q2.process_one() is True
    assert [i.item_id for i in delivered] == [good_id]


def test_chmod_failure_on_startup_does_not_orphan_valid_attachment(monkeypatch, tmp_path):
    """M11 regression: os.chmod failure must not cause valid .blob to be quarantined."""
    qdir = tmp_path / "queue"
    q1 = ReliableUploadQueue(qdir)
    item_id = q1.enqueue({"ok": True}, attachment=b"valid-jpeg", priority=5)
    assert item_id is not None

    orig_chmod = os.chmod

    def fail_file_chmod(path, mode, *a, **kw):
        if str(path).endswith((".json", ".blob")):
            raise OSError(errno.EPERM, "chmod blocked")
        return orig_chmod(path, mode, *a, **kw)

    monkeypatch.setattr(os, "chmod", fail_file_chmod)
    delivered: list[UploadItem] = []
    q2 = ReliableUploadQueue(qdir, sender=delivered.append)
    assert q2.pending_count == 1
    assert q2.stats()["corrupt_quarantined"] == 0
    assert q2.process_one() is True
    assert delivered[0].attachment == b"valid-jpeg"


def test_payload_rejects_non_string_keys_and_non_finite_floats(tmp_path):
    """M10 regression: non-string dict keys and NaN/Inf rejected before hashing."""
    q = ReliableUploadQueue(tmp_path / "q")
    with pytest.raises(InputValidationError):
        q.enqueue({"metrics": {2: 1, 10: 1}})
    with pytest.raises(InputValidationError):
        q.enqueue({"score": float("nan")})
    with pytest.raises(InputValidationError):
        q.enqueue({"score": float("inf")})


def test_enqueue_crash_boundary_and_partial_eviction_recovery(monkeypatch, tmp_path):
    """M09/m08 regression: interrupted write leaves no orphans; failed victim unlink preserves committed item."""
    qdir = tmp_path / "q"
    q = ReliableUploadQueue(qdir, max_items=2, max_bytes=1024 * 1024)
    id1 = q.enqueue({"k": "1"}, attachment=b"img1", priority=1)
    id2 = q.enqueue({"k": "2"}, attachment=b"img2", priority=1)
    assert id1 is not None and id2 is not None

    # 1. Fail os.replace on json write -> blob cleaned up, existing records untouched.
    orig_replace = os.replace

    def fail_json_replace(src, dst):
        if str(dst).endswith(".json"):
            raise OSError(errno.ENOSPC, "disk full")
        return orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_json_replace)
    with pytest.raises(TransportError) as err:
        q.enqueue({"k": "3"}, attachment=b"img3", priority=5)
    assert err.value.code == "storage_full"
    assert sorted(q._records.keys()) == sorted([id1, id2])
    monkeypatch.setattr(os, "replace", orig_replace)

    # 2. Succeed persisting id3, fail unlinking victim id1 -> id1 retired, subsequent admission blocked until cleanup!
    orig_unlink = Path.unlink

    def fail_victim_unlink(self: Path, *a, **kw):
        if id1 in self.name:
            raise OSError(errno.EACCES, "cannot unlink victim")
        return orig_unlink(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", fail_victim_unlink)
    id3 = q.enqueue({"k": "3"}, attachment=b"img3", priority=5)
    assert id3 is not None
    assert q.stats()["cleanup_pending"] == 1
    assert q.pending_count == 2  # only non-retired id2 & id3
    # Further admission while retired victim still consumes capacity MUST be refused (bounded growth!).
    assert q.enqueue({"k": "4"}, attachment=b"img4", priority=5) is None
    monkeypatch.setattr(Path, "unlink", orig_unlink)

    # Reopening reconciles cleanly to max_items=2, preserving highest-priority id3 + newest id2.
    q_reopen = ReliableUploadQueue(qdir, max_items=2, max_bytes=1024 * 1024)
    assert sorted(q_reopen._records.keys()) == sorted([id3, id2])


def test_delivered_item_with_metadata_unlink_failure_is_never_resent(monkeypatch, tmp_path):
    """R2 M04 regression: failed unlink after sender() succeeds retires item without duplicate sends."""
    clock = _FakeClock(start=100.0)
    qdir = tmp_path / "q"
    q = ReliableUploadQueue(qdir, base_backoff_sec=1.0, jitter_ratio=0.0, clock=clock)
    item_id = q.enqueue({"alert": "smoke"}, attachment=b"img", priority=10)
    assert item_id is not None

    orig_unlink = Path.unlink
    block_unlink = {"active": True}

    def flaky_unlink(self: Path, *a, **kw):
        if block_unlink["active"] and item_id in self.name:
            raise OSError(errno.EACCES, "transient unlink failure")
        return orig_unlink(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    sent_ids: list[str] = []

    assert q.process_one(sender=lambda item: sent_ids.append(item.item_id)) is True
    assert sent_ids == [item_id]
    assert q.stats()["cleanup_pending"] == 1
    assert q.pending_count == 0

    # Advancing clock and calling process_one retries ONLY local deletion, NEVER re-calls sender!
    clock.advance(5.0)
    assert q.process_one(sender=lambda item: sent_ids.append(item.item_id)) is False
    assert sent_ids == [item_id]  # ZERO duplicate sends!

    # Once filesystem recovers, retirement finishes cleanly.
    block_unlink["active"] = False
    clock.advance(10.0)
    assert q.process_one(sender=lambda item: sent_ids.append(item.item_id)) is False
    assert sent_ids == [item_id]
    assert q.stats()["cleanup_pending"] == 0
    assert list(qdir.glob("*.json")) == []


def test_lowering_max_attachment_bytes_preserves_valid_existing_records(tmp_path):
    """R2 M06 regression: smaller max_attachment_bytes on restart must NOT corrupt existing valid records."""
    qdir = tmp_path / "q"
    q1 = ReliableUploadQueue(qdir, max_attachment_bytes=1024)
    item_id = q1.enqueue({"ok": True}, attachment=b"x" * 200, priority=5)
    assert item_id is not None

    delivered: list[UploadItem] = []
    q2 = ReliableUploadQueue(qdir, sender=delivered.append, max_attachment_bytes=50)
    assert q2.pending_count == 1
    assert q2.stats()["corrupt_quarantined"] == 0
    assert q2.process_one() is True
    assert delivered[0].item_id == item_id and len(delivered[0].attachment or b"") == 200


def test_mutating_nested_payload_after_enqueue_cannot_corrupt_checksum(tmp_path):
    """R2 M07 regression: private immutable snapshot prevents caller mutation from breaking SHA-256."""
    qdir = tmp_path / "q"
    q = ReliableUploadQueue(qdir)
    nested = {"inner": [1, 2]}
    payload = {"nested": nested}
    item_id = q.enqueue(payload)
    nested["inner"].append(999)
    assert item_id is not None

    delivered: list[UploadItem] = []
    q2 = ReliableUploadQueue(qdir, sender=delivered.append)
    assert q2.pending_count == 1
    assert q2.process_one() is True
    assert delivered[0].payload == {"nested": {"inner": [1, 2]}}


def test_symlinked_quarantine_dir_is_not_followed_and_startup_prunes_items(tmp_path):
    """R2 M08 regression: symlinked corrupt/ is never followed; startup prunes excess quarantine items."""
    qdir = tmp_path / "q"
    qdir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (qdir / "corrupt").symlink_to(outside)
    (qdir / "bad.json").write_bytes(b"{bad")

    q = ReliableUploadQueue(qdir)
    assert q.stats()["corrupt_quarantined"] == 1
    assert list(outside.iterdir()) == []  # symlink target untouched!

    # Regular corrupt/ dir with 5 zero-byte files pruned to max_quarantine_items=2 on startup.
    qdir2 = tmp_path / "q2"
    cdir = qdir2 / "corrupt"
    cdir.mkdir(parents=True)
    for i in range(5):
        (cdir / f"zero-{i}.json").write_bytes(b"")
    ReliableUploadQueue(qdir2, max_quarantine_items=2)
    assert len(list(cdir.iterdir())) == 2


def test_startup_eviction_stops_on_unlink_failure_preserving_higher_priority(monkeypatch, tmp_path):
    """R3-B01 regression: failing to delete low-priority victim at startup MUST NOT delete higher-priority alert."""
    qdir = tmp_path / "q"
    q1 = ReliableUploadQueue(qdir, max_items=5)
    low_id = q1.enqueue({"k": "low"}, priority=1)
    high_id = q1.enqueue({"k": "high"}, priority=10)
    assert low_id is not None and high_id is not None

    orig_unlink = Path.unlink

    def fail_low_unlink(self: Path, *a, **kw):
        if low_id in self.name:
            raise OSError(errno.EACCES, "cannot unlink low priority")
        return orig_unlink(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", fail_low_unlink)
    q2 = ReliableUploadQueue(qdir, max_items=1)
    # Higher-priority alert MUST survive intact; low-priority is retired (cleanup pending), evicted counted once.
    assert high_id in q2._records and not q2._records[high_id].retired
    assert q2._records[low_id].retired is True
    assert q2.stats()["evicted"] == 1

    monkeypatch.setattr(Path, "unlink", orig_unlink)
    delivered: list[str] = []
    assert q2.process_one(sender=lambda item: delivered.append(item.item_id)) is True
    assert delivered == [high_id]
    assert q2.stats()["evicted"] == 1  # deferred cleanup did not double- or under-count


def test_startup_eviction_stops_on_attachment_unlink_failure_preserving_higher_priority(monkeypatch, tmp_path):
    """R4 B01 regression: failing to unlink low-priority .blob must NOT continue evicting higher-priority alerts."""
    qdir = tmp_path / "q"
    q1 = ReliableUploadQueue(qdir, max_bytes=10000)
    low_id = q1.enqueue({"k": "low"}, attachment=b"L" * 1500, priority=1)
    high_id = q1.enqueue({"k": "high"}, priority=10)
    assert low_id is not None and high_id is not None

    orig_unlink = Path.unlink

    def fail_low_blob_unlink(self: Path, *a, **kw):
        if low_id in self.name and self.name.endswith(".blob"):
            raise OSError(errno.EACCES, "cannot unlink low blob")
        return orig_unlink(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", fail_low_blob_unlink)
    q2 = ReliableUploadQueue(qdir, max_bytes=1600)
    # Higher-priority alert MUST survive even though low_id's blob stayed unreclaimed!
    assert high_id in q2._records
    assert q2.pending_count == 1
    assert q2.stats()["evicted"] == 1
    assert q2.stats()["unreclaimed_bytes"] == 1500
    monkeypatch.setattr(Path, "unlink", orig_unlink)


def test_failed_temp_rollback_and_transient_stat_error_recover_cleanly(monkeypatch, tmp_path):
    """R4 M02/M03 regression: failed temp unlink is accounted; transient lstat failure recovers once FS returns."""
    qdir = tmp_path / "q"
    q = ReliableUploadQueue(qdir, max_bytes=1024 * 1024)

    orig_replace = os.replace
    orig_unlink = Path.unlink

    def fail_replace_and_tmp_unlink(src, dst):
        raise OSError(errno.ENOSPC, "disk full")

    def fail_tmp_unlink(self: Path, *a, **kw):
        if self.name.startswith(".pending-"):
            raise OSError(errno.EACCES, "cannot unlink tmp")
        return orig_unlink(self, *a, **kw)

    monkeypatch.setattr(os, "replace", fail_replace_and_tmp_unlink)
    monkeypatch.setattr(Path, "unlink", fail_tmp_unlink)
    with pytest.raises(TransportError):
        q.enqueue({"k": "x"}, attachment=b"A" * 900, priority=5)
    assert q.stats()["unreclaimed_bytes"] == 900
    monkeypatch.setattr(os, "replace", orig_replace)
    monkeypatch.setattr(Path, "unlink", orig_unlink)

    # Now simulate a transient startup unlink + lstat failure on a stray temp file, then restore FS.
    qdir2 = tmp_path / "q2"
    qdir2.mkdir()
    stray = qdir2 / ".pending-deadbeef.tmp"
    stray.write_bytes(b"stray")

    orig_lstat = Path.lstat
    blocked = {"on": True}

    def flaky_unlink(self: Path, *a, **kw):
        if blocked["on"] and self.name == stray.name:
            raise OSError(errno.EIO, "transient io")
        return orig_unlink(self, *a, **kw)

    def flaky_lstat(self: Path):
        if blocked["on"] and self.name == stray.name:
            raise OSError(errno.EIO, "transient stat io")
        return orig_lstat(self)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    monkeypatch.setattr(Path, "lstat", flaky_lstat)
    q2 = ReliableUploadQueue(qdir2)
    # While unknown path cannot be reconciled, admission is paused safely.
    assert q2.enqueue({"k": "blocked"}) is None
    # Once filesystem recovers, retry clears unknown path and admission succeeds!
    blocked["on"] = False
    assert q2.enqueue({"k": "recovered"}) is not None
    assert q2.pending_count == 1


def test_rollback_unlink_failure_is_accounted_in_occupied_bytes(monkeypatch, tmp_path):
    """R3-M03 regression: failed rollback unlink after metadata error stays accounted in occupied_bytes."""
    qdir = tmp_path / "q"
    q = ReliableUploadQueue(qdir, max_bytes=1024 * 1024)

    orig_replace = os.replace
    orig_unlink = Path.unlink

    def fail_json_replace(src, dst):
        if str(dst).endswith(".json"):
            raise OSError(errno.ENOSPC, "disk full")
        return orig_replace(src, dst)

    def fail_blob_unlink(self: Path, *a, **kw):
        if self.name.endswith(".blob"):
            raise OSError(errno.EACCES, "blob unlink blocked")
        return orig_unlink(self, *a, **kw)

    monkeypatch.setattr(os, "replace", fail_json_replace)
    monkeypatch.setattr(Path, "unlink", fail_blob_unlink)
    with pytest.raises(TransportError):
        q.enqueue({"k": "x"}, attachment=b"A" * 900, priority=5)
    assert q.stats()["unreclaimed_bytes"] == 900
    assert q.stats()["occupied_bytes"] == 900


def test_deeply_nested_malformed_metadata_is_quarantined_without_crashing(tmp_path):
    """R3-M04 regression: 1500-deep nested JSON triggers RecursionError -> quarantined as corrupt."""
    qdir = tmp_path / "q"
    q1 = ReliableUploadQueue(qdir)
    good_id = q1.enqueue({"ok": True}, priority=5)
    assert good_id is not None

    deep_json = ("[" * 1500) + ("]" * 1500)
    (qdir / "00000000000000000099-00000000-0000-4000-8000-000000000099.json").write_text(deep_json)

    delivered: list[str] = []
    q2 = ReliableUploadQueue(qdir, sender=lambda item: delivered.append(item.item_id))
    assert q2.pending_count == 1
    assert q2.stats()["corrupt_quarantined"] == 1
    assert q2.process_one() is True
    assert delivered == [good_id]


def test_priority_eviction_verifies_exact_fifo_surviving_ids(tmp_path):
    """m08 regression: assert exact surviving IDs immediately after each eviction step."""
    q = ReliableUploadQueue(tmp_path / "q", max_items=3, max_bytes=1024 * 1024)

    low1 = q.enqueue({"k": "low1"}, priority=1)
    high1 = q.enqueue({"k": "high1"}, priority=10)
    low2 = q.enqueue({"k": "low2"}, priority=1)
    assert set(q._records) == {low1, high1, low2}

    # Evicts low1 specifically (oldest priority=1), preserving high1 and low2.
    low3 = q.enqueue({"k": "low3"}, priority=1)
    assert set(q._records) == {high1, low2, low3}
    assert q.stats()["evicted"] == 1

    # Evicts low2 specifically.
    high2 = q.enqueue({"k": "high2"}, priority=10)
    assert set(q._records) == {high1, low3, high2}

    # Evicts low3 specifically.
    high3 = q.enqueue({"k": "high3"}, priority=10)
    assert set(q._records) == {high1, high2, high3}

    # Lower-priority item dropped without evicting any high-priority item.
    assert q.enqueue({"k": "low_drop"}, priority=1) is None
    assert set(q._records) == {high1, high2, high3}
    assert q.stats()["dropped_quota"] == 1


def test_per_record_backoff_prevents_starvation_and_worker_enforces_clock(tmp_path):
    """M13/m09 regression: failing alert enters per-record backoff while ready alerts still deliver."""
    clock = _FakeClock(start=500.0)
    rng = random.Random(42)
    qdir = tmp_path / "q"
    q = ReliableUploadQueue(
        qdir,
        base_backoff_sec=2.0,
        max_backoff_sec=10.0,
        jitter_ratio=0.0,
        poll_interval_sec=0.02,
        clock=clock,
        rng=rng,
    )
    poison_id = q.enqueue({"kind": "poison"}, priority=20)
    healthy_id = q.enqueue({"kind": "healthy"}, priority=10)
    assert poison_id is not None and healthy_id is not None

    seen: list[tuple[str, int, float]] = []
    fail_poison = {"count": 2}

    def sender(item: UploadItem) -> None:
        seen.append((item.item_id, item.attempts, clock()))
        if item.item_id == poison_id and fail_poison["count"] > 0:
            fail_poison["count"] -= 1
            raise ConnectionError("poison endpoint down")

    q.start(sender=sender)
    try:
        # Poison fails once (attempt 1 -> backoff 2s); healthy MUST deliver immediately without starving!
        deadline = time.monotonic() + 2.0
        while q.stats()["delivered"] < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert q.stats()["delivered"] == 1
        assert q.pending_count == 1
        assert [s[0] for s in seen] == [poison_id, healthy_id]

        # Advance clock only 1.0s (< 2.0s backoff) -> poison MUST NOT retry early!
        clock.advance(1.0)
        time.sleep(0.06)
        assert len(seen) == 2

        # Advance clock past 2.0s -> poison attempt 2 runs (fails -> backoff 4.0s).
        clock.advance(1.5)
        deadline = time.monotonic() + 2.0
        while len(seen) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert seen[2][0] == poison_id and seen[2][1] == 2

        # Advance only 3.0s (< 4.0s) -> still waiting; advance past 4.0s -> succeeds!
        clock.advance(3.0)
        time.sleep(0.06)
        assert len(seen) == 3

        clock.advance(1.5)
        deadline = time.monotonic() + 2.0
        while q.pending_count > 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert q.pending_count == 0
        assert seen[3][0] == poison_id and seen[3][1] == 3
    finally:
        assert q.stop(timeout=2.0) is True
        assert q.stats()["running"] is False


def test_in_flight_protection_and_worker_waits_without_spinning(tmp_path):
    """M14 regression: worker sleeps on condition instead of busy-looping while manual process_one is in-flight."""
    q = ReliableUploadQueue(tmp_path / "q", max_items=1, max_bytes=1024 * 1024, poll_interval_sec=0.05)
    first_id = q.enqueue({"seq": 1}, attachment=b"img1", priority=1)
    assert first_id is not None

    entered = threading.Event()
    release = threading.Event()
    delivered: list[str] = []

    def slow_sender(item: UploadItem) -> None:
        entered.set()
        assert release.wait(timeout=2.0)
        delivered.append(item.item_id)

    t = threading.Thread(target=lambda: q.process_one(sender=slow_sender))
    t.start()
    assert entered.wait(timeout=2.0)

    # Start background worker while manual process_one holds _in_flight_id; verify worker does not spin.
    orig_process = q.process_one
    worker_calls = {"count": 0}

    def counted_process(*a, **kw):
        worker_calls["count"] += 1
        return orig_process(*a, **kw)

    q.process_one = counted_process  # type: ignore[method-assign]
    q.start(sender=lambda item: delivered.append(item.item_id))
    time.sleep(0.12)
    assert worker_calls["count"] == 0  # worker waited on _cond instead of spinning!
    assert q.enqueue({"seq": 2}, priority=100) is None  # in-flight cannot be evicted

    release.set()
    t.join(timeout=2.0)
    assert q.stop(timeout=2.0) is True
    assert delivered == [first_id]


def test_worker_thread_concurrent_enqueue_delivers_exact_unique_set(tmp_path):
    """m09 regression: verify exact set of all 30 unique (producer, idx) items with zero duplicates."""
    delivered: list[tuple[int, int]] = []
    lock = threading.Lock()
    fail_once = {"flag": True}

    def sender(item: UploadItem) -> None:
        if fail_once["flag"]:
            fail_once["flag"] = False
            raise RuntimeError("transient error")
        with lock:
            delivered.append((item.payload["producer"], item.payload["idx"]))

    with ReliableUploadQueue(
        tmp_path / "q", sender=sender, base_backoff_sec=0.02, max_backoff_sec=0.05, poll_interval_sec=0.02
    ) as q:
        def producer(worker_idx: int) -> None:
            for i in range(10):
                q.enqueue(
                    {"producer": worker_idx, "idx": i},
                    attachment=f"blob-{worker_idx}-{i}".encode(),
                    priority=i % 3,
                )

        threads = [threading.Thread(target=producer, args=(w,)) for w in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        deadline = time.monotonic() + 5.0
        while q.pending_count > 0 and time.monotonic() < deadline:
            time.sleep(0.02)

        assert q.pending_count == 0
        expected = {(w, i) for w in range(3) for i in range(10)}
        assert len(delivered) == 30
        assert set(delivered) == expected
    assert q.stats()["running"] is False


def test_symlink_directory_and_bad_config_rejected(tmp_path):
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link = tmp_path / "symlink"
    link.symlink_to(real_dir)
    with pytest.raises(ConfigurationError):
        ReliableUploadQueue(link)

    for bad in (
        {"max_bytes": 0},
        {"max_items": 0},
        {"max_quarantine_bytes": -1},
        {"base_backoff_sec": 10.0, "max_backoff_sec": 2.0},
        {"jitter_ratio": 1.5},
        {"poll_interval_sec": -1.0},
    ):
        with pytest.raises(ConfigurationError):
            ReliableUploadQueue(tmp_path / "cfg", **bad)
