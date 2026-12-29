"""Reusable faster-whisper transcription engine with single-model lock, chunking & resume."""

from __future__ import annotations

import gc
import hashlib
import json
import logging
import re
import threading
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

import numpy as np

from app.services.resources import OperationCancelledError
from app.transcription.audio import CANONICAL_SAMPLE_RATE
from app.transcription.models import (
    ModelError,
    ModelSpec,
    get_model_spec,
    inspect_model_status,
    model_local_dir,
    probe_cuda_runtime,
    register_process_cuda_dlls,
)
from app.transcription.script_analysis import classify_script
from app.transcription.validation import ChunkResult, SegmentTiming, WordTiming

logger = logging.getLogger("autoclipper.whisper")

# Process-wide single-model enforcement mutex (prevents loading 2 Whisper models simultaneously).
_ACTIVE_MODEL_LOCK = threading.Lock()


@dataclass(frozen=True)
class TranscriptionSettings:
    model_name: str = "large-v3-turbo"
    device: str = "auto"  # "auto" | "cuda" | "cpu"
    cuda_compute_type: str = "int8_float16"
    cpu_compute_type: str = "int8"
    language: str | None = None  # None => auto-detect
    beam_size: int = 5
    patience: float = 1.0
    temperature: float = 0.0
    word_timestamps: bool = True
    required_output_script: str = "auto"
    chunk_duration_sec: float = 300.0
    chunk_overlap_sec: float = 5.0
    unload_after_job: bool = True
    cpu_threads: int = 4

    def fingerprint(self, *, model_revision: str, vad_fingerprint: str = "") -> str:
        payload = {
            "model_name": self.model_name,
            "model_revision": model_revision,
            "language": self.language,
            "beam_size": self.beam_size,
            "patience": self.patience,
            "temperature": self.temperature,
            "word_timestamps": self.word_timestamps,
            "required_output_script": self.required_output_script,
            "chunk_duration_sec": self.chunk_duration_sec,
            "chunk_overlap_sec": self.chunk_overlap_sec,
            "vad_fingerprint": vad_fingerprint,
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


@dataclass(frozen=True)
class AudioChunkSpec:
    chunk_index: int
    start_sec: float
    end_sec: float
    overlap_before_sec: float
    overlap_after_sec: float


@dataclass(frozen=True)
class TranscriptionRunOutput:
    model_spec: ModelSpec
    compute_device: str
    compute_type: str
    fallback_used: bool
    detected_language: str
    language_probability: float | None
    segments: list[SegmentTiming]
    chunks: list[ChunkResult]
    model_load_sec: float
    processing_duration_sec: float


class _WhisperBackend(Protocol):
    """Minimal protocol enabling clean offline unit testing without downloading weights."""

    def transcribe_array(
        self,
        audio: np.ndarray,
        *,
        settings: TranscriptionSettings,
    ) -> tuple[list[dict], str, float | None]: ...

    def unload(self) -> None: ...


def plan_audio_chunks(
    duration_sec: float,
    *,
    chunk_duration_sec: float = 300.0,
    chunk_overlap_sec: float = 5.0,
) -> list[AudioChunkSpec]:
    """Plan deterministic bounded chunks covering [0, duration_sec] with small overlaps."""
    total = max(0.0, float(duration_sec))
    if total <= 0.0:
        return []
    win = max(1.0, float(chunk_duration_sec))
    ov = max(0.0, min(float(chunk_overlap_sec), win / 2.0 - 0.01))
    if total <= win:
        return [AudioChunkSpec(0, 0.0, round(total, 6), 0.0, 0.0)]

    step = win - ov
    chunks: list[AudioChunkSpec] = []
    start = 0.0
    idx = 0
    while start < total:
        end = min(total, start + win)
        ov_before = ov if idx > 0 else 0.0
        ov_after = ov if end < total else 0.0
        chunks.append(
            AudioChunkSpec(
                chunk_index=idx,
                start_sec=round(start, 6),
                end_sec=round(end, 6),
                overlap_before_sec=round(ov_before, 6),
                overlap_after_sec=round(ov_after, 6),
            )
        )
        if end >= total:
            break
        start += step
        idx += 1
    return chunks


def _norm_token(text: str) -> str:
    return re.sub(r"[^\w]+", "", text.lower(), flags=re.UNICODE)


def reconcile_chunk_results(
    chunks: list[ChunkResult],
    *,
    required_output_script: str = "auto",
) -> list[SegmentTiming]:
    """Reconcile overlapping chunk results into one monotonic, deduplicated segment/word stream."""
    if not chunks:
        return []
    ordered = sorted(chunks, key=lambda c: c.chunk_index)
    # Build exact split midpoints between adjacent overlapping chunks.
    cut_points: list[float] = []
    for i in range(len(ordered) - 1):
        cur_c = ordered[i]
        nxt_c = ordered[i + 1]
        ov_start = nxt_c.start_sec
        ov_end = cur_c.end_sec
        if ov_end > ov_start:
            cut_points.append((ov_start + ov_end) / 2.0)
        else:
            cut_points.append(cur_c.end_sec)

    final_segments: list[SegmentTiming] = []
    next_seg_idx = 0
    next_word_idx = 0
    last_kept_word: WordTiming | None = None

    for c_pos, ch in enumerate(ordered):
        lo_cut = cut_points[c_pos - 1] if c_pos > 0 else float("-inf")
        hi_cut = cut_points[c_pos] if c_pos < len(cut_points) else float("inf")

        for seg in ch.segments:
            if seg.words:
                kept_words: list[WordTiming] = []
                for w in seg.words:
                    if w.start_sec is not None and w.end_sec is not None:
                        mid = (w.start_sec + w.end_sec) / 2.0
                        if not (lo_cut <= mid < hi_cut):
                            continue
                        # Extra overlap deduplication if identical token lies within 0.45s of prev kept word.
                        if (
                            last_kept_word is not None
                            and last_kept_word.start_sec is not None
                            and _norm_token(w.text)
                            and _norm_token(w.text) == _norm_token(last_kept_word.text)
                            and abs(w.start_sec - last_kept_word.start_sec) <= 0.45
                        ):
                            continue
                    w_script = classify_script(
                        w.text, required_output_script=required_output_script
                    ).to_dict()
                    reindexed = WordTiming(
                        word_index=next_word_idx,
                        text=w.text,
                        start_sec=w.start_sec,
                        end_sec=w.end_sec,
                        probability=w.probability,
                        timing_status=w.timing_status,
                        script_flags=w_script,
                    )
                    kept_words.append(reindexed)
                    last_kept_word = reindexed
                    next_word_idx += 1

                if not kept_words:
                    continue
                valid_starts = [w.start_sec for w in kept_words if w.start_sec is not None]
                valid_ends = [w.end_sec for w in kept_words if w.end_sec is not None]
                seg_start = min(valid_starts) if valid_starts else seg.start_sec
                seg_end = max(valid_ends) if valid_ends else seg.end_sec
                if seg_end <= seg_start:
                    seg_end = max(seg.end_sec, seg_start + 0.01)
                seg_text = "".join(w.text for w in kept_words).strip() or seg.text
                s_script = classify_script(
                    seg_text, required_output_script=required_output_script
                ).to_dict()
                final_segments.append(
                    SegmentTiming(
                        chunk_index=ch.chunk_index,
                        segment_index=next_seg_idx,
                        start_sec=round(seg_start, 6),
                        end_sec=round(seg_end, 6),
                        text=seg_text,
                        avg_logprob=seg.avg_logprob,
                        no_speech_prob=seg.no_speech_prob,
                        words=tuple(kept_words),
                        script_flags=s_script,
                    )
                )
                next_seg_idx += 1
            else:
                mid = (seg.start_sec + seg.end_sec) / 2.0
                if not (lo_cut <= mid < hi_cut):
                    continue
                s_script = classify_script(
                    seg.text, required_output_script=required_output_script
                ).to_dict()
                final_segments.append(
                    SegmentTiming(
                        chunk_index=ch.chunk_index,
                        segment_index=next_seg_idx,
                        start_sec=round(seg.start_sec, 6),
                        end_sec=round(seg.end_sec, 6),
                        text=seg.text,
                        avg_logprob=seg.avg_logprob,
                        no_speech_prob=seg.no_speech_prob,
                        words=(),
                        script_flags=s_script,
                    )
                )
                next_seg_idx += 1

    return final_segments


def read_wav_chunk(wav_path: Path, start_sec: float, end_sec: float) -> np.ndarray:
    """Read only `[start_sec, end_sec]` from a 16 kHz mono PCM16 WAV as float32 samples."""
    with wave.open(str(wav_path), "rb") as wf:
        if wf.getframerate() != CANONICAL_SAMPLE_RATE or wf.getnchannels() != 1 or wf.getsampwidth() != 2:
            raise ValueError("Expected canonical 16 kHz mono PCM16 WAV.")
        total_frames = wf.getnframes()
        s_frame = max(0, min(total_frames, int(round(start_sec * CANONICAL_SAMPLE_RATE))))
        e_frame = max(s_frame, min(total_frames, int(round(end_sec * CANONICAL_SAMPLE_RATE))))
        if e_frame <= s_frame:
            return np.zeros(0, dtype=np.float32)
        wf.setpos(s_frame)
        raw = wf.readframes(e_frame - s_frame)
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def _convert_raw_segments(
    raw_segments: list[dict],
    *,
    chunk_index: int,
    offset_sec: float,
    required_output_script: str,
) -> tuple[SegmentTiming, ...]:
    out: list[SegmentTiming] = []
    for seg_i, raw in enumerate(raw_segments):
        s_abs = max(0.0, float(raw["start"]) + offset_sec)
        e_abs = max(s_abs + 0.001, float(raw["end"]) + offset_sec)
        text = str(raw.get("text") or "").strip()
        if not text:
            continue
        words_out: list[WordTiming] = []
        for wi, w in enumerate(raw.get("words") or []):
            w_text = str(w.get("word") or "")
            if not w_text.strip():
                continue
            ws_raw = w.get("start")
            we_raw = w.get("end")
            prob_raw = w.get("probability")
            ws = round(float(ws_raw) + offset_sec, 6) if ws_raw is not None else None
            we = round(float(we_raw) + offset_sec, 6) if we_raw is not None else None
            prob = (
                round(max(0.0, min(1.0, float(prob_raw))), 5)
                if prob_raw is not None
                else None
            )
            if ws is None or we is None:
                t_status = "missing"
            elif ws < 0 or we <= ws:
                t_status = "invalid"
            else:
                t_status = "valid"
            words_out.append(
                WordTiming(
                    word_index=wi,
                    text=w_text,
                    start_sec=ws,
                    end_sec=we,
                    probability=prob,
                    timing_status=t_status,
                    script_flags=classify_script(
                        w_text, required_output_script=required_output_script
                    ).to_dict(),
                )
            )
        avg_lp = float(raw["avg_logprob"]) if raw.get("avg_logprob") is not None else None
        ns_prob = float(raw["no_speech_prob"]) if raw.get("no_speech_prob") is not None else None
        if ns_prob is not None:
            ns_prob = max(0.0, min(1.0, ns_prob))
        out.append(
            SegmentTiming(
                chunk_index=chunk_index,
                segment_index=seg_i,
                start_sec=round(s_abs, 6),
                end_sec=round(e_abs, 6),
                text=text,
                avg_logprob=round(avg_lp, 5) if avg_lp is not None else None,
                no_speech_prob=round(ns_prob, 5) if ns_prob is not None else None,
                words=tuple(words_out),
                script_flags=classify_script(
                    text, required_output_script=required_output_script
                ).to_dict(),
            )
        )
    return tuple(out)


class _FasterWhisperBackend:
    """Thin lazy wrapper around faster_whisper.WhisperModel using local_files_only=True."""

    def __init__(
        self,
        model_dir: Path,
        *,
        device: str,
        compute_type: str,
        cpu_threads: int,
    ) -> None:
        if device == "cuda":
            register_process_cuda_dlls()
        from faster_whisper import WhisperModel

        self._model = WhisperModel(
            str(model_dir),
            device=device,
            compute_type=compute_type,
            cpu_threads=cpu_threads if device == "cpu" else 0,
            local_files_only=True,
        )

    def transcribe_array(
        self,
        audio: np.ndarray,
        *,
        settings: TranscriptionSettings,
    ) -> tuple[list[dict], str, float | None]:
        segments_gen, info = self._model.transcribe(
            audio,
            language=settings.language,
            beam_size=settings.beam_size,
            patience=settings.patience,
            temperature=settings.temperature,
            word_timestamps=settings.word_timestamps,
            vad_filter=False,  # Explicit Silero VAD v5 ONNX runs separately for auditable offsets.
            condition_on_previous_text=True,
        )
        # Consume generator incrementally without duplicating waveforms.
        raw_segments: list[dict] = []
        for seg in segments_gen:
            raw_words = []
            if seg.words:
                for w in seg.words:
                    raw_words.append(
                        {
                            "word": w.word,
                            "start": w.start,
                            "end": w.end,
                            "probability": getattr(w, "probability", None),
                        }
                    )
            raw_segments.append(
                {
                    "start": seg.start,
                    "end": seg.end,
                    "text": seg.text,
                    "avg_logprob": getattr(seg, "avg_logprob", None),
                    "no_speech_prob": getattr(seg, "no_speech_prob", None),
                    "words": raw_words,
                }
            )
        lang = str(getattr(info, "language", "") or "")
        prob_val = getattr(info, "language_probability", None)
        lang_prob = round(max(0.0, min(1.0, float(prob_val))), 5) if prob_val is not None else None
        return raw_segments, lang, lang_prob

    def unload(self) -> None:
        self._model = None
        gc.collect()


class WhisperTranscriptionService:
    """Single-model-enforced Whisper service with chunking, checkpoints, and GPU fallback."""

    def __init__(
        self,
        models_root: Path,
        *,
        backend_factory: Callable[[Path, str, str, int], _WhisperBackend] | None = None,
    ) -> None:
        self.models_root = models_root.resolve()
        self._backend_factory = backend_factory

    def _resolve_device_and_type(self, settings: TranscriptionSettings) -> tuple[str, str, bool]:
        req_device = (settings.device or "auto").strip().lower()
        if req_device == "cpu":
            return "cpu", settings.cpu_compute_type, False

        cuda_status = probe_cuda_runtime()
        if req_device == "cuda":
            if not cuda_status.available:
                raise ModelError("cuda_unavailable", f"CUDA requested but unavailable: {cuda_status.detail}")
            return "cuda", settings.cuda_compute_type, False

        # auto: prefer CUDA if DLLs + device count pass, else honest CPU INT8 fallback.
        if cuda_status.available:
            return "cuda", settings.cuda_compute_type, False
        logger.warning(
            "CUDA runtime unavailable; falling back to CPU INT8",
            extra={"detail": cuda_status.detail},
        )
        return "cpu", settings.cpu_compute_type, True

    def transcribe_wav(
        self,
        wav_path: Path,
        *,
        duration_sec: float,
        settings: TranscriptionSettings,
        timeline_offset_sec: float = 0.0,
        existing_chunks: dict[int, ChunkResult] | None = None,
        on_chunk_completed: Callable[[ChunkResult], None] | None = None,
        on_progress: Callable[[float], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> TranscriptionRunOutput:
        spec = get_model_spec(settings.model_name)
        status = inspect_model_status(self.models_root, spec.name)
        if self._backend_factory is None and not status.installed:
            raise ModelError(
                "model_not_installed",
                f"Model '{spec.name}' is not downloaded. Run: python -m app models download {spec.name}",
            )
        model_dir = model_local_dir(self.models_root, spec)
        chunks_plan = plan_audio_chunks(
            duration_sec,
            chunk_duration_sec=settings.chunk_duration_sec,
            chunk_overlap_sec=settings.chunk_overlap_sec,
        )
        completed_map: dict[int, ChunkResult] = dict(existing_chunks or {})
        pending = [c for c in chunks_plan if c.chunk_index not in completed_map]

        device, compute_type, fallback_used = self._resolve_device_and_type(settings)
        model_load_sec = 0.0
        proc_started = time.monotonic()

        # Single-model mutex guarantees only one Whisper instance exists in memory.
        with _ACTIVE_MODEL_LOCK:
            backend: _WhisperBackend | None = None
            try:
                if pending:
                    t_load = time.monotonic()
                    try:
                        backend = self._instantiate_backend(model_dir, device, compute_type, settings.cpu_threads)
                    except Exception as exc:
                        if settings.device == "auto" and device == "cuda":
                            logger.warning(
                                "CUDA Whisper load failed; falling back to CPU INT8",
                                extra={"error": f"{type(exc).__name__}: {exc}"},
                            )
                            device = "cpu"
                            compute_type = settings.cpu_compute_type
                            fallback_used = True
                            backend = self._instantiate_backend(
                                model_dir, device, compute_type, settings.cpu_threads
                            )
                        else:
                            raise
                    model_load_sec = round(time.monotonic() - t_load, 4)

                for i, ch in enumerate(pending):
                    if cancel_event is not None and cancel_event.is_set():
                        raise OperationCancelledError("Transcription cancelled before chunk.")
                    audio = read_wav_chunk(wav_path, ch.start_sec, ch.end_sec)
                    if audio.size == 0:
                        chunk_res = ChunkResult(
                            chunk_index=ch.chunk_index,
                            start_sec=ch.start_sec + timeline_offset_sec,
                            end_sec=ch.end_sec + timeline_offset_sec,
                            overlap_before_sec=ch.overlap_before_sec,
                            overlap_after_sec=ch.overlap_after_sec,
                            segments=(),
                            detected_language=settings.language or "",
                            language_probability=None,
                        )
                    else:
                        try:
                            raw_segs, lang, lang_prob = backend.transcribe_array(audio, settings=settings)
                        except Exception as exc:
                            # If auto CUDA fails at inference (e.g. cuBLAS/cuDNN runtime issue), fall back once.
                            if settings.device == "auto" and device == "cuda":
                                logger.warning(
                                    "CUDA Whisper inference failed; retrying on CPU INT8",
                                    extra={"error": f"{type(exc).__name__}: {exc}"},
                                )
                                backend.unload()
                                device = "cpu"
                                compute_type = settings.cpu_compute_type
                                fallback_used = True
                                backend = self._instantiate_backend(
                                    model_dir, device, compute_type, settings.cpu_threads
                                )
                                raw_segs, lang, lang_prob = backend.transcribe_array(audio, settings=settings)
                            else:
                                raise
                        seg_objs = _convert_raw_segments(
                            raw_segs,
                            chunk_index=ch.chunk_index,
                            offset_sec=ch.start_sec + timeline_offset_sec,
                            required_output_script=settings.required_output_script,
                        )
                        chunk_res = ChunkResult(
                            chunk_index=ch.chunk_index,
                            start_sec=ch.start_sec + timeline_offset_sec,
                            end_sec=ch.end_sec + timeline_offset_sec,
                            overlap_before_sec=ch.overlap_before_sec,
                            overlap_after_sec=ch.overlap_after_sec,
                            segments=seg_objs,
                            detected_language=lang,
                            language_probability=lang_prob,
                        )

                    completed_map[ch.chunk_index] = chunk_res
                    if on_chunk_completed is not None:
                        on_chunk_completed(chunk_res)
                    if on_progress is not None and chunks_plan:
                        on_progress(round((len(completed_map) / len(chunks_plan)) * 100.0, 2))
            finally:
                if backend is not None and settings.unload_after_job:
                    backend.unload()
                    backend = None
                    gc.collect()

        ordered_chunks = [completed_map[c.chunk_index] for c in chunks_plan if c.chunk_index in completed_map]
        reconciled = reconcile_chunk_results(
            ordered_chunks, required_output_script=settings.required_output_script
        )

        # Pick dominant language from chunks with highest reported probability.
        detected_lang = settings.language or ""
        lang_prob: float | None = None
        if not settings.language:
            best_prob = -1.0
            for ch in ordered_chunks:
                if ch.detected_language and (ch.language_probability or -1.0) > best_prob:
                    detected_lang = ch.detected_language
                    lang_prob = ch.language_probability
                    best_prob = ch.language_probability if ch.language_probability is not None else -1.0
        elif ordered_chunks:
            lang_prob = ordered_chunks[0].language_probability

        return TranscriptionRunOutput(
            model_spec=spec,
            compute_device=device,
            compute_type=compute_type,
            fallback_used=fallback_used,
            detected_language=detected_lang,
            language_probability=lang_prob,
            segments=reconciled,
            chunks=ordered_chunks,
            model_load_sec=model_load_sec,
            processing_duration_sec=round(time.monotonic() - proc_started, 4),
        )

    def _instantiate_backend(
        self,
        model_dir: Path,
        device: str,
        compute_type: str,
        cpu_threads: int,
    ) -> _WhisperBackend:
        if self._backend_factory is not None:
            return self._backend_factory(model_dir, device, compute_type, cpu_threads)
        return _FasterWhisperBackend(
            model_dir,
            device=device,
            compute_type=compute_type,
            cpu_threads=cpu_threads,
        )
