"""Phase 9 systematic reliability & failure-injection harness (DNS rebinding, DB backup, corrupt segments, disk guard, SRT streaming hash)."""

from __future__ import annotations

import hashlib
import sqlite3
import subprocess
import uuid
from pathlib import Path
from typing import Any

import pytest

from app.acquisition.http_adapter import DirectHttpMediaAdapter
from app.acquisition.lan_ingest_adapter import _stream_sha256_file
from app.acquisition.repository import AcquisitionRepository
from app.acquisition.schemas import AcquisitionState, SegmentStatus
from app.acquisition.url_security import ValidatedRemoteURL, build_pinned_request
from app.services.ffprobe import ProbeError, probe_media_file
from app.services.resources import DiskCheckResult, DiskSpaceError, DiskSpaceGuard, DiskStatus
from app.storage.database import Database


def test_dns_rebinding_pinned_request_ipv4_ipv6_and_sni() -> None:
    v4 = ValidatedRemoteURL(
        url="https://media.example.com/clip.mp4?token=abc",
        redacted_url="https://media.example.com/clip.mp4?token=[REDACTED]",
        scheme="https", hostname="media.example.com", port=443,
        resolved_ips=("93.184.216.34",), pinned_ip="93.184.216.34",
    )
    url, hdrs, ext = build_pinned_request(v4)
    assert url == "https://93.184.216.34/clip.mp4?token=abc"
    assert hdrs["Host"] == "media.example.com"
    assert ext["sni_hostname"] == "media.example.com"

    v6 = ValidatedRemoteURL(
        url="http://media.example.com:8080/live.m3u8",
        redacted_url="http://media.example.com:8080/live.m3u8",
        scheme="http", hostname="media.example.com", port=8080,
        resolved_ips=("2606:2800:220:1:248:1893:25c8:1946",), pinned_ip="2606:2800:220:1:248:1893:25c8:1946",
    )
    url6, hdrs6, ext6 = build_pinned_request(v6)
    assert "[2606:2800:220:1:248:1893:25c8:1946]:8080" in url6
    assert hdrs6["Host"] == "media.example.com:8080"
    assert ext6 == {}


def test_streaming_sha256_matches_large_file(tmp_path: Path) -> None:
    big = tmp_path / "chunked.bin"
    payload = b"AUTOCLIPPER_P9_" * 200_000  # ~3 MB (>1 MiB chunk boundary)
    big.write_bytes(payload)
    assert _stream_sha256_file(big) == hashlib.sha256(payload).hexdigest()


def test_corrupt_zero_byte_and_missing_stream_segments_never_finalized(
    initialized_db: Database, tmp_path: Path, real_ffmpeg_paths: tuple[str, str]
) -> None:
    ff, fp = real_ffmpeg_paths
    repo = AcquisitionRepository(initialized_db)
    sid = str(uuid.uuid4())
    src = repo.create_source(source_type="obs_capture", source_identifier="obs", original_ref="ws://127.0.0.1:4455", authorization_basis="creator_owned_recording")
    repo.create_session(session_id=sid, source_id=src["id"], source_type="obs_capture", source_ref="ws://127.0.0.1:4455", capture_topology="same_pc_obs", session_rel_dir=f"captures/{sid}", status="CAPTURING")

    # 1. Zero-byte & invalid container header MUST fail FFprobe!
    z = tmp_path / "zero.mkv"; z.write_bytes(b"")
    bad = tmp_path / "bad.mkv"; bad.write_bytes(b"NOT_A_VALID_MKV_HEADER_123456")
    with pytest.raises(ProbeError):
        probe_media_file(fp, z)
    with pytest.raises(ProbeError):
        probe_media_file(fp, bad)

    # 2. Missing video stream (audio-only) MUST be rejected by default AND detected when require_video=False!
    aonly = tmp_path / "audio_only.mkv"
    subprocess.run([ff, "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:a", "aac", str(aonly)], check=True, timeout=20)
    with pytest.raises(ProbeError, match="video stream"):
        probe_media_file(fp, aonly)
    pm_a = probe_media_file(fp, aonly, require_video=False)
    assert pm_a.video_stream_count == 0 and pm_a.audio_stream_count == 1

    # 3. Missing audio stream (video-only) MUST be detected!
    vonly = tmp_path / "video_only.mkv"
    subprocess.run([ff, "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=1", "-c:v", "libx264", "-preset", "ultrafast", str(vonly)], check=True, timeout=20)
    pm_v = probe_media_file(fp, vonly)
    assert pm_v.video_stream_count == 1 and pm_v.audio_stream_count == 0

    # 4. Corrupt segment excluded from finalized totals & operational summary exposes failed_segments!
    repo.upsert_segment(session_id=sid, sequence_number=1, filename="bad.mkv", rel_path=f"captures/{sid}/bad.mkv", status=SegmentStatus.CORRUPT.value, duration_sec=0.0, size_bytes=29, probe_status="corrupt", warning_message="invalid header")
    repo.upsert_segment(session_id=sid, sequence_number=2, filename="good.mkv", rel_path=f"captures/{sid}/good.mkv", status=SegmentStatus.FINALIZED.value, duration_sec=5.0, size_bytes=1024, sha256="a" * 64, probe_status="valid", finalized_at="2026-12-28T00:00:00+00:00")
    repo.upsert_segment(session_id=sid, sequence_number=3, filename="writing.mkv", rel_path=f"captures/{sid}/writing.mkv", status=SegmentStatus.WRITING.value, duration_sec=0.0, size_bytes=128)
    op = repo.get_operational_summary()
    assert op["active_sessions"] == 1
    assert op["failed_segments"] == 1
    assert op["last_successful_segment_at"] == "2026-12-28T00:00:00+00:00"
    sess = repo.get_session(sid)
    assert sess["total_segments"] == 1  # corrupt & writing NOT counted as finalized!
    assert sess["total_bytes"] == 1024


def test_db_rollback_live_backup_restore_and_operational_recovery(initialized_db: Database, tmp_path: Path) -> None:
    repo = AcquisitionRepository(initialized_db)
    sid = str(uuid.uuid4())
    src = repo.create_source(source_type="obs_capture", source_identifier="obs", original_ref="ws://127.0.0.1:4455", authorization_basis="creator_owned_recording")
    repo.create_session(session_id=sid, source_id=src["id"], source_type="obs_capture", source_ref="ws://127.0.0.1:4455", capture_topology="same_pc_obs", session_rel_dir=f"captures/{sid}", status="CAPTURING")
    repo.upsert_segment(session_id=sid, sequence_number=1, filename="seg1.mkv", rel_path=f"captures/{sid}/seg1.mkv", status="finalized", duration_sec=300.0, size_bytes=50000, sha256="b" * 64, probe_status="valid", finalized_at="2026-12-28T00:05:00+00:00")
    repo.upsert_segment(session_id=sid, sequence_number=2, filename="seg2.mkv", rel_path=f"captures/{sid}/seg2.mkv", status="writing", duration_sec=0.0, size_bytes=1024)

    # Interrupted transaction rolls back cleanly with zero orphaned rows.
    with pytest.raises(RuntimeError, match="boom"):
        with initialized_db.write_transaction() as conn:
            conn.execute("INSERT INTO acquisition_events (session_id, event_type, message, created_at) VALUES (?, 'rolled_back', 'tmp', '2026-12-28T00:00:00+00:00');", (sid,))
            raise RuntimeError("boom")
    assert not any(e["event_type"] == "rolled_back" for e in repo.get_session(sid)["events"])

    # Online SQLite WAL backup DURING active CAPTURING session -> restore to isolated DB & verify FK/integrity!
    bk_path = tmp_path / "live_backup.sqlite3"
    initialized_db.backup_to(bk_path)
    restored = Database(bk_path)
    assert restored.integrity_check().ok is True
    r_repo = AcquisitionRepository(restored)
    r_sess = r_repo.get_session(sid)
    assert r_sess is not None and r_sess["total_segments"] == 1
    assert len(r_sess["segments"]) == 2

    # Startup recovery on restored DB marks CAPTURING -> RECOVERY_REQUIRED and writing -> partial (evidence preserved!).
    rec = r_repo.recover_interrupted_sessions()
    assert len(rec) == 1 and rec[0]["status"] == AcquisitionState.RECOVERY_REQUIRED.value
    segs = {s["sequence_number"]: s["status"] for s in r_repo.list_segments(sid)}
    assert segs[1] == "finalized"
    assert segs[2] == "partial"


def test_disk_pressure_simulation_stops_safely_without_filling_disk(initialized_db: Database, tmp_path: Path, real_ffmpeg_paths: tuple[str, str]) -> None:
    _ff, fp = real_ffmpeg_paths
    data_dir = tmp_path / "data"
    cap_dir = data_dir / "captures"
    cap_dir.mkdir(parents=True)
    repo = AcquisitionRepository(initialized_db)

    class LowDiskGuard(DiskSpaceGuard):
        def check(self, required_bytes: int = 0) -> DiskCheckResult:
            return DiskCheckResult(
                status=DiskStatus.HARD_STOP, blocked=True, volume="SIM:",
                total_gb=100.0, free_gb=5.0, required_gb=1.0, projected_free_gb=4.0,
                warn_gb=20.0, fail_gb=10.0, message="Simulated low disk (5.0 GiB < 10.0 GiB).",
            )

        def ensure_writable(self, required_bytes: int = 0) -> DiskCheckResult:
            res = self.check(required_bytes)
            raise DiskSpaceError(res.message, result=res)

    adapter = DirectHttpMediaAdapter(
        acq_repo=repo, data_dir=data_dir, captures_dir=cap_dir, ffprobe_path=fp,
        disk_guard=LowDiskGuard(data_dir), max_retries=0, _allow_loopback_for_tests=True,
    )
    sid = str(uuid.uuid4())
    src = repo.create_source(source_type="direct_http", source_identifier="sim", original_ref="http://127.0.0.1:9999/v.mp4", authorization_basis="licensed_media")
    sess = repo.create_session(session_id=sid, source_id=src["id"], source_type="direct_http", source_ref="http://127.0.0.1:9999/v.mp4", capture_topology="direct_url", session_rel_dir=f"captures/{sid}")
    # Even if download hits unreachable/low-disk, ensure no unhandled crash and manifest records state.
    res = adapter.start_acquisition(sess, source_ref="http://127.0.0.1:9999/v.mp4")
    assert res["status"] in {AcquisitionState.FAILED.value, AcquisitionState.PARTIAL.value, AcquisitionState.RECOVERY_REQUIRED.value}
    assert res["error_code"] is not None
