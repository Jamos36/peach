import type { ReactNode } from "react";
import { Route, Routes, useLocation, useParams } from "react-router";
import type { IconName } from "./components/Icon";
import { findModule, owningModule, useModules } from "./modules";
import { AlertsPage } from "./pages/Alerts";
import { AiGovernance } from "./pages/aigov/AiGovernance";
import { CaseDetailPage, CasesList, PreservationQueue } from "./pages/Cases";
import { Diagnostics } from "./pages/Diagnostics";
import { FrameworksPage } from "./pages/frameworks/Frameworks";
import { FindingDetail, FindingsList } from "./pages/Findings";
import { InvestigationDetail, InvestigationsList } from "./pages/Investigation";
import { Models } from "./pages/Models";
import { ModulesPage } from "./pages/Modules";
import { ModuleView } from "./pages/ModuleView";
import { NewInvestigation } from "./pages/NewInvestigation";
import { NotFound } from "./pages/NotFound";
import { PendingScopes } from "./pages/Scopes";
import { Overview } from "./pages/Overview";
import { Retention } from "./pages/Retention";
import { NewRulePage, NewWorkflowPage, RulePage, RulesPage, WorkflowPage } from "./pages/rules/Rules";
import { Secrets } from "./pages/Secrets";
import { SelectionDetail, SelectionsList } from "./pages/Selections";
import { SetupStatus } from "./pages/Setup";
import { SourceDetail, Sources } from "./pages/Sources";
import { Unavailable } from "./pages/Unavailable";
import { Users } from "./pages/Users";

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
  /** Navigation shows the entry only to holders of one of these permissions (21B). The server enforces regardless. */
  permissions?: string[];
  element: ReactNode;
}

const moduleView = (id: string, label: string) => <ModuleView moduleId={id} title={label} />;

// Placeholder module pages (no nav entry, 21B) say where the feature lives inside investigations and cases.
// Core routes without their own manifest entry (findings, cases, sources, modules, diagnostics) fall under the
// core module's "/" route and show their real empty state.
export const ROUTES: RouteDef[] = [
  { path: "/", module: "core", label: "Overview", icon: "overview", nav: "work", element: <Overview /> },
  { path: "/investigations", module: "core", label: "Investigations", icon: "investigations", nav: "work", permissions: ["investigations.read"], element: <InvestigationsList /> },
  { path: "/investigations/new", module: "core", label: "New Investigation", icon: "plus", element: <NewInvestigation /> },
  { path: "/investigations/:jobId", module: "core", label: "Investigation", icon: "investigations", element: <InvestigationDetail /> },
  { path: "/selections", module: "core", label: "Selections", icon: "cases", nav: "work", permissions: ["investigations.read"], element: <SelectionsList /> },
  { path: "/selections/:selectionId", module: "core", label: "Selection", icon: "cases", element: <SelectionDetail /> },
  { path: "/findings", module: "core", label: "Findings", icon: "findings", nav: "work", permissions: ["cases.read"], element: <FindingsList /> },
  { path: "/findings/:findingId", module: "core", label: "Finding", icon: "findings", element: <FindingDetail /> },
  { path: "/alerts", module: "alerts", label: "Alerts", icon: "alerts", nav: "work", permissions: ["alerts.read"], element: <AlertsPage /> },
  { path: "/cases", module: "core", label: "Cases", icon: "cases", nav: "work", permissions: ["cases.read"], element: <CasesList /> },
  { path: "/cases/:caseId", module: "core", label: "Case", icon: "cases", element: <CaseDetailPage /> },
  { path: "/scopes", module: "core", label: "Pending scopes", icon: "cases", nav: "work", permissions: ["scopes.approve"], element: <PendingScopes /> },
  { path: "/preservation", module: "core", label: "Preservation requests", icon: "cases", nav: "work", permissions: ["evidence.preserve.authorize"], element: <PreservationQueue /> },
  { path: "/analytics", module: "analytics", label: "Analytics", icon: "module", element: moduleView("analytics", "Analytics") },
  { path: "/discovery", module: "discovery", label: "Discovery", icon: "module", element: moduleView("discovery", "Discovery") },
  { path: "/correlation", module: "correlation", label: "Correlation", icon: "module", element: moduleView("correlation", "Correlation") },
  { path: "/commands", module: "commands", label: "Commands", icon: "module", element: moduleView("commands", "Commands") },
  { path: "/ai-governance", module: "ai_governance", label: "AI governance", icon: "module", nav: "analysis", permissions: ["investigations.read", "aigov.exceptions.approve"], element: <AiGovernance /> },
  { path: "/frameworks", module: "frameworks", label: "Frameworks", icon: "module", nav: "analysis", permissions: ["investigations.read"], element: <FrameworksPage /> },
  { path: "/rules", module: "rules", label: "Rules", icon: "module", nav: "analysis", permissions: ["rules.read", "rules.pause"], element: <RulesPage /> },
  { path: "/rules/new", module: "rules", label: "New rule", icon: "module", element: <NewRulePage /> },
  { path: "/rules/workflows/new", module: "rules", label: "New workflow", icon: "module", element: <NewWorkflowPage /> },
  { path: "/rules/workflows/:workflowId", module: "rules", label: "Workflow", icon: "module", element: <WorkflowPage /> },
  { path: "/rules/:ruleId", module: "rules", label: "Rule", icon: "module", element: <RulePage /> },
  { path: "/graph", module: "graph", label: "Relationships", icon: "module", element: moduleView("graph", "Relationships") },
  { path: "/assistant", module: "assistant", label: "Assistant", icon: "module", element: moduleView("assistant", "Assistant") },
  { path: "/reports", module: "reports", label: "Reports", icon: "module", element: moduleView("reports", "Reports") },
  { path: "/setup", module: "core", label: "Setup", icon: "modules", element: <SetupStatus /> },
  { path: "/setup/sources", module: "core", label: "Sources", icon: "sources", nav: "setup", permissions: ["admin.sources"], element: <Sources /> },
  { path: "/setup/secrets", module: "core", label: "Secret references", icon: "secrets", nav: "setup", permissions: ["admin.settings"], element: <Secrets /> },
  // Owned by the inference module in the manifest: the page opens once that module is available.
  { path: "/setup/models", module: "inference", label: "Models", icon: "module", nav: "setup", permissions: ["admin.settings"], element: <Models /> },
  { path: "/settings/modules", module: "core", label: "Modules", icon: "modules", nav: "setup", element: <ModulesPage /> },
  { path: "/setup/users", module: "core", label: "Users", icon: "users", nav: "setup", permissions: ["admin.users"], element: <Users /> },
  { path: "/setup/retention", module: "core", label: "Retention", icon: "retention", nav: "setup", permissions: ["admin.settings"], element: <Retention /> },
  { path: "/diagnostics", module: "core", label: "Diagnostics", icon: "diagnostics", nav: "setup", permissions: ["admin.settings"], element: <Diagnostics /> },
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
