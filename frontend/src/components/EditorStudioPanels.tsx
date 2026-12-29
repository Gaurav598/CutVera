import { useQuery } from "@tanstack/react-query";
import { Plus, Trash2 } from "lucide-react";
import { apiRequest } from "../api/client";
import type {
  AnonymousFaceTrack,
  CaptionStylePresetSpec,
  ContentStyleTemplate,
  CropKeyframe,
  EditDecisionList,
  MotionOverlayElement,
  RenderQAReportPayload,
  TranscriptWord,
} from "../api/types";
import { StatusBadge } from "./Primitives";
import { formatTimecode, labelize } from "../utils/format";

const MOTION_TYPES: MotionOverlayElement["element_type"][] = [
  "lower_third",
  "speaker_card",
  "topic_label",
  "callout",
  "watermark",
  "section_indicator",
  "progress_bar",
  "shape_line",
  "background_panel",
  "annotation",
];

const MOTION_POSITIONS: MotionOverlayElement["position"][] = [
  "top_left",
  "top_center",
  "top_right",
  "center",
  "bottom_left",
  "bottom_center",
  "bottom_right",
  "custom",
];

const MOTION_ANIMS: MotionOverlayElement["animation_in"][] = [
  "none",
  "fade",
  "slide_left",
  "slide_right",
  "slide_up",
  "slide_down",
  "scale",
];

export function MultitrackTimeline({
  clipStart,
  clipEnd,
  playhead,
  words,
  overlays,
  cropKeyframes,
  zoomKeyframes,
}: {
  clipStart: number;
  clipEnd: number;
  playhead: number;
  words: TranscriptWord[];
  overlays: MotionOverlayElement[];
  cropKeyframes: CropKeyframe[];
  zoomKeyframes: EditDecisionList["framing"]["zoom_keyframes"];
}) {
  const dur = Math.max(0.1, clipEnd - clipStart);
  const phPct = Math.max(0, Math.min(100, ((playhead - clipStart) / dur) * 100));
  const inWindowWords = words.filter(
    (w) => w.start_sec !== null && w.end_sec !== null && w.end_sec >= clipStart && w.start_sec <= clipEnd,
  );

  return (
    <div className="multitrack" aria-label="Clip multitrack timeline">
      <div className="track-lane">
        <span className="track-label">Captions</span>
        <div className="track-rail">
          {inWindowWords.slice(0, 120).map((w) => {
            const left = Math.max(0, (((w.start_sec ?? clipStart) - clipStart) / dur) * 100);
            const width = Math.max(0.6, (((w.end_sec ?? clipStart) - (w.start_sec ?? clipStart)) / dur) * 100);
            return <div key={w.id} className="track-block caption" style={{ left: `${left}%`, width: `${width}%` }} />;
          })}
          <div className="timeline-playhead" style={{ left: `${phPct}%` }} />
        </div>
      </div>

      <div className="track-lane">
        <span className="track-label">Overlays</span>
        <div className="track-rail">
          {overlays
            .filter((o) => o.enabled)
            .map((o) => {
              const st = Math.max(0, Math.min(dur, o.start_sec));
              const en = o.end_sec === null ? dur : Math.max(st + 0.1, Math.min(dur, o.end_sec));
              return (
                <div
                  key={o.id}
                  className="track-block overlay"
                  title={`${labelize(o.element_type)}: ${o.text || "graphic"}`}
                  style={{ left: `${(st / dur) * 100}%`, width: `${Math.max(1, ((en - st) / dur) * 100)}%` }}
                />
              );
            })}
          <div className="timeline-playhead" style={{ left: `${phPct}%` }} />
        </div>
      </div>

      <div className="track-lane">
        <span className="track-label">Keyframes</span>
        <div className="track-rail">
          {cropKeyframes.map((k, idx) => (
            <div
              key={`c-${idx}`}
              className="track-marker"
              title={`Crop KF @ ${k.timestamp_sec}s`}
              style={{ left: `${Math.max(0, Math.min(100, (k.timestamp_sec / dur) * 100))}%` }}
            />
          ))}
          {zoomKeyframes.map((z, idx) => (
            <div
              key={`z-${idx}`}
              className="track-marker"
              title={`Zoom ${z.zoom_factor}x @ ${z.timestamp_sec}s`}
              style={{
                left: `${Math.max(0, Math.min(100, (z.timestamp_sec / dur) * 100))}%`,
                background: "#a855f7",
              }}
            />
          ))}
          <div className="timeline-playhead" style={{ left: `${phPct}%` }} />
        </div>
      </div>
    </div>
  );
}

export function TemplateCaptionPanel({
  edl,
  templates,
  captionPresets,
  onChangeEdl,
  onApplyTemplate,
}: {
  edl: EditDecisionList;
  templates: ContentStyleTemplate[];
  captionPresets: CaptionStylePresetSpec[];
  onChangeEdl: (next: EditDecisionList) => void;
  onApplyTemplate: (tpl: ContentStyleTemplate) => void;
}) {
  const kwString = edl.captions.emphasis_keywords.join(", ");

  return (
    <section className="card stack-sm">
      <div className="card-header">
        <h2>Template &amp; Caption Style (EDL v{edl.edl_version})</h2>
        <span className="muted">Brand kits override colors/fonts only</span>
      </div>
      <div className="form-grid">
        <div className="form-field full">
          <label htmlFor="ed-template">Content-Type Style Template</label>
          <select
            id="ed-template"
            value={edl.template_id}
            onChange={(e) => {
              const found = templates.find((t) => t.template_id === e.target.value);
              if (found) onApplyTemplate(found);
            }}
          >
            {templates.map((t) => (
              <option key={t.template_id} value={t.template_id}>
                {t.display_name} ({labelize(t.content_type)})
              </option>
            ))}
          </select>
        </div>
        <div className="form-field">
          <label htmlFor="ed-cap-style">Caption Style Preset</label>
          <select
            id="ed-cap-style"
            value={edl.captions.style_preset}
            onChange={(e) => {
              const preset = captionPresets.find((p) => p.preset_id === e.target.value);
              onChangeEdl({
                ...edl,
                captions: {
                  ...edl.captions,
                  style_preset: e.target.value,
                  animation_preset: (preset?.animation_preset as EditDecisionList["captions"]["animation_preset"]) ?? edl.captions.animation_preset,
                  density_preset: (preset?.density_preset as EditDecisionList["captions"]["density_preset"]) ?? edl.captions.density_preset,
                  box_enabled: preset ? preset.box_enabled : edl.captions.box_enabled,
                },
              });
            }}
          >
            {captionPresets.map((p) => (
              <option key={p.preset_id} value={p.preset_id}>
                {p.display_name}
              </option>
            ))}
          </select>
        </div>
        <div className="form-field">
          <label htmlFor="ed-cap-anim">Caption Animation</label>
          <select
            id="ed-cap-anim"
            value={edl.captions.animation_preset}
            onChange={(e) =>
              onChangeEdl({
                ...edl,
                captions: {
                  ...edl.captions,
                  animation_preset: e.target.value as EditDecisionList["captions"]["animation_preset"],
                },
              })
            }
          >
            <option value="none">None (Static)</option>
            <option value="subtle_fade">Subtle Fade</option>
            <option value="pop_active">Pop Active Word</option>
            <option value="highlight_box">Highlight Bold</option>
            <option value="karaoke_sweep">Karaoke Sweep</option>
          </select>
        </div>
        <div className="form-field">
          <label htmlFor="ed-cap-density">Caption Density</label>
          <select
            id="ed-cap-density"
            value={edl.captions.density_preset}
            onChange={(e) =>
              onChangeEdl({
                ...edl,
                captions: {
                  ...edl.captions,
                  density_preset: e.target.value as EditDecisionList["captions"]["density_preset"],
                },
              })
            }
          >
            <option value="minimal">Minimal (4–5 words)</option>
            <option value="balanced">Balanced (3 words)</option>
            <option value="punchy">Punchy (1–2 words)</option>
          </select>
        </div>
        <div className="form-field">
          <label htmlFor="ed-max-chars">Max Chars / Line</label>
          <input
            id="ed-max-chars"
            type="number"
            min={10}
            max={44}
            value={edl.captions.max_chars_per_line}
            onChange={(e) =>
              onChangeEdl({
                ...edl,
                captions: { ...edl.captions, max_chars_per_line: Number(e.target.value) || 26 },
              })
            }
          />
        </div>
        <div className="form-field full">
          <label htmlFor="ed-keywords">Emphasis Keywords (comma-separated)</label>
          <input
            id="ed-keywords"
            placeholder="e.g. morning, dopamine, clutch"
            value={kwString}
            onChange={(e) =>
              onChangeEdl({
                ...edl,
                captions: {
                  ...edl.captions,
                  emphasis_keywords: e.target.value
                    .split(",")
                    .map((s) => s.trim())
                    .filter(Boolean)
                    .slice(0, 40),
                },
              })
            }
          />
        </div>
        <div className="form-field full row-gap">
          <label style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
            <input
              type="checkbox"
              style={{ width: "auto", minHeight: "auto" }}
              checked={Boolean(edl.captions.box_enabled)}
              onChange={(e) =>
                onChangeEdl({
                  ...edl,
                  captions: { ...edl.captions, box_enabled: e.target.checked },
                })
              }
            />
            Subtitle background box
          </label>
          <label style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
            <input
              type="checkbox"
              style={{ width: "auto", minHeight: "auto" }}
              checked={edl.captions.allow_emoji}
              onChange={(e) =>
                onChangeEdl({
                  ...edl,
                  captions: { ...edl.captions, allow_emoji: e.target.checked },
                })
              }
            />
            Allow emoji
          </label>
        </div>
      </div>
    </section>
  );
}

export function SubjectMotionAudioPanel({
  edl,
  faceTracks,
  playheadOffset,
  onChangeEdl,
}: {
  edl: EditDecisionList;
  faceTracks: AnonymousFaceTrack[];
  playheadOffset: number;
  onChangeEdl: (next: EditDecisionList) => void;
}) {
  return (
    <section className="card stack-sm">
      <div className="card-header">
        <h2>Reframing, Smart Zoom, Transitions &amp; Audio</h2>
      </div>

      <div className="form-grid">
        <div className="form-field">
          <label htmlFor="ed-track-strategy">Face Track Strategy</label>
          <select
            id="ed-track-strategy"
            value={edl.framing.selection_strategy}
            onChange={(e) =>
              onChangeEdl({
                ...edl,
                framing: {
                  ...edl.framing,
                  selection_strategy: e.target.value as EditDecisionList["framing"]["selection_strategy"],
                },
              })
            }
          >
            <option value="largest_face">Largest Face</option>
            <option value="center_weighted">Center Weighted</option>
            <option value="manual_track">Manual Track Selection</option>
            <option value="keep_full_scene">Keep Full Scene</option>
          </select>
        </div>
        <div className="form-field">
          <label htmlFor="ed-manual-track">Anonymous Subject Track</label>
          <select
            id="ed-manual-track"
            value={edl.framing.manual_track_index ?? ""}
            onChange={(e) => {
              const raw = e.target.value;
              const idx = raw === "" ? null : Number(raw);
              const found = faceTracks.find((t) => t.track_index === idx);
              onChangeEdl({
                ...edl,
                framing: {
                  ...edl.framing,
                  selection_strategy: idx !== null ? "manual_track" : edl.framing.selection_strategy,
                  manual_track_index: idx,
                  manual_track_label: found?.track_label ?? null,
                },
              });
            }}
          >
            <option value="">Auto ({faceTracks.length} track(s) detected)</option>
            {faceTracks.map((t) => (
              <option key={t.track_index} value={t.track_index}>
                {t.track_label} ({formatTimecode(t.entry_sec)}–{formatTimecode(t.exit_sec)}, conf {Math.round(t.avg_confidence * 100)}%)
              </option>
            ))}
          </select>
        </div>
        <div className="form-field full muted">
          Track labels (Track A, Track B…) are anonymous per-run regions only — never biometric identities or active-speaker matching.
        </div>

        <div className="form-field">
          <label htmlFor="ed-intro-tr">Intro Transition</label>
          <select
            id="ed-intro-tr"
            value={edl.transitions.intro_transition}
            onChange={(e) =>
              onChangeEdl({
                ...edl,
                transitions: {
                  ...edl.transitions,
                  intro_transition: e.target.value as EditDecisionList["transitions"]["intro_transition"],
                  intro_duration_sec: e.target.value === "hard_cut" ? 0 : Math.max(0.35, edl.transitions.intro_duration_sec),
                },
              })
            }
          >
            <option value="hard_cut">Hard Cut</option>
            <option value="fade_black">Fade from Black</option>
            <option value="blur_in">Subtle Blur In</option>
            <option value="zoom_in">Subtle Zoom Settle</option>
          </select>
        </div>
        <div className="form-field">
          <label htmlFor="ed-outro-tr">Outro Transition</label>
          <select
            id="ed-outro-tr"
            value={edl.transitions.outro_transition}
            onChange={(e) =>
              onChangeEdl({
                ...edl,
                transitions: {
                  ...edl.transitions,
                  outro_transition: e.target.value as EditDecisionList["transitions"]["outro_transition"],
                  outro_duration_sec: e.target.value === "hard_cut" ? 0 : Math.max(0.35, edl.transitions.outro_duration_sec),
                },
              })
            }
          >
            <option value="hard_cut">Hard Cut</option>
            <option value="fade_black">Fade to Black</option>
            <option value="blur_out">Subtle Blur Out</option>
            <option value="zoom_out">Subtle Zoom Out</option>
          </select>
        </div>

        <div className="form-field">
          <label htmlFor="ed-dim">Fit Background Dim ({edl.framing.blur_dim_brightness.toFixed(2)})</label>
          <input
            id="ed-dim"
            type="range"
            min={-0.4}
            max={0.05}
            step={0.02}
            value={edl.framing.blur_dim_brightness}
            onChange={(e) =>
              onChangeEdl({
                ...edl,
                framing: { ...edl.framing, blur_dim_brightness: Number(e.target.value) },
              })
            }
          />
        </div>
        <div className="form-field">
          <label htmlFor="ed-gain">Audio Gain Trim (dB)</label>
          <input
            id="ed-gain"
            type="number"
            min={-12}
            max={12}
            step={0.5}
            value={edl.audio.gain_db}
            onChange={(e) =>
              onChangeEdl({
                ...edl,
                audio: { ...edl.audio, gain_db: Number(e.target.value) || 0 },
              })
            }
          />
        </div>

        <div className="form-field full row-gap">
          <label style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
            <input
              type="checkbox"
              style={{ width: "auto", minHeight: "auto" }}
              checked={edl.framing.multi_face_split}
              onChange={(e) =>
                onChangeEdl({
                  ...edl,
                  framing: { ...edl.framing, multi_face_split: e.target.checked },
                })
              }
            />
            Multi-face podcast split
          </label>
          <label style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
            <input
              type="checkbox"
              style={{ width: "auto", minHeight: "auto" }}
              checked={edl.framing.auto_zoom_enabled}
              onChange={(e) =>
                onChangeEdl({
                  ...edl,
                  framing: { ...edl.framing, auto_zoom_enabled: e.target.checked },
                })
              }
            />
            Auto smart zoom (capped)
          </label>
          <label style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
            <input
              type="checkbox"
              style={{ width: "auto", minHeight: "auto" }}
              checked={edl.audio.voice_emphasis}
              onChange={(e) =>
                onChangeEdl({
                  ...edl,
                  audio: { ...edl.audio, voice_emphasis: e.target.checked },
                })
              }
            />
            Voice clarity EQ
          </label>
          <label style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
            <input
              type="checkbox"
              style={{ width: "auto", minHeight: "auto" }}
              checked={edl.audio.silence_mode === "gentle_gate"}
              onChange={(e) =>
                onChangeEdl({
                  ...edl,
                  audio: { ...edl.audio, silence_mode: e.target.checked ? "gentle_gate" : "preserve" },
                })
              }
            />
            Gentle silence gate
          </label>
        </div>
      </div>

      <div className="row-between">
        <span className="muted">Zoom keyframes ({edl.framing.zoom_keyframes.length})</span>
        <button
          type="button"
          className="btn btn-sm"
          onClick={() =>
            onChangeEdl({
              ...edl,
              framing: {
                ...edl.framing,
                zoom_keyframes: [
                  ...edl.framing.zoom_keyframes,
                  {
                    timestamp_sec: Number(Math.max(0, playheadOffset).toFixed(2)),
                    zoom_factor: 1.15,
                    focus_x_norm: 0.5,
                    focus_y_norm: 0.42,
                    easing: "ease_in_out",
                    source: "manual",
                  },
                ],
              },
            })
          }
        >
          <Plus size={12} aria-hidden="true" /> Zoom KF @ {playheadOffset.toFixed(1)}s
        </button>
      </div>
      {edl.framing.zoom_keyframes.map((zk, idx) => (
        <div key={idx} className="row-between mono muted">
          <span>
            t={zk.timestamp_sec}s · {zk.zoom_factor.toFixed(2)}× ({zk.easing})
          </span>
          <button
            type="button"
            className="btn btn-sm"
            onClick={() =>
              onChangeEdl({
                ...edl,
                framing: {
                  ...edl.framing,
                  zoom_keyframes: edl.framing.zoom_keyframes.filter((_, i) => i !== idx),
                },
              })
            }
          >
            Remove
          </button>
        </div>
      ))}
    </section>
  );
}

export function MotionGraphicsPanel({
  edl,
  onChangeEdl,
}: {
  edl: EditDecisionList;
  onChangeEdl: (next: EditDecisionList) => void;
}) {
  const addOverlay = (element_type: MotionOverlayElement["element_type"]) => {
    const id = `ov_${Date.now().toString(36)}_${edl.motion_overlays.length}`;
    const isBar = element_type === "progress_bar";
    const newEl: MotionOverlayElement = {
      id,
      element_type,
      text: isBar ? "" : labelize(element_type),
      subtitle: element_type === "lower_third" || element_type === "speaker_card" ? "Context subtitle" : "",
      start_sec: 0,
      end_sec: isBar ? null : 5,
      position: isBar ? "custom" : element_type === "topic_label" ? "top_center" : "bottom_left",
      x_norm: isBar ? 0 : 0.06,
      y_norm: isBar ? 0.985 : 0.6,
      w_norm: isBar ? 1.0 : 0.65,
      h_norm: isBar ? 0.006 : 0.008,
      color_hex: "#FFFFFF",
      accent_color_hex: "#38BDF8",
      bg_color_hex: "#0F172A",
      opacity: isBar ? 0.88 : 0.92,
      font_size: null,
      animation_in: isBar ? "none" : "slide_up",
      animation_out: isBar ? "none" : "fade",
      anim_duration_sec: isBar ? 0 : 0.35,
      easing: "ease_out",
      enabled: true,
      from_brand_kit: false,
    };
    onChangeEdl({ ...edl, motion_overlays: [...edl.motion_overlays, newEl] });
  };

  const patch = (id: string, upd: Partial<MotionOverlayElement>) => {
    onChangeEdl({
      ...edl,
      motion_overlays: edl.motion_overlays.map((o) => (o.id === id ? { ...o, ...upd } : o)),
    });
  };

  return (
    <section className="card stack-sm">
      <div className="card-header">
        <h2>Motion Graphics ({edl.motion_overlays.length})</h2>
        <div className="row-gap">
          <button type="button" className="btn btn-sm" onClick={() => addOverlay("lower_third")}>
            + Lower Third
          </button>
          <button type="button" className="btn btn-sm" onClick={() => addOverlay("topic_label")}>
            + Topic Label
          </button>
          <button type="button" className="btn btn-sm" onClick={() => addOverlay("progress_bar")}>
            + Progress Bar
          </button>
        </div>
      </div>

      {edl.motion_overlays.length === 0 ? (
        <p className="muted">No motion overlays added. Add lower thirds, topic labels, callouts, or progress bars.</p>
      ) : (
        edl.motion_overlays.map((ov) => (
          <div key={ov.id} className="overlay-item">
            <div className="row-between">
              <div className="row-gap">
                <input
                  type="checkbox"
                  checked={ov.enabled}
                  aria-label={`Toggle ${ov.element_type}`}
                  style={{ width: "auto", minHeight: "auto" }}
                  onChange={(e) => patch(ov.id, { enabled: e.target.checked })}
                />
                <select
                  className="inline-select"
                  style={{ width: "auto" }}
                  value={ov.element_type}
                  onChange={(e) => patch(ov.id, { element_type: e.target.value as MotionOverlayElement["element_type"] })}
                >
                  {MOTION_TYPES.map((mt) => (
                    <option key={mt} value={mt}>{labelize(mt)}</option>
                  ))}
                </select>
                <select
                  className="inline-select"
                  style={{ width: "auto" }}
                  value={ov.position}
                  onChange={(e) => patch(ov.id, { position: e.target.value as MotionOverlayElement["position"] })}
                >
                  {MOTION_POSITIONS.map((mp) => (
                    <option key={mp} value={mp}>{labelize(mp)}</option>
                  ))}
                </select>
              </div>
              <button
                type="button"
                className="btn btn-sm"
                aria-label="Remove overlay"
                onClick={() => onChangeEdl({ ...edl, motion_overlays: edl.motion_overlays.filter((x) => x.id !== ov.id) })}
              >
                <Trash2 size={12} aria-hidden="true" />
              </button>
            </div>
            {ov.element_type !== "progress_bar" && ov.element_type !== "shape_line" && ov.element_type !== "background_panel" ? (
              <div className="form-grid">
                <input
                  className="inline-input"
                  placeholder="Title text"
                  value={ov.text}
                  onChange={(e) => patch(ov.id, { text: e.target.value })}
                />
                <input
                  className="inline-input"
                  placeholder="Subtitle (optional)"
                  value={ov.subtitle}
                  onChange={(e) => patch(ov.id, { subtitle: e.target.value })}
                />
              </div>
            ) : null}
            <div className="form-grid">
              <div className="row-gap">
                <span className="muted">Start</span>
                <input
                  className="inline-input"
                  type="number"
                  step="0.5"
                  min={0}
                  style={{ width: 70 }}
                  value={ov.start_sec}
                  onChange={(e) => patch(ov.id, { start_sec: Number(e.target.value) || 0 })}
                />
                <span className="muted">End</span>
                <input
                  className="inline-input"
                  type="number"
                  step="0.5"
                  min={0.5}
                  placeholder="Full"
                  style={{ width: 70 }}
                  value={ov.end_sec ?? ""}
                  onChange={(e) => patch(ov.id, { end_sec: e.target.value ? Number(e.target.value) : null })}
                />
              </div>
              <select
                className="inline-select"
                value={ov.animation_in}
                onChange={(e) => patch(ov.id, { animation_in: e.target.value as MotionOverlayElement["animation_in"] })}
              >
                {MOTION_ANIMS.map((a) => (
                  <option key={a} value={a}>In: {labelize(a)}</option>
                ))}
              </select>
            </div>
          </div>
        ))
      )}
    </section>
  );
}

export function RevisionQABreakdown({ revisionId }: { revisionId: string | null }) {
  const qaQ = useQuery({
    queryKey: ["render-qa", revisionId],
    queryFn: () => apiRequest<RenderQAReportPayload>(`/api/renders/${revisionId}/qa`),
    enabled: Boolean(revisionId),
  });

  if (!revisionId) return null;
  if (qaQ.isLoading) return <div className="muted">Loading QA checks…</div>;
  if (qaQ.error || !qaQ.data) return null;

  const allChecks = [...qaQ.data.technical_checks, ...qaQ.data.visual_checks];
  return (
    <div className="stack-sm" style={{ marginTop: 8 }}>
      <div className="row-between">
        <strong>Per-Criterion QA ({qaQ.data.overall_status})</strong>
        <span className="muted">{qaQ.data.summary}</span>
      </div>
      <div className="qa-grid">
        {allChecks.map((c) => (
          <div key={c.id} className="qa-chip">
            <div className="row-between">
              <span className="mono">{c.id}</span>
              <StatusBadge status={c.status} />
            </div>
            <span className="muted">{c.detail}</span>
          </div>
        ))}
      </div>
    </div>
  );
}
