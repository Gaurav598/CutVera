import { useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ListVideo } from "lucide-react";
import { apiRequest } from "../api/client";
import type { JobRecord, RenderQAReport, RenderRevisionSummary } from "../api/types";
import { ModalDialog } from "../components/ModalDialog";
import { EmptyState, ErrorBanner, StatusBadge } from "../components/Primitives";
import { formatBytes, formatDateTime } from "../utils/format";

export function RenderQueuePage() {
  const qc = useQueryClient();
  const [qaRevId, setQaRevId] = useState<string | null>(null);
  const [previewRev, setPreviewRev] = useState<RenderRevisionSummary | null>(null);

  const jobsQ = useQuery({
    queryKey: ["jobs"],
    queryFn: () => apiRequest<{ items: JobRecord[] }>("/api/jobs?limit=100"),
    refetchInterval: 4000,
  });
  const rendersQ = useQuery({
    queryKey: ["renders"],
    queryFn: () => apiRequest<{ items: RenderRevisionSummary[] }>("/api/renders?limit=100"),
    refetchInterval: 6000,
  });
  const qaQ = useQuery({
    queryKey: ["render-qa", qaRevId],
    queryFn: () => apiRequest<RenderQAReport>(`/api/renders/${qaRevId}/qa`),
    enabled: Boolean(qaRevId),
  });

  const cancelMut = useMutation({
    mutationFn: (id: string) => apiRequest(`/api/jobs/${id}/cancel`, { method: "POST" }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["jobs"] }),
  });
  const retryMut = useMutation({
    mutationFn: (id: string) => apiRequest(`/api/jobs/${id}/retry`, { method: "POST" }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["jobs"] }),
  });

  const jobs = jobsQ.data?.items ?? [];
  const renders = rendersQ.data?.items ?? [];

  return (
    <div className="stack-md">
      <div className="page-header">
        <div>
          <h1>Render Queue &amp; QA</h1>
          <p className="page-subtitle">
            Backed directly by SQLite durable jobs and automated Render QA reports. Render completion does not imply client approval.
          </p>
        </div>
      </div>

      {jobsQ.error ? <ErrorBanner message={(jobsQ.error as Error).message} /> : null}

      <section className="card stack-sm">
        <div className="card-header"><h2>Backend Jobs ({jobs.length})</h2></div>
        {jobs.length === 0 ? (
          <p className="muted">No queued, active, or historical backend jobs recorded yet.</p>
        ) : (
          <div className="table-wrapper" role="region" aria-label="Backend job queue" tabIndex={0}>
            <table className="data-table">
              <thead>
                <tr>
                  <th scope="col">Job Type</th>
                  <th scope="col">Stage / Status</th>
                  <th scope="col">Progress</th>
                  <th scope="col">Retries</th>
                  <th scope="col">Error</th>
                  <th scope="col">Updated</th>
                  <th scope="col">Controls</th>
                </tr>
              </thead>
              <tbody>
                {jobs.map((j) => (
                  <tr key={j.id}>
                    <th scope="row" className="mono">{j.job_type}</th>
                    <td><StatusBadge status={j.status} /></td>
                    <td className="mono">{Math.round(j.progress)}%</td>
                    <td className="mono">{j.retry_count}/{j.max_retry_count}</td>
                    <td className="muted">{j.error_message || "—"}</td>
                    <td className="mono muted">{formatDateTime(j.updated_at)}</td>
                    <td>
                      <div className="row-gap">
                        {["queued", "validating", "copying", "probing", "ready", "running"].includes(j.status) ? (
                          <button type="button" className="btn btn-sm" onClick={() => cancelMut.mutate(j.id)}>Cancel</button>
                        ) : null}
                        {["failed", "interrupted"].includes(j.status) && j.retry_count < j.max_retry_count ? (
                          <button type="button" className="btn btn-sm btn-primary" onClick={() => retryMut.mutate(j.id)}>Retry</button>
                        ) : null}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <section className="card stack-sm">
        <div className="card-header"><h2>Render Revisions &amp; QA Reports ({renders.length})</h2></div>
        {renders.length === 0 ? (
          <EmptyState
            icon={<ListVideo size={32} />}
            title="No render revisions yet"
            description="Open a clip in the Editor and click Create Render Revision to generate an export with automated technical and visual QA."
          />
        ) : (
          <div className="table-wrapper" role="region" aria-label="Render revisions" tabIndex={0}>
            <table className="data-table">
              <thead>
                <tr>
                  <th scope="col">Clip / Revision</th>
                  <th scope="col">Brand / Export</th>
                  <th scope="col">Encoder</th>
                  <th scope="col">Size / LUFS</th>
                  <th scope="col">QA</th>
                  <th scope="col">Status</th>
                  <th scope="col">Inspect</th>
                </tr>
              </thead>
              <tbody>
                {renders.map((r) => (
                  <tr key={r.id}>
                    <th scope="row">
                      {r.work_item_id ? <Link to={`/editor/${r.work_item_id}`}>{r.clip_title || "Clip"}</Link> : (r.clip_title || "Render")}
                      <div className="muted mono">Rev #{r.revision_number} {r.is_preview ? "· preview" : ""}</div>
                    </th>
                    <td className="mono muted">{r.brand_profile_id}@v{r.brand_profile_version} · {r.export_profile_id}</td>
                    <td className="mono">{r.encoder_used || "—"}{r.fallback_used ? " (fallback)" : ""}</td>
                    <td className="mono">{formatBytes(r.output_size_bytes)} · {r.measured_lufs !== null ? `${r.measured_lufs} LUFS` : "—"}</td>
                    <td>{r.qa_status ? <StatusBadge status={r.qa_status} /> : "—"}</td>
                    <td><StatusBadge status={r.approved ? "approved" : r.status} /></td>
                    <td>
                      <div className="row-gap">
                        {r.qa_status ? <button type="button" className="btn btn-sm" onClick={() => setQaRevId(r.id)}>QA</button> : null}
                        {r.has_output ? <button type="button" className="btn btn-sm" onClick={() => setPreviewRev(r)}>Play</button> : null}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <ModalDialog open={Boolean(qaRevId)} title="Render QA Report" onClose={() => setQaRevId(null)}>
        {qaQ.isLoading ? (
          <p className="muted">Loading QA checks…</p>
        ) : qaQ.data ? (
          <div className="stack-sm">
            <div className="row-between">
              <strong>Overall Status</strong>
              <StatusBadge status={qaQ.data.overall_status} />
            </div>
            <p className="muted" style={{ margin: 0 }}>{qaQ.data.summary}</p>
            <h3>Technical Checks</h3>
            {qaQ.data.technical_checks.map((c, i) => (
              <div key={i} className="row-between"><span>{c.name}: <span className="muted">{c.detail}</span></span><StatusBadge status={c.status} /></div>
            ))}
            <h3>Visual Checks</h3>
            {qaQ.data.visual_checks.map((c, i) => (
              <div key={i} className="row-between"><span>{c.name}: <span className="muted">{c.detail}</span></span><StatusBadge status={c.status} /></div>
            ))}
          </div>
        ) : null}
      </ModalDialog>

      <ModalDialog open={Boolean(previewRev)} title={`Render Preview — Rev #${previewRev?.revision_number ?? ""}`} onClose={() => setPreviewRev(null)}>
        {previewRev ? (
          <div className="stack-sm">
            <div className="video-stage">
              <video src={`/api/renders/${previewRev.id}/stream`} controls preload="metadata" />
            </div>
            {previewRev.has_contact_sheet ? (
              <img src={`/api/renders/${previewRev.id}/contact-sheet`} alt="Rendered contact sheet frames" style={{ width: "100%", borderRadius: 6 }} />
            ) : null}
          </div>
        ) : null}
      </ModalDialog>
    </div>
  );
}
