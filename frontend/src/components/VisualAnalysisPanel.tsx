import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, Eye, EyeOff, RefreshCw, Scale } from "lucide-react";
import { apiRequest } from "../api/client";
import type {
  EnrichedCandidate,
  ModelComparisonSummary,
  VisionHealthPayload,
  VisionModelInfo,
  VisualAnalysisRun,
} from "../api/types";
import { ErrorBanner, StatusBadge } from "./Primitives";
import { formatBytes, formatTimecode, labelize } from "../utils/format";

interface Props {
  candidates: EnrichedCandidate[];
  datasetId: string;
  blindMode: boolean;
  revealedIds: string[];
}

function RunCard({ run, label }: { run: VisualAnalysisRun; label: string }) {
  return (
    <div className="card stack-sm" style={{ flex: 1, minWidth: 280 }}>
      <div className="row-between">
        <div>
          <strong>{label}: {run.model_name}</strong>
          <div className="muted mono" style={{ fontSize: 11 }}>
            {run.quantization || "—"} · digest {run.model_digest || "—"} · {run.prompt_version}
          </div>
        </div>
        <div className="btn-group">
          {run.is_synthetic ? <StatusBadge status="warning" label="SYNTHETIC" /> : null}
          <StatusBadge status={run.status} />
        </div>
      </div>

      <div className="row-gap" style={{ flexWrap: "wrap" }}>
        <StatusBadge status={run.verification_status} />
        <StatusBadge status={run.recommendation} />
        <span className="badge badge-neutral mono">conf: {run.visual_confidence}</span>
        <span className="badge badge-neutral mono">scene: {run.scene_type}</span>
      </div>

      <p style={{ fontSize: 13, margin: 0 }}>{run.recommendation_reason || "—"}</p>

      <div className="muted mono" style={{ fontSize: 11 }}>
        infer {run.inference_duration_sec.toFixed(2)}s · load {run.load_duration_sec.toFixed(2)}s · tokens {run.prompt_eval_count ?? "—"}/{run.eval_count ?? "—"} · JSON {run.parse_valid ? "OK" : "FAIL"} · schema {run.schema_valid ? "OK" : "FAIL"} · VRAM {run.peak_vram_mb !== null ? `${Math.round(run.peak_vram_mb)} MiB` : "—"}
      </div>

      {run.error_message ? <div className="muted" style={{ fontSize: 12, color: "var(--status-fail)" }}>{run.error_code}: {run.error_message}</div> : null}

      {run.frames.length > 0 ? (
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(110px, 1fr))", gap: 6 }}>
          {run.frames.map((f) => (
            <figure key={f.id} style={{ margin: 0, border: "1px solid var(--border-subtle)", borderRadius: 6, overflow: "hidden" }}>
              {f.cleaned_up ? (
                <div className="muted" style={{ padding: 12, fontSize: 11, textAlign: "center" }}>Cleaned</div>
              ) : (
                <img
                  src={`/api/vision/runs/${run.id}/frames/${f.id}`}
                  alt={`Frame at ${f.timestamp_sec.toFixed(2)}s`}
                  style={{ width: "100%", height: 68, objectFit: "cover", display: "block", background: "#000" }}
                />
              )}
              <figcaption className="mono muted" style={{ fontSize: 10, padding: "2px 4px" }}>
                {formatTimecode(f.timestamp_sec)} · {labelize(f.sampling_reason)}
              </figcaption>
            </figure>
          ))}
        </div>
      ) : null}

      {run.claims.length > 0 ? (
        <div className="stack-sm">
          <div className="muted" style={{ fontSize: 12, fontWeight: 600 }}>Structured Visual Claims ({run.claims.length})</div>
          {run.claims.map((c) => (
            <div key={c.id} style={{ padding: 8, border: "1px solid var(--border-subtle)", borderRadius: 6, fontSize: 12 }}>
              <div className="row-between">
                <span className="mono" style={{ fontSize: 11 }}>{labelize(c.task_type)} · {c.epistemic_layer}</span>
                <StatusBadge status={c.verified_refs ? "ok" : "warning"} label={c.verified_refs ? "Refs OK" : "Unverified Ref"} />
              </div>
              <div style={{ marginTop: 4 }}>{c.claim_text}</div>
              {c.timestamps_sec.length > 0 ? (
                <div className="muted mono" style={{ fontSize: 11, marginTop: 2 }}>
                  t={c.timestamps_sec.map((t) => formatTimecode(t)).join(", ")} · conf={c.confidence_category}
                </div>
              ) : null}
            </div>
          ))}
        </div>
      ) : null}
    </div>
  );
}

export function VisualAnalysisPanel({ candidates, datasetId, blindMode, revealedIds }: Props) {
  const qc = useQueryClient();
  const [selectedCandId, setSelectedCandId] = useState("");
  const [contentType, setContentType] = useState("general");
  const [selectedModel, setSelectedModel] = useState("qwen3-vl:4b");
  const [activeCmpId, setActiveCmpId] = useState("");
  const [errMsg, setErrMsg] = useState<string | null>(null);
  const [infoMsg, setInfoMsg] = useState<string | null>(null);

  const healthQ = useQuery({
    queryKey: ["vision-health"],
    queryFn: () => apiRequest<VisionHealthPayload>("/api/vision/health"),
  });
  const modelsQ = useQuery({
    queryKey: ["vision-models"],
    queryFn: () => apiRequest<{ items: VisionModelInfo[] }>("/api/vision/models"),
  });

  const effectiveCandId = selectedCandId || candidates[0]?.id || "";
  const isHiddenByBlind = Boolean(effectiveCandId && blindMode && !revealedIds.includes(effectiveCandId));

  const runsQ = useQuery({
    queryKey: ["vision-runs", effectiveCandId],
    queryFn: () => apiRequest<{ items: VisualAnalysisRun[] }>(`/api/vision/candidates/${effectiveCandId}/runs`),
    enabled: Boolean(effectiveCandId),
  });
  const cmpListQ = useQuery({
    queryKey: ["vision-comparisons", effectiveCandId],
    queryFn: () => apiRequest<{ items: ModelComparisonSummary[] }>(`/api/vision/comparisons?candidate_id=${effectiveCandId}`),
    enabled: Boolean(effectiveCandId),
  });
  const effCmpId = activeCmpId || cmpListQ.data?.items?.[0]?.id || "";
  const cmpDetailQ = useQuery({
    queryKey: ["vision-comparison-detail", effCmpId],
    queryFn: () => apiRequest<ModelComparisonSummary>(`/api/vision/comparisons/${effCmpId}`),
    enabled: Boolean(effCmpId),
  });

  const analyzeMut = useMutation({
    mutationFn: () =>
      apiRequest<VisualAnalysisRun>(`/api/vision/candidates/${effectiveCandId}/analyze`, {
        method: "POST",
        body: {
          model_name: selectedModel,
          content_type: contentType,
          dataset_id: datasetId || null,
        },
      }),
    onSuccess: (res) => {
      setErrMsg(null);
      setInfoMsg(`Visual analysis finished (${res.status}) using ${res.model_name}. Phase 4 score unchanged.`);
      qc.invalidateQueries({ queryKey: ["vision-runs", effectiveCandId] });
      qc.invalidateQueries({ queryKey: ["vision-health"] });
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const compareMut = useMutation({
    mutationFn: () =>
      apiRequest<ModelComparisonSummary>(`/api/vision/candidates/${effectiveCandId}/compare`, {
        method: "POST",
        body: {
          model_a: "qwen3-vl:4b",
          model_b: "qwen3.5:4b",
          content_type: contentType,
          dataset_id: datasetId || null,
        },
      }),
    onSuccess: (res) => {
      setErrMsg(null);
      setActiveCmpId(res.id);
      setInfoMsg(`Sequential comparison complete (${res.status}). Identical inputs verified: ${res.identical_inputs_verified ? "Yes" : "No"}.`);
      qc.invalidateQueries({ queryKey: ["vision-comparisons", effectiveCandId] });
      qc.invalidateQueries({ queryKey: ["vision-runs", effectiveCandId] });
      qc.invalidateQueries({ queryKey: ["vision-health"] });
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const h = healthQ.data;
  const cmp = cmpDetailQ.data;

  return (
    <div className="stack-md">
      {errMsg ? <ErrorBanner message={errMsg} /> : null}
      {infoMsg ? <div className="banner" role="status"><span>{infoMsg}</span></div> : null}

      <section className="card stack-sm">
        <div className="row-between">
          <div>
            <h2>Local Multimodal Engine (Advisory Only — Zero Cloud Fallback)</h2>
            <div className="muted" style={{ fontSize: 12 }}>
              Ollama {h?.ollama_version || "unreachable"} · Loaded: {h?.loaded_models?.length ? h.loaded_models.map((m) => m.name).join(", ") : "None"} · VRAM used: {h?.vram_used_mb !== null && h?.vram_used_mb !== undefined ? `${Math.round(h.vram_used_mb)} MiB` : "—"} · RAM used: {h?.ram_used_mb !== null && h?.ram_used_mb !== undefined ? `${Math.round(h.ram_used_mb)} MiB` : "—"}
            </div>
          </div>
          <div className="btn-group">
            <StatusBadge status={h?.reachable ? "ok" : "unavailable"} label={h?.reachable ? "Ollama Ready" : "Offline"} />
            {h?.active_capture_session ? <StatusBadge status="warning" label="Live Capture Active (Deferred)" /> : null}
            <button type="button" className="btn btn-sm" onClick={() => { healthQ.refetch(); modelsQ.refetch(); }}>
              <RefreshCw size={12} aria-hidden="true" /> Refresh
            </button>
          </div>
        </div>

        <div className="table-wrap">
          <table>
            <thead><tr><th>Model</th><th>Capabilities</th><th>Size / Quant</th><th>License</th><th>Status</th></tr></thead>
            <tbody>
              {(modelsQ.data?.items ?? []).map((m) => (
                <tr key={m.model_name}>
                  <td className="mono"><strong>{m.model_name}</strong></td>
                  <td className="mono" style={{ fontSize: 11 }}>{m.capabilities.join(", ") || "—"}</td>
                  <td className="mono">{formatBytes(m.size_bytes)} · {m.quantization || "—"}</td>
                  <td className="mono">{m.license_spdx}</td>
                  <td><StatusBadge status={m.verification_status} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <div className="banner banner-warn" role="status">
        <AlertTriangle size={15} aria-hidden="true" />
        <span>
          Production visual model comparison remains <strong>BLOCKED / SYNTHETIC_ONLY</strong> until real user-owned recordings with ≥15 gold moments &amp; ≥30 reviewed candidates per content type exist. Visual reasoning never modifies Phase 4 scores or auto-approves clips.
        </span>
      </div>

      <section className="card stack-sm">
        <h2>Analyze or Compare Candidate Visually</h2>
        {candidates.length === 0 ? (
          <p className="muted">No candidates exist yet. Import a recording and run the Phase 7 pipeline first.</p>
        ) : (
          <div className="row-gap" style={{ flexWrap: "wrap" }}>
            <select className="inline-select" style={{ flex: 2, minWidth: 220 }} value={effectiveCandId} onChange={(e) => setSelectedCandId(e.target.value)} aria-label="Visual candidate">
              {candidates.map((c) => <option key={c.id} value={c.id}>{c.title} ({formatTimecode(c.start_sec)}–{formatTimecode(c.end_sec)})</option>)}
            </select>
            <select className="inline-select" value={contentType} onChange={(e) => setContentType(e.target.value)} aria-label="Visual content type">
              <option value="gaming">Gaming</option>
              <option value="podcast">Podcast</option>
              <option value="interview">Interview</option>
              <option value="educational">Educational</option>
              <option value="commentary">Commentary</option>
              <option value="reaction">Reaction</option>
              <option value="livestream_vod">Livestream VOD</option>
              <option value="general">General</option>
            </select>
            <select className="inline-select" value={selectedModel} onChange={(e) => setSelectedModel(e.target.value)} aria-label="Vision model">
              <option value="qwen3-vl:4b">qwen3-vl:4b</option>
              <option value="qwen3.5:4b">qwen3.5:4b</option>
            </select>
            <button type="button" className="btn btn-primary" disabled={!h?.reachable || analyzeMut.isPending || compareMut.isPending} onClick={() => analyzeMut.mutate()}>
              <Eye size={14} aria-hidden="true" /> {analyzeMut.isPending ? "Analyzing…" : "Run Visual Check"}
            </button>
            <button type="button" className="btn" disabled={!h?.reachable || compareMut.isPending || analyzeMut.isPending} onClick={() => compareMut.mutate()}>
              <Scale size={14} aria-hidden="true" /> {compareMut.isPending ? "Comparing…" : "Compare Qwen3-VL vs Qwen3.5"}
            </button>
          </div>
        )}
      </section>

      {isHiddenByBlind ? (
        <div className="card row-gap">
          <EyeOff size={16} aria-hidden="true" />
          <span>Visual AI outputs are hidden for this candidate while <strong>Blinded Evaluation Mode</strong> is enabled. Submit your initial human decision in the Candidate Review tab to reveal.</span>
        </div>
      ) : (
        <>
          {cmp && cmp.model_a_run && cmp.model_b_run ? (
            <section className="stack-sm">
              <div className="row-between">
                <h3>Side-by-Side Comparison ({cmp.status})</h3>
                <div className="btn-group">
                  <StatusBadge status={cmp.identical_inputs_verified ? "ok" : "warning"} label={cmp.identical_inputs_verified ? "Identical Inputs Verified" : "Input Mismatch"} />
                  <span className="badge badge-neutral mono">agree_verify={String(cmp.metrics.agreement_on_verification)}</span>
                  <span className="badge badge-neutral mono">winner={cmp.metrics.winner_declared ?? "none"}</span>
                </div>
              </div>
              <div style={{ display: "flex", gap: 12, flexWrap: "wrap" }}>
                <RunCard run={cmp.model_a_run} label="Model A" />
                <RunCard run={cmp.model_b_run} label="Model B" />
              </div>
            </section>
          ) : null}

          {(runsQ.data?.items ?? []).length > 0 && !cmp ? (
            <section className="stack-sm">
              <h3>Recent Visual Runs</h3>
              {(runsQ.data?.items ?? []).map((r) => <RunCard key={r.id} run={r} label="Run" />)}
            </section>
          ) : null}
        </>
      )}
    </div>
  );
}
