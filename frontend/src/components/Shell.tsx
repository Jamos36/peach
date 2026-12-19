import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { NavLink, useLocation, useNavigate } from "react-router";
import { isAvailable, useModules } from "../modules";
import { NAV_GROUPS, ROUTES } from "../routes";
import { Icon } from "./Icon";
import type { User } from "../api/client";
import { NewInvestigationAction } from "./ui";
import { readPref, writePref } from "../workspace/storage";
import { applyTheme, storedTheme, THEME_LABEL, type ThemePref } from "../workspace/theme";
import { setLinkToken, useLinkMessages } from "../workspace/linked";
import { useWorkspace } from "../workspace/WorkspaceContext";
import { AssistantPanel } from "../assistant/AssistantPanel";
import { AssistantContextProvider } from "../assistant/context";
import { permissionsOf } from "../auth";

function readCollapsed(): boolean {
  return readPref("argus.nav.collapsed") === "1";
}

/** Theme choice: applied at once, saved to the user's server-side preferences when the workspace is available. */
function ThemeSelect() {
  const ws = useWorkspace();
  const id = useId();
  const [choice, setChoice] = useState<ThemePref>(() => (ws.load.state === "ok" ? ws.load.value.theme : storedTheme()));
  useEffect(() => {
    if (ws.load.state === "ok") setChoice(ws.load.value.theme);
  }, [ws.load]);
  function choose(t: ThemePref) {
    setChoice(t);
    applyTheme(t);
    if (ws.load.state === "ok") ws.savePreferences({ theme: t }).catch(() => undefined);
  }
  return (
    <span className="theme-select">
      <label htmlFor={id}>Theme</label>
      <select id={id} value={choice} onChange={(e) => choose(e.target.value as ThemePref)}>
        {(Object.keys(THEME_LABEL) as ThemePref[]).map((t) => <option key={t} value={t}>{THEME_LABEL[t]}</option>)}
      </select>
    </span>
  );
}

/** A linked window (02C) follows the investigation opened in its partner tab. Ids only; access is checked by the
 *  server when the page loads. */
function LinkFollower() {
  const navigate = useNavigate();
  const { pathname, search } = useLocation();
  useEffect(() => {
    const t = new URLSearchParams(search).get("link");
    if (t) setLinkToken(t);
  }, [search]);
  useLinkMessages((m) => {
    const path = `/investigations/${encodeURIComponent(m.job_id)}`;
    if (m.type === "open" && pathname !== path) navigate(path);
  });
  return null;
}

export function Brand() {
  return <span className="brand-name">ARGUS</span>;
}

export function Shell({ children, user, onLogout }: { children: ReactNode; user: User; onLogout: () => void }) {
  const data = useModules();
  const [collapsed, setCollapsed] = useState(readCollapsed);
  // 16B: the contextual assistant, only when its module is available. Open state and conversation: memory only.
  const { pathname } = useLocation();
  const perms = permissionsOf(user);
  // The assistant's endpoints need investigations.write (analysts); other roles are not offered it.
  const assistantOn = isAvailable(data, "assistant") && perms.has("investigations.write");
  const [assistantOpen, setAssistantOpen] = useState(false);
  const first = useRef(true);

  useEffect(() => {
    writePref("argus.nav.collapsed", collapsed ? "1" : "0");
  }, [collapsed]);

  // Move focus to the new page heading on navigation so keyboard and screen-reader users land on content.
  useEffect(() => {
    if (first.current) {
      first.current = false;
      return;
    }
    document.querySelector<HTMLElement>("#main h1")?.focus();
  }, [pathname]);

  return (
    <div className="shell" data-collapsed={collapsed}>
      <a className="skip-link" href="#main">Skip to content</a>
      <LinkFollower />
      <aside className="sidenav">
        <div className="sidenav-head">
          <Brand />
          <button type="button" className="nav-toggle" aria-expanded={!collapsed} aria-controls="primary-nav"
                  onClick={() => setCollapsed((c) => !c)}>
            <Icon name="collapse" />
            <span className="sr-only">{collapsed ? "Expand navigation" : "Collapse navigation"}</span>
          </button>
        </div>
        <nav id="primary-nav" aria-label="Primary">
          {NAV_GROUPS.map((group) => {
            const items = ROUTES.filter((r) => r.nav === group.id && r.module && isAvailable(data, r.module)
              && (!r.permissions || r.permissions.some((p) => perms.has(p))));
            if (items.length === 0) return null;
            return (
              <div key={group.id} className="nav-group">
                <h2 className="nav-group-label" id={`nav-${group.id}`}>{group.label}</h2>
                <ul aria-labelledby={`nav-${group.id}`}>
                  {items.map((r) => (
                    <li key={r.path}>
                      <NavLink to={r.path} end={r.path === "/"} title={collapsed ? r.label : undefined}>
                        <Icon name={r.icon} />
                        <span className="nav-label">{r.label}</span>
                      </NavLink>
                    </li>
                  ))}
                </ul>
              </div>
            );
          })}
        </nav>
      </aside>
      <div className="workspace">
        <header className="topbar">
          <NewInvestigationAction />
          {assistantOn && (
            <button type="button" className="button" aria-expanded={assistantOpen} aria-controls="assistant-panel"
                    onClick={() => setAssistantOpen((o) => !o)}>
              Assistant
            </button>
          )}
          <ThemeSelect />
          <span className="topbar-user">Signed in as <strong>{user.username}</strong></span>
          <button type="button" className="button" onClick={onLogout}>Sign out</button>
        </header>
        <AssistantContextProvider>
          <div className="workspace-body">
            <main id="main" tabIndex={-1}>
              {children}
            </main>
            {assistantOn && <AssistantPanel id="assistant-panel" hidden={!assistantOpen} onClose={() => setAssistantOpen(false)} />}
          </div>
        </AssistantContextProvider>
      </div>
    </div>
  );
}
