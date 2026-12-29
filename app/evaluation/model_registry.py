"""Auditable model metadata & license provenance registry (authoritative upstream verification)."""

from __future__ import annotations

import json
import urllib.request
from datetime import datetime, timezone
from typing import Any

from app.storage.database import Database


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


# Verified strictly from authoritative upstream Hugging Face model cards / GitHub releases (2026-12-28).
# No licenses inferred from publisher name or model family!
AUTHORITATIVE_MODEL_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "id": "model_whisper_large_v3_turbo",
        "model_name": "faster-whisper large-v3-turbo",
        "local_digest": "0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf",
        "family": "whisper",
        "purpose": "Primary local speech recognition & word-level timestamps",
        "quantization": "int8_float16 (CUDA) / int8 (CPU)",
        "size_bytes": 1_621_665_983,
        "installed_locally": 1,
        "repo_url": "https://huggingface.co/mobiuslabsgmbh/faster-whisper-large-v3-turbo",
        "license_spdx": "MIT",
        "license_source_url": "https://huggingface.co/mobiuslabsgmbh/faster-whisper-large-v3-turbo",
        "commercial_use_status": "PERMISSIVE",
        "redistribution_status": "ALLOWED_WITH_NOTICE",
        "verification_status": "VERIFIED_UPSTREAM",
        "notes": "OpenAI Whisper upstream weights converted for CTranslate2; retain MIT notice.",
    },
    {
        "id": "model_silero_vad_v5",
        "model_name": "silero_vad_v5.onnx",
        "local_digest": "v5.1.2",
        "family": "silero-vad",
        "purpose": "CPU ONNX voice activity detection & pause boundaries",
        "quantization": "FP32 ONNX",
        "size_bytes": 2_327_524,
        "installed_locally": 1,
        "repo_url": "https://github.com/snakers4/silero-vad",
        "license_spdx": "MIT",
        "license_source_url": "https://github.com/snakers4/silero-vad/blob/master/LICENSE",
        "commercial_use_status": "PERMISSIVE",
        "redistribution_status": "ALLOWED_WITH_NOTICE",
        "verification_status": "VERIFIED_UPSTREAM",
        "notes": "SHA-256 pinned in app/transcription/vad.py.",
    },
    {
        "id": "model_yunet_2023mar",
        "model_name": "face_detection_yunet_2023mar.onnx",
        "local_digest": "48b10fa505aeb51fbd127fc60a5c660040e823b7",
        "family": "yunet",
        "purpose": "CPU ONNX face-region detection for reframing",
        "quantization": "FP32 ONNX",
        "size_bytes": 232_589,
        "installed_locally": 1,
        "repo_url": "https://github.com/opencv/opencv_zoo/tree/48b10fa505aeb51fbd127fc60a5c660040e823b7/models/face_detection_yunet",
        "license_spdx": "MIT",
        "license_source_url": "https://github.com/opencv/opencv_zoo/blob/48b10fa505aeb51fbd127fc60a5c660040e823b7/models/face_detection_yunet/LICENSE",
        "commercial_use_status": "PERMISSIVE",
        "redistribution_status": "ALLOWED_WITH_NOTICE",
        "verification_status": "VERIFIED_UPSTREAM",
        "notes": "SHA-256 pinned in app/rendering/face_detector.py; non-biometric.",
    },
    {
        "id": "model_ollama_qwen3_5_4b",
        "model_name": "qwen3.5:4b",
        "local_digest": "d8b0f5e9760cd168",
        "family": "qwen35",
        "purpose": "Local visual reasoning comparison candidate (capabilities: completion, vision, tools, thinking)",
        "quantization": "Q4_K_M",
        "size_bytes": 3_324_173_934,
        "installed_locally": 1,
        "repo_url": "https://huggingface.co/Qwen/Qwen3.5-4B",
        "license_spdx": "Apache-2.0",
        "license_source_url": "https://huggingface.co/Qwen/Qwen3.5-4B",
        "commercial_use_status": "PERMISSIVE_WITH_NOTICE",
        "redistribution_status": "REVIEW_QUANT_WRAPPER",
        "verification_status": "VERIFIED_UPSTREAM",
        "notes": "Verified live in Ollama /api/tags & /api/show on 2026-12-29 (4.2B, Q4_K_M, embedded Apache-2.0 license, parent_model='model.gguf'). Review GGUF wrapper provenance before redistributing weights.",
    },
    {
        "id": "model_ollama_qwen3_vl_4b",
        "model_name": "qwen3-vl:4b",
        "local_digest": "a1b29c246319cdcb",
        "family": "qwen3vl",
        "purpose": "Optional local multimodal visual/text reasoning (not loaded by default)",
        "quantization": "Q4_K_M",
        "size_bytes": 3_336_619_180,
        "installed_locally": 1,
        "repo_url": "https://huggingface.co/Qwen/Qwen3-VL-4B-Instruct",
        "license_spdx": "Apache-2.0",
        "license_source_url": "https://huggingface.co/Qwen/Qwen3-VL-4B-Instruct",
        "commercial_use_status": "PERMISSIVE_WITH_NOTICE",
        "redistribution_status": "REVIEW_QUANT_WRAPPER",
        "verification_status": "VERIFIED_UPSTREAM",
        "notes": "Local Ollama parent: dhiltgen/qwen3-vl:4b-thinking-q4_K_M-llamacpp. Upstream Qwen3-VL-4B is Apache-2.0; review third-party GGUF wrapper before redistributing weights.",
    },
    {
        "id": "model_ollama_nomic_embed",
        "model_name": "nomic-embed-text:latest",
        "local_digest": "0a109f422b47e3a3",
        "family": "nomic-bert",
        "purpose": "Optional local text embeddings (137M)",
        "quantization": "F16",
        "size_bytes": 274_302_450,
        "installed_locally": 1,
        "repo_url": "https://huggingface.co/nomic-ai/nomic-embed-text-v1.5",
        "license_spdx": "Apache-2.0",
        "license_source_url": "https://huggingface.co/nomic-ai/nomic-embed-text-v1.5",
        "commercial_use_status": "PERMISSIVE_WITH_NOTICE",
        "redistribution_status": "ALLOWED_WITH_NOTICE",
        "verification_status": "VERIFIED_UPSTREAM",
        "notes": "Retain Apache-2.0 copyright and NOTICE.",
    },
    {
        "id": "model_ollama_ornith_1_5_9b",
        "model_name": "ornith-1.5:9b",
        "local_digest": "e5df7dcdd8a26399",
        "family": "qwen35",
        "purpose": "Optional local 9B LLM (exceeds 8 GB VRAM alongside Whisper — disabled by default)",
        "quantization": "Q4_K_M",
        "size_bytes": 6_550_813_657,
        "installed_locally": 1,
        "repo_url": "https://huggingface.co/ornith-ai/Ornith-1.5-9B",
        "license_spdx": "MIT",
        "license_source_url": "https://huggingface.co/ornith-ai/Ornith-1.5-9B",
        "commercial_use_status": "PERMISSIVE",
        "redistribution_status": "REVIEW_QUANT_WRAPPER",
        "verification_status": "NEEDS_REVIEW",
        "notes": "Upstream ornith-ai/Ornith-1.5-9B is MIT; live Ollama /api/show on 2026-12-29 returned EMPTY license and EMPTY parent_model. Keep NEEDS_REVIEW and blocked from silent commercial activation.",
    },
    {
        "id": "model_ollama_nanbeige_4_3_3b",
        "model_name": "nanbeige/Nanbeige4.3-3B:q4_k_m",
        "local_digest": "91f000a282ff5812",
        "family": "nanbeige",
        "purpose": "Optional local L2 advisory LLM (disabled by default)",
        "quantization": "Q4_K_M",
        "size_bytes": 2_793_675_600,
        "installed_locally": 1,
        "repo_url": "https://huggingface.co/Nanbeige/Nanbeige4.3-3B",
        "license_spdx": "Apache-2.0",
        "license_source_url": "https://huggingface.co/Nanbeige/Nanbeige4.3-3B",
        "commercial_use_status": "PERMISSIVE_WITH_NOTICE",
        "redistribution_status": "REVIEW_QUANT_WRAPPER",
        "verification_status": "VERIFIED_UPSTREAM",
        "notes": "Local parent: Nanbeige4.3-3B-Q4_K_M.gguf; retain Apache-2.0 notices.",
    },
    {
        "id": "model_ollama_inkling_2_mini",
        "model_name": "inkling-2-mini:latest",
        "local_digest": "",
        "family": "inkling-2-mini",
        "purpose": "Previously observed 19 GB MoE model — NOT loaded, NOT present in current Ollama /api/tags",
        "quantization": "unknown",
        "size_bytes": 0,
        "installed_locally": 0,
        "repo_url": "https://huggingface.co/thinkingmachines/Inkling-2-Mini",
        "license_spdx": "Apache-2.0",
        "license_source_url": "https://huggingface.co/thinkingmachines/Inkling-2-Mini",
        "commercial_use_status": "PERMISSIVE_WITH_NOTICE",
        "redistribution_status": "REVIEW_QUANT_WRAPPER",
        "verification_status": "NOT_INSTALLED",
        "notes": "Confirmed absent from loopback Ollama /api/tags on 2026-12-29 audit; exceeds 8 GB VRAM / 16 GB RAM budget.",
    },
)


def seed_model_registry(db: Database) -> None:
    now = _utc_now()
    with db.write_transaction() as conn:
        for m in AUTHORITATIVE_MODEL_CATALOG:
            conn.execute(
                """
                INSERT INTO model_registry_audit (
                    id, model_name, local_digest, family, purpose, quantization, size_bytes,
                    installed_locally, repo_url, license_spdx, license_source_url,
                    commercial_use_status, redistribution_status, verification_status, notes, verified_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(model_name) DO UPDATE SET
                    local_digest = excluded.local_digest,
                    size_bytes = excluded.size_bytes,
                    installed_locally = excluded.installed_locally,
                    license_spdx = excluded.license_spdx,
                    license_source_url = excluded.license_source_url,
                    commercial_use_status = excluded.commercial_use_status,
                    redistribution_status = excluded.redistribution_status,
                    verification_status = excluded.verification_status,
                    notes = excluded.notes,
                    verified_at = excluded.verified_at;
                """,
                (
                    m["id"], m["model_name"], m["local_digest"], m["family"], m["purpose"],
                    m["quantization"], int(m["size_bytes"]), int(m["installed_locally"]),
                    m["repo_url"], m["license_spdx"], m["license_source_url"],
                    m["commercial_use_status"], m["redistribution_status"],
                    m["verification_status"], m["notes"], now,
                ),
            )


def refresh_ollama_presence(db: Database, *, base_url: str = "http://127.0.0.1:11434", timeout_sec: float = 2.0) -> list[dict[str, Any]]:
    """Read-only check against loopback Ollama /api/tags (never pulls or loads any model)."""
    try:
        with urllib.request.urlopen(f"{base_url.rstrip('/')}/api/tags", timeout=timeout_sec) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        present = {str(m["name"]): m for m in (payload.get("models") or []) if m.get("name")}
    except Exception:
        return list_model_registry(db)

    now = _utc_now()
    tracked_names = (
        "qwen3.5:4b",
        "qwen3-vl:4b",
        "nomic-embed-text:latest",
        "ornith-1.5:9b",
        "nanbeige/Nanbeige4.3-3B:q4_k_m",
        "inkling-2-mini:latest",
    )
    with db.write_transaction() as conn:
        for name in tracked_names:
            if name in present:
                m = present[name]
                det = m.get("details") or {}
                conn.execute(
                    "UPDATE model_registry_audit SET installed_locally = 1, local_digest = ?, size_bytes = ?, quantization = COALESCE(NULLIF(?, ''), quantization), verified_at = ? WHERE model_name = ?;",
                    (str(m.get("digest", ""))[:16], int(m.get("size") or 0), str(det.get("quantization_level") or ""), now, name),
                )
            else:
                conn.execute(
                    "UPDATE model_registry_audit SET installed_locally = 0, verification_status = 'NOT_INSTALLED', verified_at = ? WHERE model_name = ?;",
                    (now, name),
                )
        # Surface any newly installed Ollama tags transparently as NEEDS_REVIEW.
        known = {m["model_name"] for m in AUTHORITATIVE_MODEL_CATALOG}
        for name, m in present.items():
            if name in known:
                continue
            det = m.get("details") or {}
            conn.execute(
                """
                INSERT INTO model_registry_audit (
                    id, model_name, local_digest, family, purpose, quantization, size_bytes,
                    installed_locally, repo_url, license_spdx, license_source_url,
                    commercial_use_status, redistribution_status, verification_status, notes, verified_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, '', 'NEEDS_REVIEW', '', 'NEEDS_REVIEW', 'NEEDS_REVIEW', 'NEEDS_REVIEW', ?, ?)
                ON CONFLICT(model_name) DO UPDATE SET
                    installed_locally = 1,
                    local_digest = excluded.local_digest,
                    size_bytes = excluded.size_bytes,
                    verified_at = excluded.verified_at;
                """,
                (
                    f"model_ollama_{name.replace('/', '_').replace(':', '_')}",
                    name,
                    str(m.get("digest", ""))[:16],
                    str(det.get("family") or ""),
                    f"Auto-discovered local Ollama model (capabilities: {', '.join(m.get('capabilities') or [])})",
                    str(det.get("quantization_level") or ""),
                    int(m.get("size") or 0),
                    "Discovered dynamically via loopback /api/tags; verify upstream license before commercial use.",
                    now,
                ),
            )
    return list_model_registry(db)


def list_model_registry(db: Database) -> list[dict[str, Any]]:
    with db.read_connection() as conn:
        rows = conn.execute("SELECT * FROM model_registry_audit ORDER BY installed_locally DESC, model_name ASC;").fetchall()
    return [{**dict(r), "installed_locally": bool(r["installed_locally"])} for r in rows]
