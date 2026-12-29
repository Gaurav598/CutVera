import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  Calendar,
  CheckCircle2,
  ExternalLink,
  Layers,
  Plus,
  RefreshCw,
  RotateCcw,
  Trash2,
  XCircle,
} from "lucide-react";
import { apiRequest } from "../api/client";
import type {
  ClipWorkItemSummary,
  MediaAsset,
  ProjectRecord,
  PublishingChannel,
} from "../api/types";
import { EmptyState, ErrorBanner, StatusBadge } from "./Primitives";
import { formatBytes } from "../utils/format";

type SubView = "campaigns" | "calendar" | "capabilities";
type CalMode = "month" | "week" | "day" | "list";

interface CampaignDest {
  id: string;
  provider: string;
  account_id: string;
  account_name: string;
  account_handle: string;
  scheduling_mode: string;
  scheduled_publish_at: string | null;
  local_timezone: string;
  status: string;
  external_video_url: string | null;
  retry_count: number;
  error_summary: string | null;
}

interface CampaignRecord {
  id: string;
  title: string;
  client_name: string;
  project_name: string;
  media_filename: string;
  status: string;
  success_count: number;
  failed_count: number;
  next_scheduled_at: string | null;
  latest_publication_url: string | null;
  destinations: CampaignDest[];
}

interface CalendarEntry {
  job_id: string;
  campaign_id: string | null;
  title: string;
  provider: string;
  account_name: string;
  client_name: string;
  project_name: string;
  status: string;
  scheduling_mode: string;
  timestamp_utc: string;
  timestamp_local: string;
  timezone: string;
  external_video_url: string | null;
}

interface CalendarPayload {
  timezone: string;
  items: CalendarEntry[];
  conflicts: Array<{ account_name: string; message: string; job_ids: string[] }>;
}

const TIMEZONES = ["UTC", "Asia/Kolkata", "America/New_York", "America/Los_Angeles", "Europe/London", "Europe/Berlin"];

export function OperationsCalendarPanel() {
  const qc = useQueryClient();
  const [sub, setSub] = useState<SubView>("campaigns");
  const [calMode, setCalMode] = useState<CalMode>("list");
  const [tz, setTz] = useState(() => {
    try {
      const local = Intl.DateTimeFormat().resolvedOptions().timeZone;
      return TIMEZONES.includes(local) ? local : "UTC";
    } catch {
      return "UTC";
    }
  });
  const [errMsg, setErrMsg] = useState<string | null>(null);
  const [okMsg, setOkMsg] = useState<string | null>(null);

  // Campaign composer state
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const [hashtagsText, setHashtagsText] = useState("");
  const [projectId, setProjectId] = useState("");
  const [mediaAssetId, setMediaAssetId] = useState("");
  const [workItemId, setWorkItemId] = useState("");
  const [allowLongForm, setAllowLongForm] = useState(false);
  const [draftDests, setDraftDests] = useState<
    Array<{ provider: "youtube" | "instagram"; account_id: string; scheduled_local: string; privacy_status: "private" | "unlisted" | "public" }>
  >([]);
  const [pickAcct, setPickAcct] = useState("");
  const [pickSched, setPickSched] = useState("");

  const ovQ = useQuery({
    queryKey: ["pub-ops-overview"],
    queryFn: () => apiRequest<Record<string, number>>("/api/publishing/operations/overview"),
    refetchInterval: 10_000,
  });
  const campQ = useQuery({
    queryKey: ["pub-campaigns"],
    queryFn: () => apiRequest<{ items: CampaignRecord[] }>("/api/publishing/campaigns"),
    refetchInterval: 6_000,
  });
  const calQ = useQuery({
    queryKey: ["pub-calendar", tz],
    queryFn: () => apiRequest<CalendarPayload>(`/api/publishing/calendar?timezone=${encodeURIComponent(tz)}`),
  });
  const capQ = useQuery({
    queryKey: ["pub-capabilities"],
    queryFn: () => apiRequest<{ providers: Record<string, Record<string, unknown>> }>("/api/publishing/capabilities"),
  });
  const mdOvQ = useQuery({
    queryKey: ["pub-md-overview"],
    queryFn: () => apiRequest<{ provider: Record<string, unknown>; operations: Record<string, number | string | null> }>("/api/publishing/media-delivery/overview"),
  });
  const allChannelsQ = useQuery({
    queryKey: ["pub-all-channels"],
    queryFn: () => apiRequest<{ items: PublishingChannel[] }>("/api/publishing/channels?provider=all"),
  });
  const projectsQ = useQuery({
    queryKey: ["projects-nav"],
    queryFn: () => apiRequest<{ items: ProjectRecord[] }>("/api/projects?limit=100"),
  });
  const mediaQ = useQuery({
    queryKey: ["media-list-ops"],
    queryFn: () => apiRequest<{ items: MediaAsset[] }>("/api/media?limit=100"),
  });
  const workItemsQ = useQuery({
    queryKey: ["wi-ops", projectId],
    queryFn: () => apiRequest<{ items: ClipWorkItemSummary[] }>(projectId ? `/api/clip-work-items?project_id=${projectId}&limit=100` : "/api/clip-work-items?limit=100"),
  });

  const refreshAll = () => {
    qc.invalidateQueries({ queryKey: ["pub-ops-overview"] });
    qc.invalidateQueries({ queryKey: ["pub-campaigns"] });
    qc.invalidateQueries({ queryKey: ["pub-calendar"] });
    qc.invalidateQueries({ queryKey: ["pub-md-overview"] });
  };

  const createCampMut = useMutation({
    mutationFn: () => {
      const proj = (projectsQ.data?.items ?? []).find((p) => p.id === projectId);
      return apiRequest<CampaignRecord>("/api/publishing/campaigns", {
        method: "POST",
        body: {
          client_id: proj?.client_id ?? null,
          project_id: projectId || null,
          media_asset_id: mediaAssetId,
          work_item_id: workItemId || null,
          title,
          shared_description: description,
          shared_hashtags: hashtagsText.split(/[\s,]+/).filter(Boolean),
          destinations: draftDests.map((d) => ({
            provider: d.provider,
            account_id: d.account_id,
            scheduled_publish_at: d.scheduled_local || null,
            local_timezone: tz,
            privacy_status: d.provider === "youtube" ? d.privacy_status : "public",
            allow_long_form: allowLongForm,
          })),
        },
      });
    },
    onSuccess: (res) => {
      setTitle("");
      setDescription("");
      setHashtagsText("");
      setDraftDests([]);
      setErrMsg(null);
      setOkMsg(`Campaign '${res.title}' created (${res.status}) across ${res.destinations.length} destination(s).`);
      refreshAll();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const destActionMut = useMutation({
    mutationFn: ({ campId, destId, action }: { campId: string; destId: string; action: "cancel" | "retry" }) =>
      apiRequest(`/api/publishing/campaigns/${campId}/destinations/${destId}/${action}`, { method: "POST" }),
    onSuccess: refreshAll,
    onError: (err) => setErrMsg((err as Error).message),
  });

  const ov = ovQ.data;
  const campaigns = campQ.data?.items ?? [];
  const calItems = useMemo(() => calQ.data?.items ?? [], [calQ.data]);
  const conflicts = calQ.data?.conflicts ?? [];
  const channels = allChannelsQ.data?.items ?? [];
  const approvedWIs = (workItemsQ.data?.items ?? []).filter((w) => ["approved", "delivery_ready", "delivered"].includes(w.status));

  const addDraftDest = () => {
    const ch = channels.find((c) => c.id === pickAcct);
    if (!ch) return;
    setDraftDests((prev) => [
      ...prev,
      {
        provider: ch.provider === "instagram" ? "instagram" : "youtube",
        account_id: ch.id,
        scheduled_local: pickSched,
        privacy_status: "private",
      },
    ]);
    setPickAcct("");
    setPickSched("");
  };

  const groupedByDay = useMemo(() => {
    const map: Record<string, CalendarEntry[]> = {};
    for (const item of calItems) {
      const dayKey = (item.timestamp_local || item.timestamp_utc).slice(0, 10);
      if (!map[dayKey]) map[dayKey] = [];
      map[dayKey].push(item);
    }
    return Object.entries(map).sort(([a], [b]) => a.localeCompare(b));
  }, [calItems]);

  return (
    <div className="stack-md">
      {errMsg ? <ErrorBanner message={errMsg} onRetry={() => setErrMsg(null)} /> : null}
      {okMsg ? (
        <div className="banner banner-ok" role="status">
          <CheckCircle2 size={16} aria-hidden="true" />
          <span style={{ flex: 1 }}>{okMsg}</span>
        </div>
      ) : null}

      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(135px, 1fr))", gap: 10 }}>
        {[
          ["Total Jobs", ov?.total_jobs ?? 0],
          ["Campaigns", ov?.total_campaigns ?? 0],
          ["Partial Published", ov?.partially_published_campaigns ?? 0],
          ["Scheduled", ov?.scheduled ?? 0],
          ["Uploading", ov?.uploading ?? 0],
          ["Processing", ov?.processing ?? 0],
          ["Published", ov?.published ?? 0],
          ["Failed / Attn", (ov?.failed ?? 0) + (ov?.needs_attention ?? 0)],
        ].map(([label, val]) => (
          <div key={String(label)} className="card" style={{ padding: 12 }}>
            <div className="muted" style={{ fontSize: 11 }}>{label}</div>
            <div style={{ fontSize: 22, fontWeight: 700, marginTop: 2 }}>{val}</div>
          </div>
        ))}
      </div>

      <div className="row-between" style={{ flexWrap: "wrap", gap: 8 }}>
        <div className="row-gap" role="tablist" aria-label="Operations views">
          <button type="button" role="tab" aria-selected={sub === "campaigns"} className={`btn btn-sm ${sub === "campaigns" ? "btn-primary" : ""}`} onClick={() => setSub("campaigns")}>
            <Layers size={14} aria-hidden="true" /> Campaigns ({campaigns.length})
          </button>
          <button type="button" role="tab" aria-selected={sub === "calendar"} className={`btn btn-sm ${sub === "calendar" ? "btn-primary" : ""}`} onClick={() => setSub("calendar")}>
            <Calendar size={14} aria-hidden="true" /> Content Calendar ({calItems.length})
          </button>
          <button type="button" role="tab" aria-selected={sub === "capabilities"} className={`btn btn-sm ${sub === "capabilities" ? "btn-primary" : ""}`} onClick={() => setSub("capabilities")}>
            Capabilities &amp; Delivery Ops
          </button>
        </div>
        <div className="row-gap">
          <select className="inline-select" style={{ width: 170 }} value={tz} onChange={(e) => setTz(e.target.value)} aria-label="Display timezone">
            {TIMEZONES.map((z) => <option key={z} value={z}>{z}</option>)}
          </select>
          <button type="button" className="btn btn-sm" onClick={refreshAll}>
            <RefreshCw size={14} aria-hidden="true" /> Refresh
          </button>
        </div>
      </div>

      {sub === "campaigns" ? (
        <div className="stack-md">
          <section className="card stack-sm">
            <div className="card-header">
              <h2>Create Cross-Platform Campaign</h2>
              <span className="badge badge-neutral">Independent Per-Destination State &amp; Retries</span>
            </div>
            <div className="row-gap" style={{ flexWrap: "wrap" }}>
              <input className="inline-input" style={{ flex: 2, minWidth: 220 }} placeholder="Campaign title (e.g. Podcast Highlight - Ep 01)" value={title} onChange={(e) => setTitle(e.target.value)} />
              <select className="inline-select" style={{ flex: 1, minWidth: 180 }} value={projectId} onChange={(e) => setProjectId(e.target.value)} aria-label="Campaign project">
                <option value="">Project (optional)</option>
                {(projectsQ.data?.items ?? []).map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
              </select>
              <select className="inline-select" style={{ flex: 1, minWidth: 180 }} value={mediaAssetId} onChange={(e) => setMediaAssetId(e.target.value)} aria-label="Campaign media asset">
                <option value="">Media asset…</option>
                {(mediaQ.data?.items ?? []).map((m) => <option key={m.id} value={m.id}>{m.original_filename}</option>)}
              </select>
            </div>
            <div className="row-gap" style={{ flexWrap: "wrap" }}>
              <select className="inline-select" style={{ flex: 1, minWidth: 220 }} value={workItemId} onChange={(e) => { setWorkItemId(e.target.value); const wi = approvedWIs.find((w) => w.id === e.target.value); if (wi) setMediaAssetId(wi.media_asset_id); }} aria-label="Approved work item">
                <option value="">Approved clip work item (recommended)</option>
                {approvedWIs.map((w) => <option key={w.id} value={w.id}>{w.title}</option>)}
              </select>
              <input className="inline-input" style={{ flex: 1, minWidth: 200 }} placeholder="Shared hashtags (space/comma)" value={hashtagsText} onChange={(e) => setHashtagsText(e.target.value)} />
              <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 12 }}>
                <input type="checkbox" checked={allowLongForm} onChange={(e) => setAllowLongForm(e.target.checked)} /> Direct asset auth
              </label>
            </div>
            <textarea rows={2} placeholder="Shared description / caption (overridable per platform later)" value={description} onChange={(e) => setDescription(e.target.value)} />
            <div className="row-gap" style={{ flexWrap: "wrap" }}>
              <select className="inline-select" style={{ minWidth: 220 }} value={pickAcct} onChange={(e) => setPickAcct(e.target.value)} aria-label="Destination account">
                <option value="">Add destination account…</option>
                {channels.map((c) => <option key={c.id} value={c.id}>[{c.provider.toUpperCase()}] {c.local_alias}</option>)}
              </select>
              <input className="inline-input" type="datetime-local" value={pickSched} onChange={(e) => setPickSched(e.target.value)} aria-label="Destination schedule time" />
              <button type="button" className="btn btn-sm" disabled={!pickAcct} onClick={addDraftDest}>
                <Plus size={13} aria-hidden="true" /> Add Destination
              </button>
              <button type="button" className="btn btn-primary btn-sm" disabled={!title.trim() || !mediaAssetId || draftDests.length === 0 || createCampMut.isPending} onClick={() => createCampMut.mutate()}>
                Create Campaign ({draftDests.length})
              </button>
            </div>
            {draftDests.length > 0 ? (
              <div className="row-gap" style={{ flexWrap: "wrap" }}>
                {draftDests.map((d, i) => {
                  const ch = channels.find((c) => c.id === d.account_id);
                  return (
                    <span key={`${d.account_id}-${i}`} className="badge badge-info" style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                      {d.provider.toUpperCase()}: {ch?.local_alias || d.account_id.slice(0, 6)} {d.scheduled_local ? `@ ${d.scheduled_local} (${tz})` : "(immediate)"}
                      <button type="button" className="btn-ghost" style={{ padding: 0, border: 0 }} onClick={() => setDraftDests((prev) => prev.filter((_, idx) => idx !== i))} aria-label="Remove destination">
                        <Trash2 size={11} aria-hidden="true" />
                      </button>
                    </span>
                  );
                })}
              </div>
            ) : null}
          </section>

          {campaigns.length === 0 ? (
            <EmptyState
              icon={<Layers size={30} />}
              title="No campaigns yet"
              description="Group one approved clip across YouTube channels and Instagram accounts with independent metadata, schedules, and failure-isolated retries."
            />
          ) : (
            <div className="stack-sm">
              {campaigns.map((camp) => (
                <div key={camp.id} className="card stack-sm" style={{ padding: 14 }}>
                  <div className="row-between" style={{ flexWrap: "wrap", gap: 8 }}>
                    <div>
                      <strong>{camp.title}</strong>
                      <div className="muted" style={{ fontSize: 12 }}>
                        {camp.client_name || "Studio"} · {camp.project_name || "No project"} · {camp.success_count} succeeded / {camp.failed_count} failed
                      </div>
                    </div>
                    <div className="row-gap">
                      <StatusBadge status={camp.status} />
                      {camp.latest_publication_url ? (
                        <a href={camp.latest_publication_url} target="_blank" rel="noopener noreferrer" className="btn btn-sm">
                          Latest <ExternalLink size={12} aria-hidden="true" />
                        </a>
                      ) : null}
                    </div>
                  </div>
                  <div className="stack-sm">
                    {camp.destinations.map((d) => (
                      <div key={d.id} className="row-between" style={{ fontSize: 12, padding: "6px 8px", border: "1px solid var(--border-subtle)", borderRadius: 6, flexWrap: "wrap", gap: 6 }}>
                        <span>
                          <strong>[{d.provider.toUpperCase()}]</strong> {d.account_name} · mode: <span className="mono">{d.scheduling_mode}</span>
                          {d.scheduled_publish_at ? ` · ${d.scheduled_publish_at}` : ""}
                        </span>
                        <div className="row-gap">
                          <StatusBadge status={d.status} />
                          {["failed", "expired", "needs_attention"].includes(d.status) ? (
                            <button type="button" className="btn btn-sm" onClick={() => destActionMut.mutate({ campId: camp.id, destId: d.id, action: "retry" })}>
                              <RotateCcw size={12} aria-hidden="true" /> Retry
                            </button>
                          ) : null}
                          {!["published", "cancelled"].includes(d.status) ? (
                            <button type="button" className="btn btn-sm" onClick={() => destActionMut.mutate({ campId: camp.id, destId: d.id, action: "cancel" })}>
                              <XCircle size={12} aria-hidden="true" /> Cancel
                            </button>
                          ) : null}
                        </div>
                        {d.error_summary ? <div style={{ width: "100%", color: "#f87171" }}>{d.error_summary}</div> : null}
                      </div>
                    ))}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      ) : null}

      {sub === "calendar" ? (
        <div className="stack-md">
          {conflicts.length > 0 ? (
            <div className="banner banner-warn" role="status">
              <AlertTriangle size={16} aria-hidden="true" />
              <div>
                <strong>{conflicts.length} scheduling conflict warning(s):</strong> {conflicts.map((c) => c.message).join(" | ")}
              </div>
            </div>
          ) : null}

          <div className="row-gap">
            {(["month", "week", "day", "list"] as CalMode[]).map((m) => (
              <button key={m} type="button" className={`btn btn-sm ${calMode === m ? "btn-primary" : ""}`} onClick={() => setCalMode(m)}>
                {m.charAt(0).toUpperCase() + m.slice(1)}
              </button>
            ))}
            <span className="muted" style={{ fontSize: 12 }}>Timezone: <span className="mono">{tz}</span> (stored in UTC; DST-aware)</span>
          </div>

          {groupedByDay.length === 0 ? (
            <EmptyState icon={<Calendar size={30} />} title="Calendar is empty" description="Scheduled and published YouTube and Instagram destinations appear individually here." />
          ) : calMode === "month" || calMode === "week" ? (
            <div style={{ display: "grid", gridTemplateColumns: calMode === "week" ? "repeat(auto-fit, minmax(180px, 1fr))" : "repeat(auto-fit, minmax(220px, 1fr))", gap: 10 }}>
              {groupedByDay.map(([day, items]) => (
                <div key={day} className="card stack-sm" style={{ padding: 12 }}>
                  <strong className="mono">{day}</strong>
                  {items.map((it) => (
                    <div key={it.job_id} style={{ padding: 6, border: "1px solid var(--border-subtle)", borderRadius: 6, fontSize: 12 }}>
                      <div className="row-between"><strong>{it.provider.toUpperCase()}</strong><StatusBadge status={it.status} /></div>
                      <div>{it.title}</div>
                      <div className="muted">{it.account_name} · {it.timestamp_local.slice(11, 16)}</div>
                    </div>
                  ))}
                </div>
              ))}
            </div>
          ) : (
            <div className="table-wrapper">
              <table className="data-table">
                <thead><tr><th scope="col">Local Time ({tz})</th><th scope="col">Title</th><th scope="col">Platform</th><th scope="col">Account</th><th scope="col">Mode</th><th scope="col">Status</th></tr></thead>
                <tbody>
                  {calItems.map((it) => (
                    <tr key={it.job_id}>
                      <td className="mono">{it.timestamp_local.replace("T", " ").slice(0, 19)}</td>
                      <td><strong>{it.title}</strong></td>
                      <td>{it.provider}</td>
                      <td>{it.account_name}</td>
                      <td className="mono">{it.scheduling_mode}</td>
                      <td><StatusBadge status={it.status} /></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      ) : null}

      {sub === "capabilities" ? (
        <div className="stack-md">
          <section className="card stack-sm">
            <div className="card-header"><h2>Provider Capability Registry (Runtime-Reported)</h2></div>
            <div className="table-wrapper">
              <table className="data-table">
                <thead><tr><th scope="col">Capability</th><th scope="col">YouTube</th><th scope="col">Instagram Reels</th></tr></thead>
                <tbody>
                  {["native_scheduling", "local_scheduled_execution", "private_upload", "unlisted_publish", "public_publish", "resumable_direct_upload", "requires_public_media_url", "media_insights", "account_insights", "metadata_update", "cancellation"].map((cap) => (
                    <tr key={cap}>
                      <td className="mono">{cap}</td>
                      <td>{String(Boolean(capQ.data?.providers?.youtube?.[cap]))}</td>
                      <td>{String(Boolean(capQ.data?.providers?.instagram?.[cap]))}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>

          <section className="card stack-sm">
            <div className="card-header"><h2>Unified Media Delivery Operations</h2></div>
            <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(140px, 1fr))", gap: 10 }}>
              <div><div className="muted" style={{ fontSize: 11 }}>Active Files</div><strong>{String(mdOvQ.data?.operations?.active_staged_files ?? 0)}</strong></div>
              <div><div className="muted" style={{ fontSize: 11 }}>Active Storage</div><strong>{formatBytes(Number(mdOvQ.data?.operations?.active_storage_bytes ?? 0))}</strong></div>
              <div><div className="muted" style={{ fontSize: 11 }}>Expiring Soon</div><strong>{String(mdOvQ.data?.operations?.expiring_soon_count ?? 0)}</strong></div>
              <div><div className="muted" style={{ fontSize: 11 }}>Expired</div><strong>{String(mdOvQ.data?.operations?.expired_count ?? 0)}</strong></div>
              <div><div className="muted" style={{ fontSize: 11 }}>Failed / Cleanup</div><strong>{String(mdOvQ.data?.operations?.failed_count ?? 0)}</strong></div>
              <div><div className="muted" style={{ fontSize: 11 }}>Cleaned</div><strong>{String(mdOvQ.data?.operations?.cleaned_count ?? 0)}</strong></div>
            </div>
            <p className="muted" style={{ fontSize: 12, margin: 0 }}>{String(mdOvQ.data?.operations?.retention_policy ?? "")}</p>
          </section>
        </div>
      ) : null}
    </div>
  );
}
