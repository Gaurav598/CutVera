/** Same-origin API client with automatic CSRF token bootstrap & chunked streaming uploads. */

export class ApiError extends Error {
  status: number;
  code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

let cachedCsrfToken: string | null = null;
let csrfPromise: Promise<string> | null = null;

async function ensureCsrfToken(): Promise<string> {
  if (cachedCsrfToken) return cachedCsrfToken;
  if (!csrfPromise) {
    csrfPromise = fetch("/api/csrf-token", { credentials: "same-origin" })
      .then(async (res) => {
        if (!res.ok) throw new ApiError(res.status, "csrf_fetch_failed", "Failed to initialize session CSRF token.");
        const body = (await res.json()) as { csrf_token: string };
        cachedCsrfToken = body.csrf_token;
        return body.csrf_token;
      })
      .finally(() => {
        csrfPromise = null;
      });
  }
  return csrfPromise;
}

export function resetCsrfCache(): void {
  cachedCsrfToken = null;
}

export async function apiRequest<T>(
  path: string,
  options: {
    method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
    body?: unknown;
    signal?: AbortSignal;
  } = {},
): Promise<T> {
  const method = options.method ?? "GET";
  const headers: Record<string, string> = { Accept: "application/json" };
  if (method !== "GET") {
    headers["X-CutVera-CSRF"] = await ensureCsrfToken();
  }
  let payload: BodyInit | undefined;
  if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
    payload = JSON.stringify(options.body);
  }
  const res = await fetch(path, {
    method,
    headers,
    body: payload,
    credentials: "same-origin",
    signal: options.signal,
  });
  if (!res.ok) {
    let code = `http_${res.status}`;
    let msg = `Request failed (${res.status})`;
    try {
      const errBody = (await res.json()) as { error?: string; message?: string; detail?: string };
      code = errBody.error ?? code;
      msg = errBody.message ?? errBody.detail ?? msg;
    } catch {
      // keep fallback message
    }
    throw new ApiError(res.status, code, msg);
  }
  return (await res.json()) as T;
}

async function sha256Hex(buffer: ArrayBuffer): Promise<string | undefined> {
  if (typeof crypto === "undefined" || !crypto.subtle) return undefined;
  const hashBuf = await crypto.subtle.digest("SHA-256", buffer);
  const bytes = new Uint8Array(hashBuf);
  let out = "";
  for (let i = 0; i < bytes.length; i++) {
    out += bytes[i].toString(16).padStart(2, "0");
  }
  return out;
}

export interface UploadSession {
  id: string;
  original_filename: string;
  total_size_bytes: number;
  chunk_size_bytes: number;
  total_chunks: number;
  received_chunks: number[];
  received_count: number;
  status: string;
  media_asset_id: string | null;
}

export async function uploadFileChunked(
  file: File,
  options: {
    projectId?: string | null;
    chunkSizeBytes?: number;
    existingSessionId?: string | null;
    signal?: AbortSignal;
    onProgress?: (pct: number, session: UploadSession) => void;
  } = {},
): Promise<{ session: UploadSession; media_asset_id: string; duplicate: boolean }> {
  const chunkSize = options.chunkSizeBytes ?? 4 * 1024 * 1024;
  let session: UploadSession;
  if (options.existingSessionId) {
    session = await apiRequest<UploadSession>(`/api/uploads/${options.existingSessionId}`, {
      signal: options.signal,
    });
  } else {
    session = await apiRequest<UploadSession>("/api/uploads", {
      method: "POST",
      body: {
        filename: file.name,
        total_size_bytes: file.size,
        chunk_size_bytes: chunkSize,
        project_id: options.projectId || null,
      },
      signal: options.signal,
    });
  }
  const doneSet = new Set(session.received_chunks);
  const token = await ensureCsrfToken();

  for (let i = 0; i < session.total_chunks; i++) {
    if (options.signal?.aborted) {
      throw new DOMException("Upload cancelled", "AbortError");
    }
    if (doneSet.has(i)) continue;
    const start = i * session.chunk_size_bytes;
    const end = Math.min(file.size, start + session.chunk_size_bytes);
    const slice = file.slice(start, end);
    const buf = await slice.arrayBuffer();
    const digest = await sha256Hex(buf);
    const headers: Record<string, string> = {
      "Content-Type": "application/octet-stream",
      "X-CutVera-CSRF": token,
    };
    if (digest) headers["X-Chunk-SHA256"] = digest;
    const res = await fetch(`/api/uploads/${session.id}/chunks/${i}`, {
      method: "PUT",
      headers,
      body: buf,
      credentials: "same-origin",
      signal: options.signal,
    });
    if (!res.ok) {
      let msg = `Chunk ${i} upload failed (${res.status})`;
      try {
        const err = (await res.json()) as { message?: string };
        if (err.message) msg = err.message;
      } catch {
        // ignore
      }
      throw new ApiError(res.status, "chunk_upload_failed", msg);
    }
    session = (await res.json()) as UploadSession;
    const pct = Math.min(99, Math.round((session.received_count / session.total_chunks) * 100));
    options.onProgress?.(pct, session);
  }

  const completed = await apiRequest<{
    session: UploadSession;
    media_asset_id: string;
    duplicate: boolean;
  }>(`/api/uploads/${session.id}/complete`, { method: "POST", signal: options.signal });
  options.onProgress?.(100, completed.session);
  return completed;
}
