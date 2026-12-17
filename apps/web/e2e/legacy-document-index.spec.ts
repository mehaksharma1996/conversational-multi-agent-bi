import AxeBuilder from "@axe-core/playwright";
import type { Page } from "@playwright/test";

import { documentCollectionFixture, fulfillConsent, workspaceFixture } from "./fixtures";
import { expect, test } from "./test";

// Mocked API (no backend): a restored workspace whose documents were indexed by the retired
// search backend (SEC-2 S4). The page must show the contract's exact re-upload message, keep the
// workspace, and replace the notice with the new collection once the PDFs are uploaded again.

const LEGACY_MESSAGE =
  "These documents were indexed by a retired search backend. Upload the PDFs again to search them.";

const legacyCollection = {
  ...documentCollectionFixture,
  id: "documents-legacy",
  status: "requires_reupload",
  filenames: ["policy.pdf"],
};

async function routeLegacyWorkspace(page: Page, uploads: string[]) {
  const workspace = { ...workspaceFixture, consent_accepted: true };
  await page.route("**/api/v1/**", async (route) => {
    if (await fulfillConsent(route)) return;
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const method = request.method();
    if (path === "/api/v1/auth/config") {
      await route.fallback();
    } else if (method === "GET" && path === "/api/v1/workspaces") {
      await route.fulfill({ status: 200, json: { items: [workspace] } });
    } else if (method === "GET" && path.endsWith("/overview")) {
      await route.fulfill({
        status: 200,
        json: {
          workspace,
          dataset_id: null,
          analysis_id: null,
          document_collection_id: legacyCollection.id,
          conversation_id: null,
        },
      });
    } else if (method === "GET" && path === `/api/v1/document-collections/${legacyCollection.id}`) {
      await route.fulfill({ status: 200, json: legacyCollection });
    } else if (method === "POST" && path.endsWith("/document-collections")) {
      uploads.push(path);
      await route.fulfill({ status: 201, json: documentCollectionFixture });
    } else {
      await route.abort("failed");
    }
  });
}

test("a restored legacy document collection asks for a re-upload, then shows the new index", async ({
  page,
}) => {
  const uploads: string[] = [];
  await routeLegacyWorkspace(page, uploads);
  await page.goto("/");
  await page.getByRole("link", { name: /Documents/ }).click();

  await expect(page.getByText(LEGACY_MESSAGE, { exact: true })).toBeVisible();
  await expect(page.getByRole("list", { name: "Documents to upload again" })).toHaveText("policy.pdf");
  await expect(page.getByRole("region", { name: "Indexed documents" })).not.toContainText("Indexed 1 document");
  await expect.poll(async () => (await new AxeBuilder({ page }).analyze()).violations).toEqual([]);

  await page.getByLabel("PDF documents").setInputFiles({
    name: "policy.pdf",
    mimeType: "application/pdf",
    buffer: Buffer.from("%PDF policy"),
  });
  await page.getByRole("button", { name: "Upload and index PDFs" }).click();
  // The existing replacement confirmation applies: the legacy collection is kept if indexing fails.
  const dialog = page.getByRole("dialog", { name: "Replace the indexed documents?" });
  await expect(dialog).toContainText("If indexing fails, the current documents are kept.");
  await dialog.getByRole("button", { name: "Index and replace" }).click();

  const sources = page.getByRole("region", { name: "Indexed documents" });
  await expect(sources).toContainText("Indexed 1 document(s)");
  await expect(page.getByRole("list", { name: "Documents to upload again" })).toHaveCount(0);
  await expect(page.getByText(LEGACY_MESSAGE)).toHaveCount(0);
  expect(uploads).toEqual([`/api/v1/workspaces/${workspaceFixture.id}/document-collections`]);
});
