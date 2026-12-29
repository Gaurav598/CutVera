import { FormEvent, useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Plus, Users } from "lucide-react";
import { apiRequest } from "../api/client";
import type { BrandProfileItem, ClientRecord, ExportProfileItem } from "../api/types";
import { ModalDialog } from "../components/ModalDialog";
import { EmptyState, ErrorBanner, StatusBadge } from "../components/Primitives";
import { formatDate } from "../utils/format";

export function ClientsPage() {
  const qc = useQueryClient();
  const [search, setSearch] = useState("");
  const [statusFilter, setStatusFilter] = useState("active");
  const [openCreate, setOpenCreate] = useState(false);
  const [formErr, setFormErr] = useState<string | null>(null);
  const [form, setForm] = useState({
    display_name: "",
    contact_person: "",
    business_email: "",
    phone: "",
    content_niche: "",
    preferred_language: "auto",
    default_brand_id: "",
    default_export_profile_id: "youtube_shorts",
    description: "",
    notes: "",
  });

  const clientsQ = useQuery({
    queryKey: ["clients", statusFilter, search],
    queryFn: () => {
      const params = new URLSearchParams();
      if (statusFilter !== "all") params.set("status", statusFilter);
      if (search.trim()) params.set("search", search.trim());
      return apiRequest<{ items: ClientRecord[] }>(`/api/clients?${params.toString()}`);
    },
  });
  const brandsQ = useQuery({
    queryKey: ["brands"],
    queryFn: () => apiRequest<{ items: BrandProfileItem[] }>("/api/brands"),
  });
  const exportsQ = useQuery({
    queryKey: ["export-profiles"],
    queryFn: () => apiRequest<{ items: ExportProfileItem[] }>("/api/export-profiles"),
  });

  const createMut = useMutation({
    mutationFn: () =>
      apiRequest<ClientRecord>("/api/clients", {
        method: "POST",
        body: {
          ...form,
          default_brand_id: form.default_brand_id || null,
          default_export_profile_id: form.default_export_profile_id || null,
        },
      }),
    onSuccess: () => {
      setOpenCreate(false);
      setFormErr(null);
      setForm({
        display_name: "",
        contact_person: "",
        business_email: "",
        phone: "",
        content_niche: "",
        preferred_language: "auto",
        default_brand_id: "",
        default_export_profile_id: "youtube_shorts",
        description: "",
        notes: "",
      });
      qc.invalidateQueries({ queryKey: ["clients"] });
      qc.invalidateQueries({ queryKey: ["overview"] });
    },
    onError: (err) => setFormErr((err as Error).message),
  });

  const statusMut = useMutation({
    mutationFn: ({ id, action }: { id: string; action: "archive" | "restore" }) =>
      apiRequest<ClientRecord>(`/api/clients/${id}/${action}`, { method: "POST" }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["clients"] });
      qc.invalidateQueries({ queryKey: ["overview"] });
    },
  });

  const latestBrands = Array.from(
    new Map((brandsQ.data?.items ?? []).map((b) => [b.brand_id, b])).values(),
  );

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (!form.display_name.trim()) {
      setFormErr("Client business/display name is required.");
      return;
    }
    createMut.mutate();
  };

  return (
    <div className="stack-md">
      <div className="page-header">
        <div>
          <h1>Clients</h1>
          <p className="page-subtitle">
            Local client records with isolated brand &amp; export defaults. Contact details stay local and are never logged.
          </p>
        </div>
        <button type="button" className="btn btn-primary" onClick={() => setOpenCreate(true)}>
          <Plus size={15} aria-hidden="true" /> New Client
        </button>
      </div>

      <div className="toolbar">
        <label htmlFor="client-search" className="visually-hidden">Search clients</label>
        <input
          id="client-search"
          type="search"
          placeholder="Search name, contact, or niche…"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
        />
        <label htmlFor="client-status" className="visually-hidden">Filter status</label>
        <select id="client-status" value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)}>
          <option value="active">Active</option>
          <option value="archived">Archived</option>
          <option value="all">All</option>
        </select>
      </div>

      {clientsQ.error ? <ErrorBanner message={(clientsQ.error as Error).message} onRetry={() => clientsQ.refetch()} /> : null}

      {clientsQ.isLoading ? (
        <div className="card muted">Loading clients…</div>
      ) : (clientsQ.data?.items ?? []).length === 0 ? (
        <div className="card">
          <EmptyState
            icon={<Users size={34} />}
            title="No clients found"
            description="Create a local client record to organize projects, brand kits, edit drafts, and delivery packages cleanly."
            action={
              <button type="button" className="btn btn-primary" onClick={() => setOpenCreate(true)}>
                <Plus size={14} aria-hidden="true" /> Create First Client
              </button>
            }
          />
        </div>
      ) : (
        <div className="table-wrapper" role="region" aria-label="Clients list" tabIndex={0}>
          <table className="data-table">
            <caption>Local client roster ({clientsQ.data!.items.length})</caption>
            <thead>
              <tr>
                <th scope="col">Client</th>
                <th scope="col">Niche</th>
                <th scope="col">Brand Kit</th>
                <th scope="col">Projects</th>
                <th scope="col">Deliveries</th>
                <th scope="col">Status</th>
                <th scope="col">Updated</th>
                <th scope="col">Actions</th>
              </tr>
            </thead>
            <tbody>
              {clientsQ.data!.items.map((c) => (
                <tr key={c.id}>
                  <th scope="row">
                    <Link to={`/clients/${c.id}`}>{c.display_name}</Link>
                    {c.contact_person ? <div className="muted">{c.contact_person}</div> : null}
                  </th>
                  <td>{c.content_niche || "—"}</td>
                  <td>{c.default_brand_id ? <span className="mono">{c.default_brand_id}</span> : <span className="badge badge-warn">Unassigned</span>}</td>
                  <td className="mono">{c.project_count ?? 0}</td>
                  <td className="mono">{c.delivery_count ?? 0}</td>
                  <td><StatusBadge status={c.status} /></td>
                  <td className="muted mono">{formatDate(c.updated_at)}</td>
                  <td>
                    <div className="row-gap">
                      <Link to={`/clients/${c.id}`} className="btn btn-sm">Open</Link>
                      {c.status === "active" ? (
                        <button
                          type="button"
                          className="btn btn-sm"
                          onClick={() => statusMut.mutate({ id: c.id, action: "archive" })}
                        >
                          Archive
                        </button>
                      ) : (
                        <button
                          type="button"
                          className="btn btn-sm"
                          onClick={() => statusMut.mutate({ id: c.id, action: "restore" })}
                        >
                          Restore
                        </button>
                      )}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <ModalDialog
        open={openCreate}
        title="Create Client"
        onClose={() => setOpenCreate(false)}
        footer={
          <>
            <button type="button" className="btn" onClick={() => setOpenCreate(false)}>Cancel</button>
            <button type="submit" form="create-client-form" className="btn btn-primary" disabled={createMut.isPending}>
              {createMut.isPending ? "Saving…" : "Create Client"}
            </button>
          </>
        }
      >
        <form id="create-client-form" className="form-grid" onSubmit={handleSubmit}>
          {formErr ? <div className="form-field full"><ErrorBanner message={formErr} /></div> : null}
          <div className="form-field full">
            <label htmlFor="c-name">Business / Display Name *</label>
            <input id="c-name" autoFocus required value={form.display_name} onChange={(e) => setForm({ ...form, display_name: e.target.value })} />
          </div>
          <div className="form-field">
            <label htmlFor="c-contact">Contact Person</label>
            <input id="c-contact" value={form.contact_person} onChange={(e) => setForm({ ...form, contact_person: e.target.value })} />
          </div>
          <div className="form-field">
            <label htmlFor="c-email">Business Email</label>
            <input id="c-email" type="email" value={form.business_email} onChange={(e) => setForm({ ...form, business_email: e.target.value })} />
          </div>
          <div className="form-field">
            <label htmlFor="c-phone">Phone</label>
            <input id="c-phone" value={form.phone} onChange={(e) => setForm({ ...form, phone: e.target.value })} />
          </div>
          <div className="form-field">
            <label htmlFor="c-niche">Content Niche</label>
            <input id="c-niche" placeholder="Gaming, Podcast, Commentary…" value={form.content_niche} onChange={(e) => setForm({ ...form, content_niche: e.target.value })} />
          </div>
          <div className="form-field">
            <label htmlFor="c-lang">Preferred Language</label>
            <select id="c-lang" value={form.preferred_language} onChange={(e) => setForm({ ...form, preferred_language: e.target.value })}>
              <option value="auto">Auto</option>
              <option value="en">English</option>
              <option value="hi">Hindi</option>
              <option value="hinglish">Hinglish (Roman)</option>
            </select>
          </div>
          <div className="form-field">
            <label htmlFor="c-brand">Default Brand Profile</label>
            <select id="c-brand" value={form.default_brand_id} onChange={(e) => setForm({ ...form, default_brand_id: e.target.value })}>
              <option value="">None (warn per project)</option>
              {latestBrands.map((b) => (
                <option key={b.id} value={b.brand_id}>{b.display_name} (v{b.version})</option>
              ))}
            </select>
          </div>
          <div className="form-field full">
            <label htmlFor="c-export">Default Export Profile</label>
            <select id="c-export" value={form.default_export_profile_id} onChange={(e) => setForm({ ...form, default_export_profile_id: e.target.value })}>
              {(exportsQ.data?.items ?? []).map((p) => (
                <option key={p.id} value={p.profile_id}>{p.display_name}</option>
              ))}
            </select>
          </div>
          <div className="form-field full">
            <label htmlFor="c-brief">Brief / Description</label>
            <textarea id="c-brief" value={form.description} onChange={(e) => setForm({ ...form, description: e.target.value })} />
          </div>
          <div className="form-field full">
            <label htmlFor="c-notes">Internal Notes</label>
            <textarea id="c-notes" value={form.notes} onChange={(e) => setForm({ ...form, notes: e.target.value })} />
          </div>
        </form>
      </ModalDialog>
    </div>
  );
}
