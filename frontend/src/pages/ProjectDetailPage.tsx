import { useState } from "react";
import { Link, useParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, ArrowLeft, Play, RotateCcw, Square } from "lucide-react";
import { apiRequest } from "../api/client";
import type { MediaAsset, PipelineRun, ProjectProcessingSummary, ProjectRecord } from "../api/types";
import { ErrorBanner, StatusBadge } from "../components/Primitives";
import { PROJECT_STATUSES, formatBytes, formatDate, formatDateTime, formatTimecode, labelize } from "../utils/format";

const PIPELINE_STAGES: Array<{ key: string; short: string }> = [
  { key: "source_validation", short: "A. Source" },
  { key: "audio_selection", short: "B. Audio" },
  { key: "transcription", short: "C. Whisper" },
  { key: "moment_detection", short: "D. Detect" },
  { key: "candidate_preparation", short: "E. Candidates" },
  { key: "edit_render_prep", short: "F. Prep" },
  { key: "rendering", short: "G. Render" },
  { key: "qa", short: "H. QA" },
  { key: "human_approval", short: "I. Approve" },
  { key: "delivery", short: "J. Delivery" },
];

export function ProjectDetailPage() {
  const { projectId } = useParams<{ projectId: string }>();
  const qc = useQueryClient();
  const [nextStatus, setNextStatus] = useState("");
  const [statusNote, setStatusNote] = useState("");
  const [attachMediaId, setAttachMediaId] = useState("");
  const [selectedAudioStream, setSelectedAudioStream] = useState<string>("");
  const [selectedWorkItems, setSelectedWorkItems] = useState<string[]>([]);
  const [errMsg, setErrMsg] = useState<string | null>(null);

  const projQ = useQuery({
    queryKey: ["project", projectId],
    queryFn: () => apiRequest<ProjectRecord>(`/api/projects/${projectId}`),
    enabled: Boolean(projectId),
  });
  const mediaQ = useQuery({
    queryKey: ["media-list"],
    queryFn: () => apiRequest<{ items: MediaAsset[] }>("/api/media?limit=100"),
  });
  const summaryQ = useQuery({
    queryKey: ["project-summary", projectId],
    queryFn: () => apiRequest<ProjectProcessingSummary>(`/api/projects/${projectId}/processing-summary`),
    enabled: Boolean(projectId),
  });
  const runsQ = useQuery({
    queryKey: ["pipeline-runs", projectId],
    queryFn: () => apiRequest<{ items: PipelineRun[] }>(`/api/pipeline/runs?project_id=${projectId}&limit=20`),
    enabled: Boolean(projectId),
    refetchInterval: (q) => {
      const items = q.state.data?.items ?? [];
      return items.some((r) => r.status === "queued" || r.status === "running") ? 2000 : false;
    },
  });
  const latestRunId = runsQ.data?.items?.[0]?.id ?? null;
  const runDetailQ = useQuery({
    queryKey: ["pipeline-run", latestRunId],
    queryFn: () => apiRequest<PipelineRun>(`/api/pipeline/runs/${latestRunId}`),
    enabled: Boolean(latestRunId),
    refetchInterval: (q) => {
      const st = q.state.data?.status;
      return st === "queued" || st === "running" ? 2000 : false;
    },
  });

  const invalidatePipeline = () => {
    qc.invalidateQueries({ queryKey: ["pipeline-runs", projectId] });
    qc.invalidateQueries({ queryKey: ["pipeline-run"] });
    qc.invalidateQueries({ queryKey: ["project-summary", projectId] });
    qc.invalidateQueries({ queryKey: ["project", projectId] });
  };

  const statusMut = useMutation({
    mutationFn: () =>
      apiRequest<ProjectRecord>(`/api/projects/${projectId}/status`, {
        method: "POST",
        body: { status: nextStatus, notes: statusNote },
      }),
    onSuccess: () => {
      setErrMsg(null);
      setNextStatus("");
      setStatusNote("");
      qc.invalidateQueries({ queryKey: ["project", projectId] });
      qc.invalidateQueries({ queryKey: ["projects"] });
      qc.invalidateQueries({ queryKey: ["overview"] });
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const attachMut = useMutation({
    mutationFn: () =>
      apiRequest<ProjectRecord>(`/api/projects/${projectId}/media`, {
        method: "POST",
        body: { media_asset_id: attachMediaId, role: "source" },
      }),
    onSuccess: () => {
      setAttachMediaId("");
      setErrMsg(null);
      qc.invalidateQueries({ queryKey: ["project", projectId] });
      qc.invalidateQueries({ queryKey: ["project-summary", projectId] });
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const startPipeMut = useMutation({
    mutationFn: (mediaId?: string) =>
      apiRequest<PipelineRun>("/api/pipeline/runs", {
        method: "POST",
        body: {
          project_id: projectId,
          media_asset_id: mediaId ?? null,
          run_async: true,
        },
      }),
    onSuccess: () => {
      setErrMsg(null);
      invalidatePipeline();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const resumePipeMut = useMutation({
    mutationFn: (payload: { runId: string; audioStreamIndex?: number; workItemIds?: string[]; renderSelected?: boolean }) =>
      apiRequest<PipelineRun>(`/api/pipeline/runs/${payload.runId}/resume`, {
        method: "POST",
        body: {
          audio_stream_index: payload.audioStreamIndex ?? null,
          selected_work_item_ids: payload.workItemIds ?? [],
          render_selected: Boolean(payload.renderSelected),
          run_async: true,
        },
      }),
    onSuccess: () => {
      setErrMsg(null);
      setSelectedAudioStream("");
      setSelectedWorkItems([]);
      invalidatePipeline();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const cancelPipeMut = useMutation({
    mutationFn: (runId: string) =>
      apiRequest<PipelineRun>(`/api/pipeline/runs/${runId}/cancel`, { method: "POST" }),
    onSuccess: () => {
      setErrMsg(null);
      invalidatePipeline();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const retryStageMut = useMutation({
    mutationFn: (payload: { runId: string; stage: string }) =>
      apiRequest<PipelineRun>(`/api/pipeline/runs/${payload.runId}/retry-stage`, {
        method: "POST",
        body: { stage: payload.stage, run_async: true },
      }),
    onSuccess: () => {
      setErrMsg(null);
      invalidatePipeline();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  if (projQ.error) return <ErrorBanner message={(projQ.error as Error).message} />;
  if (projQ.isLoading || !projQ.data) return <div className="card muted">Loading project…</div>;
  const p = projQ.data;
  const summary = summaryQ.data;
  const activeRun = runDetailQ.data ?? runsQ.data?.items?.[0] ?? null;
  const cpSet = new Set((activeRun?.checkpoints ?? []).filter((c) => c.verified).map((c) => c.stage_name));
  const stageStatusMap = new Map<string, string>();
  for (const sr of activeRun?.stages ?? []) {
    stageStatusMap.set(sr.stage_name, sr.status);
  }
  const hasMedia = (p.media ?? []).length > 0;
  const toggleWi = (id: string) =>
    setSelectedWorkItems((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));

  return (
    <div className="stack-md">
      <div className="page-header">
        <div>
          <Link to="/projects" className="muted" style={{ display: "inline-flex", alignItems: "center", gap: 4 }}>
            <ArrowLeft size={13} aria-hidden="true" /> Back to Projects
          </Link>
          <h1 style={{ marginTop: 4 }}>{p.name} <StatusBadge status={p.status} /></h1>
          <p className="page-subtitle">
            Client: <Link to={`/clients/${p.client_id}`}>{p.client_name}</Link> · Deadline: {formatDate(p.deadline_at)} · Target: {p.requested_clip_count} clips ({p.required_aspect_ratio})
          </p>
        </div>
        <div className="btn-group">
          <button
            type="button"
            className="btn btn-primary"
            disabled={!hasMedia || startPipeMut.isPending}
            onClick={() => startPipeMut.mutate((p.media ?? []).length === 1 ? p.media?.[0].id : undefined)}
            title={hasMedia ? "Run recorded-video pipeline (Stages A–J)" : "Attach source media first"}
          >
            <Play size={14} aria-hidden="true" /> Process Project
          </button>
          <Link to={`/review?project=${p.id}`} className="btn">Review Candidates</Link>
          <Link to={`/deliveries?project=${p.id}`} className="btn">Deliveries</Link>
        </div>
      </div>

      {errMsg ? <ErrorBanner message={errMsg} /> : null}
      {p.brand_warning ? (
        <div className="banner banner-warn" role="alert">
          <AlertTriangle size={16} aria-hidden="true" />
          <div>
            <strong>Brand profile not assigned.</strong> Assign a brand kit to this project or its client before rendering to prevent cross-client branding mistakes.
          </div>
        </div>
      ) : null}

      {summary ? (
        <section className="card stack-sm" aria-label="Project processing summary">
          <div className="card-header">
            <h2>Processing Summary</h2>
            <span className="muted mono">Updated {formatDateTime(summary.updated_at)}</span>
          </div>
          <div className="kpi-grid" style={{ gridTemplateColumns: "repeat(auto-fit, minmax(150px, 1fr))", gap: 10 }}>
            <div><div className="muted">Source Duration</div><div className="mono" style={{ fontSize: 18, fontWeight: 600 }}>{formatTimecode(summary.source_duration_sec)}</div></div>
            <div><div className="muted">Detected / Shortlisted</div><div className="mono" style={{ fontSize: 18, fontWeight: 600 }}>{summary.candidates_detected} / {summary.candidates_shortlisted}</div></div>
            <div><div className="muted">Rendered / QA Warn</div><div className="mono" style={{ fontSize: 18, fontWeight: 600 }}>{summary.candidates_rendered} / {summary.qa_warnings}</div></div>
            <div><div className="muted">Approved / Delivered</div><div className="mono" style={{ fontSize: 18, fontWeight: 600 }}>{summary.candidates_approved} / {summary.delivered_clip_count}</div></div>
          </div>
          <div className="muted mono">
            Rejected: {summary.candidates_rejected} · Stage time: {summary.total_processing_sec.toFixed(1)}s · Render time: {summary.total_render_sec.toFixed(1)}s
          </div>
        </section>
      ) : null}

      {activeRun ? (
        <section className="card stack-sm" aria-label="Production pipeline run">
          <div className="card-header">
            <div>
              <h2>
                Pipeline Run <span className="mono">{activeRun.id.slice(0, 8)}</span>{" "}
                <StatusBadge status={activeRun.status} />
                {activeRun.is_batch ? <StatusBadge status="batch" label="Batch" /> : null}
              </h2>
              <div className="muted mono">
                v{activeRun.pipeline_version} · cfg {activeRun.config_fingerprint} · {Math.round(activeRun.progress)}%
                {activeRun.selected_audio_stream_index !== null ? ` · Audio stream #${activeRun.selected_audio_stream_index}` : ""}
              </div>
            </div>
            <div className="btn-group">
              {activeRun.status === "queued" || activeRun.status === "running" ? (
                <button type="button" className="btn btn-sm" onClick={() => cancelPipeMut.mutate(activeRun.id)}>
                  <Square size={12} aria-hidden="true" /> Cancel
                </button>
              ) : null}
              {activeRun.status === "failed" || activeRun.status === "interrupted" ? (
                <button
                  type="button"
                  className="btn btn-sm btn-primary"
                  onClick={() =>
                    activeRun.status === "interrupted"
                      ? resumePipeMut.mutate({ runId: activeRun.id })
                      : retryStageMut.mutate({ runId: activeRun.id, stage: activeRun.current_stage ?? "source_validation" })
                  }
                >
                  <RotateCcw size={12} aria-hidden="true" /> {activeRun.status === "interrupted" ? "Resume Run" : "Retry Stage"}
                </button>
              ) : null}
            </div>
          </div>

          <div className="meter-track" role="progressbar" aria-valuenow={Math.round(activeRun.progress)} aria-valuemin={0} aria-valuemax={100} aria-label="Pipeline progress">
            <div className="meter-fill-score" style={{ width: `${Math.max(0, Math.min(100, activeRun.progress))}%` }} />
          </div>

          <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
            {PIPELINE_STAGES.map((st) => {
              const verified = cpSet.has(st.key);
              const rawSt = stageStatusMap.get(st.key);
              const badgeSt = verified ? "completed" : rawSt ?? (activeRun.current_stage === st.key ? activeRun.status : "pending");
              return <StatusBadge key={st.key} status={badgeSt} label={st.short} />;
            })}
          </div>

          {activeRun.error_message ? (
            <div className="banner banner-danger" role="alert">
              <div><strong>{activeRun.error_code ?? "Error"}:</strong> {activeRun.error_message}</div>
            </div>
          ) : null}

          {activeRun.status === "waiting_for_input" ? (
            <div className="banner banner-warn stack-sm" role="status" style={{ display: "block" }}>
              <div><strong>Action required:</strong> {activeRun.waiting_payload?.message ?? labelize(activeRun.waiting_reason ?? "waiting_for_input")}</div>
              {activeRun.waiting_reason === "audio_track_selection_required" ? (
                <div className="row-gap" style={{ marginTop: 8 }}>
                  <select className="inline-select" value={selectedAudioStream} onChange={(e) => setSelectedAudioStream(e.target.value)} aria-label="Select audio stream">
                    <option value="">Choose audio stream…</option>
                    {(activeRun.waiting_payload?.tracks ?? []).map((t) => (
                      <option key={t.stream_index} value={String(t.stream_index)}>
                        Stream #{t.stream_index} ({t.codec}, {t.channels}ch{t.language ? `, ${t.language}` : ""}{t.title ? ` — ${t.title}` : ""})
                      </option>
                    ))}
                  </select>
                  <button
                    type="button"
                    className="btn btn-sm btn-primary"
                    disabled={!selectedAudioStream || resumePipeMut.isPending}
                    onClick={() => resumePipeMut.mutate({ runId: activeRun.id, audioStreamIndex: Number(selectedAudioStream) })}
                  >
                    Resume with Track
                  </button>
                </div>
              ) : null}
              {activeRun.waiting_reason === "candidate_selection_required" ? (
                <div className="stack-sm" style={{ marginTop: 8 }}>
                  <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
                    {(activeRun.waiting_payload?.work_item_ids ?? []).map((wid) => {
                      const wi = (p.work_items ?? []).find((x) => x.id === wid);
                      return (
                        <label key={wid} className="row-gap" style={{ fontSize: 13 }}>
                          <input type="checkbox" checked={selectedWorkItems.includes(wid)} onChange={() => toggleWi(wid)} />
                          {wi ? wi.title : wid.slice(0, 8)}
                        </label>
                      );
                    })}
                  </div>
                  <div className="btn-group">
                    <button
                      type="button"
                      className="btn btn-sm btn-primary"
                      disabled={selectedWorkItems.length === 0 || resumePipeMut.isPending}
                      onClick={() => resumePipeMut.mutate({ runId: activeRun.id, workItemIds: selectedWorkItems, renderSelected: true })}
                    >
                      Render Selected ({selectedWorkItems.length})
                    </button>
                    <Link to={`/review?project=${p.id}`} className="btn btn-sm">Open Clip Review</Link>
                  </div>
                </div>
              ) : null}
              {activeRun.waiting_reason === "human_approval_required" ? (
                <div className="btn-group" style={{ marginTop: 8 }}>
                  <Link to={`/review?project=${p.id}`} className="btn btn-sm">Review &amp; Approve Clips</Link>
                  <button
                    type="button"
                    className="btn btn-sm btn-primary"
                    disabled={resumePipeMut.isPending}
                    onClick={() => resumePipeMut.mutate({ runId: activeRun.id })}
                  >
                    Package Approved Clips
                  </button>
                </div>
              ) : null}
            </div>
          ) : null}
        </section>
      ) : null}

      {(runsQ.data?.items ?? []).length > 1 ? (
        <section className="card stack-sm" aria-label="Pipeline run history">
          <div className="card-header"><h2>Run History ({(runsQ.data?.items ?? []).length})</h2></div>
          <div className="table-wrap">
            <table>
              <thead>
                <tr><th>Run</th><th>Status</th><th>Stage</th><th>Progress</th><th>Created</th></tr>
              </thead>
              <tbody>
                {(runsQ.data?.items ?? []).map((r) => (
                  <tr key={r.id}>
                    <td className="mono">{r.id.slice(0, 8)}{r.is_batch ? " (batch)" : ""}</td>
                    <td><StatusBadge status={r.status} /></td>
                    <td>{r.current_stage ? labelize(r.current_stage) : "—"}</td>
                    <td className="mono">{Math.round(r.progress)}%</td>
                    <td className="muted mono">{formatDateTime(r.created_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      ) : null}

      <div className="grid-2">
        <section className="card stack-sm">
          <div className="card-header"><h2>Workflow Transition</h2></div>
          <div className="row-gap">
            <select className="inline-select" style={{ flex: 1 }} value={nextStatus} onChange={(e) => setNextStatus(e.target.value)} aria-label="Next project status">
              <option value="">Select next state…</option>
              {PROJECT_STATUSES.map((s) => (
                <option key={s} value={s}>{labelize(s)}</option>
              ))}
            </select>
            <input className="inline-input" style={{ flex: 1 }} placeholder="Transition note…" value={statusNote} onChange={(e) => setStatusNote(e.target.value)} aria-label="Transition note" />
            <button type="button" className="btn btn-primary btn-sm" disabled={!nextStatus || statusMut.isPending} onClick={() => statusMut.mutate()}>
              Apply
            </button>
          </div>
          <div className="muted">
            Invalid transitions are rejected server-side. Marking <strong>Delivered</strong> requires at least one verified delivery package.
          </div>
        </section>

        <section className="card stack-sm">
          <div className="card-header"><h2>Branding &amp; Commercial Record</h2></div>
          <div><strong>Brand Kit:</strong> {p.brand_profile_id ? <span className="mono">{p.brand_profile_id}@v{p.brand_profile_version ?? 1}</span> : "Unassigned"}</div>
          <div><strong>Export Profile:</strong> <span className="mono">{p.export_profile_id ?? "Default"}</span></div>
          <div><strong>Quoted / Agreed:</strong> <span className="mono">{p.quoted_fee ?? "—"} / {p.agreed_fee ?? "—"} {p.currency}</span> <StatusBadge status={p.payment_status} /></div>
          <div><strong>Brief:</strong> {p.content_brief || "—"}</div>
        </section>

        <section className="card stack-sm">
          <div className="card-header"><h2>Attached Media ({(p.media ?? []).length})</h2></div>
          <div className="row-gap">
            <select className="inline-select" style={{ flex: 1 }} value={attachMediaId} onChange={(e) => setAttachMediaId(e.target.value)} aria-label="Attach imported media">
              <option value="">Attach imported video…</option>
              {(mediaQ.data?.items ?? []).map((m) => (
                <option key={m.id} value={m.id}>{m.original_filename}</option>
              ))}
            </select>
            <button type="button" className="btn btn-sm" disabled={!attachMediaId || attachMut.isPending} onClick={() => attachMut.mutate()}>
              Attach
            </button>
          </div>
          {(p.media ?? []).length === 0 ? (
            <p className="muted">No source media attached. Upload in <Link to="/media">Media Library</Link>.</p>
          ) : (
            (p.media ?? []).map((m) => (
              <div key={m.id} className="row-between" style={{ padding: "6px 0", borderBottom: "1px solid var(--border-subtle)" }}>
                <div>
                  <strong>{m.original_filename}</strong>
                  <div className="muted mono">{m.width}×{m.height} · {formatTimecode(m.duration_sec)} · {formatBytes(m.file_size_bytes)}</div>
                </div>
                <StatusBadge status={m.role} />
              </div>
            ))
          )}
        </section>

        <section className="card stack-sm">
          <div className="card-header"><h2>Work Items ({(p.work_items ?? []).length})</h2></div>
          {(p.work_items ?? []).length === 0 ? (
            <p className="muted">No clip work items assigned yet. Shortlist candidates from <Link to="/review">Clip Review</Link>.</p>
          ) : (
            (p.work_items ?? []).map((wi) => (
              <div key={wi.id} className="row-between" style={{ padding: "6px 0", borderBottom: "1px solid var(--border-subtle)" }}>
                <div>
                  <Link to={`/editor/${wi.id}`}><strong>{wi.title}</strong></Link>
                  <div className="muted mono">{formatTimecode(wi.resolved_start_sec)} – {formatTimecode(wi.resolved_end_sec)}</div>
                </div>
                <div className="row-gap">
                  {wi.qa_status ? <StatusBadge status={wi.qa_status} label={`QA: ${wi.qa_status}`} /> : null}
                  <StatusBadge status={wi.status} />
                </div>
              </div>
            ))
          )}
        </section>
      </div>

      <section className="card stack-sm">
        <div className="card-header"><h2>Project Audit History</h2></div>
        {(p.review_events ?? []).map((ev) => (
          <div key={ev.id} className="row-between" style={{ padding: "5px 0", borderBottom: "1px solid var(--border-subtle)" }}>
            <div>
              <strong>{labelize(ev.event_type)}</strong> · {ev.previous_status ? `${ev.previous_status} → ` : ""}{ev.next_status}
              {ev.notes ? <div className="muted">{ev.notes}</div> : null}
            </div>
            <span className="muted mono">{formatDateTime(ev.created_at)}</span>
          </div>
        ))}
      </section>
    </div>
  );
}
