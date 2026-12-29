import React from "react";
import { labelize } from "../utils/format";

function toneForStatus(status: string): string {
  const s = status.toLowerCase();
  if (["ok", "pass", "completed", "approved", "delivered", "active", "verified", "paid", "media_ready", "ready", "finalized", "recovered", "evaluated", "accept", "permissive", "verified_upstream", "allowed_with_notice", "connected", "published", "uploaded"].includes(s)) {
    return "badge-ok";
  }
  if (["warning", "waiting_for_input", "waiting_for_source", "paused", "reconnecting", "partial", "recovery_required", "upcoming", "ended_archive_status_unknown", "metadata_unavailable", "not_currently_live", "review_required", "internal_review", "client_review", "revision_requested", "pending", "quoted", "shortlisted", "annotating", "ready_for_evaluation", "accept_with_edit", "needs_review", "permissive_with_notice", "review_quant_wrapper", "needs_attention", "scheduled", "awaiting_approval", "ready_to_publish", "partially_published", "permission_missing", "rate_limited", "delayed_48_72h"].includes(s)) {
    return "badge-warn";
  }
  if (["failed", "rejected", "reject", "interrupted", "cancelled", "aborted", "expired", "corrupt", "missing", "unsupported", "unavailable", "private_or_auth_required", "restricted", "revoked", "disconnected", "error"].includes(s)) {
    return "badge-danger";
  }
  if (["running", "processing", "rendering", "editing", "queued", "validating", "capturing", "live_now", "finalizing", "copying", "probing", "delivery_ready", "evaluating", "draft", "uploading", "validating_media", "preparing_media_delivery", "creating_container", "processing_container", "publishing", "serving", "staged"].includes(s)) {
    return "badge-info";
  }
  return "badge-neutral";
}

export function StatusBadge({ status, label }: { status: string; label?: string }) {
  return <span className={`badge ${toneForStatus(status)}`}>{label ?? labelize(status)}</span>;
}

export function ScoreMeters({
  editorialScore,
  confidence,
  coverage,
}: {
  editorialScore: number;
  confidence: number;
  coverage: number;
}) {
  return (
    <div className="meter-row" aria-label="Editorial score, evidence confidence, and evidence coverage">
      <div className="meter">
        <div className="meter-head">
          <span>Editorial</span>
          <strong className="mono">{Math.round(editorialScore)}/100</strong>
        </div>
        <div className="meter-track" role="progressbar" aria-valuenow={Math.round(editorialScore)} aria-valuemin={0} aria-valuemax={100} aria-label="Editorial suitability score">
          <div className="meter-fill-score" style={{ width: `${Math.max(0, Math.min(100, editorialScore))}%` }} />
        </div>
      </div>
      <div className="meter">
        <div className="meter-head">
          <span>Confidence</span>
          <strong className="mono">{Math.round(confidence * 100)}%</strong>
        </div>
        <div className="meter-track" role="progressbar" aria-valuenow={Math.round(confidence * 100)} aria-valuemin={0} aria-valuemax={100} aria-label="Evidence confidence">
          <div className="meter-fill-conf" style={{ width: `${Math.max(0, Math.min(100, confidence * 100))}%` }} />
        </div>
      </div>
      <div className="meter">
        <div className="meter-head">
          <span>Coverage</span>
          <strong className="mono">{Math.round(coverage * 100)}%</strong>
        </div>
        <div className="meter-track" role="progressbar" aria-valuenow={Math.round(coverage * 100)} aria-valuemin={0} aria-valuemax={100} aria-label="Evidence coverage">
          <div className="meter-fill-cov" style={{ width: `${Math.max(0, Math.min(100, coverage * 100))}%` }} />
        </div>
      </div>
    </div>
  );
}

export function EmptyState({
  icon,
  title,
  description,
  action,
}: {
  icon: React.ReactNode;
  title: string;
  description: string;
  action?: React.ReactNode;
}) {
  return (
    <div className="empty-state">
      <div aria-hidden="true">{icon}</div>
      <h2>{title}</h2>
      <p style={{ maxWidth: 480, margin: "0 auto 14px" }}>{description}</p>
      {action}
    </div>
  );
}

export function ErrorBanner({ message, onRetry }: { message: string; onRetry?: () => void }) {
  return (
    <div className="banner banner-danger" role="alert">
      <div style={{ flex: 1 }}>
        <strong>Error:</strong> {message}
      </div>
      {onRetry ? (
        <button type="button" className="btn btn-sm" onClick={onRetry}>
          Retry
        </button>
      ) : null}
    </div>
  );
}
