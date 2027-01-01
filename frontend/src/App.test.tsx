import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { App } from "./App";
import { lazyNamed, RouteBoundary } from "./components/RouteBoundary";
import { EMPTY_DASHBOARD, fakeApi, sessionAs } from "./test/helpers";

function renderApp(path = "/") {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[path]}>
        <App />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const LOGGED_OUT = {
  "GET /v1/auth/me": { status: 401, body: { code: "not_authenticated", message: "Log in." } },
  "POST /v1/auth/refresh": { status: 401, body: { code: "invalid_session", message: "Ended." } },
};
describe("App", () => {
  it("sends a logged-out visitor to the login page", async () => {
    fakeApi(LOGGED_OUT);

    renderApp("/endpoints");

    expect(await screen.findByRole("heading", { name: "Log in" })).toBeInTheDocument();
  });

  it("shows the dashboard straight after logging in", async () => {
    const user = userEvent.setup();
    const calls = fakeApi({
      ...LOGGED_OUT,
      ...EMPTY_DASHBOARD,
      "POST /v1/auth/login": { body: sessionAs("owner") },
    });
    renderApp("/login");

    await user.type(await screen.findByLabelText("Email"), "dev@example.com");
    await user.type(screen.getByLabelText("Password"), "a long enough passphrase");
    await user.click(screen.getByRole("button", { name: "Log in" }));

    expect(await screen.findByRole("heading", { name: "Overview" })).toBeInTheDocument();
    expect(screen.getByText("dev@example.com")).toBeInTheDocument();
    const login = calls.find((call) => call.path === "/v1/auth/login");
    expect(login?.body).toEqual({ email: "dev@example.com", password: "a long enough passphrase" });
  });

  it("shows the dashboard straight after signing up", async () => {
    const user = userEvent.setup();
    fakeApi({
      ...LOGGED_OUT,
      ...EMPTY_DASHBOARD,
      "POST /v1/auth/register": { status: 201, body: sessionAs("owner") },
    });
    renderApp("/register");

    await user.type(await screen.findByLabelText("Organisation name"), "Acme");
    await user.type(screen.getByLabelText("Email"), "dev@example.com");
    await user.type(screen.getByLabelText("Password"), "a long enough passphrase");
    await user.click(screen.getByRole("button", { name: "Create account" }));

    expect(await screen.findByRole("heading", { name: "Overview" })).toBeInTheDocument();
  });

  it("shows a wrong-password error on the form and stays on the login page", async () => {
    const user = userEvent.setup();
    fakeApi({
      ...LOGGED_OUT,
      "POST /v1/auth/login": {
        status: 401,
        body: { code: "invalid_credentials", message: "The email or password is incorrect." },
      },
    });
    renderApp("/login");

    await user.type(await screen.findByLabelText("Email"), "dev@example.com");
    await user.type(screen.getByLabelText("Password"), "wrong");
    await user.click(screen.getByRole("button", { name: "Log in" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("The email or password is incorrect.");
    expect(screen.getByRole("heading", { name: "Log in" })).toBeInTheDocument();
  });

  it("shows field errors from the server when sign-up is invalid", async () => {
    const user = userEvent.setup();
    fakeApi({
      ...LOGGED_OUT,
      "POST /v1/auth/register": {
        status: 422,
        body: {
          code: "validation_error",
          message: "The request is not valid.",
          details: [
            {
              loc: ["body", "password"],
              msg: "String should have at least 10 characters",
              type: "string_too_short",
            },
          ],
        },
      },
    });
    renderApp("/register");

    await user.type(await screen.findByLabelText("Organisation name"), "Acme");
    await user.type(screen.getByLabelText("Email"), "dev@example.com");
    await user.type(screen.getByLabelText("Password"), "long enough for the browser");
    await user.click(screen.getByRole("button", { name: "Create account" }));

    // The server's developer wording is translated for the person reading it.
    await waitFor(() =>
      expect(screen.getByLabelText("Password")).toHaveAccessibleDescription(
        "Use at least 10 characters.",
      ),
    );
  });

  it("returns to the login page after logging out", async () => {
    const user = userEvent.setup();
    const calls = fakeApi({
      ...EMPTY_DASHBOARD,
      "GET /v1/auth/me": { body: sessionAs("owner") },
      "POST /v1/auth/logout": { status: 204 },
    });
    renderApp("/endpoints");

    await user.click(await screen.findByRole("button", { name: "Log out" }));

    expect(await screen.findByRole("heading", { name: "Log in" })).toBeInTheDocument();
    expect(calls.some((call) => call.path === "/v1/auth/logout")).toBe(true);
  });

  it("shows only the organisations the user belongs to in the switcher", async () => {
    const session = sessionAs("owner");
    session.organizations.push({ id: "org-2", name: "Second Org", role: "viewer" });
    const user = userEvent.setup();
    const calls = fakeApi({ ...EMPTY_DASHBOARD, "GET /v1/auth/me": { body: session } });
    renderApp("/endpoints");

    const switcher = await screen.findByLabelText("Organisation");
    await user.selectOptions(switcher, "Second Org");

    // Data is reloaded for the new organisation, and its role applies at once.
    await waitFor(() =>
      expect(calls.filter((c) => c.path === "/v1/endpoints").at(-1)?.headers["X-Org-ID"]).toBe(
        "org-2",
      ),
    );
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Add endpoint" })).not.toBeInTheDocument(),
    );
  });

  it("shows loading state while lazy route resolves and recovers from chunk-load errors", async () => {
    const user = userEvent.setup();
    let resolvePending!: (mod: { DemoPage: () => string }) => void;
    const PendingLazy = lazyNamed(
      () =>
        new Promise<{ DemoPage: () => string }>((resolve) => {
          resolvePending = resolve;
        }),
      "DemoPage",
    );

    let failAttempt = 0;
    const FlakyLazy = lazyNamed(() => {
      failAttempt += 1;
      if (failAttempt === 1) {
        return Promise.reject(new TypeError("Failed to fetch dynamically imported module"));
      }
      return Promise.resolve({ RecoveredPage: () => "Recovered route body" });
    }, "RecoveredPage");

    const onReload = vi.fn();
    function NavControls() {
      const navigate = useNavigate();
      return (
        <div>
          <button type="button" onClick={() => navigate("/flaky")}>
            Go flaky
          </button>
          <button type="button" onClick={() => navigate("/ok")}>
            Go ok
          </button>
        </div>
      );
    }

    render(
      <MemoryRouter initialEntries={["/slow"]}>
        <NavControls />
        <RouteBoundary onReload={onReload}>
          <Routes>
            <Route path="/slow" element={<PendingLazy />} />
            <Route path="/flaky" element={<FlakyLazy />} />
            <Route path="/ok" element={<div>Working route</div>} />
          </Routes>
        </RouteBoundary>
      </MemoryRouter>,
    );

    // Loading state appears while dynamic import is in flight.
    expect(screen.getByRole("status")).toBeInTheDocument();
    resolvePending({ DemoPage: () => "Loaded lazily" });
    expect(await screen.findByText("Loaded lazily")).toBeInTheDocument();

    // Navigating to a failing chunk renders chunk error recovery controls.
    await user.click(screen.getByRole("button", { name: "Go flaky" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Page failed to load");

    await user.click(screen.getByRole("button", { name: "Reload page" }));
    expect(onReload).toHaveBeenCalledTimes(1);

    // Clicking Try again re-invokes the dynamic importer and renders once resolved.
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("Recovered route body")).toBeInTheDocument();

    // Navigating away after an error also resets cleanly.
    await user.click(screen.getByRole("button", { name: "Go ok" }));
    expect(await screen.findByText("Working route")).toBeInTheDocument();
  });
});
