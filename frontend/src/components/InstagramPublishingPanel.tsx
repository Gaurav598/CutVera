import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  CheckCircle2,
  ExternalLink,
  Instagram,
  Link2,
  RefreshCw,
  Send,
  ShieldCheck,
  Sparkles,
  Trash2,
  Unlink,
  XCircle,
} from "lucide-react";
import { apiRequest } from "../api/client";
import type {
  ClientRecord,
  ClipWorkItemSummary,
  InstagramAccountRecord,
  InstagramOverviewPayload,
  InstagramReelJob,
  MediaAsset,
  PrePublishValidationReport,
  ProjectRecord,
  PublishingConnection,
  PublishingMetadataTemplate,
  TemporaryMediaDeliveryRecord,
} from "../api/types";
import { ModalDialog } from "./ModalDialog";
import { EmptyState, ErrorBanner, StatusBadge } from "./Primitives";
import { formatBytes, formatDateTime } from "../utils/format";

type IgTab = "overview" | "accounts" | "new" | "queue" | "history" | "delivery";

function initials(name: string): string {
  const clean = name.replace(/^@/, "").trim();
  return clean ? clean.slice(0, 2).toUpperCase() : "IG";
}

function countHashtags(text: string): number {
  const matches = text.match(/(^|\s)#[\w\u0900-\u097F]+/g);
  return matches ? new Set(matches.map((m) => m.trim().toLowerCase())).size : 0;
}

export function InstagramPublishingPanel() {
  const qc = useQueryClient();
  const [tab, setTab] = useState<IgTab>("overview");
  const [errMsg, setErrMsg] = useState<string | null>(null);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);

  // Account connection state
  const [connClientId, setConnClientId] = useState("");
  const [connLabel, setConnLabel] = useState("");
  const [editingId, setEditingId] = useState<string | null>(null);
  const [aliasDraft, setAliasDraft] = useState("");
  const [disconnectTarget, setDisconnectTarget] = useState<PublishingConnection | null>(null);

  // New Reel form state
  const [accountId, setAccountId] = useState("");
  const [projectId, setProjectId] = useState("");
  const [mediaAssetId, setMediaAssetId] = useState("");
  const [workItemId, setWorkItemId] = useState("");
  const [allowLongForm, setAllowLongForm] = useState(false);
  const [templateId, setTemplateId] = useState("");
  const [caption, setCaption] = useState("");
  const [hashtagsText, setHashtagsText] = useState("");
  const [shareToFeed, setShareToFeed] = useState(true);
  const [coverUrl, setCoverUrl] = useState("");
  const [validation, setValidation] = useState<(PrePublishValidationReport & { spec_version?: string }) | null>(null);

  // Template form
  const [tplName, setTplName] = useState("");
  const [tplCaption, setTplCaption] = useState("");
  const [tplTags, setTplTags] = useState("");

  // Explicit Public Publication Confirmation Modal (REQUIRES_HUMAN_PUBLICATION_CONFIRMATION)
  const [publishModalJob, setPublishModalJob] = useState<InstagramReelJob | null>(null);
  const [confirmPublic, setConfirmPublic] = useState(false);
  const [confirmAuthBasis, setConfirmAuthBasis] = useState(false);

  const overviewQ = useQuery({
    queryKey: ["ig-overview"],
    queryFn: () => apiRequest<InstagramOverviewPayload>("/api/publishing/instagram/overview"),
    refetchInterval: 10_000,
  });
  const acctsQ = useQuery({
    queryKey: ["ig-accounts"],
    queryFn: () =>
      apiRequest<{ accounts: InstagramAccountRecord[]; connections: PublishingConnection[] }>(
        "/api/publishing/instagram/accounts"
      ),
  });
  const jobsQ = useQuery({
    queryKey: ["ig-jobs"],
    queryFn: () => apiRequest<{ items: InstagramReelJob[] }>("/api/publishing/instagram/jobs?limit=100"),
    refetchInterval: 5_000,
  });
  const templatesQ = useQuery({
    queryKey: ["ig-templates"],
    queryFn: () => apiRequest<{ items: PublishingMetadataTemplate[] }>("/api/publishing/instagram/templates"),
  });
  const deliveriesQ = useQuery({
    queryKey: ["ig-deliveries"],
    queryFn: () => apiRequest<{ items: TemporaryMediaDeliveryRecord[] }>("/api/publishing/instagram/media-delivery/records?limit=40"),
  });
  const clientsQ = useQuery({
    queryKey: ["clients-nav"],
    queryFn: () => apiRequest<{ items: ClientRecord[] }>("/api/clients?limit=100"),
  });
  const projectsQ = useQuery({
    queryKey: ["projects-nav"],
    queryFn: () => apiRequest<{ items: ProjectRecord[] }>("/api/projects?limit=100"),
  });
  const mediaQ = useQuery({
    queryKey: ["media-list-ig"],
    queryFn: () => apiRequest<{ items: MediaAsset[] }>("/api/media?limit=100"),
  });
  const workItemsQ = useQuery({
    queryKey: ["work-items-ig", projectId],
    queryFn: () =>
      apiRequest<{ items: ClipWorkItemSummary[] }>(
        projectId ? `/api/clip-work-items?project_id=${projectId}&limit=100` : "/api/clip-work-items?limit=100"
      ),
  });

  const refreshAll = () => {
    qc.invalidateQueries({ queryKey: ["ig-overview"] });
    qc.invalidateQueries({ queryKey: ["ig-accounts"] });
    qc.invalidateQueries({ queryKey: ["ig-jobs"] });
    qc.invalidateQueries({ queryKey: ["ig-templates"] });
    qc.invalidateQueries({ queryKey: ["ig-deliveries"] });
  };

  const parsedHashtags = useMemo(
    () =>
      hashtagsText
        .split(/[\s,]+/)
        .map((t) => t.trim().replace(/^#+/, ""))
        .filter(Boolean)
        .map((t) => `#${t}`),
    [hashtagsText]
  );

  const previewText = useMemo(() => {
    const existing = caption.toLowerCase();
    const extra = parsedHashtags.filter((h) => !existing.includes(h.toLowerCase()));
    if (!extra.length) return caption.trim();
    return caption.trim() ? `${caption.trim()}\n\n${extra.join(" ")}` : extra.join(" ");
  }, [caption, parsedHashtags]);

  const totalTags = useMemo(() => countHashtags(previewText), [previewText]);

  const oauthStartMut = useMutation({
    mutationFn: () =>
      apiRequest<{ authorization_url: string }>("/api/publishing/instagram/oauth/start", {
        method: "POST",
        body: { client_id: connClientId || null, connection_label: connLabel },
      }),
    onSuccess: (res) => {
      setErrMsg(null);
      setStatusMsg("Opening Meta Instagram Login authorization in a new tab…");
      window.open(res.authorization_url, "_blank", "noopener,noreferrer");
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const refreshAcctMut = useMutation({
    mutationFn: (id: string) => apiRequest(`/api/publishing/instagram/accounts/${id}/refresh`, { method: "POST" }),
    onSuccess: () => {
      setStatusMsg("Instagram account metadata & professional type refreshed.");
      refreshAll();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const renameMut = useMutation({
    mutationFn: ({ id, alias }: { id: string; alias: string }) =>
      apiRequest(`/api/publishing/channels/${id}`, { method: "PATCH", body: { local_alias: alias } }),
    onSuccess: () => {
      setEditingId(null);
      setStatusMsg("Instagram account alias updated.");
      refreshAll();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const defaultMut = useMutation({
    mutationFn: (id: string) => apiRequest(`/api/publishing/channels/${id}/default`, { method: "POST" }),
    onSuccess: () => {
      setStatusMsg("Default Instagram publishing account updated.");
      refreshAll();
    },
  });

  const crossClientMut = useMutation({
    mutationFn: ({ id, allow }: { id: string; allow: boolean }) =>
      apiRequest(`/api/publishing/channels/${id}/cross-client`, {
        method: "POST",
        body: { allow_cross_client: allow },
      }),
    onSuccess: () => {
      setStatusMsg("Cross-client Instagram access policy updated.");
      refreshAll();
    },
  });

  const disconnectMut = useMutation({
    mutationFn: (id: string) =>
      apiRequest<{ user_action: string }>(`/api/publishing/instagram/connections/${id}/disconnect`, {
        method: "POST",
      }),
    onSuccess: (res) => {
      setDisconnectTarget(null);
      setStatusMsg(res.user_action || "Instagram account disconnected locally.");
      refreshAll();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const validateMut = useMutation({
    mutationFn: () =>
      apiRequest<PrePublishValidationReport & { spec_version?: string }>("/api/publishing/instagram/validate", {
        method: "POST",
        body: {
          account_id: accountId,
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
      apiRequest<{ caption: string; hashtags: string[]; source: string; note: string }>(
        "/api/publishing/instagram/caption/suggest",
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
      if (res.caption) setCaption(res.caption);
      if (res.hashtags?.length) setHashtagsText(res.hashtags.join(" "));
      setStatusMsg(`Caption draft populated (${res.source}). ${res.note}`);
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const createJobMut = useMutation({
    mutationFn: () =>
      apiRequest<{ job: InstagramReelJob; created: boolean }>("/api/publishing/instagram/jobs", {
        method: "POST",
        body: {
          account_id: accountId,
          media_asset_id: mediaAssetId,
          project_id: projectId || null,
          work_item_id: workItemId || null,
          allow_long_form: allowLongForm,
          prepare_now: true,
          metadata: {
            caption,
            hashtags: parsedHashtags,
            share_to_feed: shareToFeed,
            cover_url: coverUrl.trim() || null,
          },
        },
      }),
    onSuccess: (res) => {
      setErrMsg(null);
      setStatusMsg(
        res.created
          ? `Reel job created (${res.job.status}). Public posting requires explicit human confirmation once container processing finishes.`
          : "Duplicate prevented — returned existing Reel job."
      );
      setTab("queue");
      refreshAll();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const jobActionMut = useMutation({
    mutationFn: ({ id, action }: { id: string; action: "prepare" | "status" | "poll-async" | "retry" | "cancel" }) =>
      apiRequest(`/api/publishing/instagram/jobs/${id}/${action}`, { method: "POST" }),
    onSuccess: () => {
      setErrMsg(null);
      refreshAll();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const publishMut = useMutation({
    mutationFn: (jobId: string) =>
      apiRequest(`/api/publishing/instagram/jobs/${jobId}/publish`, {
        method: "POST",
        body: {
          public_publish_confirmed: confirmPublic,
          authorization_basis_confirmed: confirmAuthBasis,
        },
      }),
    onSuccess: () => {
      setPublishModalJob(null);
      setConfirmPublic(false);
      setConfirmAuthBasis(false);
      setStatusMsg("Reel published to Instagram!");
      setTab("history");
      refreshAll();
    },
    onError: (err) => {
      setPublishModalJob(null);
      setErrMsg((err as Error).message);
    },
  });

  const createTplMut = useMutation({
    mutationFn: () =>
      apiRequest("/api/publishing/instagram/templates", {
        method: "POST",
        body: {
          name: tplName,
          caption_template: tplCaption,
          hashtags: tplTags.split(/[\s,]+/).filter(Boolean),
        },
      }),
    onSuccess: () => {
      setTplName("");
      setTplCaption("");
      setTplTags("");
      setStatusMsg("Instagram caption template saved.");
      refreshAll();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const deleteTplMut = useMutation({
    mutationFn: (id: string) => apiRequest(`/api/publishing/templates/${id}`, { method: "DELETE" }),
    onSuccess: refreshAll,
  });

  const cleanupDelivMut = useMutation({
    mutationFn: (id: string) => apiRequest(`/api/publishing/instagram/media-delivery/${id}/cleanup`, { method: "POST" }),
    onSuccess: refreshAll,
  });

  const ov = overviewQ.data;
  const counts = ov?.counts;
  const oauthCfg = ov?.oauth_config;
  const deliveryDiag = oauthCfg?.media_delivery;
  const accounts = acctsQ.data?.accounts ?? [];
  const connections = acctsQ.data?.connections ?? [];
  const jobs = jobsQ.data?.items ?? [];
  const queueJobs = jobs.filter((j) =>
    ["pending", "validating_media", "preparing_media_delivery", "creating_container", "processing_container", "ready_to_publish", "awaiting_approval", "publishing", "needs_attention"].includes(j.status)
  );
  const historyJobs = jobs.filter((j) => ["published", "failed", "cancelled", "expired"].includes(j.status));
  const approvedWorkItems = (workItemsQ.data?.items ?? []).filter((w) => ["approved", "delivery_ready", "delivered"].includes(w.status));

  return (
    <div className="stack-md">
      {errMsg ? <ErrorBanner message={errMsg} onRetry={() => setErrMsg(null)} /> : null}
      {statusMsg ? (
        <div className="banner banner-ok" role="status">
          <CheckCircle2 size={16} aria-hidden="true" />
          <span style={{ flex: 1 }}>{statusMsg}</span>
        </div>
      ) : null}

      <div className="row-between" style={{ flexWrap: "wrap", gap: 8 }}>
        <div className="row-gap" role="tablist" aria-label="Instagram publishing sections" style={{ flexWrap: "wrap" }}>
          {([
            ["overview", "Overview"],
            ["accounts", `Instagram Accounts (${accounts.length})`],
            ["new", "New Reel"],
            ["queue", `Queue & Containers (${queueJobs.length})`],
            ["history", `History (${historyJobs.length})`],
            ["delivery", "Templates & Delivery"],
          ] as Array<[IgTab, string]>).map(([id, label]) => (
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
        <button type="button" className="btn btn-sm" onClick={refreshAll}>
          <RefreshCw size={14} aria-hidden="true" />
          Refresh
        </button>
      </div>

      {deliveryDiag && !deliveryDiag.configured ? (
        <div className="banner banner-warn" role="status">
          <AlertTriangle size={16} aria-hidden="true" />
          <div style={{ flex: 1, fontSize: 13 }}>
            <strong>{deliveryDiag.status}:</strong> {deliveryDiag.detail}
          </div>
        </div>
      ) : null}

      {tab === "overview" ? (
        <div className="stack-md">
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(150px, 1fr))", gap: 12 }}>
            {[
              ["Connected Accounts", counts?.connected_accounts ?? 0],
              ["Pending Reels", counts?.pending_reels ?? 0],
              ["Processing Containers", counts?.processing_containers ?? 0],
              ["Ready to Publish", counts?.ready_to_publish ?? 0],
              ["Published Reels", counts?.published_reels ?? 0],
              ["Failed / Attention", counts?.failed_jobs ?? 0],
            ].map(([label, val]) => (
              <div key={String(label)} className="card" style={{ padding: 14 }}>
                <div className="muted" style={{ fontSize: 12 }}>{label}</div>
                <div style={{ fontSize: 26, fontWeight: 700, marginTop: 4 }}>{val}</div>
              </div>
            ))}
          </div>

          <section className="card stack-sm">
            <div className="card-header">
              <h2>Instagram Login API Guardrails &amp; Spec Baseline ({ov?.specs.spec_version ?? "2026.1"})</h2>
              <StatusBadge status={oauthCfg?.configured ? "ok" : "warning"} label={oauthCfg?.configured ? "Meta OAuth Ready" : "Meta OAuth Not Configured"} />
            </div>
            <ul className="muted" style={{ margin: 0, paddingLeft: 18, fontSize: 13, lineHeight: 1.7 }}>
              <li>Primary auth: <strong>Instagram API with Instagram Login</strong> (Business &amp; Creator accounts; no Facebook Page required; personal accounts rejected).</li>
              <li><strong>No private/unlisted upload mode:</strong> Creating a container does NOT publish. Public posting requires explicit human confirmation (<span className="mono">{ov?.policy}</span>).</li>
              <li><strong>Native scheduling unsupported:</strong> This API exposes no <span className="mono">publishAt</span> parameter; unified cross-platform scheduling belongs in Phase 16.</li>
              <li>Specs: MP4/MOV, H.264/HEVC, AAC (48 kHz recommended), {ov?.specs.fps_range?.[0]}–{ov?.specs.fps_range?.[1]} fps, {ov?.specs.duration_min_sec}s–{ov?.specs.duration_max_sec}s (90s feed warn), max {formatBytes(ov?.specs.max_file_size_bytes ?? 1_073_741_824)}.</li>
            </ul>
          </section>
        </div>
      ) : null}

      {tab === "accounts" ? (
        <div className="stack-md">
          {oauthCfg && !oauthCfg.configured ? (
            <div className="banner banner-warn" role="status">
              <div className="stack-sm" style={{ flex: 1, fontSize: 13 }}>
                <strong>Meta OAuth Credentials Not Configured</strong>
                <div>
                  Set <span className="mono">{oauthCfg.app_id_env}</span>, <span className="mono">{oauthCfg.app_secret_env}</span>, and exact <span className="mono">{oauthCfg.redirect_uri_env}</span> in <span className="mono">.env</span>. See <span className="mono">docs/INSTAGRAM_PUBLISHING_SETUP.md</span> for Meta App setup, Tester roles, and App Review guidance.
                </div>
              </div>
            </div>
          ) : null}

          <section className="card stack-sm">
            <div className="card-header">
              <h2>Connect Instagram Professional Account</h2>
              <span className="badge badge-neutral">Instagram Login ({oauthCfg?.graph_api_version ?? "v22.0"})</span>
            </div>
            <div className="row-gap" style={{ flexWrap: "wrap" }}>
              <div className="form-field" style={{ minWidth: 220 }}>
                <label htmlFor="ig-conn-client">Client ownership (isolation)</label>
                <select id="ig-conn-client" value={connClientId} onChange={(e) => setConnClientId(e.target.value)}>
                  <option value="">Studio / Unassigned</option>
                  {(clientsQ.data?.items ?? []).map((c) => (
                    <option key={c.id} value={c.id}>{c.display_name}</option>
                  ))}
                </select>
              </div>
              <div className="form-field" style={{ minWidth: 220, flex: 1 }}>
                <label htmlFor="ig-conn-label">Local connection label (optional)</label>
                <input id="ig-conn-label" value={connLabel} onChange={(e) => setConnLabel(e.target.value)} placeholder="e.g. Client Gaming Reels" />
              </div>
              <button
                type="button"
                className="btn btn-primary"
                disabled={!oauthCfg?.configured || oauthStartMut.isPending}
                onClick={() => oauthStartMut.mutate()}
              >
                <Link2 size={14} aria-hidden="true" />
                Connect Instagram Account
                <ExternalLink size={12} aria-hidden="true" />
              </button>
            </div>
            <div className="muted" style={{ fontSize: 12 }}>
              Requested scopes: <span className="mono">{(oauthCfg?.scopes ?? []).join(", ")}</span>. Tokens encrypted locally via <span className="mono">{oauthCfg?.cipher_scheme ?? "win32_dpapi_v1"}</span>.
            </div>
          </section>

          <section className="card stack-sm">
            <div className="card-header"><h2>Connected Accounts ({accounts.length})</h2></div>
            {accounts.length === 0 ? (
              <EmptyState
                icon={<Instagram size={32} />}
                title="No Instagram accounts connected"
                description="Connect a Business or Creator Instagram account via official Meta Instagram Login. Personal consumer accounts are not supported by Meta's publishing API."
              />
            ) : (
              <div className="stack-sm">
                {accounts.map((acct) => (
                  <div key={acct.id} className="card" style={{ padding: 14, display: "flex", flexDirection: "column", gap: 8 }}>
                    <div className="row-between" style={{ flexWrap: "wrap", gap: 10 }}>
                      <div className="row-gap" style={{ gap: 12 }}>
                        <div
                          aria-hidden="true"
                          style={{
                            width: 42, height: 42, borderRadius: 10,
                            background: "var(--surface-3, #243040)", border: "1px solid var(--border-subtle)",
                            display: "grid", placeItems: "center", fontWeight: 700,
                          }}
                        >
                          {initials(acct.handle || acct.local_alias)}
                        </div>
                        <div>
                          <div className="row-gap" style={{ gap: 8, flexWrap: "wrap" }}>
                            {editingId === acct.id ? (
                              <>
                                <input className="inline-input" style={{ width: 180 }} value={aliasDraft} onChange={(e) => setAliasDraft(e.target.value)} aria-label="Local account alias" />
                                <button type="button" className="btn btn-sm btn-primary" onClick={() => renameMut.mutate({ id: acct.id, alias: aliasDraft.trim() })}>Save</button>
                                <button type="button" className="btn btn-sm" onClick={() => setEditingId(null)}>Cancel</button>
                              </>
                            ) : (
                              <>
                                <strong>{acct.local_alias}</strong>
                                {acct.account_type ? <span className="badge badge-info">{acct.account_type}</span> : null}
                                {acct.is_default ? <span className="badge badge-neutral">Default</span> : null}
                                <StatusBadge status={acct.status} />
                              </>
                            )}
                          </div>
                          <div className="muted" style={{ fontSize: 12 }}>
                            @{acct.handle || "unknown"} · ID <span className="mono">{acct.external_channel_id}</span> · Auth: {acct.auth_mode}
                          </div>
                        </div>
                      </div>
                      <div className="row-gap" style={{ flexWrap: "wrap" }}>
                        <button type="button" className="btn btn-sm" onClick={() => { setEditingId(acct.id); setAliasDraft(acct.local_alias); }}>Rename</button>
                        {!acct.is_default ? <button type="button" className="btn btn-sm" onClick={() => defaultMut.mutate(acct.id)}>Set Default</button> : null}
                        <button type="button" className="btn btn-sm" onClick={() => refreshAcctMut.mutate(acct.id)}>Refresh</button>
                      </div>
                    </div>
                    <div className="row-between muted" style={{ fontSize: 12, flexWrap: "wrap", gap: 8 }}>
                      <div className="row-gap" style={{ gap: 14, flexWrap: "wrap" }}>
                        <span>Followers: <strong>{acct.subscriber_count ?? "—"}</strong></span>
                        <span>Posts: <strong>{acct.video_count ?? "—"}</strong></span>
                        <span>Token expires: <strong>{acct.token_expires_at ? formatDateTime(acct.token_expires_at) : "—"}</strong></span>
                      </div>
                      <label style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                        <input type="checkbox" checked={acct.allow_cross_client} onChange={(e) => crossClientMut.mutate({ id: acct.id, allow: e.target.checked })} />
                        Allow cross-client Reels
                      </label>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </section>

          {connections.length > 0 ? (
            <section className="card stack-sm">
              <div className="card-header"><h2>Meta OAuth Connections</h2></div>
              <div className="table-wrapper">
                <table className="data-table">
                  <thead><tr><th scope="col">Label</th><th scope="col">Account</th><th scope="col">Status</th><th scope="col">Actions</th></tr></thead>
                  <tbody>
                    {connections.map((cn) => (
                      <tr key={cn.id}>
                        <td>{cn.connection_label}</td>
                        <td>{cn.account_hint}</td>
                        <td><StatusBadge status={cn.status} /></td>
                        <td>
                          <div className="row-gap">
                            <button type="button" className="btn btn-sm" disabled={!oauthCfg?.configured} onClick={() => oauthStartMut.mutate()}>Reauthorize</button>
                            {cn.status !== "disconnected" ? (
                              <button type="button" className="btn btn-sm btn-danger" onClick={() => setDisconnectTarget(cn)}>
                                <Unlink size={13} aria-hidden="true" /> Disconnect
                              </button>
                            ) : null}
                          </div>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          ) : null}
        </div>
      ) : null}

      {tab === "new" ? (
        <section className="card stack-md">
          <div className="card-header">
            <h2>Prepare New Instagram Reel</h2>
            <span className="badge badge-neutral">Stage → Container → Human Confirm → Publish</span>
          </div>

          <div className="row-gap" style={{ flexWrap: "wrap" }}>
            <div className="form-field" style={{ flex: 1, minWidth: 220 }}>
              <label htmlFor="ig-acct">Destination Instagram Account</label>
              <select id="ig-acct" value={accountId} onChange={(e) => { setAccountId(e.target.value); setValidation(null); }}>
                <option value="">Select professional account…</option>
                {accounts.map((a) => (
                  <option key={a.id} value={a.id}>@{a.handle || a.local_alias} ({a.account_type || a.status})</option>
                ))}
              </select>
            </div>
            <div className="form-field" style={{ flex: 1, minWidth: 200 }}>
              <label htmlFor="ig-proj">Project (optional)</label>
              <select id="ig-proj" value={projectId} onChange={(e) => { setProjectId(e.target.value); setValidation(null); }}>
                <option value="">None</option>
                {(projectsQ.data?.items ?? []).map((p) => (
                  <option key={p.id} value={p.id}>{p.name}</option>
                ))}
              </select>
            </div>
          </div>

          <div className="row-gap" style={{ flexWrap: "wrap" }}>
            <div className="form-field" style={{ flex: 1, minWidth: 240 }}>
              <label htmlFor="ig-media">Media Asset</label>
              <select id="ig-media" value={mediaAssetId} onChange={(e) => { setMediaAssetId(e.target.value); setValidation(null); }}>
                <option value="">Select media asset…</option>
                {(mediaQ.data?.items ?? []).map((m) => (
                  <option key={m.id} value={m.id}>{m.original_filename}</option>
                ))}
              </select>
            </div>
            <div className="form-field" style={{ flex: 1, minWidth: 240 }}>
              <label htmlFor="ig-wi">Approved Clip Work Item (recommended)</label>
              <select
                id="ig-wi"
                value={workItemId}
                onChange={(e) => {
                  const id = e.target.value;
                  setWorkItemId(id);
                  const wi = approvedWorkItems.find((w) => w.id === id);
                  if (wi) {
                    setMediaAssetId(wi.media_asset_id);
                    if (!caption) setCaption(wi.title);
                  }
                  setValidation(null);
                }}
              >
                <option value="">None (requires explicit operator auth checkbox)</option>
                {approvedWorkItems.map((w) => (
                  <option key={w.id} value={w.id}>{w.title} ({w.status})</option>
                ))}
              </select>
            </div>
          </div>

          <div className="row-between" style={{ flexWrap: "wrap", gap: 8 }}>
            <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 13 }}>
              <input type="checkbox" checked={allowLongForm} onChange={(e) => setAllowLongForm(e.target.checked)} />
              Authorize direct Media Library asset (no clip work item selected)
            </label>
            <button type="button" className="btn btn-sm" disabled={!accountId || !mediaAssetId || validateMut.isPending} onClick={() => validateMut.mutate()}>
              <ShieldCheck size={14} aria-hidden="true" />
              {validateMut.isPending ? "Validating…" : "Validate Reels Specs"}
            </button>
          </div>

          {validation ? (
            <div className="card" style={{ padding: 12, borderColor: validation.ready ? "#34d399" : "#f87171" }}>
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

          <div className="row-between" style={{ flexWrap: "wrap", gap: 8 }}>
            <h3 style={{ margin: 0 }}>Reel Caption &amp; Hashtags (Unicode / Hindi / Hinglish / Emoji)</h3>
            <div className="row-gap">
              <select className="inline-select" style={{ width: 170 }} value={templateId} onChange={(e) => setTemplateId(e.target.value)} aria-label="Caption template">
                <option value="">No template</option>
                {(templatesQ.data?.items ?? []).map((t) => (
                  <option key={t.id} value={t.id}>{t.name}</option>
                ))}
              </select>
              <button type="button" className="btn btn-sm" disabled={!mediaAssetId} onClick={() => suggestMut.mutate(false)}>Apply Template</button>
              <button type="button" className="btn btn-sm" disabled={!mediaAssetId} onClick={() => suggestMut.mutate(true)}>
                <Sparkles size={13} aria-hidden="true" /> Local AI Draft
              </button>
            </div>
          </div>

          <div className="form-field">
            <label htmlFor="ig-caption">Caption ({previewText.length}/2200 chars · {totalTags}/30 hashtags)</label>
            <textarea id="ig-caption" rows={4} maxLength={2200} value={caption} onChange={(e) => setCaption(e.target.value)} placeholder="Write your Reel caption (Hindi, Hinglish, line breaks, emoji supported)…" />
          </div>
          <div className="row-gap" style={{ flexWrap: "wrap" }}>
            <div className="form-field" style={{ flex: 2, minWidth: 220 }}>
              <label htmlFor="ig-tags">Hashtags (space or comma separated)</label>
              <input id="ig-tags" value={hashtagsText} onChange={(e) => setHashtagsText(e.target.value)} placeholder="reels gaming हिंदी" />
            </div>
            <div className="form-field" style={{ flex: 1, minWidth: 220 }}>
              <label htmlFor="ig-cover">Cover Image HTTPS URL (optional)</label>
              <input id="ig-cover" value={coverUrl} onChange={(e) => setCoverUrl(e.target.value)} placeholder="https://..." />
            </div>
          </div>
          <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 13 }}>
            <input type="checkbox" checked={shareToFeed} onChange={(e) => setShareToFeed(e.target.checked)} />
            Also share Reel to main profile feed (<span className="mono">share_to_feed</span>)
          </label>

          {previewText ? (
            <div className="card" style={{ padding: 12 }}>
              <div className="muted" style={{ fontSize: 11, marginBottom: 4 }}>CAPTION PREVIEW</div>
              <pre style={{ margin: 0, whiteSpace: "pre-wrap", fontFamily: "inherit", fontSize: 13 }}>{previewText}</pre>
            </div>
          ) : null}

          <div className="row-between" style={{ flexWrap: "wrap", gap: 8 }}>
            <span className="muted" style={{ fontSize: 12 }}>
              Creates container only. Public posting requires a separate human confirmation step once Meta finishes processing.
            </span>
            <button
              type="button"
              className="btn btn-primary"
              disabled={!accountId || !mediaAssetId || createJobMut.isPending}
              onClick={() => createJobMut.mutate()}
            >
              <Send size={14} aria-hidden="true" />
              {createJobMut.isPending ? "Preparing Container…" : "Prepare Media Container"}
            </button>
          </div>
        </section>
      ) : null}

      {tab === "queue" ? (
        <section className="card stack-sm">
          <div className="card-header"><h2>Reels Queue &amp; Containers</h2></div>
          {queueJobs.length === 0 ? (
            <EmptyState
              icon={<Instagram size={30} />}
              title="No active Reels containers"
              description="Prepared Reels progress through media staging, container creation, processing status checks, and explicit human-confirmed publishing."
              action={<button type="button" className="btn btn-primary btn-sm" onClick={() => setTab("new")}>Prepare New Reel</button>}
            />
          ) : (
            <div className="stack-sm">
              {queueJobs.map((j) => (
                <div key={j.id} className="card" style={{ padding: 14 }}>
                  <div className="row-between" style={{ flexWrap: "wrap", gap: 8 }}>
                    <div>
                      <strong>{(j.metadata.caption || "Instagram Reel").slice(0, 72)}</strong>
                      <div className="muted" style={{ fontSize: 12 }}>
                        Account: @{j.channel_handle || j.channel_name} · Container: <span className="mono">{j.container_id || "—"}</span>
                        {j.container_status_code ? ` (${j.container_status_code}, polls=${j.container_poll_count})` : ""}
                      </div>
                    </div>
                    <div className="row-gap" style={{ flexWrap: "wrap" }}>
                      <StatusBadge status={j.status} />
                      {j.status === "validating_media" ? (
                        <button type="button" className="btn btn-sm btn-primary" onClick={() => jobActionMut.mutate({ id: j.id, action: "prepare" })}>Prepare</button>
                      ) : null}
                      {j.status === "processing_container" ? (
                        <>
                          <button type="button" className="btn btn-sm" onClick={() => jobActionMut.mutate({ id: j.id, action: "status" })}>Check Status</button>
                          <button type="button" className="btn btn-sm" onClick={() => jobActionMut.mutate({ id: j.id, action: "poll-async" })}>Auto-Poll</button>
                        </>
                      ) : null}
                      {["ready_to_publish", "awaiting_approval"].includes(j.status) ? (
                        <button
                          type="button"
                          className="btn btn-sm btn-primary"
                          onClick={() => {
                            setConfirmPublic(false);
                            setConfirmAuthBasis(false);
                            setPublishModalJob(j);
                          }}
                        >
                          Confirm &amp; Publish Publicly
                        </button>
                      ) : null}
                      {["needs_attention", "failed"].includes(j.status) ? (
                        <button type="button" className="btn btn-sm" onClick={() => jobActionMut.mutate({ id: j.id, action: "retry" })}>Retry / Reconcile</button>
                      ) : null}
                      <button type="button" className="btn btn-sm" onClick={() => jobActionMut.mutate({ id: j.id, action: "cancel" })}>
                        <XCircle size={13} aria-hidden="true" /> Cancel
                      </button>
                    </div>
                  </div>
                  {j.error_message ? (
                    <div style={{ fontSize: 12, marginTop: 6, color: "#f87171" }}>
                      {j.error_message} {j.recommended_action ? `— ${j.recommended_action}` : ""}
                    </div>
                  ) : null}
                </div>
              ))}
            </div>
          )}
        </section>
      ) : null}

      {tab === "history" ? (
        <section className="card stack-sm">
          <div className="card-header"><h2>Instagram Publishing History</h2></div>
          {historyJobs.length === 0 ? (
            <p className="muted">No published, failed, expired, or cancelled Reels yet.</p>
          ) : (
            <div className="table-wrapper">
              <table className="data-table">
                <thead><tr><th scope="col">Caption</th><th scope="col">Account</th><th scope="col">Reel ID</th><th scope="col">Status</th><th scope="col">Date</th><th scope="col">Link</th></tr></thead>
                <tbody>
                  {historyJobs.map((j) => (
                    <tr key={j.id}>
                      <td>{(j.metadata.caption || "—").slice(0, 70)}</td>
                      <td>@{j.channel_handle || j.channel_name}</td>
                      <td className="mono">{j.external_video_id || "—"}</td>
                      <td><StatusBadge status={j.status} /></td>
                      <td>{formatDateTime(j.published_at || j.updated_at)}</td>
                      <td>
                        {j.external_video_url || j.container_permalink ? (
                          <a href={j.external_video_url || j.container_permalink || "#"} target="_blank" rel="noopener noreferrer" className="btn btn-sm">
                            View <ExternalLink size={12} aria-hidden="true" />
                          </a>
                        ) : "—"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      ) : null}

      {tab === "delivery" ? (
        <div className="stack-md">
          <section className="card stack-sm">
            <div className="card-header"><h2>Instagram Caption Templates</h2></div>
            <div className="row-gap" style={{ flexWrap: "wrap" }}>
              <input className="inline-input" style={{ minWidth: 180 }} placeholder="Template name" value={tplName} onChange={(e) => setTplName(e.target.value)} />
              <input className="inline-input" style={{ flex: 1, minWidth: 220 }} placeholder="Hashtags (space/comma separated)" value={tplTags} onChange={(e) => setTplTags(e.target.value)} />
              <button type="button" className="btn btn-primary btn-sm" disabled={!tplName.trim()} onClick={() => createTplMut.mutate()}>Save Template</button>
            </div>
            <textarea rows={2} placeholder="Caption template (supports {{title}}, {{project}}, {{client}})" value={tplCaption} onChange={(e) => setTplCaption(e.target.value)} />
            {(templatesQ.data?.items ?? []).length > 0 ? (
              <div className="table-wrapper">
                <table className="data-table">
                  <thead><tr><th scope="col">Name</th><th scope="col">Hashtags</th><th scope="col">Actions</th></tr></thead>
                  <tbody>
                    {(templatesQ.data?.items ?? []).map((t) => (
                      <tr key={t.id}>
                        <td><strong>{t.name}</strong></td>
                        <td>{t.tags.join(", ") || "—"}</td>
                        <td><button type="button" className="btn btn-sm btn-danger" onClick={() => deleteTplMut.mutate(t.id)}><Trash2 size={13} aria-hidden="true" /></button></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : null}
          </section>

          <section className="card stack-sm">
            <div className="card-header"><h2>Temporary Media Delivery Diagnostics</h2></div>
            <div style={{ fontSize: 13 }}>
              Mode: <strong className="mono">{deliveryDiag?.mode}</strong> · Status: <StatusBadge status={deliveryDiag?.configured ? "ok" : "warning"} label={deliveryDiag?.status || "UNKNOWN"} />
            </div>
            <p className="muted" style={{ fontSize: 12, margin: 0 }}>{deliveryDiag?.detail}</p>
            {(deliveriesQ.data?.items ?? []).length > 0 ? (
              <div className="table-wrapper">
                <table className="data-table">
                  <thead><tr><th scope="col">Mode</th><th scope="col">Status</th><th scope="col">Accesses</th><th scope="col">Redacted URL</th><th scope="col">Cleanup</th></tr></thead>
                  <tbody>
                    {(deliveriesQ.data?.items ?? []).map((d) => (
                      <tr key={d.id}>
                        <td className="mono">{d.delivery_mode}</td>
                        <td><StatusBadge status={d.status} /></td>
                        <td>{d.access_count}</td>
                        <td className="mono" style={{ fontSize: 11 }}>{d.public_url_redacted}</td>
                        <td>
                          {["staged", "serving"].includes(d.status) ? (
                            <button type="button" className="btn btn-sm" onClick={() => cleanupDelivMut.mutate(d.id)}>Clean Now</button>
                          ) : "Done"}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : null}
          </section>
        </div>
      ) : null}

      <ModalDialog
        open={Boolean(publishModalJob)}
        title="Confirm Public Instagram Reel Publication"
        onClose={() => setPublishModalJob(null)}
        footer={
          <div className="row-gap">
            <button type="button" className="btn" onClick={() => setPublishModalJob(null)}>Cancel</button>
            <button
              type="button"
              className="btn btn-danger"
              disabled={!confirmPublic || !confirmAuthBasis || publishMut.isPending}
              onClick={() => publishModalJob && publishMut.mutate(publishModalJob.id)}
            >
              {publishMut.isPending ? "Publishing…" : "Publish Reel Publicly"}
            </button>
          </div>
        }
      >
        {publishModalJob ? (
          <div className="stack-sm" style={{ fontSize: 13 }}>
            <div className="banner banner-warn">
              <AlertTriangle size={16} aria-hidden="true" />
              <span>Instagram Reels has no private upload mode. Publishing makes this Reel immediately visible on the account.</span>
            </div>
            <div><strong>Account:</strong> @{publishModalJob.channel_handle || publishModalJob.channel_name} ({publishModalJob.account_type || "Professional"})</div>
            <div><strong>Share to feed:</strong> {publishModalJob.container_share_to_feed === false ? "Reels tab only" : "Yes (Reels + Profile Grid)"}</div>
            <div><strong>Container ID:</strong> <span className="mono">{publishModalJob.container_id}</span></div>
            <div className="card" style={{ padding: 10 }}>
              <div className="muted" style={{ fontSize: 11 }}>CAPTION &amp; HASHTAGS</div>
              <pre style={{ margin: "4px 0 0", whiteSpace: "pre-wrap", fontFamily: "inherit" }}>
                {publishModalJob.metadata.caption || "(empty)"}{" "}
                {(publishModalJob.metadata.hashtags ?? []).join(" ")}
              </pre>
            </div>
            <label style={{ display: "inline-flex", alignItems: "flex-start", gap: 6 }}>
              <input type="checkbox" checked={confirmPublic} onChange={(e) => setConfirmPublic(e.target.checked)} />
              I confirm this Reel should be published publicly on @{publishModalJob.channel_handle || publishModalJob.channel_name}.
            </label>
            <label style={{ display: "inline-flex", alignItems: "flex-start", gap: 6 }}>
              <input type="checkbox" checked={confirmAuthBasis} onChange={(e) => setConfirmAuthBasis(e.target.checked)} />
              I confirm I hold valid rights and client authorization to publish this media.
            </label>
          </div>
        ) : null}
      </ModalDialog>

      <ModalDialog
        open={Boolean(disconnectTarget)}
        title="Disconnect Instagram Account"
        onClose={() => setDisconnectTarget(null)}
        footer={
          <div className="row-gap">
            <button type="button" className="btn" onClick={() => setDisconnectTarget(null)}>Cancel</button>
            <button type="button" className="btn btn-danger" disabled={disconnectMut.isPending} onClick={() => disconnectTarget && disconnectMut.mutate(disconnectTarget.id)}>
              {disconnectMut.isPending ? "Disconnecting…" : "Disconnect Locally"}
            </button>
          </div>
        }
      >
        <p style={{ margin: 0, fontSize: 13 }}>
          Disconnect <strong>{disconnectTarget?.account_hint || "this Instagram account"}</strong>? Encrypted local tokens will be wiped. Because Meta's Instagram Login API exposes no remote token-revoke endpoint, you can also remove CutVera in Instagram App → Settings → Website Permissions.
        </p>
      </ModalDialog>
    </div>
  );
}
