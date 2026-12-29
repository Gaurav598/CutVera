import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import {
  AlertTriangle,
  ArrowRight,
  Film,
  FolderKanban,
  PackageCheck,
  Sparkles,
  Upload,
  Users,
} from "lucide-react";
import { apiRequest } from "../api/client";
import type { OverviewPayload } from "../api/types";
import { EmptyState, ErrorBanner, StatusBadge } from "../components/Primitives";
import { formatDate, formatDateTime, labelize } from "../utils/format";

export function OverviewPage() {
  const { data, isLoading, error, refetch } = useQuery({
    queryKey: ["overview"],
    queryFn: () => apiRequest<OverviewPayload>("/api/overview"),
    refetchInterval: 15_000,
  });

  if (error) {
    return <ErrorBanner message={(error as Error).message} onRetry={() => refetch()} />;
  }

  const c = data?.counts;
  const isFresh =
    c &&
    c.active_clients === 0 &&
    c.active_projects === 0 &&
    c.media_assets === 0 &&
    c.completed_deliveries === 0;

  return (
    <div className="stack-md">
      <section className="hero-banner" aria-label="Studio welcome">
        <div>
          <span className="hero-eyebrow">
            <span className="live-dot" aria-hidden="true" />
            Local GPU Studio · Ready
          </span>
          <h1>CutVera Studio</h1>
          <p>
            Turn long streams, gameplay, and podcasts into polished vertical deliverables right on your own RTX machine — zero subscriptions, live data straight from SQLite.
          </p>
        </div>
        <div className="btn-group">
          <Link to="/media" className="btn btn-primary">
            <Upload size={14} aria-hidden="true" /> Upload Video
          </Link>
          <Link to="/review" className="btn">
            <Sparkles size={14} aria-hidden="true" /> Review Clips
          </Link>
          <Link to="/clients" className="btn">
            <Users size={14} aria-hidden="true" /> Add Client
          </Link>
        </div>
      </section>

      {isLoading || !c ? (
        <div className="card muted" role="status">Loading workspace status…</div>
      ) : (
        <>
          <section className="pipeline-strip stagger-grid" aria-label="Studio workflow stages">
            <Link to="/media" className="pipeline-step">
              <div>
                <div className="pipeline-step-idx">01</div>
                <div className="pipeline-step-label">Media</div>
              </div>
              <span className="pipeline-step-count">{c.media_assets}</span>
            </Link>
            <Link to="/review" className="pipeline-step">
              <div>
                <div className="pipeline-step-idx">02</div>
                <div className="pipeline-step-label">Review</div>
              </div>
              <span className="pipeline-step-count">{c.candidates_awaiting_review}</span>
            </Link>
            <Link to="/editor" className="pipeline-step">
              <div>
                <div className="pipeline-step-idx">03</div>
                <div className="pipeline-step-label">Editing</div>
              </div>
              <span className="pipeline-step-count">{c.clips_editing}</span>
            </Link>
            <Link to="/renders" className="pipeline-step">
              <div>
                <div className="pipeline-step-idx">04</div>
                <div className="pipeline-step-label">Rendering</div>
              </div>
              <span className="pipeline-step-count">{c.renders_in_progress}</span>
            </Link>
            <Link to="/deliveries" className="pipeline-step">
              <div>
                <div className="pipeline-step-idx">05</div>
                <div className="pipeline-step-label">Delivered</div>
              </div>
              <span className="pipeline-step-count">{c.completed_deliveries}</span>
            </Link>
          </section>

          <section className="hero-kpi-grid stagger-grid" aria-label="Headline studio metrics">
            <div className="kpi-card">
              <div className="kpi-top">
                <span className="kpi-label">Active Clients</span>
                <span className="kpi-icon-box" aria-hidden="true"><Users size={15} /></span>
              </div>
              <span className="kpi-value">{c.active_clients}</span>
            </div>
            <div className="kpi-card">
              <div className="kpi-top">
                <span className="kpi-label">Media Assets</span>
                <span className="kpi-icon-box" aria-hidden="true"><Film size={15} /></span>
              </div>
              <span className="kpi-value">{c.media_assets}</span>
            </div>
            <div className="kpi-card">
              <div className="kpi-top">
                <span className="kpi-label">Awaiting Review</span>
                <span className="kpi-icon-box" aria-hidden="true"><Sparkles size={15} /></span>
              </div>
              <span className="kpi-value">{c.candidates_awaiting_review}</span>
            </div>
            <div className="kpi-card">
              <div className="kpi-top">
                <span className="kpi-label">Deliveries Made</span>
                <span className="kpi-icon-box" aria-hidden="true"><PackageCheck size={15} /></span>
              </div>
              <span className="kpi-value">{c.completed_deliveries}</span>
            </div>
          </section>

          <div className="secondary-metrics-bar" aria-label="Additional workflow counts">
            <span className="secondary-metric">Active Projects <strong>{c.active_projects}</strong></span>
            <span className="secondary-metric">Clips Editing <strong>{c.clips_editing}</strong></span>
            <span className="secondary-metric">Renders Running <strong>{c.renders_in_progress}</strong></span>
            <span className="secondary-metric">Awaiting Approval <strong>{c.clips_awaiting_approval}</strong></span>
            <span className="secondary-metric">Ready to Deliver <strong>{c.approved_awaiting_delivery}</strong></span>
            <span className="secondary-metric">
              Failed / Interrupted{" "}
              <strong style={{ color: c.failed_jobs > 0 ? "var(--danger)" : undefined }}>{c.failed_jobs}</strong>
            </span>
          </div>

          {c.failed_jobs > 0 ? (
            <div className="banner banner-danger" role="alert">
              <AlertTriangle size={16} aria-hidden="true" />
              <div>
                <strong>{c.failed_jobs} job(s) require attention.</strong> Inspect or retry safely in{" "}
                <Link to="/renders">Render Queue</Link>.
              </div>
            </div>
          ) : null}

          {isFresh ? (
            <div className="card">
              <EmptyState
                icon={<Users size={36} />}
                title="Your local studio workspace is clean and ready"
                description="Start simple: create a client, drop in a recorded video, review the detected moments, polish in the Editor, and export."
                action={
                  <div className="btn-group" style={{ justifyContent: "center" }}>
                    <Link to="/clients" className="btn btn-primary"><Users size={14} /> Create Client</Link>
                    <Link to="/projects" className="btn"><FolderKanban size={14} /> Projects</Link>
                    <Link to="/media" className="btn"><Film size={14} /> Upload Video</Link>
                    <Link to="/brands" className="btn"><Sparkles size={14} /> Brand Kits</Link>
                  </div>
                }
              />
            </div>
          ) : (
            <div className="grid-2 stagger-grid">
              <section className="card">
                <div className="card-header">
                  <h2>Upcoming Deadlines ({data.due_within_7_days} due in 7d)</h2>
                  <Link to="/projects" className="muted" style={{ display: "inline-flex", alignItems: "center", gap: 4 }}>
                    View all <ArrowRight size={12} aria-hidden="true" />
                  </Link>
                </div>
                {data.upcoming_deadlines.length === 0 ? (
                  <p className="muted">No upcoming project deadlines recorded.</p>
                ) : (
                  <div className="stack-sm">
                    {data.upcoming_deadlines.map((p) => (
                      <div key={p.id} className="row-between" style={{ padding: "8px 0", borderBottom: "1px solid var(--border-subtle)" }}>
                        <div>
                          <Link to={`/projects/${p.id}`}><strong>{p.name}</strong></Link>
                          <div className="muted">{p.client_name} · {p.approved_count}/{p.requested_clip_count} approved</div>
                        </div>
                        <div className="row-gap">
                          <span className="mono muted">{formatDate(p.deadline_at)}</span>
                          <StatusBadge status={p.status} />
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </section>

              <section className="card">
                <div className="card-header">
                  <h2>Processing Queue &amp; Attention</h2>
                  <Link to="/renders" className="muted" style={{ display: "inline-flex", alignItems: "center", gap: 4 }}>
                    Open queue <ArrowRight size={12} aria-hidden="true" />
                  </Link>
                </div>
                {data.active_and_failed_jobs.length === 0 ? (
                  <p className="muted">Queue is idle — zero failed or running jobs.</p>
                ) : (
                  <div className="stack-sm">
                    {data.active_and_failed_jobs.map((j) => (
                      <div key={j.id} className="row-between" style={{ padding: "8px 0", borderBottom: "1px solid var(--border-subtle)" }}>
                        <div>
                          <strong className="mono">{j.job_type}</strong>
                          <div className="muted">{j.error_message || `${Math.round(j.progress)}%`}</div>
                        </div>
                        <StatusBadge status={j.status} />
                      </div>
                    ))}
                  </div>
                )}
              </section>

              <section className="card">
                <div className="card-header">
                  <h2>Recent Deliveries</h2>
                  <Link to="/deliveries" className="muted" style={{ display: "inline-flex", alignItems: "center", gap: 4 }}>
                    Deliveries <ArrowRight size={12} aria-hidden="true" />
                  </Link>
                </div>
                {data.recent_deliveries.length === 0 ? (
                  <p className="muted">No delivery packages created yet.</p>
                ) : (
                  <div className="stack-sm">
                    {data.recent_deliveries.map((d) => (
                      <div key={d.id} className="row-between" style={{ padding: "8px 0", borderBottom: "1px solid var(--border-subtle)" }}>
                        <div>
                          <strong>{d.label}</strong>
                          <div className="muted">{d.client_name} · {d.project_name} ({d.item_count} clips)</div>
                        </div>
                        <StatusBadge status={d.status} />
                      </div>
                    ))}
                  </div>
                )}
              </section>

              <section className="card">
                <div className="card-header">
                  <h2>Recent Activity</h2>
                </div>
                {data.recent_activity.length === 0 ? (
                  <p className="muted">No recorded workflow events yet.</p>
                ) : (
                  <div className="stack-sm">
                    {data.recent_activity.slice(0, 8).map((ev) => (
                      <div key={ev.id} className="row-between" style={{ padding: "6px 0", borderBottom: "1px solid var(--border-subtle)" }}>
                        <div>
                          <strong>{labelize(ev.event_type)}</strong>
                          <div className="muted">{ev.notes || `${ev.entity_type} → ${ev.next_status}`}</div>
                        </div>
                        <span className="muted mono">{formatDateTime(ev.created_at)}</span>
                      </div>
                    ))}
                  </div>
                )}
              </section>
            </div>
          )}
        </>
      )}
    </div>
  );
}
