import { useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, CheckCircle2, ClipboardCheck, Copy, EyeOff, Play, RefreshCw } from "lucide-react";
import { apiRequest } from "../api/client";
import type {
  EnrichedCandidate,
  EvalBenchmarkRun,
  EvalDatasetDetail,
  EvalDatasetSummary,
  EvalOverviewPayload,
  MediaAsset,
  ModelAuditRecord,
} from "../api/types";
import { ErrorBanner, StatusBadge } from "../components/Primitives";
import { VisualAnalysisPanel } from "../components/VisualAnalysisPanel";
import { formatBytes, formatDateTime, formatTimecode, labelize } from "../utils/format";

type EvalTab = "overview" | "datasets" | "annotate" | "review" | "visual" | "benchmarks" | "models";

export function QualityBenchmarksPage() {
  const qc = useQueryClient();
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const [tab, setTab] = useState<EvalTab>("overview");
  const [errMsg, setErrMsg] = useState<string | null>(null);
  const [infoMsg, setInfoMsg] = useState<string | null>(null);
  const [activeDatasetId, setActiveDatasetId] = useState<string>("");

  // Dataset form
  const [dsKey, setDsKey] = useState("");
  const [dsName, setDsName] = useState("");
  const [dsContentType, setDsContentType] = useState("gaming");
  const [dsLang, setDsLang] = useState("en");
  const [dsScript, setDsScript] = useState("latin");
  const [dsSynth, setDsSynth] = useState(false);

  // Annotation form
  const [annMediaId, setAnnMediaId] = useState("");
  const [annStart, setAnnStart] = useState("0");
  const [annEnd, setAnnEnd] = useState("10");
  const [annCategory, setAnnCategory] = useState("surprising");
  const [annImportance, setAnnImportance] = useState("good_moment");
  const [annDesc, setAnnDesc] = useState("");
  const [annCtxBefore, setAnnCtxBefore] = useState("");
  const [annCtxAfter, setAnnCtxAfter] = useState("");
  const [annHook, setAnnHook] = useState("");
  const [annValue, setAnnValue] = useState("");
  const [annReaction, setAnnReaction] = useState(false);

  // Blind candidate review state
  const [blindMode, setBlindMode] = useState(true);
  const [revealedIds, setRevealedIds] = useState<string[]>([]);
  const [rejectReason, setRejectReason] = useState("not_interesting");
  const [rejectNote, setRejectNote] = useState("");
  const [rubricScores, setRubricScores] = useState<Record<string, string>>({});

  const ovQ = useQuery({
    queryKey: ["eval-overview"],
    queryFn: () => apiRequest<EvalOverviewPayload>("/api/evaluation/overview"),
  });
  const dsListQ = useQuery({
    queryKey: ["eval-datasets"],
    queryFn: () => apiRequest<{ items: EvalDatasetSummary[] }>("/api/evaluation/datasets?limit=50"),
  });
  const mediaQ = useQuery({
    queryKey: ["media-list"],
    queryFn: () => apiRequest<{ items: MediaAsset[] }>("/api/media?limit=100"),
  });
  const candsQ = useQuery({
    queryKey: ["eval-candidates"],
    queryFn: () => apiRequest<{ items: EnrichedCandidate[] }>("/api/candidates?limit=100"),
  });
  const benchQ = useQuery({
    queryKey: ["eval-benchmarks"],
    queryFn: () => apiRequest<{ items: EvalBenchmarkRun[] }>("/api/evaluation/benchmarks?limit=50"),
  });
  const modelsQ = useQuery({
    queryKey: ["eval-models"],
    queryFn: () => apiRequest<{ items: ModelAuditRecord[] }>("/api/evaluation/models"),
  });

  const effectiveDsId = activeDatasetId || dsListQ.data?.items?.[0]?.id || "";
  const dsDetailQ = useQuery({
    queryKey: ["eval-dataset", effectiveDsId],
    queryFn: () => apiRequest<EvalDatasetDetail>(`/api/evaluation/datasets/${effectiveDsId}`),
    enabled: Boolean(effectiveDsId),
  });

  const invalidateAll = () => {
    qc.invalidateQueries({ queryKey: ["eval-overview"] });
    qc.invalidateQueries({ queryKey: ["eval-datasets"] });
    qc.invalidateQueries({ queryKey: ["eval-dataset"] });
    qc.invalidateQueries({ queryKey: ["eval-benchmarks"] });
  };

  const createDsMut = useMutation({
    mutationFn: () =>
      apiRequest<EvalDatasetDetail>("/api/evaluation/datasets", {
        method: "POST",
        body: {
          dataset_key: dsKey,
          name: dsName,
          content_type: dsContentType,
          primary_language: dsLang,
          script_profile: dsScript,
          is_synthetic: dsSynth,
        },
      }),
    onSuccess: (created) => {
      setErrMsg(null);
      setDsKey("");
      setDsName("");
      setActiveDatasetId(created.id);
      setInfoMsg(`Created dataset ${created.dataset_key}@v${created.version}.`);
      invalidateAll();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const addMediaMut = useMutation({
    mutationFn: (mediaAssetId: string) =>
      apiRequest<EvalDatasetDetail>(`/api/evaluation/datasets/${effectiveDsId}/media`, {
        method: "POST",
        body: { media_asset_id: mediaAssetId, authorization_basis: "original_local_recording" },
      }),
    onSuccess: () => {
      setErrMsg(null);
      setInfoMsg("Media asset enrolled in dataset (referenced without copying).");
      invalidateAll();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const cloneMut = useMutation({
    mutationFn: (dsId: string) => apiRequest<EvalDatasetDetail>(`/api/evaluation/datasets/${dsId}/clone`, { method: "POST" }),
    onSuccess: (created) => {
      setActiveDatasetId(created.id);
      setInfoMsg(`Cloned new mutable version ${created.dataset_key}@v${created.version}.`);
      invalidateAll();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const createAnnMut = useMutation({
    mutationFn: () =>
      apiRequest(`/api/evaluation/datasets/${effectiveDsId}/annotations`, {
        method: "POST",
        body: {
          media_asset_id: annMediaId || dsDetailQ.data?.media?.[0]?.media_asset_id,
          start_sec: Number(annStart),
          end_sec: Number(annEnd),
          event_category: annCategory,
          importance_label: annImportance,
          event_description: annDesc,
          context_before: annCtxBefore,
          context_after: annCtxAfter,
          opening_hook: annHook,
          value_reason: annValue,
          reaction_required: annReaction,
          content_type: dsDetailQ.data?.content_type ?? "general",
        },
      }),
    onSuccess: () => {
      setErrMsg(null);
      setAnnDesc("");
      setAnnCtxBefore("");
      setAnnCtxAfter("");
      setAnnHook("");
      setAnnValue("");
      setInfoMsg("Gold-standard annotation saved.");
      invalidateAll();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const reviewMut = useMutation({
    mutationFn: (payload: { candidateId: string; decision: string }) => {
      const ratings = Object.entries(rubricScores)
        .filter(([, v]) => v !== "" && v !== "na")
        .map(([k, v]) => {
          const [grp, key] = k.split(".");
          return { dimension_group: grp, dimension_key: key, rating: Number(v) };
        });
      return apiRequest(`/api/evaluation/datasets/${effectiveDsId}/reviews`, {
        method: "POST",
        body: {
          candidate_id: payload.candidateId,
          blind_mode: blindMode,
          decision: payload.decision,
          rejection_reason: payload.decision === "REJECT" ? rejectReason : "",
          rejection_note: payload.decision === "REJECT" ? rejectNote : "",
          rubric_ratings: ratings,
        },
      });
    },
    onSuccess: (_res, vars) => {
      setErrMsg(null);
      setRevealedIds((prev) => (prev.includes(vars.candidateId) ? prev : [...prev, vars.candidateId]));
      setInfoMsg(`Human decision recorded (${vars.decision}).`);
      invalidateAll();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const runBenchMut = useMutation({
    mutationFn: () =>
      apiRequest<EvalBenchmarkRun>(`/api/evaluation/datasets/${effectiveDsId}/benchmarks`, {
        method: "POST",
        body: { freeze_dataset: true },
      }),
    onSuccess: () => {
      setErrMsg(null);
      setInfoMsg("Immutable benchmark run completed and dataset frozen.");
      invalidateAll();
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const refreshModelsMut = useMutation({
    mutationFn: () => apiRequest<{ items: ModelAuditRecord[] }>("/api/evaluation/models?refresh=true"),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["eval-models"] }),
    onError: (err) => setErrMsg((err as Error).message),
  });

  const ov = ovQ.data;
  const ds = dsDetailQ.data;
  const activePreviewMediaId = annMediaId || ds?.media?.[0]?.media_asset_id || "";

  return (
    <div className="stack-md">
      <div className="page-header">
        <div>
          <h1>Quality &amp; Benchmarks</h1>
          <p className="page-subtitle">
            Human ground-truth datasets, blinded candidate review, independent 1–5 editorial rubric, WER/CER transcript audits, reproducible benchmarks &amp; model license provenance.
          </p>
        </div>
        {effectiveDsId && ds ? (
          <div className="badge badge-neutral mono">
            Active Dataset: {ds.dataset_key}@v{ds.version} · {ds.status}
          </div>
        ) : null}
      </div>

      {errMsg ? <ErrorBanner message={errMsg} /> : null}
      {infoMsg ? (
        <div className="banner" role="status"><CheckCircle2 size={15} aria-hidden="true" /> <span>{infoMsg}</span></div>
      ) : null}
      {(ov?.warnings ?? []).map((w) => (
        <div key={w} className="banner banner-warn" role="alert">
          <AlertTriangle size={16} aria-hidden="true" /> <span>{w}</span>
        </div>
      ))}

      <div className="btn-group" role="tablist" aria-label="Quality and benchmark sections">
        <button type="button" role="tab" aria-selected={tab === "overview"} className={`btn ${tab === "overview" ? "btn-primary" : ""}`} onClick={() => setTab("overview")}><ClipboardCheck size={14} aria-hidden="true" /> Overview</button>
        <button type="button" role="tab" aria-selected={tab === "datasets"} className={`btn ${tab === "datasets" ? "btn-primary" : ""}`} onClick={() => setTab("datasets")}>Datasets</button>
        <button type="button" role="tab" aria-selected={tab === "annotate"} className={`btn ${tab === "annotate" ? "btn-primary" : ""}`} onClick={() => setTab("annotate")}>Gold Annotation</button>
        <button type="button" role="tab" aria-selected={tab === "review"} className={`btn ${tab === "review" ? "btn-primary" : ""}`} onClick={() => setTab("review")}>Candidate Review</button>
        <button type="button" role="tab" aria-selected={tab === "visual"} className={`btn ${tab === "visual" ? "btn-primary" : ""}`} onClick={() => setTab("visual")}>Visual AI</button>
        <button type="button" role="tab" aria-selected={tab === "benchmarks"} className={`btn ${tab === "benchmarks" ? "btn-primary" : ""}`} onClick={() => setTab("benchmarks")}>Benchmarks</button>
        <button type="button" role="tab" aria-selected={tab === "models"} className={`btn ${tab === "models" ? "btn-primary" : ""}`} onClick={() => setTab("models")}>Model Registry &amp; Licenses</button>
      </div>

      {tab === "overview" && ov ? (
        <div className="stack-md">
          <div className="kpi-grid" style={{ gridTemplateColumns: "repeat(auto-fit, minmax(150px, 1fr))", gap: 10 }}>
            <div className="card"><div className="muted">Datasets</div><div className="mono" style={{ fontSize: 22, fontWeight: 700 }}>{ov.dataset_count}</div></div>
            <div className="card"><div className="muted">Gold Moments</div><div className="mono" style={{ fontSize: 22, fontWeight: 700 }}>{ov.active_gold_annotations}</div></div>
            <div className="card"><div className="muted">Human Reviews</div><div className="mono" style={{ fontSize: 22, fontWeight: 700 }}>{ov.candidate_reviews_count}</div></div>
            <div className="card"><div className="muted">Unreviewed Candidates</div><div className="mono" style={{ fontSize: 22, fontWeight: 700 }}>{ov.unreviewed_candidates_count}</div></div>
            <div className="card"><div className="muted">Benchmark Runs</div><div className="mono" style={{ fontSize: 22, fontWeight: 700 }}>{ov.benchmark_run_count}</div></div>
            <div className="card"><div className="muted">Real Media Enrolled</div><div className="mono" style={{ fontSize: 22, fontWeight: 700 }}>{ov.real_media_member_count}</div></div>
          </div>
          <section className="card stack-sm">
            <div className="card-header"><h2>Content-Type Evaluation Profiles</h2></div>
            <div className="kpi-grid" style={{ gridTemplateColumns: "repeat(auto-fit, minmax(220px, 1fr))", gap: 10 }}>
              {ov.profiles.map((p) => (
                <div key={p.id} style={{ padding: 10, border: "1px solid var(--border-subtle)", borderRadius: 8 }}>
                  <strong>{p.display_name}</strong>
                  <div className="muted" style={{ fontSize: 12, marginTop: 4 }}>{p.notes}</div>
                  <div className="mono muted" style={{ fontSize: 11, marginTop: 6 }}>{p.criteria.join(" · ")}</div>
                </div>
              ))}
            </div>
          </section>
        </div>
      ) : null}

      {tab === "datasets" ? (
        <div className="stack-md">
          <section className="card stack-sm">
            <h2>Create Versioned Evaluation Dataset</h2>
            <div className="grid-2">
              <input className="inline-input" placeholder="Dataset key (e.g. gaming_hindi_q1)" value={dsKey} onChange={(e) => setDsKey(e.target.value)} aria-label="Dataset key" />
              <input className="inline-input" placeholder="Display name" value={dsName} onChange={(e) => setDsName(e.target.value)} aria-label="Dataset name" />
              <select className="inline-select" value={dsContentType} onChange={(e) => setDsContentType(e.target.value)} aria-label="Content type">
                {(ov?.profiles ?? []).map((p) => <option key={p.content_type} value={p.content_type}>{p.display_name}</option>)}
                <option value="general">General</option>
              </select>
              <div className="row-gap">
                <select className="inline-select" style={{ flex: 1 }} value={dsLang} onChange={(e) => setDsLang(e.target.value)} aria-label="Primary language">
                  <option value="en">English</option>
                  <option value="hi">Hindi</option>
                  <option value="hinglish">Hinglish</option>
                  <option value="mixed">Mixed-language</option>
                  <option value="other">Other</option>
                </select>
                <select className="inline-select" style={{ flex: 1 }} value={dsScript} onChange={(e) => setDsScript(e.target.value)} aria-label="Script profile">
                  <option value="latin">Latin</option>
                  <option value="latin_hinglish">Roman Hinglish</option>
                  <option value="devanagari">Devanagari</option>
                  <option value="mixed">Mixed</option>
                </select>
              </div>
            </div>
            <div className="row-between">
              <label className="row-gap" style={{ fontSize: 13 }}><input type="checkbox" checked={dsSynth} onChange={(e) => setDsSynth(e.target.checked)} /> Mark dataset as synthetic fixture</label>
              <button type="button" className="btn btn-primary" disabled={!dsKey || !dsName || createDsMut.isPending} onClick={() => createDsMut.mutate()}>Create Dataset</button>
            </div>
          </section>

          <section className="card stack-sm">
            <h2>Datasets ({(dsListQ.data?.items ?? []).length})</h2>
            {(dsListQ.data?.items ?? []).length === 0 ? (
              <p className="muted">No evaluation datasets created yet.</p>
            ) : (
              <div className="table-wrap">
                <table>
                  <thead><tr><th>Key / Version</th><th>Name</th><th>Content Type</th><th>Lang / Script</th><th>Status</th><th>Media / Gold / Rev</th><th>Action</th></tr></thead>
                  <tbody>
                    {(dsListQ.data?.items ?? []).map((d) => (
                      <tr key={d.id}>
                        <td className="mono">{d.dataset_key}@v{d.version}{d.is_synthetic ? " (synth)" : ""}</td>
                        <td><strong>{d.name}</strong></td>
                        <td>{labelize(d.content_type)}</td>
                        <td className="mono">{d.primary_language} / {d.script_profile}</td>
                        <td><StatusBadge status={d.status} /></td>
                        <td className="mono">{d.media_count ?? 0} / {d.active_annotation_count ?? 0} / {d.review_count ?? 0}</td>
                        <td>
                          <div className="btn-group">
                            <button type="button" className="btn btn-sm" onClick={() => setActiveDatasetId(d.id)}>Select</button>
                            <button type="button" className="btn btn-sm" onClick={() => cloneMut.mutate(d.id)}><Copy size={12} aria-hidden="true" /> Clone v{d.version + 1}</button>
                          </div>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>

          {ds ? (
            <section className="card stack-sm">
              <h2>Enroll Existing Media in {ds.dataset_key}@v{ds.version}</h2>
              <div className="row-gap">
                <select className="inline-select" style={{ flex: 1 }} value={annMediaId} onChange={(e) => setAnnMediaId(e.target.value)} aria-label="Media asset to enroll">
                  <option value="">Select imported local media…</option>
                  {(mediaQ.data?.items ?? []).map((m) => <option key={m.id} value={m.id}>{m.original_filename}</option>)}
                </select>
                <button type="button" className="btn btn-primary" disabled={!annMediaId || addMediaMut.isPending} onClick={() => addMediaMut.mutate(annMediaId)}>Add Reference</button>
              </div>
              <div className="muted">Datasets reference managed assets by UUID + SHA-256 without copying videos.</div>
            </section>
          ) : null}
        </div>
      ) : null}

      {tab === "annotate" ? (
        <div className="stack-md">
          {!ds ? <div className="card muted">Select or create a dataset first.</div> : (
            <div className="grid-2">
              <section className="card stack-sm">
                <h2>Source Preview &amp; Timeline</h2>
                {activePreviewMediaId ? (
                  <>
                    <video ref={videoRef} controls preload="metadata" src={`/api/media/${activePreviewMediaId}/stream`} style={{ width: "100%", borderRadius: 8, background: "#000" }} />
                    <div className="btn-group">
                      <button type="button" className="btn btn-sm" onClick={() => videoRef.current && setAnnStart(videoRef.current.currentTime.toFixed(2))}>Set Start = Current</button>
                      <button type="button" className="btn btn-sm" onClick={() => videoRef.current && setAnnEnd(videoRef.current.currentTime.toFixed(2))}>Set End = Current</button>
                    </div>
                  </>
                ) : <p className="muted">Enroll a media asset in the Datasets tab to preview and annotate.</p>}
              </section>
              <section className="card stack-sm">
                <h2>Add Gold-Standard Moment</h2>
                <div className="row-gap">
                  <input className="inline-input" type="number" step="0.1" value={annStart} onChange={(e) => setAnnStart(e.target.value)} placeholder="Start (s)" aria-label="Annotation start seconds" />
                  <input className="inline-input" type="number" step="0.1" value={annEnd} onChange={(e) => setAnnEnd(e.target.value)} placeholder="End (s)" aria-label="Annotation end seconds" />
                </div>
                <div className="row-gap">
                  <select className="inline-select" style={{ flex: 1 }} value={annCategory} onChange={(e) => setAnnCategory(e.target.value)} aria-label="Event category">
                    {(ov?.event_categories ?? []).map((c) => <option key={c} value={c}>{labelize(c)}</option>)}
                  </select>
                  <select className="inline-select" style={{ flex: 1 }} value={annImportance} onChange={(e) => setAnnImportance(e.target.value)} aria-label="Importance label">
                    <option value="excellent_moment">Excellent moment</option>
                    <option value="good_moment">Good moment</option>
                    <option value="potential_moment">Potential moment</option>
                    <option value="context_only">Context only</option>
                    <option value="not_worth_clipping">Not worth clipping</option>
                  </select>
                </div>
                <input className="inline-input" placeholder="Event description" value={annDesc} onChange={(e) => setAnnDesc(e.target.value)} />
                <input className="inline-input" placeholder="Preceding context" value={annCtxBefore} onChange={(e) => setAnnCtxBefore(e.target.value)} />
                <input className="inline-input" placeholder="Follow-up context" value={annCtxAfter} onChange={(e) => setAnnCtxAfter(e.target.value)} />
                <input className="inline-input" placeholder="Opening hook / why valuable" value={annHook} onChange={(e) => setAnnHook(e.target.value)} />
                <input className="inline-input" placeholder="Value reason" value={annValue} onChange={(e) => setAnnValue(e.target.value)} />
                <label className="row-gap" style={{ fontSize: 13 }}><input type="checkbox" checked={annReaction} onChange={(e) => setAnnReaction(e.target.checked)} /> Reaction inclusion required</label>
                <button type="button" className="btn btn-primary" disabled={!activePreviewMediaId || createAnnMut.isPending} onClick={() => createAnnMut.mutate()}>Save Gold Annotation</button>
              </section>
            </div>
          )}
          {ds && ds.annotations.length > 0 ? (
            <section className="card stack-sm">
              <h2>Active Gold Annotations ({ds.annotations.filter((a) => a.is_active).length})</h2>
              <div className="table-wrap">
                <table>
                  <thead><tr><th>Window</th><th>Category</th><th>Importance</th><th>Description</th><th>Ver</th></tr></thead>
                  <tbody>
                    {ds.annotations.filter((a) => a.is_active).map((a) => (
                      <tr key={a.id}>
                        <td className="mono">{formatTimecode(a.start_sec)} – {formatTimecode(a.end_sec)}</td>
                        <td>{labelize(a.event_category)}</td>
                        <td><StatusBadge status={a.importance_label} /></td>
                        <td>{a.event_description || "—"}</td>
                        <td className="mono">v{a.annotation_version}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          ) : null}
        </div>
      ) : null}

      {tab === "review" ? (
        <div className="stack-md">
          <div className="card row-between">
            <label className="row-gap" style={{ fontSize: 13 }}>
              <input type="checkbox" checked={blindMode} onChange={(e) => setBlindMode(e.target.checked)} />
              <EyeOff size={14} aria-hidden="true" /> <strong>Blinded Evaluation Mode</strong> (hides AI score until initial human judgment is saved)
            </label>
            <div className="row-gap">
              <select className="inline-select" value={rejectReason} onChange={(e) => setRejectReason(e.target.value)} aria-label="Rejection reason">
                {(ov?.rejection_reasons ?? []).map((r) => <option key={r} value={r}>{labelize(r)}</option>)}
              </select>
              <input className="inline-input" placeholder="Rejection note (optional)" value={rejectNote} onChange={(e) => setRejectNote(e.target.value)} />
            </div>
          </div>

          <div className="card stack-sm">
            <h2>Quick Rubric Ratings (Independent 1–5 or N/A — No Weighted Overall Score)</h2>
            <div className="kpi-grid" style={{ gridTemplateColumns: "repeat(auto-fit, minmax(180px, 1fr))", gap: 8 }}>
              {["moment_quality.interest", "context_quality.event_completeness", "hook_quality.opening_strength", "audio_quality.speech_clarity", "subtitle_quality.hinglish_roman_accuracy", "visual_quality.crop_correctness"].map((rk) => (
                <label key={rk} style={{ fontSize: 12 }}>
                  <div className="muted">{labelize(rk.replace(".", " — "))}</div>
                  <select className="inline-select" style={{ width: "100%" }} value={rubricScores[rk] ?? ""} onChange={(e) => setRubricScores((prev) => ({ ...prev, [rk]: e.target.value }))}>
                    <option value="">N/A</option>
                    {[1, 2, 3, 4, 5].map((n) => <option key={n} value={String(n)}>{n} / 5</option>)}
                  </select>
                </label>
              ))}
            </div>
          </div>

          {(candsQ.data?.items ?? []).length === 0 ? (
            <div className="card muted">No generated candidates exist yet. Run the Phase 7 pipeline on an imported video first.</div>
          ) : (
            (candsQ.data?.items ?? []).map((c) => {
              const showScore = !blindMode || revealedIds.includes(c.id);
              return (
                <div key={c.id} className="card row-between">
                  <div>
                    <strong>{c.title}</strong> <StatusBadge status={c.category} />
                    <div className="muted mono">{c.media_filename} · {formatTimecode(c.start_sec)} – {formatTimecode(c.end_sec)}</div>
                    <div className="muted mono">
                      {showScore ? `AI Score: ${c.editorial_score.toFixed(1)}/100 · Conf: ${Math.round(c.evidence_confidence * 100)}%` : "AI Score hidden (blinded review active)"}
                    </div>
                  </div>
                  <div className="btn-group">
                    <button type="button" className="btn btn-sm btn-primary" disabled={!effectiveDsId || reviewMut.isPending} onClick={() => reviewMut.mutate({ candidateId: c.id, decision: "ACCEPT" })}>Accept</button>
                    <button type="button" className="btn btn-sm" disabled={!effectiveDsId || reviewMut.isPending} onClick={() => reviewMut.mutate({ candidateId: c.id, decision: "ACCEPT_WITH_EDIT" })}>Accept w/ Edit</button>
                    <button type="button" className="btn btn-sm" disabled={!effectiveDsId || reviewMut.isPending} onClick={() => reviewMut.mutate({ candidateId: c.id, decision: "NEEDS_REVIEW" })}>Needs Review</button>
                    <button type="button" className="btn btn-sm" disabled={!effectiveDsId || reviewMut.isPending} onClick={() => reviewMut.mutate({ candidateId: c.id, decision: "REJECT" })}>Reject</button>
                  </div>
                </div>
              );
            })
          )}
        </div>
      ) : null}

      {tab === "visual" ? (
        <VisualAnalysisPanel
          candidates={candsQ.data?.items ?? []}
          datasetId={effectiveDsId}
          blindMode={blindMode}
          revealedIds={revealedIds}
        />
      ) : null}

      {tab === "benchmarks" ? (
        <div className="stack-md">
          <section className="card row-between">
            <div>
              <h2>Run Reproducible Benchmark</h2>
              <div className="muted">Freezes dataset snapshot, records config/hash/hardware provenance, and keeps every dimension independent.</div>
            </div>
            <button type="button" className="btn btn-primary" disabled={!effectiveDsId || runBenchMut.isPending} onClick={() => runBenchMut.mutate()}>
              <Play size={14} aria-hidden="true" /> Run &amp; Freeze Dataset
            </button>
          </section>
          {(benchQ.data?.items ?? []).length === 0 ? (
            <div className="card muted">No benchmark runs recorded yet.</div>
          ) : (
            <section className="card stack-sm">
              <h2>Historical Benchmark Runs ({(benchQ.data?.items ?? []).length})</h2>
              <div className="table-wrap">
                <table>
                  <thead><tr><th>Run</th><th>Dataset v</th><th>Content Type</th><th>App / Rules</th><th>Synthetic</th><th>Created</th><th>Export</th></tr></thead>
                  <tbody>
                    {(benchQ.data?.items ?? []).map((b) => (
                      <tr key={b.id}>
                        <td className="mono">{b.id.slice(0, 8)}</td>
                        <td className="mono">v{b.dataset_version}</td>
                        <td>{labelize(b.content_type)}</td>
                        <td className="mono">{b.app_version} / {b.ruleset_version || "—"}</td>
                        <td><StatusBadge status={b.is_synthetic ? "warning" : "ok"} label={b.is_synthetic ? "Synthetic" : "Real"} /></td>
                        <td className="muted mono">{formatDateTime(b.created_at)}</td>
                        <td><a className="btn btn-sm" href={`/api/evaluation/benchmarks/${b.id}/export`} target="_blank" rel="noreferrer">JSON</a></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          )}
        </div>
      ) : null}

      {tab === "models" ? (
        <section className="card stack-sm">
          <div className="card-header">
            <h2>Model Inventory &amp; Authoritative License Audit</h2>
            <button type="button" className="btn btn-sm" onClick={() => refreshModelsMut.mutate()}><RefreshCw size={12} aria-hidden="true" /> Refresh Ollama Tags</button>
          </div>
          <div className="table-wrap">
            <table>
              <thead><tr><th>Model</th><th>Present</th><th>Size / Quant</th><th>License</th><th>Commercial Use</th><th>Redistribution</th><th>Status</th></tr></thead>
              <tbody>
                {(modelsQ.data?.items ?? []).map((m) => (
                  <tr key={m.id}>
                    <td><strong>{m.model_name}</strong><div className="muted" style={{ fontSize: 11 }}>{m.purpose}</div></td>
                    <td><StatusBadge status={m.installed_locally ? "ok" : "unavailable"} label={m.installed_locally ? "Installed" : "Absent"} /></td>
                    <td className="mono">{m.size_bytes > 0 ? formatBytes(m.size_bytes) : "—"} · {m.quantization}</td>
                    <td className="mono"><a href={m.license_source_url} target="_blank" rel="noreferrer">{m.license_spdx}</a></td>
                    <td><StatusBadge status={m.commercial_use_status} /></td>
                    <td><StatusBadge status={m.redistribution_status} /></td>
                    <td><StatusBadge status={m.verification_status} /></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      ) : null}
    </div>
  );
}
