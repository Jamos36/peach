import type { ReactNode } from "react";
import { Route, Routes, useLocation, useParams } from "react-router";
import type { IconName } from "./components/Icon";
import { findModule, owningModule, useModules } from "./modules";
import { Diagnostics } from "./pages/Diagnostics";
import { FindingDetail, FindingsList } from "./pages/Findings";
import { InvestigationDetail, InvestigationsList } from "./pages/Investigation";
import { Models } from "./pages/Models";
import { ModulesPage } from "./pages/Modules";
import { ModuleView } from "./pages/ModuleView";
import { NewInvestigation } from "./pages/NewInvestigation";
import { NotFound } from "./pages/NotFound";
import { Overview } from "./pages/Overview";
import { Records } from "./pages/Records";
import { Retention } from "./pages/Retention";
import { Secrets } from "./pages/Secrets";
import { SelectionDetail, SelectionsList } from "./pages/Selections";
import { SetupStatus } from "./pages/Setup";
import { SourceDetail, Sources } from "./pages/Sources";
import { Unavailable } from "./pages/Unavailable";

export const NAV_GROUPS = [
  { id: "work", label: "Work" },
  { id: "analysis", label: "Analysis" },
  { id: "setup", label: "Setup" },
] as const;

export interface RouteDef {
  path: string;
  /** Module id from backend/src/argus/registry/manifests.py. Core-only pages use "core". */
  module: string;
  label: string;
  icon: IconName;
  nav?: (typeof NAV_GROUPS)[number]["id"];
  element: ReactNode;
}

const records = (kind: "findings" | "alerts" | "cases") => <Records kind={kind} />;
const moduleView = (id: string, label: string) => <ModuleView moduleId={id} title={label} />;

// Core routes without their own manifest entry (findings, cases, sources, modules, diagnostics) fall under the
// core module's "/" route and show their real empty state.
export const ROUTES: RouteDef[] = [
  { path: "/", module: "core", label: "Overview", icon: "overview", nav: "work", element: <Overview /> },
  { path: "/investigations", module: "core", label: "Investigations", icon: "investigations", nav: "work", element: <InvestigationsList /> },
  { path: "/investigations/new", module: "core", label: "New Investigation", icon: "plus", element: <NewInvestigation /> },
  { path: "/investigations/:jobId", module: "core", label: "Investigation", icon: "investigations", element: <InvestigationDetail /> },
  { path: "/selections", module: "core", label: "Selections", icon: "cases", nav: "work", element: <SelectionsList /> },
  { path: "/selections/:selectionId", module: "core", label: "Selection", icon: "cases", element: <SelectionDetail /> },
  { path: "/findings", module: "core", label: "Findings", icon: "findings", nav: "work", element: <FindingsList /> },
  { path: "/findings/:findingId", module: "core", label: "Finding", icon: "findings", element: <FindingDetail /> },
  { path: "/alerts", module: "alerts", label: "Alerts", icon: "alerts", nav: "work", element: records("alerts") },
  { path: "/cases", module: "core", label: "Cases", icon: "cases", nav: "work", element: records("cases") },
  { path: "/analytics", module: "analytics", label: "Analytics", icon: "module", nav: "analysis", element: moduleView("analytics", "Analytics") },
  { path: "/discovery", module: "discovery", label: "Discovery", icon: "module", nav: "analysis", element: moduleView("discovery", "Discovery") },
  { path: "/correlation", module: "correlation", label: "Correlation", icon: "module", nav: "analysis", element: moduleView("correlation", "Correlation") },
  { path: "/commands", module: "commands", label: "Commands", icon: "module", nav: "analysis", element: moduleView("commands", "Commands") },
  { path: "/ai-governance", module: "ai_governance", label: "AI governance", icon: "module", nav: "analysis", element: moduleView("ai_governance", "AI governance") },
  { path: "/frameworks", module: "frameworks", label: "Frameworks", icon: "module", nav: "analysis", element: moduleView("frameworks", "Frameworks") },
  { path: "/graph", module: "graph", label: "Relationships", icon: "module", nav: "analysis", element: moduleView("graph", "Relationships") },
  { path: "/assistant", module: "assistant", label: "Assistant", icon: "module", nav: "analysis", element: moduleView("assistant", "Assistant") },
  { path: "/reports", module: "reports", label: "Reports", icon: "module", nav: "analysis", element: moduleView("reports", "Reports") },
  { path: "/setup", module: "core", label: "Setup", icon: "modules", element: <SetupStatus /> },
  { path: "/setup/sources", module: "core", label: "Sources", icon: "sources", nav: "setup", element: <Sources /> },
  { path: "/setup/secrets", module: "core", label: "Secret references", icon: "secrets", nav: "setup", element: <Secrets /> },
  // Owned by the inference module in the manifest: the page opens once that module is available.
  { path: "/setup/models", module: "inference", label: "Models", icon: "module", nav: "setup", element: <Models /> },
  { path: "/settings/modules", module: "core", label: "Modules", icon: "modules", nav: "setup", element: <ModulesPage /> },
  { path: "/setup/retention", module: "core", label: "Retention", icon: "retention", nav: "setup", element: <Retention /> },
  { path: "/diagnostics", module: "core", label: "Diagnostics", icon: "diagnostics", nav: "setup", element: <Diagnostics /> },
];

/**
 * Renders children only when both the declared module and the server-reported owner of the URL are available.
 * Otherwise the page content is never mounted.
 */
function ModuleGate({ moduleId, children }: { moduleId: string; children: ReactNode }) {
  const data = useModules();
  const { pathname } = useLocation();
  const declared = findModule(data, moduleId);
  if (declared?.status !== "available") return <Unavailable moduleId={moduleId} state={declared} />;
  const owner = owningModule(data, pathname);
  if (owner && owner.status !== "available") return <Unavailable moduleId={owner.id} state={owner} />;
  return <>{children}</>;
}

function SourceRoute() {
  const { moduleId = "" } = useParams();
  const data = useModules();
  const m = findModule(data, moduleId);
  if (!m || !m.provides.some((c) => c.startsWith("source."))) return <NotFound />;
  return (
    <ModuleGate moduleId={moduleId}>
      <SourceDetail module={m} />
    </ModuleGate>
  );
}

function FallbackRoute() {
  const data = useModules();
  const owner = owningModule(data, useLocation().pathname);
  if (owner && owner.status !== "available") return <Unavailable moduleId={owner.id} state={owner} />;
  return <NotFound />;
}

export function AppRoutes() {
  return (
    <Routes>
      {ROUTES.map((r) => (
        <Route key={r.path} path={r.path} element={<ModuleGate moduleId={r.module}>{r.element}</ModuleGate>} />
      ))}
      <Route path="/setup/sources/:moduleId" element={<SourceRoute />} />
      <Route path="*" element={<FallbackRoute />} />
    </Routes>
  );
}
