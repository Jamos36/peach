import { useEffect, useRef, useState, type ReactNode } from "react";
import { NavLink, useLocation } from "react-router";
import { isAvailable, useModules } from "../modules";
import { NAV_GROUPS, ROUTES } from "../routes";
import { Icon } from "./Icon";
import type { User } from "../api/client";
import { NewInvestigationAction } from "./ui";

const COLLAPSE_KEY = "argus.nav.collapsed";

function readCollapsed(): boolean {
  try {
    return localStorage.getItem(COLLAPSE_KEY) === "1";
  } catch {
    return false;
  }
}

export function Brand() {
  return <span className="brand-name">ARGUS</span>;
}

export function Shell({ children, user, onLogout }: { children: ReactNode; user: User; onLogout: () => void }) {
  const data = useModules();
  const [collapsed, setCollapsed] = useState(readCollapsed);
  const { pathname } = useLocation();
  const first = useRef(true);

  useEffect(() => {
    try {
      localStorage.setItem(COLLAPSE_KEY, collapsed ? "1" : "0");
    } catch {
      /* storage unavailable: preference lasts for this page only */
    }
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
            const items = ROUTES.filter((r) => r.nav === group.id && r.module && isAvailable(data, r.module));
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
          <span className="topbar-user">Signed in as <strong>{user.username}</strong></span>
          <button type="button" className="button" onClick={onLogout}>Sign out</button>
        </header>
        <main id="main" tabIndex={-1}>
          {children}
        </main>
      </div>
    </div>
  );
}
