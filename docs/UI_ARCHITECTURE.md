# UI Architecture — CutVera Studio (Phase 6)

**Status:** Implemented (`frontend/`, built to `frontend/dist/`, served same-origin by FastAPI on `127.0.0.1:8770`)

## Stack
- **React 19** + **TypeScript 5.8** (`strict: true`) + **Vite 6**
- **React Router 7** (client-side routing with FastAPI SPA fallback for non-`/api/*` paths)
- **TanStack Query 5** (server state, cache invalidation, bounded polling for active jobs/renders)
- **Lucide React** (local bundled SVG icons — zero CDNs or external requests)
- **Testing & Quality:** Vitest 3, React Testing Library, jsdom, ESLint 9 (`typescript-eslint`, `react-hooks`)

## Design System & Accessibility
- **Pure local CSS tokens** (`src/index.css`) using `color-scheme: light dark`, `:has(> head > meta[name="color-scheme"])` CSS mapping, and `light-dark()` semantic tokens.
- **Zero external fonts, images, scripts, analytics, or CDNs.**
- **FOUC-free theme boot:** synchronous `/theme-init.js` loaded from `'self'` (keeping CSP `script-src 'self'`).
- **3-state Settings theme control:** System Default / Light / Dark persisted under `localStorage["color-scheme"]`.
- **Semantic landmarks & controls:** skip link, `<aside>`, `<nav aria-label="Primary">`, `<header>`, `<main>`, native `<dialog>` modals (`showModal()`, `returnValue = ''` reset, `overscroll-behavior: contain`), container-queried responsive `.table-wrapper` (`role="region"`, `tabindex="0"`, sticky `<thead>` and `tbody th`), explicit `<label for>/<input id>`, `:focus-visible` outlines, and `prefers-reduced-motion`.

## Primary Navigation (11 Sections)
1. Overview (`/`)
2. Clients (`/clients`, `/clients/:clientId`)
3. Projects (`/projects`, `/projects/:projectId`)
4. Media Library (`/media`)
5. Clip Review (`/review`)
6. Editor (`/editor`, `/editor/:workItemId`)
7. Render Queue (`/renders`)
8. Brand Kits (`/brands`)
9. Deliveries (`/deliveries`)
10. Business Reports (`/reports`)
11. Settings & System Health (`/settings`)

Global chrome includes a collapsible sidebar, active project context selector, `Ctrl+K` quick jump/search dialog, real active/failed job notification modal, breadcrumbs, and `?` keyboard shortcuts dialog.

## Same-Origin Production Deployment
- Build: `npm.cmd run build` inside `frontend/` → `frontend/dist/`.
- Runtime: FastAPI serves `frontend/dist/` on `127.0.0.1:8770` with strict CSP:
  `default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; media-src 'self' blob:; font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'`.
- `GET /` serves `index.html` when `Accept` contains `text/html`, and preserves JSON `RootInfoResponse` for API clients.
- Node.js is required only for development/build, **not** to run the built desktop app.
