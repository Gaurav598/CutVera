from __future__ import annotations

import hashlib
import threading
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

import numpy as np

from app.services.resources import OperationCancelledError

SILERO_VAD_V5_TAG = "v5.1.2"
SILERO_VAD_V5_COMMIT = "6478567951ae5c9979ad7b234185b5515f4be7a1"
SILERO_VAD_V5_SHA256 = "2623a2953f6ff3d2c1e61740c6cdb7168133479b267dfef114a4a3cc5bdd788f"
SILERO_VAD_V5_URL = (
    f"https://raw.githubusercontent.com/snakers4/silero-vad/{SILERO_VAD_V5_COMMIT}"
    "/src/silero_vad/data/silero_vad.onnx"
)
SILERO_VAD_V5_SAMPLE_RATE = 16000
WINDOW_SAMPLES = 512
CONTEXT_SAMPLES = 64


class VadError(RuntimeError):
    """Raised when Silero VAD v5 model verification or inference fails."""


@dataclass(frozen=True)
class VadParams:
    threshold: float = 0.5
    neg_threshold: float = 0.35
    min_speech_duration_ms: int = 250
    min_silence_duration_ms: int = 100
    speech_pad_ms: int = 30
    merge_gap_ms: int = 150
    sample_rate: int = SILERO_VAD_V5_SAMPLE_RATE

    def to_dict(self) -> dict[str, float | int]:
        return {
            "threshold": self.threshold,
            "neg_threshold": self.neg_threshold,
            "min_speech_duration_ms": self.min_speech_duration_ms,
            "min_silence_duration_ms": self.min_silence_duration_ms,
            "speech_pad_ms": self.speech_pad_ms,
            "merge_gap_ms": self.merge_gap_ms,
            "sample_rate": self.sample_rate,
        }


@dataclass(frozen=True)
class SpeechRegion:
    start_sec: float
    end_sec: float
    max_probability: float | None = None


def verify_sha256(path: Path, expected_sha256: str) -> bool:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(262_144)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower() == expected_sha256.lower()


def extract_speech_regions(
    probabilities: Sequence[float],
    *,
    total_duration_sec: float,
    window_samples: int = WINDOW_SAMPLES,
    params: VadParams | None = None,
    timeline_offset_sec: float = 0.0,
) -> list[SpeechRegion]:
    """Convert per-window Silero VAD probabilities into bounded, offset-preserved speech regions."""
    cfg = params or VadParams()
    sr = cfg.sample_rate
    if sr <= 0 or not probabilities or total_duration_sec <= 0:
        return []

    win_sec = window_samples / sr
    min_speech_s = cfg.min_speech_duration_ms / 1000.0
    min_silence_s = cfg.min_silence_duration_ms / 1000.0
    pad_s = cfg.speech_pad_ms / 1000.0
    merge_gap_s = cfg.merge_gap_ms / 1000.0

    triggered = False
    cur_start = 0.0
    cur_max_p = 0.0
    temp_silence_start: float | None = None
    raw_regions: list[SpeechRegion] = []

    for idx, prob_raw in enumerate(probabilities):
        prob = float(prob_raw)
        t_start = idx * win_sec
        t_end = min(total_duration_sec, (idx + 1) * win_sec)

        if prob >= cfg.threshold:
            if not triggered:
                triggered = True
                cur_start = t_start
                cur_max_p = prob
            else:
                cur_max_p = max(cur_max_p, prob)
            temp_silence_start = None
        elif prob < cfg.neg_threshold and triggered:
            if temp_silence_start is None:
                temp_silence_start = t_start
            if (t_end - temp_silence_start) >= min_silence_s:
                speech_end = temp_silence_start
                if (speech_end - cur_start) >= min_speech_s:
                    raw_regions.append(SpeechRegion(cur_start, speech_end, round(cur_max_p, 4)))
                triggered = False
                cur_max_p = 0.0
                temp_silence_start = None
        elif triggered:
            cur_max_p = max(cur_max_p, prob)

    if triggered:
        speech_end = temp_silence_start if temp_silence_start is not None else total_duration_sec
        if (speech_end - cur_start) >= min_speech_s:
            raw_regions.append(SpeechRegion(cur_start, min(total_duration_sec, speech_end), round(cur_max_p, 4)))

    if not raw_regions:
        return []

    # Apply padding clamped within [0, total_duration_sec].
    padded = [
        SpeechRegion(
            start_sec=max(0.0, r.start_sec - pad_s),
            end_sec=min(total_duration_sec, r.end_sec + pad_s),
            max_probability=r.max_probability,
        )
        for r in raw_regions
    ]

    # Merge adjacent or close intervals within merge_gap_ms.
    merged: list[SpeechRegion] = [padded[0]]
    for reg in padded[1:]:
        prev = merged[-1]
        if (reg.start_sec - prev.end_sec) <= merge_gap_s:
            merged[-1] = SpeechRegion(
                start_sec=prev.start_sec,
                end_sec=max(prev.end_sec, reg.end_sec),
                max_probability=max(prev.max_probability or 0.0, reg.max_probability or 0.0),
            )
        else:
            merged.append(reg)

    # Apply source audio start timestamp offset without destroying original timeline.
    offset = max(0.0, float(timeline_offset_sec))
    return [
        SpeechRegion(
            start_sec=round(r.start_sec + offset, 6),
            end_sec=round(r.end_sec + offset, 6),
            max_probability=r.max_probability,
        )
        for r in merged
        if r.end_sec > r.start_sec
    ]


class SileroVadV5:
    """CPU-only ONNX Runtime wrapper for Silero VAD v5 (resets recurrent state per stream)."""

    def __init__(
        self,
        model_path: Path,
        *,
        expected_sha256: str = SILERO_VAD_V5_SHA256,
        verify_checksum: bool = True,
        intra_op_threads: int = 2,
    ) -> None:
        self.model_path = model_path.resolve()
        if not self.model_path.is_file():
            raise VadError(f"Silero VAD v5 ONNX file not found: {self.model_path.name}")
        if verify_checksum and not verify_sha256(self.model_path, expected_sha256):
            raise VadError("Silero VAD v5 ONNX SHA-256 verification failed.")

        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = max(1, int(intra_op_threads))
        opts.inter_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_BASIC
        self._session = ort.InferenceSession(
            str(self.model_path),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
        self._lock = threading.Lock()

    def detect_wav(
        self,
        wav_path: Path,
        *,
        params: VadParams | None = None,
        timeline_offset_sec: float = 0.0,
        cancel_event: threading.Event | None = None,
    ) -> list[SpeechRegion]:
        """Stream a canonical 16 kHz mono PCM16 WAV through Silero VAD v5 in bounded windows."""
        cfg = params or VadParams()
        if not wav_path.is_file():
            raise VadError("Input WAV file does not exist.")

        with wave.open(str(wav_path), "rb") as wf:
            if wf.getframerate() != SILERO_VAD_V5_SAMPLE_RATE or wf.getnchannels() != 1 or wf.getsampwidth() != 2:
                raise VadError(
                    "Silero VAD v5 expects canonical 16 kHz mono PCM16 WAV input."
                )
            total_frames = wf.getnframes()
            total_duration = total_frames / SILERO_VAD_V5_SAMPLE_RATE
            if total_frames == 0:
                return []

            # Reset recurrent state cleanly for each independent audio stream.
            with self._lock:
                state = np.zeros((2, 1, 128), dtype=np.float32)
                context = np.zeros((1, CONTEXT_SAMPLES), dtype=np.float32)
                sr_arr = np.array(SILERO_VAD_V5_SAMPLE_RATE, dtype=np.int64)
                probs: list[float] = []

                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise OperationCancelledError("VAD cancelled.")
                    raw = wf.readframes(WINDOW_SAMPLES)
                    if not raw:
                        break
                    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
                    if samples.size < WINDOW_SAMPLES:
                        padded = np.zeros(WINDOW_SAMPLES, dtype=np.float32)
                        padded[: samples.size] = samples
                        samples = padded
                    chunk = samples.reshape(1, WINDOW_SAMPLES)
                    inp = np.concatenate((context, chunk), axis=1)
                    out, state = self._session.run(
                        None,
                        {"input": inp, "state": state, "sr": sr_arr},
                    )
                    probs.append(float(out.reshape(-1)[0]))
                    context = chunk[:, -CONTEXT_SAMPLES:]

        return extract_speech_regions(
            probs,
            total_duration_sec=total_duration,
            window_samples=WINDOW_SAMPLES,
            params=cfg,
            timeline_offset_sec=timeline_offset_sec,
        )
