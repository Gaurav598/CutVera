"""API routes for MIT-reference-inspired & PDF-guide enhancements:
- NLE timeline & caption export (XMEML v4, FCPXML 1.9, SRT, VTT)
- Game HUD / subtitle framing advisor (`portrait_fit` vs `portrait_fill`)
- Non-destructive Devanagari -> Roman Hinglish preview normalizer
- Explicit OBS Replay Buffer save ("Clip It Now") & Facecam ROI query
- Live-chat spike & viewer-nomination window scorer
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from app.acquisition.live_chat import score_chat_windows
from app.acquisition.obs_adapter import _read_obs_password_env
from app.acquisition.obs_ws import ObsWebSocketClient, ObsWebSocketError
from app.config import ConfigError, ensure_within_root
from app.storage.paths import UnsafePathError
from app.rendering.game_framing import recommend_game_framing
from app.transcription.script_analysis import romanize_devanagari_hinglish

extras_router = APIRouter(tags=["workflow-enhancements"])


def _uuid(raw: str, label: str) -> str:
    try:
        return str(uuid.UUID(str(raw).strip()))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail=f"Invalid {label} identifier.") from exc


class NleExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    format: Literal["xmeml", "fcpxml", "srt", "vtt"] = "xmeml"
    words_per_cue: int = Field(default=3, ge=1, le=8)
    romanize_hinglish: bool = False


class GameFramingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    media_asset_id: str = Field(min_length=1, max_length=64)
    windows: list[list[float]] = Field(default_factory=list, max_length=6)


class HinglishPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(max_length=10_000)


class ObsActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str = Field(default="127.0.0.1", min_length=1, max_length=128)
    port: int = Field(default=4455, ge=1024, le=65535)
    explicit_operator_confirmed: bool = False


class ObsFacecamRoiRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str = Field(default="127.0.0.1", min_length=1, max_length=128)
    port: int = Field(default=4455, ge=1024, le=65535)
    source_name_hint: str = Field(default="facecam", min_length=1, max_length=128)
    scene_name: str | None = Field(default=None, max_length=128)


class ChatWindowScoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    messages: list[dict[str, Any]] = Field(default_factory=list, max_length=50_000)
    window_starts: list[float] = Field(min_length=1, max_length=500)
    clip_len_sec: float = Field(default=30.0, gt=1.0, le=300.0)
    chat_lag_offset_sec: float = Field(default=12.0, ge=-60.0, le=120.0)
    min_nomination_chatters: int = Field(default=2, ge=2, le=50)


@extras_router.post("/api/workspace/work-items/{work_item_id}/export-nle")
def export_work_item_nle(work_item_id: str, body: NleExportRequest, request: Request) -> dict[str, Any]:
    wid = _uuid(work_item_id, "work_item")
    try:
        return request.app.state.nle_export_service.export_work_item(
            wid,
            fmt=body.format,
            words_per_cue=body.words_per_cue,
            romanize_hinglish=body.romanize_hinglish,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, ConfigError, UnsafePathError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@extras_router.get("/api/workspace/nle-exports/{filename}")
def download_nle_export(filename: str, request: Request) -> FileResponse:
    try:
        target = request.app.state.nle_export_service.resolve_export_file(filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    media_type = "application/xml" if target.suffix.lower() in {".xml", ".fcpxml"} else "text/plain; charset=utf-8"
    return FileResponse(target, media_type=media_type, filename=target.name)


@extras_router.post("/api/rendering/recommend-game-framing")
def api_recommend_game_framing(body: GameFramingRequest, request: Request) -> dict[str, Any]:
    mid = _uuid(body.media_asset_id, "media_asset")
    cfg = request.app.state.config
    data_dir = cfg.resolved_data_dir(request.app.state.base_dir)
    with request.app.state.db.read_connection() as conn:
        asset = conn.execute(
            "SELECT managed_rel_path, duration_sec, width, height FROM media_assets WHERE id = ?;",
            (mid,),
        ).fetchone()
    if asset is None:
        raise HTTPException(status_code=404, detail="Media asset not found.")
    try:
        video_path = ensure_within_root(data_dir / str(asset["managed_rel_path"]), data_dir, label="media_asset")
    except (ConfigError, UnsafePathError) as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    dur = float(asset["duration_sec"] or 0.0)
    wins: list[tuple[float, float]] = []
    if body.windows:
        for pair in body.windows:
            if len(pair) == 2 and pair[1] > pair[0] >= 0.0:
                wins.append((float(pair[0]), float(pair[1])))
    elif dur > 0.0:
        span = min(10.0, max(2.0, dur / 4.0))
        for frac in (0.2, 0.5, 0.8):
            s = max(0.0, min(dur - span, dur * frac - span / 2.0))
            wins.append((s, min(dur, s + span)))

    rec = recommend_game_framing(
        ffmpeg_exe=cfg.ffmpeg.ffmpeg_path,
        video_path=video_path,
        width=int(asset["width"] or 0),
        height=int(asset["height"] or 0),
        windows=wins,
    )
    return {"media_asset_id": mid, **rec.to_dict()}


@extras_router.post("/api/transcription/preview-hinglish")
def preview_roman_hinglish(body: HinglishPreviewRequest) -> dict[str, Any]:
    candidate, review_required = romanize_devanagari_hinglish(body.text)
    return {
        "original": body.text,
        "hinglish_candidate": candidate,
        "review_required": review_required,
        "mutates_canonical_transcript": False,
        "note": (
            "Arabic/Urdu script detected — left unmodified for human review."
            if review_required
            else "Non-destructive preview only; canonical SQLite transcript is never overwritten."
        ),
    }


def _check_obs_host_loopback_or_lan(host: str, allow_lan: bool) -> None:
    cleaned = host.strip()
    if cleaned in {"127.0.0.1", "localhost", "::1"}:
        return
    if not allow_lan:
        raise HTTPException(
            status_code=403,
            detail="Remote OBS hosts require acquisition.allow_private_lan_obs = true in config.toml.",
        )


@extras_router.post("/api/acquisition/obs/replay-buffer/save")
def obs_save_replay_buffer(body: ObsActionRequest, request: Request) -> dict[str, Any]:
    if not body.explicit_operator_confirmed:
        raise HTTPException(status_code=400, detail="Explicit operator confirmation required to save OBS Replay Buffer.")
    cfg = request.app.state.config.acquisition
    _check_obs_host_loopback_or_lan(body.host, cfg.allow_private_lan_obs)
    pw, _src = _read_obs_password_env(cfg.obs_password_env)
    try:
        with ObsWebSocketClient(host=body.host, port=body.port, password=pw, timeout_sec=5.0) as client:
            status = client.get_replay_buffer_status()
            if not status.get("outputActive"):
                raise HTTPException(status_code=409, detail="OBS Replay Buffer is not currently active.")
            client.save_replay_buffer()
            last = client.get_last_replay_buffer_replay()
            return {"saved": True, "saved_replay_path": str(last.get("savedReplayPath") or "")}
    except ObsWebSocketError as exc:
        raise HTTPException(status_code=502, detail=f"OBS error ({exc.code}): {exc.message}") from exc


@extras_router.post("/api/acquisition/obs/facecam-roi")
def obs_query_facecam_roi(body: ObsFacecamRoiRequest, request: Request) -> dict[str, Any]:
    cfg = request.app.state.config.acquisition
    _check_obs_host_loopback_or_lan(body.host, cfg.allow_private_lan_obs)
    pw, _src = _read_obs_password_env(cfg.obs_password_env)
    try:
        with ObsWebSocketClient(host=body.host, port=body.port, password=pw, timeout_sec=5.0) as client:
            roi = client.query_facecam_roi(source_name_hint=body.source_name_hint, scene_name=body.scene_name)
    except ObsWebSocketError as exc:
        raise HTTPException(status_code=502, detail=f"OBS error ({exc.code}): {exc.message}") from exc
    if roi is None:
        return {"found": False, "source_name_hint": body.source_name_hint, "roi": None}
    return {"found": True, "source_name_hint": body.source_name_hint, "roi": roi}


@extras_router.post("/api/acquisition/live-chat/score-windows")
def api_score_chat_windows(body: ChatWindowScoreRequest) -> dict[str, Any]:
    results = score_chat_windows(
        body.messages,
        body.window_starts,
        body.clip_len_sec,
        chat_lag_offset_sec=body.chat_lag_offset_sec,
        min_nomination_chatters=body.min_nomination_chatters,
    )
    return {
        "windows": results,
        "chat_lag_offset_sec": body.chat_lag_offset_sec,
        "anti_spam_per_user_dedup": True,
    }
