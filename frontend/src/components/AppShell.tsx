import React, { useEffect, useState } from "react";
import { NavLink, useLocation, useNavigate } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  BarChart3,
  Bell,
  ClipboardCheck,
  Film,
  FolderKanban,
  Keyboard,
  LayoutDashboard,
  ListVideo,
  type LucideIcon,
  Menu,
  Moon,
  PackageCheck,
  Palette,
  Radio,
  Scissors,
  Search,
  Send,
  Settings,
  Sparkles,
  Sun,
  TrendingUp,
  Tv,
  Users,
  X,
} from "lucide-react";
import { apiRequest } from "../api/client";
import type { ClientRecord, OverviewPayload, ProjectRecord } from "../api/types";
import { applyThemePreference, readStoredTheme } from "../utils/format";
import { ModalDialog } from "./ModalDialog";
import { StatusBadge } from "./Primitives";

interface NavItem {
  to: string;
  label: string;
  icon: LucideIcon;
  end?: boolean;
}

const NAV_GROUPS: { title: string; items: NavItem[] }[] = [
  {
    title: "Studio",
    items: [
      { to: "/", label: "Overview", icon: LayoutDashboard, end: true },
      { to: "/review", label: "Clip Review", icon: Sparkles },
      { to: "/editor", label: "Editor", icon: Scissors },
      { to: "/renders", label: "Render Queue", icon: ListVideo },
    ],
  },
  {
    title: "Workspace",
    items: [
      { to: "/media", label: "Media Library", icon: Film },
      { to: "/acquire", label: "Source Acquisition", icon: Radio },
      { to: "/clients", label: "Clients", icon: Users },
      { to: "/projects", label: "Projects", icon: FolderKanban },
    ],
  },
  {
    title: "Publish & Track",
    items: [
      { to: "/publishing", label: "Publishing", icon: Send },
      { to: "/deliveries", label: "Deliveries", icon: PackageCheck },
      { to: "/analytics", label: "Analytics", icon: TrendingUp },
      { to: "/channels", label: "YouTube Channels", icon: Tv },
    ],
  },
  {
    title: "System",
    items: [
      { to: "/brands", label: "Brand Kits", icon: Palette },
      { to: "/reports", label: "Business Reports", icon: BarChart3 },
      { to: "/quality", label: "Quality & Benchmarks", icon: ClipboardCheck },
      { to: "/settings", label: "Settings & Health", icon: Settings },
    ],
  },
];

const ALL_NAV_ITEMS: NavItem[] = NAV_GROUPS.flatMap((g) => g.items);

export function AppShell({ children }: { children: React.ReactNode }) {
  const location = useLocation();
  const navigate = useNavigate();
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [searchOpen, setSearchOpen] = useState(false);
  const [shortcutsOpen, setShortcutsOpen] = useState(false);
  const [notifOpen, setNotifOpen] = useState(false);
  const [queryText, setQueryText] = useState("");
  const [theme, setTheme] = useState<"dark" | "light">(() => (readStoredTheme() === "light" ? "light" : "dark"));
  const [activeProjectId, setActiveProjectId] = useState<string>(() => {
    try {
      return localStorage.getItem("ac_active_project_id") ?? "";
    } catch {
      return "";
    }
  });

  const qc = useQueryClient();
  const projectsQ = useQuery({
    queryKey: ["projects-nav"],
    queryFn: () => apiRequest<{ items: ProjectRecord[] }>("/api/projects?limit=50"),
    staleTime: 15_000,
  });
  const clientsQ = useQuery({
    queryKey: ["clients-search", queryText],
    queryFn: () => apiRequest<{ items: ClientRecord[] }>(`/api/clients?search=${encodeURIComponent(queryText)}&limit=10`),
    enabled: searchOpen,
  });
  const overviewQ = useQuery({
    queryKey: ["overview"],
    queryFn: () => apiRequest<OverviewPayload>("/api/overview"),
    refetchInterval: 20_000,
  });
  const notifsQ = useQuery({
    queryKey: ["user-notifications"],
    queryFn: () => apiRequest<{ unread_count: number; items: Array<{ id: string; severity: string; title: string; message: string; is_read: boolean; created_at: string }> }>("/api/notifications?limit=40"),
    refetchInterval: 15_000,
  });
  const markAllReadMut = useMutation({
    mutationFn: () => apiRequest("/api/notifications/read-all", { method: "POST" }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["user-notifications"] }),
  });

  const activeNav = ALL_NAV_ITEMS.find((i) => (i.end ? location.pathname === "/" : location.pathname.startsWith(i.to)));
  const pageTitle = activeNav ? activeNav.label : "Workspace";

  useEffect(() => {
    document.title = `${pageTitle} | CutVera Studio`;
  }, [pageTitle]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      const inInput = target && ["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName);
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setSearchOpen(true);
      } else if (e.key === "?" && !inInput) {
        e.preventDefault();
        setShortcutsOpen(true);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  const handleToggleTheme = () => {
    const next = theme === "dark" ? "light" : "dark";
    setTheme(next);
    applyThemePreference(next);
  };

  const handleProjectChange = (pid: string) => {
    setActiveProjectId(pid);
    try {
      if (pid) localStorage.setItem("ac_active_project_id", pid);
      else localStorage.removeItem("ac_active_project_id");
    } catch {
      // ignore
    }
    if (pid) navigate(`/projects/${pid}`);
  };

  const notifItems = overviewQ.data?.active_and_failed_jobs ?? [];
  const failedCount = overviewQ.data?.counts.failed_jobs ?? 0;
  const unreadNotifs = notifsQ.data?.unread_count ?? 0;
  const badgeCount = failedCount + unreadNotifs;

  return (
    <div className="app-shell">
      <a href="#main-content" className="skip-link visually-hidden">
        Skip to main content
      </a>

      <aside className={`app-sidebar ${sidebarOpen ? "open" : ""}`} aria-label="Workspace sidebar">
        <div className="brand-mark">
          <img src="/cutvera-icon.jpg" alt="CutVera logo" width={32} height={32} style={{ objectFit: "cover" }} />
          <div style={{ flex: 1, minWidth: 0 }}>
            <div className="brand-mark-title">CutVera</div>
            <div className="brand-mark-sub">
              <span className="live-dot" aria-hidden="true" />
              Studio · v0.15.0
            </div>
          </div>
          <button
            type="button"
            className="btn btn-ghost btn-sm mobile-menu-btn"
            onClick={() => setSidebarOpen(false)}
            aria-label="Close navigation"
          >
            <X size={16} aria-hidden="true" />
          </button>
        </div>

        <nav className="sidebar-nav" aria-label="Primary">
          {NAV_GROUPS.map((group) => (
            <div key={group.title} className="nav-group">
              <div className="nav-group-label">{group.title}</div>
              <ul>
                {group.items.map(({ to, label, icon: Icon, end }) => (
                  <li key={to}>
                    <NavLink
                      to={to}
                      end={end}
                      className="nav-link"
                      onClick={() => setSidebarOpen(false)}
                    >
                      <Icon size={15} aria-hidden="true" />
                      <span>{label}</span>
                    </NavLink>
                  </li>
                ))}
              </ul>
            </div>
          ))}
        </nav>

        <div className="sidebar-footer">
          <div className="mono">127.0.0.1:8770</div>
          <div>Local-first · Private GPU</div>
        </div>
      </aside>

      <div className="app-body">
        <header className="app-topbar">
          <div className="topbar-left">
            <button
              type="button"
              className="btn btn-sm mobile-menu-btn"
              onClick={() => setSidebarOpen((v) => !v)}
              aria-label="Open navigation"
            >
              <Menu size={16} aria-hidden="true" />
            </button>
            <nav className="breadcrumbs" aria-label="Breadcrumb">
              <span>Studio</span>
              <span aria-hidden="true">/</span>
              <strong>{pageTitle}</strong>
            </nav>
          </div>

          <div className="topbar-right">
            <label htmlFor="workspace-project-ctx" className="visually-hidden">
              Active project context
            </label>
            <select
              id="workspace-project-ctx"
              className="inline-select"
              style={{ width: 184, minHeight: 31, fontSize: 12 }}
              value={activeProjectId}
              onChange={(e) => handleProjectChange(e.target.value)}
            >
              <option value="">All projects</option>
              {(projectsQ.data?.items ?? []).map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name}
                </option>
              ))}
            </select>

            <button
              type="button"
              className="btn btn-sm search-trigger"
              onClick={() => setSearchOpen(true)}
              aria-label="Global search (Ctrl+K)"
            >
              <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                <Search size={13} aria-hidden="true" />
                <span>Search…</span>
              </span>
              <span className="kbd-pill">Ctrl K</span>
            </button>

            <button
              type="button"
              className="btn btn-sm btn-ghost"
              onClick={handleToggleTheme}
              aria-label={`Switch to ${theme === "dark" ? "light" : "dark"} theme`}
              title={`Switch to ${theme === "dark" ? "light" : "dark"} theme`}
            >
              {theme === "dark" ? <Sun size={15} aria-hidden="true" /> : <Moon size={15} aria-hidden="true" />}
            </button>

            <button
              type="button"
              className="btn btn-sm btn-ghost"
              onClick={() => setNotifOpen(true)}
              aria-label={`Notifications (${badgeCount} alerts)`}
            >
              <Bell size={15} aria-hidden="true" />
              {badgeCount > 0 ? <span className="badge badge-danger">{badgeCount}</span> : null}
            </button>

            <button
              type="button"
              className="btn btn-sm btn-ghost"
              onClick={() => setShortcutsOpen(true)}
              aria-label="Keyboard shortcuts"
            >
              <Keyboard size={15} aria-hidden="true" />
            </button>
          </div>
        </header>

        <main id="main-content" className="app-main" tabIndex={-1}>
          <div key={location.pathname} className="route-stage">
            {children}
          </div>
        </main>
      </div>

      <ModalDialog open={searchOpen} title="Quick Jump & Search" onClose={() => setSearchOpen(false)}>
        <div className="stack-md">
          <div className="form-field">
            <label htmlFor="global-search-input">Search clients or jump to a section</label>
            <input
              id="global-search-input"
              type="search"
              autoFocus
              value={queryText}
              onChange={(e) => setQueryText(e.target.value)}
              placeholder="Type a client name or workspace…"
            />
          </div>
          <div className="stack-sm">
            <div className="muted">Sections</div>
            <div className="row-gap">
              {ALL_NAV_ITEMS.filter((n) => !queryText || n.label.toLowerCase().includes(queryText.toLowerCase())).map((n) => (
                <button
                  key={n.to}
                  type="button"
                  className="btn btn-sm"
                  onClick={() => {
                    navigate(n.to);
                    setSearchOpen(false);
                  }}
                >
                  {n.label}
                </button>
              ))}
            </div>
          </div>
          {(clientsQ.data?.items ?? []).length > 0 ? (
            <div className="stack-sm">
              <div className="muted">Clients</div>
              {clientsQ.data!.items.map((c) => (
                <button
                  key={c.id}
                  type="button"
                  className="btn"
                  style={{ justifyContent: "space-between" }}
                  onClick={() => {
                    navigate(`/clients/${c.id}`);
                    setSearchOpen(false);
                  }}
                >
                  <span>{c.display_name}</span>
                  <StatusBadge status={c.status} />
                </button>
              ))}
            </div>
          ) : null}
        </div>
      </ModalDialog>

      <ModalDialog open={notifOpen} title="Notifications & Active Events" onClose={() => setNotifOpen(false)}>
        <div className="stack-md">
          {(notifsQ.data?.items ?? []).length > 0 ? (
            <div className="stack-sm">
              <div className="row-between">
                <strong>Operational Alerts ({unreadNotifs} unread)</strong>
                {unreadNotifs > 0 ? (
                  <button type="button" className="btn btn-sm" onClick={() => markAllReadMut.mutate()}>
                    Mark all read
                  </button>
                ) : null}
              </div>
              {notifsQ.data!.items.slice(0, 15).map((n) => (
                <div key={n.id} className="card" style={{ padding: "10px 14px", opacity: n.is_read ? 0.65 : 1 }}>
                  <div className="row-between">
                    <strong>{n.title}</strong>
                    <StatusBadge status={n.severity === "error" ? "failed" : n.severity === "success" ? "ok" : "warning"} label={n.severity} />
                  </div>
                  <div className="muted" style={{ marginTop: 2, fontSize: 12 }}>{n.message}</div>
                </div>
              ))}
            </div>
          ) : null}
          {notifItems.length === 0 && (notifsQ.data?.items ?? []).length === 0 ? (
            <p className="muted">All clear — no unread alerts or failed jobs.</p>
          ) : notifItems.length > 0 ? (
            <div className="stack-sm">
              <strong>Backend Jobs</strong>
              {notifItems.map((j) => (
                <div key={j.id} className="card" style={{ padding: "10px 14px" }}>
                  <div className="row-between">
                    <strong className="mono">{j.job_type}</strong>
                    <StatusBadge status={j.status} />
                  </div>
                  <div className="muted" style={{ marginTop: 4 }}>
                    {j.error_message || `Progress: ${Math.round(j.progress)}%`}
                  </div>
                </div>
              ))}
            </div>
          ) : null}
        </div>
      </ModalDialog>

      <ModalDialog open={shortcutsOpen} title="Keyboard Shortcuts" onClose={() => setShortcutsOpen(false)}>
        <div className="table-wrapper" role="region" aria-label="Keyboard shortcuts" tabIndex={0}>
          <table className="data-table">
            <thead>
              <tr>
                <th scope="col">Shortcut</th>
                <th scope="col">Context</th>
                <th scope="col">Action</th>
              </tr>
            </thead>
            <tbody>
              <tr><th scope="row" className="mono">Ctrl + K</th><td>Global</td><td>Open quick jump &amp; search</td></tr>
              <tr><th scope="row" className="mono">?</th><td>Global</td><td>Open keyboard shortcuts help</td></tr>
              <tr><th scope="row" className="mono">J / K</th><td>Clip Review</td><td>Select next / previous candidate</td></tr>
              <tr><th scope="row" className="mono">S</th><td>Clip Review</td><td>Shortlist selected candidate</td></tr>
              <tr><th scope="row" className="mono">E</th><td>Clip Review</td><td>Open selected candidate in Editor</td></tr>
              <tr><th scope="row" className="mono">Space</th><td>Clip Editor</td><td>Play / Pause preview</td></tr>
              <tr><th scope="row" className="mono">Ctrl + S</th><td>Clip Editor</td><td>Save draft immediately</td></tr>
              <tr><th scope="row" className="mono">Ctrl + Z</th><td>Clip Editor</td><td>Undo local editor change</td></tr>
            </tbody>
          </table>
        </div>
      </ModalDialog>
    </div>
  );
}
