import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  CheckCircle2,
  ExternalLink,
  Link2,
  RefreshCw,
  ShieldCheck,
  Star,
  Trash2,
  Tv,
  Unlink,
} from "lucide-react";
import { apiRequest } from "../api/client";
import type {
  ClientRecord,
  PublishingChannel,
  PublishingConnection,
  PublishingEvent,
  PublishingOverviewPayload,
} from "../api/types";
import { ModalDialog } from "../components/ModalDialog";
import { EmptyState, ErrorBanner, StatusBadge } from "../components/Primitives";
import { formatDateTime } from "../utils/format";

function channelInitials(title: string): string {
  const parts = title.trim().split(/\s+/).filter(Boolean);
  if (parts.length === 0) return "YT";
  if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
  return `${parts[0][0]}${parts[1][0]}`.toUpperCase();
}

export function YouTubeChannelsPage() {
  const qc = useQueryClient();
  const [clientId, setClientId] = useState("");
  const [connLabel, setConnLabel] = useState("");
  const [extendedScope, setExtendedScope] = useState(false);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [aliasDraft, setAliasDraft] = useState("");
  const [disconnectTarget, setDisconnectTarget] = useState<PublishingConnection | null>(null);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const [errMsg, setErrMsg] = useState<string | null>(null);

  const overviewQ = useQuery({
    queryKey: ["publishing-overview"],
    queryFn: () => apiRequest<PublishingOverviewPayload>("/api/publishing/overview"),
  });
  const clientsQ = useQuery({
    queryKey: ["clients-nav"],
    queryFn: () => apiRequest<{ items: ClientRecord[] }>("/api/clients?limit=100"),
  });
  const connectionsQ = useQuery({
    queryKey: ["publishing-connections"],
    queryFn: () => apiRequest<{ items: PublishingConnection[] }>("/api/publishing/connections"),
  });
  const channelsQ = useQuery({
    queryKey: ["publishing-channels"],
    queryFn: () => apiRequest<{ items: PublishingChannel[] }>("/api/publishing/channels"),
  });
  const eventsQ = useQuery({
    queryKey: ["publishing-events", "channels"],
    queryFn: () => apiRequest<{ items: PublishingEvent[] }>("/api/publishing/events?limit=25"),
  });

  const invalidateAll = () => {
    qc.invalidateQueries({ queryKey: ["publishing-overview"] });
    qc.invalidateQueries({ queryKey: ["publishing-connections"] });
    qc.invalidateQueries({ queryKey: ["publishing-channels"] });
    qc.invalidateQueries({ queryKey: ["publishing-events"] });
  };

  const oauthStartMut = useMutation({
    mutationFn: () =>
      apiRequest<{ authorization_url: string; redirect_uri: string }>("/api/publishing/oauth/start", {
        method: "POST",
        body: {
          client_id: clientId || null,
          connection_label: connLabel,
          include_extended_scope: extendedScope,
        },
      }),
    onSuccess: (res) => {
      setErrMsg(null);
      setStatusMsg("Opening Google OAuth 2.0 consent screen in a new tab…");
      window.open(res.authorization_url, "_blank", "noopener,noreferrer");
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const renameMut = useMutation({
    mutationFn: ({ id, alias }: { id: string; alias: string }) =>
      apiRequest<PublishingChannel>(`/api/publishing/channels/${id}`, {
        method: "PATCH",
        body: { local_alias: alias },
      }),
    onSuccess: () => {
      setEditingId(null);
      setAliasDraft("");
      setStatusMsg("Channel local alias updated.");
      invalidateAll();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const defaultMut = useMutation({
    mutationFn: (id: string) =>
      apiRequest<PublishingChannel>(`/api/publishing/channels/${id}/default`, { method: "POST" }),
    onSuccess: () => {
      setStatusMsg("Default destination channel updated.");
      invalidateAll();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const crossClientMut = useMutation({
    mutationFn: ({ id, allow }: { id: string; allow: boolean }) =>
      apiRequest<PublishingChannel>(`/api/publishing/channels/${id}/cross-client`, {
        method: "POST",
        body: { allow_cross_client: allow },
      }),
    onSuccess: () => {
      setStatusMsg("Cross-client channel access policy updated.");
      invalidateAll();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const refreshMut = useMutation({
    mutationFn: (id: string) =>
      apiRequest<PublishingChannel>(`/api/publishing/channels/${id}/refresh`, { method: "POST" }),
    onSuccess: () => {
      setStatusMsg("Channel status and permissions refreshed from YouTube API.");
      invalidateAll();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const disconnectMut = useMutation({
    mutationFn: (id: string) =>
      apiRequest<{ remote_revoked: boolean }>(`/api/publishing/connections/${id}/disconnect`, {
        method: "POST",
      }),
    onSuccess: (res) => {
      setDisconnectTarget(null);
      setStatusMsg(
        res.remote_revoked
          ? "Channel disconnected and OAuth grant revoked with Google."
          : "Channel disconnected locally. You can also revoke access in your Google Account security settings."
      );
      invalidateAll();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const oauthCfg = overviewQ.data?.oauth_config;
  const channels = channelsQ.data?.items ?? [];
  const connections = connectionsQ.data?.items ?? [];
  const events = (eventsQ.data?.items ?? []).filter((e) => e.entity_type === "connection" || e.entity_type === "channel");

  return (
    <div className="stack-md">
      <div className="page-header">
        <div>
          <h1>YouTube Channels</h1>
          <p className="page-subtitle">
            Official Google OAuth 2.0 channel connections stored locally using OS encryption ({oauthCfg?.cipher_scheme ?? "win32_dpapi_v1"}). Tokens are never exposed to the browser.
          </p>
        </div>
        <button type="button" className="btn btn-sm" onClick={invalidateAll}>
          <RefreshCw size={14} aria-hidden="true" />
          Refresh
        </button>
      </div>

      {errMsg ? <ErrorBanner message={errMsg} onRetry={() => setErrMsg(null)} /> : null}
      {statusMsg ? (
        <div className="banner banner-ok" role="status">
          <CheckCircle2 size={16} aria-hidden="true" />
          <span style={{ flex: 1 }}>{statusMsg}</span>
        </div>
      ) : null}

      {oauthCfg && !oauthCfg.configured ? (
        <div className="banner banner-warn" role="status">
          <div className="stack-sm" style={{ flex: 1 }}>
            <strong>Google OAuth 2.0 Credentials Not Configured</strong>
            <div style={{ fontSize: 13 }}>
              Add <span className="mono">{oauthCfg.client_id_env}</span> and <span className="mono">{oauthCfg.client_secret_env}</span> to{" "}
              <span className="mono">.env</span>, enable <strong>YouTube Data API v3</strong> in Google Cloud Console, and register this exact authorized redirect URI:
            </div>
            <div className="mono" style={{ fontSize: 12 }}>
              {oauthCfg.redirect_uri}
            </div>
            <div className="muted" style={{ fontSize: 12 }}>
              Configure Testing-mode test users or complete Google OAuth verification before inviting external accounts (refresh tokens in Testing mode expire after 7 days).
            </div>
          </div>
        </div>
      ) : (
        <div className="banner banner-ok" role="status">
          <ShieldCheck size={16} aria-hidden="true" />
          <span>
            OAuth client configured. Redirect URI: <span className="mono">{oauthCfg?.redirect_uri}</span>
          </span>
        </div>
      )}

      <section className="card stack-sm">
        <div className="card-header">
          <h2>Connect a YouTube Channel</h2>
          <span className="badge badge-neutral">Official OAuth 2.0 + PKCE S256</span>
        </div>
        <div className="row-gap" style={{ flexWrap: "wrap" }}>
          <div className="form-field" style={{ minWidth: 220 }}>
            <label htmlFor="yt-conn-client">Client ownership (isolation)</label>
            <select id="yt-conn-client" value={clientId} onChange={(e) => setClientId(e.target.value)}>
              <option value="">Studio / Unassigned</option>
              {(clientsQ.data?.items ?? []).map((c) => (
                <option key={c.id} value={c.id}>
                  {c.display_name}
                </option>
              ))}
            </select>
          </div>
          <div className="form-field" style={{ minWidth: 220, flex: 1 }}>
            <label htmlFor="yt-conn-label">Local connection label (optional)</label>
            <input
              id="yt-conn-label"
              value={connLabel}
              onChange={(e) => setConnLabel(e.target.value)}
              placeholder="e.g. Acme Creator Brand Account"
            />
          </div>
        </div>
        <div className="row-between" style={{ flexWrap: "wrap", gap: 10 }}>
          <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 13 }}>
            <input
              type="checkbox"
              checked={extendedScope}
              onChange={(e) => setExtendedScope(e.target.checked)}
            />
            Request extended scope (<span className="mono">youtube.force-ssl</span>) for updating existing video privacy/metadata &amp; playlists
          </label>
          <button
            type="button"
            className="btn btn-primary"
            disabled={!oauthCfg?.configured || oauthStartMut.isPending}
            onClick={() => oauthStartMut.mutate()}
          >
            <Link2 size={15} aria-hidden="true" />
            {oauthStartMut.isPending ? "Starting OAuth…" : "Connect YouTube Channel"}
            <ExternalLink size={13} aria-hidden="true" />
          </button>
        </div>
      </section>

      <section className="card stack-sm">
        <div className="card-header">
          <h2>Connected Channels ({channels.length})</h2>
        </div>
        {channels.length === 0 ? (
          <EmptyState
            icon={<Tv size={32} />}
            title="No YouTube channels connected yet"
            description="Once Google OAuth credentials are added to .env, click Connect YouTube Channel to authorize one or multiple channels (including Brand Accounts)."
          />
        ) : (
          <div className="stack-sm">
            {channels.map((ch) => (
              <div
                key={ch.id}
                className="card"
                style={{ padding: 14, display: "flex", flexDirection: "column", gap: 10 }}
              >
                <div className="row-between" style={{ flexWrap: "wrap", gap: 10 }}>
                  <div className="row-gap" style={{ gap: 12 }}>
                    <div
                      aria-hidden="true"
                      style={{
                        width: 44,
                        height: 44,
                        borderRadius: 10,
                        background: "var(--surface-3, #243040)",
                        border: "1px solid var(--border-subtle)",
                        display: "grid",
                        placeItems: "center",
                        fontWeight: 700,
                        fontSize: 15,
                      }}
                    >
                      {channelInitials(ch.official_title)}
                    </div>
                    <div>
                      <div className="row-gap" style={{ gap: 8, flexWrap: "wrap" }}>
                        {editingId === ch.id ? (
                          <>
                            <input
                              className="inline-input"
                              style={{ width: 200 }}
                              aria-label="Channel local alias"
                              value={aliasDraft}
                              onChange={(e) => setAliasDraft(e.target.value)}
                            />
                            <button
                              type="button"
                              className="btn btn-sm btn-primary"
                              disabled={!aliasDraft.trim() || renameMut.isPending}
                              onClick={() => renameMut.mutate({ id: ch.id, alias: aliasDraft.trim() })}
                            >
                              Save
                            </button>
                            <button
                              type="button"
                              className="btn btn-sm"
                              onClick={() => setEditingId(null)}
                            >
                              Cancel
                            </button>
                          </>
                        ) : (
                          <>
                            <strong style={{ fontSize: 15 }}>{ch.local_alias}</strong>
                            {ch.is_default ? <span className="badge badge-info">Default</span> : null}
                            <StatusBadge status={ch.status} />
                            <StatusBadge status={ch.connection_status} label={`Auth: ${ch.connection_status}`} />
                          </>
                        )}
                      </div>
                      <div className="muted" style={{ fontSize: 12, marginTop: 2 }}>
                        {ch.official_title} {ch.handle ? `· ${ch.handle}` : ""} · <span className="mono">{ch.external_channel_id}</span>
                      </div>
                    </div>
                  </div>
                  <div className="row-gap" style={{ flexWrap: "wrap" }}>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() => {
                        setEditingId(ch.id);
                        setAliasDraft(ch.local_alias);
                      }}
                    >
                      Rename
                    </button>
                    {!ch.is_default ? (
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={() => defaultMut.mutate(ch.id)}
                      >
                        <Star size={13} aria-hidden="true" />
                        Set Default
                      </button>
                    ) : null}
                    <button
                      type="button"
                      className="btn btn-sm"
                      disabled={refreshMut.isPending}
                      onClick={() => refreshMut.mutate(ch.id)}
                    >
                      <RefreshCw size={13} aria-hidden="true" />
                      Check Status
                    </button>
                  </div>
                </div>

                <div className="row-between muted" style={{ fontSize: 12, flexWrap: "wrap", gap: 8 }}>
                  <div className="row-gap" style={{ gap: 14, flexWrap: "wrap" }}>
                    <span>Subscribers: <strong>{ch.subscriber_count ?? "Hidden"}</strong></span>
                    <span>Videos: <strong>{ch.video_count ?? "—"}</strong></span>
                    <span>Views: <strong>{ch.view_count ?? "—"}</strong></span>
                    <span>Checked: {ch.last_checked_at ? formatDateTime(ch.last_checked_at) : "Never"}</span>
                  </div>
                  <label style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                    <input
                      type="checkbox"
                      checked={ch.allow_cross_client}
                      onChange={(e) => crossClientMut.mutate({ id: ch.id, allow: e.target.checked })}
                    />
                    Allow cross-client uploads
                  </label>
                </div>

                <div className="muted" style={{ fontSize: 11 }}>
                  Granted scopes: <span className="mono">{ch.granted_scopes.join(", ") || "none"}</span>
                </div>
              </div>
            ))}
          </div>
        )}
      </section>

      {connections.length > 0 ? (
        <section className="card stack-sm">
          <div className="card-header">
            <h2>OAuth Connections ({connections.length})</h2>
          </div>
          <div className="table-wrapper" role="region" aria-label="OAuth connections" tabIndex={0}>
            <table className="data-table">
              <thead>
                <tr>
                  <th scope="col">Label</th>
                  <th scope="col">Account Hint</th>
                  <th scope="col">Vault Scheme</th>
                  <th scope="col">Refresh Token</th>
                  <th scope="col">Status</th>
                  <th scope="col">Last Checked</th>
                  <th scope="col">Actions</th>
                </tr>
              </thead>
              <tbody>
                {connections.map((cn) => (
                  <tr key={cn.id}>
                    <td><strong>{cn.connection_label || "YouTube Account"}</strong></td>
                    <td>{cn.account_hint || "—"}</td>
                    <td className="mono">{cn.cipher_scheme}</td>
                    <td>{cn.has_refresh_token ? "Stored (Encrypted)" : "Missing"}</td>
                    <td><StatusBadge status={cn.status} /></td>
                    <td>{cn.last_checked_at ? formatDateTime(cn.last_checked_at) : "—"}</td>
                    <td>
                      <div className="row-gap">
                        <button
                          type="button"
                          className="btn btn-sm"
                          disabled={!oauthCfg?.configured}
                          onClick={() => oauthStartMut.mutate()}
                        >
                          Reauthorize
                        </button>
                        {cn.status !== "disconnected" ? (
                          <button
                            type="button"
                            className="btn btn-sm btn-danger"
                            onClick={() => setDisconnectTarget(cn)}
                          >
                            <Unlink size={13} aria-hidden="true" />
                            Disconnect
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

      {events.length > 0 ? (
        <section className="card stack-sm">
          <div className="card-header"><h2>Connection Audit Events</h2></div>
          <div className="table-wrapper">
            <table className="data-table">
              <thead>
                <tr>
                  <th scope="col">Time</th>
                  <th scope="col">Event</th>
                  <th scope="col">Message</th>
                </tr>
              </thead>
              <tbody>
                {events.map((ev) => (
                  <tr key={ev.id}>
                    <td>{formatDateTime(ev.created_at)}</td>
                    <td className="mono">{ev.event_type}</td>
                    <td>{ev.message}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      ) : null}

      <ModalDialog
        open={Boolean(disconnectTarget)}
        title="Disconnect YouTube Connection"
        onClose={() => setDisconnectTarget(null)}
        footer={
          <div className="row-gap">
            <button type="button" className="btn" onClick={() => setDisconnectTarget(null)}>
              Cancel
            </button>
            <button
              type="button"
              className="btn btn-danger"
              disabled={disconnectMut.isPending}
              onClick={() => disconnectTarget && disconnectMut.mutate(disconnectTarget.id)}
            >
              <Trash2 size={14} aria-hidden="true" />
              {disconnectMut.isPending ? "Disconnecting…" : "Disconnect & Revoke"}
            </button>
          </div>
        }
      >
        <p>
          Disconnect <strong>{disconnectTarget?.connection_label || "this YouTube account"}</strong>? CutVera will clear locally encrypted tokens and attempt to revoke the OAuth grant with Google. Existing YouTube videos remain untouched.
        </p>
      </ModalDialog>
    </div>
  );
}
