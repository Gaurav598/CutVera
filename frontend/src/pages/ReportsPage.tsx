import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Download } from "lucide-react";
import { apiRequest } from "../api/client";
import type { BusinessReportPayload, ClientRecord } from "../api/types";
import { ErrorBanner, StatusBadge } from "../components/Primitives";
import { formatDate } from "../utils/format";

export function ReportsPage() {
  const [clientId, setClientId] = useState("");
  const [dateFrom, setDateFrom] = useState("");
  const [dateTo, setDateTo] = useState("");

  const clientsQ = useQuery({
    queryKey: ["clients-report"],
    queryFn: () => apiRequest<{ items: ClientRecord[] }>("/api/clients?limit=100"),
  });

  const params = new URLSearchParams();
  if (clientId) params.set("client_id", clientId);
  if (dateFrom) params.set("date_from", dateFrom);
  if (dateTo) params.set("date_to", dateTo);
  const qs = params.toString();

  const reportQ = useQuery({
    queryKey: ["business-report", qs],
    queryFn: () => apiRequest<BusinessReportPayload>(`/api/reports/business${qs ? `?${qs}` : ""}`),
  });

  const r = reportQ.data;

  return (
    <div className="stack-md">
      <div className="page-header">
        <div>
          <h1>Business Reports</h1>
          <p className="page-subtitle">
            Real persisted operational metrics only — no estimated profit, virality, or unrecorded revenue projections.
          </p>
        </div>
        <a className="btn btn-primary" href={`/api/reports/business.csv${qs ? `?${qs}` : ""}`}>
          <Download size={14} aria-hidden="true" /> Export CSV
        </a>
      </div>

      <div className="toolbar">
        <select aria-label="Filter report by client" value={clientId} onChange={(e) => setClientId(e.target.value)}>
          <option value="">All clients</option>
          {(clientsQ.data?.items ?? []).map((c) => <option key={c.id} value={c.id}>{c.display_name}</option>)}
        </select>
        <input type="date" aria-label="From date" value={dateFrom} onChange={(e) => setDateFrom(e.target.value)} />
        <input type="date" aria-label="To date" value={dateTo} onChange={(e) => setDateTo(e.target.value)} />
      </div>

      {reportQ.error ? <ErrorBanner message={(reportQ.error as Error).message} /> : null}

      {!r ? (
        <div className="card muted">Loading operational summary…</div>
      ) : (
        <>
          <section className="kpi-grid">
            <div className="kpi-card"><span className="kpi-label">Active Clients</span><span className="kpi-value">{r.active_clients}</span></div>
            <div className="kpi-card"><span className="kpi-label">Active Projects</span><span className="kpi-value">{r.active_projects}</span></div>
            <div className="kpi-card"><span className="kpi-label">Clips Produced</span><span className="kpi-value">{r.clips_produced}</span></div>
            <div className="kpi-card"><span className="kpi-label">Clips Approved</span><span className="kpi-value">{r.clips_approved}</span></div>
            <div className="kpi-card"><span className="kpi-label">Clips Delivered</span><span className="kpi-value">{r.clips_delivered}</span></div>
            <div className="kpi-card"><span className="kpi-label">Outstanding</span><span className="kpi-value">{r.outstanding_deliverables}</span></div>
            <div className="kpi-card"><span className="kpi-label">Avg Render Time</span><span className="kpi-value">{r.avg_render_turnaround_sec !== null ? `${r.avg_render_turnaround_sec}s` : "—"}</span></div>
            <div className="kpi-card"><span className="kpi-label">Avg Revisions</span><span className="kpi-value">{r.avg_revision_count !== null ? r.avg_revision_count : "—"}</span></div>
          </section>

          {Object.keys(r.fee_totals_by_currency).length > 0 ? (
            <section className="card stack-sm">
              <div className="card-header"><h2>Recorded Fee Totals (Operational Log Only)</h2></div>
              {Object.entries(r.fee_totals_by_currency).map(([cur, totals]) => (
                <div key={cur} className="row-between mono">
                  <strong>{cur}</strong>
                  <span>Quoted: {totals.quoted} · Agreed: {totals.agreed} · Marked Paid: {totals.paid}</span>
                </div>
              ))}
              <div className="muted">{r.disclaimer}</div>
            </section>
          ) : null}

          <div className="table-wrapper" role="region" aria-label="Project operational breakdown" tabIndex={0}>
            <table className="data-table">
              <caption>Project breakdown ({r.projects.length})</caption>
              <thead>
                <tr>
                  <th scope="col">Project</th>
                  <th scope="col">Client</th>
                  <th scope="col">Status</th>
                  <th scope="col">Deadline</th>
                  <th scope="col">Progress</th>
                  <th scope="col">Agreed Fee</th>
                  <th scope="col">Payment</th>
                </tr>
              </thead>
              <tbody>
                {r.projects.length === 0 ? (
                  <tr><td colSpan={7} className="muted">No projects match the selected filters.</td></tr>
                ) : (
                  r.projects.map((p) => (
                    <tr key={p.project_id}>
                      <th scope="row">{p.project_name}</th>
                      <td>{p.client_name}</td>
                      <td><StatusBadge status={p.status} /></td>
                      <td className="mono">{formatDate(p.deadline_at)} {p.overdue ? <span className="badge badge-danger">Overdue</span> : null}</td>
                      <td className="mono">{p.delivered_clips}/{p.requested_clip_count} delivered ({p.outstanding_clips} left)</td>
                      <td className="mono">{p.agreed_fee !== null ? `${p.currency} ${p.agreed_fee}` : "—"}</td>
                      <td><StatusBadge status={p.payment_status} /></td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </>
      )}
    </div>
  );
}
