// Workspace preferences (02C). Types mirror backend/src/argus/api/workspace_routes.py. The server stores ids,
// filter values and time windows only, private to each user, and rechecks case access on every restore and open.

import { request } from "../api/client";
import type { ThemePref } from "./theme";

const enc = encodeURIComponent;

export type ListName = "alerts" | "findings" | "investigations" | "selections";
export type WidgetId = "my_investigations" | "runs_attention" | "alerts_queue" | "findings_review" | "source_status" | "bookmarks";
export type BookmarkKind = "investigation" | "finding" | "alert" | "window";

export interface ViewFilters {
  case_id?: string | null;
  job_id?: string | null;
  status?: string | null;
  state?: string | null;
  assignee?: "me" | "unassigned" | null;
  mode?: "test" | "production" | null;
  text?: string | null;
}

export interface SavedView {
  view_id: string;
  name: string;
  list: ListName;
  filters: ViewFilters;
  created_at: string;
}

export interface RestoredView {
  view_id: string;
  name: string;
  list: ListName;
  filters: ViewFilters;
  removed: { field: string; reason: "not_accessible" }[];
}

export interface Bookmark {
  bookmark_id: string;
  kind: BookmarkKind;
  target_id: string;
  label: string;
  subject_ref: string | null;
  start: string | null;
  end: string | null;
  created_at: string;
}

export interface NewBookmark {
  kind: BookmarkKind;
  target_id: string;
  label: string;
  subject_ref?: string | null;
  start?: string;
  end?: string;
}

export interface Preferences {
  layout: WidgetId[];
  theme: ThemePref;
  active_views: Partial<Record<ListName, string>>;
}

export interface Workspace extends Preferences {
  views: SavedView[];
  bookmarks: Bookmark[];
}

/** Only set values travel; empty fields are dropped so a view never carries more than the analyst chose. */
export function compactFilters(f: ViewFilters): ViewFilters {
  return Object.fromEntries(Object.entries(f).filter(([, v]) => v !== null && v !== undefined && v !== "")) as ViewFilters;
}

export const workspaceApi = {
  get: (signal?: AbortSignal) => request<Workspace>("GET", "/workspace", { signal }),
  savePreferences: (p: Preferences) => request<Workspace>("PUT", "/workspace/preferences", { body: p }),
  createView: (name: string, list: ListName, filters: ViewFilters) =>
    request<SavedView>("POST", "/workspace/views", { body: { name, list, filters: compactFilters(filters) } }),
  deleteView: (id: string) => request<void>("DELETE", `/workspace/views/${enc(id)}`),
  restoreView: (id: string) => request<RestoredView>("POST", `/workspace/views/${enc(id)}/restore`),
  createBookmark: (b: NewBookmark) => request<Bookmark>("POST", "/workspace/bookmarks", { body: b }),
  deleteBookmark: (id: string) => request<void>("DELETE", `/workspace/bookmarks/${enc(id)}`),
  openBookmark: (id: string) => request<Bookmark>("POST", `/workspace/bookmarks/${enc(id)}/open`),
};
