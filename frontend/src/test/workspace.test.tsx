import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { AppRoutes } from "../App";
import { apiRequest, resetCsrfCache, uploadFileChunked } from "../api/client";
import { applyThemePreference, formatBytes, formatTimecode, readStoredTheme } from "../utils/format";

function renderRoute(initialEntry: string) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <AppRoutes />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function jsonResp(data: unknown, status = 200) {
  return Promise.resolve(
    new Response(JSON.stringify(data), {
      status,
      headers: { "Content-Type": "application/json" },
    }),
  );
}

beforeEach(() => {
  resetCsrfCache();
  localStorage.clear();
  if (!document.querySelector('meta[name="color-scheme"]')) {
    const meta = document.createElement("meta");
    meta.name = "color-scheme";
    meta.content = "light dark";
    document.head.appendChild(meta);
  }
  vi.restoreAllMocks();
});

describe("Formatters & Theme Persistence", () => {
  it("formats timecodes and byte sizes cleanly", () => {
    expect(formatTimecode(65.5)).toBe("01:05.50");
    expect(formatTimecode(3661.25)).toBe("1:01:01.25");
    expect(formatBytes(1024)).toBe("1.0 KB");
  });

  it("persists explicit light/dark and clears on system", () => {
    applyThemePreference("dark");
    expect(readStoredTheme()).toBe("dark");
    expect(document.querySelector('meta[name="color-scheme"]')?.getAttribute("content")).toBe("dark");
    applyThemePreference("system");
    expect(readStoredTheme()).toBe("system");
    expect(localStorage.getItem("color-scheme")).toBeNull();
  });
});

describe("API Client CSRF & Chunked Upload Protocol", () => {
  it("fetches CSRF token and attaches X-CutVera-CSRF on mutations", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      if (url === "/api/csrf-token") return jsonResp({ csrf_token: "tok-123" });
      expect((init?.headers as Record<string, string>)["X-CutVera-CSRF"]).toBe("tok-123");
      return jsonResp({ id: "c1", display_name: "Demo" }, 201);
    });
    const res = await apiRequest<{ id: string }>("/api/clients", {
      method: "POST",
      body: { display_name: "Demo" },
    });
    expect(res.id).toBe("c1");
    expect(fetchSpy).toHaveBeenCalledTimes(2);
  });

  it("uploads a file through create -> chunk PUT -> complete sequence", async () => {
    const calls: string[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      calls.push(`${init?.method ?? "GET"} ${url}`);
      if (url === "/api/csrf-token") return jsonResp({ csrf_token: "tok-up" });
      if (url === "/api/uploads" && init?.method === "POST") {
        return jsonResp({
          id: "u1",
          original_filename: "clip.mp4",
          total_size_bytes: 10,
          chunk_size_bytes: 65536,
          total_chunks: 1,
          received_chunks: [],
          received_count: 0,
          status: "active",
          media_asset_id: null,
        }, 201);
      }
      if (url === "/api/uploads/u1/chunks/0" && init?.method === "PUT") {
        return jsonResp({
          id: "u1",
          original_filename: "clip.mp4",
          total_size_bytes: 10,
          chunk_size_bytes: 65536,
          total_chunks: 1,
          received_chunks: [0],
          received_count: 1,
          status: "active",
          media_asset_id: null,
        });
      }
      if (url === "/api/uploads/u1/complete") {
        return jsonResp({
          session: { id: "u1", status: "completed", received_chunks: [0], received_count: 1, total_chunks: 1 },
          media_asset_id: "m1",
          duplicate: false,
        });
      }
      return jsonResp({}, 404);
    });

    const f = new File([new Uint8Array(10)], "clip.mp4", { type: "video/mp4" });
    const progress: number[] = [];
    const out = await uploadFileChunked(f, { onProgress: (p) => progress.push(p) });
    expect(out.media_asset_id).toBe("m1");
    expect(progress[progress.length - 1]).toBe(100);
    expect(calls).toContain("POST /api/uploads");
    expect(calls).toContain("PUT /api/uploads/u1/chunks/0");
    expect(calls).toContain("POST /api/uploads/u1/complete");
  });
});

describe("Workspace Pages & Security", () => {
  it("renders all 11 primary navigation sections and honest empty Overview", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.startsWith("/api/overview")) {
        return jsonResp({
          counts: {
            active_clients: 0, active_projects: 0, media_assets: 0,
            candidates_awaiting_review: 0, clips_editing: 0, renders_in_progress: 0,
            clips_awaiting_approval: 0, approved_awaiting_delivery: 0,
            completed_deliveries: 0, failed_jobs: 0,
          },
          due_within_7_days: 0,
          upcoming_deadlines: [],
          recent_deliveries: [],
          active_and_failed_jobs: [],
          recent_activity: [],
        });
      }
      return jsonResp({ items: [] });
    });

    renderRoute("/");
    expect(await screen.findByText(/Your local studio workspace is clean and ready/i)).toBeInTheDocument();
    const primaryNav = screen.getByRole("navigation", { name: "Primary" });
    for (const label of [
      "Overview", "Clients", "Projects", "Media Library", "Clip Review",
      "Editor", "Render Queue", "Brand Kits", "Deliveries", "Business Reports", "Settings & Health",
    ]) {
      expect(within(primaryNav).getByRole("link", { name: label })).toBeInTheDocument();
    }
  });

  it("validates and creates a client record via modal dialog", async () => {
    const user = userEvent.setup();
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      if (url === "/api/csrf-token") return jsonResp({ csrf_token: "tok-c" });
      if (url.startsWith("/api/clients") && init?.method === "POST") {
        return jsonResp({ id: "cid-1", display_name: "Alpha Clips", status: "active" }, 201);
      }
      if (url.startsWith("/api/overview")) {
        return jsonResp({
          counts: { active_clients: 0, active_projects: 0, media_assets: 0, candidates_awaiting_review: 0, clips_editing: 0, renders_in_progress: 0, clips_awaiting_approval: 0, approved_awaiting_delivery: 0, completed_deliveries: 0, failed_jobs: 0 },
          due_within_7_days: 0, upcoming_deadlines: [], recent_deliveries: [], active_and_failed_jobs: [], recent_activity: [],
        });
      }
      return jsonResp({ items: [] });
    });

    renderRoute("/clients");
    await user.click(await screen.findByRole("button", { name: /New Client/i }));
    const nameInput = await screen.findByLabelText(/Business \/ Display Name/i);
    await user.type(nameInput, "Alpha Clips");
    await user.click(screen.getByRole("button", { name: /Create Client$/i }));
    await waitFor(() => {
      expect(globalThis.fetch).toHaveBeenCalledWith(
        "/api/clients",
        expect.objectContaining({ method: "POST" }),
      );
    });
  });

  it("renders candidate evidence meters and escapes untrusted XSS strings safely", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.startsWith("/api/candidates")) {
        return jsonResp({
          items: [{
            id: "cand-1",
            media_asset_id: "m1",
            media_filename: "<img src=x onerror=alert(1)>.mp4",
            detection_run_id: "r1",
            transcript_id: "t1",
            rule_pack_id: "general",
            work_item_id: null,
            work_item_status: "candidate",
            project_id: null,
            project_name: null,
            client_name: null,
            anchor_sec: 10,
            start_sec: 5,
            end_sec: 20,
            requested_start_sec: 5,
            requested_end_sec: 20,
            category: "reaction",
            title: "<script>alert('xss')</script> Big Save",
            description: "Clean context moment",
            editorial_score: 76,
            score_tier: "strong",
            evidence_confidence: 0.85,
            evidence_coverage: 0.72,
            review_required: false,
            supporting_evidence_ids: ["e1", "e2"],
            created_at: "2026-12-28T00:00:00Z",
          }],
        });
      }
      if (url.startsWith("/api/overview")) {
        return jsonResp({
          counts: { active_clients: 0, active_projects: 0, media_assets: 0, candidates_awaiting_review: 1, clips_editing: 0, renders_in_progress: 0, clips_awaiting_approval: 0, approved_awaiting_delivery: 0, completed_deliveries: 0, failed_jobs: 0 },
          due_within_7_days: 0, upcoming_deadlines: [], recent_deliveries: [], active_and_failed_jobs: [], recent_activity: [],
        });
      }
      return jsonResp({ items: [] });
    });

    renderRoute("/review");
    expect(await screen.findByText("<script>alert('xss')</script> Big Save")).toBeInTheDocument();
    expect(document.querySelector("script")).toBeNull();
    expect(screen.getByText("76/100")).toBeInTheDocument();
    expect(screen.getByText("85%")).toBeInTheDocument();
    expect(screen.getByText("72%")).toBeInTheDocument();
  });

  it("supports non-destructive Editor dirty state and Undo", async () => {
    const user = userEvent.setup();
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.startsWith("/api/editor/wi-1")) {
        return jsonResp({
          work_item: {
            id: "wi-1", project_id: null, client_id: null, media_asset_id: "m1",
            media_filename: "demo.mp4", media_duration_sec: 30, media_width: 1280, media_height: 720,
            candidate_id: "c1", detection_run_id: "r1", transcript_id: "t1",
            title: "Demo Edit", status: "editing", active_render_spec_id: null, active_revision_id: null,
            requested_start_sec: 2, requested_end_sec: 10, resolved_start_sec: 2, resolved_end_sec: 10,
            snap_review_required: false, rejection_reason: "", editorial_notes: "", updated_at: "2026-12-28T00:00:00Z",
            draft: {
              id: "d1", work_item_id: "wi-1", start_sec: 2, end_sec: 10,
              requested_start_sec: 2, requested_end_sec: 10, snap_review_required: false,
              layout_mode: "portrait_fit", manual_crop: null, facecam_roi: null, gameplay_roi: null,
              split_ratio: 0.62, brand_id: "apex_horizon", brand_version: 1, export_profile_id: "youtube_shorts",
              words_per_group: 3, profanity_masking: false, caption_font_size: null,
              caption_highlight_color: null, caption_primary_color: null, fade_in_sec: 0, fade_out_sec: 0,
              enable_captions: true, enable_face_tracking: true, draft_version: 1, updated_at: "2026-12-28T00:00:00Z",
            },
            caption_overrides: [], crop_keyframes: [], review_events: [], revisions: [],
          },
          transcript_words: [{ id: "w1", segment_id: "s1", word_index: 0, text: "Hello", start_sec: 2.5, end_sec: 3.0, probability: 0.9, timing_status: "valid" }],
          transcript_segments: [],
          brands: [{ id: "apex_horizon@v1", brand_id: "apex_horizon", version: 1, display_name: "Apex Horizon", creator_handle: "", is_example: true, sha256: "a".repeat(64), profile: {}, created_at: "" }],
          export_profiles: [{ id: "youtube_shorts@v1", profile_id: "youtube_shorts", version: 1, display_name: "YouTube Shorts", target_platform: "youtube_shorts", width: 1080, height: 1920, fps: 30, profile: {}, created_at: "" }],
          max_snap_sec: 0.5,
        });
      }
      if (url.startsWith("/api/overview")) {
        return jsonResp({
          counts: { active_clients: 0, active_projects: 0, media_assets: 1, candidates_awaiting_review: 0, clips_editing: 1, renders_in_progress: 0, clips_awaiting_approval: 0, approved_awaiting_delivery: 0, completed_deliveries: 0, failed_jobs: 0 },
          due_within_7_days: 0, upcoming_deadlines: [], recent_deliveries: [], active_and_failed_jobs: [], recent_activity: [],
        });
      }
      return jsonResp({ items: [] });
    });

    renderRoute("/editor/wi-1");
    const layoutSel = await screen.findByLabelText(/Layout Mode/i);
    await user.selectOptions(layoutSel, "stacked_split");
    expect(await screen.findByText(/Unsaved changes/i)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Undo/i }));
    expect((layoutSel as HTMLSelectElement).value).toBe("portrait_fit");
  });
});
