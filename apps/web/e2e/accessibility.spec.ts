import AxeBuilder from "@axe-core/playwright";
import type { Page } from "@playwright/test";

import {
  analysisFixture,
  consentMissingFixture,
  conversationFixture,
  documentCollectionFixture,
  fulfillConsent,
  fulfillWorkspaces,
  messageFixture,
  readyDatasetFixture,
  reviewDatasetFixture,
  uploadFixture,
  workspaceFixture,
} from "./fixtures";
import { expect, test } from "./test";

async function expectNoAxeViolations(page: Page, excludePlotly = false) {
  let builder = new AxeBuilder({ page });
  if (excludePlotly) builder = builder.exclude(".js-plotly-plot");
  const result = await builder.analyze();
  expect(result.violations).toEqual([]);
}

test("a viewer reads the consent notice with no controls and no violations", async ({ page }) => {
  await routeWorkspace(page);
  await page.route("**/api/v1/workspaces/*/consent", (route) =>
    route.fulfill({ status: 200, json: { ...consentMissingFixture, can_manage: false } }),
  );
  await page.goto("/#ask");

  const panel = page.getByRole("region", { name: "Workspace data-sharing consent" });
  await expect(panel.getByText("A workspace administrator accepts or withdraws consent.")).toBeVisible();
  await expect(panel.getByRole("heading", { name: "External recipients" })).toBeVisible();
  await expect(panel.getByRole("button")).toHaveCount(0);
  await expect(page.getByLabel("Business question")).toBeDisabled();
  await expect(page.getByText("A workspace administrator must accept the data-sharing notice")).toBeVisible();
  await expectNoAxeViolations(page);
});

async function routeWorkspace(page: Page, workspace = workspaceFixture) {
  await page.route("**/api/v1/workspaces", (route) => fulfillWorkspaces(route, workspace));
}

async function routeTabularJourney(page: Page, includeChart = false) {
  await page.route("**/api/v1/**", async (route) => {
    if (await fulfillConsent(route)) return;
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === "/api/v1/auth/config") {
      await route.fallback();
      return;
    }
    if (request.method() === "GET" && path === "/api/v1/workspaces") {
      await route.fulfill({ status: 200, json: { items: [] } });
    } else if (request.method() === "GET" && path === "/api/v1/tabular-capabilities") {
      await route.fulfill({
        status: 200,
        json: {
          supported_extensions: [".csv", ".xls", ".xlsx"],
          max_upload_bytes: 50 * 1024 * 1024,
          max_rows: 1_000_000,
        },
      });
    } else if (request.method() === "POST" && path === "/api/v1/workspaces") {
      await route.fulfill({ status: 201, json: workspaceFixture });
    } else if (request.method() === "POST" && path.endsWith("/tabular-uploads")) {
      await route.fulfill({ status: 201, json: uploadFixture });
    } else if (request.method() === "GET" && path.endsWith("/sheets")) {
      await route.fulfill({ status: 200, json: { upload_id: uploadFixture.id, sheets: [] } });
    } else if (request.method() === "POST" && path.endsWith("/dataset")) {
      await route.fulfill({ status: 201, json: reviewDatasetFixture });
    } else if (request.method() === "PUT" && path.endsWith("/schema-mapping")) {
      await route.fulfill({ status: 200, json: readyDatasetFixture });
    } else if (request.method() === "POST" && path.endsWith("/analyses")) {
      const chart = {
        title: "Amount trend",
        chart_type: "line",
        description: "Transaction amount over time.",
        figure: {
          data: [{ x: ["2026-01-01"], y: [1025], type: "scatter", mode: "lines" }],
          layout: { title: "Amount trend" },
        },
        alternative: {
          summary: "1 period from 2026-01-01 to 2026-01-01; the total amount is 1,025.",
          columns: ["Period", "Total amount"],
          rows: [["2026-01-01", 1025]],
          total_rows: 1,
          truncated: false,
        },
      };
      await route.fulfill({
        status: 201,
        json: { ...analysisFixture, charts: includeChart ? [chart] : [] },
      });
    } else {
      await route.abort("failed");
    }
  });
}

async function reachSchemaReview(page: Page) {
  await page.goto("/");
  await page.getByRole("link", { name: /Data/ }).click();
  await page.getByLabel("CSV or Excel file").setInputFiles({
    name: "transactions.csv",
    mimeType: "text/csv",
    buffer: Buffer.from("amount,merchant\n25,North\n100,South\n900,North"),
  });
  await page.getByRole("button", { name: "Upload and profile" }).click();
  await expect(page.getByRole("heading", { name: "Confirm the canonical schema" })).toBeVisible();
}

test("axe baseline: workspace ready", async ({ page }) => {
  await routeWorkspace(page);
  await page.goto("/");
  await expect(page.getByText("Local workspace ready")).toBeVisible();
  await expectNoAxeViolations(page);
});

test("workbench navigation is deep-linkable, announces selection, and manages focus", async ({ page }) => {
  await routeWorkspace(page);
  await page.goto("/#documents");

  const documents = page.getByRole("link", { name: /Documents/ });
  await expect(documents).toHaveAttribute("aria-current", "page");
  await expect(page.getByRole("heading", { level: 1 })).toContainText("Ground answers");

  await page.getByRole("link", { name: /Data/ }).click();
  await expect(page).toHaveURL(/#data$/);
  await expect(page.getByRole("link", { name: /Data/ })).toHaveAttribute("aria-current", "page");
  await expect(page.locator("[data-section-heading]")).toBeFocused();

  await page.getByRole("button", { name: "Collapse navigation" }).click();
  await expect(page.getByRole("button", { name: "Expand navigation" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Analysis", exact: true })).toBeVisible();
  await expectNoAxeViolations(page);
});

test("phone navigation opens as a labelled drawer and closes after selection", async ({ page }) => {
  await routeWorkspace(page);
  await page.setViewportSize({ width: 375, height: 812 });
  await page.goto("/");

  // While the modal drawer is open the toggle is inert and named for closing, so locate it directly.
  const toggle = page.locator(".mobile-nav-toggle");
  await expect(toggle).toHaveAccessibleName("Open navigation");
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
  await toggle.click();
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
  await expect(page.getByRole("dialog", { name: "Workbench navigation" })).toHaveCSS(
    "transform",
    "matrix(1, 0, 0, 1, 0, 0)",
  );
  await page.getByRole("link", { name: /Ask/ }).click();
  await expect(page).toHaveURL(/#ask$/);
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
  await expect(page.getByRole("heading", { level: 1 })).toContainText("Ask across");
  await expectNoAxeViolations(page);
});

test("axe baseline: schema review", async ({ page }) => {
  await routeTabularJourney(page);
  await reachSchemaReview(page);
  await expectNoAxeViolations(page);
});

test("axe baseline: dashboard with charts", async ({ page }) => {
  await routeTabularJourney(page, true);
  await reachSchemaReview(page);
  await page.getByRole("button", { name: "Confirm schema" }).click();
  await page.getByRole("button", { name: "Open analysis" }).click();
  await page.getByRole("button", { name: "Run deterministic analysis" }).click();
  await expect(page.getByRole("heading", { name: "Amount trend" })).toBeVisible();
  await expectNoAxeViolations(page, true);

  // UI-4 (#152): the chart is a named figure, and its numbers are reachable by keyboard.
  const figure = page.getByRole("figure", { name: "Amount trend" });
  await expect(figure).toHaveAccessibleDescription(/the total amount is 1,025/);
  await figure.getByText("Show the data as a table").focus();
  await page.keyboard.press("Enter");
  const table = figure.getByRole("table", { name: "Amount trend" });
  await expect(table).toBeVisible();
  await expect(table.getByRole("cell", { name: "1,025" })).toBeVisible();
  await expectNoAxeViolations(page, true);

  await page.setViewportSize({ width: 375, height: 812 });
  await expect(table).toBeVisible();
  // Plotly redraws on the resize event, so wait for it rather than measuring mid-redraw.
  await expect
    .poll(() => page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth"))
    .toBeLessThanOrEqual(0);
});

test("axe baseline: chat answer and provenance warning", async ({ page }) => {
  const warningMessage = {
    ...messageFixture,
    provenance: {
      ...messageFixture.provenance,
      grounding_status: "warnings",
      invalid_citation_count: 1,
    },
  };
  await page.route("**/api/v1/**", async (route) => {
    if (await fulfillConsent(route)) return;
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === "/api/v1/auth/config") {
      await route.fallback();
      return;
    }
    if (request.method() === "GET" && path === "/api/v1/workspaces") {
      await route.fulfill({ status: 200, json: { items: [] } });
    } else if (request.method() === "POST" && path === "/api/v1/workspaces") {
      await route.fulfill({ status: 201, json: { ...workspaceFixture, consent_accepted: true } });
    } else if (request.method() === "POST" && path.endsWith("/document-collections")) {
      await route.fulfill({ status: 201, json: documentCollectionFixture });
    } else if (request.method() === "POST" && path.endsWith("/conversations")) {
      await route.fulfill({ status: 201, json: conversationFixture });
    } else if (request.method() === "POST" && path.endsWith("/messages")) {
      await route.fulfill({ status: 201, json: warningMessage });
    } else {
      await route.abort("failed");
    }
  });
  await page.goto("/");
  await page.getByRole("link", { name: /Documents/ }).click();
  await page.getByLabel("PDF documents").setInputFiles({
    name: "policy.pdf",
    mimeType: "application/pdf",
    buffer: Buffer.from("%PDF policy"),
  });
  await page.getByRole("button", { name: "Upload and index PDFs" }).click();
  await page.getByRole("link", { name: /Ask/ }).click();
  await page.getByLabel("Business question").fill(messageFixture.question);
  await page.getByRole("button", { name: "Ask workbench" }).click();
  await expect(page.getByText("Grounding warning:", { exact: false })).toBeVisible();
  await expectNoAxeViolations(page);
});

test("axe baseline: pending SQL approval controls", async ({ page }) => {
  const pendingMessage = {
    ...messageFixture,
    status: "pending_approval",
    answer: "",
    route: "hybrid",
    sql: 'SELECT "merchant", "amount" FROM "uploaded_data"',
    rows: null,
    provenance: { ...messageFixture.provenance, criteria_provenance: "traced" },
  };
  await page.route("**/api/v1/**", async (route) => {
    if (await fulfillConsent(route)) return;
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === "/api/v1/auth/config") {
      await route.fallback();
      return;
    }
    if (request.method() === "GET" && path === "/api/v1/workspaces") {
      await route.fulfill({ status: 200, json: { items: [] } });
    } else if (request.method() === "POST" && path === "/api/v1/workspaces") {
      await route.fulfill({ status: 201, json: { ...workspaceFixture, consent_accepted: true } });
    } else if (request.method() === "POST" && path.endsWith("/document-collections")) {
      await route.fulfill({ status: 201, json: documentCollectionFixture });
    } else if (request.method() === "POST" && path.endsWith("/conversations")) {
      await route.fulfill({ status: 201, json: conversationFixture });
    } else if (request.method() === "POST" && path.endsWith("/messages")) {
      await route.fulfill({ status: 201, json: pendingMessage });
    } else {
      await route.abort("failed");
    }
  });
  await page.goto("/");
  await page.getByRole("link", { name: /Documents/ }).click();
  await page.getByLabel("PDF documents").setInputFiles({
    name: "policy.pdf",
    mimeType: "application/pdf",
    buffer: Buffer.from("%PDF policy"),
  });
  await page.getByRole("button", { name: "Upload and index PDFs" }).click();
  await page.getByRole("link", { name: /Ask/ }).click();
  await page.getByLabel("Business question").fill(messageFixture.question);
  await page.getByRole("button", { name: "Ask workbench" }).click();

  await expect(page.getByRole("button", { name: "Approve SQL" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Reject SQL" })).toBeVisible();
  await expectNoAxeViolations(page);
});

test("axe baseline: error banner", async ({ page }) => {
  await page.route("**/api/v1/workspaces", (route) =>
    route.fulfill({
      status: 503,
      json: {
        error: {
          code: "service_not_ready",
          message: "The API is not ready to accept work.",
          request_id: "req-accessibility",
          details: [],
        },
      },
    }),
  );
  await page.goto("/");
  await expect(page.getByRole("alert")).toBeVisible();
  await expectNoAxeViolations(page);
});

test("a section whose code cannot load is stated in place; the workbench keeps working (UI-7)", async ({ page }) => {
  await routeWorkspace(page);
  let finishRequest!: () => void;
  const pendingRequest = new Promise<void>((resolve) => { finishRequest = resolve; });
  await page.route("**/assets/DocumentUpload-*.js", async (route) => {
    await pendingRequest;
    await route.abort("failed");
  }, { times: 1 });
  try {
    await page.goto("/#documents", { waitUntil: "domcontentloaded" });
    await expect(page.getByRole("status").filter({ hasText: "Loading the document stage" })).toBeVisible();
  } finally {
    finishRequest();
  }

  const alert = page.getByRole("alert");
  await expect(alert).toContainText("The document stage could not be loaded.");
  await expect(alert.getByRole("button", { name: "Reload page" })).toBeEnabled();
  await expectNoAxeViolations(page);

  // The shell and the other sections are unaffected.
  await page.getByRole("link", { name: /Data/ }).click();
  await expect(page.getByLabel("CSV or Excel file")).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(0);

  await page.getByRole("link", { name: /Documents/ }).click();
  const reload = alert.getByRole("button", { name: "Reload page" });
  await reload.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByLabel("PDF documents")).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(0);
  await expectNoAxeViolations(page);
});

test("a chart drawing that cannot load leaves its summary and data table (UI-7)", async ({ page }) => {
  await routeTabularJourney(page, true);
  await page.route("**/assets/PlotlyChart-*.js", (route) => route.abort("failed"));
  await reachSchemaReview(page);
  await page.getByRole("button", { name: "Confirm schema" }).click();
  await page.getByRole("button", { name: "Open analysis" }).click();
  await page.getByRole("button", { name: "Run deterministic analysis" }).click();

  const figure = page.getByRole("figure", { name: "Amount trend" });
  await expect(figure.getByRole("status")).toHaveText(
    "The chart drawing could not be loaded. The summary and table give its values.",
  );
  await expect(figure).toHaveAccessibleDescription(/the total amount is 1,025/);
  await figure.getByText("Show the data as a table").focus();
  await page.keyboard.press("Enter");
  const table = figure.getByRole("table", { name: "Amount trend" });
  await expect(table.getByRole("cell", { name: "1,025" })).toBeVisible();
  await page.keyboard.press("Tab");
  await expect(figure.getByRole("region", { name: "Amount trend data" })).toBeFocused();
  await expect(page.getByRole("heading", { name: "Analysis dashboard" })).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(0);
  await page.setViewportSize({ width: 320, height: 812 });
  await expect(table).toBeVisible();
  await expect
    .poll(() => page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth"))
    .toBeLessThanOrEqual(0);
  await expectNoAxeViolations(page);
});

test("keyboard-only journey reaches content in order with visible focus and no trap", async ({ page }) => {
  await routeWorkspace(page);
  await page.goto("/");
  await expect(page.getByText("Local workspace ready")).toBeVisible();

  await page.keyboard.press("Tab");
  const skipLink = page.getByRole("link", { name: "Skip to main content" });
  await expect(skipLink).toBeFocused();
  await expect(skipLink).toBeVisible();
  await page.keyboard.press("Enter");
  await expect(page.locator("#main-content")).toBeFocused();

  // The overview presents the active workspace before the optional guided demo.
  await page.keyboard.press("Tab");
  const dataSummary = page.getByRole("button", { name: /Dataset\s+Not added/ });
  await expect(dataSummary).toBeFocused();
  await expect(dataSummary).toHaveCSS("outline-width", "3px");
  const demoButton = page.getByRole("button", { name: "Load demo data and policy" });
  // The remaining workspace summaries precede the guided-demo control in DOM order.
  for (let step = 0; step < 4; step += 1) {
    await page.keyboard.press("Tab");
  }
  await expect(demoButton).toBeFocused();
  await expect(demoButton).toHaveCSS("outline-width", "3px");

  const focused: string[] = [];
  for (let index = 0; index < 12; index += 1) {
    await page.keyboard.press("Tab");
    const active = page.locator(":focus");
    focused.push((await active.count()) > 0 ? await active.ariaSnapshot() : "document");
  }
  expect(new Set(focused).size).toBeGreaterThan(2);
  expect(focused.some((snapshot) => snapshot.includes("button"))).toBe(true);
});

test("documents stage: sources, removal confirmation, and phone width pass axe (UI-5)", async ({ page }) => {
  const deletes: string[] = [];
  await page.route("**/api/v1/**", async (route) => {
    if (await fulfillConsent(route)) return;
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === "/api/v1/auth/config") {
      await route.fallback();
      return;
    }
    if (request.method() === "GET" && path === "/api/v1/workspaces") {
      await route.fulfill({ status: 200, json: { items: [] } });
    } else if (request.method() === "POST" && path === "/api/v1/workspaces") {
      await route.fulfill({ status: 201, json: { ...workspaceFixture, consent_accepted: true } });
    } else if (request.method() === "POST" && path.endsWith("/document-collections")) {
      await route.fulfill({ status: 201, json: documentCollectionFixture });
    } else if (request.method() === "DELETE" && path.startsWith("/api/v1/document-collections/")) {
      deletes.push(path);
      await route.fulfill({ status: 204, body: "" });
    } else {
      await route.abort("failed");
    }
  });
  await page.goto("/");
  await page.getByRole("link", { name: /Documents/ }).click();
  await page.getByLabel("PDF documents").setInputFiles({
    name: "policy.pdf",
    mimeType: "application/pdf",
    buffer: Buffer.from("%PDF policy"),
  });
  await page.getByRole("button", { name: "Upload and index PDFs" }).click();

  const sources = page.getByRole("region", { name: "Indexed documents" });
  await expect(sources.getByRole("listitem")).toHaveText("policy.pdf");
  await expectNoAxeViolations(page);

  await sources.getByRole("button", { name: "Remove indexed documents" }).click();
  const dialog = page.getByRole("dialog", { name: "Remove the indexed documents?" });
  await expect(dialog).toContainText("cannot be undone");
  await expectNoAxeViolations(page);
  await dialog.getByRole("button", { name: "Remove documents" }).click();

  await expect(sources).toContainText("No documents are indexed");
  expect(deletes).toEqual([`/api/v1/document-collections/${documentCollectionFixture.id}`]);
  await expect(page.getByRole("heading", { name: "Index PDF guidance" })).toBeFocused();

  await page.setViewportSize({ width: 375, height: 812 });
  await expect
    .poll(() => page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth"))
    .toBeLessThanOrEqual(0);
  await expectNoAxeViolations(page);
});
