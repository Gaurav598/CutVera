import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Archive, CheckCircle2, ShieldAlert, ShieldCheck, Trash2 } from "lucide-react";
import { apiRequest } from "../api/client";
import type { ClientRecord } from "../api/types";
import { ErrorBanner, StatusBadge } from "./Primitives";
import { formatBytes, formatDateTime } from "../utils/format";

interface HardeningDiag {
  checked_at: string;
  system_health: {
    app_version: string;
    schema_version: number;
    db_size_bytes: number;
    wal_size_bytes: number;
    free_disk_bytes: number;
    loopback_bind: string;
    ffmpeg_configured: boolean;
  };
  processing_health: {
    active_acquisitions: number;
    pending_backend_jobs: number;
    failed_backend_jobs: number;
    active_renders: number;
    publishing_queue_depth: number;
  };
  integration_health: {
    obs_password_configured: boolean;
    youtube_oauth_configured: boolean;
    youtube_connected_accounts: number;
    instagram_oauth_configured: boolean;
    instagram_connected_accounts: number;
    auto_analytics_sync_enabled_accounts: number;
    api_compatibility: {
      meta_instagram: {
        configured_version: string;
        configured_version_status: string;
        configured_available_until: string;
        supported_matrix: Array<{ version: string; released: string; available_until: string; status: string }>;
      };
    };
  };
  recovery_health: {
    recovery_required_sessions: number;
    incomplete_uploads: number;
    expired_instagram_containers: number;
    stale_or_pending_youtube_lifecycle: number;
    last_backup_at: string | null;
    last_backup_status: string;
  };
}

export function HardeningPanel() {
  const qc = useQueryClient();
  const [okMsg, setOkMsg] = useState<string | null>(null);
  const [errMsg, setErrMsg] = useState<string | null>(null);
  const [clientId, setClientId] = useState("");
  const [preview, setPreview] = useState<{ display_name: string; associated: Record<string, number>; consequences: string[]; blocked_by_active_capture: boolean } | null>(null);

  const diagQ = useQuery({
    queryKey: ["hardening-diagnostics"],
    queryFn: () => apiRequest<HardeningDiag>("/api/hardening/diagnostics"),
    refetchInterval: 20_000,
  });
  const backupsQ = useQuery({
    queryKey: ["hardening-backups"],
    queryFn: () => apiRequest<{ items: Array<{ id: string; backup_dir: string; db_size_bytes: number; schema_version: number; integrity_ok: number; status: string; created_at: string }> }>("/api/hardening/backups"),
  });
  const clientsQ = useQuery({
    queryKey: ["clients-nav"],
    queryFn: () => apiRequest<{ items: ClientRecord[] }>("/api/clients?limit=100"),
  });

  const backupMut = useMutation({
    mutationFn: () => apiRequest<{ bundle_dir: string; db_sha256: string }>("/api/hardening/backups/create", { method: "POST", body: { notes: "Manual verified backup from Settings UI" } }),
    onSuccess: (res) => {
      setOkMsg(`Verified online backup created (SHA-256 ${res.db_sha256.slice(0, 12)}…). DPAPI tokens are not portable across Windows profiles.`);
      qc.invalidateQueries({ queryKey: ["hardening-backups"] });
      qc.invalidateQueries({ queryKey: ["hardening-diagnostics"] });
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const cleanupMut = useMutation({
    mutationFn: () => apiRequest<{ marked_stale_refresh_due: number; purged_non_authorized_30d: number; purged_revoked_past_7d_sla: number }>("/api/hardening/youtube-lifecycle/run-cleanup", { method: "POST" }),
    onSuccess: (res) => {
      setOkMsg(`YouTube lifecycle check complete: ${res.marked_stale_refresh_due} marked stale, ${res.purged_non_authorized_30d} public >30d purged, ${res.purged_revoked_past_7d_sla} revoked >7d purged.`);
      qc.invalidateQueries({ queryKey: ["hardening-diagnostics"] });
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const previewMut = useMutation({
    mutationFn: (cid: string) => apiRequest<{ display_name: string; associated: Record<string, number>; consequences: string[]; blocked_by_active_capture: boolean }>(`/api/hardening/clients/${cid}/deletion-preview`),
    onSuccess: setPreview,
    onError: (err) => setErrMsg((err as Error).message),
  });

  const d = diagQ.data;
  const meta = d?.integration_health.api_compatibility.meta_instagram;

  return (
    <div className="stack-md">
      {errMsg ? <ErrorBanner message={errMsg} onRetry={() => setErrMsg(null)} /> : null}
      {okMsg ? <div className="banner banner-ok" role="status"><CheckCircle2 size={15} aria-hidden="true" /><span>{okMsg}</span></div> : null}

      <section className="card stack-sm">
        <div className="card-header">
          <h2>Commercial Operations &amp; Recovery Diagnostics</h2>
          <StatusBadge status={d ? "ok" : "pending"} label={d ? `v${d.system_health.app_version} · DB v${d.system_health.schema_version}` : "Loading"} />
        </div>
        {d ? (
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(170px, 1fr))", gap: 10, fontSize: 13 }}>
            <div><span className="muted">DB / WAL Size</span><div><strong>{formatBytes(d.system_health.db_size_bytes)}</strong> / {formatBytes(d.system_health.wal_size_bytes)}</div></div>
            <div><span className="muted">Free Disk</span><div><strong>{formatBytes(d.system_health.free_disk_bytes)}</strong></div></div>
            <div><span className="muted">Active Captures / Renders</span><div><strong>{d.processing_health.active_acquisitions}</strong> / {d.processing_health.active_renders}</div></div>
            <div><span className="muted">Incomplete Uploads</span><div><strong>{d.recovery_health.incomplete_uploads}</strong></div></div>
            <div><span className="muted">Expired IG Containers</span><div><strong>{d.recovery_health.expired_instagram_containers}</strong></div></div>
            <div><span className="muted">Stale YT API Records</span><div><strong>{d.recovery_health.stale_or_pending_youtube_lifecycle}</strong></div></div>
            <div><span className="muted">Last Backup</span><div><strong>{d.recovery_health.last_backup_at ? formatDateTime(d.recovery_health.last_backup_at) : "None yet"}</strong></div></div>
            <div><span className="muted">Auto Analytics Sync</span><div><strong>{d.integration_health.auto_analytics_sync_enabled_accounts}</strong> acct(s)</div></div>
          </div>
        ) : null}
      </section>

      {meta ? (
        <section className="card stack-sm">
          <div className="card-header">
            <h2>Meta Graph API Compatibility Matrix</h2>
            <StatusBadge status={meta.configured_version_status === "supported" ? "ok" : "warning"} label={`Active: ${meta.configured_version}`} />
          </div>
          <div className="table-wrapper">
            <table className="data-table">
              <thead><tr><th scope="col">Version</th><th scope="col">Released</th><th scope="col">Available Until</th><th scope="col">Status</th></tr></thead>
              <tbody>
                {meta.supported_matrix.map((row) => (
                  <tr key={row.version}>
                    <td className="mono">{row.version}</td>
                    <td className="mono">{row.released}</td>
                    <td className="mono">{row.available_until}</td>
                    <td><StatusBadge status={row.status === "supported" ? "ok" : "warning"} label={row.status} /></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      ) : null}

      <section className="card stack-sm">
        <div className="card-header">
          <h2>Online Backup &amp; YouTube API Data Lifecycle</h2>
          <div className="row-gap">
            <button type="button" className="btn btn-sm" disabled={cleanupMut.isPending} onClick={() => cleanupMut.mutate()}>
              <ShieldCheck size={14} aria-hidden="true" /> Run YouTube Lifecycle Check
            </button>
            <button type="button" className="btn btn-primary btn-sm" disabled={backupMut.isPending} onClick={() => backupMut.mutate()}>
              <Archive size={14} aria-hidden="true" /> Create Verified Backup
            </button>
          </div>
        </div>
        <p className="muted" style={{ margin: 0, fontSize: 12 }}>
          Backups contain zero plaintext secrets or `.env` values. DPAPI-encrypted OAuth tokens cannot be decrypted on another Windows user profile or machine.
        </p>
        {(backupsQ.data?.items ?? []).length > 0 ? (
          <div className="table-wrapper">
            <table className="data-table">
              <thead><tr><th scope="col">Created</th><th scope="col">Schema</th><th scope="col">Size</th><th scope="col">Status</th></tr></thead>
              <tbody>
                {backupsQ.data!.items.slice(0, 6).map((b) => (
                  <tr key={b.id}>
                    <td>{formatDateTime(b.created_at)}</td>
                    <td className="mono">v{b.schema_version}</td>
                    <td>{formatBytes(b.db_size_bytes)}</td>
                    <td><StatusBadge status={b.integrity_ok ? "ok" : "failed"} label={b.status} /></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : null}
      </section>

      <section className="card stack-sm">
        <div className="card-header"><h2>Client Privacy Deletion Preview</h2><ShieldAlert size={16} aria-hidden="true" /></div>
        <div className="row-gap" style={{ flexWrap: "wrap" }}>
          <select className="inline-select" style={{ minWidth: 220 }} value={clientId} onChange={(e) => { setClientId(e.target.value); setPreview(null); }} aria-label="Client to preview deletion">
            <option value="">Select client…</option>
            {(clientsQ.data?.items ?? []).map((c) => <option key={c.id} value={c.id}>{c.display_name}</option>)}
          </select>
          <button type="button" className="btn btn-sm" disabled={!clientId || previewMut.isPending} onClick={() => previewMut.mutate(clientId)}>
            <Trash2 size={13} aria-hidden="true" /> Preview Consequences
          </button>
        </div>
        {preview ? (
          <div className="card" style={{ padding: 12, fontSize: 12 }}>
            <strong>{preview.display_name}</strong> — Projects: {preview.associated.projects}, Media refs: {preview.associated.linked_media_assets}, Deliveries: {preview.associated.delivery_packages}, Publishing accounts: {preview.associated.publishing_accounts}, Active captures: {preview.associated.active_capture_sessions}
            <ul style={{ margin: "6px 0 0", paddingLeft: 18 }}>
              {preview.consequences.map((c) => <li key={c}>{c}</li>)}
            </ul>
          </div>
        ) : null}
      </section>
    </div>
  );
}
