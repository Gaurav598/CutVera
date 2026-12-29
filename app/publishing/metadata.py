"""Metadata template rendering and optional local-only Ollama draft suggestion helper.

Never fabricates titles, descriptions, or claims without real transcript/template input.
Zero cloud AI calls; degrades cleanly when Ollama is unavailable.
"""

from __future__ import annotations

import json
import re
from typing import Any

import httpx

from app.publishing.schemas import YOUTUBE_DESCRIPTION_MAX_CHARS, YOUTUBE_TITLE_MAX_CHARS


def render_metadata_template(
    template: dict[str, Any] | None,
    *,
    fallback_title: str = "",
    project_name: str = "",
    client_name: str = "",
) -> dict[str, Any]:
    ctx = {
        "title": fallback_title.strip(),
        "project": project_name.strip(),
        "client": client_name.strip(),
    }

    def _sub(raw: str) -> str:
        out = str(raw or "")
        for k, v in ctx.items():
            out = out.replace(f"{{{{{k}}}}}", v).replace(f"{{{k}}}", v)
        return out.strip()

    if not template:
        return {
            "title": fallback_title.strip()[:YOUTUBE_TITLE_MAX_CHARS],
            "description": "",
            "tags": [],
            "category_id": "22",
            "default_language": "en",
            "made_for_kids": False,
            "playlist_id": None,
            "default_privacy": "private",
        }
    return {
        "title": (_sub(template.get("title_template", "")) or fallback_title.strip())[:YOUTUBE_TITLE_MAX_CHARS],
        "description": _sub(template.get("description_template", ""))[:YOUTUBE_DESCRIPTION_MAX_CHARS],
        "tags": list(template.get("tags") or []),
        "category_id": str(template.get("category_id") or "22"),
        "default_language": str(template.get("default_language") or "en"),
        "made_for_kids": bool(template.get("made_for_kids", False)),
        "playlist_id": template.get("default_playlist_id"),
        "default_privacy": str(template.get("default_privacy") or "private"),
    }


def suggest_metadata_local_ai(
    *,
    ollama_base_url: str,
    model_name: str,
    clip_title: str,
    transcript_excerpt: str,
    timeout_sec: float = 20.0,
) -> dict[str, Any]:
    """Optional loopback-only local Ollama draft generator (strictly advisory, user must review)."""
    excerpt = re.sub(r"\s+", " ", str(transcript_excerpt or "")).strip()[:1200]
    if not excerpt:
        return {
            "source": "deterministic_fallback",
            "advisory": True,
            "title": clip_title[:YOUTUBE_TITLE_MAX_CHARS],
            "description": "",
            "tags": [],
            "note": "No transcript excerpt available for local AI draft suggestion.",
        }
    prompt = (
        "Generate a factual, non-clickbait YouTube draft JSON with keys "
        '{"title": string <= 90 chars, "description": string <= 400 chars, "tags": list of <= 6 short strings}. '
        "Use ONLY facts present in the excerpt below; do not invent claims, metrics, or promises.\n"
        f"Excerpt: {excerpt}"
    )
    try:
        with httpx.Client(timeout=timeout_sec) as client:
            resp = client.post(
                f"{ollama_base_url.rstrip('/')}/api/generate",
                json={"model": model_name, "prompt": prompt, "stream": False, "format": "json"},
            )
            if resp.status_code != 200:
                raise RuntimeError(f"Ollama HTTP {resp.status_code}")
            raw_text = str(resp.json().get("response") or "")
            parsed = json.loads(raw_text)
            return {
                "source": f"local_ollama:{model_name}",
                "advisory": True,
                "title": str(parsed.get("title") or clip_title).strip()[:YOUTUBE_TITLE_MAX_CHARS],
                "description": str(parsed.get("description") or "").strip()[:YOUTUBE_DESCRIPTION_MAX_CHARS],
                "tags": [str(t).strip()[:40] for t in (parsed.get("tags") or []) if str(t).strip()][:10],
                "note": "Draft generated locally by Ollama — review and edit before publishing.",
            }
    except Exception as exc:
        return {
            "source": "deterministic_fallback",
            "advisory": True,
            "title": clip_title[:YOUTUBE_TITLE_MAX_CHARS],
            "description": "",
            "tags": [],
            "note": f"Local Ollama unavailable ({type(exc).__name__}); fill metadata manually.",
        }
