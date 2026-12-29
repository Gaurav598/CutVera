"""Centralized workflow state machines for Projects and Clip Work Items."""

from __future__ import annotations

from enum import Enum


class ProjectStatus(str, Enum):
    PLANNING = "planning"
    AWAITING_MEDIA = "awaiting_media"
    MEDIA_READY = "media_ready"
    PROCESSING = "processing"
    EDITING = "editing"
    INTERNAL_REVIEW = "internal_review"
    CLIENT_REVIEW = "client_review"
    REVISION_REQUESTED = "revision_requested"
    APPROVED = "approved"
    DELIVERY_READY = "delivery_ready"
    DELIVERED = "delivered"
    ARCHIVED = "archived"


class WorkItemStatus(str, Enum):
    CANDIDATE = "candidate"
    SHORTLISTED = "shortlisted"
    EDITING = "editing"
    RENDERING = "rendering"
    INTERNAL_REVIEW = "internal_review"
    REVISION_REQUESTED = "revision_requested"
    APPROVED = "approved"
    DELIVERY_READY = "delivery_ready"
    DELIVERED = "delivered"
    REJECTED = "rejected"


PROJECT_TRANSITIONS: dict[ProjectStatus, frozenset[ProjectStatus]] = {
    ProjectStatus.PLANNING: frozenset({
        ProjectStatus.AWAITING_MEDIA,
        ProjectStatus.MEDIA_READY,
        ProjectStatus.ARCHIVED,
    }),
    ProjectStatus.AWAITING_MEDIA: frozenset({
        ProjectStatus.MEDIA_READY,
        ProjectStatus.PLANNING,
        ProjectStatus.ARCHIVED,
    }),
    ProjectStatus.MEDIA_READY: frozenset({
        ProjectStatus.PROCESSING,
        ProjectStatus.EDITING,
        ProjectStatus.AWAITING_MEDIA,
        ProjectStatus.ARCHIVED,
    }),
    ProjectStatus.PROCESSING: frozenset({
        ProjectStatus.EDITING,
        ProjectStatus.MEDIA_READY,
        ProjectStatus.INTERNAL_REVIEW,
        ProjectStatus.ARCHIVED,
    }),
    ProjectStatus.EDITING: frozenset({
        ProjectStatus.PROCESSING,
        ProjectStatus.INTERNAL_REVIEW,
        ProjectStatus.ARCHIVED,
    }),
    ProjectStatus.INTERNAL_REVIEW: frozenset({
        ProjectStatus.EDITING,
        ProjectStatus.REVISION_REQUESTED,
        ProjectStatus.CLIENT_REVIEW,
        ProjectStatus.APPROVED,
        ProjectStatus.ARCHIVED,
    }),
    ProjectStatus.CLIENT_REVIEW: frozenset({
        ProjectStatus.REVISION_REQUESTED,
        ProjectStatus.APPROVED,
        ProjectStatus.INTERNAL_REVIEW,
        ProjectStatus.ARCHIVED,
    }),
    ProjectStatus.REVISION_REQUESTED: frozenset({
        ProjectStatus.EDITING,
        ProjectStatus.PROCESSING,
        ProjectStatus.INTERNAL_REVIEW,
        ProjectStatus.ARCHIVED,
    }),
    ProjectStatus.APPROVED: frozenset({
        ProjectStatus.DELIVERY_READY,
        ProjectStatus.REVISION_REQUESTED,
        ProjectStatus.ARCHIVED,
    }),
    ProjectStatus.DELIVERY_READY: frozenset({
        ProjectStatus.DELIVERED,
        ProjectStatus.REVISION_REQUESTED,
        ProjectStatus.APPROVED,
        ProjectStatus.ARCHIVED,
    }),
    ProjectStatus.DELIVERED: frozenset({
        ProjectStatus.REVISION_REQUESTED,
        ProjectStatus.ARCHIVED,
    }),
    ProjectStatus.ARCHIVED: frozenset({
        ProjectStatus.PLANNING,
        ProjectStatus.MEDIA_READY,
    }),
}

WORK_ITEM_TRANSITIONS: dict[WorkItemStatus, frozenset[WorkItemStatus]] = {
    WorkItemStatus.CANDIDATE: frozenset({
        WorkItemStatus.SHORTLISTED,
        WorkItemStatus.EDITING,
        WorkItemStatus.REJECTED,
    }),
    WorkItemStatus.SHORTLISTED: frozenset({
        WorkItemStatus.EDITING,
        WorkItemStatus.RENDERING,
        WorkItemStatus.REJECTED,
        WorkItemStatus.CANDIDATE,
    }),
    WorkItemStatus.EDITING: frozenset({
        WorkItemStatus.RENDERING,
        WorkItemStatus.INTERNAL_REVIEW,
        WorkItemStatus.SHORTLISTED,
        WorkItemStatus.REJECTED,
    }),
    WorkItemStatus.RENDERING: frozenset({
        WorkItemStatus.INTERNAL_REVIEW,
        WorkItemStatus.EDITING,
        WorkItemStatus.REVISION_REQUESTED,
    }),
    WorkItemStatus.INTERNAL_REVIEW: frozenset({
        WorkItemStatus.EDITING,
        WorkItemStatus.REVISION_REQUESTED,
        WorkItemStatus.APPROVED,
        WorkItemStatus.REJECTED,
    }),
    WorkItemStatus.REVISION_REQUESTED: frozenset({
        WorkItemStatus.EDITING,
        WorkItemStatus.RENDERING,
        WorkItemStatus.REJECTED,
    }),
    WorkItemStatus.APPROVED: frozenset({
        WorkItemStatus.DELIVERY_READY,
        WorkItemStatus.REVISION_REQUESTED,
        WorkItemStatus.INTERNAL_REVIEW,
    }),
    WorkItemStatus.DELIVERY_READY: frozenset({
        WorkItemStatus.DELIVERED,
        WorkItemStatus.APPROVED,
        WorkItemStatus.REVISION_REQUESTED,
    }),
    WorkItemStatus.DELIVERED: frozenset({
        WorkItemStatus.REVISION_REQUESTED,
    }),
    WorkItemStatus.REJECTED: frozenset({
        WorkItemStatus.CANDIDATE,
        WorkItemStatus.SHORTLISTED,
    }),
}


class InvalidWorkflowTransitionError(ValueError):
    """Raised when a project or clip work item transition violates the workflow table."""


def ensure_project_transition(current: str, target: str) -> ProjectStatus:
    cur = ProjectStatus(current)
    tgt = ProjectStatus(target)
    if tgt == cur:
        return tgt
    allowed = PROJECT_TRANSITIONS.get(cur, frozenset())
    if tgt not in allowed:
        valid = ", ".join(sorted(s.value for s in allowed))
        raise InvalidWorkflowTransitionError(
            f"Project transition '{cur.value}' -> '{tgt.value}' is not allowed. Allowed: {valid or 'none'}."
        )
    return tgt


def ensure_work_item_transition(current: str, target: str) -> WorkItemStatus:
    cur = WorkItemStatus(current)
    tgt = WorkItemStatus(target)
    if tgt == cur:
        return tgt
    allowed = WORK_ITEM_TRANSITIONS.get(cur, frozenset())
    if tgt not in allowed:
        valid = ", ".join(sorted(s.value for s in allowed))
        raise InvalidWorkflowTransitionError(
            f"Clip transition '{cur.value}' -> '{tgt.value}' is not allowed. Allowed: {valid or 'none'}."
        )
    return tgt
