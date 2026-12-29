import { ChangeEvent, DragEvent, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Film, Upload, X } from "lucide-react";
import { apiRequest, uploadFileChunked } from "../api/client";
import type { MediaAsset, ProjectRecord } from "../api/types";
import { EmptyState, ErrorBanner, StatusBadge } from "../components/Primitives";
import { formatBytes, formatDate, formatTimecode } from "../utils/format";

export function MediaLibraryPage() {
  const qc = useQueryClient();
  const fileInputRef = useRef<HTMLInputElement>(null);
  const abortRef = useRef<AbortController | null>(null);
  const [search, setSearch] = useState("");
  const [sortBy, setSortBy] = useState<"date" | "name" | "duration">("date");
  const [selectedProjectId, setSelectedProjectId] = useState("");
  const [previewAsset, setPreviewAsset] = useState<MediaAsset | null>(null);
  const [dragging, setDragging] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [uploadPct, setUploadPct] = useState(0);
  const [uploadName, setUploadName] = useState("");
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [uploadNotice, setUploadNotice] = useState<string | null>(null);

  const mediaQ = useQuery({
    queryKey: ["media-list"],
    queryFn: () => apiRequest<{ items: MediaAsset[] }>("/api/media?limit=100"),
  });
  const projectsQ = useQuery({
    queryKey: ["projects-nav"],
    queryFn: () => apiRequest<{ items: ProjectRecord[] }>("/api/projects?limit=50"),
  });

  const handleFile = async (file: File | undefined) => {
    if (!file) return;
    setUploadError(null);
    setUploadNotice(null);
    setUploading(true);
    setUploadPct(0);
    setUploadName(file.name);
    const controller = new AbortController();
    abortRef.current = controller;
    try {
      const res = await uploadFileChunked(file, {
        projectId: selectedProjectId || null,
        signal: controller.signal,
        onProgress: (pct) => setUploadPct(pct),
      });
      setUploadNotice(
        res.duplicate
          ? `Uploaded content matched existing media asset (${res.media_asset_id.slice(0, 8)}). Duplicate prevented.`
          : `Imported "${file.name}" securely via chunked upload.`,
      );
      qc.invalidateQueries({ queryKey: ["media-list"] });
      qc.invalidateQueries({ queryKey: ["overview"] });
      if (selectedProjectId) qc.invalidateQueries({ queryKey: ["project", selectedProjectId] });
    } catch (err) {
      if ((err as Error).name === "AbortError") {
        setUploadError("Upload cancelled.");
      } else {
        setUploadError((err as Error).message);
      }
    } finally {
      setUploading(false);
      abortRef.current = null;
    }
  };

  const onDrop = (e: DragEvent) => {
    e.preventDefault();
    setDragging(false);
    handleFile(e.dataTransfer.files[0]);
  };

  const onPickFile = (e: ChangeEvent<HTMLInputElement>) => {
    handleFile(e.target.files?.[0]);
    e.target.value = "";
  };

  const filtered = (mediaQ.data?.items ?? [])
    .filter((m) => !search.trim() || m.original_filename.toLowerCase().includes(search.trim().toLowerCase()))
    .sort((a, b) => {
      if (sortBy === "name") return a.original_filename.localeCompare(b.original_filename);
      if (sortBy === "duration") return (b.duration_sec ?? 0) - (a.duration_sec ?? 0);
      return b.created_at.localeCompare(a.created_at);
    });

  return (
    <div className="stack-md">
      <div className="page-header">
        <div>
          <h1>Media Library</h1>
          <p className="page-subtitle">
            Chunked, resumable, SHA-256-verified browser uploads with safe HTTP 206 Range preview. No server filesystem paths exposed.
          </p>
        </div>
      </div>

      <section className="card stack-sm">
        <div className="row-between">
          <strong>Upload Video (Local Only · MP4, MKV, MOV, WebM, M4V, AVI)</strong>
          <div className="row-gap">
            <label htmlFor="upload-proj" className="muted">Auto-attach to project:</label>
            <select id="upload-proj" className="inline-select" style={{ width: 200, minHeight: 28 }} value={selectedProjectId} onChange={(e) => setSelectedProjectId(e.target.value)}>
              <option value="">None (library only)</option>
              {(projectsQ.data?.items ?? []).map((p) => (
                <option key={p.id} value={p.id}>{p.name}</option>
              ))}
            </select>
          </div>
        </div>
        <div
          className={`dropzone ${dragging ? "dragging" : ""}`}
          onDragOver={(e) => { e.preventDefault(); setDragging(true); }}
          onDragLeave={() => setDragging(false)}
          onDrop={onDrop}
          onClick={() => fileInputRef.current?.click()}
          role="button"
          tabIndex={0}
          onKeyDown={(e) => {
            if (e.key === "Enter" || e.key === " ") {
              e.preventDefault();
              fileInputRef.current?.click();
            }
          }}
        >
          <Upload size={24} aria-hidden="true" />
          <div style={{ marginTop: 6, fontWeight: 600 }}>Drop a video here or click to choose a file</div>
          <div className="muted">Streams in 4 MiB chunks · Original source file is never modified</div>
          <input
            ref={fileInputRef}
            type="file"
            accept=".mp4,.mkv,.mov,.webm,.m4v,.avi"
            style={{ display: "none" }}
            onChange={onPickFile}
            data-testid="media-upload-input"
          />
        </div>
        {uploading ? (
          <div className="stack-sm">
            <div className="row-between">
              <span className="muted">Uploading {uploadName}…</span>
              <div className="row-gap">
                <span className="mono">{uploadPct}%</span>
                <button type="button" className="btn btn-sm" onClick={() => abortRef.current?.abort()}>
                  <X size={13} aria-hidden="true" /> Cancel
                </button>
              </div>
            </div>
            <div className="progress-bar" role="progressbar" aria-valuenow={uploadPct} aria-valuemin={0} aria-valuemax={100}>
              <span style={{ width: `${uploadPct}%` }} />
            </div>
          </div>
        ) : null}
        {uploadError ? <ErrorBanner message={uploadError} /> : null}
        {uploadNotice ? <div className="banner banner-ok" role="status">{uploadNotice}</div> : null}
      </section>

      {previewAsset ? (
        <section className="card stack-sm">
          <div className="row-between">
            <div>
              <strong>Preview: {previewAsset.original_filename}</strong>
              <div className="muted mono">
                {previewAsset.width}×{previewAsset.height} · {previewAsset.frame_rate_raw} fps · {previewAsset.video_codec} · {formatTimecode(previewAsset.duration_sec)}
              </div>
            </div>
            <button type="button" className="btn btn-sm" onClick={() => setPreviewAsset(null)}>Close Preview</button>
          </div>
          <div className="video-stage" style={{ maxHeight: 420 }}>
            <video src={`/api/media/${previewAsset.id}/stream`} controls preload="metadata" />
          </div>
        </section>
      ) : null}

      <div className="toolbar">
        <input type="search" aria-label="Search media" placeholder="Filter filenames…" value={search} onChange={(e) => setSearch(e.target.value)} />
        <select aria-label="Sort media" value={sortBy} onChange={(e) => setSortBy(e.target.value as typeof sortBy)}>
          <option value="date">Newest first</option>
          <option value="name">Filename A–Z</option>
          <option value="duration">Longest first</option>
        </select>
      </div>

      {mediaQ.error ? <ErrorBanner message={(mediaQ.error as Error).message} onRetry={() => mediaQ.refetch()} /> : null}

      {mediaQ.isLoading ? (
        <div className="card muted">Loading media library…</div>
      ) : filtered.length === 0 ? (
        <div className="card">
          <EmptyState
            icon={<Film size={34} />}
            title="No imported media"
            description="Upload a video above (or use python -m app media import from CLI) to probe metadata and prepare it for projects."
          />
        </div>
      ) : (
        <div className="table-wrapper" role="region" aria-label="Media assets" tabIndex={0}>
          <table className="data-table">
            <caption>Imported media ({filtered.length})</caption>
            <thead>
              <tr>
                <th scope="col">Filename</th>
                <th scope="col">Resolution</th>
                <th scope="col">Duration</th>
                <th scope="col">Codec / Audio</th>
                <th scope="col">Size</th>
                <th scope="col">Status</th>
                <th scope="col">Imported</th>
                <th scope="col">Preview</th>
              </tr>
            </thead>
            <tbody>
              {filtered.map((m) => (
                <tr key={m.id}>
                  <th scope="row">
                    {m.original_filename}
                    <div className="muted mono">{m.sha256.slice(0, 12)}…</div>
                  </th>
                  <td className="mono">{m.width && m.height ? `${m.width}×${m.height}` : "—"}</td>
                  <td className="mono">{formatTimecode(m.duration_sec)}</td>
                  <td className="mono">{m.video_codec} · {m.audio_stream_count}A</td>
                  <td className="mono">{formatBytes(m.file_size_bytes)}</td>
                  <td><StatusBadge status={m.probe_status} /></td>
                  <td className="muted mono">{formatDate(m.created_at)}</td>
                  <td>
                    <button type="button" className="btn btn-sm" onClick={() => setPreviewAsset(m)}>
                      Preview
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
