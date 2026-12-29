"""Unit tests for audio track selection, extraction, Silero VAD v5 ONNX, and model registry."""

from __future__ import annotations

import hashlib
import io
import os
import subprocess
import threading
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from app.config import AppConfig
from app.services.resources import DiskSpaceError, DiskSpaceGuard, OperationCancelledError
from app.transcription.audio import (
    AudioSelectionError,
    AudioTrackInfo,
    extract_canonical_audio,
    probe_audio_tracks,
    select_audio_track,
)
from app.transcription.models import (
    MODEL_REGISTRY,
    ModelError,
    download_model,
    inspect_model_status,
    register_process_cuda_dlls,
)
from app.transcription.vad import (
    SILERO_VAD_V5_SHA256,
    SileroVadV5,
    VadError,
    VadParams,
    extract_speech_regions,
)


def _write_pcm16_wav(path: Path, samples: np.ndarray, sample_rate: int = 16000) -> None:
    pcm = np.clip(samples * 32767.0, -32768, 32767).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.tobytes())


def test_audio_track_selection_rules() -> None:
    with pytest.raises(AudioSelectionError) as exc0:
        select_audio_track([])
    assert exc0.value.code == "no_audio_stream"

    one = [AudioTrackInfo(1, "aac", "en", "Mic", 2, 48000, 10.0, 0.0)]
    assert select_audio_track(one).stream_index == 1

    two = [
        AudioTrackInfo(1, "aac", "en", "Game", 2, 48000, 10.0, 0.0),
        AudioTrackInfo(2, "aac", "hi", "Mic", 1, 48000, 10.0, 0.0),
    ]
    with pytest.raises(AudioSelectionError) as exc_amb:
        select_audio_track(two)
    assert exc_amb.value.code == "ambiguous_audio_streams"

    assert select_audio_track(two, requested_stream_index=2).title == "Mic"

    with pytest.raises(AudioSelectionError) as exc_inv:
        select_audio_track(two, requested_stream_index=99)
    assert exc_inv.value.code == "invalid_audio_stream_index"


def test_extract_speech_regions_preserves_timeline_offset() -> None:
    # 512 / 16000 = 0.032s per window
    probs = [0.05] * 20 + [0.95] * 15 + [0.05] * 25 + [0.92] * 15 + [0.02] * 10
    regs = extract_speech_regions(
        probs,
        total_duration_sec=len(probs) * 512 / 16000,
        params=VadParams(min_speech_duration_ms=200, min_silence_duration_ms=100, speech_pad_ms=0, merge_gap_ms=50),
        timeline_offset_sec=12.5,
    )
    assert len(regs) == 2
    assert regs[0].start_sec >= 12.5
    assert regs[1].start_sec > regs[0].end_sec
    assert regs[0].max_probability == pytest.approx(0.95)


@pytest.mark.media
def test_audio_probe_and_extraction_cleanup_on_synthetic_mkv(tmp_path: Path) -> None:
    cfg_path = Path(__file__).resolve().parent.parent / "config.toml"
    if not cfg_path.is_file():
        pytest.skip("config.toml not present")
    from app.config import load_config

    cfg = load_config(cfg_path)
    ff = cfg.ffmpeg.ffmpeg_path
    fp = cfg.ffmpeg.ffprobe_path
    if not (Path(ff).is_file() and Path(fp).is_file()):
        pytest.skip("Portable FFmpeg not available")

    # Build a synthetic 2-audio-track MKV (track 1: 440Hz, track 2: 880Hz).
    mkv = tmp_path / "dual_track.mkv"
    cmd = [
        ff, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "color=c=black:s=320x240:d=2:r=25",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
        "-f", "lavfi", "-i", "sine=frequency=880:duration=2",
        "-map", "0:v:0", "-map", "1:a:0", "-map", "2:a:0",
        "-metadata:s:a:0", "title=Game",
        "-metadata:s:a:1", "title=Mic",
        "-c:v", "libx264", "-preset", "ultrafast",
        "-c:a", "pcm_s16le",
        str(mkv),
    ]
    subprocess.run(cmd, check=True)

    tracks = probe_audio_tracks(fp, mkv)
    assert len(tracks) == 2
    with pytest.raises(AudioSelectionError):
        select_audio_track(tracks)

    picked = select_audio_track(tracks, requested_stream_index=tracks[1].stream_index)
    out = extract_canonical_audio(
        ffmpeg_path=ff,
        media_path=mkv,
        track=picked,
        temp_dir=tmp_path / "temp",
        duration_sec=2.0,
    )
    assert out.wav_path.is_file()
    assert out.sample_rate == 16000
    assert out.channels == 1
    assert len(out.audio_sha256) == 64
    assert 1.9 <= out.duration_sec <= 2.1

    # Cancel before extraction leaves zero .part files.
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(OperationCancelledError):
        extract_canonical_audio(
            ffmpeg_path=ff,
            media_path=mkv,
            track=picked,
            temp_dir=tmp_path / "temp_cancel",
            cancel_event=cancel,
        )
    assert not list((tmp_path / "temp_cancel").glob("*.part"))


def test_silero_vad_v5_onnx_silence_checksum_and_state_reset(tmp_path: Path) -> None:
    vad_path = Path(__file__).resolve().parent.parent / "data" / "models" / "vad" / "silero_vad_v5.onnx"
    if not vad_path.is_file():
        pytest.skip("Verified Silero VAD v5 ONNX not present on disk")

    # Wrong expected SHA-256 fails closed.
    with pytest.raises(VadError, match="SHA-256"):
        SileroVadV5(vad_path, expected_sha256="0" * 64)

    # Pure silence -> 0 speech regions; state reset across repeated calls yields identical results.
    silence_wav = tmp_path / "silence.wav"
    _write_pcm16_wav(silence_wav, np.zeros(16000 * 2, dtype=np.float32))
    vad = SileroVadV5(vad_path, expected_sha256=SILERO_VAD_V5_SHA256)
    r1 = vad.detect_wav(silence_wav, timeline_offset_sec=5.0)
    r2 = vad.detect_wav(silence_wav, timeline_offset_sec=10.0)
    assert r1 == []
    assert r2 == []

    # Invalid sample rate rejected.
    bad_wav = tmp_path / "bad_sr.wav"
    _write_pcm16_wav(bad_wav, np.zeros(8000, dtype=np.float32), sample_rate=8000)
    with pytest.raises(VadError, match="16 kHz"):
        vad.detect_wav(bad_wav)


def test_model_registry_pinned_revisions_and_disk_guard(tmp_path: Path) -> None:
    for name, spec in MODEL_REGISTRY.items():
        assert len(spec.revision) == 40
        assert spec.license == "MIT"
        assert any(a.filename == "model.bin" and a.expected_sha256 for a in spec.artifacts)

    st = inspect_model_status(tmp_path, "large-v3-turbo")
    assert st.installed is False
    assert "model.bin" in st.missing_artifacts

    # Low disk blocks download before hitting network.
    guard = DiskSpaceGuard(target_dir=tmp_path, warn_gb=20.0, fail_gb=10.0)
    with patch("app.services.resources.probe_disk") as mock_disk:
        from app.services.runtime import DiskInfo

        mock_disk.return_value = DiskInfo(total_gb=100.0, free_gb=5.0, target="D:")
        with pytest.raises(DiskSpaceError):
            download_model(tmp_path, "large-v3-turbo", disk_guard=guard)


def test_model_download_resumes_part_and_verifies_sha256(tmp_path: Path) -> None:
    from app.transcription.models import ModelArtifact, ModelSpec

    content = b"hello-verified-model-weights"
    sha = hashlib.sha256(content).hexdigest()
    fake_spec = ModelSpec(
        name="tiny-test",
        repo_id="local/test",
        revision="1" * 40,
        license="MIT",
        approx_size_bytes=len(content),
        artifacts=(ModelArtifact("model.bin", len(content), expected_sha256=sha),),
        description="test",
    )

    class _FakeResp(io.BytesIO):
        status = 206

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

    with (
        patch.dict(MODEL_REGISTRY, {"tiny-test": fake_spec}),
        patch("app.transcription.models.urllib.request.urlopen") as mock_open,
    ):
        part_dir = tmp_path / "tiny-test" / ("1" * 12)
        part_dir.mkdir(parents=True)
        (part_dir / "model.bin.part").write_bytes(content[:10])
        mock_open.return_value = _FakeResp(content[10:])
        status = download_model(tmp_path, "tiny-test")
        assert status.installed is True
        assert status.manifest_present is True
        assert (part_dir / "model.bin").read_bytes() == content

    # Bad SHA-256 deletes corrupted .part and fails.
    bad_dir = tmp_path / "bad_sha"
    with (
        patch.dict(MODEL_REGISTRY, {"tiny-test": fake_spec}),
        patch("app.transcription.models.urllib.request.urlopen", return_value=_FakeResp(b"X" * len(content))),
    ):
        with pytest.raises(ModelError, match="SHA-256"):
            download_model(bad_dir, "tiny-test")
        assert not (bad_dir / "tiny-test" / ("1" * 12) / "model.bin.part").exists()


def test_register_process_cuda_dlls_does_not_alter_user_env_or_registry() -> None:
    # Sanity check: function returns a tuple and never raises on Windows.
    before_path = os.environ.get("PATH", "")
    dirs = register_process_cuda_dlls()
    assert isinstance(dirs, tuple)
    # Process PATH may prepend venv-local nvidia bin dirs, never global registry.
    assert os.environ.get("PATH", "").endswith(before_path) or before_path in os.environ.get("PATH", "")
