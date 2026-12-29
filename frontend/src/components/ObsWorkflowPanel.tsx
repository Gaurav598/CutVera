import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, CheckCircle2, FolderSearch, Play, Radio, ShieldCheck, Sparkles, Wifi } from "lucide-react";
import { apiRequest } from "../api/client";
import type {
  AcquisitionSession,
  ObsProfile,
  ObsScanResult,
  ObsTestConnectionResult,
} from "../api/types";
import { StatusBadge } from "./Primitives";
import { formatBytes, formatTimecode, labelize } from "../utils/format";

export function ObsWorkflowPanel({
  profiles,
  clientId,
  projectId,
  authBasis,
  authAck,
  authNote,
  allowControlGlobal,
  onSelectSession,
  onError,
  onInfo,
}: {
  profiles: ObsProfile[];
  clientId: string;
  projectId: string;
  authBasis: string;
  authAck: boolean;
  authNote: string;
  allowControlGlobal: boolean;
  onSelectSession: (sessionId: string) => void;
  onError: (msg: string | null) => void;
  onInfo: (msg: string | null) => void;
}) {
  const qc = useQueryClient();

  const [selectedProfileId, setSelectedProfileId] = useState<string>("");
  const [obsName, setObsName] = useState("Main OBS Studio");
  const [obsHost, setObsHost] = useState("127.0.0.1");
  const [obsPort, setObsPort] = useState("4455");
  const [obsTopology, setObsTopology] = useState<"same_pc" | "two_pc_lan">("same_pc");
  const [obsAllowLan, setObsAllowLan] = useState(false);
  const [obsControl, setObsControl] = useState(false);
  const [obsRecDir, setObsRecDir] = useState("");
  const [obsSplitHint, setObsSplitHint] = useState("300");
  const [obsPassword, setObsPassword] = useState("");

  const [testResult, setTestResult] = useState<ObsTestConnectionResult | null>(null);
  const [scanResult, setScanResult] = useState<ObsScanResult | null>(null);
  const [selectedFiles, setSelectedFiles] = useState<string[]>([]);
  const [autoConsolidate, setAutoConsolidate] = useState(true);
  const [autoProcessAI, setAutoProcessAI] = useState(false);
  const [unattendedConfirmed, setUnattendedConfirmed] = useState(false);
  const [sessionTitle, setSessionTitle] = useState("");

  const activeProfile = profiles.find((p) => p.id === selectedProfileId) ?? null;
  const controlReady = allowControlGlobal && Boolean(activeProfile?.control_enabled || obsControl);

  const loadProfileIntoForm = (prof: ObsProfile) => {
    setSelectedProfileId(prof.id);
    setObsName(prof.name);
    setObsHost(prof.host);
    setObsPort(String(prof.port));
    setObsTopology(prof.topology);
    setObsAllowLan(prof.allow_remote_lan);
    setObsControl(prof.control_enabled);
    setObsRecDir(prof.recording_dir);
    setObsSplitHint(String(prof.auto_split_hint_sec || 300));
    setScanResult(null);
    setSelectedFiles([]);
  };

  const saveObsMut = useMutation({
    mutationFn: () =>
      apiRequest<ObsProfile>("/api/acquisition/obs/profiles", {
        method: "POST",
        body: {
          id: selectedProfileId || null,
          name: obsName,
          host: obsHost,
          port: Number(obsPort),
          topology: obsTopology,
          allow_remote_lan: obsAllowLan,
          control_enabled: obsControl,
          recording_dir: obsRecDir,
          auto_split_hint_sec: Number(obsSplitHint) || 300,
        },
      }),
    onSuccess: (saved) => {
      onError(null);
      setSelectedProfileId(saved.id);
      onInfo(`OBS profile '${saved.name}' saved (passwords are never stored in SQLite).`);
      qc.invalidateQueries({ queryKey: ["obs-profiles"] });
    },
    onError: (err) => onError((err as Error).message),
  });

  const testObsMut = useMutation({
    mutationFn: (profileId?: string) =>
      apiRequest<ObsTestConnectionResult>("/api/acquisition/obs/test", {
        method: "POST",
        body: {
          obs_profile_id: profileId ?? (selectedProfileId || null),
          host: profileId || selectedProfileId ? null : obsHost,
          port: profileId || selectedProfileId ? null : Number(obsPort),
          allow_remote_lan: obsAllowLan,
          session_password: obsPassword || null,
        },
      }),
    onSuccess: (res) => {
      onError(null);
      setTestResult(res);
      if (res.ok) {
        onInfo(`Authenticated with OBS ${res.capabilities?.obs_version ?? ""} (WS ${res.capabilities?.obs_websocket_version ?? ""}).`);
        qc.invalidateQueries({ queryKey: ["obs-profiles"] });
      }
    },
    onError: (err) => onError((err as Error).message),
  });

  const scanMut = useMutation({
    mutationFn: () =>
      apiRequest<ObsScanResult>("/api/acquisition/obs/scan-existing", {
        method: "POST",
        body: {
          obs_profile_id: selectedProfileId || null,
          recording_dir: obsRecDir || null,
          probe_candidates: true,
        },
      }),
    onSuccess: (res) => {
      onError(null);
      setScanResult(res);
      const candidates = res.items
        .filter((i) => i.classification === "finalized_candidate")
        .map((i) => i.filename);
      setSelectedFiles(candidates);
      if (!res.ok) {
        onError(res.error ?? "Recording folder could not be scanned.");
      } else {
        onInfo(
          `Scanned folder: ${res.finalized_count} finalized candidate(s), ${res.active_or_unsettled_count} active/unsettled, ${res.already_imported_count} already imported.`,
        );
      }
    },
    onError: (err) => onError((err as Error).message),
  });

  const ingestMut = useMutation({
    mutationFn: () =>
      apiRequest<{
        session: AcquisitionSession;
        imported_count: number;
        consolidation: { media_asset_id?: string } | null;
        pipeline_run: { id?: string } | null;
      }>("/api/acquisition/obs/ingest-existing", {
        method: "POST",
        body: {
          obs_profile_id: selectedProfileId || null,
          recording_dir: obsRecDir || null,
          selected_filenames: selectedFiles,
          title: sessionTitle || `OBS Ingest (${obsName})`,
          client_id: clientId || null,
          project_id: projectId || null,
          authorization_basis: authBasis,
          authorization_acknowledged: authAck,
          authorization_note: authNote,
          auto_consolidate: autoConsolidate,
          enqueue_pipeline_on_complete: autoProcessAI,
          unattended_policy_confirmed: unattendedConfirmed,
        },
      }),
    onSuccess: (res) => {
      onError(null);
      onSelectSession(res.session.id);
      const parts = [`Ingested ${res.imported_count} segment(s) into session ${res.session.id.slice(0, 8)}`];
      if (res.consolidation?.media_asset_id) {
        parts.push(`consolidated to Media Library (${res.consolidation.media_asset_id.slice(0, 8)})`);
      }
      if (res.pipeline_run?.id) {
        parts.push(`AI pipeline started (${res.pipeline_run.id.slice(0, 8)})`);
      }
      onInfo(parts.join(" · ") + ". Original OBS files untouched.");
      setScanResult(null);
      setSelectedFiles([]);
      qc.invalidateQueries({ queryKey: ["acq-sessions"] });
      qc.invalidateQueries({ queryKey: ["acq-session-detail"] });
      qc.invalidateQueries({ queryKey: ["media-list"] });
    },
    onError: (err) => onError((err as Error).message),
  });

  const startLiveMut = useMutation({
    mutationFn: (startObsRecording: boolean) => {
      if (!activeProfile) throw new Error("Save or select an OBS profile first.");
      return apiRequest<AcquisitionSession>("/api/acquisition/obs/start", {
        method: "POST",
        body: {
          obs_profile_id: activeProfile.id,
          client_id: clientId || null,
          project_id: projectId || null,
          title: sessionTitle || `OBS Live (${activeProfile.name})`,
          authorization_basis: authBasis,
          authorization_acknowledged: authAck,
          authorization_note: authNote,
          start_obs_recording: startObsRecording,
          segment_duration_sec: Number(obsSplitHint) || activeProfile.auto_split_hint_sec || 300,
          session_password: obsPassword || null,
          auto_consolidate_on_stop: autoConsolidate,
          enqueue_pipeline_on_complete: autoProcessAI,
          unattended_policy_confirmed: unattendedConfirmed,
        },
      });
    },
    onSuccess: (sess, startedRec) => {
      onError(null);
      onSelectSession(sess.id);
      onInfo(
        startedRec
          ? "OBS recording & monitoring session started (broadcast stream will NEVER be stopped)."
          : "OBS monitoring-only session started (watches recording folder & OBS status).",
      );
      qc.invalidateQueries({ queryKey: ["acq-sessions"] });
    },
    onError: (err) => onError((err as Error).message),
  });

  const toggleFile = (fname: string) => {
    setSelectedFiles((prev) => (prev.includes(fname) ? prev.filter((x) => x !== fname) : [...prev, fname]));
  };

  return (
    <div className="stack-md">
      {/* 1. Saved Profile Setup & Connection Verification */}
      <section className="card stack-sm" aria-label="OBS profile setup">
        <div className="card-header">
          <h2>1. OBS Profile &amp; Authenticated Connection</h2>
          <span className="muted">Passwords stay in `.env` or session memory only</span>
        </div>

        {profiles.length > 0 ? (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>Profile</th>
                  <th>Endpoint</th>
                  <th>Recording Folder</th>
                  <th>Version</th>
                  <th>Mode</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {profiles.map((p) => (
                  <tr
                    key={p.id}
                    style={{ background: p.id === selectedProfileId ? "var(--bg-active)" : undefined }}
                  >
                    <td><strong>{p.name}</strong></td>
                    <td className="mono">{p.host}:{p.port}</td>
                    <td className="mono muted">{p.recording_dir || "—"}</td>
                    <td className="mono">{p.last_version || "Untested"}</td>
                    <td>{p.control_enabled ? "Control Enabled" : "Monitor Only"}</td>
                    <td>
                      <div className="btn-group">
                        <button type="button" className="btn btn-sm" onClick={() => loadProfileIntoForm(p)}>
                          {p.id === selectedProfileId ? "Selected" : "Select"}
                        </button>
                        <button type="button" className="btn btn-sm" onClick={() => testObsMut.mutate(p.id)}>
                          <Wifi size={12} aria-hidden="true" /> Test
                        </button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : null}

        <div className="grid-2">
          <div className="form-field">
            <label htmlFor="obs-name">Profile Name</label>
            <input id="obs-name" value={obsName} onChange={(e) => setObsName(e.target.value)} placeholder="Main OBS Studio" />
          </div>
          <div className="form-field">
            <label htmlFor="obs-topo">Topology</label>
            <select id="obs-topo" value={obsTopology} onChange={(e) => setObsTopology(e.target.value as "same_pc" | "two_pc_lan")}>
              <option value="same_pc">Same-PC OBS Capture</option>
              <option value="two_pc_lan">Two-PC LAN Recording Folder</option>
            </select>
          </div>
          <div className="form-field">
            <label htmlFor="obs-host">OBS WebSocket Host</label>
            <input id="obs-host" value={obsHost} onChange={(e) => setObsHost(e.target.value)} placeholder="127.0.0.1" />
          </div>
          <div className="form-field">
            <label htmlFor="obs-port">OBS WebSocket Port</label>
            <input id="obs-port" value={obsPort} onChange={(e) => setObsPort(e.target.value)} placeholder="4455" />
          </div>
          <div className="form-field full">
            <label htmlFor="obs-recdir">OBS Recording Directory</label>
            <input id="obs-recdir" value={obsRecDir} onChange={(e) => setObsRecDir(e.target.value)} placeholder="D:\AutoClipperRecordings" />
          </div>
          <div className="form-field">
            <label htmlFor="obs-split">Split Target (seconds)</label>
            <input id="obs-split" type="number" min={5} max={1800} value={obsSplitHint} onChange={(e) => setObsSplitHint(e.target.value)} />
          </div>
          <div className="form-field">
            <label htmlFor="obs-pw">Session Password (optional, never persisted)</label>
            <input id="obs-pw" type="password" value={obsPassword} onChange={(e) => setObsPassword(e.target.value)} placeholder="Uses .env OBS_PASSWORD if blank" />
          </div>
        </div>

        <div className="row-gap">
          <label className="row-gap" style={{ fontSize: 12.5 }}>
            <input type="checkbox" checked={obsAllowLan} onChange={(e) => setObsAllowLan(e.target.checked)} />
            Allow private LAN host
          </label>
          <label className="row-gap" style={{ fontSize: 12.5 }}>
            <input type="checkbox" checked={obsControl} onChange={(e) => setObsControl(e.target.checked)} />
            Authorize OBS recording control (`StartRecord`/`StopRecord`/`SplitRecordFile` — never `StopStream`)
          </label>
        </div>

        {!allowControlGlobal && obsControl ? (
          <div className="banner banner-warn" role="note">
            <AlertTriangle size={14} aria-hidden="true" />
            <span>
              Global safety gate `[acquisition].obs_allow_control = false` in `config.toml` keeps CutVera monitoring-only. Set it to `true` and restart if you want CutVera to send `StartRecord` / `StopRecord`.
            </span>
          </div>
        ) : null}

        <div className="btn-group">
          <button type="button" className="btn" disabled={testObsMut.isPending} onClick={() => testObsMut.mutate(undefined)}>
            <Wifi size={14} aria-hidden="true" /> Test Connection
          </button>
          <button type="button" className="btn btn-primary" disabled={saveObsMut.isPending || !obsName.trim()} onClick={() => saveObsMut.mutate()}>
            {selectedProfileId ? "Update Profile" : "Save Profile"}
          </button>
          {selectedProfileId ? (
            <button type="button" className="btn btn-ghost btn-sm" onClick={() => setSelectedProfileId("")}>
              + New Profile
            </button>
          ) : null}
        </div>

        {testResult ? (
          <div className="kpi-grid" style={{ gridTemplateColumns: "repeat(auto-fit, minmax(150px, 1fr))", marginBottom: 0 }}>
            <div className="kpi-card">
              <span className="kpi-label">Connection</span>
              <StatusBadge status={testResult.ok ? "OK" : "FAILED"} label={testResult.ok ? "Authenticated" : testResult.error_code ?? "Failed"} />
            </div>
            <div className="kpi-card">
              <span className="kpi-label">OBS / WS Version</span>
              <span className="mono">{testResult.capabilities ? `${testResult.capabilities.obs_version} / ${testResult.capabilities.obs_websocket_version}` : testResult.message ?? "—"}</span>
            </div>
            <div className="kpi-card">
              <span className="kpi-label">SplitRecordFile</span>
              <span className="mono">{testResult.capabilities ? (testResult.capabilities.supports_split_record_file ? "Supported" : "Unsupported") : "—"}</span>
            </div>
            <div className="kpi-card">
              <span className="kpi-label">Recording / Stream</span>
              <span className="mono">
                {testResult.record_status ? (testResult.record_status.output_active ? "Recording" : "Idle") : "—"} / {testResult.stream_status ? (testResult.stream_status.output_active ? "Live" : "Offline") : "—"}
              </span>
            </div>
          </div>
        ) : null}
      </section>

      {/* Common Post-Capture Automation Policy */}
      <section className="card stack-sm" aria-label="Post-capture automation policy">
        <div className="card-header">
          <h2>2. Session Options &amp; AI Handoff Policy</h2>
          <span className="muted">Human clip review &amp; approval are never bypassed</span>
        </div>
        <div className="form-grid">
          <div className="form-field full">
            <label htmlFor="obs-sess-title">Session Label (optional)</label>
            <input id="obs-sess-title" value={sessionTitle} onChange={(e) => setSessionTitle(e.target.value)} placeholder="e.g. Morning Stream Capture" />
          </div>
        </div>
        <div className="stack-sm">
          <label className="row-gap" style={{ fontSize: 13 }}>
            <input type="checkbox" checked={autoConsolidate} onChange={(e) => setAutoConsolidate(e.target.checked)} />
            Auto-consolidate compatible finalized segments into Media Library (`-c copy`, originals untouched)
          </label>
          <label className="row-gap" style={{ fontSize: 13 }}>
            <input
              type="checkbox"
              checked={autoProcessAI}
              onChange={(e) => {
                setAutoProcessAI(e.target.checked);
                if (e.target.checked) setAutoConsolidate(true);
              }}
            />
            Automatically hand off consolidated asset to the AI processing pipeline (Transcription → VAD → Moment Detection)
          </label>
          {autoProcessAI ? (
            <label className="row-gap banner banner-warn" style={{ marginBottom: 0, fontSize: 12.5 }}>
              <input type="checkbox" checked={unattendedConfirmed} onChange={(e) => setUnattendedConfirmed(e.target.checked)} />
              <span>
                I explicitly authorize unattended AI processing for this session/project. Human clip review, QA, and approval remain mandatory.
              </span>
            </label>
          ) : null}
        </div>
      </section>

      {/* Workflow A & B side by side */}
      <div className="grid-2">
        <section className="card stack-sm" aria-label="Workflow A existing recording ingestion">
          <div className="card-header">
            <h2>Workflow A — Existing Recordings</h2>
            <FolderSearch size={16} aria-hidden="true" />
          </div>
          <p className="muted">
            Read-only scan of finalized files in <strong>{obsRecDir || "your recording directory"}</strong>. Actively written files, `.part` files, and duplicates are excluded automatically. Originals are never moved or overwritten.
          </p>
          <div className="btn-group">
            <button type="button" className="btn btn-primary" disabled={!obsRecDir.trim() || scanMut.isPending} onClick={() => scanMut.mutate()}>
              <FolderSearch size={14} aria-hidden="true" /> Scan Existing Recordings
            </button>
          </div>

          {scanResult ? (
            <div className="stack-sm">
              <div className={`banner ${scanResult.compatible_for_concat ? "banner-info" : "banner-warn"}`} style={{ marginBottom: 0 }}>
                <div>
                  <strong>{scanResult.finalized_count} ready</strong> · {scanResult.active_or_unsettled_count} active/invalid · {scanResult.already_imported_count} already imported · {formatBytes(scanResult.total_finalized_bytes)}
                  <div className="muted">{scanResult.compatibility_note}</div>
                </div>
              </div>
              {scanResult.items.length === 0 ? (
                <p className="muted">Directory is empty — no video recordings found.</p>
              ) : (
                <div className="table-wrap">
                  <table>
                    <thead>
                      <tr><th></th><th>File</th><th>Status</th><th>Dur</th><th>Size</th><th>Codecs</th></tr>
                    </thead>
                    <tbody>
                      {scanResult.items.map((item) => {
                        const selectable = item.classification === "finalized_candidate";
                        return (
                          <tr key={item.filename}>
                            <td>
                              <input
                                type="checkbox"
                                disabled={!selectable}
                                checked={selectedFiles.includes(item.filename)}
                                onChange={() => toggleFile(item.filename)}
                                aria-label={`Select ${item.filename}`}
                              />
                            </td>
                            <td className="mono">
                              <div>{item.filename}</div>
                              <div className="muted" style={{ fontSize: 11 }}>{item.reason}</div>
                            </td>
                            <td><StatusBadge status={item.classification} label={labelize(item.classification)} /></td>
                            <td className="mono">{item.duration_sec !== null ? formatTimecode(item.duration_sec) : "—"}</td>
                            <td className="mono">{formatBytes(item.size_bytes)}</td>
                            <td className="mono">{item.video_codec ? `${item.video_codec}/${item.audio_codec || "no-aud"}` : "—"}</td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
              <div className="btn-group">
                <button
                  type="button"
                  className="btn btn-primary"
                  disabled={
                    selectedFiles.length === 0 ||
                    !authAck ||
                    (autoProcessAI && !unattendedConfirmed) ||
                    ingestMut.isPending
                  }
                  onClick={() => ingestMut.mutate()}
                >
                  <CheckCircle2 size={14} aria-hidden="true" />
                  {autoProcessAI ? "Ingest, Consolidate & Process" : autoConsolidate ? "Ingest & Consolidate" : "Ingest Selected Segments"} ({selectedFiles.length})
                </button>
                {!authAck ? <span className="muted">Confirm authorization above to enable ingest.</span> : null}
              </div>
            </div>
          ) : null}
        </section>

        <section className="card stack-sm" aria-label="Workflow B live OBS capture session">
          <div className="card-header">
            <h2>Workflow B — Live OBS Capture Session</h2>
            <Radio size={16} aria-hidden="true" />
          </div>
          <p className="muted">
            Continuously monitors OBS WebSocket v5 status and automatically imports newly finalized split files with stability checks, FFprobe, SHA-256, and crash recovery.
          </p>
          <div className="banner banner-info" style={{ marginBottom: 0 }}>
            <ShieldCheck size={15} aria-hidden="true" />
            <span>
              <strong>Monitoring-only default:</strong> watches OBS status &amp; folder without starting/stopping OBS. <strong>Never invokes `StopStream`.</strong>
            </span>
          </div>
          <div className="btn-group">
            <button
              type="button"
              className="btn btn-primary"
              disabled={!activeProfile || !authAck || (autoProcessAI && !unattendedConfirmed) || startLiveMut.isPending}
              onClick={() => startLiveMut.mutate(false)}
            >
              <Radio size={14} aria-hidden="true" /> Start Monitoring Session
            </button>
            {controlReady ? (
              <button
                type="button"
                className="btn"
                disabled={!activeProfile || !authAck || (autoProcessAI && !unattendedConfirmed) || startLiveMut.isPending}
                onClick={() => startLiveMut.mutate(true)}
              >
                <Play size={14} aria-hidden="true" /> Start OBS Recording
              </button>
            ) : null}
          </div>
          {!activeProfile ? <div className="muted">Save or select an OBS profile above first.</div> : null}
          {autoProcessAI && !unattendedConfirmed ? <div className="muted">Confirm unattended AI policy above to start.</div> : null}
          {controlReady ? (
            <div className="muted">
              <Sparkles size={12} aria-hidden="true" /> Explicit control authorized: clicking <strong>Start OBS Recording</strong> invokes OBS `StartRecord` and stops only that recording on session stop.
            </div>
          ) : null}
        </section>
      </div>
    </div>
  );
}
