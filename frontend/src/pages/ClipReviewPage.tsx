import { useEffect, useMemo, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Sparkles } from "lucide-react";
import { apiRequest } from "../api/client";
import type { EnrichedCandidate, EvidenceItem, ProjectRecord } from "../api/types";
import { ModalDialog } from "../components/ModalDialog";
import { EmptyState, ErrorBanner, ScoreMeters, StatusBadge } from "../components/Primitives";
import { formatTimecode } from "../utils/format";

export function ClipReviewPage() {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const qc = useQueryClient();
  const [projectFilter, setProjectFilter] = useState(searchParams.get("project") ?? "");
  const [rulePackFilter, setRulePackFilter] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  const [minScore, setMinScore] = useState("");
  const [search, setSearch] = useState("");
  const [selectedIdx, setSelectedIdx] = useState(0);
  const [checkedIds, setCheckedIds] = useState<string[]>([]);
  const [evidenceFor, setEvidenceFor] = useState<EnrichedCandidate | null>(null);
  const [rejectFor, setRejectFor] = useState<EnrichedCandidate | null>(null);
  const [rejectReason, setRejectReason] = useState("");
  const [assignProjId, setAssignProjId] = useState(projectFilter);

  const candsQ = useQuery({
    queryKey: ["candidates", projectFilter, rulePackFilter, statusFilter, minScore, search],
    queryFn: () => {
      const p = new URLSearchParams();
      if (projectFilter) p.set("project_id", projectFilter);
      if (rulePackFilter) p.set("rule_pack_id", rulePackFilter);
      if (statusFilter) p.set("status", statusFilter);
      if (minScore) p.set("min_score", minScore);
      if (search.trim()) p.set("search", search.trim());
      return apiRequest<{ items: EnrichedCandidate[] }>(`/api/candidates?${p.toString()}`);
    },
  });
  const projectsQ = useQuery({
    queryKey: ["projects-nav"],
    queryFn: () => apiRequest<{ items: ProjectRecord[] }>("/api/projects?limit=50"),
  });
  const evidenceQ = useQuery({
    queryKey: ["evidence", evidenceFor?.id],
    queryFn: () => apiRequest<{ items: EvidenceItem[] }>(`/api/candidates/${evidenceFor!.id}/evidence`),
    enabled: Boolean(evidenceFor),
  });

  const actionMut = useMutation({
    mutationFn: async ({
      cand,
      target,
      reason,
      openEditor,
    }: {
      cand: EnrichedCandidate;
      target?: "shortlisted" | "rejected";
      reason?: string;
      openEditor?: boolean;
    }) => {
      const wi = await apiRequest<{ id: string }>("/api/clip-work-items", {
        method: "POST",
        body: { candidate_id: cand.id, project_id: assignProjId || cand.project_id || null },
      });
      if (target) {
        await apiRequest(`/api/clip-work-items/${wi.id}/status`, {
          method: "POST",
          body: { status: target, rejection_reason: reason ?? "" },
        });
      }
      if (openEditor) navigate(`/editor/${wi.id}`);
      return wi;
    },
    onSuccess: () => {
      setRejectFor(null);
      setRejectReason("");
      qc.invalidateQueries({ queryKey: ["candidates"] });
      qc.invalidateQueries({ queryKey: ["overview"] });
    },
  });

  const batchMut = useMutation({
    mutationFn: (action: "shortlist" | "reject") =>
      apiRequest("/api/clip-work-items/batch", {
        method: "POST",
        body: { candidate_ids: checkedIds, action, project_id: assignProjId || null },
      }),
    onSuccess: () => {
      setCheckedIds([]);
      qc.invalidateQueries({ queryKey: ["candidates"] });
    },
  });

  const items = useMemo(() => candsQ.data?.items ?? [], [candsQ.data?.items]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement | null)?.tagName;
      if (tag && ["INPUT", "TEXTAREA", "SELECT"].includes(tag)) return;
      if (items.length === 0) return;
      if (e.key.toLowerCase() === "j") {
        setSelectedIdx((i) => Math.min(items.length - 1, i + 1));
      } else if (e.key.toLowerCase() === "k") {
        setSelectedIdx((i) => Math.max(0, i - 1));
      } else if (e.key.toLowerCase() === "s") {
        actionMut.mutate({ cand: items[selectedIdx], target: "shortlisted" });
      } else if (e.key.toLowerCase() === "e") {
        actionMut.mutate({ cand: items[selectedIdx], openEditor: true });
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [items, selectedIdx, actionMut]);

  const toggleCheck = (id: string) =>
    setCheckedIds((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));

  return (
    <div className="stack-md">
      <div className="page-header">
        <div>
          <h1>Clip Review</h1>
          <p className="page-subtitle">
            Evidence-first candidate moments. Editorial score measures suitability only — never predicted views or virality. Keys: J/K select, S shortlist, E open editor.
          </p>
        </div>
        {checkedIds.length > 0 ? (
          <div className="btn-group">
            <span className="muted">{checkedIds.length} selected</span>
            <button type="button" className="btn btn-primary btn-sm" onClick={() => batchMut.mutate("shortlist")}>
              Shortlist Selected
            </button>
          </div>
        ) : null}
      </div>

      <div className="toolbar">
        <input type="search" aria-label="Search candidates" placeholder="Search title or category…" value={search} onChange={(e) => setSearch(e.target.value)} />
        <select aria-label="Filter by project" value={projectFilter} onChange={(e) => setProjectFilter(e.target.value)}>
          <option value="">All projects</option>
          {(projectsQ.data?.items ?? []).map((p) => (
            <option key={p.id} value={p.id}>{p.name}</option>
          ))}
        </select>
        <select aria-label="Filter by rule pack" value={rulePackFilter} onChange={(e) => setRulePackFilter(e.target.value)}>
          <option value="">All rule packs</option>
          <option value="general">general</option>
          <option value="gta_vi">gta_vi</option>
        </select>
        <select aria-label="Filter by review status" value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)}>
          <option value="">All statuses</option>
          <option value="candidate">Candidate</option>
          <option value="shortlisted">Shortlisted</option>
          <option value="editing">Editing</option>
          <option value="internal_review">Internal Review</option>
          <option value="approved">Approved</option>
          <option value="rejected">Rejected</option>
        </select>
        <input
          type="number"
          min={0}
          max={100}
          style={{ width: 110 }}
          aria-label="Minimum editorial score"
          placeholder="Min score"
          value={minScore}
          onChange={(e) => setMinScore(e.target.value)}
        />
        <select aria-label="Assign target project" value={assignProjId} onChange={(e) => setAssignProjId(e.target.value)}>
          <option value="">Assign project on action…</option>
          {(projectsQ.data?.items ?? []).map((p) => (
            <option key={p.id} value={p.id}>{p.name}</option>
          ))}
        </select>
      </div>

      {candsQ.error ? <ErrorBanner message={(candsQ.error as Error).message} onRetry={() => candsQ.refetch()} /> : null}

      {candsQ.isLoading ? (
        <div className="card muted">Loading candidate moments…</div>
      ) : items.length === 0 ? (
        <div className="card">
          <EmptyState
            icon={<Sparkles size={34} />}
            title="No candidate moments yet"
            description="Run transcription (Phase 3) and moment detection (Phase 4) on imported media to review verifiable candidates here."
          />
        </div>
      ) : (
        <div className="stack-sm">
          {items.map((cand, idx) => (
            <article
              key={cand.id}
              className="card stack-sm"
              style={{ borderColor: idx === selectedIdx ? "var(--accent)" : undefined }}
              onClick={() => setSelectedIdx(idx)}
            >
              <div className="row-between">
                <div className="row-gap">
                  <input
                    type="checkbox"
                    aria-label={`Select candidate ${cand.title}`}
                    checked={checkedIds.includes(cand.id)}
                    onChange={() => toggleCheck(cand.id)}
                  />
                  <div>
                    <strong>{cand.title || cand.category}</strong>
                    <div className="muted">
                      {cand.media_filename} · <span className="mono">{formatTimecode(cand.start_sec)} – {formatTimecode(cand.end_sec)}</span> · pack: <span className="mono">{cand.rule_pack_id}</span>
                      {cand.project_name ? ` · Project: ${cand.project_name}` : ""}
                    </div>
                  </div>
                </div>
                <div className="row-gap">
                  {cand.review_required ? <StatusBadge status="review_required" /> : null}
                  <StatusBadge status={cand.work_item_status} />
                </div>
              </div>

              <ScoreMeters
                editorialScore={cand.editorial_score}
                confidence={cand.evidence_confidence}
                coverage={cand.evidence_coverage}
              />

              {cand.description ? <p style={{ margin: 0, fontSize: 13 }}>{cand.description}</p> : null}

              <div className="row-between">
                <span className="muted">{cand.supporting_evidence_ids.length} supporting evidence record(s) · Category: {cand.category}</span>
                <div className="btn-group">
                  <button type="button" className="btn btn-sm" onClick={() => setEvidenceFor(cand)}>
                    Inspect Evidence
                  </button>
                  <button type="button" className="btn btn-sm" onClick={() => actionMut.mutate({ cand, target: "shortlisted" })}>
                    Shortlist
                  </button>
                  <button type="button" className="btn btn-sm btn-danger" onClick={() => setRejectFor(cand)}>
                    Reject
                  </button>
                  <button type="button" className="btn btn-sm btn-primary" onClick={() => actionMut.mutate({ cand, openEditor: true })}>
                    Open in Editor
                  </button>
                </div>
              </div>
            </article>
          ))}
        </div>
      )}

      <ModalDialog open={Boolean(evidenceFor)} title={`Evidence — ${evidenceFor?.title ?? ""}`} onClose={() => setEvidenceFor(null)}>
        {evidenceQ.isLoading ? (
          <p className="muted">Loading provenance…</p>
        ) : (evidenceQ.data?.items ?? []).length === 0 ? (
          <p className="muted">No evidence records returned.</p>
        ) : (
          <div className="stack-sm">
            {evidenceQ.data!.items.map((ev) => (
              <div key={ev.id} className="card" style={{ padding: "10px 12px" }}>
                <div className="row-between">
                  <strong className="mono">{ev.evidence_type}</strong>
                  <div className="row-gap">
                    <StatusBadge status={ev.layer} />
                    <StatusBadge status={ev.quality_state} />
                  </div>
                </div>
                <div className="muted mono" style={{ marginTop: 4 }}>
                  {formatTimecode(ev.start_sec)} – {formatTimecode(ev.end_sec)} · method: {ev.detection_method} · rule: {ev.rule_id}
                </div>
                <pre className="mono" style={{ margin: "6px 0 0", fontSize: 11.5, whiteSpace: "pre-wrap", color: "var(--text-secondary)" }}>
                  {JSON.stringify(ev.raw_measurement, null, 2)}
                </pre>
              </div>
            ))}
          </div>
        )}
      </ModalDialog>

      <ModalDialog
        open={Boolean(rejectFor)}
        title="Reject Candidate"
        onClose={() => setRejectFor(null)}
        footer={
          <>
            <button type="button" className="btn" autoFocus onClick={() => setRejectFor(null)}>Cancel</button>
            <button
              type="button"
              className="btn btn-danger"
              onClick={() => rejectFor && actionMut.mutate({ cand: rejectFor, target: "rejected", reason: rejectReason })}
            >
              Confirm Reject
            </button>
          </>
        }
      >
        <div className="form-field">
          <label htmlFor="reject-reason-input">Rejection Reason (preserved in history)</label>
          <textarea
            id="reject-reason-input"
            value={rejectReason}
            onChange={(e) => setRejectReason(e.target.value)}
            placeholder="e.g., Audio spike from explosion only; no reaction or context."
          />
        </div>
      </ModalDialog>
    </div>
  );
}
