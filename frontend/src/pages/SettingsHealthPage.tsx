import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { RefreshCw } from "lucide-react";
import { apiRequest } from "../api/client";
import type { DoctorReport } from "../api/types";
import { HardeningPanel } from "../components/HardeningPanel";
import { ErrorBanner, StatusBadge } from "../components/Primitives";
import { ThemePreference, applyThemePreference, readStoredTheme } from "../utils/format";

export function SettingsHealthPage() {
  const [theme, setTheme] = useState<ThemePreference>(() => readStoredTheme());

  const doctorQ = useQuery({
    queryKey: ["doctor"],
    queryFn: () => apiRequest<DoctorReport>("/api/doctor"),
  });

  useEffect(() => {
    const onStorage = (e: StorageEvent) => {
      if (e.key === "color-scheme") {
        const next = readStoredTheme();
        setTheme(next);
        applyThemePreference(next);
      }
    };
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, []);

  const handleTheme = (pref: ThemePreference) => {
    setTheme(pref);
    applyThemePreference(pref);
  };

  const d = doctorQ.data;

  return (
    <div className="stack-md">
      <div className="page-header">
        <div>
          <h1>Settings &amp; System Health</h1>
          <p className="page-subtitle">
            Local theme preferences, live Doctor diagnostics, and roadmap feature boundaries. Zero API secrets are ever exposed to the browser.
          </p>
        </div>
        <button type="button" className="btn btn-sm" onClick={() => doctorQ.refetch()}>
          <RefreshCw size={14} aria-hidden="true" /> Re-run Doctor
        </button>
      </div>

      <section className="card stack-sm">
        <div className="card-header"><h2>Appearance (Color Scheme)</h2></div>
        <p className="muted" style={{ margin: 0 }}>
          Defaults to your operating system preference. Pinning Light or Dark applies immediately and persists locally.
        </p>
        <div className="btn-group" role="group" aria-label="Color scheme preference">
          {(["system", "light", "dark"] as ThemePreference[]).map((opt) => (
            <button
              key={opt}
              type="button"
              className={`btn ${theme === opt ? "btn-primary" : ""}`}
              aria-pressed={theme === opt}
              onClick={() => handleTheme(opt)}
            >
              {opt === "system" ? "System Default" : opt === "light" ? "Light" : "Dark"}
            </button>
          ))}
        </div>
      </section>

      <section className="card stack-sm">
        <div className="card-header">
          <h2>System Diagnostics {d ? `(${d.ok_count} OK · ${d.warning_count} WARN · ${d.failed_count} FAIL)` : ""}</h2>
          {d ? <StatusBadge status={d.overall_status} /> : null}
        </div>
        {doctorQ.error ? <ErrorBanner message={(doctorQ.error as Error).message} /> : null}
        {!d ? (
          <p className="muted">Running diagnostics…</p>
        ) : (
          <div className="table-wrapper" role="region" aria-label="Doctor diagnostics" tabIndex={0}>
            <table className="data-table">
              <thead>
                <tr>
                  <th scope="col">Check</th>
                  <th scope="col">Status</th>
                  <th scope="col">Summary</th>
                </tr>
              </thead>
              <tbody>
                {d.checks.map((c) => (
                  <tr key={c.id}>
                    <th scope="row">{c.name}</th>
                    <td><StatusBadge status={c.status} /></td>
                    <td>
                      {c.summary}
                      {c.remediation ? <div className="muted">{c.remediation}</div> : null}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <HardeningPanel />

      <section className="card stack-sm">
        <div className="card-header"><h2>Release Stage Boundary (Phase 17)</h2></div>
        <ul style={{ margin: 0, paddingLeft: 18, color: "var(--text-secondary)", fontSize: 13 }}>
          <li><strong>Implemented through Phase 17:</strong> Local acquisition, transcription, detection, vision, editing, rendering, QA, deliveries, YouTube/Instagram publishing, campaigns, calendar, analytics, client reporting, lifecycle hardening &amp; diagnostics.</li>
          <li><strong>Not started (Phase 18):</strong> Windows installer packaging, Docker Compose deployment, and final v1.0 release distribution.</li>
        </ul>
      </section>
    </div>
  );
}
