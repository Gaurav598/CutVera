import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, Play, RotateCcw, Save, Scissors, Undo2 } from "lucide-react";
import { apiRequest } from "../api/client";
import type {
  ClipWorkItemSummary,
  ContentStyleTemplate,
  CropKeyframe,
  EditDecisionList,
  EditDraft,
  EditorStatePayload,
  NormalizedRect,
} from "../api/types";
import {
  MotionGraphicsPanel,
  MultitrackTimeline,
  RevisionQABreakdown,
  SubjectMotionAudioPanel,
  TemplateCaptionPanel,
} from "../components/EditorStudioPanels";
import { ModalDialog } from "../components/ModalDialog";
import { EmptyState, ErrorBanner, StatusBadge } from "../components/Primitives";
import { LAYOUT_MODES, formatTimecode, labelize } from "../utils/format";

interface SnapPreviewResult {
  max_snap_sec: number;
  requested_start_sec: number;
  resolved_start_sec: number;
  start_moved_sec: number;
  start_reason: string;
  start_review_required: boolean;
  requested_end_sec: number;
  resolved_end_sec: number;
  end_moved_sec: number;
  end_reason: string;
  end_review_required: boolean;
  review_required: boolean;
}

export function EditorPage() {
  const { workItemId } = useParams<{ workItemId: string }>();
  const navigate = useNavigate();
  const qc = useQueryClient();
  const videoRef = useRef<HTMLVideoElement>(null);

  const listQ = useQuery({
    queryKey: ["work-items-picker"],
    queryFn: () => apiRequest<{ items: ClipWorkItemSummary[] }>("/api/clip-work-items?limit=100"),
    enabled: !workItemId,
  });

  const editorQ = useQuery({
    queryKey: ["editor", workItemId],
    queryFn: () => apiRequest<EditorStatePayload>(`/api/editor/${workItemId}`),
    enabled: Boolean(workItemId),
  });

  const [draft, setDraft] = useState<EditDraft | null>(null);
  const [edl, setEdl] = useState<EditDecisionList | null>(null);
  const [undoStack, setUndoStack] = useState<EditDraft[]>([]);
  const [dirty, setDirty] = useState(false);
  const [saveNotice, setSaveNotice] = useState<string | null>(null);
  const [errMsg, setErrMsg] = useState<string | null>(null);
  const [playhead, setPlayhead] = useState(0);
  const [snapResult, setSnapResult] = useState<SnapPreviewResult | null>(null);
  const [editingWord, setEditingWord] = useState<{ id: string; original: string; text: string; hidden: boolean } | null>(null);
  const [kfList, setKfList] = useState<CropKeyframe[]>([]);
  const [compareRevA, setCompareRevA] = useState("");
  const [compareRevB, setCompareRevB] = useState("");
  const [selectedQaRevId, setSelectedQaRevId] = useState<string | null>(null);
  const [reviewNote, setReviewNote] = useState("");
  const [nleRomanize, setNleRomanize] = useState(false);
  const [nleResult, setNleResult] = useState<{ files: string[]; primary_filename: string; srt_filename: string | null; note: string } | null>(null);
  const [gameFramingMsg, setGameFramingMsg] = useState<string | null>(null);

  useEffect(() => {
    if (editorQ.data?.work_item.draft) {
      setDraft(editorQ.data.work_item.draft);
      setEdl(editorQ.data.edl ?? editorQ.data.work_item.draft.edl ?? null);
      setKfList(editorQ.data.work_item.crop_keyframes);
      setSelectedQaRevId(editorQ.data.work_item.revisions[0]?.id ?? null);
      setUndoStack([]);
      setDirty(false);
    }
  }, [editorQ.data?.work_item.id]); // eslint-disable-line react-hooks/exhaustive-deps

  const updateEdl = (next: EditDecisionList) => {
    setEdl(next);
    if (draft) {
      setDraft({
        ...draft,
        layout_mode: next.framing.layout_mode,
        fade_in_sec: next.audio.fade_in_sec,
        fade_out_sec: next.audio.fade_out_sec,
        enable_captions: next.captions.enabled,
        enable_face_tracking: next.framing.enable_face_tracking,
      });
    }
    setDirty(true);
    setSaveNotice(null);
  };

  const applyTemplate = (tpl: ContentStyleTemplate) => {
    if (!edl) return;
    const nextOverlays =
      tpl.default_show_progress_bar && !edl.motion_overlays.some((o) => o.element_type === "progress_bar")
        ? [
            ...edl.motion_overlays,
            {
              id: `tpl_progress_${tpl.template_id}`,
              element_type: "progress_bar" as const,
              text: "",
              subtitle: "",
              start_sec: 0,
              end_sec: null,
              position: "custom" as const,
              x_norm: 0,
              y_norm: 0.985,
              w_norm: 1.0,
              h_norm: 0.006,
              color_hex: null,
              accent_color_hex: tpl.highlight_color,
              bg_color_hex: "#0F172A",
              opacity: 0.88,
              font_size: null,
              animation_in: "none" as const,
              animation_out: "none" as const,
              anim_duration_sec: 0,
              easing: "linear" as const,
              enabled: true,
              from_brand_kit: false,
            },
          ]
        : edl.motion_overlays;
    updateEdl({
      ...edl,
      template_id: tpl.template_id,
      export_profile_id: tpl.default_export_profile,
      framing: {
        ...edl.framing,
        layout_mode: tpl.default_layout,
        blur_dim_brightness: tpl.blur_dim_brightness,
        auto_zoom_enabled: tpl.recommended_auto_zoom,
      },
      captions: {
        ...edl.captions,
        style_preset: tpl.caption_style_preset,
        animation_preset: tpl.caption_animation_preset as EditDecisionList["captions"]["animation_preset"],
        density_preset: tpl.caption_density_preset as EditDecisionList["captions"]["density_preset"],
        words_per_group: tpl.words_per_group,
        font_size: tpl.font_size,
        box_enabled: tpl.box_enabled,
      },
      motion_overlays: nextOverlays,
    });
    setSaveNotice(`Applied '${tpl.display_name}' template (brand overrides stay separate).`);
  };

  const updateDraftField = <K extends keyof EditDraft>(key: K, val: EditDraft[K]) => {
    if (!draft) return;
    setUndoStack((prev) => [...prev.slice(-19), draft]);
    setDraft({ ...draft, [key]: val });
    setDirty(true);
    setSaveNotice(null);
  };

  const handleUndo = useCallback(() => {
    if (undoStack.length === 0) return;
    const prev = undoStack[undoStack.length - 1];
    setUndoStack((s) => s.slice(0, -1));
    setDraft(prev);
    setDirty(true);
  }, [undoStack]);

  const saveDraftMut = useMutation({
    mutationFn: async (current: EditDraft) =>
      apiRequest<EditDraft>(`/api/editor/${workItemId}/draft`, {
        method: "PUT",
        body: {
          start_sec: current.start_sec,
          end_sec: current.end_sec,
          requested_start_sec: current.requested_start_sec,
          requested_end_sec: current.requested_end_sec,
          snap_review_required: current.snap_review_required,
          layout_mode: current.layout_mode,
          manual_crop: current.manual_crop,
          facecam_roi: current.facecam_roi,
          gameplay_roi: current.gameplay_roi,
          split_ratio: current.split_ratio,
          brand_id: current.brand_id,
          brand_version: current.brand_version,
          export_profile_id: current.export_profile_id,
          words_per_group: current.words_per_group,
          profanity_masking: current.profanity_masking,
          caption_font_size: current.caption_font_size,
          caption_highlight_color: current.caption_highlight_color,
          caption_primary_color: current.caption_primary_color,
          fade_in_sec: current.fade_in_sec,
          fade_out_sec: current.fade_out_sec,
          enable_captions: current.enable_captions,
          enable_face_tracking: current.enable_face_tracking,
          edl: edl
            ? {
                ...edl,
                clip_start_sec: current.start_sec,
                clip_end_sec: current.end_sec,
                export_profile_id: current.export_profile_id,
                framing: {
                  ...edl.framing,
                  layout_mode: current.layout_mode,
                  split_ratio: current.split_ratio,
                  manual_crop: current.manual_crop,
                  facecam_roi: current.facecam_roi,
                  gameplay_roi: current.gameplay_roi,
                  enable_face_tracking: current.enable_face_tracking,
                },
                captions: {
                  ...edl.captions,
                  enabled: current.enable_captions,
                  words_per_group: current.words_per_group,
                  font_size: current.caption_font_size,
                  primary_color: current.caption_primary_color,
                  highlight_color: current.caption_highlight_color,
                  profanity_masking: current.profanity_masking,
                },
                audio: {
                  ...edl.audio,
                  fade_in_sec: current.fade_in_sec,
                  fade_out_sec: current.fade_out_sec,
                },
                branding: {
                  ...edl.branding,
                  brand_id: current.brand_id,
                  brand_version: current.brand_version,
                },
              }
            : undefined,
        },
      }),
    onSuccess: (saved) => {
      setDraft(saved);
      setDirty(false);
      setSaveNotice(`Draft v${saved.draft_version} saved`);
      setErrMsg(null);
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  // Debounced autosave (1.5s after idle edit).
  useEffect(() => {
    if (!dirty || !draft || !workItemId) return;
    const t = window.setTimeout(() => {
      saveDraftMut.mutate(draft);
    }, 1500);
    return () => window.clearTimeout(t);
  }, [dirty, draft, workItemId]); // eslint-disable-line react-hooks/exhaustive-deps

  const snapMut = useMutation({
    mutationFn: () =>
      apiRequest<SnapPreviewResult>(`/api/editor/${workItemId}/snap-preview`, {
        method: "POST",
        body: {
          requested_start_sec: draft!.requested_start_sec,
          requested_end_sec: draft!.requested_end_sec,
        },
      }),
    onSuccess: (res) => {
      setSnapResult(res);
      if (draft) {
        updateDraftField("start_sec", res.resolved_start_sec);
        setDraft((d) =>
          d
            ? {
                ...d,
                start_sec: res.resolved_start_sec,
                end_sec: res.resolved_end_sec,
                snap_review_required: res.review_required,
              }
            : d,
        );
        setDirty(true);
      }
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const capMut = useMutation({
    mutationFn: (payload: { transcript_word_id: string; override_text: string; hidden: boolean }) =>
      apiRequest(`/api/editor/${workItemId}/caption-overrides`, {
        method: "PUT",
        body: { items: [payload] },
      }),
    onSuccess: () => {
      setEditingWord(null);
      qc.invalidateQueries({ queryKey: ["editor", workItemId] });
      setSaveNotice("Caption override saved (canonical transcript untouched).");
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const kfMut = useMutation({
    mutationFn: () =>
      apiRequest(`/api/editor/${workItemId}/crop-keyframes`, {
        method: "PUT",
        body: {
          keyframes: kfList.map((k) => ({
            timestamp_sec: Number(k.timestamp_sec),
            x: Number(k.x),
            y: Number(k.y),
            w: Number(k.w),
            h: Number(k.h),
          })),
        },
      }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["editor", workItemId] });
      setSaveNotice("Crop keyframes saved.");
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const renderMut = useMutation({
    mutationFn: async (isPreview: boolean) => {
      if (dirty && draft) await saveDraftMut.mutateAsync(draft);
      return apiRequest<{ job_id: string }>(`/api/editor/${workItemId}/render`, {
        method: "POST",
        body: { is_preview: isPreview },
      });
    },
    onSuccess: (res) => {
      setSaveNotice(`Render job queued (${res.job_id.slice(0, 8)}). Track in Render Queue.`);
      qc.invalidateQueries({ queryKey: ["editor", workItemId] });
      qc.invalidateQueries({ queryKey: ["renders"] });
      qc.invalidateQueries({ queryKey: ["jobs"] });
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const statusMut = useMutation({
    mutationFn: (status: string) =>
      apiRequest(`/api/clip-work-items/${workItemId}/status`, {
        method: "POST",
        body: { status, notes: reviewNote },
      }),
    onSuccess: () => {
      setReviewNote("");
      qc.invalidateQueries({ queryKey: ["editor", workItemId] });
      qc.invalidateQueries({ queryKey: ["overview"] });
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  // Keyboard shortcuts (Space play/pause, Ctrl+S save, Ctrl+Z undo).
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement | null)?.tagName;
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s" && draft) {
        e.preventDefault();
        saveDraftMut.mutate(draft);
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "z" && !(tag && ["INPUT", "TEXTAREA"].includes(tag))) {
        e.preventDefault();
        handleUndo();
      } else if (e.key === " " && !(tag && ["INPUT", "TEXTAREA", "SELECT", "BUTTON"].includes(tag)) && videoRef.current) {
        e.preventDefault();
        if (videoRef.current.paused) void videoRef.current.play();
        else videoRef.current.pause();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [draft, handleUndo, saveDraftMut]);

  const overrideMap = useMemo(() => {
    const map = new Map<string, { override_text: string; hidden: boolean }>();
    for (const o of editorQ.data?.work_item.caption_overrides ?? []) {
      map.set(o.transcript_word_id, { override_text: o.override_text, hidden: o.hidden });
    }
    return map;
  }, [editorQ.data?.work_item.caption_overrides]);

  if (!workItemId) {
    const items = listQ.data?.items ?? [];
    return (
      <div className="stack-md">
        <div className="page-header">
          <div>
            <h1>Clip Editor</h1>
            <p className="page-subtitle">Select a shortlisted or active clip work item to open the non-destructive editor.</p>
          </div>
          <Link to="/review" className="btn btn-primary">Go to Clip Review</Link>
        </div>
        {items.length === 0 ? (
          <div className="card">
            <EmptyState
              icon={<Scissors size={34} />}
              title="No clip work items yet"
              description="Open any candidate in Clip Review to initialize a non-destructive edit draft with pause snapping, caption overrides, and crop controls."
            />
          </div>
        ) : (
          <div className="stack-sm">
            {items.map((wi) => (
              <div key={wi.id} className="card row-between">
                <div>
                  <strong>{wi.title}</strong>
                  <div className="muted mono">{wi.media_filename} · {formatTimecode(wi.resolved_start_sec)} – {formatTimecode(wi.resolved_end_sec)}</div>
                </div>
                <div className="row-gap">
                  <StatusBadge status={wi.status} />
                  <button type="button" className="btn btn-primary btn-sm" onClick={() => navigate(`/editor/${wi.id}`)}>
                    Edit Clip
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>
    );
  }

  if (editorQ.error) return <ErrorBanner message={(editorQ.error as Error).message} />;
  if (editorQ.isLoading || !editorQ.data || !draft) return <div className="card muted">Loading clip editor…</div>;

  const wi = editorQ.data.work_item;
  const mediaDur = Math.max(wi.media_duration_sec ?? draft.end_sec, draft.end_sec, 1);
  const clipDur = Math.max(0.1, draft.end_sec - draft.start_sec);
  const latestBrands = Array.from(new Map(editorQ.data.brands.map((b) => [b.brand_id, b])).values());
  const revA = wi.revisions.find((r) => r.id === compareRevA);
  const revB = wi.revisions.find((r) => r.id === compareRevB);

  const playTrimmedRegion = () => {
    const v = videoRef.current;
    if (!v) return;
    v.currentTime = draft.start_sec;
    void v.play();
  };

  const cropRect: NormalizedRect | null = draft.manual_crop;

  return (
    <div className="stack-md">
      <div className="page-header">
        <div>
          <h1>{wi.title} <StatusBadge status={wi.status} /></h1>
          <p className="page-subtitle">
            {wi.media_filename} · Draft v{draft.draft_version} · {dirty ? <strong style={{ color: "var(--warn)" }}>Unsaved changes</strong> : saveNotice || "Saved"}
          </p>
        </div>
        <div className="btn-group">
          <button type="button" className="btn btn-sm" disabled={undoStack.length === 0} onClick={handleUndo}>
            <Undo2 size={14} aria-hidden="true" /> Undo
          </button>
          <button type="button" className="btn btn-sm" disabled={!dirty || saveDraftMut.isPending} onClick={() => saveDraftMut.mutate(draft)}>
            <Save size={14} aria-hidden="true" /> Save Draft
          </button>
          <button type="button" className="btn btn-sm" disabled={renderMut.isPending} onClick={() => renderMut.mutate(true)}>
            Render Preview
          </button>
          <button type="button" className="btn btn-primary btn-sm" disabled={renderMut.isPending} onClick={() => renderMut.mutate(false)}>
            Create Render Revision
          </button>
        </div>
      </div>

      {errMsg ? <ErrorBanner message={errMsg} /> : null}

      <div className="editor-layout">
        <div className="stack-md">
          <section className="card stack-sm">
            <div className="video-stage">
              <video
                ref={videoRef}
                src={`/api/media/${wi.media_asset_id}/stream`}
                controls
                preload="metadata"
                onTimeUpdate={(e) => {
                  const t = e.currentTarget.currentTime;
                  setPlayhead(t);
                  if (t > draft.end_sec && !e.currentTarget.paused) {
                    e.currentTarget.pause();
                  }
                }}
              />
              {draft.layout_mode === "manual_crop" && cropRect ? (
                <div
                  className="crop-overlay"
                  style={{
                    left: `${cropRect.x * 100}%`,
                    top: `${cropRect.y * 100}%`,
                    width: `${cropRect.w * 100}%`,
                    height: `${cropRect.h * 100}%`,
                  }}
                />
              ) : null}
            </div>

            <div className="timeline-track" aria-label="Clip trim timeline">
              <div
                className="timeline-selection"
                style={{
                  left: `${(draft.start_sec / mediaDur) * 100}%`,
                  width: `${Math.max(1, ((draft.end_sec - draft.start_sec) / mediaDur) * 100)}%`,
                }}
              />
              <div className="timeline-playhead" style={{ left: `${Math.min(100, (playhead / mediaDur) * 100)}%` }} />
            </div>

            {edl ? (
              <MultitrackTimeline
                clipStart={draft.start_sec}
                clipEnd={draft.end_sec}
                playhead={playhead}
                words={editorQ.data.transcript_words}
                overlays={edl.motion_overlays}
                cropKeyframes={kfList}
                zoomKeyframes={edl.framing.zoom_keyframes}
              />
            ) : null}

            <div className="row-between">
              <div className="row-gap">
                <button type="button" className="btn btn-sm" onClick={playTrimmedRegion}>
                  <Play size={13} aria-hidden="true" /> Preview Trim
                </button>
                <span className="mono muted">
                  Clip: {formatTimecode(draft.start_sec)} – {formatTimecode(draft.end_sec)} ({clipDur.toFixed(2)}s)
                </span>
              </div>
              <span className="mono muted">Playhead: {formatTimecode(playhead)}</span>
            </div>

            <div className="form-grid">
              <div className="form-field">
                <label htmlFor="ed-req-start">Requested Start (sec)</label>
                <input
                  id="ed-req-start"
                  type="number"
                  step="0.1"
                  min={0}
                  max={mediaDur}
                  value={draft.requested_start_sec}
                  onChange={(e) => {
                    const v = Number(e.target.value);
                    updateDraftField("requested_start_sec", v);
                    setDraft((d) => (d ? { ...d, requested_start_sec: v, start_sec: v } : d));
                  }}
                />
              </div>
              <div className="form-field">
                <label htmlFor="ed-req-end">Requested End (sec)</label>
                <input
                  id="ed-req-end"
                  type="number"
                  step="0.1"
                  min={0.1}
                  max={mediaDur}
                  value={draft.requested_end_sec}
                  onChange={(e) => {
                    const v = Number(e.target.value);
                    updateDraftField("requested_end_sec", v);
                    setDraft((d) => (d ? { ...d, requested_end_sec: v, end_sec: v } : d));
                  }}
                />
              </div>
            </div>

            <div className="row-between">
              <button type="button" className="btn btn-sm" disabled={snapMut.isPending} onClick={() => snapMut.mutate()}>
                Safe Pause Snap (max {editorQ.data.max_snap_sec}s)
              </button>
              <span className="mono muted">
                Resolved: {formatTimecode(draft.start_sec)} – {formatTimecode(draft.end_sec)}
              </span>
            </div>
            {snapResult ? (
              <div className={`banner ${snapResult.review_required ? "banner-warn" : "banner-info"}`} style={{ marginBottom: 0 }}>
                <div>
                  <strong>Start:</strong> {snapResult.start_reason} (moved {snapResult.start_moved_sec}s) ·{" "}
                  <strong>End:</strong> {snapResult.end_reason} (moved {snapResult.end_moved_sec}s)
                  {snapResult.review_required ? " — Manual boundary check recommended." : ""}
                </div>
              </div>
            ) : null}
          </section>

          <section className="card stack-sm">
            <div className="card-header">
              <h2>Caption Word Overrides</h2>
              <span className="muted">Canonical transcript is never modified</span>
            </div>
            {editorQ.data.transcript_words.length === 0 ? (
              <p className="muted">No word timestamps linked to this work item.</p>
            ) : (
              <div className="word-chips" aria-label="Transcript words">
                {editorQ.data.transcript_words
                  .filter((w) => w.end_sec === null || (w.end_sec >= draft.start_sec && (w.start_sec ?? 0) <= draft.end_sec))
                  .map((w) => {
                    const ov = overrideMap.get(w.id);
                    const shown = ov ? ov.override_text : w.text;
                    return (
                      <button
                        key={w.id}
                        type="button"
                        className={`word-chip ${ov ? "overridden" : ""} ${ov?.hidden ? "hidden-word" : ""}`}
                        onClick={() => setEditingWord({ id: w.id, original: w.text, text: shown, hidden: ov?.hidden ?? false })}
                      >
                        {shown}
                      </button>
                    );
                  })}
              </div>
            )}
          </section>
        </div>

        <div className="stack-md">
          {edl ? (
            <TemplateCaptionPanel
              edl={edl}
              templates={editorQ.data.templates ?? []}
              captionPresets={editorQ.data.caption_presets ?? []}
              onChangeEdl={updateEdl}
              onApplyTemplate={applyTemplate}
            />
          ) : null}

          <section className="card stack-sm">
            <div className="card-header"><h2>Composition, Brand &amp; Export</h2></div>
            <div className="form-grid">
              <div className="form-field">
                <label htmlFor="ed-layout">Layout Mode</label>
                <select id="ed-layout" value={draft.layout_mode} onChange={(e) => updateDraftField("layout_mode", e.target.value)}>
                  {LAYOUT_MODES.map((m) => (
                    <option key={m} value={m}>{labelize(m)}</option>
                  ))}
                </select>
              </div>
              <div className="form-field">
                <label htmlFor="ed-brand">Brand Kit Override</label>
                <select id="ed-brand" value={draft.brand_id ?? ""} onChange={(e) => updateDraftField("brand_id", e.target.value || null)}>
                  <option value="">Template Neutral (no client brand)</option>
                  {latestBrands.map((b) => (
                    <option key={b.id} value={b.brand_id}>{b.display_name} (v{b.version})</option>
                  ))}
                </select>
              </div>
              <div className="form-field full">
                <label htmlFor="ed-export">Export Profile</label>
                <select id="ed-export" value={draft.export_profile_id ?? ""} onChange={(e) => updateDraftField("export_profile_id", e.target.value || null)}>
                  {editorQ.data.export_profiles.map((ep) => (
                    <option key={ep.id} value={ep.profile_id}>{ep.display_name}</option>
                  ))}
                </select>
              </div>
              <div className="form-field">
                <label htmlFor="ed-wpg">Words / Caption Group</label>
                <input id="ed-wpg" type="number" min={1} max={8} value={draft.words_per_group} onChange={(e) => updateDraftField("words_per_group", Number(e.target.value))} />
              </div>
              <div className="form-field">
                <label htmlFor="ed-fs">Caption Font Size</label>
                <input id="ed-fs" type="number" min={28} max={120} placeholder="Brand default" value={draft.caption_font_size ?? ""} onChange={(e) => updateDraftField("caption_font_size", e.target.value ? Number(e.target.value) : null)} />
              </div>
              <div className="form-field">
                <label htmlFor="ed-fadein">Audio Fade In (s)</label>
                <input id="ed-fadein" type="number" step="0.1" min={0} max={5} value={draft.fade_in_sec} onChange={(e) => updateDraftField("fade_in_sec", Number(e.target.value))} />
              </div>
              <div className="form-field">
                <label htmlFor="ed-fadeout">Audio Fade Out (s)</label>
                <input id="ed-fadeout" type="number" step="0.1" min={0} max={5} value={draft.fade_out_sec} onChange={(e) => updateDraftField("fade_out_sec", Number(e.target.value))} />
              </div>
              <div className="form-field full row-gap">
                <label style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                  <input type="checkbox" style={{ width: "auto", minHeight: "auto" }} checked={draft.enable_captions} onChange={(e) => updateDraftField("enable_captions", e.target.checked)} />
                  Burn-in captions
                </label>
                <label style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                  <input type="checkbox" style={{ width: "auto", minHeight: "auto" }} checked={draft.profanity_masking} onChange={(e) => updateDraftField("profanity_masking", e.target.checked)} />
                  Mask profanity
                </label>
                <label style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                  <input type="checkbox" style={{ width: "auto", minHeight: "auto" }} checked={draft.enable_face_tracking} onChange={(e) => updateDraftField("enable_face_tracking", e.target.checked)} />
                  Face tracking
                </label>
              </div>
            </div>

            {draft.layout_mode === "manual_crop" ? (
              <div className="stack-sm">
                <div className="muted">Manual crop rectangle (normalized 0–1):</div>
                <div className="form-grid">
                  {(["x", "y", "w", "h"] as const).map((k) => (
                    <div key={k} className="form-field">
                      <label htmlFor={`mc-${k}`}>Crop {k.toUpperCase()}</label>
                      <input
                        id={`mc-${k}`}
                        type="number"
                        step="0.05"
                        min={k === "x" || k === "y" ? 0 : 0.1}
                        max={1}
                        value={(draft.manual_crop ?? { x: 0.2, y: 0, w: 0.45, h: 1 })[k]}
                        onChange={(e) => {
                          const base = draft.manual_crop ?? { x: 0.2, y: 0, w: 0.45, h: 1 };
                          updateDraftField("manual_crop", { ...base, [k]: Number(e.target.value) });
                        }}
                      />
                    </div>
                  ))}
                </div>
              </div>
            ) : null}
          </section>

          <section className="card stack-sm">
            <div className="card-header">
              <h2>Crop Keyframes ({kfList.length})</h2>
              <button
                type="button"
                className="btn btn-sm"
                onClick={() =>
                  setKfList((prev) => [
                    ...prev,
                    { timestamp_sec: Number(Math.max(0, playhead - draft.start_sec).toFixed(2)), x: 0.25, y: 0, w: 0.45, h: 1 },
                  ])
                }
              >
                + Add at Playhead
              </button>
            </div>
            {kfList.map((k, idx) => (
              <div key={idx} className="row-between muted mono">
                <span>t={k.timestamp_sec}s · ({k.x},{k.y},{k.w},{k.h})</span>
                <button type="button" className="btn btn-sm" onClick={() => setKfList((p) => p.filter((_, i) => i !== idx))}>Remove</button>
              </div>
            ))}
            {kfList.length > 0 ? (
              <button type="button" className="btn btn-sm" onClick={() => kfMut.mutate()}>Save Keyframes</button>
            ) : null}
          </section>

          {edl ? (
            <>
              <SubjectMotionAudioPanel
                edl={edl}
                faceTracks={editorQ.data.face_tracks ?? []}
                playheadOffset={Math.max(0, playhead - draft.start_sec)}
                onChangeEdl={updateEdl}
              />
              <MotionGraphicsPanel edl={edl} onChangeEdl={updateEdl} />
            </>
          ) : null}

          <section className="card stack-sm">
            <div className="card-header"><h2>Internal Review &amp; Approval</h2></div>
            <input className="inline-input" placeholder="Approval or revision note…" value={reviewNote} onChange={(e) => setReviewNote(e.target.value)} aria-label="Review note" />
            <div className="btn-group">
              <button type="button" className="btn btn-sm" onClick={() => statusMut.mutate("revision_requested")}>
                <RotateCcw size={13} aria-hidden="true" /> Request Revision
              </button>
              <button type="button" className="btn btn-primary btn-sm" onClick={() => statusMut.mutate("approved")}>
                <CheckCircle2 size={13} aria-hidden="true" /> Approve Active Revision
              </button>
            </div>
            <div className="muted">External client approvals are never assumed automatically; record them manually here.</div>
          </section>

          <section className="card stack-sm">
            <div className="card-header"><h2>Smart Framing &amp; NLE Export</h2></div>
            <div className="btn-group">
              <button
                type="button"
                className="btn btn-sm"
                onClick={async () => {
                  try {
                    const res = await apiRequest<{ recommended_layout: string; reason: string }>(
                      "/api/rendering/recommend-game-framing",
                      { method: "POST", body: { media_asset_id: wi.media_asset_id, windows: [[draft.start_sec, draft.end_sec]] } },
                    );
                    setGameFramingMsg(`Suggested: ${labelize(res.recommended_layout)} — ${res.reason}`);
                  } catch (err) {
                    setErrMsg((err as Error).message);
                  }
                }}
              >
                Suggest HUD-Safe Layout
              </button>
            </div>
            {gameFramingMsg ? <div className="muted">{gameFramingMsg}</div> : null}
            <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 12 }}>
              <input type="checkbox" checked={nleRomanize} onChange={(e) => setNleRomanize(e.target.checked)} />
              Romanize Devanagari → Hinglish in subtitle exports (canonical transcript untouched)
            </label>
            <div className="btn-group">
              {(["xmeml", "fcpxml", "srt", "vtt"] as const).map((fmt) => (
                <button
                  key={fmt}
                  type="button"
                  className="btn btn-sm"
                  onClick={async () => {
                    try {
                      const res = await apiRequest<{ files: string[]; primary_filename: string; srt_filename: string | null; note: string }>(
                        `/api/workspace/work-items/${workItemId}/export-nle`,
                        { method: "POST", body: { format: fmt, romanize_hinglish: nleRomanize } },
                      );
                      setNleResult(res);
                      setSaveNotice(`Exported ${fmt.toUpperCase()} (${res.files.join(", ")}).`);
                    } catch (err) {
                      setErrMsg((err as Error).message);
                    }
                  }}
                >
                  {fmt === "xmeml" ? "Premiere / Resolve XML" : fmt === "fcpxml" ? "FCPXML" : fmt.toUpperCase()}
                </button>
              ))}
            </div>
            {nleResult ? (
              <div className="stack-xs" style={{ fontSize: 12 }}>
                <div className="row-gap">
                  {nleResult.files.map((fn) => (
                    <a key={fn} className="btn btn-sm btn-ghost" href={`/api/workspace/nle-exports/${encodeURIComponent(fn)}`} download={fn}>
                      Download {fn}
                    </a>
                  ))}
                </div>
                <div className="muted">{nleResult.note}</div>
              </div>
            ) : null}
          </section>

          <section className="card stack-sm">
            <div className="card-header"><h2>Revision History ({wi.revisions.length})</h2></div>
            {wi.revisions.length === 0 ? (
              <p className="muted">No render revisions created yet. Click &ldquo;Create Render Revision&rdquo; above.</p>
            ) : (
              <>
                {wi.revisions.map((r) => (
                  <div key={r.id} className="row-between" style={{ padding: "5px 0", borderBottom: "1px solid var(--border-subtle)" }}>
                    <div>
                      <strong>Rev #{r.revision_number}</strong> {r.is_preview ? "(preview)" : ""}
                      <div className="muted mono">{r.encoder_used || "pending"} · {r.measured_lufs !== null ? `${r.measured_lufs} LUFS` : "—"}</div>
                    </div>
                    <div className="row-gap">
                      {r.qa_status ? (
                        <button type="button" className="btn btn-sm btn-ghost" onClick={() => setSelectedQaRevId(r.id)}>
                          <StatusBadge status={r.qa_status} label={`QA: ${r.qa_status}`} />
                        </button>
                      ) : null}
                      <StatusBadge status={r.approved ? "approved" : r.status} />
                    </div>
                  </div>
                ))}
                <RevisionQABreakdown revisionId={selectedQaRevId} />
                {wi.revisions.length >= 2 ? (
                  <div className="form-grid" style={{ marginTop: 6 }}>
                    <select className="inline-select" value={compareRevA} onChange={(e) => setCompareRevA(e.target.value)} aria-label="Compare revision A">
                      <option value="">Compare A…</option>
                      {wi.revisions.map((r) => <option key={r.id} value={r.id}>Rev #{r.revision_number}</option>)}
                    </select>
                    <select className="inline-select" value={compareRevB} onChange={(e) => setCompareRevB(e.target.value)} aria-label="Compare revision B">
                      <option value="">Compare B…</option>
                      {wi.revisions.map((r) => <option key={r.id} value={r.id}>Rev #{r.revision_number}</option>)}
                    </select>
                  </div>
                ) : null}
                {revA && revB ? (
                  <div className="grid-2" style={{ marginTop: 8 }}>
                    <div className="video-stage"><video src={`/api/renders/${revA.id}/stream`} controls preload="metadata" /></div>
                    <div className="video-stage"><video src={`/api/renders/${revB.id}/stream`} controls preload="metadata" /></div>
                  </div>
                ) : null}
              </>
            )}
          </section>
        </div>
      </div>

      <ModalDialog
        open={Boolean(editingWord)}
        title="Edit Caption Word Override"
        onClose={() => setEditingWord(null)}
        footer={
          <>
            <button type="button" className="btn" onClick={() => setEditingWord(null)}>Cancel</button>
            <button
              type="button"
              className="btn btn-primary"
              onClick={() =>
                editingWord &&
                capMut.mutate({
                  transcript_word_id: editingWord.id,
                  override_text: editingWord.text,
                  hidden: editingWord.hidden,
                })
              }
            >
              Save Override
            </button>
          </>
        }
      >
        {editingWord ? (
          <div className="stack-sm">
            <div className="muted">Canonical transcript word (untouched): <strong className="mono">{editingWord.original}</strong></div>
            <div className="form-field">
              <label htmlFor="cap-override-text">Display Override Text</label>
              <input
                id="cap-override-text"
                autoFocus
                value={editingWord.text}
                onChange={(e) => setEditingWord({ ...editingWord, text: e.target.value })}
              />
            </div>
            <label style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
              <input
                type="checkbox"
                checked={editingWord.hidden}
                onChange={(e) => setEditingWord({ ...editingWord, hidden: e.target.checked })}
              />
              Hide this word in burned-in captions
            </label>
          </div>
        ) : null}
      </ModalDialog>
    </div>
  );
}
