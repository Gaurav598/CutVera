"""NLE timeline & caption exporter (XMEML v4, FCPXML 1.9, SRT, VTT).

Pure Python stdlib — zero extra dependencies.

Guarantees:
- Exact rational frame rates (NTSC 30000/1001, 24000/1001, etc.) so offsets match inside Premiere Pro,
  DaVinci Resolve, and Final Cut Pro without drift.
- Whole-frame alignment clamped strictly to source frame count.
- Strict XML 1.0 escaping (strips illegal control characters).
- Honors Phase 6 non-destructive `caption_overrides` without mutating canonical transcripts.
- Optional non-destructive Devanagari -> Roman Hinglish preview transliteration.
- Atomic `.part -> os.replace` writes strictly contained inside `data/exports/nle/`.
"""

from __future__ import annotations

import json
import math
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from app.config import ensure_within_root
from app.storage.database import Database
from app.transcription.script_analysis import romanize_devanagari_hinglish

NleFormat = Literal["xmeml", "fcpxml", "srt", "vtt"]

_STANDARD_RATES: tuple[tuple[int, int], ...] = (
    (24000, 1001), (24, 1), (25, 1),
    (30000, 1001), (30, 1),
    (48000, 1001), (48, 1), (50, 1),
    (60000, 1001), (60, 1),
    (120000, 1001), (120, 1),
)
_XML_ILLEGAL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


@dataclass(frozen=True)
class FrameRate:
    num: int
    den: int

    @property
    def is_ntsc(self) -> bool:
        return self.den == 1001

    @property
    def fps(self) -> float:
        return self.num / self.den


@dataclass(frozen=True)
class TimelineSegment:
    source_in: int
    duration: int
    offset: int


@dataclass(frozen=True)
class NleSource:
    file_url: str
    file_name: str
    duration_sec: float
    width: int
    height: int
    rate: FrameRate
    has_audio: bool
    audio_channels: int
    audio_sample_rate: int


def escape_xml(text: str) -> str:
    cleaned = _XML_ILLEGAL_RE.sub("", str(text or ""))
    return (
        cleaned.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def sanitize_export_stem(raw: str, fallback: str = "clip") -> str:
    cleaned = _UNSAFE_FILENAME_RE.sub("_", str(raw or "").strip()).strip(". _")
    if not cleaned:
        return fallback
    return cleaned[:80]


def snap_frame_rate(fps: float) -> FrameRate:
    if not (0.0 < fps < 1000.0):
        return FrameRate(30, 1)
    for num, den in _STANDARD_RATES:
        if abs((num / den) - fps) < 0.02:
            return FrameRate(num, den)
    ntsc = fps * 1.001
    if abs(ntsc - round(ntsc)) < 0.005 and round(ntsc) % 6 == 0:
        return FrameRate(int(round(ntsc)) * 1000, 1001)
    return FrameRate(max(1, int(round(fps))), 1)


def frame_rate_from_rational(num: int | None, den: int | None, fallback_fps: float = 30.0) -> FrameRate:
    if num and den and num > 0 and den > 0:
        if den in (1, 1001) and (num / den) < 1000.0:
            return FrameRate(int(num), int(den))
        return snap_frame_rate(num / den)
    return snap_frame_rate(fallback_fps)


def to_frame(sec: float, rate: FrameRate) -> int:
    return int(round((max(0.0, sec) * rate.num) / rate.den + 1e-9))


def frames_to_seconds(frames: int, rate: FrameRate) -> float:
    return (frames * rate.den) / rate.num


def source_frame_count(source: NleSource) -> int:
    return max(1, int(math.floor((max(0.0, source.duration_sec) * source.rate.num) / source.rate.den + 1e-6)))


def fcpx_time(frames: int, rate: FrameRate) -> str:
    if frames <= 0:
        return "0s"
    numerator = frames * rate.den
    divisor = math.gcd(numerator, rate.num)
    n = numerator // divisor
    d = rate.num // divisor
    return f"{n}s" if d == 1 else f"{n}/{d}s"


def _fcpx_audio_rate(hz: int) -> str:
    if abs(hz - 44100) < 1:
        return "44.1k"
    return "96k" if hz >= 96000 else "48k"


def _localhost_file_url(file_url: str) -> str:
    return re.sub(r"^file:///", "file://localhost/", file_url)


def build_timeline_segments(ranges_sec: list[tuple[float, float]], rate: FrameRate, max_frames: int) -> list[TimelineSegment]:
    out: list[TimelineSegment] = []
    offset = 0
    for start_s, end_s in ranges_sec:
        s_f = min(to_frame(start_s, rate), max_frames)
        e_f = min(to_frame(end_s, rate), max_frames)
        if e_f <= s_f:
            continue
        if out and out[-1].source_in + out[-1].duration == s_f:
            prev = out[-1]
            out[-1] = TimelineSegment(prev.source_in, prev.duration + (e_f - s_f), prev.offset)
        else:
            out.append(TimelineSegment(s_f, e_f - s_f, offset))
        offset += e_f - s_f
    return out


def build_fcpxml(name: str, source: NleSource, segments: list[TimelineSegment]) -> str:
    rate = source.rate
    total_dur = segments[-1].offset + segments[-1].duration if segments else 0
    safe_name = escape_xml(name or "CutVera Clip")
    asset_name = escape_xml(Path(source.file_name).stem or "source")
    clips = "\n".join(
        f'            <asset-clip ref="r2" name="{asset_name}" offset="{fcpx_time(s.offset, rate)}" '
        f'start="{fcpx_time(s.source_in, rate)}" duration="{fcpx_time(s.duration, rate)}" tcFormat="NDF"'
        f'{" audioRole=\"dialogue\"" if source.has_audio else ""}/>'
        for s in segments
    )
    if source.has_audio:
        a_ch = max(1, source.audio_channels)
        audio_attrs = f' hasAudio="1" audioSources="1" audioChannels="{a_ch}" audioRate="{int(round(source.audio_sample_rate))}"'
        seq_audio = f' audioLayout="{"mono" if a_ch == 1 else "stereo"}" audioRate="{_fcpx_audio_rate(source.audio_sample_rate)}"'
    else:
        audio_attrs = ' hasAudio="0"'
        seq_audio = ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<!DOCTYPE fcpxml>\n"
        '<fcpxml version="1.9">\n'
        "  <resources>\n"
        f'    <format id="r1" frameDuration="{fcpx_time(1, rate)}" width="{source.width}" height="{source.height}"/>\n'
        f'    <asset id="r2" name="{asset_name}" start="0s" duration="{fcpx_time(source_frame_count(source), rate)}" hasVideo="1" format="r1"{audio_attrs}>\n'
        f'      <media-rep kind="original-media" src="{escape_xml(source.file_url)}"/>\n'
        "    </asset>\n"
        "  </resources>\n"
        "  <library>\n"
        '    <event name="CutVera">\n'
        f'      <project name="{safe_name}">\n'
        f'        <sequence format="r1" duration="{fcpx_time(total_dur, rate)}" tcStart="0s" tcFormat="NDF"{seq_audio}>\n'
        "          <spine>\n"
        f"{clips}\n"
        "          </spine>\n"
        "        </sequence>\n"
        "      </project>\n"
        "    </event>\n"
        "  </library>\n"
        "</fcpxml>\n"
    )


def _xmeml_rate(rate: FrameRate, indent: str) -> str:
    return (
        f"{indent}<rate>\n"
        f"{indent}  <timebase>{int(round(rate.num / rate.den))}</timebase>\n"
        f"{indent}  <ntsc>{'TRUE' if rate.is_ntsc else 'FALSE'}</ntsc>\n"
        f"{indent}</rate>"
    )


def build_xmeml(name: str, source: NleSource, segments: list[TimelineSegment]) -> str:
    """Final Cut Pro 7 XML (`xmeml` v4) compatible with Adobe Premiere Pro & DaVinci Resolve."""
    rate = source.rate
    channels = min(2, max(1, source.audio_channels)) if source.has_audio else 0
    total_src = source_frame_count(source)
    total_dur = segments[-1].offset + segments[-1].duration if segments else 0
    safe_name = escape_xml(name or "CutVera Clip")
    safe_file = escape_xml(source.file_name)

    def _vid_id(k: int) -> str:
        return f"clipitem-v{k + 1}"

    def _aud_id(ch: int, k: int) -> str:
        return f"clipitem-a{ch + 1}-{k + 1}"

    def _links(k: int, indent: str) -> str:
        parts = [
            f"{indent}<link>\n{indent}  <linkclipref>{_vid_id(k)}</linkclipref>\n"
            f"{indent}  <mediatype>video</mediatype>\n{indent}  <trackindex>1</trackindex>\n"
            f"{indent}  <clipindex>{k + 1}</clipindex>\n{indent}</link>"
        ]
        for ch in range(channels):
            parts.append(
                f"{indent}<link>\n{indent}  <linkclipref>{_aud_id(ch, k)}</linkclipref>\n"
                f"{indent}  <mediatype>audio</mediatype>\n{indent}  <trackindex>{ch + 1}</trackindex>\n"
                f"{indent}  <clipindex>{k + 1}</clipindex>\n{indent}  <groupindex>1</groupindex>\n{indent}</link>"
            )
        return "\n".join(parts)

    audio_block = (
        "\n    <audio>\n"
        "      <samplecharacteristics>\n"
        "        <depth>16</depth>\n"
        f"        <samplerate>{int(round(source.audio_sample_rate))}</samplerate>\n"
        "      </samplecharacteristics>\n"
        f"      <channelcount>{channels}</channelcount>\n"
        "    </audio>"
        if channels
        else ""
    )
    file_full = (
        '            <file id="file-1">\n'
        f"              <name>{safe_file}</name>\n"
        f"              <pathurl>{escape_xml(_localhost_file_url(source.file_url))}</pathurl>\n"
        f"{_xmeml_rate(rate, '              ')}\n"
        f"              <duration>{total_src}</duration>\n"
        "              <timecode>\n"
        f"{_xmeml_rate(rate, '                ')}\n"
        "                <string>00:00:00:00</string>\n"
        "                <frame>0</frame>\n"
        "                <displayformat>NDF</displayformat>\n"
        "              </timecode>\n"
        "              <media>\n"
        "                <video>\n"
        "                  <samplecharacteristics>\n"
        f"{_xmeml_rate(rate, '                    ')}\n"
        f"                    <width>{source.width}</width>\n"
        f"                    <height>{source.height}</height>\n"
        "                    <pixelaspectratio>square</pixelaspectratio>\n"
        "                  </samplecharacteristics>\n"
        "                </video>"
        f"{audio_block}\n"
        "              </media>\n"
        "            </file>"
    )

    def _clipitem(cid: str, seg: TimelineSegment, k: int, body: str) -> str:
        return (
            f'          <clipitem id="{cid}">\n'
            "            <masterclipid>masterclip-1</masterclipid>\n"
            f"            <name>{safe_file}</name>\n"
            "            <enabled>TRUE</enabled>\n"
            f"            <duration>{total_src}</duration>\n"
            f"{_xmeml_rate(rate, '            ')}\n"
            f"            <start>{seg.offset}</start>\n"
            f"            <end>{seg.offset + seg.duration}</end>\n"
            f"            <in>{seg.source_in}</in>\n"
            f"            <out>{seg.source_in + seg.duration}</out>\n"
            f"{body}\n"
            f"{_links(k, '            ')}\n"
            "          </clipitem>"
        )

    video_items = "\n".join(
        _clipitem(_vid_id(k), s, k, file_full if k == 0 else '            <file id="file-1"/>')
        for k, s in enumerate(segments)
    )
    audio_tracks = ""
    if channels:
        track_blocks = []
        for ch in range(channels):
            a_items = "\n".join(
                _clipitem(
                    _aud_id(ch, k),
                    s,
                    k,
                    '            <file id="file-1"/>\n'
                    "            <sourcetrack>\n"
                    "              <mediatype>audio</mediatype>\n"
                    f"              <trackindex>{ch + 1}</trackindex>\n"
                    "            </sourcetrack>",
                )
                for k, s in enumerate(segments)
            )
            track_blocks.append(f"        <track>\n{a_items}\n        </track>")
        audio_tracks = (
            "\n        <format>\n"
            "          <samplecharacteristics>\n"
            "            <depth>16</depth>\n"
            f"            <samplerate>{int(round(source.audio_sample_rate))}</samplerate>\n"
            "          </samplecharacteristics>\n"
            "        </format>\n"
            + "\n".join(track_blocks)
        )

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<!DOCTYPE xmeml>\n"
        '<xmeml version="4">\n'
        '  <sequence id="sequence-1">\n'
        f"    <name>{safe_name}</name>\n"
        f"    <duration>{total_dur}</duration>\n"
        f"{_xmeml_rate(rate, '    ')}\n"
        "    <timecode>\n"
        f"{_xmeml_rate(rate, '      ')}\n"
        "      <string>00:00:00:00</string>\n"
        "      <frame>0</frame>\n"
        "      <displayformat>NDF</displayformat>\n"
        "    </timecode>\n"
        "    <media>\n"
        "      <video>\n"
        "        <format>\n"
        "          <samplecharacteristics>\n"
        f"{_xmeml_rate(rate, '            ')}\n"
        f"            <width>{source.width}</width>\n"
        f"            <height>{source.height}</height>\n"
        "            <pixelaspectratio>square</pixelaspectratio>\n"
        "          </samplecharacteristics>\n"
        "        </format>\n"
        "        <track>\n"
        f"{video_items}\n"
        "        </track>\n"
        "      </video>\n"
        f"      <audio>{audio_tracks}\n"
        "      </audio>\n"
        "    </media>\n"
        "  </sequence>\n"
        "</xmeml>\n"
    )


def _fmt_ts(sec: float, *, sep: str) -> str:
    ms = max(0, int(round(sec * 1000.0)))
    h = ms // 3_600_000
    m = (ms % 3_600_000) // 60_000
    s = (ms % 60_000) // 1000
    rem = ms % 1000
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{rem:03d}"


def build_subtitle_cues(
    words: list[dict[str, Any]],
    *,
    clip_start_sec: float,
    clip_end_sec: float,
    words_per_cue: int = 3,
    romanize_hinglish: bool = False,
) -> list[tuple[float, float, str]]:
    """Group clip-relative words into crisp cues without modifying canonical word records."""
    eligible: list[tuple[float, float, str]] = []
    for w in words:
        if w.get("hidden"):
            continue
        ws, we = w.get("start_sec"), w.get("end_sec")
        if ws is None or we is None:
            continue
        if we <= clip_start_sec or ws >= clip_end_sec:
            continue
        txt = str(w.get("text") or "").strip()
        if not txt:
            continue
        if romanize_hinglish:
            txt, _ = romanize_devanagari_hinglish(txt)
        eligible.append((max(0.0, float(ws) - clip_start_sec), min(clip_end_sec - clip_start_sec, float(we) - clip_start_sec), txt))
    if not eligible:
        return []
    step = max(1, min(8, int(words_per_cue)))
    cues: list[tuple[float, float, str]] = []
    for i in range(0, len(eligible), step):
        grp = eligible[i : i + step]
        s_t = grp[0][0]
        e_t = max(grp[-1][1], s_t + 0.08)
        cues.append((s_t, e_t, " ".join(item[2] for item in grp)))
    return cues


def format_srt(cues: list[tuple[float, float, str]]) -> str:
    return "\n".join(
        f"{idx}\n{_fmt_ts(s, sep=',')} --> {_fmt_ts(e, sep=',')}\n{txt}\n"
        for idx, (s, e, txt) in enumerate(cues, start=1)
    )


def format_vtt(cues: list[tuple[float, float, str]]) -> str:
    body = "\n".join(
        f"{_fmt_ts(s, sep='.')} --> {_fmt_ts(e, sep='.')}\n{txt}\n"
        for s, e, txt in cues
    )
    return "WEBVTT\n\n" + body


def _write_atomic(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.part")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


class NleExportService:
    """Exports an existing ClipWorkItem as XMEML/FCPXML timeline + SRT/VTT captions."""

    def __init__(self, *, db: Database, data_dir: Path) -> None:
        self.db = db
        self.data_dir = data_dir.resolve()
        self.export_dir = ensure_within_root(self.data_dir / "exports" / "nle", self.data_dir, label="nle_exports")

    def export_work_item(
        self,
        work_item_id: str,
        *,
        fmt: NleFormat = "xmeml",
        words_per_cue: int = 3,
        romanize_hinglish: bool = False,
    ) -> dict[str, Any]:
        with self.db.read_connection() as conn:
            wi = conn.execute("SELECT * FROM clip_work_items WHERE id = ?;", (work_item_id,)).fetchone()
            if wi is None:
                raise KeyError("Clip work item not found.")
            asset = conn.execute("SELECT * FROM media_assets WHERE id = ?;", (wi["media_asset_id"],)).fetchone()
            if asset is None:
                raise KeyError("Linked media asset not found.")
            tx_id = wi["transcript_id"]
            if not tx_id:
                row_tx = conn.execute(
                    "SELECT id FROM transcriptions WHERE media_asset_id = ? ORDER BY version DESC LIMIT 1;",
                    (asset["id"],),
                ).fetchone()
                tx_id = row_tx["id"] if row_tx else None

            words: list[dict[str, Any]] = []
            if tx_id:
                overrides = {
                    str(r["transcript_word_id"]): (str(r["override_text"]), bool(r["hidden"]))
                    for r in conn.execute(
                        "SELECT transcript_word_id, override_text, hidden FROM caption_overrides WHERE work_item_id = ?;",
                        (work_item_id,),
                    ).fetchall()
                }
                for wr in conn.execute(
                    "SELECT id, text, start_sec, end_sec, timing_status FROM transcript_words WHERE transcription_id = ? ORDER BY word_index ASC;",
                    (tx_id,),
                ).fetchall():
                    wid = str(wr["id"])
                    ov_txt, is_hidden = overrides.get(wid, (str(wr["text"]), False))
                    words.append(
                        {
                            "text": ov_txt,
                            "hidden": is_hidden,
                            "start_sec": wr["start_sec"],
                            "end_sec": wr["end_sec"],
                        }
                    )

        start_s = float(wi["resolved_start_sec"])
        end_s = float(wi["resolved_end_sec"])
        if end_s <= start_s:
            raise ValueError("Clip work item has zero or negative duration.")

        media_path = ensure_within_root(self.data_dir / str(asset["managed_rel_path"]), self.data_dir, label="media_asset")
        audio_streams = json.loads(asset["audio_streams_json"] or "[]")
        has_audio = int(asset["audio_stream_count"] or 0) > 0
        a_ch = int(audio_streams[0].get("channels") or 2) if (has_audio and audio_streams) else (2 if has_audio else 0)
        a_sr = int(audio_streams[0].get("sample_rate") or 48000) if (has_audio and audio_streams) else 48000
        rate = frame_rate_from_rational(asset["frame_rate_num"], asset["frame_rate_den"])

        source = NleSource(
            file_url=media_path.as_uri(),
            file_name=str(asset["original_filename"]),
            duration_sec=float(asset["duration_sec"] or end_s),
            width=int(asset["width"] or 1920),
            height=int(asset["height"] or 1080),
            rate=rate,
            has_audio=has_audio,
            audio_channels=a_ch,
            audio_sample_rate=a_sr,
        )
        segments = build_timeline_segments([(start_s, end_s)], rate, source_frame_count(source))
        if not segments:
            raise ValueError("Trimmed clip is shorter than one source frame.")

        clip_name = str(wi["title"] or Path(source.file_name).stem or "clip")
        stem = f"{sanitize_export_stem(clip_name)}_{work_item_id[:8]}"
        cues = build_subtitle_cues(
            words,
            clip_start_sec=start_s,
            clip_end_sec=end_s,
            words_per_cue=words_per_cue,
            romanize_hinglish=romanize_hinglish,
        )

        self.export_dir.mkdir(parents=True, exist_ok=True)
        files_created: list[str] = []
        primary_file = ""
        srt_file: str | None = None

        if fmt in ("xmeml", "fcpxml"):
            xml_text = build_fcpxml(clip_name, source, segments) if fmt == "fcpxml" else build_xmeml(clip_name, source, segments)
            ext = ".fcpxml" if fmt == "fcpxml" else ".xml"
            out_path = self.export_dir / f"{stem}{ext}"
            _write_atomic(out_path, xml_text)
            primary_file = out_path.name
            files_created.append(out_path.name)
            if cues:
                srt_path = self.export_dir / f"{stem}.srt"
                _write_atomic(srt_path, format_srt(cues))
                srt_file = srt_path.name
                files_created.append(srt_path.name)
        elif fmt == "srt":
            out_path = self.export_dir / f"{stem}.srt"
            _write_atomic(out_path, format_srt(cues))
            primary_file = out_path.name
            srt_file = out_path.name
            files_created.append(out_path.name)
        elif fmt == "vtt":
            out_path = self.export_dir / f"{stem}.vtt"
            _write_atomic(out_path, format_vtt(cues))
            primary_file = out_path.name
            files_created.append(out_path.name)
        else:
            raise ValueError(f"Unsupported NLE format: {fmt!r}")

        return {
            "work_item_id": work_item_id,
            "format": fmt,
            "primary_filename": primary_file,
            "srt_filename": srt_file,
            "files": files_created,
            "segments": len(segments),
            "cue_count": len(cues),
            "frame_rate": f"{rate.num}/{rate.den}",
            "romanize_hinglish": romanize_hinglish,
            "note": "Cut list & captions only — reframing, zoom, and burned-in ASS styling stay inside CutVera renders.",
        }

    def resolve_export_file(self, filename: str) -> Path:
        raw = str(filename or "").strip()
        if not raw or "/" in raw or "\\" in raw or ".." in raw or "\x00" in raw:
            raise ValueError("Invalid export filename.")
        target = ensure_within_root(self.export_dir / raw, self.export_dir, label="nle_export_file")
        if not target.is_file():
            raise FileNotFoundError("Export file not found.")
        return target
