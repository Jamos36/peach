import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { adminUser, core, modulesResponse, renderAt, stubApi } from "./fixtures";

const UNAUTH = { status: 401, body: { code: "unauthenticated", message: "authentication required" } };
const ENTERED = "placeholder-pass-1";
const TOKEN = "opaque-token-1";

function storageText() {
  return JSON.stringify({ ...localStorage }) + JSON.stringify({ ...sessionStorage }) + document.cookie;
}

describe("sign in", () => {
  it("routes an unauthenticated session to sign-in, then into the app without persisting the password", async () => {
    let signedIn = false;
    const fetch = stubApi({
      "/modules": () => (signedIn ? { body: modulesResponse([core]) } : UNAUTH),
      "/auth/me": () => (signedIn ? { body: adminUser } : UNAUTH),
      "POST /auth/login": () => {
        signedIn = true;
        return { body: { token: TOKEN, user: adminUser } };
      },
    });
    renderAt("/findings");
    expect(await screen.findByRole("heading", { level: 1, name: "Sign in" })).toBeTruthy();
    expect(screen.queryByRole("navigation")).toBeNull();
    const user = userEvent.setup();
    await user.type(screen.getByLabelText("Username"), "admin-1");
    await user.type(screen.getByLabelText("Password"), ENTERED);
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("heading", { level: 1, name: "Findings" })).toBeTruthy();
    expect(within(screen.getByRole("banner")).getByText("admin-1")).toBeTruthy();
    const login = fetch.mock.calls.find(([, init]) => init?.method === "POST");
    expect(JSON.parse(String(login?.[1]?.body))).toEqual({ username: "admin-1", password: ENTERED });
    expect(storageText()).not.toContain(ENTERED);
    expect(storageText()).not.toContain(TOKEN);
  });

  it("reports wrong credentials and clears the password field", async () => {
    stubApi({
      "/modules": UNAUTH,
      "POST /auth/login": { status: 401, body: { code: "invalid_credentials", message: "invalid username or password" } },
    });
    renderAt("/");
    await screen.findByRole("heading", { level: 1, name: "Sign in" });
    const user = userEvent.setup();
    await user.type(screen.getByLabelText("Username"), "admin-1");
    await user.type(screen.getByLabelText("Password"), ENTERED);
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect((await screen.findByRole("alert")).textContent).toBe("Username or password is incorrect.");
    expect((screen.getByLabelText("Password") as HTMLInputElement).value).toBe("");
    expect(screen.getByRole("heading", { level: 1, name: "Sign in" })).toBeTruthy();
  });

  it("returns to sign-in, not the error page, when a page request finds the session expired", async () => {
    stubApi({ "/modules": { body: modulesResponse([core]) }, "/settings/sources": UNAUTH });
    renderAt("/setup/sources");
    expect(await screen.findByRole("heading", { level: 1, name: "Sign in" })).toBeTruthy();
    expect(screen.queryByText(/rejected/)).toBeNull();
  });

  it("signs out from the top bar", async () => {
    const fetch = stubApi({ "/modules": { body: modulesResponse([core]) }, "POST /auth/logout": { status: 204, body: null } });
    renderAt("/");
    await screen.findByRole("navigation", { name: "Primary" });
    const banner = screen.getByRole("banner");
    expect(banner.querySelector(".topbar-user")?.textContent).toBe("Signed in as admin-1");
    await userEvent.click(within(banner).getByRole("button", { name: "Sign out" }));
    expect(await screen.findByRole("heading", { level: 1, name: "Sign in" })).toBeTruthy();
    expect(fetch.mock.calls.some(([u, init]) => String(u) === "/api/v1/auth/logout" && init?.method === "POST")).toBe(true);
  });
});

describe("first administrator", () => {
  const SETUP = { status: 503, body: { code: "setup_required", message: "create the first local admin via setup" } };

  async function fill() {
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("Setup token"), "token-1");
    await user.type(screen.getByLabelText("Username"), "admin-1");
    await user.type(screen.getByLabelText("Password"), ENTERED);
    await user.type(screen.getByLabelText("Confirm password"), ENTERED);
    await user.click(screen.getByRole("button", { name: "Create administrator" }));
  }

  it("explains the server's setup_local_only refusal", async () => {
    stubApi({
      "/modules": SETUP,
      "POST /setup/admin": { status: 403, body: { code: "setup_local_only", message: "setup is accepted only from the local operator" } },
    });
    renderAt("/");
    await fill();
    const alert = await screen.findByRole("alert");
    expect(within(alert).getByRole("heading", { name: "This browser cannot create the first administrator" })).toBeTruthy();
    expect(alert.textContent).toContain("setup_local_only");
    expect(alert.textContent).toContain("server host");
    expect(screen.queryByLabelText("Password")).toBeNull();
  });

  it("shows where to read the token when the server refuses it", async () => {
    stubApi({
      "/modules": SETUP,
      "POST /setup/admin": { status: 403, body: { code: "setup_token_invalid", message: "the setup token does not match" } },
    });
    renderAt("/");
    expect((await screen.findAllByText(/docker compose exec argus cat \/var\/argus\/state\/setup-token/)).length).toBeGreaterThan(0);
    await fill();
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("setup_token_invalid");
    expect((screen.getByLabelText("Setup token") as HTMLInputElement).value).toBe("token-1");
  });

  it("creates the administrator, then continues to sign-in", async () => {
    let created = false;
    const fetch = stubApi({
      "/modules": () => (created ? UNAUTH : SETUP),
      "POST /setup/admin": () => {
        created = true;
        return { status: 201, body: adminUser };
      },
    });
    renderAt("/");
    await fill();
    expect(await screen.findByRole("heading", { level: 1, name: "Administrator created" })).toBeTruthy();
    const sent = fetch.mock.calls.find(([u]) => String(u) === "/api/v1/setup/admin");
    expect(JSON.parse(String(sent?.[1]?.body))).toMatchObject({ username: "admin-1", setup_token: "token-1" });
    await userEvent.click(screen.getByRole("button", { name: "Continue to sign in" }));
    expect(await screen.findByRole("heading", { level: 1, name: "Sign in" })).toBeTruthy();
    expect(storageText()).not.toContain(ENTERED);
  });
});
