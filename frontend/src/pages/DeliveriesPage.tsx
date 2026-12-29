import { useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { PackageCheck } from "lucide-react";
import { apiRequest } from "../api/client";
import type { ClipWorkItemSummary, DeliveryPackage, ProjectRecord } from "../api/types";
import { EmptyState, ErrorBanner, StatusBadge } from "../components/Primitives";
import { formatDateTime } from "../utils/format";

export function DeliveriesPage() {
  const [searchParams] = useSearchParams();
  const qc = useQueryClient();
  const [projectId, setProjectId] = useState(searchParams.get("project") ?? "");
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [label, setLabel] = useState("");
  const [createZip, setCreateZip] = useState(true);
  const [verifyMsg, setVerifyMsg] = useState<string | null>(null);
  const [errMsg, setErrMsg] = useState<string | null>(null);

  const projectsQ = useQuery({
    queryKey: ["projects-nav"],
    queryFn: () => apiRequest<{ items: ProjectRecord[] }>("/api/projects?limit=100"),
  });
  const approvedQ = useQuery({
    queryKey: ["approved-items", projectId],
    queryFn: () => apiRequest<{ items: ClipWorkItemSummary[] }>(`/api/clip-work-items?project_id=${projectId}&limit=100`),
    enabled: Boolean(projectId),
  });
  const deliveriesQ = useQuery({
    queryKey: ["deliveries", projectId],
    queryFn: () => apiRequest<{ items: DeliveryPackage[] }>(projectId ? `/api/deliveries?project_id=${projectId}` : "/api/deliveries"),
  });

  const pkgMut = useMutation({
    mutationFn: () =>
      apiRequest<DeliveryPackage>("/api/deliveries", {
        method: "POST",
        body: { project_id: projectId, work_item_ids: selectedIds, label, create_zip: createZip },
      }),
    onSuccess: () => {
      setSelectedIds([]);
      setLabel("");
      setErrMsg(null);
      qc.invalidateQueries({ queryKey: ["deliveries"] });
      qc.invalidateQueries({ queryKey: ["approved-items"] });
      qc.invalidateQueries({ queryKey: ["overview"] });
    },
    onError: (err) => setErrMsg((err as Error).message),
  });

  const verifyMut = useMutation({
    mutationFn: (id: string) => apiRequest<{ ok: boolean; manifest_sha256_match: boolean }>(`/api/deliveries/${id}/verify`, { method: "POST" }),
    onSuccess: (res) => setVerifyMsg(res.ok ? "Manifest & all clip SHA-256 checksums verified OK." : "Checksum verification FAILED!"),
    onError: (err) => setErrMsg((err as Error).message),
  });

  const deliverMut = useMutation({
    mutationFn: (id: string) => apiRequest(`/api/deliveries/${id}/mark-delivered`, { method: "POST", body: { notes: "Recorded in Deliveries workspace." } }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["deliveries"] });
      qc.invalidateQueries({ queryKey: ["overview"] });
    },
  });

  const eligible = (approvedQ.data?.items ?? []).filter((w) => ["approved", "delivery_ready"].includes(w.status));

  return (
    <div className="stack-md">
      <div className="page-header">
        <div>
          <h1>Deliveries</h1>
          <p className="page-subtitle">
            Immutable local delivery packages containing only explicitly approved, QA-passing renders with SHA-256 manifests.
          </p>
        </div>
      </div>

      {errMsg ? <ErrorBanner message={errMsg} /> : null}
      {verifyMsg ? <div className="banner banner-ok" role="status">{verifyMsg}</div> : null}

      <section className="card stack-sm">
        <div className="card-header"><h2>Create Delivery Package</h2></div>
        <div className="row-gap">
          <label htmlFor="deliv-proj" className="muted">Project:</label>
          <select id="deliv-proj" className="inline-select" style={{ width: 260 }} value={projectId} onChange={(e) => { setProjectId(e.target.value); setSelectedIds([]); }}>
            <option value="">Select project…</option>
            {(projectsQ.data?.items ?? []).map((p) => (
              <option key={p.id} value={p.id}>{p.name} ({p.client_name})</option>
            ))}
          </select>
          <input className="inline-input" style={{ width: 200 }} placeholder="Package label (optional)" value={label} onChange={(e) => setLabel(e.target.value)} aria-label="Package label" />
          <label style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
            <input type="checkbox" checked={createZip} onChange={(e) => setCreateZip(e.target.checked)} />
            Create ZIP archive
          </label>
        </div>

        {projectId ? (
          eligible.length === 0 ? (
            <p className="muted">No explicitly approved clips waiting for packaging in this project.</p>
          ) : (
            <div className="stack-sm">
              {eligible.map((wi) => (
                <label key={wi.id} className="row-between" style={{ padding: "6px 8px", border: "1px solid var(--border-subtle)", borderRadius: 6 }}>
                  <span className="row-gap">
                    <input
                      type="checkbox"
                      checked={selectedIds.includes(wi.id)}
                      onChange={() =>
                        setSelectedIds((prev) => (prev.includes(wi.id) ? prev.filter((x) => x !== wi.id) : [...prev, wi.id]))
                      }
                    />
                    <strong>{wi.title}</strong>
                  </span>
                  <span className="row-gap">
                    {wi.qa_status ? <StatusBadge status={wi.qa_status} /> : null}
                    <StatusBadge status={wi.status} />
                  </span>
                </label>
              ))}
              <div>
                <button type="button" className="btn btn-primary" disabled={selectedIds.length === 0 || pkgMut.isPending} onClick={() => pkgMut.mutate()}>
                  Package {selectedIds.length} Approved Clip(s)
                </button>
              </div>
            </div>
          )
        ) : (
          <p className="muted">Choose a project above to select approved deliverables.</p>
        )}
      </section>

      <section className="card stack-sm">
        <div className="card-header"><h2>Package History</h2></div>
        {(deliveriesQ.data?.items ?? []).length === 0 ? (
          <EmptyState icon={<PackageCheck size={32} />} title="No delivery packages yet" description="Package approved clips above to produce versioned local folders, manifest.json, and SHA-256 verification." />
        ) : (
          <div className="table-wrapper" role="region" aria-label="Delivery packages" tabIndex={0}>
            <table className="data-table">
              <thead>
                <tr>
                  <th scope="col">Package</th>
                  <th scope="col">Items</th>
                  <th scope="col">Manifest SHA-256</th>
                  <th scope="col">Status</th>
                  <th scope="col">Created</th>
                  <th scope="col">Actions</th>
                </tr>
              </thead>
              <tbody>
                {deliveriesQ.data!.items.map((d) => (
                  <tr key={d.id}>
                    <th scope="row">
                      {d.label}
                      <div className="muted mono">{d.rel_dir}</div>
                    </th>
                    <td className="mono">{d.item_count}</td>
                    <td className="mono muted">{d.manifest_sha256.slice(0, 14)}…</td>
                    <td><StatusBadge status={d.status} /></td>
                    <td className="mono muted">{formatDateTime(d.created_at)}</td>
                    <td>
                      <div className="row-gap">
                        <button type="button" className="btn btn-sm" onClick={() => verifyMut.mutate(d.id)}>Verify</button>
                        {d.zip_rel_path ? <a className="btn btn-sm" href={`/api/deliveries/${d.id}/download`}>ZIP</a> : null}
                        {d.status !== "delivered" ? (
                          <button type="button" className="btn btn-sm btn-primary" onClick={() => deliverMut.mutate(d.id)}>Mark Delivered</button>
                        ) : null}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}
