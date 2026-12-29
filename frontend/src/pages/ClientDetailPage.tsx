import { FormEvent, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowLeft } from "lucide-react";
import { apiRequest } from "../api/client";
import type { BrandProfileItem, ClientRecord } from "../api/types";
import { ErrorBanner, StatusBadge } from "../components/Primitives";
import { formatDate, formatDateTime } from "../utils/format";

export function ClientDetailPage() {
  const { clientId } = useParams<{ clientId: string }>();
  const qc = useQueryClient();
  const [noteText, setNoteText] = useState("");
  const [noteType, setNoteType] = useState<"general" | "feedback" | "brand" | "delivery">("general");
  const [selectedBrand, setSelectedBrand] = useState("");

  const clientQ = useQuery({
    queryKey: ["client", clientId],
    queryFn: () => apiRequest<ClientRecord>(`/api/clients/${clientId}`),
    enabled: Boolean(clientId),
  });
  const brandsQ = useQuery({
    queryKey: ["brands"],
    queryFn: () => apiRequest<{ items: BrandProfileItem[] }>("/api/brands"),
  });

  const noteMut = useMutation({
    mutationFn: () =>
      apiRequest(`/api/clients/${clientId}/notes`, {
        method: "POST",
        body: { note_type: noteType, content: noteText.trim() },
      }),
    onSuccess: () => {
      setNoteText("");
      qc.invalidateQueries({ queryKey: ["client", clientId] });
    },
  });

  const brandMut = useMutation({
    mutationFn: (brandId: string) =>
      apiRequest(`/api/clients/${clientId}/brands`, {
        method: "POST",
        body: { brand_id: brandId, is_default: true },
      }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["client", clientId] });
    },
  });

  const statusMut = useMutation({
    mutationFn: (action: "archive" | "restore") =>
      apiRequest(`/api/clients/${clientId}/${action}`, { method: "POST" }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["client", clientId] });
      qc.invalidateQueries({ queryKey: ["clients"] });
    },
  });

  if (clientQ.error) return <ErrorBanner message={(clientQ.error as Error).message} />;
  if (clientQ.isLoading || !clientQ.data) return <div className="card muted">Loading client…</div>;

  const c = clientQ.data;
  const latestBrands = Array.from(new Map((brandsQ.data?.items ?? []).map((b) => [b.brand_id, b])).values());

  const onAddNote = (e: FormEvent) => {
    e.preventDefault();
    if (noteText.trim()) noteMut.mutate();
  };

  return (
    <div className="stack-md">
      <div className="page-header">
        <div>
          <Link to="/clients" className="muted" style={{ display: "inline-flex", alignItems: "center", gap: 4 }}>
            <ArrowLeft size={13} aria-hidden="true" /> Back to Clients
          </Link>
          <h1 style={{ marginTop: 4 }}>{c.display_name} <StatusBadge status={c.status} /></h1>
          <p className="page-subtitle">
            {c.content_niche || "General"} · Language: {c.preferred_language} · Updated {formatDate(c.updated_at)}
          </p>
        </div>
        <div className="btn-group">
          <Link to="/projects" className="btn btn-primary">New Project</Link>
          <button
            type="button"
            className="btn"
            onClick={() => statusMut.mutate(c.status === "active" ? "archive" : "restore")}
          >
            {c.status === "active" ? "Archive Client" : "Restore Client"}
          </button>
        </div>
      </div>

      <div className="grid-2">
        <section className="card stack-sm">
          <div className="card-header"><h2>Private Contact &amp; Brief</h2></div>
          <div className="muted">Stored strictly in local SQLite — never printed to application logs.</div>
          <div><strong>Contact:</strong> {c.contact_person || "—"}</div>
          <div><strong>Email:</strong> {c.business_email || "—"}</div>
          <div><strong>Phone:</strong> {c.phone || "—"}</div>
          <div><strong>Description:</strong> {c.description || "—"}</div>
          <div><strong>Notes:</strong> {c.notes || "—"}</div>
        </section>

        <section className="card stack-sm">
          <div className="card-header"><h2>Default Brand Isolation</h2></div>
          <div>
            Current Default:{" "}
            {c.default_brand_id ? (
              <span className="badge badge-accent mono">{c.default_brand_id}@v{c.default_brand_version ?? 1}</span>
            ) : (
              <span className="badge badge-warn">Not Assigned</span>
            )}
          </div>
          <div className="row-gap">
            <label htmlFor="assign-brand-sel" className="visually-hidden">Assign brand profile</label>
            <select
              id="assign-brand-sel"
              className="inline-select"
              style={{ flex: 1 }}
              value={selectedBrand}
              onChange={(e) => setSelectedBrand(e.target.value)}
            >
              <option value="">Choose brand kit…</option>
              {latestBrands.map((b) => (
                <option key={b.id} value={b.brand_id}>{b.display_name} (v{b.version})</option>
              ))}
            </select>
            <button
              type="button"
              className="btn btn-primary btn-sm"
              disabled={!selectedBrand || brandMut.isPending}
              onClick={() => brandMut.mutate(selectedBrand)}
            >
              Set Default
            </button>
          </div>
          {(c.brand_assignments ?? []).length > 0 ? (
            <div className="stack-sm" style={{ marginTop: 6 }}>
              <span className="muted">Assignment History</span>
              {c.brand_assignments!.map((ba) => (
                <div key={ba.id} className="row-between muted">
                  <span className="mono">{ba.brand_id}@v{ba.brand_version}</span>
                  <span>{ba.is_default ? "Default" : "Previous"} · {formatDate(ba.created_at)}</span>
                </div>
              ))}
            </div>
          ) : null}
        </section>

        <section className="card stack-sm">
          <div className="card-header"><h2>Projects ({(c.projects ?? []).length})</h2></div>
          {(c.projects ?? []).length === 0 ? (
            <p className="muted">No projects assigned to this client yet.</p>
          ) : (
            (c.projects ?? []).map((p) => (
              <div key={p.id} className="row-between" style={{ padding: "6px 0", borderBottom: "1px solid var(--border-subtle)" }}>
                <div>
                  <Link to={`/projects/${p.id}`}><strong>{p.name}</strong></Link>
                  <div className="muted">{p.approved_count ?? 0}/{p.requested_clip_count} clips</div>
                </div>
                <StatusBadge status={p.status} />
              </div>
            ))
          )}
        </section>

        <section className="card stack-sm">
          <div className="card-header"><h2>Deliveries ({(c.deliveries ?? []).length})</h2></div>
          {(c.deliveries ?? []).length === 0 ? (
            <p className="muted">No delivery packages created for this client yet.</p>
          ) : (
            (c.deliveries ?? []).map((d) => (
              <div key={d.id} className="row-between" style={{ padding: "6px 0", borderBottom: "1px solid var(--border-subtle)" }}>
                <div>
                  <strong>{d.label}</strong>
                  <div className="muted">{d.item_count} clips · {formatDate(d.created_at)}</div>
                </div>
                <StatusBadge status={d.status} />
              </div>
            ))
          )}
        </section>
      </div>

      <section className="card stack-sm">
        <div className="card-header"><h2>Client Notes &amp; Offline Feedback Log</h2></div>
        <form onSubmit={onAddNote} className="row-gap">
          <select className="inline-select" style={{ width: 140 }} value={noteType} onChange={(e) => setNoteType(e.target.value as typeof noteType)} aria-label="Note type">
            <option value="general">General</option>
            <option value="feedback">Feedback</option>
            <option value="brand">Brand</option>
            <option value="delivery">Delivery</option>
          </select>
          <input
            className="inline-input"
            style={{ flex: 1 }}
            placeholder="Record feedback received outside CutVera…"
            value={noteText}
            onChange={(e) => setNoteText(e.target.value)}
            aria-label="Client note text"
          />
          <button type="submit" className="btn btn-primary btn-sm" disabled={!noteText.trim() || noteMut.isPending}>Add Note</button>
        </form>
        {(c.notes_history ?? []).map((n) => (
          <div key={n.id} style={{ padding: "6px 0", borderBottom: "1px solid var(--border-subtle)" }}>
            <div className="row-between">
              <StatusBadge status={n.note_type} />
              <span className="muted mono">{formatDateTime(n.created_at)}</span>
            </div>
            <div style={{ marginTop: 4 }}>{n.content}</div>
          </div>
        ))}
      </section>
    </div>
  );
}
