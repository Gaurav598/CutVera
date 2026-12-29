"""Streaming CPU acoustic feature extraction & robust adaptive speech baseline.

Zero full-file RAM loads: reads canonical 16 kHz mono PCM16 WAV window-by-window.
Never claims emotion detection or creator reaction from volume alone.
"""

from __future__ import annotations

import math
import statistics
import wave
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Sequence

import numpy as np

from app.transcription.audio import CANONICAL_SAMPLE_RATE
from app.transcription.pause_analysis import TimeInterval

AUDIO_FEATURES_VERSION = "1.0.0"
_EPS = 1e-9


def rms_to_dbfs(rms: float) -> float:
    return round(20.0 * math.log10(max(rms, _EPS)), 4)


@dataclass(frozen=True)
class AudioWindowFeature:
    window_index: int
    start_sec: float
    end_sec: float
    rms: float
    dbfs: float
    peak_amplitude: float
    energy_delta_db: float
    vad_speech_ratio: float
    is_speech_dominant: bool


@dataclass(frozen=True)
class AudioAnomalyEvent:
    start_sec: float
    end_sec: float
    peak_dbfs: float
    mean_dbfs: float
    baseline_dbfs: float
    delta_db: float
    robust_z: float
    peak_amplitude: float
    vad_speech_ratio: float
    window_indices: tuple[int, ...]
    track_kind: str


@dataclass(frozen=True)
class AudioFeatureSummary:
    version: str
    duration_sec: float
    window_sec: float
    hop_sec: float
    sample_rate: int
    track_kind: str  # "mic_only" | "mixed" | "unknown"
    window_count: int
    speech_window_count: int
    baseline_dbfs: float | None
    baseline_mad_db: float | None
    warmup_completed: bool
    mean_speech_dbfs: float | None
    p95_dbfs: float | None
    max_peak_amplitude: float
    windows: tuple[AudioWindowFeature, ...]
    anomalies: tuple[AudioAnomalyEvent, ...]

    def to_cache_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "duration_sec": self.duration_sec,
            "window_sec": self.window_sec,
            "hop_sec": self.hop_sec,
            "sample_rate": self.sample_rate,
            "track_kind": self.track_kind,
            "window_count": self.window_count,
            "speech_window_count": self.speech_window_count,
            "baseline_dbfs": self.baseline_dbfs,
            "baseline_mad_db": self.baseline_mad_db,
            "warmup_completed": self.warmup_completed,
            "mean_speech_dbfs": self.mean_speech_dbfs,
            "p95_dbfs": self.p95_dbfs,
            "max_peak_amplitude": self.max_peak_amplitude,
            "windows": [asdict(w) for w in self.windows],
            "anomalies": [
                {**asdict(a), "window_indices": list(a.window_indices)} for a in self.anomalies
            ],
        }

    @classmethod
    def from_cache_dict(cls, data: dict[str, Any]) -> "AudioFeatureSummary":
        if str(data.get("version")) != AUDIO_FEATURES_VERSION:
            raise ValueError("Audio feature cache version mismatch")
        windows = tuple(AudioWindowFeature(**w) for w in data["windows"])
        anomalies = tuple(
            AudioAnomalyEvent(
                **{**a, "window_indices": tuple(int(i) for i in a["window_indices"])}
            )
            for a in data["anomalies"]
        )
        return cls(
            version=str(data["version"]),
            duration_sec=float(data["duration_sec"]),
            window_sec=float(data["window_sec"]),
            hop_sec=float(data["hop_sec"]),
            sample_rate=int(data["sample_rate"]),
            track_kind=str(data["track_kind"]),
            window_count=int(data["window_count"]),
            speech_window_count=int(data["speech_window_count"]),
            baseline_dbfs=float(data["baseline_dbfs"]) if data.get("baseline_dbfs") is not None else None,
            baseline_mad_db=float(data["baseline_mad_db"]) if data.get("baseline_mad_db") is not None else None,
            warmup_completed=bool(data["warmup_completed"]),
            mean_speech_dbfs=float(data["mean_speech_dbfs"]) if data.get("mean_speech_dbfs") is not None else None,
            p95_dbfs=float(data["p95_dbfs"]) if data.get("p95_dbfs") is not None else None,
            max_peak_amplitude=float(data["max_peak_amplitude"]),
            windows=windows,
            anomalies=anomalies,
        )


def _overlap_ratio(start: float, end: float, regions: Sequence[TimeInterval]) -> float:
    span = end - start
    if span <= 0.0 or not regions:
        return 0.0
    covered = 0.0
    for reg in regions:
        lo = max(start, reg.start)
        hi = min(end, reg.end)
        if hi > lo:
            covered += hi - lo
    return round(min(1.0, covered / span), 4)


class AdaptiveAudioBaseline:
    """Robust rolling speech-only baseline resistant to silence and isolated loud spikes."""

    def __init__(
        self,
        *,
        warmup_sec: float = 10.0,
        min_rms: float = 0.005,
        alpha: float = 0.08,
        z_threshold: float = 2.0,
        db_delta_min: float = 6.0,
        db_delta_max: float = 30.0,
        min_speech_ratio: float = 0.3,
        max_history: int = 240,
        hop_sec: float = 0.25,
    ) -> None:
        self.warmup_sec = max(0.0, float(warmup_sec))
        self.min_rms = max(1e-5, float(min_rms))
        self.alpha = max(0.01, min(0.5, float(alpha)))
        self.z_threshold = max(0.5, float(z_threshold))
        self.db_delta_min = max(1.0, float(db_delta_min))
        self.db_delta_max = max(self.db_delta_min + 1.0, float(db_delta_max))
        self.min_speech_ratio = max(0.05, min(1.0, float(min_speech_ratio)))
        self.max_history = max(12, int(max_history))
        self.hop_sec = max(0.05, float(hop_sec))
        self.reset()

    def reset(self) -> None:
        self._history: deque[float] = deque(maxlen=self.max_history)
        self._speech_sec_seen: float = 0.0
        self._ewma_db: float | None = None

    @property
    def warmup_completed(self) -> bool:
        return self._speech_sec_seen >= self.warmup_sec and len(self._history) >= 4

    def current_stats(self) -> tuple[float | None, float | None]:
        """Return `(robust_center_dbfs, mad_db)` from accepted speech history."""
        if len(self._history) < 2:
            return None, None
        vals = list(self._history)
        med = statistics.median(vals)
        abs_devs = [abs(v - med) for v in vals]
        # Scaled MAD approximates std dev under normality; floor avoids divide-by-zero on steady TTS.
        mad = max(1.5, 1.4826 * statistics.median(abs_devs))
        center = self._ewma_db if self._ewma_db is not None else med
        return round(center, 4), round(mad, 4)

    def observe(
        self,
        *,
        rms: float,
        dbfs: float,
        vad_speech_ratio: float,
    ) -> tuple[bool, float, float, float]:
        """Observe one window; returns `(is_anomaly, baseline_db, delta_db, robust_z)`.

        Isolated loud spikes DO NOT shift the baseline permanently (clamped updates).
        """
        is_speech = vad_speech_ratio >= self.min_speech_ratio and rms >= self.min_rms
        if not is_speech:
            center, _ = self.current_stats()
            return False, (center if center is not None else dbfs), 0.0, 0.0

        # Warm-up populates robust history first without triggering false early spikes.
        if not self.warmup_completed:
            self._history.append(dbfs)
            self._speech_sec_seen += self.hop_sec
            med = statistics.median(self._history)
            self._ewma_db = med if self._ewma_db is None else (1.0 - self.alpha) * self._ewma_db + self.alpha * med
            return False, round(self._ewma_db, 4), 0.0, 0.0

        center, mad = self.current_stats()
        assert center is not None and mad is not None
        delta_db = dbfs - center
        robust_z = delta_db / mad
        is_anomaly = delta_db >= self.db_delta_min and robust_z >= self.z_threshold

        # Spike-resistant update: clamp outliers to [center - 2*MAD, center + 1.5*MAD].
        clamped_db = max(center - 2.0 * mad, min(center + 1.5 * mad, dbfs))
        if not is_anomaly:
            self._history.append(clamped_db)
            self._ewma_db = (1.0 - self.alpha) * center + self.alpha * clamped_db
        else:
            # Tiny clamped nudge prevents permanent drift from one huge scream/explosion.
            self._ewma_db = (1.0 - self.alpha * 0.1) * center + (self.alpha * 0.1) * clamped_db
        self._speech_sec_seen += self.hop_sec
        return is_anomaly, round(center, 4), round(delta_db, 4), round(robust_z, 4)

    def state_snapshot(self) -> dict[str, Any]:
        center, mad = self.current_stats()
        return {
            "speech_sec_seen": round(self._speech_sec_seen, 3),
            "history_count": len(self._history),
            "warmup_completed": self.warmup_completed,
            "baseline_dbfs": center,
            "baseline_mad_db": mad,
        }


def extract_audio_features(
    wav_path: Path,
    *,
    vad_regions: Sequence[TimeInterval] = (),
    window_sec: float = 0.5,
    hop_sec: float = 0.25,
    baseline: AdaptiveAudioBaseline | None = None,
    track_kind: str = "mixed",
    min_anomaly_windows: int = 2,
    max_window_merge_gap_sec: float = 0.5,
) -> AudioFeatureSummary:
    """Stream canonical 16 kHz mono PCM16 WAV and extract bounded acoustic features."""
    if track_kind not in {"mic_only", "mixed", "unknown"}:
        track_kind = "mixed"
    win_s = max(0.1, float(window_sec))
    hop_s = max(0.05, min(win_s, float(hop_sec)))
    base = baseline or AdaptiveAudioBaseline(hop_sec=hop_s)

    with wave.open(str(wav_path), "rb") as wf:
        sr = wf.getframerate()
        if sr != CANONICAL_SAMPLE_RATE or wf.getnchannels() != 1 or wf.getsampwidth() != 2:
            raise ValueError("Audio feature extraction expects canonical 16 kHz mono PCM16 WAV.")
        total_frames = wf.getnframes()
        duration_sec = round(total_frames / sr, 6) if sr > 0 else 0.0
        win_frames = max(1, int(round(win_s * sr)))
        hop_frames = max(1, int(round(hop_s * sr)))

        windows: list[AudioWindowFeature] = []
        raw_anomaly_hits: list[tuple[AudioWindowFeature, float, float, float]] = []
        speech_dbs: list[float] = []
        all_dbs: list[float] = []
        max_peak = 0.0
        prev_dbfs: float | None = None

        # Maintain only one sliding window ring buffer in RAM (~16 KB!).
        buf = np.zeros(0, dtype=np.float32)
        frames_read = 0
        win_start_frame = 0
        win_idx = 0

        def _consume_window(chunk: np.ndarray, start_f: int, idx: int) -> None:
            nonlocal max_peak, prev_dbfs
            if chunk.size == 0:
                return
            rms = float(np.sqrt(np.mean(chunk * chunk)))
            peak = float(np.max(np.abs(chunk)))
            dbfs = rms_to_dbfs(rms)
            delta_prev = round(dbfs - prev_dbfs, 4) if prev_dbfs is not None else 0.0
            prev_dbfs = dbfs
            s_sec = round(start_f / sr, 6)
            e_sec = round(min(duration_sec, (start_f + chunk.size) / sr), 6)
            vad_ratio = (
                _overlap_ratio(s_sec, e_sec, vad_regions)
                if vad_regions
                else (1.0 if rms >= base.min_rms else 0.0)
            )
            is_speech = vad_ratio >= base.min_speech_ratio and rms >= base.min_rms
            if is_speech:
                speech_dbs.append(dbfs)
            all_dbs.append(dbfs)
            if peak > max_peak:
                max_peak = peak
            wf_item = AudioWindowFeature(
                window_index=idx,
                start_sec=s_sec,
                end_sec=e_sec,
                rms=round(rms, 6),
                dbfs=dbfs,
                peak_amplitude=round(peak, 6),
                energy_delta_db=delta_prev,
                vad_speech_ratio=vad_ratio,
                is_speech_dominant=is_speech,
            )
            windows.append(wf_item)
            is_anom, b_db, d_db, rz = base.observe(rms=rms, dbfs=dbfs, vad_speech_ratio=vad_ratio)
            if is_anom:
                raw_anomaly_hits.append((wf_item, b_db, d_db, rz))

        while True:
            need = max(hop_frames * 4, win_frames)
            raw = wf.readframes(need)
            if not raw:
                break
            samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
            buf = np.concatenate((buf, samples)) if buf.size else samples
            frames_read += samples.size
            while buf.size >= win_frames:
                _consume_window(buf[:win_frames], win_start_frame, win_idx)
                buf = buf[hop_frames:]
                win_start_frame += hop_frames
                win_idx += 1

        if buf.size >= max(1, hop_frames // 2):
            _consume_window(buf, win_start_frame, win_idx)

    # Group adjacent anomalous windows and reject isolated single-window pops.
    anomalies = _group_anomaly_windows(
        raw_anomaly_hits,
        min_windows=max(1, int(min_anomaly_windows)),
        merge_gap_sec=max_window_merge_gap_sec,
        track_kind=track_kind,
    )
    center, mad = base.current_stats()
    p95 = round(float(np.percentile(all_dbs, 95)), 4) if all_dbs else None
    mean_sp = round(sum(speech_dbs) / len(speech_dbs), 4) if speech_dbs else None

    return AudioFeatureSummary(
        version=AUDIO_FEATURES_VERSION,
        duration_sec=duration_sec,
        window_sec=win_s,
        hop_sec=hop_s,
        sample_rate=sr,
        track_kind=track_kind,
        window_count=len(windows),
        speech_window_count=len(speech_dbs),
        baseline_dbfs=center,
        baseline_mad_db=mad,
        warmup_completed=base.warmup_completed,
        mean_speech_dbfs=mean_sp,
        p95_dbfs=p95,
        max_peak_amplitude=round(max_peak, 6),
        windows=tuple(windows),
        anomalies=tuple(anomalies),
    )


def _group_anomaly_windows(
    hits: list[tuple[AudioWindowFeature, float, float, float]],
    *,
    min_windows: int,
    merge_gap_sec: float,
    track_kind: str,
) -> list[AudioAnomalyEvent]:
    if not hits:
        return []
    groups: list[list[tuple[AudioWindowFeature, float, float, float]]] = [[hits[0]]]
    for item in hits[1:]:
        prev_end = groups[-1][-1][0].end_sec
        if (item[0].start_sec - prev_end) <= merge_gap_sec:
            groups[-1].append(item)
        else:
            groups.append([item])

    events: list[AudioAnomalyEvent] = []
    for grp in groups:
        if len(grp) < min_windows:
            continue  # Reject isolated spike / mic bump!
        wfs = [g[0] for g in grp]
        events.append(
            AudioAnomalyEvent(
                start_sec=wfs[0].start_sec,
                end_sec=wfs[-1].end_sec,
                peak_dbfs=round(max(w.dbfs for w in wfs), 4),
                mean_dbfs=round(sum(w.dbfs for w in wfs) / len(wfs), 4),
                baseline_dbfs=round(sum(g[1] for g in grp) / len(grp), 4),
                delta_db=round(max(g[2] for g in grp), 4),
                robust_z=round(max(g[3] for g in grp), 4),
                peak_amplitude=round(max(w.peak_amplitude for w in wfs), 6),
                vad_speech_ratio=round(sum(w.vad_speech_ratio for w in wfs) / len(wfs), 4),
                window_indices=tuple(w.window_index for w in wfs),
                track_kind=track_kind,
            )
        )
    return events
