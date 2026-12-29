import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  BarChart3,
  Download,
  FileJson,
  RefreshCw,
} from "lucide-react";
import { apiRequest } from "../api/client";
import type { ClientRecord, PublishingChannel } from "../api/types";
import { ErrorBanner, StatusBadge } from "../components/Primitives";
import { formatDateTime } from "../utils/format";

type Tab = "overview" | "platforms" | "content" | "reports" | "operations";

interface SnapshotRow {
  id: string;
  provider: string;
  remote_media_id: string | null;
  metric_name: string;
  metric_value: number | null;
  metric_unit: string;
  data_freshness: string;
  availability_status: string;
  retrieved_at: string;
  note: string;
}

interface ReportRecord {
  id: string;
  client_id: string;
  title: string;
  reporting_start: string;
  reporting_end: string;
  platforms: string[];
  summary: {
    client_name?: string;
    published_count?: number;
    pending_count?: number;
    failed_count?: number;
  };
  limitations: string[];
  created_at: string;
}

export function AnalyticsPage() {
  const qc = useQueryClient();
  const [tab, setTab] = useState<Tab>("overview");
  const [clientId, setClientId] = useState("");
  const [repStart, setRepStart] = useState(() => new Date(Date.now() - 30 * 86_400_000).toISOString().slice(0, 10));
  const [repEnd, setRepEnd] = useState(() => new Date().toISOString().slice(0, 10));
  const [repTitle, setRepTitle] = useState("");
  const [errMsg, setErrMsg] = useState<string | null>(null);
  const [okMsg, setOkMsg] = useState<string | null>(null);

  const cq = clientId ? `?client_id=${encodeURIComponent(clientId)}` : "";
  const clientsQ = useQuery({
    queryKey: ["clients-nav"],
    queryFn: () => apiRequest<{ items: ClientRecord[] }>("/api/clients?limit=100"),
  });
  const channelsQ = useQuery({
    queryKey: ["pub-all-channels"],
    queryFn: () => apiRequest<{ items: PublishingChannel[] }>("/api/publishing/channels?provider=all"),
  });
  const ovQ = useQuery({
    queryKey: ["an-overview", clientId],
    queryFn: () => apiRequest<Record<string, unknown>>(`/api/analytics/overview${cq}`),
  });
  const perfQ = useQuery({
    queryKey: ["an-platform", clientId],
    queryFn: () => apiRequest<{ youtube_snapshots: SnapshotRow[]; instagram_snapshots: SnapshotRow[]; note: string }>(`/api/analytics/platform-performance${cq}`),
  });
  const contentQ = useQuery({
    queryKey: ["an-content", clientId],
    queryFn: () => apiRequest<{ sample_count: number; by_platform: Record<string, number>; by_duration_band: Record<string, number>; by_content_type: Record<string, number>; disclaimer: string }>(`/api/analytics/content-performance${cq}`),
  });
  const opsQ = useQuery({
    queryKey: ["an-ops", clientId],
    queryFn: () => apiRequest<{ total_retries: number; container_failures: number; errors_by_code: Array<{ error_code: string; count: number }>; last_successful_sync_at: string | null }>(`/api/analytics/operations${cq}`),
  });
  const reportsQ = useQuery({
    queryKey: ["an-reports", clientId],
    queryFn: () => apiRequest<{ items: ReportRecord[] }>(`/api/analytics/reports${cq}`),
  });

  const syncMut = useMutation({
    mutationFn: ({ provider, id }: { provider: string; id: string }) =>
      apiRequest<{ status: string; metrics_retrieved: number; metrics_unavailable: number }>(
        `/api/analytics/sync/${provider}/${id}`,
        { method: "POST", body: { reporting_start: repStart, reporting_end: repEnd } }
      ),
    onSuccess: (res) => {
      setOkMsg(`Analytics sync finished (${res.status}): ${res.metrics_retrieved} retrieved, ${res.metrics_unavailable} unavailable.`);
      qc.invalidateQueries({ queryKey: ["an-platform"] });
      qc.invalidateQueries({ queryKey: ["an-overview"] });
      qc.invalidateQueries({ queryKey: ["an-ops"] });
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const genRepMut = useMutation({
    mutationFn: () =>
      apiRequest<ReportRecord>("/api/analytics/reports", {
        method: "POST",
        body: {
          client_id: clientId,
          reporting_start: repStart,
          reporting_end: repEnd,
          platforms: ["youtube", "instagram"],
          title: repTitle,
        },
      }),
    onSuccess: (rep) => {
      setRepTitle("");
      setOkMsg(`Generated client report '${rep.title}'.`);
      qc.invalidateQueries({ queryKey: ["an-reports"] });
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const ov = ovQ.data;
  const ytSnaps = perfQ.data?.youtube_snapshots ?? [];
  const igSnaps = perfQ.data?.instagram_snapshots ?? [];
  const allChannels = channelsQ.data?.items ?? [];

  return (
    <div className="stack-md">
      <div className="page-header">
        <div>
          <h1>Analytics &amp; Client Reporting</h1>
          <p className="page-subtitle">
            Official YouTube Data/Analytics &amp; Instagram Insights snapshots. Missing metrics stay null/unavailable — never fabricated as zero.
          </p>
        </div>
        <div className="row-gap">
          <select className="inline-select" style={{ width: 200 }} value={clientId} onChange={(e) => setClientId(e.target.value)} aria-label="Filter by client">
            <option value="">All clients</option>
            {(clientsQ.data?.items ?? []).map((c) => <option key={c.id} value={c.id}>{c.display_name}</option>)}
          </select>
        </div>
      </div>

      {errMsg ? <ErrorBanner message={errMsg} onRetry={() => setErrMsg(null)} /> : null}
      {okMsg ? <div className="banner banner-ok" role="status">{okMsg}</div> : null}

      <div className="row-gap" role="tablist" aria-label="Analytics sections" style={{ flexWrap: "wrap" }}>
        {([
          ["overview", "Business Overview"],
          ["platforms", "Platform Performance"],
          ["content", "Content Performance"],
          ["reports", "Client Reports"],
          ["operations", "Operational Analytics"],
        ] as Array<[Tab, string]>).map(([id, label]) => (
          <button key={id} type="button" role="tab" aria-selected={tab === id} className={`btn btn-sm ${tab === id ? "btn-primary" : ""}`} onClick={() => setTab(id)}>
            {label}
          </button>
        ))}
      </div>

      {tab === "overview" ? (
        <div className="stack-md">
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(150px, 1fr))", gap: 12 }}>
            {[
              ["Approved Clips", ov?.approved_clips ?? 0],
              ["Published Assets", ov?.published_assets ?? 0],
              ["Success Rate", ov?.publication_success_rate_pct != null ? `${ov.publication_success_rate_pct}%` : "N/A"],
              ["Pending Content", ov?.pending_content ?? 0],
              ["Failed Operations", ov?.failed_operations ?? 0],
            ].map(([label, val]) => (
              <div key={String(label)} className="card" style={{ padding: 14 }}>
                <div className="muted" style={{ fontSize: 12 }}>{String(label)}</div>
                <div style={{ fontSize: 24, fontWeight: 700, marginTop: 4 }}>{String(val)}</div>
              </div>
            ))}
          </div>
          <p className="muted" style={{ fontSize: 12 }}>
            Last analytics sync: {ov?.last_analytics_sync_at ? formatDateTime(String(ov.last_analytics_sync_at)) : "Never"} · {String(ov?.freshness_note ?? "")}
          </p>
        </div>
      ) : null}

      {tab === "platforms" ? (
        <div className="stack-md">
          <section className="card stack-sm">
            <div className="card-header"><h2>Manual Official API Sync</h2></div>
            {allChannels.length === 0 ? (
              <p className="muted">Connect a YouTube channel or Instagram account first to pull official analytics snapshots.</p>
            ) : (
              <div className="row-gap" style={{ flexWrap: "wrap" }}>
                {allChannels.map((ch) => (
                  <button key={ch.id} type="button" className="btn btn-sm" disabled={syncMut.isPending} onClick={() => syncMut.mutate({ provider: ch.provider, id: ch.id })}>
                    <RefreshCw size={13} aria-hidden="true" /> Sync [{ch.provider.toUpperCase()}] {ch.local_alias}
                  </button>
                ))}
              </div>
            )}
            <p className="muted" style={{ fontSize: 12, margin: 0 }}>{perfQ.data?.note}</p>
          </section>

          <section className="card stack-sm">
            <div className="card-header"><h2>YouTube Snapshots ({ytSnaps.length})</h2><span className="badge badge-neutral">48–72h Analytics API latency</span></div>
            {ytSnaps.length === 0 ? <p className="muted">No YouTube snapshots retrieved yet.</p> : (
              <div className="table-wrapper">
                <table className="data-table">
                  <thead><tr><th scope="col">Video</th><th scope="col">Metric</th><th scope="col">Value</th><th scope="col">Freshness</th><th scope="col">Status</th><th scope="col">Retrieved</th></tr></thead>
                  <tbody>
                    {ytSnaps.slice(0, 40).map((s) => (
                      <tr key={s.id}>
                        <td className="mono">{s.remote_media_id || "—"}</td>
                        <td className="mono">{s.metric_name}</td>
                        <td>{s.metric_value !== null ? `${s.metric_value} ${s.metric_unit}` : "Unavailable"}</td>
                        <td><StatusBadge status={s.data_freshness} /></td>
                        <td><StatusBadge status={s.availability_status} /></td>
                        <td>{formatDateTime(s.retrieved_at)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>

          <section className="card stack-sm">
            <div className="card-header"><h2>Instagram Reels Insights ({igSnaps.length})</h2><span className="badge badge-neutral">Graph v22.0+ (uses views)</span></div>
            {igSnaps.length === 0 ? <p className="muted">No Instagram Insights snapshots retrieved yet.</p> : (
              <div className="table-wrapper">
                <table className="data-table">
                  <thead><tr><th scope="col">Reel</th><th scope="col">Metric</th><th scope="col">Value</th><th scope="col">Freshness</th><th scope="col">Status</th><th scope="col">Retrieved</th></tr></thead>
                  <tbody>
                    {igSnaps.slice(0, 40).map((s) => (
                      <tr key={s.id}>
                        <td className="mono">{s.remote_media_id || "—"}</td>
                        <td className="mono">{s.metric_name}</td>
                        <td>{s.metric_value !== null ? `${s.metric_value} ${s.metric_unit}` : "Unavailable"}</td>
                        <td><StatusBadge status={s.data_freshness} /></td>
                        <td><StatusBadge status={s.availability_status} /></td>
                        <td>{formatDateTime(s.retrieved_at)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        </div>
      ) : null}

      {tab === "content" ? (
        <section className="card stack-sm">
          <div className="card-header"><h2>Descriptive Content Breakdown (n={contentQ.data?.sample_count ?? 0})</h2><BarChart3 size={16} aria-hidden="true" /></div>
          <p className="muted" style={{ fontSize: 12, margin: 0 }}>{contentQ.data?.disclaimer}</p>
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(220px, 1fr))", gap: 12 }}>
            <div><h3>By Platform</h3><pre className="mono" style={{ fontSize: 12 }}>{JSON.stringify(contentQ.data?.by_platform ?? {}, null, 2)}</pre></div>
            <div><h3>By Duration Band</h3><pre className="mono" style={{ fontSize: 12 }}>{JSON.stringify(contentQ.data?.by_duration_band ?? {}, null, 2)}</pre></div>
            <div><h3>By Content Type</h3><pre className="mono" style={{ fontSize: 12 }}>{JSON.stringify(contentQ.data?.by_content_type ?? {}, null, 2)}</pre></div>
          </div>
        </section>
      ) : null}

      {tab === "reports" ? (
        <div className="stack-md">
          <section className="card stack-sm">
            <div className="card-header"><h2>Generate Client-Isolated Report</h2></div>
            <div className="row-gap" style={{ flexWrap: "wrap" }}>
              <input className="inline-input" type="date" value={repStart} onChange={(e) => setRepStart(e.target.value)} aria-label="Report start date" />
              <input className="inline-input" type="date" value={repEnd} onChange={(e) => setRepEnd(e.target.value)} aria-label="Report end date" />
              <input className="inline-input" style={{ flex: 1, minWidth: 200 }} placeholder="Report title (optional)" value={repTitle} onChange={(e) => setRepTitle(e.target.value)} />
              <button type="button" className="btn btn-primary btn-sm" disabled={!clientId || genRepMut.isPending} onClick={() => genRepMut.mutate()}>
                Generate Report
              </button>
            </div>
            {!clientId ? <div className="muted" style={{ fontSize: 12 }}>Select a specific client in the top filter to enforce isolated client reporting.</div> : null}
          </section>

          <section className="card stack-sm">
            <div className="card-header"><h2>Saved Client Reports</h2></div>
            {(reportsQ.data?.items ?? []).length === 0 ? <p className="muted">No client reports generated yet.</p> : (
              <div className="table-wrapper">
                <table className="data-table">
                  <thead><tr><th scope="col">Title</th><th scope="col">Period</th><th scope="col">Published</th><th scope="col">Failed</th><th scope="col">Exports</th></tr></thead>
                  <tbody>
                    {(reportsQ.data?.items ?? []).map((r) => (
                      <tr key={r.id}>
                        <td><strong>{r.title}</strong></td>
                        <td className="mono">{r.reporting_start} → {r.reporting_end}</td>
                        <td>{r.summary.published_count ?? 0}</td>
                        <td>{r.summary.failed_count ?? 0}</td>
                        <td>
                          <div className="row-gap">
                            <a className="btn btn-sm" href={`/api/analytics/reports/${r.id}/export.csv?client_id=${encodeURIComponent(r.client_id)}`}>
                              <Download size={12} aria-hidden="true" /> CSV
                            </a>
                            <a className="btn btn-sm" href={`/api/analytics/reports/${r.id}/export.json?client_id=${encodeURIComponent(r.client_id)}`}>
                              <FileJson size={12} aria-hidden="true" /> JSON
                            </a>
                          </div>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        </div>
      ) : null}

      {tab === "operations" ? (
        <section className="card stack-sm">
          <div className="card-header"><h2>Operational Analytics</h2></div>
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(180px, 1fr))", gap: 12 }}>
            <div><div className="muted" style={{ fontSize: 12 }}>Total Retries</div><strong>{opsQ.data?.total_retries ?? 0}</strong></div>
            <div><div className="muted" style={{ fontSize: 12 }}>IG Container Failures</div><strong>{opsQ.data?.container_failures ?? 0}</strong></div>
            <div><div className="muted" style={{ fontSize: 12 }}>Last Successful Sync</div><strong>{opsQ.data?.last_successful_sync_at ? formatDateTime(opsQ.data.last_successful_sync_at) : "Never"}</strong></div>
          </div>
          {(opsQ.data?.errors_by_code ?? []).length > 0 ? (
            <div className="table-wrapper">
              <table className="data-table">
                <thead><tr><th scope="col">Error Code</th><th scope="col">Count</th></tr></thead>
                <tbody>
                  {opsQ.data!.errors_by_code.map((e) => (
                    <tr key={e.error_code}><td className="mono">{e.error_code}</td><td>{e.count}</td></tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : <p className="muted">Zero publishing error codes recorded.</p>}
        </section>
      ) : null}
    </div>
  );
}
