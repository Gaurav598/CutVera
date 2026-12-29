"""Tests for MIT-reference-inspired & PDF-guide enhancements:
- NLE export (XMEML v4, FCPXML 1.9, SRT, VTT) with rational FPS, XML escaping, caption overrides & traversal defense
- Game HUD / subtitle framing advisor (`portrait_fit` vs `portrait_fill` + translucent outlines + motion guard)
- Non-destructive Devanagari -> Roman Hinglish `TextNormalizer` + Arabic-script guard
- OBS Replay Buffer & Facecam Scene-Item ROI helpers on `ObsWebSocketClient` (zero `StopStream`)
- Read-only Live Chat spike & `viewer_nominated` corroboration scorer (anti-spam + lag offset)
"""

from __future__ import annotations

import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.acquisition.live_chat import create_live_chat_collector, score_chat_windows
from app.acquisition.obs_ws import ObsWebSocketClient
from app.rendering.game_framing import (
    measure_fixed_outlines_from_frames,
    measure_side_detail_from_frames,
    recommend_game_framing,
    recommend_game_framing_from_scores,
)
from app.transcription.script_analysis import DevanagariHinglishNormalizer, romanize_devanagari_hinglish
from app.workspace.nle_export import (
    FrameRate,
    NleSource,
    build_fcpxml,
    build_timeline_segments,
    build_xmeml,
    escape_xml,
    fcpx_time,
    frame_rate_from_rational,
)
from tests.test_phase15_instagram import _make_reel_mp4
from tests.test_phase16_operations import _make_app, _seed_client_project_wi


def test_devanagari_hinglish_normalizer_and_arabic_guard() -> None:
    norm = DevanagariHinglishNormalizer()
    res = norm.normalize("क्या बात है भाई! OP clutch 🔥", source_language="hi", target_script="latin_hinglish")
    assert "kyaa" in res.lower() or "kya" in res.lower()
    assert "OP clutch 🔥" in res
    assert norm.normalize("कर", source_language="hi", target_script="latin_hinglish") == "kar"

    # Arabic/Urdu script MUST trigger review_required and remain unmodified!
    arabic_text = "السلام عليكم"
    out_ar, review_req = romanize_devanagari_hinglish(arabic_text)
    assert out_ar == arabic_text
    assert review_req is True

    # Pure Latin passes through cleanly without review flag
    out_en, rev_en = romanize_devanagari_hinglish("Nice shot!")
    assert out_en == "Nice shot!" and rev_en is False


def test_nle_export_xml_validity_escaping_and_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Unit: rational FPS, NTSC, FCPXML time math, illegal XML char stripping
    rate = frame_rate_from_rational(30000, 1001)
    assert rate == FrameRate(30000, 1001) and rate.is_ntsc is True
    assert fcpx_time(0, rate) == "0s"
    assert fcpx_time(1, rate) == "1001/30000s"
    assert "\x07" not in escape_xml("Bad\x07 <Clip> & 'Quote'")

    src = NleSource(
        file_url="file:///D:/Media/test%20clip.mp4",
        file_name="test & clip.mp4",
        duration_sec=10.0,
        width=1920,
        height=1080,
        rate=rate,
        has_audio=True,
        audio_channels=2,
        audio_sample_rate=48000,
    )
    segs = build_timeline_segments([(1.0, 4.0), (4.0, 6.0)], rate, 299)
    assert len(segs) == 1  # Contiguous pieces merged cleanly!

    xm = build_xmeml("My <Test> Clip", src, segs)
    fp = build_fcpxml("My <Test> Clip", src, segs)
    assert ET.fromstring(xm).tag == "xmeml"
    assert ET.fromstring(fp).tag == "fcpxml"
    assert "file://localhost/" in xm

    # API + caption_overrides + Roman Hinglish + traversal defense
    app, cfg, _yt, _ig, _fyt, _fig = _make_app(tmp_path, monkeypatch)
    media_id = app.state.ingest_service.import_local_file(
        str(_make_reel_mp4(cfg.ffmpeg.ffmpeg_path, tmp_path / "nle_src.mp4", size="640x360", dur="4.0"))
    ).asset.id
    _c1, _p1, wi1 = _seed_client_project_wi(app.state.db, media_id, "NLE Client")
    now = datetime.now(timezone.utc).isoformat()
    tx_id, seg_id, w1_id, w2_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    with app.state.db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO transcriptions (
                id, media_asset_id, version, status, audio_stream_index, source_duration_sec,
                model_name, model_repo, model_revision, compute_device, compute_type,
                settings_fingerprint, schema_version, created_at
            ) VALUES (?, ?, 1, 'completed', 0, 4.0, 'large-v3-turbo', 'repo', 'rev', 'cpu', 'int8', 'fp', 1, ?);
            """,
            (tx_id, media_id, now),
        )
        conn.execute(
            "INSERT INTO transcript_segments (id, transcription_id, chunk_index, segment_index, start_sec, end_sec, text) VALUES (?, ?, 0, 0, 0.0, 3.0, 'भाई कमाल');",
            (seg_id, tx_id),
        )
        conn.execute(
            "INSERT INTO transcript_words (id, transcription_id, segment_id, word_index, text, start_sec, end_sec, timing_status) VALUES (?, ?, ?, 0, 'भाई', 0.2, 0.9, 'valid');",
            (w1_id, tx_id, seg_id),
        )
        conn.execute(
            "INSERT INTO transcript_words (id, transcription_id, segment_id, word_index, text, start_sec, end_sec, timing_status) VALUES (?, ?, ?, 1, 'कमाल', 1.0, 1.8, 'valid');",
            (w2_id, tx_id, seg_id),
        )
        conn.execute(
            "INSERT INTO caption_overrides (id, work_item_id, transcript_word_id, original_text, override_text, hidden, updated_at) VALUES (?, ?, ?, 'कमाल', 'जबरदस्त', 0, ?);",
            (str(uuid.uuid4()), wi1, w2_id, now),
        )
        conn.execute("UPDATE clip_work_items SET transcript_id = ? WHERE id = ?;", (tx_id, wi1))

    with TestClient(app) as client:
        r_xml = client.post(f"/api/workspace/work-items/{wi1}/export-nle", json={"format": "xmeml", "romanize_hinglish": True})
        assert r_xml.status_code == 201 or r_xml.status_code == 200
        rj = r_xml.json()
        assert rj["primary_filename"].endswith(".xml")
        assert rj["srt_filename"].endswith(".srt")
        assert rj["cue_count"] == 1

        dl_srt = client.get(f"/api/workspace/nle-exports/{rj['srt_filename']}")
        assert dl_srt.status_code == 200
        assert "00:00:00,200 -->" in dl_srt.text
        # Override honored AND canonical transcript untouched!
        assert "जबरदस्त" not in dl_srt.text  # romanized!
        assert "bhaaee" in dl_srt.text.lower() and "jabaradast" in dl_srt.text.lower()
        with app.state.db.read_connection() as rconn:
            assert rconn.execute("SELECT text FROM transcript_words WHERE id = ?;", (w2_id,)).fetchone()[0] == "कमाल"

        r_vtt = client.post(f"/api/workspace/work-items/{wi1}/export-nle", json={"format": "vtt"})
        assert r_vtt.status_code == 200
        assert client.get(f"/api/workspace/nle-exports/{r_vtt.json()['primary_filename']}").text.startswith("WEBVTT")

        # Traversal rejected!
        assert client.get("/api/workspace/nle-exports/..%5C..%5Cconfig.toml").status_code in {400, 404}

        # Hinglish preview endpoint
        hp = client.post("/api/transcription/preview-hinglish", json={"text": "नमस्ते world"})
        assert hp.status_code == 200 and hp.json()["mutates_canonical_transcript"] is False


def test_game_framing_hud_clean_motion_and_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rng = np.random.default_rng(7)
    h, w = 180, 320
    # 1. Moving center + crisp static HUD box on left strip -> MUST recommend portrait_fit!
    hud_frames = []
    for _ in range(4):
        f = rng.integers(30, 120, size=(h, w)).astype(np.float32)
        # Static sharp minimap rectangle on far-left outside 9:16 crop (x=5..45)
        f[10:60, 5:45] = 20.0
        f[18:52, 13:37] = 240.0
        hud_frames.append(f)
    m_hud = measure_side_detail_from_frames(hud_frames)
    assert m_hud is not None and m_hud["hud"] >= 0.012
    assert recommend_game_framing_from_scores([m_hud]).recommended_layout == "portrait_fit"

    # 2. Moving center + NO static side pixels -> portrait_fill!
    clean_frames = [rng.integers(40, 180, size=(h, w)).astype(np.float32) for _ in range(4)]
    m_clean = measure_side_detail_from_frames(clean_frames)
    assert m_clean is not None and m_clean["hud"] < 0.012
    assert recommend_game_framing_from_scores([m_clean]).recommended_layout == "portrait_fill"

    # 3. Held static shot -> motion guard zeros HUD share!
    still_base = rng.integers(20, 220, size=(h, w)).astype(np.float32)
    m_still = measure_side_detail_from_frames([still_base.copy() for _ in range(4)])
    assert m_still is not None and m_still["hud"] == 0.0

    # 4. Translucent/static outline across 6 moving smooth frames -> detected cleanly!
    out_frames = []
    for i in range(6):
        f = np.full((h, w), float(50 + (i * 22) % 120), dtype=np.float32)
        f[:, (i * 40) % w : ((i * 40) % w) + 25] += 35.0
        f[20:100, 10:12] = 250.0
        f[20:100, 48:50] = 250.0
        f[20:22, 10:50] = 250.0
        f[98:100, 10:50] = 250.0
        out_frames.append(f)
    assert (measure_fixed_outlines_from_frames(out_frames) or 0.0) > 0.0

    # 5. Live FFmpeg integration via API on synthetic 16:9 clip
    app, cfg, _yt, _ig, _fyt, _fig = _make_app(tmp_path, monkeypatch)
    media_id = app.state.ingest_service.import_local_file(
        str(_make_reel_mp4(cfg.ffmpeg.ffmpeg_path, tmp_path / "gf.mp4", size="640x360", dur="3.0"))
    ).asset.id
    with TestClient(app) as client:
        r = client.post("/api/rendering/recommend-game-framing", json={"media_asset_id": media_id, "windows": [[0.2, 2.8]]})
        assert r.status_code == 200
        assert r.json()["recommended_layout"] in {"portrait_fit", "portrait_fill"}
        assert r.json()["moments_measured"] == 1


def test_obs_replay_buffer_and_facecam_roi_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, Any] | None]] = []

    class _FakeObs(ObsWebSocketClient):
        def __init__(self) -> None:
            super().__init__(host="127.0.0.1", port=4455, password="")

        def request(self, request_type: str, request_data: dict[str, Any] | None = None) -> dict[str, Any]:
            calls.append((request_type, request_data))
            if request_type == "GetCurrentProgramScene":
                return {"currentProgramSceneName": "Gameplay"}
            if request_type == "GetSceneItemList":
                return {"sceneItems": [{"sceneItemId": 7, "sourceName": "Streamer Facecam", "sceneItemEnabled": True}]}
            if request_type == "GetSceneItemTransform":
                return {
                    "sceneItemTransform": {
                        "positionX": 1400.0, "positionY": 720.0,
                        "sourceWidth": 1920.0, "sourceHeight": 1080.0,
                        "scaleX": 0.25, "scaleY": 0.25,
                        "cropLeft": 0.0, "cropRight": 0.0, "cropTop": 0.0, "cropBottom": 0.0,
                    }
                }
            if request_type == "GetReplayBufferStatus":
                return {"outputActive": True}
            if request_type == "GetLastReplayBufferReplay":
                return {"savedReplayPath": "D:/AutoClipperRecordings/Replay.mkv"}
            return {}

    obs = _FakeObs()
    obs.save_replay_buffer()
    roi = obs.query_facecam_roi()
    assert roi is not None and roi["source_name"] == "Streamer Facecam"
    assert roi["width"] == 480.0 and roi["height"] == 270.0
    assert all(req != "StopStream" for req, _ in calls)

    # API confirmation guard
    app, _cfg, _yt, _ig, _fyt, _fig = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        assert client.post("/api/acquisition/obs/replay-buffer/save", json={"explicit_operator_confirmed": False}).status_code == 400
        assert client.post("/api/acquisition/obs/replay-buffer/save", json={"host": "192.168.1.99", "explicit_operator_confirmed": True}).status_code == 403


def test_live_chat_anti_spam_lag_offset_and_viewer_nomination(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    messages = [
        # Spammer repeating same text 20 times at t=42s (shifted -12s -> t=30s)
        *[{"t": 42.0, "user": "spammer", "text": "CLIP IT OMG"} for _ in range(20)],
        # Real multi-user Hinglish + nomination burst reacting at t=72s (shifted -12s -> t=60s!)
        {"t": 72.0, "user": "u1", "text": "bhai khatarnak clutch! clip it"},
        {"t": 73.0, "user": "u2", "text": "OMG clip kar 🔥"},
        {"t": 74.0, "user": "u3", "text": "pagal moment lol 😂"},
        {"t": 75.0, "user": "u4", "text": "no way insane!"},
    ]
    res = score_chat_windows(messages, [0.0, 25.0, 55.0], clip_len_sec=20.0, chat_lag_offset_sec=12.0)
    w_quiet, w_spam, w_real = res[0], res[1], res[2]
    assert w_quiet["signal"] == 0.0
    # Single spammer CANNOT trigger viewer_nominated (>=2 unique users required)!
    assert w_spam["viewer_nominated"] is False
    assert w_real["viewer_nominated"] is True
    assert w_real["signal"] > w_spam["signal"]

    # Missing API keys degrade honestly without raising or leaking secrets
    col, lbl, reason = create_live_chat_collector("https://www.youtube.com/watch?v=dQw4w9WgXcQ", environ={})
    assert col is None and lbl == "unavailable" and "YOUTUBE_API_KEY" in (reason or "")
    col2, lbl2, _r2 = create_live_chat_collector("https://www.twitch.tv/demo", environ={})
    assert col2 is None and lbl2 == "unavailable"

    app, _cfg, _yt, _ig, _fyt, _fig = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        api_res = client.post(
            "/api/acquisition/live-chat/score-windows",
            json={"messages": messages, "window_starts": [0.0, 25.0, 55.0], "clip_len_sec": 20.0, "chat_lag_offset_sec": 12.0},
        )
        assert api_res.status_code == 200
        assert api_res.json()["windows"][2]["viewer_nominated"] is True
