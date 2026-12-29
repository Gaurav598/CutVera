"""Typed FFmpeg filter-graph & argv command builder (shell=False, zero raw user filters).

Phase 13 additions:
- Dimmed blurred background for portrait_fit (`blur_dim_brightness`).
- Dynamic zoompan camera motion with bounded piecewise-linear keyframes.
- Restrained transitions (`fade_black`, `blur_in`/`blur_out`, in-place `emphasis_freezes`).
- Smooth FFmpeg progress-bar overlay layers positioned safely outside video subject crop.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

from app.rendering.edl import EmphasisFreeze
from app.rendering.layouts import LayoutPlan
from app.rendering.profiles import ExportProfileSchema
from app.rendering.tracking import CropPoint


def escape_ffmpeg_filter_path(path: Path) -> str:
    """Escape a local Windows/POSIX path strictly for FFmpeg filter options (ass='...')."""
    raw = str(path.resolve()).replace("\\", "/")
    return (
        raw.replace(":", "\\:")
        .replace("'", "\\'")
        .replace(",", "\\,")
        .replace("[", "\\[")
        .replace("]", "\\]")
    )


def _simplify_crop_points(points: Sequence[CropPoint], max_points: int = 16) -> list[CropPoint]:
    if len(points) <= max_points:
        return list(points)
    step = (len(points) - 1) / (max_points - 1)
    idxs = sorted({int(round(i * step)) for i in range(max_points)} | {0, len(points) - 1})
    return [points[i] for i in idxs]


def _simplify_tuples(pts: Sequence[tuple[float, float, float, float]], max_points: int = 12) -> list[tuple[float, float, float, float]]:
    if len(pts) <= max_points:
        return list(pts)
    step = (len(pts) - 1) / (max_points - 1)
    idxs = sorted({int(round(i * step)) for i in range(max_points)} | {0, len(pts) - 1})
    return [pts[i] for i in idxs]


def build_dynamic_crop_expr(
    points: Sequence[CropPoint],
    *,
    crop_w: int,
    src_w: int,
    crop_h: int,
    src_h: int,
) -> tuple[str, str]:
    """Build bounded piecewise-linear FFmpeg crop x(t), y(t) expressions."""
    max_x = max(0, src_w - crop_w)
    max_y = max(0, src_h - crop_h)
    pts = _simplify_crop_points(points)
    if len(pts) <= 1:
        if not pts:
            return str(max_x // 2), str(max_y // 2)
        px = max(0, min(max_x, int(round(pts[0].center_x_norm * src_w - crop_w / 2.0))))
        py = max(0, min(max_y, int(round(pts[0].center_y_norm * src_h - crop_h / 2.0))))
        return str(px), str(py)

    xs = [max(0, min(max_x, int(round(p.center_x_norm * src_w - crop_w / 2.0)))) for p in pts]
    ys = [max(0, min(max_y, int(round(p.center_y_norm * src_h - crop_h / 2.0)))) for p in pts]
    if max(xs) - min(xs) <= 4 and max(ys) - min(ys) <= 4:
        return str(xs[0]), str(ys[0])

    def _piecewise(vals: list[int], bound: int) -> str:
        expr = str(vals[-1])
        for i in range(len(pts) - 2, -1, -1):
            t0 = pts[i].timestamp_sec
            t1 = pts[i + 1].timestamp_sec
            v0 = vals[i]
            v1 = vals[i + 1]
            dt = max(0.05, t1 - t0)
            seg = f"{v0}+({v1 - v0})*(t-{t0:.3f})/{dt:.3f}" if v1 != v0 else str(v0)
            expr = f"if(lt(t,{t1:.3f}),{seg},{expr})"
        return f"max(0,min({bound},{expr}))"

    return _piecewise(xs, max_x), _piecewise(ys, max_y)


def build_zoompan_filter(
    zoom_points: Sequence[tuple[float, float, float, float]],
    *,
    out_width: int,
    out_height: int,
    fps: int,
) -> str | None:
    """Build bounded piecewise-linear zoompan expression preserving constant WxH output."""
    pts = _simplify_tuples(zoom_points)
    if len(pts) < 2 or max(p[1] for p in pts) <= 1.01:
        return None
    eff_fps = max(12, int(fps))

    def _pw(idx: int, lo: float, hi: float) -> str:
        expr = f"{pts[-1][idx]:.4f}"
        for i in range(len(pts) - 2, -1, -1):
            t0, t1 = pts[i][0], pts[i + 1][0]
            v0, v1 = pts[i][idx], pts[i + 1][idx]
            dt = max(0.05, t1 - t0)
            seg = f"{v0:.4f}+({v1 - v0:.4f})*(on/{eff_fps}-{t0:.3f})/{dt:.3f}" if abs(v1 - v0) > 1e-4 else f"{v0:.4f}"
            expr = f"if(lt(on/{eff_fps},{t1:.3f}),{seg},{expr})"
        return f"max({lo:.3f},min({hi:.3f},{expr}))"

    z_expr = _pw(1, 1.0, 1.5)
    fx_expr = _pw(2, 0.0, 1.0)
    fy_expr = _pw(3, 0.0, 1.0)
    x_expr = f"max(0,min(iw-iw/zoom,({fx_expr})*iw-iw/zoom/2))"
    y_expr = f"max(0,min(ih-ih/zoom,({fy_expr})*ih-ih/zoom/2))"
    return f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}':d=1:s={int(out_width)}x{int(out_height)}:fps={eff_fps}"


def build_video_filter_complex(
    *,
    layout: LayoutPlan,
    ass_path: Path | None = None,
    logo_input_index: int | None = None,
    logo_placement: str = "top_right",
    logo_scale_ratio: float = 0.14,
    logo_pad_px: int = 44,
    fade_in_sec: float = 0.0,
    fade_out_sec: float = 0.0,
    intro_transition: str = "hard_cut",
    intro_duration_sec: float = 0.0,
    outro_transition: str = "hard_cut",
    outro_duration_sec: float = 0.0,
    emphasis_freezes: Sequence[EmphasisFreeze] = (),
    progress_bars: Sequence[dict[str, Any]] = (),
    duration_sec: float = 0.0,
    target_fps: int = 30,
) -> str:
    """Construct a typed, deterministic FFmpeg filter_complex graph for all 6 layouts + Phase 13 polish."""
    out_w = int(layout.out_width)
    out_h = int(layout.out_height)
    blur = max(4, min(60, int(layout.background_blur_sigma)))
    dim = max(-0.5, min(0.1, float(layout.blur_dim_brightness)))
    border = max(0, min(16, int(layout.border_px)))
    chains: list[str] = []

    if layout.mode == "portrait_fit":
        eq_dim = f",eq=brightness={dim:.3f}" if abs(dim) >= 0.01 else ""
        chains.append(
            f"[0:v]split=2[bg0][fg0];"
            f"[bg0]scale={out_w}:{out_h}:force_original_aspect_ratio=increase,"
            f"crop={out_w}:{out_h},gblur=sigma={blur}{eq_dim}[bg];"
            f"[fg0]scale={out_w}:{out_h}:force_original_aspect_ratio=decrease[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2[base]"
        )
    elif layout.mode in {"portrait_fill", "speaker_focus", "manual_crop"}:
        gc = layout.gameplay_crop
        assert gc is not None
        if layout.crop_points and len(layout.crop_points) > 1:
            x_expr, y_expr = build_dynamic_crop_expr(
                layout.crop_points,
                crop_w=gc.w, src_w=layout.src_width,
                crop_h=gc.h, src_h=layout.src_height,
            )
            chains.append(
                f"[0:v]crop=w={gc.w}:h={gc.h}:x='{x_expr}':y='{y_expr}',"
                f"scale={out_w}:{out_h}:flags=lanczos[base]"
            )
        else:
            chains.append(
                f"[0:v]crop=w={gc.w}:h={gc.h}:x={gc.x}:y={gc.y},"
                f"scale={out_w}:{out_h}:flags=lanczos[base]"
            )
    elif layout.mode == "stacked_split":
        gc = layout.gameplay_crop
        fc = layout.facecam_crop
        gt = layout.gameplay_target
        ft = layout.facecam_target
        assert gc and fc and gt and ft
        chains.append(
            f"[0:v]split=2[gp_in][fc_in];"
            f"[gp_in]crop={gc.w}:{gc.h}:{gc.x}:{gc.y},"
            f"scale={gt.w}:{gt.h}:force_original_aspect_ratio=increase,crop={gt.w}:{gt.h}[gp];"
            f"[fc_in]crop={fc.w}:{fc.h}:{fc.x}:{fc.y},"
            f"scale={ft.w}:{ft.h}:force_original_aspect_ratio=increase,crop={ft.w}:{ft.h}[fc];"
            f"[gp][fc]vstack=inputs=2"
            + (f",drawbox=x=0:y={gt.h - border // 2}:w={out_w}:h={border}:color=white@0.85:t=fill" if border > 0 else "")
            + "[base]"
        )
    elif layout.mode == "gaming_facecam":
        gc = layout.gameplay_crop
        fc = layout.facecam_crop
        ft = layout.facecam_target
        assert gc and fc and ft
        draw_border = (
            f",drawbox=x=0:y=0:w={ft.w}:h={ft.h}:color=white@0.9:t={border}"
            if border > 0
            else ""
        )
        chains.append(
            f"[0:v]split=2[gp_in][fc_in];"
            f"[gp_in]crop={gc.w}:{gc.h}:{gc.x}:{gc.y},"
            f"scale={out_w}:{out_h}:force_original_aspect_ratio=increase,crop={out_w}:{out_h}[gp];"
            f"[fc_in]crop={fc.w}:{fc.h}:{fc.x}:{fc.y},"
            f"scale={ft.w}:{ft.h}:force_original_aspect_ratio=increase,crop={ft.w}:{ft.h}{draw_border}[fc];"
            f"[gp][fc]overlay={ft.x}:{ft.y}[base]"
        )
    else:
        raise ValueError(f"Unsupported layout mode: {layout.mode!r}")

    cur = "[base]"

    # Constant FPS normalization before frame-accurate zoompan & optional emphasis freezes.
    chains.append(f"{cur}fps={int(target_fps)},setsar=1[fpsnorm]")
    cur = "[fpsnorm]"

    # Dynamic smart zoom / camera motion (keeps captions/overlays sharp on top!).
    zp_filter = build_zoompan_filter(
        layout.zoom_points,
        out_width=out_w,
        out_height=out_h,
        fps=target_fps,
    )
    if zp_filter is not None:
        chains.append(f"{cur}{zp_filter}[zoomed]")
        cur = "[zoomed]"

    # Optional short in-place emphasis freeze (preserves clip duration & audio lip-sync!).
    for idx, frz in enumerate(emphasis_freezes):
        if duration_sec <= 0.5 or frz.at_sec >= duration_sec - 0.25:
            continue
        t0 = max(0.05, float(frz.at_sec))
        fd = max(0.15, min(1.0, float(frz.duration_sec), duration_sec - t0))
        t1 = t0 + fd
        m_lbl = f"[frzm{idx}]"
        s_lbl = f"[frzs{idx}]"
        h_lbl = f"[frzh{idx}]"
        o_lbl = f"[frzo{idx}]"
        chains.append(
            f"{cur}split=2{m_lbl}{s_lbl};"
            f"{s_lbl}trim=start={t0:.3f}:end={t0 + 0.05:.3f},setpts=PTS-STARTPTS,"
            f"tpad=stop_mode=clone:stop_duration={fd:.3f},setpts=PTS+{t0:.3f}/TB{h_lbl};"
            f"{m_lbl}{h_lbl}overlay=enable='between(t,{t0:.3f},{t1:.3f})':eof_action=pass{o_lbl}"
        )
        cur = o_lbl

    # Optional blur transitions before graphics overlay so branding stays sharp.
    trans_pre: list[str] = []
    if intro_transition == "blur_in" and intro_duration_sec > 0.05:
        trans_pre.append(f"gblur=sigma=18:enable='lt(t,{intro_duration_sec:.3f})'")
    if outro_transition == "blur_out" and outro_duration_sec > 0.05 and duration_sec > outro_duration_sec:
        trans_pre.append(f"gblur=sigma=18:enable='gt(t,{(duration_sec - outro_duration_sec):.3f})'")
    if trans_pre:
        chains.append(f"{cur}{','.join(trans_pre)}[blurred_t]")
        cur = "[blurred_t]"

    # Optional brand logo overlay (with refined top/bottom padding away from hairlines).
    if logo_input_index is not None:
        lw = max(48, (int(round(out_w * logo_scale_ratio)) // 2) * 2)
        pad = max(24, min(160, int(logo_pad_px)))
        pos_map = {
            "top_left": f"{pad}:{pad}",
            "top_right": f"W-w-{pad}:{pad}",
            "bottom_left": f"{pad}:H-h-{pad}",
            "bottom_right": f"W-w-{pad}:H-h-{pad}",
        }
        xy = pos_map.get(logo_placement, f"W-w-{pad}:{pad}")
        chains.append(
            f"[{int(logo_input_index)}:v]scale={lw}:-2[logo];"
            f"{cur}[logo]overlay={xy}:format=auto[branded]"
        )
        cur = "[branded]"

    # Progress bars (nested clipped canvas so any x/y placement fills cleanly).
    eff_dur = max(0.2, float(duration_sec))
    for i, bar in enumerate(progress_bars):
        bw = max(16, int(bar["w"]))
        bh = max(4, int(bar["h"]))
        bx = int(bar["x"])
        by = int(bar["y"])
        st = max(0.0, float(bar.get("start_sec", 0.0)))
        en = max(st + 0.1, min(eff_dur, float(bar.get("end_sec", eff_dur))))
        span = max(0.1, en - st)
        fg_hex = str(bar.get("color_hex", "38BDF8")).lstrip("#")[:6]
        bg_hex = str(bar.get("bg_hex", "0F172A")).lstrip("#")[:6]
        op = max(0.1, min(1.0, float(bar.get("opacity", 0.88))))
        bg_op = round(op * 0.45, 2)
        p_bg = f"[pbg{i}]"
        p_fg = f"[pfg{i}]"
        p_cv = f"[pcv{i}]"
        p_out = f"[pbar{i}]"
        chains.append(
            f"color=c=0x{bg_hex}@{bg_op:.2f}:s={bw}x{bh}:d={eff_dur:.3f},format=rgba{p_bg};"
            f"color=c=0x{fg_hex}@{op:.2f}:s={bw}x{bh}:d={eff_dur:.3f},format=rgba{p_fg};"
            f"{p_bg}{p_fg}overlay=x='-w+w*min(1,max(0,(t-{st:.3f})/{span:.3f}))':y=0:eval=frame:shortest=1{p_cv};"
            f"{cur}{p_cv}overlay=x={bx}:y={by}:enable='between(t,{st:.3f},{en:.3f})':shortest=1{p_out}"
        )
        cur = p_out

    # Post-filters: single validated ASS file (captions + motion graphics) + fades + pixel format.
    post_filters: list[str] = []
    if ass_path is not None:
        escaped_ass = escape_ffmpeg_filter_path(ass_path)
        post_filters.append(f"ass='{escaped_ass}'")
    eff_fade_in = max(float(fade_in_sec), float(intro_duration_sec) if intro_transition == "fade_black" else 0.0)
    eff_fade_out = max(float(fade_out_sec), float(outro_duration_sec) if outro_transition == "fade_black" else 0.0)
    if eff_fade_in > 0.0:
        post_filters.append(f"fade=t=in:st=0:d={eff_fade_in:.3f}")
    if eff_fade_out > 0.0 and duration_sec > eff_fade_out:
        post_filters.append(f"fade=t=out:st={(duration_sec - eff_fade_out):.3f}:d={eff_fade_out:.3f}")
    post_filters.append("format=yuv420p")

    chains.append(f"{cur}{','.join(post_filters)}[vout]")
    return ";".join(chains)


def build_render_argv(
    *,
    ffmpeg_path: str,
    input_path: Path,
    output_part_path: Path,
    start_sec: float,
    duration_sec: float,
    filter_complex: str,
    audio_filter: str | None,
    has_audio: bool,
    audio_stream_index: int | None,
    encoder: str,
    export_profile: ExportProfileSchema,
    nvenc_preset: str = "p4",
    x264_preset: str = "medium",
    logo_path: Path | None = None,
    music_path: Path | None = None,
    music_volume: float = 0.12,
    is_preview: bool = False,
) -> list[str]:
    """Assemble final argv array (`shell=False`) with resource-aware encoder flags."""
    cmd = [
        ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "error",
        "-progress",
        "pipe:1",
        "-nostats",
        "-y",
        "-protocol_whitelist",
        "file,pipe",
        "-ss",
        f"{max(0.0, float(start_sec)):.3f}",
        "-t",
        f"{max(0.1, float(duration_sec)):.3f}",
        "-i",
        str(input_path),
    ]
    next_idx = 1
    if logo_path is not None:
        cmd.extend(["-i", str(logo_path)])
        next_idx += 1
    music_idx: int | None = None
    if music_path is not None:
        cmd.extend(["-stream_loop", "-1", "-i", str(music_path)])
        music_idx = next_idx
        next_idx += 1

    eff_fc = filter_complex
    audio_out_label: str | None = None
    if has_audio:
        a_map = f"0:{int(audio_stream_index)}" if audio_stream_index is not None else "0:a:0"
        af = audio_filter or f"aresample={export_profile.audio_sample_rate}"
        if music_idx is not None:
            vol = max(0.01, min(0.35, float(music_volume)))
            eff_fc += (
                f";[{a_map}]{af}[a_main];"
                f"[{music_idx}:a]aresample={export_profile.audio_sample_rate},volume={vol:.3f}[a_bgm];"
                f"[a_main][a_bgm]amix=inputs=2:duration=first:dropout_transition=2[aout]"
            )
            audio_out_label = "[aout]"
        else:
            eff_fc += f";[{a_map}]{af}[aout]"
            audio_out_label = "[aout]"

    cmd.extend(["-filter_complex", eff_fc, "-map", "[vout]"])
    if audio_out_label is not None:
        cmd.extend(["-map", audio_out_label, "-c:a", "aac", "-b:a", f"{export_profile.audio_bitrate_kbps}k"])
    else:
        cmd.append("-an")

    cmd.extend(["-c:v", encoder, "-pix_fmt", export_profile.pixel_format])
    if encoder == "h264_nvenc":
        cq = export_profile.nvenc_cq + (6 if is_preview else 0)
        cmd.extend(
            [
                "-preset",
                "p1" if is_preview else nvenc_preset,
                "-rc",
                "vbr",
                "-cq",
                str(cq),
                "-b:v",
                f"{export_profile.target_video_bitrate_kbps}k",
                "-maxrate",
                f"{export_profile.max_video_bitrate_kbps}k",
                "-bufsize",
                f"{export_profile.max_video_bitrate_kbps * 2}k",
            ]
        )
    else:
        crf = export_profile.crf_x264 + (6 if is_preview else 0)
        cmd.extend(
            [
                "-preset",
                "ultrafast" if is_preview else x264_preset,
                "-crf",
                str(crf),
                "-maxrate",
                f"{export_profile.max_video_bitrate_kbps}k",
                "-bufsize",
                f"{export_profile.max_video_bitrate_kbps * 2}k",
            ]
        )

    if export_profile.faststart:
        cmd.extend(["-movflags", "+faststart"])
    cmd.extend(["-f", "mp4", str(output_part_path)])
    return cmd
