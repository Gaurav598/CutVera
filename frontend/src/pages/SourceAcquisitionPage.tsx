import { useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, CheckCircle2, Download, FolderInput, Globe, HardDrive, Radio, RefreshCw, Square, Youtube } from "lucide-react";
import { apiRequest } from "../api/client";
import type {
  AcquisitionDiagnosticsPayload,
  AcquisitionSession,
  ClientRecord,
  ObsProfile,
  ProjectRecord,
  SourceInspectionPayload,
} from "../api/types";
import { ModalDialog } from "../components/ModalDialog";
import { ObsWorkflowPanel } from "../components/ObsWorkflowPanel";
import { ErrorBanner, StatusBadge } from "../components/Primitives";
import { formatBytes, formatDateTime, formatTimecode, labelize } from "../utils/format";

type SourceTab = "local" | "youtube" | "url" | "obs" | "lan";

const AUTH_OPTIONS = [
  { value: "client_provided_permission", label: "Client-provided source and permission" },
  { value: "creator_owned_recording", label: "Creator-owned recording" },
  { value: "licensed_media", label: "Licensed media" },
  { value: "original_local_recording", label: "Original local recording" },
  { value: "other_authorized_access", label: "Other authorized access" },
];

export function SourceAcquisitionPage() {
  const qc = useQueryClient();
  const [tab, setTab] = useState<SourceTab>("obs");
  const [errMsg, setErrMsg] = useState<string | null>(null);
  const [infoMsg, setInfoMsg] = useState<string | null>(null);

  // Common client/project & authorization declaration
  const [clientId, setClientId] = useState("");
  const [projectId, setProjectId] = useState("");
  const [authBasis, setAuthBasis] = useState("creator_owned_recording");
  const [authAck, setAuthAck] = useState(false);
  const [authNote, setAuthNote] = useState("");

  // Inspect & URL state
  const [sourceRef, setSourceRef] = useState("");
  const [inspection, setInspection] = useState<SourceInspectionPayload | null>(null);

  // OBS & AI handoff state
  const [selectedSessionId, setSelectedSessionId] = useState<string | null>(null);
  const [showSegments, setShowSegments] = useState<boolean>(true);
  const [confirmAiSessionId, setConfirmAiSessionId] = useState<string | null>(null);

  const clientsQ = useQuery({
    queryKey: ["clients-list"],
    queryFn: () => apiRequest<{ items: ClientRecord[] }>("/api/clients?limit=100"),
  });
  const projectsQ = useQuery({
    queryKey: ["projects-list"],
    queryFn: () => apiRequest<{ items: ProjectRecord[] }>("/api/projects?limit=100"),
  });
  const diagQ = useQuery({
    queryKey: ["acq-diagnostics"],
    queryFn: () => apiRequest<AcquisitionDiagnosticsPayload>("/api/acquisition/diagnostics"),
    refetchInterval: 15_000,
  });
  const obsProfilesQ = useQuery({
    queryKey: ["obs-profiles"],
    queryFn: () => apiRequest<{ items: ObsProfile[] }>("/api/acquisition/obs/profiles"),
  });
  const sessionsQ = useQuery({
    queryKey: ["acq-sessions"],
    queryFn: () => apiRequest<{ items: AcquisitionSession[] }>("/api/acquisition/sessions?limit=50"),
    refetchInterval: (q) => {
      const items = q.state.data?.items ?? [];
      return items.some((s) => ["CAPTURING", "RECONNECTING", "WAITING_FOR_SOURCE", "FINALIZING"].includes(s.status)) ? 2500 : 12_000;
    },
  });
  const detailId = selectedSessionId ?? sessionsQ.data?.items?.[0]?.id ?? null;
  const sessionDetailQ = useQuery({
    queryKey: ["acq-session-detail", detailId],
    queryFn: () => apiRequest<AcquisitionSession>(`/api/acquisition/sessions/${detailId}`),
    enabled: Boolean(detailId),
    refetchInterval: (q) => {
      const st = q.state.data?.status ?? "";
      return ["CAPTURING", "RECONNECTING", "WAITING_FOR_SOURCE", "FINALIZING"].includes(st) ? 2500 : false;
    },
  });

  const inspectMut = useMutation({
    mutationFn: (opts: { sourceType?: string; persist?: boolean }) =>
      apiRequest<SourceInspectionPayload>("/api/acquisition/inspect", {
        method: "POST",
        body: {
          source_type: opts.sourceType ?? null,
          source_ref: sourceRef,
          client_id: clientId || null,
          project_id: projectId || null,
          persist_reference: Boolean(opts.persist),
          authorization_basis: authBasis,
          authorization_note: authNote,
        },
      }),
    onSuccess: (data) => {
      setErrMsg(null);
      setInspection(data);
      setInfoMsg(data.acquirable ? "Source inspected and ready." : "Source inspected (reference/read-only or unsupported).");
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const createSessionMut = useMutation({
    mutationFn: (sourceType: string) =>
      apiRequest<AcquisitionSession>("/api/acquisition/sessions", {
        method: "POST",
        body: {
          source_type: sourceType,
          source_ref: sourceRef,
          client_id: clientId || null,
          project_id: projectId || null,
          authorization_basis: authBasis,
          authorization_acknowledged: authAck,
          authorization_note: authNote,
          auto_start: true,
        },
      }),
    onSuccess: (sess) => {
      setErrMsg(null);
      setSelectedSessionId(sess.id);
      setInfoMsg(`Acquisition session ${sess.id.slice(0, 8)} started (${sess.status}).`);
      qc.invalidateQueries({ queryKey: ["acq-sessions"] });
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const stopMut = useMutation({
    mutationFn: (sid: string) => apiRequest<AcquisitionSession>(`/api/acquisition/sessions/${sid}/stop`, { method: "POST" }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["acq-sessions"] }),
    onError: (err) => setErrMsg((err as Error).message),
  });

  const recoverMut = useMutation({
    mutationFn: (sid: string) =>
      apiRequest<AcquisitionSession>(`/api/acquisition/sessions/${sid}/recover`, { method: "POST", body: { resume_capture: false } }),
    onSuccess: () => {
      setInfoMsg("Session manifest and segments reconciled.");
      qc.invalidateQueries({ queryKey: ["acq-sessions"] });
      qc.invalidateQueries({ queryKey: ["acq-session-detail"] });
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const consolidateMut = useMutation({
    mutationFn: (sid: string) =>
      apiRequest<{ media_asset_id: string; method?: string }>(`/api/acquisition/sessions/${sid}/consolidate`, { method: "POST" }),
    onSuccess: (res) => {
      setErrMsg(null);
      setInfoMsg(`Consolidated into Media Library (${res.media_asset_id.slice(0, 8)}). Original segment package preserved.`);
      qc.invalidateQueries({ queryKey: ["acq-sessions"] });
      qc.invalidateQueries({ queryKey: ["acq-session-detail"] });
      qc.invalidateQueries({ queryKey: ["media-list"] });
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const processAiMut = useMutation({
    mutationFn: (sid: string) =>
      apiRequest<{ id: string; status: string }>(`/api/acquisition/sessions/${sid}/process-ai`, {
        method: "POST",
        body: { project_id: projectId || null, run_async: true, confirmed: true },
      }),
    onSuccess: (run) => {
      setConfirmAiSessionId(null);
      setErrMsg(null);
      setInfoMsg(`AI pipeline run ${run.id.slice(0, 8)} queued (${run.status}). Human review & approval remain mandatory.`);
      qc.invalidateQueries({ queryKey: ["acq-session-detail"] });
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const activeSess = sessionDetailQ.data ?? sessionsQ.data?.items?.[0] ?? null;
  const diag = diagQ.data;
  const srtDiag = diag?.adapters.find((a) => a.adapter_id === "lan_srt");
  const obsDiag = diag?.adapters.find((a) => a.adapter_id === "obs_studio");
  const allowControlGlobal = Boolean((obsDiag?.capabilities as Record<string, unknown> | undefined)?.obs_allow_control_global);
  const lastSeg = activeSess?.segments?.length ? activeSess.segments[activeSess.segments.length - 1] : null;

  return (
    <div className="stack-md">
      <div className="page-header">
        <div>
          <h1>Source Acquisition</h1>
          <p className="page-subtitle">
            Policy-compliant YouTube metadata inspection, authorized direct HTTP/HLS capture, OBS Studio WS v5 monitoring, and resumable segmented manifests.
          </p>
        </div>
        {diag?.disk.free_gb != null ? (
          <div className="badge badge-neutral mono">
            <HardDrive size={12} aria-hidden="true" /> {diag.disk.volume} {diag.disk.free_gb.toFixed(1)} GiB free (reserve {diag.disk.emergency_reserve_gb.toFixed(0)} GiB)
          </div>
        ) : null}
      </div>

      {errMsg ? <ErrorBanner message={errMsg} /> : null}
      {infoMsg ? (
        <div className="banner" role="status">
          <CheckCircle2 size={15} aria-hidden="true" /> <span>{infoMsg}</span>
        </div>
      ) : null}

      <div className="card stack-sm" role="region" aria-label="Client and authorization declaration">
        <div className="card-header"><h2>Project Association &amp; Authorization Declaration</h2></div>
        <div className="grid-2">
          <div className="row-gap">
            <select className="inline-select" style={{ flex: 1 }} value={clientId} onChange={(e) => setClientId(e.target.value)} aria-label="Client">
              <option value="">No client selected</option>
              {(clientsQ.data?.items ?? []).map((c) => <option key={c.id} value={c.id}>{c.display_name}</option>)}
            </select>
            <select className="inline-select" style={{ flex: 1 }} value={projectId} onChange={(e) => setProjectId(e.target.value)} aria-label="Project">
              <option value="">No project selected</option>
              {(projectsQ.data?.items ?? []).map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
            </select>
          </div>
          <div className="row-gap">
            <select className="inline-select" style={{ flex: 1 }} value={authBasis} onChange={(e) => setAuthBasis(e.target.value)} aria-label="Authorization basis">
              {AUTH_OPTIONS.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
            </select>
            <input className="inline-input" style={{ flex: 1 }} value={authNote} onChange={(e) => setAuthNote(e.target.value)} placeholder="Provenance note (optional)" aria-label="Authorization note" />
          </div>
        </div>
        <label className="row-gap" style={{ fontSize: 13 }}>
          <input type="checkbox" checked={authAck} onChange={(e) => setAuthAck(e.target.checked)} />
          <span>I confirm this acquisition uses an authorized source. (Audit record only; does not override platform terms or copyright law.)</span>
        </label>
      </div>

      <div className="btn-group" role="tablist" aria-label="Source acquisition modes">
        <button type="button" role="tab" aria-selected={tab === "local"} className={`btn ${tab === "local" ? "btn-primary" : ""}`} onClick={() => setTab("local")}><FolderInput size={14} aria-hidden="true" /> Local File</button>
        <button type="button" role="tab" aria-selected={tab === "youtube"} className={`btn ${tab === "youtube" ? "btn-primary" : ""}`} onClick={() => setTab("youtube")}><Youtube size={14} aria-hidden="true" /> YouTube Reference</button>
        <button type="button" role="tab" aria-selected={tab === "url"} className={`btn ${tab === "url" ? "btn-primary" : ""}`} onClick={() => setTab("url")}><Globe size={14} aria-hidden="true" /> Authorized Media URL</button>
        <button type="button" role="tab" aria-selected={tab === "obs"} className={`btn ${tab === "obs" ? "btn-primary" : ""}`} onClick={() => setTab("obs")}><Radio size={14} aria-hidden="true" /> OBS Studio</button>
        <button type="button" role="tab" aria-selected={tab === "lan"} className={`btn ${tab === "lan" ? "btn-primary" : ""}`} onClick={() => setTab("lan")}><HardDrive size={14} aria-hidden="true" /> LAN / SRT</button>
      </div>

      {tab === "local" ? (
        <section className="card stack-sm">
          <h2>Local Recording Import</h2>
          <p className="muted">Local files continue directly through the existing Phase 2 streaming SHA-256 &amp; FFprobe ingestion service or the secure chunked browser uploader.</p>
          <div className="btn-group">
            <Link to="/media" className="btn btn-primary">Open Media Library Uploader</Link>
          </div>
          <div className="muted mono">CLI alternative: python -m app media import "D:\Videos\recording.mp4"</div>
        </section>
      ) : null}

      {tab === "youtube" ? (
        <section className="card stack-sm">
          <h2>YouTube Reference &amp; Broadcast Metadata</h2>
          <div className="banner banner-warn" role="note">
            <AlertTriangle size={16} aria-hidden="true" />
            <div>
              CutVera can inspect YouTube broadcast information, but a YouTube URL alone does not guarantee an officially supported media acquisition path. Connect OBS or import an authorized recording to process the actual video.
            </div>
          </div>
          <div className="row-gap">
            <input className="inline-input" style={{ flex: 1 }} placeholder="https://www.youtube.com/watch?v=... or /live/..." value={sourceRef} onChange={(e) => setSourceRef(e.target.value)} aria-label="YouTube URL" />
            <button type="button" className="btn btn-primary" disabled={!sourceRef || inspectMut.isPending} onClick={() => inspectMut.mutate({ sourceType: "youtube_ref", persist: true })}>
              Inspect Reference
            </button>
          </div>
          {inspection && inspection.source_type === "youtube_ref" ? (
            <div className="card stack-sm" style={{ background: "var(--surface-muted)" }}>
              <div className="row-between">
                <strong>{inspection.title || `Video ID: ${inspection.source_identifier || "—"}`}</strong>
                <StatusBadge status={inspection.availability_state} />
              </div>
              <div className="muted mono">ID: {inspection.source_identifier || "—"} · Acquirable directly: No (reference only)</div>
              <div className="muted">{inspection.explanation}</div>
              {inspection.alternatives.length ? (
                <ul className="muted" style={{ margin: 0, paddingLeft: 18 }}>
                  {inspection.alternatives.map((a) => <li key={a}>{a}</li>)}
                </ul>
              ) : null}
            </div>
          ) : null}
        </section>
      ) : null}

      {tab === "url" ? (
        <section className="card stack-sm">
          <h2>Authorized Direct HTTP / HLS / DASH URL</h2>
          <p className="muted">SSRF-protected (blocks localhost, private LAN, link-local, metadata IPs, embedded creds &amp; DRM/encrypted playlists). Signed URL tokens are redacted from logs and SQLite.</p>
          <div className="row-gap">
            <input className="inline-input" style={{ flex: 1 }} placeholder="https://cdn.example.com/authorized-video.mp4 or playlist.m3u8" value={sourceRef} onChange={(e) => setSourceRef(e.target.value)} aria-label="Authorized media URL" />
            <button type="button" className="btn" disabled={!sourceRef || inspectMut.isPending} onClick={() => inspectMut.mutate({})}>Inspect URL</button>
            <button type="button" className="btn btn-primary" disabled={!sourceRef || !authAck || createSessionMut.isPending} onClick={() => createSessionMut.mutate(sourceRef.split("?")[0].toLowerCase().endsWith(".m3u8") ? "hls" : sourceRef.split("?")[0].toLowerCase().endsWith(".mpd") ? "dash" : "direct_http")}>
              <Download size={14} aria-hidden="true" /> Start Acquisition
            </button>
          </div>
          {inspection && inspection.source_type !== "youtube_ref" ? (
            <div className="card stack-sm" style={{ background: "var(--surface-muted)" }}>
              <div className="row-between">
                <strong>{inspection.title || inspection.original_ref_redacted}</strong>
                <StatusBadge status={inspection.availability_state} />
              </div>
              <div className="muted mono">
                Format: {inspection.expected_format || "—"} · Size: {inspection.expected_size_bytes ? formatBytes(inspection.expected_size_bytes) : "Unknown"} · Resumable: {inspection.supports_range ? "Yes" : "No"}
              </div>
              <div className="muted">{inspection.explanation}</div>
            </div>
          ) : null}
        </section>
      ) : null}

      {tab === "obs" ? (
        <ObsWorkflowPanel
          profiles={obsProfilesQ.data?.items ?? []}
          clientId={clientId}
          projectId={projectId}
          authBasis={authBasis}
          authAck={authAck}
          authNote={authNote}
          allowControlGlobal={allowControlGlobal}
          onSelectSession={(sid) => {
            setSelectedSessionId(sid);
            setShowSegments(true);
          }}
          onError={setErrMsg}
          onInfo={setInfoMsg}
        />
      ) : null}

      {tab === "lan" ? (
        <section className="card stack-sm">
          <h2>Two-PC LAN / SRT Ingest</h2>
          <div className="row-between">
            <div>
              <strong>FFmpeg SRT Status:</strong> {srtDiag?.summary ?? "Checking…"}
            </div>
            <StatusBadge status={srtDiag?.status ?? "NOT CONFIGURED"} />
          </div>
          <p className="muted">Wildcard listening (`0.0.0.0`) is refused by security policy. For zero-port setup, configure OBS automatic splitting (300 s MKV) and point an OBS profile at the shared LAN recording directory.</p>
        </section>
      ) : null}

      <section className="card stack-sm" aria-label="Acquisition sessions">
        <div className="card-header">
          <h2>Acquisition Sessions ({(sessionsQ.data?.items ?? []).length})</h2>
          <button type="button" className="btn btn-sm" onClick={() => qc.invalidateQueries({ queryKey: ["acq-sessions"] })}><RefreshCw size={12} aria-hidden="true" /> Refresh</button>
        </div>
        {(sessionsQ.data?.items ?? []).length === 0 ? (
          <p className="muted">No acquisition sessions recorded yet.</p>
        ) : (
          <div className="table-wrap">
            <table>
              <thead><tr><th>Session</th><th>Type</th><th>Status</th><th>Segments</th><th>Duration</th><th>Bytes</th><th>Gaps</th><th>Started</th></tr></thead>
              <tbody>
                {(sessionsQ.data?.items ?? []).map((s) => (
                  <tr key={s.id} onClick={() => setSelectedSessionId(s.id)} style={{ cursor: "pointer" }}>
                    <td className="mono">{s.id.slice(0, 8)}</td>
                    <td>{labelize(s.source_type)}</td>
                    <td><StatusBadge status={s.status} /></td>
                    <td className="mono">{s.total_segments}</td>
                    <td className="mono">{formatTimecode(s.total_duration_sec)}</td>
                    <td className="mono">{formatBytes(s.total_bytes)}</td>
                    <td className="mono">{s.timeline_gap_count}</td>
                    <td className="muted mono">{formatDateTime(s.started_at ?? s.created_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {activeSess ? (
        <section className="card stack-sm" aria-label="Active acquisition session detail">
          <div className="card-header">
            <div>
              <h2>Session <span className="mono">{activeSess.id.slice(0, 8)}</span> <StatusBadge status={activeSess.status} /></h2>
              <div className="muted mono">
                {activeSess.source_ref_redacted} · Topology: {activeSess.capture_topology} · Reconnects: {activeSess.reconnect_count} · Interruptions: {activeSess.interruption_count} · Gaps: {activeSess.timeline_gap_count}
              </div>
            </div>
            <div className="btn-group">
              {["CAPTURING", "RECONNECTING", "WAITING_FOR_SOURCE"].includes(activeSess.status) ? (
                <button type="button" className="btn btn-sm" onClick={() => stopMut.mutate(activeSess.id)}><Square size={12} aria-hidden="true" /> Stop</button>
              ) : null}
              <button type="button" className="btn btn-sm" onClick={() => setShowSegments((s) => !s)}>
                {showSegments ? "Hide Segments" : "View Segments"} ({activeSess.total_segments})
              </button>
              <button type="button" className="btn btn-sm" disabled={recoverMut.isPending} onClick={() => recoverMut.mutate(activeSess.id)}>
                Reconcile Manifest
              </button>
              {activeSess.total_segments > 0 && !activeSess.media_asset_id ? (
                <button type="button" className="btn btn-sm btn-primary" disabled={consolidateMut.isPending} onClick={() => consolidateMut.mutate(activeSess.id)}>
                  Consolidate Recording
                </button>
              ) : null}
              {activeSess.media_asset_id ? (
                <button type="button" className="btn btn-sm btn-primary" disabled={processAiMut.isPending} onClick={() => setConfirmAiSessionId(activeSess.id)}>
                  Process with AI
                </button>
              ) : null}
              <a className="btn btn-sm" href={`/api/acquisition/sessions/${activeSess.id}/manifest`} target="_blank" rel="noreferrer">Manifest JSON</a>
            </div>
          </div>
          <div className="kpi-grid" style={{ gridTemplateColumns: "repeat(auto-fit, minmax(140px, 1fr))", marginBottom: 0 }}>
            <div className="kpi-card">
              <span className="kpi-label">OBS Connection</span>
              <span className="mono">{activeSess.live_status?.obs_connection_state ?? (activeSess.source_type === "obs_capture" ? "idle" : "—")}</span>
            </div>
            <div className="kpi-card">
              <span className="kpi-label">Recording State</span>
              <span className="mono">{activeSess.live_status ? (activeSess.live_status.record_active ? "Recording" : "Stopped") : labelize(activeSess.status)}</span>
            </div>
            <div className="kpi-card">
              <span className="kpi-label">Storage / Segments</span>
              <span className="mono">{formatBytes(activeSess.total_bytes)} / {activeSess.total_segments}</span>
            </div>
            <div className="kpi-card">
              <span className="kpi-label">Last Finalized</span>
              <span className="mono">{lastSeg ? lastSeg.filename : "—"}</span>
            </div>
            <div className="kpi-card">
              <span className="kpi-label">Media Asset</span>
              <span className="mono">{activeSess.media_asset_id ? <Link to="/media">{activeSess.media_asset_id.slice(0, 8)}</Link> : "Pending"}</span>
            </div>
          </div>
          {activeSess.error_message ? (
            <div className="banner banner-danger" role="alert"><strong>{activeSess.error_code ?? "Error"}:</strong> {activeSess.error_message}</div>
          ) : null}
          {activeSess.timeline_gap_count > 0 ? (
            <div className="banner banner-warn" role="alert">
              <AlertTriangle size={15} aria-hidden="true" /> <span>{activeSess.timeline_gap_count} timeline gap(s) detected — missing intervals are preserved explicitly, never fabricated.</span>
            </div>
          ) : null}
          {showSegments && (activeSess.segments ?? []).length > 0 ? (
            <div className="table-wrap">
              <table>
                <thead><tr><th>#</th><th>File</th><th>Status</th><th>Duration</th><th>Size</th><th>SHA-256</th><th>Probe</th><th>Gap/Disc</th></tr></thead>
                <tbody>
                  {(activeSess.segments ?? []).map((seg) => (
                    <tr key={seg.id}>
                      <td className="mono">{seg.sequence_number}</td>
                      <td className="mono">{seg.filename}</td>
                      <td><StatusBadge status={seg.status} /></td>
                      <td className="mono">{formatTimecode(seg.duration_sec)}</td>
                      <td className="mono">{formatBytes(seg.size_bytes)}</td>
                      <td className="mono">{seg.sha256 ? seg.sha256.slice(0, 12) + "…" : "—"}</td>
                      <td>{seg.probe_status}</td>
                      <td className="mono">{seg.discontinuity ? `⚠ ${seg.gap_before_sec.toFixed(1)}s` : "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : null}
        </section>
      ) : null}

      {diag?.operational ? (
        <section className="card stack-sm" aria-label="Operational reliability diagnostics">
          <div className="card-header">
            <h2>Operational Reliability</h2>
            <span className="muted mono">
              Last finalized segment: {diag.operational.last_successful_segment_at ? formatDateTime(diag.operational.last_successful_segment_at) : "None"}
            </span>
          </div>
          <div className="kpi-grid" style={{ gridTemplateColumns: "repeat(auto-fit, minmax(140px, 1fr))", gap: 10 }}>
            <div><div className="muted">Active Sessions</div><div className="mono" style={{ fontSize: 18, fontWeight: 600 }}>{diag.operational.active_sessions}</div></div>
            <div><div className="muted">Recovery Required</div><div className="mono" style={{ fontSize: 18, fontWeight: 600 }}>{diag.operational.recovery_required_sessions}</div></div>
            <div><div className="muted">Partial / Gaps</div><div className="mono" style={{ fontSize: 18, fontWeight: 600 }}>{diag.operational.partial_sessions} / {diag.operational.timeline_gaps_total}</div></div>
            <div><div className="muted">Failed Segs / Reconnects</div><div className="mono" style={{ fontSize: 18, fontWeight: 600 }}>{diag.operational.failed_segments} / {diag.operational.reconnects_total}</div></div>
          </div>
        </section>
      ) : null}

      {diag ? (
        <section className="card stack-sm" aria-label="Adapter diagnostics">
          <div className="card-header"><h2>Source Adapter Diagnostics</h2></div>
          <div className="kpi-grid" style={{ gridTemplateColumns: "repeat(auto-fit, minmax(220px, 1fr))", gap: 10 }}>
            {diag.adapters.map((a) => (
              <div key={a.adapter_id} style={{ padding: 10, border: "1px solid var(--border-subtle)", borderRadius: 8 }}>
                <div className="row-between"><strong>{labelize(a.adapter_id)}</strong><StatusBadge status={a.status} /></div>
                <div className="muted" style={{ fontSize: 12, marginTop: 4 }}>{a.summary}</div>
              </div>
            ))}
          </div>
        </section>
      ) : null}
      <ModalDialog
        open={Boolean(confirmAiSessionId)}
        title="Confirm AI Pipeline Handoff"
        onClose={() => setConfirmAiSessionId(null)}
        footer={
          <>
            <button type="button" className="btn" onClick={() => setConfirmAiSessionId(null)}>Cancel</button>
            <button
              type="button"
              className="btn btn-primary"
              disabled={processAiMut.isPending}
              onClick={() => confirmAiSessionId && processAiMut.mutate(confirmAiSessionId)}
            >
              Start AI Pipeline
            </button>
          </>
        }
      >
        <p className="muted">
          Submit this consolidated recording to the AI processing pipeline (Source Validation → Audio Selection → Transcription → Moment Detection → Candidate Preparation).
          Human review, QA, and clip approval remain strictly required before rendering or delivery.
        </p>
      </ModalDialog>
    </div>
  );
}
