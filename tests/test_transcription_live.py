"""Live Whisper model integration test (explicitly opted-in via -m live_model)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.config import load_config
from app.transcription.audio import extract_canonical_audio, probe_audio_tracks, select_audio_track
from app.transcription.models import inspect_model_status, probe_cuda_runtime
from app.transcription.validation import validate_transcript_data
from app.transcription.whisper_engine import TranscriptionSettings, WhisperTranscriptionService


def _synthesize_wav(out_wav: Path, text: str) -> None:
    ps = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "$s.SelectVoiceByHints([System.Speech.Synthesis.VoiceGender]::Male); "
        f"$s.SetOutputToWaveFile('{str(out_wav).replace(chr(39), chr(39)*2)}'); "
        f"$s.Speak('{text.replace(chr(39), chr(39)*2)}'); "
        "$s.Dispose()"
    )
    subprocess.run(["powershell.exe", "-NoProfile", "-Command", ps], check=True)


@pytest.mark.live_model
def test_live_large_v3_turbo_cuda_and_cpu_fallback(tmp_path: Path) -> None:
    base_dir = Path(__file__).resolve().parent.parent
    cfg = load_config(base_dir / "config.toml")
    models_root = cfg.resolved_whisper_models_dir(base_dir)
    if not inspect_model_status(models_root, "large-v3-turbo").installed:
        pytest.skip("large-v3-turbo model not downloaded")

    tts_wav = tmp_path / "sapi_fixture.wav"
    _synthesize_wav(
        tts_wav,
        "Welcome back to AutoClipper. Testing word level timestamps and silence detection now.",
    )
    tracks = probe_audio_tracks(cfg.ffmpeg.ffprobe_path, tts_wav)
    extracted = extract_canonical_audio(
        ffmpeg_path=cfg.ffmpeg.ffmpeg_path,
        media_path=tts_wav,
        track=select_audio_track(tracks),
        temp_dir=tmp_path / "temp",
    )

    svc = WhisperTranscriptionService(models_root)
    if probe_cuda_runtime().available:
        cuda_out = svc.transcribe_wav(
            extracted.wav_path,
            duration_sec=extracted.duration_sec,
            settings=TranscriptionSettings(
                model_name="large-v3-turbo",
                device="cuda",
                cuda_compute_type="int8_float16",
                unload_after_job=True,
            ),
        )
        assert cuda_out.compute_device == "cuda"
        assert cuda_out.segments
        assert any(s.words for s in cuda_out.segments)
        val = validate_transcript_data(
            segments=cuda_out.segments, source_duration_sec=extracted.duration_sec
        )
        assert val.status == "ok", f"Unexpected validation issues: {val.issues}"

    cpu_out = svc.transcribe_wav(
        extracted.wav_path,
        duration_sec=extracted.duration_sec,
        settings=TranscriptionSettings(
            model_name="large-v3-turbo",
            device="cpu",
            cpu_compute_type="int8",
            unload_after_job=True,
        ),
    )
    assert cpu_out.compute_device == "cpu"
    assert cpu_out.segments
    assert "autoclipper" in " ".join(s.text.lower() for s in cpu_out.segments).replace(" ", "")
