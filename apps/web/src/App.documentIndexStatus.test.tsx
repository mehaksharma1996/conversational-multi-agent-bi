import { render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import App from "./App";
import {
  getAnalysis,
  getConversation,
  getDataset,
  getDocumentCollection,
  getWorkspaceOverview,
  listMessages,
  listWorkspaces,
  type DocumentCollection,
} from "./api/client";
import {
  analysisFixture,
  conversationFixture,
  documentCollectionFixture,
  readyDatasetFixture,
  workspaceFixture,
} from "./test/fixtures";

vi.mock("./components/PlotlyChart", () => ({ default: () => <div data-testid="plotly-chart" /> }));
vi.mock("./api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./api/client")>();
  return {
    ...actual,
    createWorkspace: vi.fn(),
    listWorkspaces: vi.fn(),
    getWorkspaceOverview: vi.fn(),
    getDataset: vi.fn(),
    getAnalysis: vi.fn(),
    getDocumentCollection: vi.fn(),
    getConversation: vi.fn(),
    listMessages: vi.fn(),
  };
});

const accepted = { ...workspaceFixture, consent_accepted: true };

function restoreWith(status: string) {
  vi.mocked(getDocumentCollection).mockResolvedValue({
    ...documentCollectionFixture,
    // A value the client does not know yet arrives exactly like this from a newer server.
    status: status as DocumentCollection["status"],
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  window.sessionStorage.clear();
  window.history.replaceState(null, "", "#overview");
  vi.mocked(listWorkspaces).mockResolvedValue([accepted]);
  vi.mocked(getWorkspaceOverview).mockResolvedValue({
    workspace: accepted,
    dataset_id: readyDatasetFixture.id,
    analysis_id: analysisFixture.id,
    document_collection_id: documentCollectionFixture.id,
    conversation_id: conversationFixture.id,
  });
  vi.mocked(getDataset).mockResolvedValue(readyDatasetFixture);
  vi.mocked(getAnalysis).mockResolvedValue({ ...analysisFixture, dataset_id: readyDatasetFixture.id });
  vi.mocked(getConversation).mockResolvedValue(conversationFixture);
  vi.mocked(listMessages).mockResolvedValue([]);
});

afterEach(() => {
  window.history.replaceState(null, "", "#overview");
});

async function documentsCard() {
  return screen.findByRole("button", { name: /^Documents/ });
}

function shellDocumentsLabel() {
  const term = screen.getByText("Documents", { selector: "dt" });
  return term.nextElementSibling as HTMLElement;
}

describe("document collection status (SEC-2 S4)", () => {
  it("a ready collection is shown as indexed", async () => {
    restoreWith("ready");
    render(<App />);

    expect(await documentsCard()).toHaveTextContent("Indexed");
    expect(shellDocumentsLabel()).toHaveTextContent("1 indexed");
  });

  it.each([
    ["requires_reupload", "Upload again"],
    ["unavailable", "Unavailable"],
    ["reindexing", "Unavailable"],
  ])("a %s collection is never shown as indexed", async (status, label) => {
    restoreWith(status);
    render(<App />);

    const card = await documentsCard();
    expect(within(card).getByText(label, { selector: "strong" })).toBeInTheDocument();
    expect(card).not.toHaveTextContent("Indexed");
    expect(card).not.toHaveTextContent("✓");
    expect(shellDocumentsLabel()).toHaveTextContent(label);
    expect(shellDocumentsLabel()).not.toHaveTextContent("indexed");
  });
});
