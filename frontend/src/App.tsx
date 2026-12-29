import { Suspense, lazy } from "react";
import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { AppShell } from "./components/AppShell";
import { ErrorBoundary } from "./components/ErrorBoundary";

const OverviewPage = lazy(() => import("./pages/OverviewPage").then((m) => ({ default: m.OverviewPage })));
const ClientsPage = lazy(() => import("./pages/ClientsPage").then((m) => ({ default: m.ClientsPage })));
const ClientDetailPage = lazy(() => import("./pages/ClientDetailPage").then((m) => ({ default: m.ClientDetailPage })));
const ProjectsPage = lazy(() => import("./pages/ProjectsPage").then((m) => ({ default: m.ProjectsPage })));
const ProjectDetailPage = lazy(() => import("./pages/ProjectDetailPage").then((m) => ({ default: m.ProjectDetailPage })));
const MediaLibraryPage = lazy(() => import("./pages/MediaLibraryPage").then((m) => ({ default: m.MediaLibraryPage })));
const SourceAcquisitionPage = lazy(() => import("./pages/SourceAcquisitionPage").then((m) => ({ default: m.SourceAcquisitionPage })));
const ClipReviewPage = lazy(() => import("./pages/ClipReviewPage").then((m) => ({ default: m.ClipReviewPage })));
const EditorPage = lazy(() => import("./pages/EditorPage").then((m) => ({ default: m.EditorPage })));
const RenderQueuePage = lazy(() => import("./pages/RenderQueuePage").then((m) => ({ default: m.RenderQueuePage })));
const BrandKitsPage = lazy(() => import("./pages/BrandKitsPage").then((m) => ({ default: m.BrandKitsPage })));
const DeliveriesPage = lazy(() => import("./pages/DeliveriesPage").then((m) => ({ default: m.DeliveriesPage })));
const PublishingPage = lazy(() => import("./pages/PublishingPage").then((m) => ({ default: m.PublishingPage })));
const YouTubeChannelsPage = lazy(() => import("./pages/YouTubeChannelsPage").then((m) => ({ default: m.YouTubeChannelsPage })));
const AnalyticsPage = lazy(() => import("./pages/AnalyticsPage").then((m) => ({ default: m.AnalyticsPage })));
const ReportsPage = lazy(() => import("./pages/ReportsPage").then((m) => ({ default: m.ReportsPage })));
const QualityBenchmarksPage = lazy(() => import("./pages/QualityBenchmarksPage").then((m) => ({ default: m.QualityBenchmarksPage })));
const SettingsHealthPage = lazy(() => import("./pages/SettingsHealthPage").then((m) => ({ default: m.SettingsHealthPage })));

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: 1,
      staleTime: 5_000,
      refetchOnWindowFocus: false,
    },
  },
});

function RouteFallback() {
  return (
    <div className="card muted" role="status" style={{ padding: 24 }}>
      Loading view…
    </div>
  );
}

export function AppRoutes() {
  return (
    <AppShell>
      <ErrorBoundary>
        <Suspense fallback={<RouteFallback />}>
          <Routes>
            <Route path="/" element={<OverviewPage />} />
            <Route path="/clients" element={<ClientsPage />} />
            <Route path="/clients/:clientId" element={<ClientDetailPage />} />
            <Route path="/projects" element={<ProjectsPage />} />
            <Route path="/projects/:projectId" element={<ProjectDetailPage />} />
            <Route path="/media" element={<MediaLibraryPage />} />
            <Route path="/acquire" element={<SourceAcquisitionPage />} />
            <Route path="/review" element={<ClipReviewPage />} />
            <Route path="/editor" element={<EditorPage />} />
            <Route path="/editor/:workItemId" element={<EditorPage />} />
            <Route path="/renders" element={<RenderQueuePage />} />
            <Route path="/brands" element={<BrandKitsPage />} />
            <Route path="/deliveries" element={<DeliveriesPage />} />
            <Route path="/publishing" element={<PublishingPage />} />
            <Route path="/channels" element={<YouTubeChannelsPage />} />
            <Route path="/analytics" element={<AnalyticsPage />} />
            <Route path="/reports" element={<ReportsPage />} />
            <Route path="/quality" element={<QualityBenchmarksPage />} />
            <Route path="/settings" element={<SettingsHealthPage />} />
            <Route path="*" element={<Navigate to="/" replace />} />
          </Routes>
        </Suspense>
      </ErrorBoundary>
    </AppShell>
  );
}

export default function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <AppRoutes />
      </BrowserRouter>
    </QueryClientProvider>
  );
}
