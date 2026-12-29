import { FormEvent, useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { FolderKanban, Plus } from "lucide-react";
import { apiRequest } from "../api/client";
import type { BrandProfileItem, ClientRecord, ExportProfileItem, ProjectRecord } from "../api/types";
import { ModalDialog } from "../components/ModalDialog";
import { EmptyState, ErrorBanner, StatusBadge } from "../components/Primitives";
import { PROJECT_STATUSES, formatDate, labelize } from "../utils/format";

export function ProjectsPage() {
  const qc = useQueryClient();
  const [search, setSearch] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  const [openCreate, setOpenCreate] = useState(false);
  const [formErr, setFormErr] = useState<string | null>(null);
  const [form, setForm] = useState({
    client_id: "",
    name: "",
    content_type: "gaming",
    requested_clip_count: 5,
    required_aspect_ratio: "9:16" as "9:16" | "4:5" | "1:1",
    brand_profile_id: "",
    export_profile_id: "youtube_shorts",
    deadline_at: "",
    quoted_fee: "",
    agreed_fee: "",
    currency: "INR",
    payment_status: "unquoted",
    content_brief: "",
  });

  const projectsQ = useQuery({
    queryKey: ["projects", statusFilter, search],
    queryFn: () => {
      const p = new URLSearchParams();
      if (statusFilter) p.set("status", statusFilter);
      if (search.trim()) p.set("search", search.trim());
      return apiRequest<{ items: ProjectRecord[] }>(`/api/projects?${p.toString()}`);
    },
  });
  const clientsQ = useQuery({
    queryKey: ["clients-for-proj"],
    queryFn: () => apiRequest<{ items: ClientRecord[] }>("/api/clients?status=active"),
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
      apiRequest<ProjectRecord>("/api/projects", {
        method: "POST",
        body: {
          client_id: form.client_id,
          name: form.name.trim(),
          content_type: form.content_type,
          requested_clip_count: Number(form.requested_clip_count) || 0,
          required_aspect_ratio: form.required_aspect_ratio,
          brand_profile_id: form.brand_profile_id || null,
          export_profile_id: form.export_profile_id || null,
          deadline_at: form.deadline_at || null,
          quoted_fee: form.quoted_fee !== "" ? Number(form.quoted_fee) : null,
          agreed_fee: form.agreed_fee !== "" ? Number(form.agreed_fee) : null,
          currency: form.currency,
          payment_status: form.payment_status,
          content_brief: form.content_brief,
        },
      }),
    onSuccess: () => {
      setOpenCreate(false);
      setFormErr(null);
      qc.invalidateQueries({ queryKey: ["projects"] });
      qc.invalidateQueries({ queryKey: ["projects-nav"] });
      qc.invalidateQueries({ queryKey: ["overview"] });
    },
    onError: (err) => setFormErr((err as Error).message),
  });

  const latestBrands = Array.from(new Map((brandsQ.data?.items ?? []).map((b) => [b.brand_id, b])).values());

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (!form.client_id || !form.name.trim()) {
      setFormErr("Select a client and enter a project name.");
      return;
    }
    createMut.mutate();
  };

  return (
    <div className="stack-md">
      <div className="page-header">
        <div>
          <h1>Projects</h1>
          <p className="page-subtitle">
            Strict 12-state deliverable lifecycle with explicit brand isolation and optional fee tracking records.
          </p>
        </div>
        <button type="button" className="btn btn-primary" onClick={() => setOpenCreate(true)}>
          <Plus size={15} aria-hidden="true" /> New Project
        </button>
      </div>

      <div className="toolbar">
        <input
          type="search"
          aria-label="Search projects"
          placeholder="Search project, client, or niche…"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
        />
        <select aria-label="Filter by project status" value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)}>
          <option value="">All statuses</option>
          {PROJECT_STATUSES.map((s) => (
            <option key={s} value={s}>{labelize(s)}</option>
          ))}
        </select>
      </div>

      {projectsQ.error ? <ErrorBanner message={(projectsQ.error as Error).message} onRetry={() => projectsQ.refetch()} /> : null}

      {projectsQ.isLoading ? (
        <div className="card muted">Loading projects…</div>
      ) : (projectsQ.data?.items ?? []).length === 0 ? (
        <div className="card">
          <EmptyState
            icon={<FolderKanban size={34} />}
            title="No projects yet"
            description="Projects belong to a client and track source media, deliverable targets, assigned brand versions, deadlines, and local delivery packages."
            action={
              (clientsQ.data?.items ?? []).length === 0 ? (
                <Link to="/clients" className="btn btn-primary">Create a Client First</Link>
              ) : (
                <button type="button" className="btn btn-primary" onClick={() => setOpenCreate(true)}>
                  <Plus size={14} aria-hidden="true" /> Create First Project
                </button>
              )
            }
          />
        </div>
      ) : (
        <div className="table-wrapper" role="region" aria-label="Projects list" tabIndex={0}>
          <table className="data-table">
            <caption>Client projects ({projectsQ.data!.items.length})</caption>
            <thead>
              <tr>
                <th scope="col">Project</th>
                <th scope="col">Client</th>
                <th scope="col">Brand</th>
                <th scope="col">Clips</th>
                <th scope="col">Status</th>
                <th scope="col">Deadline</th>
                <th scope="col">Fee Record</th>
              </tr>
            </thead>
            <tbody>
              {projectsQ.data!.items.map((p) => (
                <tr key={p.id}>
                  <th scope="row">
                    <Link to={`/projects/${p.id}`}>{p.name}</Link>
                    <div className="muted">{p.content_type} · {p.media_count ?? 0} media</div>
                  </th>
                  <td>{p.client_name}</td>
                  <td>
                    {p.brand_profile_id ? (
                      <span className="mono">{p.brand_profile_id}@v{p.brand_profile_version ?? 1}</span>
                    ) : (
                      <span className="badge badge-warn">Missing Brand</span>
                    )}
                  </td>
                  <td className="mono">{p.approved_count ?? 0}/{p.requested_clip_count}</td>
                  <td><StatusBadge status={p.status} /></td>
                  <td className="mono muted">{formatDate(p.deadline_at)}</td>
                  <td className="mono">
                    {p.agreed_fee !== null ? `${p.currency} ${p.agreed_fee}` : "—"}{" "}
                    <StatusBadge status={p.payment_status} />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <ModalDialog
        open={openCreate}
        title="Create Project"
        onClose={() => setOpenCreate(false)}
        footer={
          <>
            <button type="button" className="btn" onClick={() => setOpenCreate(false)}>Cancel</button>
            <button type="submit" form="create-project-form" className="btn btn-primary" disabled={createMut.isPending}>
              Create Project
            </button>
          </>
        }
      >
        <form id="create-project-form" className="form-grid" onSubmit={handleSubmit}>
          {formErr ? <div className="form-field full"><ErrorBanner message={formErr} /></div> : null}
          <div className="form-field full">
            <label htmlFor="p-client">Client *</label>
            <select id="p-client" required value={form.client_id} onChange={(e) => setForm({ ...form, client_id: e.target.value })}>
              <option value="">Select client…</option>
              {(clientsQ.data?.items ?? []).map((c) => (
                <option key={c.id} value={c.id}>{c.display_name}</option>
              ))}
            </select>
          </div>
          <div className="form-field full">
            <label htmlFor="p-name">Project Name *</label>
            <input id="p-name" required value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} />
          </div>
          <div className="form-field">
            <label htmlFor="p-type">Content Type</label>
            <input id="p-type" value={form.content_type} onChange={(e) => setForm({ ...form, content_type: e.target.value })} />
          </div>
          <div className="form-field">
            <label htmlFor="p-req">Requested Clips</label>
            <input id="p-req" type="number" min={0} max={500} value={form.requested_clip_count} onChange={(e) => setForm({ ...form, requested_clip_count: Number(e.target.value) })} />
          </div>
          <div className="form-field">
            <label htmlFor="p-brand">Brand Override (optional)</label>
            <select id="p-brand" value={form.brand_profile_id} onChange={(e) => setForm({ ...form, brand_profile_id: e.target.value })}>
              <option value="">Inherit client default</option>
              {latestBrands.map((b) => (
                <option key={b.id} value={b.brand_id}>{b.display_name} (v{b.version})</option>
              ))}
            </select>
          </div>
          <div className="form-field">
            <label htmlFor="p-export">Export Profile</label>
            <select id="p-export" value={form.export_profile_id} onChange={(e) => setForm({ ...form, export_profile_id: e.target.value })}>
              {(exportsQ.data?.items ?? []).map((p) => (
                <option key={p.id} value={p.profile_id}>{p.display_name}</option>
              ))}
            </select>
          </div>
          <div className="form-field">
            <label htmlFor="p-deadline">Deadline</label>
            <input id="p-deadline" type="date" value={form.deadline_at} onChange={(e) => setForm({ ...form, deadline_at: e.target.value })} />
          </div>
          <div className="form-field">
            <label htmlFor="p-currency">Currency (record only)</label>
            <input id="p-currency" maxLength={8} value={form.currency} onChange={(e) => setForm({ ...form, currency: e.target.value.toUpperCase() })} />
          </div>
          <div className="form-field">
            <label htmlFor="p-quoted">Quoted Fee (optional)</label>
            <input id="p-quoted" type="number" min={0} step="0.01" value={form.quoted_fee} onChange={(e) => setForm({ ...form, quoted_fee: e.target.value })} />
          </div>
          <div className="form-field">
            <label htmlFor="p-agreed">Agreed Fee (optional)</label>
            <input id="p-agreed" type="number" min={0} step="0.01" value={form.agreed_fee} onChange={(e) => setForm({ ...form, agreed_fee: e.target.value })} />
          </div>
          <div className="form-field full">
            <label htmlFor="p-pay">Payment Record Status</label>
            <select id="p-pay" value={form.payment_status} onChange={(e) => setForm({ ...form, payment_status: e.target.value })}>
              <option value="unquoted">Unquoted</option>
              <option value="quoted">Quoted</option>
              <option value="pending">Pending</option>
              <option value="partial">Partial</option>
              <option value="paid">Paid</option>
              <option value="waived">Waived</option>
            </select>
            <span className="field-hint">Operational tracking only — not an accounting or tax system.</span>
          </div>
          <div className="form-field full">
            <label htmlFor="p-brief">Content Brief</label>
            <textarea id="p-brief" value={form.content_brief} onChange={(e) => setForm({ ...form, content_brief: e.target.value })} />
          </div>
        </form>
      </ModalDialog>
    </div>
  );
}
