"""SQLite repository for transcriptions, chunks, segments, words, VAD regions, and attempts."""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.logging_setup import redact_text
from app.storage.database import Database
from app.transcription.vad import SpeechRegion
from app.transcription.validation import (
    TRANSCRIPT_SCHEMA_VERSION,
    ChunkResult,
    SegmentTiming,
    ValidationReport,
    WordTiming,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class TranscriptApprovalProtectedError(RuntimeError):
    """Raised when attempting to overwrite an approved transcript without explicit operation."""


@dataclass(frozen=True)
class TranscriptionRecord:
    id: str
    media_asset_id: str
    job_id: str | None
    version: int
    status: str
    approved: bool
    audio_stream_index: int
    audio_start_time_sec: float
    source_duration_sec: float
    detected_language: str
    language_probability: float | None
    forced_language: str | None
    required_output_script: str
    script_flags: dict[str, Any]
    validation_status: str
    validation_issues: list[str]
    model_name: str
    model_repo: str
    model_revision: str
    compute_device: str
    compute_type: str
    settings_fingerprint: str
    processing_duration_sec: float
    schema_version: int
    created_at: str
    completed_at: str | None


def _row_to_tx(row: sqlite3.Row) -> TranscriptionRecord:
    return TranscriptionRecord(
        id=str(row["id"]),
        media_asset_id=str(row["media_asset_id"]),
        job_id=str(row["job_id"]) if row["job_id"] is not None else None,
        version=int(row["version"]),
        status=str(row["status"]),
        approved=bool(row["approved"]),
        audio_stream_index=int(row["audio_stream_index"]),
        audio_start_time_sec=float(row["audio_start_time_sec"]),
        source_duration_sec=float(row["source_duration_sec"]),
        detected_language=str(row["detected_language"]),
        language_probability=float(row["language_probability"]) if row["language_probability"] is not None else None,
        forced_language=str(row["forced_language"]) if row["forced_language"] is not None else None,
        required_output_script=str(row["required_output_script"]),
        script_flags=json.loads(row["script_flags_json"] or "{}"),
        validation_status=str(row["validation_status"]),
        validation_issues=json.loads(row["validation_issues_json"] or "[]"),
        model_name=str(row["model_name"]),
        model_repo=str(row["model_repo"]),
        model_revision=str(row["model_revision"]),
        compute_device=str(row["compute_device"]),
        compute_type=str(row["compute_type"]),
        settings_fingerprint=str(row["settings_fingerprint"]),
        processing_duration_sec=float(row["processing_duration_sec"]),
        schema_version=int(row["schema_version"]),
        created_at=str(row["created_at"]),
        completed_at=str(row["completed_at"]) if row["completed_at"] is not None else None,
    )


def _chunk_to_json(chunk: ChunkResult) -> str:
    payload = {
        "chunk_index": chunk.chunk_index,
        "start_sec": chunk.start_sec,
        "end_sec": chunk.end_sec,
        "overlap_before_sec": chunk.overlap_before_sec,
        "overlap_after_sec": chunk.overlap_after_sec,
        "detected_language": chunk.detected_language,
        "language_probability": chunk.language_probability,
        "segments": [
            {
                "chunk_index": s.chunk_index,
                "segment_index": s.segment_index,
                "start_sec": s.start_sec,
                "end_sec": s.end_sec,
                "text": s.text,
                "avg_logprob": s.avg_logprob,
                "no_speech_prob": s.no_speech_prob,
                "script_flags": s.script_flags,
                "words": [
                    {
                        "word_index": w.word_index,
                        "text": w.text,
                        "start_sec": w.start_sec,
                        "end_sec": w.end_sec,
                        "probability": w.probability,
                        "timing_status": w.timing_status,
                        "script_flags": w.script_flags,
                    }
                    for w in s.words
                ],
            }
            for s in chunk.segments
        ],
    }
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"))


def _chunk_from_json(raw: str) -> ChunkResult:
    d = json.loads(raw)
    segs: list[SegmentTiming] = []
    for s in d["segments"]:
        words = tuple(
            WordTiming(
                word_index=int(w["word_index"]),
                text=str(w["text"]),
                start_sec=float(w["start_sec"]) if w.get("start_sec") is not None else None,
                end_sec=float(w["end_sec"]) if w.get("end_sec") is not None else None,
                probability=float(w["probability"]) if w.get("probability") is not None else None,
                timing_status=str(w.get("timing_status") or "valid"),
                script_flags=dict(w.get("script_flags") or {}),
            )
            for w in s.get("words") or []
        )
        segs.append(
            SegmentTiming(
                chunk_index=int(s["chunk_index"]),
                segment_index=int(s["segment_index"]),
                start_sec=float(s["start_sec"]),
                end_sec=float(s["end_sec"]),
                text=str(s["text"]),
                avg_logprob=float(s["avg_logprob"]) if s.get("avg_logprob") is not None else None,
                no_speech_prob=float(s["no_speech_prob"]) if s.get("no_speech_prob") is not None else None,
                words=words,
                script_flags=dict(s.get("script_flags") or {}),
            )
        )
    return ChunkResult(
        chunk_index=int(d["chunk_index"]),
        start_sec=float(d["start_sec"]),
        end_sec=float(d["end_sec"]),
        overlap_before_sec=float(d["overlap_before_sec"]),
        overlap_after_sec=float(d["overlap_after_sec"]),
        segments=tuple(segs),
        detected_language=str(d.get("detected_language") or ""),
        language_probability=float(d["language_probability"]) if d.get("language_probability") is not None else None,
    )


class TranscriptionRepository:
    """Transactional persistence for versioned transcriptions, chunks, words, and VAD regions."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def create_transcription(
        self,
        *,
        media_asset_id: str,
        job_id: str | None,
        audio_stream_index: int,
        audio_start_time_sec: float,
        source_duration_sec: float,
        forced_language: str | None,
        required_output_script: str,
        model_name: str,
        model_repo: str,
        model_revision: str,
        compute_device: str,
        compute_type: str,
        settings_fingerprint: str,
    ) -> TranscriptionRecord:
        tx_id = str(uuid.uuid4())
        now = _utc_now()
        with self.db.write_transaction() as conn:
            row_v = conn.execute(
                "SELECT COALESCE(MAX(version), 0) FROM transcriptions WHERE media_asset_id = ? AND audio_stream_index = ?;",
                (media_asset_id, int(audio_stream_index)),
            ).fetchone()
            next_version = int(row_v[0]) + 1
            conn.execute(
                """
                INSERT INTO transcriptions (
                    id, media_asset_id, job_id, version, status, approved,
                    audio_stream_index, audio_start_time_sec, source_duration_sec,
                    detected_language, language_probability, forced_language,
                    required_output_script, script_flags_json,
                    validation_status, validation_issues_json,
                    model_name, model_repo, model_revision,
                    compute_device, compute_type, settings_fingerprint,
                    processing_duration_sec, schema_version, created_at, completed_at
                ) VALUES (?, ?, ?, ?, 'running', 0, ?, ?, ?, '', NULL, ?, ?, '{}', 'ok', '[]', ?, ?, ?, ?, ?, ?, 0.0, ?, ?, NULL);
                """,
                (
                    tx_id,
                    media_asset_id,
                    job_id,
                    next_version,
                    int(audio_stream_index),
                    max(0.0, float(audio_start_time_sec)),
                    max(0.0, float(source_duration_sec)),
                    forced_language,
                    required_output_script,
                    model_name,
                    model_repo,
                    model_revision,
                    compute_device,
                    compute_type,
                    settings_fingerprint,
                    TRANSCRIPT_SCHEMA_VERSION,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM transcriptions WHERE id = ?;", (tx_id,)).fetchone()
        return _row_to_tx(row)

    def start_attempt(
        self,
        *,
        transcription_id: str,
        job_id: str | None,
        compute_device: str,
        compute_type: str,
        model_name: str,
    ) -> int:
        now = _utc_now()
        with self.db.write_transaction() as conn:
            cnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM transcription_attempts WHERE transcription_id = ?;",
                    (transcription_id,),
                ).fetchone()[0]
            )
            cur = conn.execute(
                """
                INSERT INTO transcription_attempts (
                    transcription_id, job_id, attempt_number, compute_device,
                    compute_type, model_name, status, started_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'started', ?);
                """,
                (transcription_id, job_id, cnt + 1, compute_device, compute_type, model_name, now),
            )
            return int(cur.lastrowid)

    def finish_attempt(
        self,
        attempt_id: int,
        *,
        status: str,
        processing_duration_sec: float,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        safe_err = redact_text(error_message) if error_message else None
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                UPDATE transcription_attempts
                SET status = ?, error_code = ?, error_message = ?, finished_at = ?, processing_duration_sec = ?
                WHERE id = ?;
                """,
                (status, error_code, safe_err, _utc_now(), max(0.0, float(processing_duration_sec)), attempt_id),
            )

    def save_chunk(
        self,
        *,
        transcription_id: str,
        chunk: ChunkResult,
        settings_fingerprint: str,
    ) -> None:
        raw = _chunk_to_json(chunk)
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO transcription_chunks (
                    transcription_id, chunk_index, start_sec, end_sec,
                    overlap_before_sec, overlap_after_sec, settings_fingerprint,
                    status, raw_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'completed', ?, ?)
                ON CONFLICT(transcription_id, chunk_index) DO UPDATE SET
                    raw_json = excluded.raw_json,
                    settings_fingerprint = excluded.settings_fingerprint,
                    status = 'completed';
                """,
                (
                    transcription_id,
                    chunk.chunk_index,
                    chunk.start_sec,
                    chunk.end_sec,
                    chunk.overlap_before_sec,
                    chunk.overlap_after_sec,
                    settings_fingerprint,
                    raw,
                    _utc_now(),
                ),
            )

    def load_completed_chunks(
        self,
        transcription_id: str,
        *,
        settings_fingerprint: str,
    ) -> dict[int, ChunkResult]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT chunk_index, raw_json
                FROM transcription_chunks
                WHERE transcription_id = ? AND status = 'completed' AND settings_fingerprint = ?
                ORDER BY chunk_index ASC;
                """,
                (transcription_id, settings_fingerprint),
            ).fetchall()
        out: dict[int, ChunkResult] = {}
        for row in rows:
            try:
                out[int(row["chunk_index"])] = _chunk_from_json(str(row["raw_json"]))
            except (ValueError, KeyError, TypeError, json.JSONDecodeError):
                continue
        return out

    def save_vad_regions(
        self,
        *,
        media_asset_id: str,
        audio_stream_index: int,
        transcription_id: str | None,
        regions: list[SpeechRegion],
        vad_model: str,
        params_fingerprint: str,
    ) -> None:
        now = _utc_now()
        with self.db.write_transaction() as conn:
            conn.execute(
                "DELETE FROM vad_regions WHERE media_asset_id = ? AND audio_stream_index = ? AND params_fingerprint = ?;",
                (media_asset_id, int(audio_stream_index), params_fingerprint),
            )
            conn.executemany(
                """
                INSERT INTO vad_regions (
                    media_asset_id, audio_stream_index, transcription_id,
                    start_sec, end_sec, max_probability, vad_model, params_fingerprint, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                [
                    (
                        media_asset_id,
                        int(audio_stream_index),
                        transcription_id,
                        r.start_sec,
                        r.end_sec,
                        r.max_probability,
                        vad_model,
                        params_fingerprint,
                        now,
                    )
                    for r in regions
                ],
            )

    def get_vad_regions(
        self,
        media_asset_id: str,
        *,
        audio_stream_index: int | None = None,
    ) -> list[dict[str, Any]]:
        with self.db.read_connection() as conn:
            if audio_stream_index is not None:
                rows = conn.execute(
                    "SELECT * FROM vad_regions WHERE media_asset_id = ? AND audio_stream_index = ? ORDER BY start_sec ASC;",
                    (media_asset_id, int(audio_stream_index)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM vad_regions WHERE media_asset_id = ? ORDER BY start_sec ASC;",
                    (media_asset_id,),
                ).fetchall()
        return [dict(r) for r in rows]

    def finalize_transcription(
        self,
        *,
        transcription_id: str,
        segments: list[SegmentTiming],
        detected_language: str,
        language_probability: float | None,
        compute_device: str,
        compute_type: str,
        processing_duration_sec: float,
        validation: ValidationReport,
        expected_chunk_count: int,
    ) -> TranscriptionRecord:
        """Persist final segments/words transactionally; refuse completion if chunks are missing."""
        final_status = "review_required" if validation.status == "review_required" else "completed"
        now = _utc_now()
        with self.db.write_transaction() as conn:
            existing = conn.execute(
                "SELECT approved FROM transcriptions WHERE id = ?;", (transcription_id,)
            ).fetchone()
            if existing is None:
                raise KeyError(f"Transcription not found: {transcription_id}")
            if int(existing["approved"]) == 1:
                raise TranscriptApprovalProtectedError(
                    "Cannot overwrite an approved transcript without an explicit operation."
                )

            chunk_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM transcription_chunks WHERE transcription_id = ? AND status = 'completed';",
                    (transcription_id,),
                ).fetchone()[0]
            )
            if chunk_cnt < expected_chunk_count:
                raise RuntimeError(
                    f"Cannot complete transcript: {chunk_cnt}/{expected_chunk_count} chunks persisted."
                )

            conn.execute("DELETE FROM transcript_words WHERE transcription_id = ?;", (transcription_id,))
            conn.execute("DELETE FROM transcript_segments WHERE transcription_id = ?;", (transcription_id,))

            for seg in segments:
                seg_id = str(uuid.uuid4())
                conn.execute(
                    """
                    INSERT INTO transcript_segments (
                        id, transcription_id, chunk_index, segment_index,
                        start_sec, end_sec, text, avg_logprob, no_speech_prob, script_flags_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        seg_id,
                        transcription_id,
                        seg.chunk_index,
                        seg.segment_index,
                        seg.start_sec,
                        seg.end_sec,
                        seg.text,
                        seg.avg_logprob,
                        seg.no_speech_prob,
                        json.dumps(seg.script_flags, ensure_ascii=True, separators=(",", ":")),
                    ),
                )
                for w in seg.words:
                    conn.execute(
                        """
                        INSERT INTO transcript_words (
                            id, transcription_id, segment_id, word_index,
                            text, start_sec, end_sec, probability, timing_status, script_flags_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            str(uuid.uuid4()),
                            transcription_id,
                            seg_id,
                            w.word_index,
                            w.text,
                            w.start_sec,
                            w.end_sec,
                            w.probability,
                            w.timing_status,
                            json.dumps(w.script_flags, ensure_ascii=True, separators=(",", ":")),
                        ),
                    )

            conn.execute(
                """
                UPDATE transcriptions
                SET status = ?,
                    detected_language = ?,
                    language_probability = ?,
                    compute_device = ?,
                    compute_type = ?,
                    script_flags_json = ?,
                    validation_status = ?,
                    validation_issues_json = ?,
                    processing_duration_sec = ?,
                    completed_at = ?
                WHERE id = ?;
                """,
                (
                    final_status,
                    detected_language,
                    language_probability,
                    compute_device,
                    compute_type,
                    json.dumps(validation.script_summary, ensure_ascii=True, separators=(",", ":")),
                    validation.status,
                    json.dumps(validation.issues, ensure_ascii=True, separators=(",", ":")),
                    max(0.0, float(processing_duration_sec)),
                    now,
                    transcription_id,
                ),
            )
            row = conn.execute("SELECT * FROM transcriptions WHERE id = ?;", (transcription_id,)).fetchone()
        return _row_to_tx(row)

    def mark_status(self, transcription_id: str, status: str) -> None:
        with self.db.write_transaction() as conn:
            conn.execute(
                "UPDATE transcriptions SET status = ? WHERE id = ? AND approved = 0;",
                (status, transcription_id),
            )

    def set_approved(self, transcription_id: str, approved: bool) -> TranscriptionRecord:
        with self.db.write_transaction() as conn:
            conn.execute(
                "UPDATE transcriptions SET approved = ?, status = CASE WHEN ? = 1 THEN 'approved' ELSE status END WHERE id = ?;",
                (1 if approved else 0, 1 if approved else 0, transcription_id),
            )
            row = conn.execute("SELECT * FROM transcriptions WHERE id = ?;", (transcription_id,)).fetchone()
            if row is None:
                raise KeyError(f"Transcription not found: {transcription_id}")
        return _row_to_tx(row)

    def get_by_id(self, transcription_id: str) -> TranscriptionRecord | None:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM transcriptions WHERE id = ?;", (transcription_id,)).fetchone()
        return _row_to_tx(row) if row is not None else None

    def find_latest_matching(
        self,
        *,
        media_asset_id: str,
        audio_stream_index: int,
        settings_fingerprint: str,
        allow_incomplete: bool = False,
    ) -> TranscriptionRecord | None:
        statuses = ("completed", "review_required", "approved")
        if allow_incomplete:
            statuses = ("running", "interrupted", "failed", "completed", "review_required", "approved")
        placeholders = ",".join("?" for _ in statuses)
        with self.db.read_connection() as conn:
            row = conn.execute(
                f"""
                SELECT * FROM transcriptions
                WHERE media_asset_id = ? AND audio_stream_index = ?
                  AND settings_fingerprint = ? AND status IN ({placeholders})
                ORDER BY version DESC LIMIT 1;
                """,
                [media_asset_id, int(audio_stream_index), settings_fingerprint, *statuses],
            ).fetchone()
        return _row_to_tx(row) if row is not None else None

    def list_transcriptions(
        self,
        *,
        media_asset_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[TranscriptionRecord]:
        lim = min(200, max(1, int(limit)))
        off = max(0, int(offset))
        with self.db.read_connection() as conn:
            if media_asset_id:
                rows = conn.execute(
                    "SELECT * FROM transcriptions WHERE media_asset_id = ? ORDER BY created_at DESC LIMIT ? OFFSET ?;",
                    (media_asset_id, lim, off),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM transcriptions ORDER BY created_at DESC LIMIT ? OFFSET ?;",
                    (lim, off),
                ).fetchall()
        return [_row_to_tx(r) for r in rows]

    def get_segments(self, transcription_id: str, *, limit: int = 200, offset: int = 0) -> list[dict[str, Any]]:
        lim = min(1000, max(1, int(limit)))
        off = max(0, int(offset))
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM transcript_segments WHERE transcription_id = ? ORDER BY segment_index ASC LIMIT ? OFFSET ?;",
                (transcription_id, lim, off),
            ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "transcription_id": str(r["transcription_id"]),
                "chunk_index": int(r["chunk_index"]),
                "segment_index": int(r["segment_index"]),
                "start_sec": float(r["start_sec"]),
                "end_sec": float(r["end_sec"]),
                "text": str(r["text"]),
                "avg_logprob": r["avg_logprob"],
                "no_speech_prob": r["no_speech_prob"],
                "script_flags": json.loads(r["script_flags_json"] or "{}"),
            }
            for r in rows
        ]

    def get_words(self, transcription_id: str, *, limit: int = 500, offset: int = 0) -> list[dict[str, Any]]:
        lim = min(2000, max(1, int(limit)))
        off = max(0, int(offset))
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM transcript_words WHERE transcription_id = ? ORDER BY word_index ASC LIMIT ? OFFSET ?;",
                (transcription_id, lim, off),
            ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "transcription_id": str(r["transcription_id"]),
                "segment_id": str(r["segment_id"]),
                "word_index": int(r["word_index"]),
                "text": str(r["text"]),
                "start_sec": r["start_sec"],
                "end_sec": r["end_sec"],
                "probability": r["probability"],
                "timing_status": str(r["timing_status"]),
                "script_flags": json.loads(r["script_flags_json"] or "{}"),
            }
            for r in rows
        ]

    def export_dict(self, transcription_id: str) -> dict[str, Any]:
        rec = self.get_by_id(transcription_id)
        if rec is None:
            raise KeyError(f"Transcription not found: {transcription_id}")
        from dataclasses import asdict

        return {
            "transcription": asdict(rec),
            "segments": self.get_segments(transcription_id, limit=1000),
            "words": self.get_words(transcription_id, limit=2000),
        }
