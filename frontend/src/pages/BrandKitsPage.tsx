import { FormEvent, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Plus } from "lucide-react";
import { apiRequest } from "../api/client";
import type { BrandProfileItem, ExportProfileItem } from "../api/types";
import { ModalDialog } from "../components/ModalDialog";
import { ErrorBanner } from "../components/Primitives";
import { LAYOUT_MODES, labelize } from "../utils/format";

export function BrandKitsPage() {
  const qc = useQueryClient();
  const [openCreate, setOpenCreate] = useState(false);
  const [errMsg, setErrMsg] = useState<string | null>(null);
  const [form, setForm] = useState({
    brand_id: "",
    display_name: "",
    creator_handle: "",
    primary_color: "#FFFFFF",
    highlight_color: "#F59E0B",
    default_layout: "portrait_fit",
    words_per_group: 3,
    default_export_profile: "youtube_shorts",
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
    mutationFn: () => apiRequest("/api/brands", { method: "POST", body: form }),
    onSuccess: () => {
      setOpenCreate(false);
      setErrMsg(null);
      qc.invalidateQueries({ queryKey: ["brands"] });
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    createMut.mutate();
  };

  return (
    <div className="stack-md">
      <div className="page-header">
        <div>
          <h1>Brand Kits &amp; Export Presets</h1>
          <p className="page-subtitle">
            Versioned profiles preserve historical render appearance. Built-in kits are explicitly labeled fictional examples.
          </p>
        </div>
        <button type="button" className="btn btn-primary" onClick={() => setOpenCreate(true)}>
          <Plus size={14} aria-hidden="true" /> Create Brand Version
        </button>
      </div>

      {brandsQ.error ? <ErrorBanner message={(brandsQ.error as Error).message} /> : null}

      <div className="grid-2">
        {(brandsQ.data?.items ?? []).map((b) => (
          <section key={b.id} className="card stack-sm">
            <div className="row-between">
              <div>
                <strong>{b.display_name}</strong>
                <div className="muted mono">{b.brand_id}@v{b.version} · {b.creator_handle || "No handle"}</div>
              </div>
              {b.is_example ? <span className="badge badge-warn">Example</span> : <span className="badge badge-ok">Custom</span>}
            </div>
            <div className="row-gap">
              <span className="muted">Primary:</span>
              <span className="mono badge badge-neutral">{String(b.profile.primary_color ?? "#FFFFFF")}</span>
              <span className="muted">Highlight:</span>
              <span className="mono badge badge-neutral">{String(b.profile.highlight_color ?? "#FFD400")}</span>
            </div>
            <div className="muted">
              Layout: <span className="mono">{String(b.profile.default_layout ?? "portrait_fit")}</span> · Export: <span className="mono">{String(b.profile.default_export_profile ?? "youtube_shorts")}</span>
            </div>
          </section>
        ))}
      </div>

      <section className="card stack-sm">
        <div className="card-header"><h2>Export Profiles</h2></div>
        <div className="table-wrapper" role="region" aria-label="Export presets" tabIndex={0}>
          <table className="data-table">
            <thead>
              <tr>
                <th scope="col">Profile</th>
                <th scope="col">Platform</th>
                <th scope="col">Resolution</th>
                <th scope="col">FPS</th>
                <th scope="col">Version</th>
              </tr>
            </thead>
            <tbody>
              {(exportsQ.data?.items ?? []).map((p) => (
                <tr key={p.id}>
                  <th scope="row">{p.display_name}</th>
                  <td className="mono">{p.target_platform}</td>
                  <td className="mono">{p.width}×{p.height}</td>
                  <td className="mono">{p.fps}</td>
                  <td className="mono">v{p.version}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <ModalDialog
        open={openCreate}
        title="Create Versioned Brand Kit"
        onClose={() => setOpenCreate(false)}
        footer={
          <>
            <button type="button" className="btn" onClick={() => setOpenCreate(false)}>Cancel</button>
            <button type="submit" form="create-brand-form" className="btn btn-primary" disabled={createMut.isPending}>
              Save Version
            </button>
          </>
        }
      >
        <form id="create-brand-form" className="form-grid" onSubmit={onSubmit}>
          {errMsg ? <div className="form-field full"><ErrorBanner message={errMsg} /></div> : null}
          <div className="form-field">
            <label htmlFor="b-id">Brand ID (slug) *</label>
            <input id="b-id" required pattern="[a-z0-9][a-z0-9_-]{1,48}" placeholder="my_client_brand" value={form.brand_id} onChange={(e) => setForm({ ...form, brand_id: e.target.value })} />
          </div>
          <div className="form-field">
            <label htmlFor="b-name">Display Name *</label>
            <input id="b-name" required value={form.display_name} onChange={(e) => setForm({ ...form, display_name: e.target.value })} />
          </div>
          <div className="form-field">
            <label htmlFor="b-handle">Creator Handle</label>
            <input id="b-handle" value={form.creator_handle} onChange={(e) => setForm({ ...form, creator_handle: e.target.value })} />
          </div>
          <div className="form-field">
            <label htmlFor="b-layout">Default Layout</label>
            <select id="b-layout" value={form.default_layout} onChange={(e) => setForm({ ...form, default_layout: e.target.value })}>
              {LAYOUT_MODES.map((m) => <option key={m} value={m}>{labelize(m)}</option>)}
            </select>
          </div>
          <div className="form-field">
            <label htmlFor="b-primary">Primary Color</label>
            <input id="b-primary" type="color" value={form.primary_color} onChange={(e) => setForm({ ...form, primary_color: e.target.value })} />
          </div>
          <div className="form-field">
            <label htmlFor="b-highlight">Highlight Color</label>
            <input id="b-highlight" type="color" value={form.highlight_color} onChange={(e) => setForm({ ...form, highlight_color: e.target.value })} />
          </div>
        </form>
      </ModalDialog>
    </div>
  );
}
