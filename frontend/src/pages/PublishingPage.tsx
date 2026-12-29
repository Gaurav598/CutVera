import { useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  Calendar,
  CheckCircle2,
  ExternalLink,
  Instagram,
  Layers,
  Pause,
  Play,
  RefreshCw,
  Send,
  ShieldCheck,
  Sparkles,
  Trash2,
  Tv,
  Upload,
  XCircle,
} from "lucide-react";
import { apiRequest } from "../api/client";
import { InstagramPublishingPanel } from "../components/InstagramPublishingPanel";
import { OperationsCalendarPanel } from "../components/OperationsCalendarPanel";
import type {
  ClipWorkItemSummary,
  MediaAsset,
  PrePublishValidationReport,
  ProjectRecord,
  PublishingChannel,
  PublishingEvent,
  PublishingJob,
  PublishingMetadataTemplate,
  PublishingOverviewPayload,
  PublishingPolicy,
} from "../api/types";
import { ModalDialog } from "../components/ModalDialog";
import { EmptyState, ErrorBanner, StatusBadge } from "../components/Primitives";
import { formatBytes, formatDateTime } from "../utils/format";

type TabId = "overview" | "queue" | "new" | "scheduled" | "history" | "policies";

function formatEta(sec: number | null): string {
  if (sec === null || !Number.isFinite(sec) || sec <= 0) return "—";
  const m = Math.floor(sec / 60);
  const s = Math.floor(sec % 60);
  return m > 0 ? `${m}m ${s}s` : `${s}s`;
}

export function PublishingPage() {
  const qc = useQueryClient();
  const [searchParams, setSearchParams] = useSearchParams();
  const platform =
    searchParams.get("platform") === "instagram"
      ? "instagram"
      : searchParams.get("platform") === "operations"
        ? "operations"
        : "youtube";
  const [tab, setTab] = useState<TabId>("overview");
  const [errMsg, setErrMsg] = useState<string | null>(null);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);

  // New upload form state
  const [channelId, setChannelId] = useState("");
  const [projectId, setProjectId] = useState("");
  const [mediaAssetId, setMediaAssetId] = useState("");
  const [workItemId, setWorkItemId] = useState("");
  const [allowLongForm, setAllowLongForm] = useState(false);
  const [templateId, setTemplateId] = useState("");
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const [tagsText, setTagsText] = useState("");
  const [categoryId, setCategoryId] = useState("22");
  const [defaultLang, setDefaultLang] = useState("en");
  const [madeForKids, setMadeForKids] = useState(false);
  const [appendHashtags, setAppendHashtags] = useState(false);
  const [playlistId, setPlaylistId] = useState("");
  const [privacy, setPrivacy] = useState<"private" | "unlisted" | "public">("private");
  const [scheduledLocal, setScheduledLocal] = useState("");
  const [startImmediately, setStartImmediately] = useState(false);
  const [validation, setValidation] = useState<PrePublishValidationReport | null>(null);

  // Explicit Public Publish Confirmation modal
  const [publicConfirmOpen, setPublicConfirmOpen] = useState(false);
  const [publicPublishTargetJob, setPublicPublishTargetJob] = useState<PublishingJob | null>(null);

  // Template creation form
  const [tplName, setTplName] = useState("");
  const [tplTitle, setTplTitle] = useState("{{title}}");
  const [tplDesc, setTplDesc] = useState("");
  const [tplTags, setTplTags] = useState("");

  // Policy draft
  const [polProjectId, setPolProjectId] = useState("");
  const [polEnabled, setPolEnabled] = useState(false);
  const [polAutoQueue, setPolAutoQueue] = useState(false);
  const [polAutoMeta, setPolAutoMeta] = useState(false);
  const [polChannelId, setPolChannelId] = useState("");
  const [polTemplateId, setPolTemplateId] = useState("");

  const browserTz = useMemo(() => {
    try {
      return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
    } catch {
      return "UTC";
    }
  }, []);

  const overviewQ = useQuery({
    queryKey: ["publishing-overview"],
    queryFn: () => apiRequest<PublishingOverviewPayload>("/api/publishing/overview"),
    refetchInterval: 10_000,
  });
  const channelsQ = useQuery({
    queryKey: ["publishing-channels"],
    queryFn: () => apiRequest<{ items: PublishingChannel[] }>("/api/publishing/channels"),
  });
  const jobsQ = useQuery({
    queryKey: ["publishing-jobs"],
    queryFn: () => apiRequest<{ items: PublishingJob[] }>("/api/publishing/jobs?limit=100"),
    refetchInterval: 4_000,
  });
  const templatesQ = useQuery({
    queryKey: ["publishing-templates"],
    queryFn: () => apiRequest<{ items: PublishingMetadataTemplate[] }>("/api/publishing/templates"),
  });
  const policiesQ = useQuery({
    queryKey: ["publishing-policies"],
    queryFn: () => apiRequest<{ items: PublishingPolicy[] }>("/api/publishing/policies"),
  });
  const eventsQ = useQuery({
    queryKey: ["publishing-events"],
    queryFn: () => apiRequest<{ items: PublishingEvent[] }>("/api/publishing/events?limit=40"),
  });
  const projectsQ = useQuery({
    queryKey: ["projects-nav"],
    queryFn: () => apiRequest<{ items: ProjectRecord[] }>("/api/projects?limit=100"),
  });
  const mediaQ = useQuery({
    queryKey: ["media-list-pub"],
    queryFn: () => apiRequest<{ items: MediaAsset[] }>("/api/media?limit=100"),
  });
  const workItemsQ = useQuery({
    queryKey: ["work-items-pub", projectId],
    queryFn: () =>
      apiRequest<{ items: ClipWorkItemSummary[] }>(
        projectId ? `/api/clip-work-items?project_id=${projectId}&limit=100` : "/api/clip-work-items?limit=100"
      ),
  });

  const refreshAll = () => {
    qc.invalidateQueries({ queryKey: ["publishing-overview"] });
    qc.invalidateQueries({ queryKey: ["publishing-jobs"] });
    qc.invalidateQueries({ queryKey: ["publishing-events"] });
    qc.invalidateQueries({ queryKey: ["publishing-templates"] });
    qc.invalidateQueries({ queryKey: ["publishing-policies"] });
  };

  const parsedTags = useMemo(
    () => tagsText.split(",").map((t) => t.trim()).filter(Boolean),
    [tagsText]
  );
  const tagCharTotal = useMemo(
    () => parsedTags.reduce((s, t) => s + t.length, 0) + Math.max(0, parsedTags.length - 1),
    [parsedTags]
  );

  const scheduledUtcIso = useMemo(() => {
    if (!scheduledLocal.trim()) return null;
    const d = new Date(scheduledLocal);
    return Number.isNaN(d.getTime()) ? null : d.toISOString();
  }, [scheduledLocal]);

  const validateMut = useMutation({
    mutationFn: () =>
      apiRequest<PrePublishValidationReport>("/api/publishing/validate", {
        method: "POST",
        body: {
          channel_id: channelId,
          media_asset_id: mediaAssetId,
          project_id: projectId || null,
          work_item_id: workItemId || null,
          allow_long_form: allowLongForm,
        },
      }),
    onSuccess: (rep) => {
      setValidation(rep);
      setErrMsg(null);
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const suggestMut = useMutation({
    mutationFn: (useLocalAi: boolean) =>
      apiRequest<{ title: string; description: string; tags: string[]; category_id: string; default_language: string; suggestion_source: string; suggestion_note: string }>(
        "/api/publishing/metadata/suggest",
        {
          method: "POST",
          body: {
            media_asset_id: mediaAssetId,
            work_item_id: workItemId || null,
            template_id: templateId || null,
            use_local_ai: useLocalAi,
          },
        }
      ),
    onSuccess: (res) => {
      if (res.title) setTitle(res.title);
      if (res.description) setDescription(res.description);
      if (res.tags?.length) setTagsText(res.tags.join(", "));
      if (res.category_id) setCategoryId(res.category_id);
      if (res.default_language) setDefaultLang(res.default_language);
      setStatusMsg(`Metadata populated (${res.suggestion_source}). ${res.suggestion_note}`);
      setErrMsg(null);
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const createJobMut = useMutation({
    mutationFn: (publicConfirmed: boolean) =>
      apiRequest<{ job: PublishingJob; created: boolean }>("/api/publishing/jobs", {
        method: "POST",
        body: {
          channel_id: channelId,
          media_asset_id: mediaAssetId,
          project_id: projectId || null,
          work_item_id: workItemId || null,
          allow_long_form: allowLongForm,
          privacy_status: privacy,
          public_publish_confirmed: publicConfirmed,
          scheduled_publish_at: scheduledUtcIso,
          local_timezone: browserTz,
          start_immediately: startImmediately && !scheduledUtcIso,
          metadata: {
            title,
            description,
            tags: parsedTags,
            category_id: categoryId,
            default_language: defaultLang,
            made_for_kids: madeForKids,
            append_hashtags: appendHashtags,
            playlist_id: playlistId.trim() || null,
          },
        },
      }),
    onSuccess: (res) => {
      setPublicConfirmOpen(false);
      setErrMsg(null);
      setStatusMsg(res.created ? "Publishing job queued." : "Duplicate prevented — existing job returned.");
      setTab(res.job.scheduled_publish_at ? "scheduled" : "queue");
      refreshAll();
    },
    onError: (err) => {
      setPublicConfirmOpen(false);
      setErrMsg((err as Error).message);
    },
  });

  const jobActionMut = useMutation({
    mutationFn: ({ id, action }: { id: string; action: "start" | "pause" | "resume" | "cancel" | "retry" | "delete" }) => {
      if (action === "delete") return apiRequest(`/api/publishing/jobs/${id}`, { method: "DELETE" });
      return apiRequest(`/api/publishing/jobs/${id}/${action}`, { method: "POST" });
    },
    onSuccess: () => {
      setErrMsg(null);
      refreshAll();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const publishNowMut = useMutation({
    mutationFn: ({ id, targetPrivacy, confirmed }: { id: string; targetPrivacy: "private" | "unlisted" | "public"; confirmed: boolean }) =>
      apiRequest(`/api/publishing/jobs/${id}/publish-now`, {
        method: "POST",
        body: { privacy_status: targetPrivacy, public_publish_confirmed: confirmed },
      }),
    onSuccess: () => {
      setPublicPublishTargetJob(null);
      setStatusMsg("Publish state updated.");
      refreshAll();
    },
    onError: (err) => {
      setPublicPublishTargetJob(null);
      setErrMsg((err as Error).message);
    },
  });

  const createTplMut = useMutation({
    mutationFn: () =>
      apiRequest("/api/publishing/templates", {
        method: "POST",
        body: {
          name: tplName,
          title_template: tplTitle,
          description_template: tplDesc,
          tags: tplTags.split(",").map((t) => t.trim()).filter(Boolean),
          category_id: categoryId,
          default_language: defaultLang,
          default_privacy: "private",
        },
      }),
    onSuccess: () => {
      setTplName("");
      setTplDesc("");
      setTplTags("");
      setStatusMsg("Metadata template saved.");
      refreshAll();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const deleteTplMut = useMutation({
    mutationFn: (id: string) => apiRequest(`/api/publishing/templates/${id}`, { method: "DELETE" }),
    onSuccess: refreshAll,
  });

  const savePolicyMut = useMutation({
    mutationFn: () =>
      apiRequest("/api/publishing/policies", {
        method: "PUT",
        body: {
          project_id: polProjectId,
          enabled: polEnabled,
          auto_queue_approved: polAutoQueue,
          auto_suggest_metadata: polAutoMeta,
          default_channel_id: polChannelId || null,
          default_template_id: polTemplateId || null,
          default_privacy: "private",
          allow_scheduled_auto: false,
          require_public_confirmation: true,
        },
      }),
    onSuccess: () => {
      setStatusMsg("Project automation policy saved (always defaults to Private; never bypasses human approval).");
      refreshAll();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const counts = overviewQ.data?.counts;
  const channels = channelsQ.data?.items ?? [];
  const jobs = jobsQ.data?.items ?? [];
  const activeQueue = jobs.filter((j) => ["pending", "uploading", "paused", "needs_attention"].includes(j.status));
  const scheduledJobs = jobs.filter((j) => j.status === "scheduled" || Boolean(j.scheduled_publish_at && j.status !== "cancelled"));
  const historyJobs = jobs.filter((j) => ["published", "uploaded", "failed", "cancelled"].includes(j.status));
  const approvedWorkItems = (workItemsQ.data?.items ?? []).filter((w) => ["approved", "delivery_ready", "delivered"].includes(w.status));

  const submitNewUpload = () => {
    if (privacy === "public") {
      setPublicConfirmOpen(true);
      return;
    }
    createJobMut.mutate(false);
  };

  return (
    <div className="stack-md">
      <div className="page-header">
        <div>
          <h1>Publishing</h1>
          <p className="page-subtitle">
            Unified multi-platform publishing workspace: official YouTube Data API v3 &amp; Meta Instagram Reels (Instagram Login). Local timezone: <span className="mono">{browserTz}</span>.
          </p>
        </div>
        <div className="row-gap">
          <button
            type="button"
            className={`btn btn-sm ${platform === "operations" ? "btn-primary" : ""}`}
            onClick={() => setSearchParams({ platform: "operations" })}
          >
            <Layers size={14} aria-hidden="true" />
            Operations &amp; Calendar
          </button>
          <button
            type="button"
            className={`btn btn-sm ${platform === "youtube" ? "btn-primary" : ""}`}
            onClick={() => setSearchParams({ platform: "youtube" })}
          >
            <Tv size={14} aria-hidden="true" />
            YouTube
          </button>
          <button
            type="button"
            className={`btn btn-sm ${platform === "instagram" ? "btn-primary" : ""}`}
            onClick={() => setSearchParams({ platform: "instagram" })}
          >
            <Instagram size={14} aria-hidden="true" />
            Instagram Reels
          </button>
          {platform === "youtube" ? (
            <>
              <Link to="/channels" className="btn btn-sm">
                Channels
              </Link>
              <button type="button" className="btn btn-sm" onClick={refreshAll}>
                <RefreshCw size={14} aria-hidden="true" />
                Refresh
              </button>
              <button type="button" className="btn btn-primary btn-sm" onClick={() => setTab("new")}>
                <Upload size={14} aria-hidden="true" />
                New Upload
              </button>
            </>
          ) : null}
        </div>
      </div>

      {platform === "operations" ? <OperationsCalendarPanel /> : platform === "instagram" ? <InstagramPublishingPanel /> : (
      <>

      {errMsg ? <ErrorBanner message={errMsg} onRetry={() => setErrMsg(null)} /> : null}
      {statusMsg ? (
        <div className="banner banner-ok" role="status">
          <CheckCircle2 size={16} aria-hidden="true" />
          <span style={{ flex: 1 }}>{statusMsg}</span>
        </div>
      ) : null}

      <div className="row-gap" role="tablist" aria-label="Publishing sections" style={{ flexWrap: "wrap" }}>
        {([
          ["overview", "Overview"],
          ["queue", `Upload Queue (${activeQueue.length})`],
          ["new", "New Upload"],
          ["scheduled", `Scheduled (${scheduledJobs.length})`],
          ["history", `History (${historyJobs.length})`],
          ["policies", "Policies & Templates"],
        ] as Array<[TabId, string]>).map(([id, label]) => (
          <button
            key={id}
            type="button"
            role="tab"
            aria-selected={tab === id}
            className={`btn btn-sm ${tab === id ? "btn-primary" : ""}`}
            onClick={() => setTab(id)}
          >
            {label}
          </button>
        ))}
      </div>

      {tab === "overview" ? (
        <div className="stack-md">
          <div className="grid-kpi" style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(150px, 1fr))", gap: 12 }}>
            {[
              ["Total Uploads", counts?.total_uploads ?? 0],
              ["Published", counts?.published_videos ?? 0],
              ["Scheduled", counts?.scheduled_videos ?? 0],
              ["Pending / Active", counts?.pending_uploads ?? 0],
              ["Failed / Attention", counts?.failed_uploads ?? 0],
              ["Connected Channels", counts?.connected_channels ?? 0],
            ].map(([label, val]) => (
              <div key={String(label)} className="card" style={{ padding: 14 }}>
                <div className="muted" style={{ fontSize: 12 }}>{label}</div>
                <div style={{ fontSize: 26, fontWeight: 700, marginTop: 4 }}>{val}</div>
              </div>
            ))}
          </div>

          <section className="card stack-sm">
            <div className="card-header">
              <h2>API &amp; Safety Guardrails</h2>
              <StatusBadge status={overviewQ.data?.oauth_config.configured ? "ok" : "warning"} label={overviewQ.data?.oauth_config.configured ? "OAuth Ready" : "OAuth Not Configured"} />
            </div>
            <div className="muted" style={{ fontSize: 13 }}>
              <ul style={{ margin: 0, paddingLeft: 18, lineHeight: 1.7 }}>
                <li>Default privacy is <strong>Private</strong>. <strong>Public</strong> publishing always requires explicit user confirmation.</li>
                <li>Uploads run bounded chunk reads ({formatBytes(overviewQ.data?.defaults.chunk_size_bytes ?? 8_388_608)} chunks, max {overviewQ.data?.defaults.max_concurrent_uploads ?? 1} active upload).</li>
                <li>Daily YouTube API quota reference: <strong>{overviewQ.data?.quota.daily_limit_units ?? 10000} units</strong> (~{overviewQ.data?.quota.estimated_upload_cost_units ?? 1600} units per video upload).</li>
                <li>{overviewQ.data?.quota.note}</li>
              </ul>
            </div>
          </section>

          <section className="card stack-sm">
            <div className="card-header"><h2>Recent Publishing Events</h2></div>
            {(eventsQ.data?.items ?? []).length === 0 ? (
              <p className="muted">No publishing events yet.</p>
            ) : (
              <div className="table-wrapper">
                <table className="data-table">
                  <thead>
                    <tr><th scope="col">Time</th><th scope="col">Entity</th><th scope="col">Event</th><th scope="col">Message</th></tr>
                  </thead>
                  <tbody>
                    {(eventsQ.data?.items ?? []).slice(0, 12).map((ev) => (
                      <tr key={ev.id}>
                        <td>{formatDateTime(ev.created_at)}</td>
                        <td className="mono">{ev.entity_type}</td>
                        <td className="mono">{ev.event_type}</td>
                        <td>{ev.message}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        </div>
      ) : null}

      {tab === "queue" ? (
        <section className="card stack-sm">
          <div className="card-header"><h2>Upload Queue</h2></div>
          {activeQueue.length === 0 ? (
            <EmptyState
              icon={<Send size={30} />}
              title="Queue is empty"
              description="Approved clips or long-form videos queued for YouTube upload appear here with resumable progress, pause/resume, and reconciliation recovery."
              action={<button type="button" className="btn btn-primary btn-sm" onClick={() => setTab("new")}>Queue New Upload</button>}
            />
          ) : (
            <div className="stack-sm">
              {activeQueue.map((job) => (
                <div key={job.id} className="card" style={{ padding: 14 }}>
                  <div className="row-between" style={{ flexWrap: "wrap", gap: 8 }}>
                    <div>
                      <strong>{job.metadata.title}</strong>
                      <div className="muted" style={{ fontSize: 12 }}>
                        Channel: {job.channel_name} · Privacy: <strong>{job.privacy_status}</strong> · {formatBytes(job.bytes_uploaded)} / {formatBytes(job.total_bytes)}
                        {job.upload_speed_bps ? ` · ${formatBytes(job.upload_speed_bps)}/s · ETA ${formatEta(job.eta_sec)}` : ""}
                      </div>
                    </div>
                    <div className="row-gap">
                      <StatusBadge status={job.status} />
                      {job.status === "pending" ? (
                        <button type="button" className="btn btn-sm btn-primary" onClick={() => jobActionMut.mutate({ id: job.id, action: "start" })}>
                          <Play size={13} aria-hidden="true" /> Start
                        </button>
                      ) : null}
                      {job.status === "uploading" ? (
                        <button type="button" className="btn btn-sm" onClick={() => jobActionMut.mutate({ id: job.id, action: "pause" })}>
                          <Pause size={13} aria-hidden="true" /> Pause
                        </button>
                      ) : null}
                      {["paused", "needs_attention"].includes(job.status) ? (
                        <button type="button" className="btn btn-sm btn-primary" onClick={() => jobActionMut.mutate({ id: job.id, action: "resume" })}>
                          <Play size={13} aria-hidden="true" /> Resume
                        </button>
                      ) : null}
                      {["pending", "paused", "uploading", "needs_attention"].includes(job.status) ? (
                        <button type="button" className="btn btn-sm" onClick={() => jobActionMut.mutate({ id: job.id, action: "cancel" })}>
                          <XCircle size={13} aria-hidden="true" /> Cancel
                        </button>
                      ) : null}
                      {job.status === "needs_attention" ? (
                        <button type="button" className="btn btn-sm btn-danger" onClick={() => jobActionMut.mutate({ id: job.id, action: "delete" })}>
                          <Trash2 size={13} aria-hidden="true" />
                        </button>
                      ) : null}
                    </div>
                  </div>
                  <div className="meter-track" style={{ marginTop: 10 }} role="progressbar" aria-valuenow={Math.round(job.progress)} aria-valuemin={0} aria-valuemax={100}>
                    <div className="meter-fill-score" style={{ width: `${Math.min(100, Math.max(0, job.progress))}%` }} />
                  </div>
                  {job.error_message ? (
                    <div className="muted" style={{ fontSize: 12, marginTop: 6, color: "#f87171" }}>
                      {job.error_message} {job.recommended_action ? `— ${job.recommended_action}` : ""}
                    </div>
                  ) : null}
                </div>
              ))}
            </div>
          )}
        </section>
      ) : null}

      {tab === "new" ? (
        <section className="card stack-md">
          <div className="card-header">
            <h2>Queue New YouTube Upload</h2>
            <span className="badge badge-neutral">Pre-Publish Validation Enforced</span>
          </div>

          <div className="row-gap" style={{ flexWrap: "wrap" }}>
            <div className="form-field" style={{ minWidth: 220, flex: 1 }}>
              <label htmlFor="pub-channel">Destination YouTube Channel</label>
              <select id="pub-channel" value={channelId} onChange={(e) => { setChannelId(e.target.value); setValidation(null); }}>
                <option value="">Select channel…</option>
                {channels.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.local_alias} ({c.status})
                  </option>
                ))}
              </select>
            </div>
            <div className="form-field" style={{ minWidth: 200, flex: 1 }}>
              <label htmlFor="pub-project">Project (optional)</label>
              <select id="pub-project" value={projectId} onChange={(e) => { setProjectId(e.target.value); setValidation(null); }}>
                <option value="">None</option>
                {(projectsQ.data?.items ?? []).map((p) => (
                  <option key={p.id} value={p.id}>{p.name}</option>
                ))}
              </select>
            </div>
          </div>

          <div className="row-gap" style={{ flexWrap: "wrap" }}>
            <div className="form-field" style={{ minWidth: 240, flex: 1 }}>
              <label htmlFor="pub-media">Media Asset</label>
              <select id="pub-media" value={mediaAssetId} onChange={(e) => { setMediaAssetId(e.target.value); setValidation(null); }}>
                <option value="">Select media asset…</option>
                {(mediaQ.data?.items ?? []).map((m) => (
                  <option key={m.id} value={m.id}>{m.original_filename}</option>
                ))}
              </select>
            </div>
            <div className="form-field" style={{ minWidth: 240, flex: 1 }}>
              <label htmlFor="pub-wi">Approved Clip Work Item (recommended)</label>
              <select
                id="pub-wi"
                value={workItemId}
                onChange={(e) => {
                  const id = e.target.value;
                  setWorkItemId(id);
                  const wi = approvedWorkItems.find((w) => w.id === id);
                  if (wi) {
                    setMediaAssetId(wi.media_asset_id);
                    if (!title) setTitle(wi.title.slice(0, 100));
                  }
                  setValidation(null);
                }}
              >
                <option value="">None (requires explicit long-form flag)</option>
                {approvedWorkItems.map((w) => (
                  <option key={w.id} value={w.id}>{w.title} ({w.status})</option>
                ))}
              </select>
            </div>
          </div>

          <div className="row-between" style={{ flexWrap: "wrap", gap: 8 }}>
            <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 13 }}>
              <input type="checkbox" checked={allowLongForm} onChange={(e) => setAllowLongForm(e.target.checked)} />
              Authorize direct long-form Media Library asset upload (when no clip work item is selected)
            </label>
            <button
              type="button"
              className="btn btn-sm"
              disabled={!channelId || !mediaAssetId || validateMut.isPending}
              onClick={() => validateMut.mutate()}
            >
              <ShieldCheck size={14} aria-hidden="true" />
              {validateMut.isPending ? "Validating…" : "Run Pre-Publish Validation"}
            </button>
          </div>

          {validation ? (
            <div className={`card ${validation.ready ? "" : ""}`} style={{ padding: 12, borderColor: validation.ready ? "#34d399" : "#f87171" }}>
              <div className="row-between">
                <strong>{validation.summary}</strong>
                <StatusBadge status={validation.ready ? "pass" : "failed"} label={validation.ready ? "READY" : "BLOCKED"} />
              </div>
              <div className="stack-sm" style={{ marginTop: 8 }}>
                {validation.checks.map((ck) => (
                  <div key={ck.id} className="row-between" style={{ fontSize: 12 }}>
                    <span className="mono">{ck.id}</span>
                    <span>{ck.detail}</span>
                    <StatusBadge status={ck.status === "BLOCKED" ? "failed" : ck.status} label={ck.status} />
                  </div>
                ))}
              </div>
            </div>
          ) : null}

          <hr style={{ border: 0, borderTop: "1px solid var(--border-subtle)" }} />

          <div className="row-between" style={{ flexWrap: "wrap", gap: 8 }}>
            <h3 style={{ margin: 0 }}>YouTube Metadata (Unicode / Hindi / Hinglish / Emoji Supported)</h3>
            <div className="row-gap" style={{ flexWrap: "wrap" }}>
              <select className="inline-select" style={{ width: 180 }} value={templateId} onChange={(e) => setTemplateId(e.target.value)} aria-label="Metadata template">
                <option value="">No template</option>
                {(templatesQ.data?.items ?? []).map((t) => (
                  <option key={t.id} value={t.id}>{t.name}</option>
                ))}
              </select>
              <button type="button" className="btn btn-sm" disabled={!mediaAssetId || suggestMut.isPending} onClick={() => suggestMut.mutate(false)}>
                Apply Template
              </button>
              <button type="button" className="btn btn-sm" disabled={!mediaAssetId || suggestMut.isPending} onClick={() => suggestMut.mutate(true)}>
                <Sparkles size={13} aria-hidden="true" />
                Draft w/ Local AI
              </button>
            </div>
          </div>

          <div className="form-field">
            <label htmlFor="pub-title">Title ({title.length}/100)</label>
            <input id="pub-title" maxLength={100} value={title} onChange={(e) => setTitle(e.target.value)} placeholder="Clear, accurate title (no < or > brackets)" />
          </div>
          <div className="form-field">
            <label htmlFor="pub-desc">Description ({description.length}/5000)</label>
            <textarea id="pub-desc" rows={4} maxLength={5000} value={description} onChange={(e) => setDescription(e.target.value)} />
          </div>
          <div className="row-gap" style={{ flexWrap: "wrap" }}>
            <div className="form-field" style={{ flex: 2, minWidth: 240 }}>
              <label htmlFor="pub-tags">Tags comma-separated ({tagCharTotal}/500 chars)</label>
              <input id="pub-tags" value={tagsText} onChange={(e) => setTagsText(e.target.value)} placeholder="gaming, podcast, हिंदी" />
            </div>
            <div className="form-field" style={{ minWidth: 160 }}>
              <label htmlFor="pub-cat">Category</label>
              <select id="pub-cat" value={categoryId} onChange={(e) => setCategoryId(e.target.value)}>
                {(overviewQ.data?.categories ?? []).map((c) => (
                  <option key={c.id} value={c.id}>{c.label}</option>
                ))}
              </select>
            </div>
            <div className="form-field" style={{ minWidth: 110 }}>
              <label htmlFor="pub-lang">Language</label>
              <input id="pub-lang" value={defaultLang} onChange={(e) => setDefaultLang(e.target.value)} placeholder="en / hi" />
            </div>
            <div className="form-field" style={{ minWidth: 180 }}>
              <label htmlFor="pub-playlist">Playlist ID (optional)</label>
              <input id="pub-playlist" value={playlistId} onChange={(e) => setPlaylistId(e.target.value)} placeholder="PL..." />
            </div>
          </div>

          <div className="row-gap" style={{ flexWrap: "wrap", gap: 18 }}>
            <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 13 }}>
              <input type="checkbox" checked={madeForKids} onChange={(e) => setMadeForKids(e.target.checked)} />
              Made for Kids
            </label>
            <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 13 }}>
              <input type="checkbox" checked={appendHashtags} onChange={(e) => setAppendHashtags(e.target.checked)} />
              Append hashtags from tags
            </label>
            <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 13 }}>
              <input type="checkbox" checked={startImmediately} onChange={(e) => setStartImmediately(e.target.checked)} />
              Start upload immediately
            </label>
          </div>

          <div className="row-gap" style={{ flexWrap: "wrap" }}>
            <div className="form-field" style={{ minWidth: 170 }}>
              <label htmlFor="pub-privacy">Privacy</label>
              <select id="pub-privacy" value={privacy} onChange={(e) => setPrivacy(e.target.value as "private" | "unlisted" | "public")}>
                <option value="private">Private (default &amp; safest)</option>
                <option value="unlisted">Unlisted</option>
                <option value="public">Public (requires confirmation)</option>
              </select>
            </div>
            <div className="form-field" style={{ minWidth: 250 }}>
              <label htmlFor="pub-sched">Schedule publish (optional, local time)</label>
              <input id="pub-sched" type="datetime-local" value={scheduledLocal} onChange={(e) => setScheduledLocal(e.target.value)} />
              {scheduledUtcIso ? <span className="muted" style={{ fontSize: 11 }}>Stored in UTC: <span className="mono">{scheduledUtcIso}</span></span> : null}
            </div>
          </div>

          <div className="row-between">
            <span className="muted" style={{ fontSize: 12 }}>
              Note: YouTube requires <span className="mono">privacyStatus=private</span> while a video is scheduled.
            </span>
            <button
              type="button"
              className="btn btn-primary"
              disabled={!channelId || !mediaAssetId || !title.trim() || createJobMut.isPending}
              onClick={submitNewUpload}
            >
              <Send size={14} aria-hidden="true" />
              {createJobMut.isPending ? "Submitting…" : privacy === "public" ? "Review & Queue Public Upload" : "Queue Upload"}
            </button>
          </div>
        </section>
      ) : null}

      {tab === "scheduled" ? (
        <section className="card stack-sm">
          <div className="card-header"><h2>Scheduled Posts</h2></div>
          {scheduledJobs.length === 0 ? (
            <EmptyState icon={<Calendar size={30} />} title="No scheduled posts" description="Scheduled posts persist across restarts in UTC and re-check channel authorization and clip approval before publishing." />
          ) : (
            <div className="table-wrapper">
              <table className="data-table">
                <thead>
                  <tr><th scope="col">Title</th><th scope="col">Channel</th><th scope="col">Scheduled (UTC)</th><th scope="col">Status</th><th scope="col">Actions</th></tr>
                </thead>
                <tbody>
                  {scheduledJobs.map((j) => (
                    <tr key={j.id}>
                      <td><strong>{j.metadata.title}</strong></td>
                      <td>{j.channel_name}</td>
                      <td className="mono">{j.scheduled_publish_at ?? "—"}</td>
                      <td><StatusBadge status={j.status} /></td>
                      <td>
                        <div className="row-gap">
                          <button type="button" className="btn btn-sm" onClick={() => setPublicPublishTargetJob(j)}>
                            Publish Public Now
                          </button>
                          <button type="button" className="btn btn-sm" onClick={() => jobActionMut.mutate({ id: j.id, action: "cancel" })}>
                            Cancel
                          </button>
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      ) : null}

      {tab === "history" ? (
        <section className="card stack-sm">
          <div className="card-header"><h2>Publishing History</h2></div>
          {historyJobs.length === 0 ? (
            <p className="muted">No completed, failed, or cancelled uploads yet.</p>
          ) : (
            <div className="table-wrapper">
              <table className="data-table">
                <thead>
                  <tr><th scope="col">Title</th><th scope="col">Channel</th><th scope="col">Privacy</th><th scope="col">Status</th><th scope="col">YouTube</th><th scope="col">Actions</th></tr>
                </thead>
                <tbody>
                  {historyJobs.map((j) => (
                    <tr key={j.id}>
                      <td>
                        <strong>{j.metadata.title}</strong>
                        {j.error_message ? <div className="muted" style={{ fontSize: 11, color: "#f87171" }}>{j.error_message}</div> : null}
                      </td>
                      <td>{j.channel_name}</td>
                      <td>{j.privacy_status}</td>
                      <td><StatusBadge status={j.status} /></td>
                      <td>
                        {j.external_video_url ? (
                          <a href={j.external_video_url} target="_blank" rel="noopener noreferrer" className="btn btn-sm">
                            Watch <ExternalLink size={12} aria-hidden="true" />
                          </a>
                        ) : "—"}
                      </td>
                      <td>
                        <div className="row-gap">
                          {j.status === "uploaded" && j.privacy_status !== "public" ? (
                            <button type="button" className="btn btn-sm" onClick={() => setPublicPublishTargetJob(j)}>
                              Make Public
                            </button>
                          ) : null}
                          {j.status === "failed" ? (
                            <button type="button" className="btn btn-sm btn-primary" onClick={() => jobActionMut.mutate({ id: j.id, action: "retry" })}>
                              Retry
                            </button>
                          ) : null}
                          {["failed", "cancelled"].includes(j.status) ? (
                            <button type="button" className="btn btn-sm btn-danger" onClick={() => jobActionMut.mutate({ id: j.id, action: "delete" })}>
                              <Trash2 size={13} aria-hidden="true" />
                            </button>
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
      ) : null}

      {tab === "policies" ? (
        <div className="stack-md">
          <section className="card stack-sm">
            <div className="card-header"><h2>Metadata Templates</h2></div>
            <div className="row-gap" style={{ flexWrap: "wrap" }}>
              <input className="inline-input" style={{ minWidth: 180 }} placeholder="Template name" value={tplName} onChange={(e) => setTplName(e.target.value)} />
              <input className="inline-input" style={{ flex: 1, minWidth: 220 }} placeholder="Title template ({{title}})" value={tplTitle} onChange={(e) => setTplTitle(e.target.value)} />
              <input className="inline-input" style={{ flex: 1, minWidth: 220 }} placeholder="Tags (comma separated)" value={tplTags} onChange={(e) => setTplTags(e.target.value)} />
              <button type="button" className="btn btn-primary btn-sm" disabled={!tplName.trim() || createTplMut.isPending} onClick={() => createTplMut.mutate()}>
                Save Template
              </button>
            </div>
            <textarea rows={2} placeholder="Description template (supports {{title}}, {{project}}, {{client}})" value={tplDesc} onChange={(e) => setTplDesc(e.target.value)} />
            {(templatesQ.data?.items ?? []).length > 0 ? (
              <div className="table-wrapper">
                <table className="data-table">
                  <thead><tr><th scope="col">Name</th><th scope="col">Title</th><th scope="col">Tags</th><th scope="col">Actions</th></tr></thead>
                  <tbody>
                    {(templatesQ.data?.items ?? []).map((t) => (
                      <tr key={t.id}>
                        <td><strong>{t.name}</strong></td>
                        <td className="mono">{t.title_template}</td>
                        <td>{t.tags.join(", ") || "—"}</td>
                        <td>
                          <button type="button" className="btn btn-sm btn-danger" onClick={() => deleteTplMut.mutate(t.id)}>
                            <Trash2 size={13} aria-hidden="true" />
                          </button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : null}
          </section>

          <section className="card stack-sm">
            <div className="card-header"><h2>Project AI-to-YouTube Automation Policy</h2></div>
            <p className="muted" style={{ fontSize: 13 }}>
              Automatically queues <strong>Private</strong> draft uploads ONLY after an explicit human clip approval transition. Never bypasses QA, human review, or public publish confirmation.
            </p>
            <div className="row-gap" style={{ flexWrap: "wrap" }}>
              <select className="inline-select" style={{ minWidth: 220 }} value={polProjectId} onChange={(e) => setPolProjectId(e.target.value)} aria-label="Policy project">
                <option value="">Select project…</option>
                {(projectsQ.data?.items ?? []).map((p) => (
                  <option key={p.id} value={p.id}>{p.name}</option>
                ))}
              </select>
              <select className="inline-select" style={{ minWidth: 220 }} value={polChannelId} onChange={(e) => setPolChannelId(e.target.value)} aria-label="Default channel">
                <option value="">Default channel…</option>
                {channels.map((c) => (
                  <option key={c.id} value={c.id}>{c.local_alias}</option>
                ))}
              </select>
              <select className="inline-select" style={{ minWidth: 180 }} value={polTemplateId} onChange={(e) => setPolTemplateId(e.target.value)} aria-label="Default template">
                <option value="">Default template…</option>
                {(templatesQ.data?.items ?? []).map((t) => (
                  <option key={t.id} value={t.id}>{t.name}</option>
                ))}
              </select>
            </div>
            <div className="row-gap" style={{ flexWrap: "wrap", gap: 16 }}>
              <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 13 }}>
                <input type="checkbox" checked={polEnabled} onChange={(e) => setPolEnabled(e.target.checked)} /> Enable policy
              </label>
              <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 13 }}>
                <input type="checkbox" checked={polAutoQueue} onChange={(e) => setPolAutoQueue(e.target.checked)} /> Auto-queue Private upload on human approval
              </label>
              <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 13 }}>
                <input type="checkbox" checked={polAutoMeta} onChange={(e) => setPolAutoMeta(e.target.checked)} /> Draft metadata w/ local Ollama
              </label>
              <button type="button" className="btn btn-primary btn-sm" disabled={!polProjectId || savePolicyMut.isPending} onClick={() => savePolicyMut.mutate()}>
                Save Policy
              </button>
            </div>
            {(policiesQ.data?.items ?? []).length > 0 ? (
              <div className="muted" style={{ fontSize: 12 }}>
                Configured policies: {(policiesQ.data?.items ?? []).length}
              </div>
            ) : null}
          </section>
        </div>
      ) : null}

      <ModalDialog
        open={publicConfirmOpen}
        title="Confirm Public YouTube Publishing"
        onClose={() => setPublicConfirmOpen(false)}
        footer={
          <div className="row-gap">
            <button type="button" className="btn" onClick={() => setPublicConfirmOpen(false)}>Cancel</button>
            <button type="button" className="btn btn-danger" disabled={createJobMut.isPending} onClick={() => createJobMut.mutate(true)}>
              Yes, Confirm Public Publish
            </button>
          </div>
        }
      >
        <div className="stack-sm">
          <div className="banner banner-warn">
            <AlertTriangle size={16} aria-hidden="true" />
            <span>This video will be marked <strong>Public</strong> and visible to everyone on YouTube once processed.</span>
          </div>
          <p style={{ margin: 0, fontSize: 13 }}>
            Title: <strong>{title}</strong>
          </p>
        </div>
      </ModalDialog>

      <ModalDialog
        open={Boolean(publicPublishTargetJob)}
        title="Confirm Making Video Public"
        onClose={() => setPublicPublishTargetJob(null)}
        footer={
          <div className="row-gap">
            <button type="button" className="btn" onClick={() => setPublicPublishTargetJob(null)}>Cancel</button>
            <button
              type="button"
              className="btn btn-danger"
              disabled={publishNowMut.isPending}
              onClick={() =>
                publicPublishTargetJob &&
                publishNowMut.mutate({ id: publicPublishTargetJob.id, targetPrivacy: "public", confirmed: true })
              }
            >
              Confirm Publish Public
            </button>
          </div>
        }
      >
        <p style={{ margin: 0 }}>
          Publish <strong>{publicPublishTargetJob?.metadata.title}</strong> publicly to <strong>{publicPublishTargetJob?.channel_name}</strong> now?
        </p>
      </ModalDialog>
      </>
      )}
    </div>
  );
}
