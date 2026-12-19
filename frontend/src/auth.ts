// Role-aware interface (21B): the signed-in user's roles and permissions, used to hide navigation entries and
// controls a role cannot use. Hiding is a convenience only; the server enforces every permission and a 403 is
// still shown as an error where it happens.
import { createContext, useContext } from "react";
import type { User } from "./api/client";

/** Mirrors the role_permissions seeded by the migrations, for servers whose /auth/me lists no permissions. */
const ROLE_PERMISSIONS: Record<string, string[]> = {
  admin: ["admin.settings", "admin.sources", "admin.users", "cases.assign_owner", "rules.pause", "sources.read"],
  alert_reviewer: ["alerts.read", "alerts.review"],
  analyst: ["alerts.create", "alerts.read", "cases.read", "cases.write", "evidence.preserve.request", "evidence.read",
    "exports.read", "investigations.read", "investigations.write", "rules.pause", "rules.read", "rules.write", "sources.read"],
  approver: ["aigov.exceptions.approve", "evidence.preserve.authorize", "production.approve", "rules.approve",
    "rules.pause", "rules.read", "rules.rollout", "scopes.approve"],
};

export function permissionsOf(user: User): Set<string> {
  return new Set(user.permissions ?? user.roles.flatMap((r) => ROLE_PERMISSIONS[r] ?? []));
}

/** null outside a signed-in shell (tests rendering a page alone): every control stays visible there. */
export const UserContext = createContext<User | null>(null);

export function useUser(): User | null {
  return useContext(UserContext);
}

/** Whether the signed-in user holds `permission`. Without a known user, true (the server decides). */
export function useCan(permission: string): boolean {
  const user = useUser();
  return user === null || permissionsOf(user).has(permission);
}
