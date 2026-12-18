import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { SourceView } from "../api/client";
import { core, mod, modulesResponse, renderAt, stubApi } from "./fixtures";

const srcMod = mod("src-k", { provides: ["source.src-k"], ui_routes: ["/setup/sources/src-k"], analyses: ["src-k retrieval"] });
const inference = mod("inference", { provides: ["inference.model"], ui_routes: ["/setup/models"] });
const MARKER = "payload-marker-1";
const PRESENT = "present" as const;
const MISSING = "missing" as const;

function view(id: string, over: Partial<SourceView> = {}): SourceView {
  return {
    config: { id, kind: "src-k", name: `source-${id}`, read_only: true, secret_ref: `${id}-token`, scopes: [], options: {} },
    secret: PRESENT,
    connection: { state: "saved", code: null, message: null, checked_at: null },
    checks: [],
    ...over,
  };
}

const SECRETS = { directory: "present", references: [{ name: "src-1-token", present: true, used_by: [] }] };

describe("sources setup", () => {
  it("distinguishes saved from connected and shows configuration checks", async () => {
    stubApi({
      "/modules": { body: modulesResponse([core, srcMod]) },
      "/settings/sources": { body: [
        view("src-1"),
        view("src-2", { connection: { state: "connected", code: null, message: null, checked_at: "2026-01-01T00:00:00Z" } }),
        view("src-3", { secret: MISSING, connection: { state: "failed", code: "unauthorized", message: "source refused the configured credentials", checked_at: "2026-01-01T00:00:00Z" },
                        checks: [{ code: "missing_trust_configuration", message: "no internal CA bundle is configured (ARGUS_CA_BUNDLE)" },
                                 { code: "not_allowlisted", message: "host is not on the egress allowlist" }] }),
      ] },
    });
    renderAt("/setup/sources");
    const table = await screen.findByRole("table", { name: "Configured sources" });
    const [, r1, r2, r3] = within(table).getAllByRole("row");
    expect(within(r1!).getByText("Saved")).toBeTruthy();
    expect(within(r1!).getByText("Not tested")).toBeTruthy();
    expect(within(r1!).queryByText(/Connected/)).toBeNull();
    expect(within(r2!).getByText(/^Connected /)).toBeTruthy();
    expect(within(r2!).queryByText("Saved")).toBeNull();
    expect(within(r3!).getByText("Failed: unauthorized")).toBeTruthy();
    expect(within(r3!).getByText("Missing trust configuration")).toBeTruthy();
    expect(within(r3!).getByText("Not allowlisted")).toBeTruthy();
    expect(within(r3!).getByText("File missing")).toBeTruthy();
  });

  it("saves a source with a secret reference only and reports it as saved, not connected", async () => {
    let saved: unknown = null;
    const fetch = stubApi({
      "/modules": { body: modulesResponse([core, srcMod]) },
      "/settings/secrets": { body: SECRETS },
      "/settings/sources": () => ({ body: saved ? [view("src-1")] : [] }),
      "PUT /sources/src-1": (init) => {
        saved = JSON.parse(String(init?.body));
        return { body: saved };
      },
    });
    const { container } = renderAt("/setup/sources/src-k");
    await screen.findByRole("heading", { name: "Add a source" });
    expect(container.querySelector("input[type=password]")).toBeNull();
    const user = userEvent.setup();
    await user.type(screen.getByLabelText("Source ID"), "src-1");
    await user.type(screen.getByLabelText("Name"), "source-1");
    await user.selectOptions(screen.getByLabelText("Secret reference"), "src-1-token");
    await user.type(screen.getByLabelText("Connection options"), "url = https://src.internal/api{enter}page_size = 500");
    await user.click(screen.getByRole("button", { name: "Save source" }));
    expect((await screen.findByRole("alert")).textContent).toMatch(/read-only/); // refused without attestation
    await user.click(screen.getByLabelText(/read-only access/));
    await user.click(screen.getByRole("button", { name: "Save source" }));
    expect((await screen.findByText(/^Saved\. The connection has not been tested/))).toBeTruthy();
    expect(saved).toEqual({ id: "src-1", kind: "src-k", name: "source-1", read_only: true, secret_ref: "src-1-token",
                            scopes: [], options: { url: "https://src.internal/api", page_size: 500 } });
    const row = within(await screen.findByRole("table", { name: "Configured src-k sources" })).getAllByRole("row")[1]!;
    expect(within(row).getByText("Saved")).toBeTruthy();
    expect(within(row).getByText("src-1-token")).toBeTruthy();
    expect(fetch.mock.calls.filter(([u]) => String(u).endsWith("/test"))).toHaveLength(0);
  });

  it("renders a failed connection test as code and safe message", async () => {
    let tested = false;
    const failed = view("src-1", { connection: { state: "failed", code: "health_check_error", message: "connection test raised ConnectError", checked_at: "2026-01-01T00:00:00Z" } });
    stubApi({
      "/modules": { body: modulesResponse([core, srcMod]) },
      "/settings/secrets": { body: SECRETS },
      "/settings/sources": () => ({ body: [tested ? failed : view("src-1")] }),
      "POST /sources/src-1/test": () => {
        tested = true;
        return { body: failed };
      },
    });
    renderAt("/setup/sources/src-k");
    await userEvent.click(await screen.findByRole("button", { name: "Test connection" }));
    const status = await screen.findByRole("status");
    expect(status.textContent).toContain("Failed: health_check_error");
    expect(status.textContent).toContain("connection test raised ConnectError");
  });

  it.each([
    ["an error envelope", { status: 502, body: { code: "upstream_error", message: "source request failed", detail: { body: MARKER } } }, "upstream_error"],
    ["a validation error", { status: 422, body: { code: "validation_error", message: "request failed validation", detail: { errors: [{ loc: ["body", "options"], type: "value_error", input: MARKER }] } } }, "options"],
  ])("never renders response payloads from %s", async (_, reply, shown) => {
    stubApi({
      "/modules": { body: modulesResponse([core, srcMod]) },
      "/settings/secrets": { body: SECRETS },
      "/settings/sources": { body: [view("src-1")] },
      "PUT /sources/src-1": reply,
    });
    renderAt("/setup/sources/src-k?source=src-1");
    await screen.findByRole("heading", { name: "Edit src-1" });
    await userEvent.click(screen.getByRole("button", { name: "Save source" }));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain(shown);
    expect(document.body.textContent).not.toContain(MARKER);
  });

  it("does not show a non-envelope body", async () => {
    stubApi({ "/modules": { body: modulesResponse([core]) } });
    const fetch = (globalThis.fetch as ReturnType<typeof stubApi>);
    const original = fetch.getMockImplementation()!;
    fetch.mockImplementation(async (input, init) =>
      String(input).endsWith("/settings/sources") ? new Response(`<html>${MARKER}</html>`, { status: 502 }) : original(input, init));
    renderAt("/setup/sources");
    expect((await screen.findByRole("alert")).textContent).toContain("502");
    expect(document.body.textContent).not.toContain(MARKER);
  });
});

describe("models, retention and diagnostics", () => {
  it("reports missing trust configuration and allowlist problems after saving a model provider", async () => {
    let saved = false;
    const result = {
      config: { id: "model-1", kind: "openai_compatible", base_url: "https://model.internal/v1", secret_ref: "src-1-token", assignments: { triage: "model-a" }, allowed_data_classes: ["class-a"] },
      secret: PRESENT,
      checks: [{ code: "missing_trust_configuration", message: "no internal CA bundle is configured (ARGUS_CA_BUNDLE)" },
               { code: "not_allowlisted", message: "host is not on the egress allowlist" }],
    };
    stubApi({
      "/modules": { body: modulesResponse([core, inference]) },
      "/settings/secrets": { body: SECRETS },
      "/settings/models": () => ({ body: saved ? [result] : [] }),
      "PUT /settings/models/model-1": () => {
        saved = true;
        return { body: result };
      },
    });
    const { container } = renderAt("/setup/models");
    await screen.findByRole("heading", { name: "Add a model provider" });
    expect(container.querySelector("input[type=password]")).toBeNull();
    const user = userEvent.setup();
    await user.type(screen.getByLabelText("Provider ID"), "model-1");
    await user.type(screen.getByLabelText("Base URL"), "https://model.internal/v1");
    await user.selectOptions(screen.getByLabelText("Secret reference"), "src-1-token");
    await user.type(screen.getByLabelText("Task assignments"), "triage = model-a");
    await user.click(screen.getByRole("button", { name: "Save provider" }));
    const status = await screen.findByRole("status");
    expect(within(status).getByText("Saved")).toBeTruthy();
    expect(within(status).getByText("Not tested")).toBeTruthy();
    expect(within(status).getByText("Missing trust configuration")).toBeTruthy();
    expect(within(status).getByText("Not allowlisted")).toBeTruthy();
    expect(status.textContent).toContain("ARGUS_CA_BUNDLE");
  });

  it("shows unset retention as a site decision", async () => {
    stubApi({ "/modules": { body: modulesResponse([core]) },
              "/settings/retention": { body: [{ object_type: "findings", days: null }, { object_type: "exports", days: 30 }] } });
    renderAt("/setup/retention");
    const table = await screen.findByRole("table", { name: "Retention policies" });
    expect(within(table).getByText("Not set (site decision)")).toBeTruthy();
    expect(within(table).getByText("30 days")).toBeTruthy();
  });

  it("shows deployment diagnostics including missing trust configuration", async () => {
    stubApi({
      "/modules": { body: modulesResponse([core]) },
      "/health": { body: { status: "ok" } },
      "/version": { body: { api_version: "v1", app_version: "0.1.0", contracts: {} } },
      "/capabilities": { body: { available: [], unavailable: {} } },
      "/settings/diagnostics": { body: {
        app_version: "0.1.0", contracts: {}, schema_version: 2, schema_expected: 2,
        mounts: [{ name: "state_dir", path: "/var/argus/state", exists: true, readable: true, writable: true }],
        egress_allowlist_entries: 0, egress_http_allowlist_entries: 0, ca_bundle: "not_configured",
        module_status: { available: 1 }, enabled_modules: [] } },
    });
    renderAt("/diagnostics");
    const section = (await screen.findByRole("heading", { name: "Deployment" })).closest("section")!;
    expect(await within(section).findByText("Missing trust configuration")).toBeTruthy();
    expect(within(section).getByText("Version 2 of 2")).toBeTruthy();
    expect(within(section).getByText(/all outbound connections are denied/)).toBeTruthy();
  });
});
