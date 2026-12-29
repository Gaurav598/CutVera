"""Deterministic local motion-graphics layer for CutVera.

Generates strictly sanitized ASS vector/text overlay events (lower thirds, speaker cards,
topic labels, callouts, watermarks, section indicators, decorative lines, background panels,
emphasis annotations) plus smooth FFmpeg progress-bar overlay filter chains.

Zero Remotion, zero cloud APIs, zero raw user filter strings, zero ASS tag injection.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from app.rendering.captions import escape_ass_text, hex_to_ass_color
from app.rendering.edl import MotionOverlayElement


@dataclass(frozen=True)
class MotionPlan:
    ass_styles: tuple[str, ...]
    ass_events: tuple[str, ...]
    ffmpeg_progress_bars: tuple[dict[str, Any], ...]
    overlay_count: int
    active_types: tuple[str, ...]
    warnings: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "overlay_count": self.overlay_count,
            "active_types": list(self.active_types),
            "progress_bar_count": len(self.ffmpeg_progress_bars),
            "warnings": list(self.warnings),
        }


def _ass_rgb_alpha(hex_rgb: str, opacity: float, *, cmd_c: str = "\\1c", cmd_a: str = "\\1a") -> str:
    """Return valid ASS color (`&HBBGGRR&`) paired with separate alpha tag (`&HAA&`)."""
    aa = int(round((1.0 - max(0.05, min(1.0, opacity))) * 255))
    return f"{cmd_c}{hex_to_ass_color(hex_rgb, alpha=0)}{cmd_a}&H{aa:02X}&"


def _fmt_t(sec: float) -> str:
    total_cs = max(0, int(round(sec * 100.0)))
    cs = total_cs % 100
    total_s = total_cs // 100
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _rect_draw(w: int, h: int) -> str:
    ww = max(2, int(w))
    hh = max(2, int(h))
    return f"{{\\p1}}m 0 0 l {ww} 0 l {ww} {hh} l 0 {hh}{{\\p0}}"


def _anchor_xy(el: MotionOverlayElement, out_w: int, out_h: int) -> tuple[int, int, int]:
    """Return `(x, y, ass_alignment)` honoring safe margins."""
    pad_x = max(36, int(round(out_w * 0.06)))
    pad_y = max(48, int(round(out_h * 0.055)))
    mapping = {
        "top_left": (pad_x, pad_y, 7),
        "top_center": (out_w // 2, pad_y, 8),
        "top_right": (out_w - pad_x, pad_y, 9),
        "center": (out_w // 2, out_h // 2, 5),
        "bottom_left": (pad_x, int(round(out_h * 0.72)), 1),
        "bottom_center": (out_w // 2, int(round(out_h * 0.72)), 2),
        "bottom_right": (out_w - pad_x, int(round(out_h * 0.72)), 3),
        "custom": (int(round(el.x_norm * out_w)), int(round(el.y_norm * out_h)), 7),
    }
    return mapping.get(el.position, (pad_x, int(round(out_h * 0.72)), 1))


def _motion_tags(
    el: MotionOverlayElement,
    x: int,
    y: int,
    out_w: int,
    out_h: int,
    dur_sec: float,
) -> str:
    """Build deterministic ASS fade/slide/scale animation tags with simple easing accel."""
    anim_ms = max(0, min(int(round(dur_sec * 450)), int(round(el.anim_duration_sec * 1000))))
    accel = 1.0 if el.easing == "linear" else (0.55 if el.easing == "ease_out" else 0.75)
    fade_in = anim_ms if el.animation_in == "fade" else min(120, anim_ms)
    fade_out = anim_ms if el.animation_out == "fade" else min(120, anim_ms)
    slide_px_x = max(24, int(round(out_w * 0.09)))
    slide_px_y = max(18, int(round(out_h * 0.035)))

    tags: list[str] = []
    if fade_in > 0 or fade_out > 0:
        tags.append(f"\\fad({fade_in},{fade_out})")

    if el.animation_in == "slide_left" and anim_ms > 0:
        tags.append(f"\\move({x - slide_px_x},{y},{x},{y},0,{anim_ms})")
    elif el.animation_in == "slide_right" and anim_ms > 0:
        tags.append(f"\\move({x + slide_px_x},{y},{x},{y},0,{anim_ms})")
    elif el.animation_in == "slide_up" and anim_ms > 0:
        tags.append(f"\\move({x},{y + slide_px_y},{x},{y},0,{anim_ms})")
    elif el.animation_in == "slide_down" and anim_ms > 0:
        tags.append(f"\\move({x},{y - slide_px_y},{x},{y},0,{anim_ms})")
    else:
        tags.append(f"\\pos({x},{y})")

    if el.animation_in == "scale" and anim_ms > 0:
        tags.append(f"\\fscx86\\fscy86\\t(0,{anim_ms},{accel:.2f},\\fscx100\\fscy100)")

    return "".join(tags)


def build_motion_plan(
    *,
    overlays: Sequence[MotionOverlayElement],
    duration_sec: float,
    out_width: int,
    out_height: int,
    latin_font: str = "Arial",
    default_accent_hex: str = "#38BDF8",
    caption_band_norm: tuple[float, float, float, float] | None = None,
) -> MotionPlan:
    """Compile typed MotionOverlayElements into ASS events & FFmpeg progress bars."""
    dur = max(0.1, float(duration_sec))
    out_w = max(160, int(out_width))
    out_h = max(160, int(out_height))
    scale_f = out_h / 1920.0
    base_alpha = lambda op: int(round((1.0 - max(0.05, min(1.0, op))) * 255))

    styles: list[str] = [
        f"Style: MotionText,{escape_ass_text(latin_font)},{max(18, int(round(36 * scale_f)))},"
        f"&H00FFFFFF&,&H00FFFFFF&,&H00000000&,&H80000000&,-1,0,0,0,100,100,0,0,1,2.0,1.0,7,0,0,0,1",
        f"Style: MotionSub,{escape_ass_text(latin_font)},{max(14, int(round(26 * scale_f)))},"
        f"&H00E2E8F0&,&H00E2E8F0&,&H00000000&,&H80000000&,0,0,0,0,100,100,0,0,1,1.6,0.8,7,0,0,0,1",
        f"Style: MotionShape,{escape_ass_text(latin_font)},10,&H00FFFFFF&,&H00FFFFFF&,&H00000000&,&H00000000&,"
        f"0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1",
    ]
    events: list[str] = []
    progress_bars: list[dict[str, Any]] = []
    active_types: list[str] = []
    warnings: list[str] = []
    count = 0

    for el in overlays:
        if not el.enabled:
            continue
        st = max(0.0, min(dur - 0.05, float(el.start_sec)))
        en = dur if el.end_sec is None else max(st + 0.05, min(dur, float(el.end_sec)))
        el_dur = en - st
        accent = el.accent_color_hex or default_accent_hex
        fg_hex = el.color_hex or "#FFFFFF"
        bg_hex = el.bg_color_hex or "#0F172A"
        fg_tag = _ass_rgb_alpha(fg_hex, el.opacity, cmd_c="\\c", cmd_a="\\1a")
        ac_tag = _ass_rgb_alpha(accent, min(1.0, el.opacity), cmd_c="\\1c", cmd_a="\\1a")
        ac_bord_tag = _ass_rgb_alpha(accent, min(1.0, el.opacity), cmd_c="\\3c", cmd_a="\\3a")
        bg_tag = _ass_rgb_alpha(bg_hex, min(0.86, el.opacity), cmd_c="\\1c", cmd_a="\\1a")
        sub_tag = _ass_rgb_alpha("#CBD5E1", el.opacity, cmd_c="\\c", cmd_a="\\1a")

        if el.element_type == "progress_bar":
            bar_w = max(20, (int(round(el.w_norm * out_w)) // 2) * 2)
            bar_h = max(4, (int(round(el.h_norm * out_h)) // 2) * 2)
            bar_x = max(0, min(out_w - bar_w, int(round(el.x_norm * out_w))))
            bar_y = max(0, min(out_h - bar_h, int(round(el.y_norm * out_h))))
            progress_bars.append(
                {
                    "id": el.id,
                    "x": bar_x,
                    "y": bar_y,
                    "w": bar_w,
                    "h": bar_h,
                    "color_hex": accent.lstrip("#"),
                    "bg_hex": bg_hex.lstrip("#"),
                    "opacity": round(el.opacity, 3),
                    "start_sec": round(st, 3),
                    "end_sec": round(en, 3),
                }
            )
            active_types.append(el.element_type)
            count += 1
            continue

        x, y, align = _anchor_xy(el, out_w, out_h)
        # Warn if a bottom-region motion graphic collides directly with the active caption band.
        if caption_band_norm is not None and el.position in {"bottom_left", "bottom_center", "bottom_right"}:
            _, cy, _, ch = caption_band_norm
            y_n = y / out_h
            if cy <= y_n <= (cy + ch):
                warnings.append(f"Motion overlay '{el.id}' sits near the active caption band; verify spacing.")

        safe_text = escape_ass_text(el.text)
        safe_sub = escape_ass_text(el.subtitle)
        fs_main = max(16, int(round((el.font_size or 36) * scale_f)))
        fs_sub = max(14, int(round(fs_main * 0.68)))
        t0, t1 = _fmt_t(st), _fmt_t(en)
        mtags = _motion_tags(el, x, y, out_w, out_h, el_dur)

        if el.element_type in {"lower_third", "speaker_card"}:
            panel_w = max(int(round(out_w * 0.56)), min(int(round(out_w * 0.84)), int(round(max(len(safe_text), len(safe_sub)) * fs_main * 0.58 + 70 * scale_f))))
            panel_h = int(round((fs_main + (fs_sub + 14 * scale_f if safe_sub else 0)) + 28 * scale_f))
            # Convert bottom anchors neatly to top-left box coordinates.
            px = int(round(out_w * 0.06)) if el.position != "top_right" else out_w - panel_w - int(round(out_w * 0.06))
            py = int(round(out_h * 0.14)) if el.position.startswith("top") else int(round(out_h * 0.60))
            bar_w = max(4, int(round(10 * scale_f)))
            mt_box = _motion_tags(el, px, py, out_w, out_h, el_dur)
            mt_txt = _motion_tags(el, px + bar_w + int(round(18 * scale_f)), py + int(round(12 * scale_f)), out_w, out_h, el_dur)
            events.append(f"Dialogue: 3,{t0},{t1},MotionShape,,0,0,0,,{{\\an7{mt_box}{bg_tag}\\bord0\\shad0}}{_rect_draw(panel_w, panel_h)}")
            events.append(f"Dialogue: 4,{t0},{t1},MotionShape,,0,0,0,,{{\\an7{mt_box}{ac_tag}\\bord0\\shad0}}{_rect_draw(bar_w, panel_h)}")
            if safe_text:
                events.append(f"Dialogue: 5,{t0},{t1},MotionText,,0,0,0,,{{\\an7{mt_txt}\\fs{fs_main}{fg_tag}\\bord0}}{safe_text}")
            if safe_sub:
                mt_sub = _motion_tags(el, px + bar_w + int(round(18 * scale_f)), py + int(round(fs_main + 16 * scale_f)), out_w, out_h, el_dur)
                events.append(f"Dialogue: 5,{t0},{t1},MotionSub,,0,0,0,,{{\\an7{mt_sub}\\fs{fs_sub}{sub_tag}\\bord0}}{safe_sub}")
        elif el.element_type in {"topic_label", "section_indicator", "callout", "annotation"}:
            pill_fs = max(16, int(round((el.font_size or 30) * scale_f)))
            pill_w = max(int(round(180 * scale_f)), min(int(round(out_w * 0.88)), int(round(len(safe_text) * pill_fs * 0.60 + 48 * scale_f))))
            pill_h = int(round(pill_fs + 22 * scale_f))
            px = (out_w - pill_w) // 2 if "center" in el.position else (out_w - pill_w - int(round(out_w * 0.06)) if el.position.endswith("right") else int(round(out_w * 0.06)))
            py = int(round(out_h * 0.09)) if el.position.startswith("top") else (int(round(out_h * 0.44)) if el.position == "center" else int(round(out_h * 0.59)))
            mt_box = _motion_tags(el, px, py, out_w, out_h, el_dur)
            mt_txt = _motion_tags(el, px + pill_w // 2, py + pill_h // 2, out_w, out_h, el_dur)
            events.append(f"Dialogue: 3,{t0},{t1},MotionShape,,0,0,0,,{{\\an7{mt_box}{bg_tag}\\bord2{ac_bord_tag}\\shad0}}{_rect_draw(pill_w, pill_h)}")
            if safe_text:
                events.append(f"Dialogue: 4,{t0},{t1},MotionText,,0,0,0,,{{\\an5{mt_txt}\\fs{pill_fs}{fg_tag}\\bord0}}{safe_text}")
        elif el.element_type in {"shape_line", "background_panel"}:
            sw = max(8, int(round(el.w_norm * out_w)))
            sh = max(3, int(round((el.h_norm if el.element_type == "background_panel" else max(0.004, min(0.02, el.h_norm))) * out_h)))
            sx = int(round(el.x_norm * out_w))
            sy = int(round(el.y_norm * out_h))
            col_tag = bg_tag if el.element_type == "background_panel" else ac_tag
            mt_s = _motion_tags(el, sx, sy, out_w, out_h, el_dur)
            events.append(f"Dialogue: 2,{t0},{t1},MotionShape,,0,0,0,,{{\\an7{mt_s}{col_tag}\\bord0\\shad0}}{_rect_draw(sw, sh)}")
        elif el.element_type == "watermark":
            if safe_text:
                wm_fs = max(14, int(round((el.font_size or 28) * scale_f)))
                events.append(f"Dialogue: 4,{t0},{t1},MotionText,,0,0,0,,{{\\an{align}{mtags}\\fs{wm_fs}{fg_tag}\\bord1.5\\3c&H000000&\\3a&H80&}}{safe_text}")

        active_types.append(el.element_type)
        count += 1

    return MotionPlan(
        ass_styles=tuple(styles),
        ass_events=tuple(events),
        ffmpeg_progress_bars=tuple(progress_bars),
        overlay_count=count,
        active_types=tuple(active_types),
        warnings=tuple(warnings),
    )
