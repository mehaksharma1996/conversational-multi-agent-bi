import { render, screen } from "@testing-library/react";
import { lazy, Suspense } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { LoadBoundary, LoadFailure } from "./LoadBoundary";

describe("LoadBoundary", () => {
  afterEach(() => vi.restoreAllMocks());

  it("states a chunk that failed to load in place and leaves its siblings rendered", async () => {
    // React reports the caught error to the console; the assertion is about what the user sees.
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    const Missing = lazy(() => Promise.reject(new TypeError("Failed to fetch dynamically imported module")));

    render(
      <main>
        <h1>Workbench</h1>
        <LoadBoundary fallback={<LoadFailure what="The upload controls" />}>
          <Suspense fallback={<p role="status">Loading upload controls…</p>}>
            <Missing />
          </Suspense>
        </LoadBoundary>
      </main>,
    );

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("The upload controls could not be loaded.");
    expect(alert).toHaveTextContent("unsent work, such as a typed question or selected files, is not kept");
    expect(screen.getByRole("button", { name: "Reload page" })).toBeEnabled();
    expect(screen.getByRole("heading", { name: "Workbench" })).toBeVisible();
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("renders its children unchanged when nothing fails", () => {
    render(
      <LoadBoundary fallback={<LoadFailure what="Schema review" />}>
        <p>Loaded</p>
      </LoadBoundary>,
    );
    expect(screen.getByText("Loaded")).toBeVisible();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
