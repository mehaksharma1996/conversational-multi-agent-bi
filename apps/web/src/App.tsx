import { lazy, Suspense, useCallback, useEffect, useRef, useState } from "react";

import {
  ApiClientError,
  acceptConsent,
  withdrawConsent,
  askQuestion,
  confirmSchema,
  createConversation,
  createDataset,
  createReport,
  createResultExport,
  createWorkspace,
  decideSqlApproval,
  deleteWorkspace,
  downloadReport,
  downloadResultExport,
  downloadWorkspaceExport,
  getDataset,
  getDocumentCollection,
  getTabularCapabilities,
  getWorkspaceOverview,
  listMessages,
  listWorkbookSheets,
  runAnalysis,
  uploadTabular,
  uploadDocuments,
  deleteDocumentCollection,
  type Analysis,
  type Conversation,
  type Dataset,
  type DocumentCollection,
  type Message,
  type SchemaMappingUpdate,
  type TabularCapabilities,
  type Workspace,
  type Consent,
  type ConsentNotice,
} from "./api/client";
import { ConfirmDialog, type ConfirmationRequest } from "./components/ConfirmDialog";
import { ConsentPanel } from "./components/ConsentPanel";
import { ConversationPanel } from "./components/ConversationPanel";
import { DemoGuide } from "./components/DemoGuide";
import { LoadBoundary, LoadFailure } from "./components/LoadBoundary";
import { OperationAnnouncer, type Announcement } from "./components/OperationAnnouncer";
import { ProductOverview } from "./components/ProductOverview";
import { StatusBanner } from "./components/StatusBanner";
import { WorkbenchShell } from "./components/WorkbenchShell";
import { WorkspaceOverview } from "./components/WorkspaceOverview";
import { conversationLabel, countConversation } from "./components/conversationStatus";
import {
  findStoredAnswer,
  outcomeAnnouncement,
  type AskResult,
  type LocalEntry,
  type UnconfirmedQuestion,
} from "./conversation/thread";
import { sectionForHash, type WorkbenchSection } from "./components/workbenchNavigation";
import {
  DEMO_DATA_FILE,
  DEMO_DATA_FILENAME,
  DEMO_POLICY_FILE,
  DEMO_POLICY_FILENAME,
  fetchDemoFile,
} from "./demo/retailDemo";
import { announcementFor } from "./operations/announcements";
import { activeOperation } from "./operations/model";
import {
  discardStale,
  useOperations,
  type OperationEvent,
  type OperationHandle,
} from "./operations/useOperations";
import { consentGateReason, investigationGate, questionGate, useConsent } from "./workspace/useConsent";
import { INVESTIGATION_STATUS_LABEL } from "./investigations/model";
import { useInvestigation } from "./investigations/useInvestigation";
import { useWorkflowDrafts } from "./workspace/drafts";
import { captureFocusIntent, focusOnNextFrame, type FocusIntent } from "./workspace/focus";
import { usePendingFocus } from "./workspace/usePendingFocus";
import {
  assessMarker,
  describeAssessment,
  readOperationMarker,
  recordOperationEvent,
  writeOperationMarker,
  type MarkerAssessment,
} from "./workspace/operationMarker";
import {
  recoverWorkspace,
  writeWorkspaceHint,
  type RecoveredWorkspace,
} from "./workspace/recovery";

type Recovery =
  | { kind: "restored"; createdAt: string; hasData: boolean; messageCount: number }
  | { kind: "expired" }
  | null;

/** A failed replacement whose outcome the server has not yet confirmed. */
type Unconfirmed = { kind: "dataset" | "documents" } | null;

type DataRequest = {
  controller: AbortController;
  operation: OperationHandle;
};

function plural(count: number, one: string, many = `${one}s`): string {
  return `${count} ${count === 1 ? one : many}`;
}

function normalizeError(error: unknown): ApiClientError {
  if (error instanceof ApiClientError) return error;
  return new ApiClientError("Something unexpected happened. Try again.");
}

// Investigation controls render only beside an INV-9 proposal (routing is off by default), so they
// load on demand instead of growing the entry chunk.
const InvestigationPanel = lazy(() =>
  import("./components/InvestigationPanel").then((module) => ({ default: module.InvestigationPanel })),
);

const SchemaReview = lazy(() =>
  import("./components/SchemaReview").then((module) => ({ default: module.SchemaReview })),
);

// The analysis dashboard (UI-4, #152) loads when results exist, keeping it out of the entry chunk.
const AnalysisDashboard = lazy(() =>
  import("./components/AnalysisDashboard").then((module) => ({ default: module.AnalysisDashboard })),
);

// The document stage (UI-5, #153) loads on demand, keeping it out of the entry chunk.
const DocumentUpload = lazy(() =>
  import("./components/DocumentUpload").then((module) => ({ default: module.DocumentUpload })),
);

const UploadStep = lazy(() =>
  import("./components/UploadStep").then((module) => ({ default: module.UploadStep })),
);

function latestInvestigationProposal(messages: Message[]): Message | null {
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    const message = messages[index];
    if (message?.proposal) return message;
  }
  return null;
}

export default function App() {
  const workspaceKey = useRef(crypto.randomUUID());
  const workspaceStarted = useRef(false);
  const [workspace, setWorkspace] = useState<Workspace | null>(null);
  const [uploadId, setUploadId] = useState<string | null>(null);
  const [sheets, setSheets] = useState<string[]>([]);
  const [dataset, setDataset] = useState<Dataset | null>(null);
  const [analysis, setAnalysis] = useState<Analysis | null>(null);
  const [analysisFocus, setAnalysisFocus] = useState<FocusIntent | null>(null);
  const clearAnalysisFocus = useCallback(() => setAnalysisFocus(null), []);
  const [documents, setDocuments] = useState<DocumentCollection | null>(null);
  const [conversation, setConversation] = useState<Conversation | null>(null);
  const [messages, setMessages] = useState<Message[]>([]);
  const [selectedFeatures, setSelectedFeatures] = useState<string[]>([]);
  const [contamination, setContamination] = useState(0.05);
  const [announcement, setAnnouncement] = useState<Announcement | null>(null);
  const workspaceId = useRef<string | null>(null);
  const onOperationEvent = useCallback((event: OperationEvent) => {
    const text = announcementFor(event);
    if (text) setAnnouncement((current) => ({ text, sequence: (current?.sequence ?? 0) + 1 }));
    // Mark a workspace-changing request while it runs, so a reload can say it was interrupted.
    recordOperationEvent(event, workspaceId.current);
  }, []);
  const { operations, begin, mutationBusy, readBusy, isActive } = useOperations({
    onEvent: onOperationEvent,
  });
  const [error, setError] = useState<ApiClientError | null>(null);
  const [tabularCapabilities, setTabularCapabilities] = useState<TabularCapabilities | null>(null);
  const [capabilitiesUnavailable, setCapabilitiesUnavailable] = useState(false);
  const [schemaFocusId, setSchemaFocusId] = useState<string | null>(null);
  const dataRequest = useRef<DataRequest | null>(null);
  const [recovery, setRecovery] = useState<Recovery>(null);
  const [startFailed, setStartFailed] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [interrupted, setInterrupted] = useState<MarkerAssessment | null>(null);
  const [unconfirmed, setUnconfirmed] = useState<Unconfirmed>(null);
  // The question being sent or the one that just failed: memory only, never stored in the browser.
  const [localEntry, setLocalEntry] = useState<LocalEntry | null>(null);
  // A question that may have reached the server; asking again waits until its outcome is read.
  const [questionUnconfirmed, setQuestionUnconfirmed] = useState<UnconfirmedQuestion | null>(null);
  // A message whose SQL decision may have reached the server; deciding again waits for a check.
  const [approvalUnconfirmed, setApprovalUnconfirmed] = useState<string | null>(null);
  const announce = useCallback((text: string) => {
    setAnnouncement((current) => ({ text, sequence: (current?.sequence ?? 0) + 1 }));
  }, []);
  const [confirmation, setConfirmation] = useState<
    { request: ConfirmationRequest; resolve: (confirmed: boolean) => void } | null
  >(null);
  // Bumped whenever the workspace is replaced, so a response that belongs to an earlier workspace is
  // dropped instead of repopulating the new one.
  const epoch = useRef(0);
  // Until a failed replacement's outcome is confirmed, nothing else may change the workspace.
  const busy = mutationBusy || readBusy || unconfirmed !== null;
  const [activeSection, setActiveSection] = useState<WorkbenchSection>(
    () => sectionForHash(window.location.hash) ?? "overview",
  );
  const { drafts, updateDraft, resetDrafts } = useWorkflowDrafts();
  const investigationProposal = latestInvestigationProposal(messages);
  const investigation = useInvestigation({
    workspaceId: workspace?.id ?? null,
    conversationId: conversation?.id ?? null,
    proposalMessageId: investigationProposal?.id ?? null,
    beginCommand: () => begin("investigation"),
  });
  const previousInvestigationStatus = useRef<{ id: string; status: string } | null>(null);
  const consent = useConsent(workspace?.id ?? null);
  const consentState = consent.view.consent;
  const { refresh: refreshConsent } = consent;

  const loadTabularCapabilities = useCallback(async () => {
    try {
      setTabularCapabilities(await getTabularCapabilities());
      setCapabilitiesUnavailable(false);
    } catch {
      setTabularCapabilities(null);
      setCapabilitiesUnavailable(true);
    }
  }, []);

  useEffect(() => {
    if (activeSection !== "data" || tabularCapabilities || capabilitiesUnavailable) return;
    let current = true;
    void getTabularCapabilities().then(
      (capabilities) => {
        if (!current) return;
        setTabularCapabilities(capabilities);
        setCapabilitiesUnavailable(false);
      },
      () => {
        if (!current) return;
        setTabularCapabilities(null);
        setCapabilitiesUnavailable(true);
      },
    );
    return () => {
      current = false;
    };
  }, [activeSection, capabilitiesUnavailable, tabularCapabilities]);

  // Another tab or person may have changed consent: read it again on opening Ask, and whenever an
  // investigation moves or is refused, so a stale "accepted" is never what the person acts on.
  const investigationStatusNow = investigation.investigation?.status ?? null;
  const investigationErrorNow = investigation.error;
  useEffect(() => {
    if (activeSection === "ask") void refreshConsent();
  }, [activeSection, investigationStatusNow, investigationErrorNow, refreshConsent]);

  useEffect(() => {
    const current = investigation.investigation;
    const previous = previousInvestigationStatus.current;
    if (current === null) {
      previousInvestigationStatus.current = null;
      return;
    }
    if (previous?.id === current.id && previous.status !== current.status) {
      announce(`Investigation status: ${INVESTIGATION_STATUS_LABEL[current.status]}.`);
    }
    previousInvestigationStatus.current = { id: current.id, status: current.status };
  }, [investigation.investigation, announce]);

  useEffect(() => {
    workspaceId.current = workspace?.id ?? null;
  }, [workspace]);

  // App-scheduled focus transitions stop if the workbench unmounts before they run.
  const trackFocus = usePendingFocus();

  useEffect(() => {
    if (error) {
      trackFocus(focusOnNextFrame(() => document.querySelector<HTMLElement>("[data-error-focus='true']")));
    }
  }, [error, trackFocus]);

  // An intentional section change moves focus to the section heading, including a reselection of
  // the current section (for example from the phone drawer, whose links are about to go inert).
  const navigate = useCallback((section: WorkbenchSection) => {
    if (window.location.hash !== `#${section}`) {
      window.history.pushState(null, "", `#${section}`);
    }
    setActiveSection(section);
    trackFocus(focusOnNextFrame(() => document.querySelector<HTMLElement>("[data-section-heading]")));
  }, [trackFocus]);

  // Back, Forward, and typed fragments restore the section; a non-route fragment keeps the current one.
  useEffect(() => {
    const syncSection = () => {
      const section = sectionForHash(window.location.hash);
      if (section) setActiveSection(section);
    };
    window.addEventListener("hashchange", syncSection);
    window.addEventListener("popstate", syncSection);
    return () => {
      window.removeEventListener("hashchange", syncSection);
      window.removeEventListener("popstate", syncSection);
    };
  }, []);

  const applyRecovered = useCallback((recovered: RecoveredWorkspace) => {
    epoch.current += 1;
    setWorkspace(recovered.workspace);
    setDataset(recovered.dataset);
    setUploadId(recovered.dataset?.upload_id ?? null);
    setSelectedFeatures(recovered.dataset?.recommended_anomaly_features ?? []);
    setAnalysis(recovered.analysis);
    if (recovered.analysis) setContamination(recovered.analysis.anomaly_contamination);
    setDocuments(recovered.documents);
    setConversation(recovered.conversation);
    setMessages(recovered.messages);
    setLocalEntry(null);
    setQuestionUnconfirmed(null);
    setApprovalUnconfirmed(null);
    setSheets([]);
    if (recovered.messages.some((message) => message.status === "pending_approval")) {
      navigate("ask");
    }
  }, [navigate]);

  // Rediscover the caller's own workspace before creating one, so a reload does not strand work.
  // Only a definite "none" creates a new workspace; any other failure is shown, not papered over.
  const initializeWorkspace = useCallback(async () => {
    const operation = begin("workspace");
    if (!operation) return;
    let outcome: "succeeded" | "failed" = "failed";
    setError(null);
    setStartFailed(false);
    const marker = readOperationMarker();
    try {
      const recovered = await recoverWorkspace();
      if (marker) {
        // Compare the interrupted request with the server's state; only "unknown" keeps the marker
        // (until the person checks again or dismisses it).
        const assessment = assessMarker(marker, recovered.kind === "restored" ? recovered.recovered : null);
        setInterrupted(assessment);
        if (assessment.outcome !== "unknown") writeOperationMarker(null);
      }
      if (recovered.kind === "restored") {
        applyRecovered(recovered.recovered);
        writeWorkspaceHint(recovered.recovered.workspace.id);
        const { dataset: restoredDataset, documents: restoredDocuments } = recovered.recovered;
        setRecovery({
          kind: "restored",
          createdAt: recovered.recovered.workspace.created_at,
          hasData: restoredDataset !== null || restoredDocuments !== null,
          messageCount: recovered.recovered.messages.length,
        });
      } else {
        const created = await createWorkspace(workspaceKey.current);
        epoch.current += 1;
        setWorkspace(created);
        writeWorkspaceHint(created.id);
        setRecovery(recovered.hintWasStale ? { kind: "expired" } : null);
      }
      outcome = "succeeded";
    } catch (caught) {
      setStartFailed(true);
      setError(normalizeError(caught));
    } finally {
      operation.finish(outcome);
    }
  }, [applyRecovered, begin]);

  useEffect(() => {
    if (workspaceStarted.current) return;
    workspaceStarted.current = true;
    void initializeWorkspace();
  }, [initializeWorkspace]);

  // Emptying the conversation also drops approval edits that belonged to its messages.
  const clearConversation = () => {
    setConversation(null);
    setMessages([]);
    setLocalEntry(null);
    setQuestionUnconfirmed(null);
    setApprovalUnconfirmed(null);
    updateDraft("approvals", {});
  };

  const confirm = (request: ConfirmationRequest) =>
    new Promise<boolean>((resolve) => setConfirmation({ request, resolve }));

  const handleInvestigationPlanDecision = async (decision: "approve" | "reject") => {
    const approved = await confirm(
      decision === "approve"
        ? {
            title: "Approve this investigation plan?",
            consequences: [
              "The server will bind approval to the exact plan shown and start its bounded execution job.",
              "SQL that requires approval will still pause for a separate statement-level decision.",
              "The displayed amount is a planning-phase estimate, not an execution-cost guarantee.",
            ],
            confirmLabel: "Approve and run plan",
          }
        : {
            title: "Reject this investigation plan?",
            consequences: [
              "The plan will become terminally rejected and will not execute.",
              "Rejecting cannot be undone from this proposal.",
            ],
            confirmLabel: "Reject plan",
            tone: "danger",
          },
    );
    if (approved) await investigation.decidePlan(decision);
  };

  const handleInvestigationCancel = async () => {
    const approved = await confirm({
      title: "Cancel this investigation?",
      consequences: [
        "The server will prevent further work and discard results that arrive after cancellation.",
        "A provider or SQL call already in flight may finish before cancellation becomes terminal.",
      ],
      confirmLabel: "Cancel investigation",
      tone: "danger",
    });
    if (approved) await investigation.cancel();
  };

  const pendingApprovals = messages.filter((message) => message.status === "pending_approval").length;

  // Clearing the conversation here only stops showing it: pending SQL is never run, approved, or
  // cancelled from the browser, and the server keeps the request unanswered.
  const conversationConsequences = (): string[] => {
    const consequences: string[] = [];
    if (messages.length > 0) {
      consequences.push(
        `The current conversation (${plural(messages.length, "message")}) is cleared from the workbench.`,
      );
    }
    if (pendingApprovals > 0) {
      consequences.push(
        `${plural(pendingApprovals, "SQL request")} waiting for your approval will no longer be shown. ` +
          "They are not run, approved, or cancelled; they stay unanswered on the server.",
      );
    }
    return consequences;
  };

  const datasetReplacement = (): string[] | null => {
    if (!dataset) return null;
    return [
      `The workbench switches to the new file once it has been profiled. ${dataset.filename} stays in the workspace until it expires but is no longer used.`,
      ...(analysis ? ["The current analysis results are cleared."] : []),
      ...conversationConsequences(),
      "If the upload fails, the current data and results are kept.",
    ];
  };

  const documentReplacement = (): string[] | null => {
    if (!documents) return null;
    return [
      `The server deletes the current ${plural(documents.document_count, "indexed document")} (${documents.filenames.join(", ")}) once the new ones are indexed. This cannot be undone.`,
      ...conversationConsequences(),
      "If indexing fails, the current documents are kept.",
    ];
  };

  // A failed replacement may still have completed on the server (for example after a client
  // timeout), so its outcome is read back from the server instead of assumed.
  const reconcileReplacement = async (
    kind: "dataset" | "documents",
    owner: Workspace,
    from: number,
    previous: { datasetId: string | null; documentsId: string | null; datasetName: string | null },
  ) => {
    try {
      const overview = await getWorkspaceOverview(owner.id);
      if (from !== epoch.current) return;
      if (kind === "dataset") {
        if (overview.dataset_id === previous.datasetId) {
          setUnconfirmed(null);
          setNotice(
            previous.datasetId
              ? `Nothing was replaced: ${previous.datasetName ?? "the current data"} is still in use.`
              : "The server confirmed that no dataset was created. You can safely try the upload again.",
          );
          return;
        }
        const replaced = overview.dataset_id ? await getDataset(overview.dataset_id) : null;
        if (from !== epoch.current) return;
        setUnconfirmed(null);
        if (replaced?.status === "review_required") setSchemaFocusId(replaced.id);
        setDataset(replaced);
        setUploadId(replaced?.upload_id ?? null);
        setSelectedFeatures(replaced?.recommended_anomaly_features ?? []);
        setAnalysis(null);
        clearConversation();
        setSheets([]);
        setNotice(
          replaced?.status === "review_required"
            ? "The server finished profiling despite the error. Review the schema before analysis; earlier results were cleared."
            : "The server finished the upload despite the error, so the new data is now in use and earlier results were cleared.",
        );
        return;
      }
      if (overview.document_collection_id === previous.documentsId) {
        setUnconfirmed(null);
        setNotice("Nothing was replaced: the current documents are still indexed.");
        return;
      }
      const replaced = overview.document_collection_id
        ? await getDocumentCollection(overview.document_collection_id)
        : null;
      if (from !== epoch.current) return;
      setUnconfirmed(null);
      setDocuments(replaced);
      clearConversation();
      setNotice(
        replaced
          ? "The server finished indexing despite the error, so the new documents are now in use and the conversation was cleared."
          : "The previous documents are no longer available on the server. Upload documents again to use them.",
      );
    } catch {
      if (from === epoch.current) setUnconfirmed({ kind });
    }
  };

  const recheckReplacement = () => {
    if (!workspace || !unconfirmed) return;
    void reconcileReplacement(unconfirmed.kind, workspace, epoch.current, {
      datasetId: dataset?.id ?? null,
      documentsId: documents?.id ?? null,
      datasetName: dataset?.filename ?? null,
    });
  };

  const beginDataRequest = (kind: "upload" | "dataset"): DataRequest | null => {
    const operation = begin(kind);
    if (!operation) return null;
    const request = { controller: new AbortController(), operation };
    dataRequest.current = request;
    return request;
  };

  const clearDataRequest = (request: DataRequest) => {
    if (dataRequest.current === request) dataRequest.current = null;
  };

  const stopWaitingForData = () => {
    const request = dataRequest.current;
    if (!request || request.controller.signal.aborted) return;
    request.operation.advance("cancelling");
    request.controller.abort();
  };

  const showDataError = (caught: unknown) => {
    setError(normalizeError(caught));
  };

  const handleUpload = async (file: File, confirmed = false): Promise<boolean> => {
    if (!workspace || busy) return false;
    // Moving focus to the section heading would pull it out of a confirmation dialog.
    if (activeSection !== "data") navigate("data");
    const replacing = datasetReplacement();
    if (!confirmed && replacing) {
      const accepted = await confirm({
        title: `Replace ${dataset?.filename ?? "the current data"}?`,
        consequences: replacing,
        confirmLabel: "Upload and replace",
      });
      if (!accepted) return false;
    }
    const request = beginDataRequest("upload");
    if (!request) return false;
    const { operation, controller } = request;
    const from = epoch.current;
    const previous = {
      datasetId: dataset?.id ?? null,
      documentsId: documents?.id ?? null,
      datasetName: dataset?.filename ?? null,
    };
    setError(null);
    setNotice(null);
    operation.progress({ stage: "Uploading file", completed: 0, total: 3 });
    try {
      const upload = await uploadTabular(workspace.id, file, controller.signal);
      operation.progress({ stage: "Inspecting workbook", completed: 1, total: 3 });
      const workbookSheets = await listWorkbookSheets(upload.id, controller.signal);
      if (discardStale(operation, from, epoch.current)) return false;
      setUploadId(upload.id);
      if (workbookSheets.length > 0) {
        // The current dataset stays in use until a sheet has been profiled.
        setSheets(workbookSheets);
        updateDraft("sheet", "");
      } else {
        operation.progress({ stage: "Profiling columns", completed: 2, total: 3 });
        const profiled = await createDataset(upload.id, 0, controller.signal);
        if (discardStale(operation, from, epoch.current)) return false;
        setSchemaFocusId(profiled.id);
        setDataset(profiled);
        setSelectedFeatures(profiled.recommended_anomaly_features);
        setAnalysis(null);
        clearConversation();
        setSheets([]);
        updateDraft("sheet", "");
      }
      operation.progress({ stage: "Profile ready", completed: 3, total: 3 });
      operation.finish("succeeded");
      return true;
    } catch (caught) {
      const failure = normalizeError(caught);
      operation.finish(failure.code === "request_cancelled" ? "interrupted" : "failed");
      if (from !== epoch.current) return false;
      showDataError(failure);
      setUnconfirmed({ kind: "dataset" });
      await reconcileReplacement("dataset", workspace, from, previous);
      return false;
    } finally {
      clearDataRequest(request);
    }
  };

  const handleSheet = async (sheet: string) => {
    if (!uploadId) return;
    const request = beginDataRequest("dataset");
    if (!request) return;
    const { operation, controller } = request;
    const from = epoch.current;
    const previous = {
      datasetId: dataset?.id ?? null,
      documentsId: documents?.id ?? null,
      datasetName: dataset?.filename ?? null,
    };
    setError(null);
    operation.progress({ stage: `Profiling sheet ${sheet}`, completed: 0, total: 1 });
    try {
      const profiled = await createDataset(uploadId, sheet, controller.signal);
      if (discardStale(operation, from, epoch.current)) return;
      setSchemaFocusId(profiled.id);
      setDataset(profiled);
      setAnalysis(null);
      setSelectedFeatures(profiled.recommended_anomaly_features);
      setSheets([]);
      updateDraft("sheet", "");
      clearConversation();
      operation.progress({ stage: "Profile ready", completed: 1, total: 1 });
      operation.finish("succeeded");
    } catch (caught) {
      const failure = normalizeError(caught);
      operation.finish(failure.code === "request_cancelled" ? "interrupted" : "failed");
      showDataError(failure);
      setUnconfirmed({ kind: "dataset" });
      if (workspace) await reconcileReplacement("dataset", workspace, from, previous);
    } finally {
      clearDataRequest(request);
    }
  };

  const confirmConversationLoss = async (title: string, confirmLabel: string) =>
    pendingApprovals === 0 ||
    (await confirm({ title, consequences: conversationConsequences(), confirmLabel }));

  const handleSchema = async (mapping: SchemaMappingUpdate) => {
    if (!dataset || busy) return;
    if (!(await confirmConversationLoss("Confirm the schema and clear the conversation?", "Confirm schema"))) {
      return;
    }
    const operation = begin("schema");
    if (!operation) return;
    setError(null);
    operation.progress({ stage: "Saving confirmed schema", completed: 0, total: 1 });
    try {
      const confirmed = await confirmSchema(dataset.id, mapping);
      setDataset(confirmed);
      updateDraft("schema", null);
      clearConversation();
      operation.progress({ stage: "Schema confirmed", completed: 1, total: 1 });
      operation.finish("succeeded");
      trackFocus(focusOnNextFrame(() => document.querySelector<HTMLElement>("#data-ready-heading")));
    } catch (caught) {
      operation.finish("failed");
      showDataError(caught);
    }
  };

  const handleAnalysis = async () => {
    if (!dataset || busy) return;
    if (!(await confirmConversationLoss("Run the analysis and clear the conversation?", "Run analysis"))) {
      return;
    }
    const operation = begin("analysis");
    if (!operation) return;
    navigate("analysis");
    setError(null);
    try {
      const result = await runAnalysis(dataset.id, {
        anomaly_contamination: contamination,
        anomaly_features: selectedFeatures.length > 0 ? selectedFeatures : null,
      });
      setAnalysis(result);
      clearConversation();
      operation.finish("succeeded");
      setAnalysisFocus(captureFocusIntent());
    } catch (caught) {
      operation.finish("failed");
      setError(normalizeError(caught));
    }
  };

  const handleDocuments = async (files: File[], confirmed = false): Promise<boolean> => {
    if (!workspace || busy) return false;
    // Moving focus to the section heading would pull it out of a confirmation dialog.
    if (activeSection !== "documents") navigate("documents");
    const replacing = documentReplacement();
    if (!confirmed && replacing) {
      const accepted = await confirm({
        title: "Replace the indexed documents?",
        consequences: replacing,
        confirmLabel: "Index and replace",
        tone: "danger",
      });
      if (!accepted) return false;
    }
    const operation = begin("documents");
    if (!operation) return false;
    const from = epoch.current;
    const previous = {
      datasetId: dataset?.id ?? null,
      documentsId: documents?.id ?? null,
      datasetName: dataset?.filename ?? null,
    };
    setError(null);
    setNotice(null);
    try {
      const indexed = await uploadDocuments(workspace.id, files);
      if (discardStale(operation, from, epoch.current)) return false;
      setDocuments(indexed);
      clearConversation();
      operation.finish("succeeded");
      return true;
    } catch (caught) {
      operation.finish("failed");
      if (from !== epoch.current) return false;
      setError(normalizeError(caught));
      if (previous.documentsId) await reconcileReplacement("documents", workspace, from, previous);
      return false;
    }
  };

  // UI-5 (#153): removing the indexed documents. The original PDFs are not stored, so the
  // confirmation says it cannot be undone, and an uncertain failure is read back from the server.
  const handleRemoveDocuments = async (): Promise<boolean> => {
    if (!workspace || !documents || busy) return false;
    const removing = documents;
    const accepted = await confirm({
      title: "Remove the indexed documents?",
      consequences: [
        `The server deletes ${plural(removing.document_count, "indexed document")} (${removing.filenames.join(", ")}) and their search index. The original PDFs are not stored, so this cannot be undone.`,
        "New answers can no longer cite these documents.",
        ...conversationConsequences(),
      ],
      confirmLabel: "Remove documents",
      tone: "danger",
    });
    if (!accepted) return false;
    const operation = begin("documents");
    if (!operation) return false;
    const from = epoch.current;
    setError(null);
    setNotice(null);
    try {
      await deleteDocumentCollection(removing.id);
      if (discardStale(operation, from, epoch.current)) return false;
      setDocuments(null);
      clearConversation();
      operation.finish("succeeded");
      setNotice("The indexed documents were removed. Answers now use the data only.");
      trackFocus(focusOnNextFrame(() => document.querySelector<HTMLElement>("#documents-heading")));
      return true;
    } catch (caught) {
      operation.finish("failed");
      if (from !== epoch.current) return false;
      setError(normalizeError(caught));
      try {
        const overview = await getWorkspaceOverview(workspace.id);
        if (from !== epoch.current) return false;
        if (overview.document_collection_id === removing.id) {
          setNotice("Nothing was removed: the current documents are still indexed.");
        } else if (overview.document_collection_id === null) {
          setDocuments(null);
          clearConversation();
          setNotice("The server removed the documents despite the error. Answers now use the data only.");
        }
      } catch {
        if (from === epoch.current) setUnconfirmed({ kind: "documents" });
      }
      return false;
    }
  };

  // The demo goes through the same upload operations as any file: it is validated, profiled, and
  // still waits for the schema to be confirmed by a person.
  const handleLoadDemo = async () => {
    if (!workspace) return;
    navigate("data");
    setError(null);
    let data: File;
    let policy: File;
    try {
      [data, policy] = await Promise.all([
        fetchDemoFile(DEMO_DATA_FILE),
        fetchDemoFile(DEMO_POLICY_FILE),
      ]);
    } catch {
      setError(
        new ApiClientError(
          "The demo files could not be loaded. Reload the page and try again.",
          "demo_unavailable",
        ),
      );
      return;
    }
    const replacing = [...(datasetReplacement() ?? []), ...(documentReplacement() ?? [])];
    if (replacing.length > 0) {
      const accepted = await confirm({
        title: "Replace the current data and documents with the demo?",
        consequences: [...new Set(replacing)],
        confirmLabel: "Load demo and replace",
        tone: documents ? "danger" : "default",
      });
      if (!accepted) return;
    }
    if (await handleUpload(data, true)) {
      await handleDocuments([policy], true);
      navigate("data");
    }
  };

  // Success is announced only after the server answered. A failed request may still have reached
  // the server (a timeout, for example), so the state shown afterwards is read back, never assumed.
  const changeConsent = async (
    kind: "consent" | "consent_withdrawal",
    send: (ownerId: string) => Promise<Consent>,
    success: (result: Consent) => string,
  ) => {
    if (!workspace) return;
    const operation = begin(kind);
    if (!operation) return;
    const from = epoch.current;
    const focusIntent = captureFocusIntent();
    setError(null);
    try {
      const result = await send(workspace.id);
      if (discardStale(operation, from, epoch.current)) return;
      consent.adopt(result);
      setWorkspace((current) =>
        current?.id === result.workspace_id ? { ...current, consent_accepted: result.accepted } : current,
      );
      await consent.refresh(true);
      if (discardStale(operation, from, epoch.current)) return;
      operation.finish("succeeded");
      announce(success(result));
      trackFocus(focusOnNextFrame(() => document.querySelector<HTMLElement>("[data-consent-heading]"), focusIntent));
    } catch (caught) {
      if (discardStale(operation, from, epoch.current)) return;
      operation.finish("failed");
      setError(normalizeError(caught));
      await consent.refresh();
      if (from === epoch.current) announce("Consent was not confirmed as changed. The current status is shown on the page.");
    }
  };

  const handleAcceptConsent = (notice: ConsentNotice) =>
    void changeConsent(
      "consent",
      (ownerId) => acceptConsent(ownerId, notice),
      (result) => `Data-sharing consent accepted for ${(result.data_recipients ?? []).join(" and ")}.`,
    );

  const handleWithdrawConsent = async () => {
    if (busy) return;
    const accepted = await confirm({
      title: "Withdraw data-sharing consent?",
      consequences: [
        "This applies to every external recipient of this workspace.",
        "No new model request starts once a check sees the withdrawal. Questions and investigations that need these recipients are refused until a notice is accepted again.",
        "Requests already sent are not recalled, and data a recipient already received is not deleted.",
      ],
      confirmLabel: "Withdraw consent",
      tone: "danger",
    });
    if (!accepted) return;
    await changeConsent(
      "consent_withdrawal",
      withdrawConsent,
      () => "Data-sharing consent withdrawn. Requests already sent were not recalled.",
    );
  };

  // Reads the conversation back after an uncertain submission. A stored answer is adopted, never
  // re-asked; no evidence means nothing was saved; an unreadable server keeps the composer locked.
  const reconcileQuestion = async (pending: UnconfirmedQuestion): Promise<AskResult> => {
    let serverMessages: Message[];
    try {
      serverMessages = await listMessages(pending.conversationId);
    } catch {
      if (pending.epoch !== epoch.current) return "discard";
      setQuestionUnconfirmed(pending);
      setLocalEntry(null);
      announce("The server did not confirm whether the question was answered. Asking again is paused.");
      return "restore";
    }
    if (pending.epoch !== epoch.current) return "discard";
    setQuestionUnconfirmed(null);
    const stored = findStoredAnswer(serverMessages, pending.knownIds, pending.question, pending.startedAt);
    if (stored) {
      setMessages(serverMessages);
      setLocalEntry(null);
      setError(null);
      setNotice("The server answered despite the connection error, so its answer is shown. The question was not sent again.");
      announce(outcomeAnnouncement(stored));
      return "answered";
    }
    setLocalEntry({
      kind: "failed",
      question: pending.question,
      reason: "The connection failed and the server has no answer for this question. Nothing was saved.",
      requestId: null,
    });
    announce("Question failed. Nothing was saved; the question is back in the box.");
    return "restore";
  };

  const recheckQuestion = async () => {
    if (!questionUnconfirmed) return;
    const { question } = questionUnconfirmed;
    if ((await reconcileQuestion(questionUnconfirmed)) === "answered") {
      updateDraft("question", (current) => (current.trim() === question ? "" : current));
    }
  };

  const handleQuestion = async (question: string, requireSqlApproval: boolean): Promise<AskResult> => {
    if (!workspace || questionUnconfirmed) return "restore";
    const operation = begin("conversation");
    if (!operation) return "restore";
    navigate("ask");
    setError(null);
    setNotice(null);
    setLocalEntry({ kind: "sending", question });
    const from = epoch.current;
    const startedAt = Date.now();
    const knownIds = new Set(messages.map((message) => message.id));
    let sentTo: string | null = null;
    try {
      let activeConversation = conversation;
      if (!activeConversation) {
        activeConversation = await createConversation(
          workspace.id,
          dataset?.status === "ready" ? dataset.id : null,
          documents?.id ?? null,
        );
        if (discardStale(operation, from, epoch.current)) return "discard";
        setConversation(activeConversation);
      }
      sentTo = activeConversation.id;
      const message = await askQuestion(activeConversation.id, question, requireSqlApproval);
      // A response for an earlier workspace or conversation is never merged into the current one.
      if (discardStale(operation, from, epoch.current)) return "discard";
      if (message.conversation_id !== sentTo) {
        operation.finish("cancelled");
        setLocalEntry(null);
        return "discard";
      }
      setMessages((current) => [...current, message]);
      setLocalEntry(null);
      operation.finish("succeeded");
      announce(outcomeAnnouncement(message));
      return "answered";
    } catch (caught) {
      if (from !== epoch.current) {
        operation.finish("failed");
        return "discard";
      }
      const failure = normalizeError(caught);
      setError(failure);
      // A refusal (4xx) is definite. A lost connection, timeout, or 5xx after the question was sent
      // may still have been answered, so the server is asked before the question can be sent again.
      // The operation stays open during that read, so nothing can be asked in the meantime.
      if (failure.retryable && sentTo) {
        const result = await reconcileQuestion({ question, conversationId: sentTo, startedAt, knownIds, epoch: from });
        operation.finish(result === "answered" ? "succeeded" : "failed");
        return result;
      }
      operation.finish("failed");
      setLocalEntry({ kind: "failed", question, reason: failure.message, requestId: failure.requestId });
      announce("Question failed. Nothing was saved; the question is back in the box.");
      return "restore";
    }
  };

  // After a decision error the server may already have resolved the message, so its real state is
  // read back instead of trusting the stale "pending" one. Returns null when it cannot be read, or
  // when the workspace changed meanwhile.
  const resyncMessages = async (conversationId: string, from: number): Promise<Message[] | null> => {
    try {
      const current = await listMessages(conversationId);
      if (from !== epoch.current) return null;
      setMessages(current);
      return current;
    } catch {
      return null;
    }
  };

  const dropApprovalDraft = (messageId: string) =>
    updateDraft("approvals", (current) =>
      Object.fromEntries(Object.entries(current).filter(([id]) => id !== messageId)),
    );

  // The browser's click is never the authority: the server re-checks the request, its policy, and
  // the read-only guards. Every failure is explained from the server's answer and current state.
  const handleApproval = async (message: Message, decision: "approve" | "reject", sql?: string) => {
    if (approvalUnconfirmed) return;
    const operation = begin("approval");
    if (!operation) return;
    const from = epoch.current;
    const conversationId = conversation?.id ?? message.conversation_id;
    setError(null);
    setNotice(null);
    try {
      const resolved = await decideSqlApproval(message.id, decision, sql ?? null);
      if (discardStale(operation, from, epoch.current)) return;
      if (resolved.id !== message.id || resolved.conversation_id !== conversationId) {
        operation.finish("cancelled");
        return;
      }
      setMessages((current) => current.map((item) => (item.id === resolved.id ? resolved : item)));
      dropApprovalDraft(message.id);
      operation.finish("succeeded");
      announce(outcomeAnnouncement(resolved));
    } catch (caught) {
      operation.finish("failed");
      if (from !== epoch.current) return;
      const failure = normalizeError(caught);
      const resynced = await resyncMessages(conversationId, from);
      if (from !== epoch.current) return;
      const now = resynced?.find((item) => item.id === message.id) ?? null;
      if (now && now.status !== "pending_approval") dropApprovalDraft(message.id);
      const explain = (text: string) =>
        setError(new ApiClientError(text, failure.code, failure.requestId, failure.status));

      if (failure.retryable) {
        if (now && now.status !== "pending_approval") {
          setNotice("The server applied a decision despite the connection error. Its outcome is shown.");
          announce(outcomeAnnouncement(now));
          return;
        }
        // Still pending, or unreadable: the first request may still be running on the server.
        setApprovalUnconfirmed(message.id);
        explain(
          resynced
            ? "Your decision may not have reached the server, or may still be running. The request is still pending; check again before deciding."
            : "Your decision may not have reached the server, and its current state could not be read. Check again before deciding.",
        );
      } else if (
        failure.code === "legacy_index_requires_reupload" ||
        failure.code === "document_index_unavailable"
      ) {
        // The server refused before running anything: the request is still pending (SEC-2 S4).
        explain(`Nothing was executed and the SQL request is still pending. ${failure.message}`);
      } else if (failure.code === "sql_approval_not_pending" || failure.status === 409) {
        explain("This SQL request was already decided or cancelled, so your decision was not applied. Its current state is shown.");
      } else if (failure.status === 422) {
        explain(`The decision could not be applied safely, so nothing was executed. ${failure.message}`);
      } else if (failure.status === 403) {
        explain("You are not allowed to decide SQL requests in this workspace. Nothing was executed.");
      } else if (failure.status === 404) {
        explain(
          "This SQL request no longer exists on the server; the workspace may have expired or been reset. Nothing was executed. Reload to see the server's current state.",
        );
      } else {
        setError(failure);
      }
      announce("SQL decision not applied. The reason is shown on the page.");
    }
  };

  const recheckApproval = async () => {
    if (!approvalUnconfirmed) return;
    const conversationId = conversation?.id;
    if (!conversationId) return;
    const from = epoch.current;
    const resynced = await resyncMessages(conversationId, from);
    if (!resynced || from !== epoch.current) return;
    const now = resynced.find((item) => item.id === approvalUnconfirmed) ?? null;
    setApprovalUnconfirmed(null);
    setError(null);
    if (now && now.status !== "pending_approval") {
      dropApprovalDraft(now.id);
      setNotice("The server applied a decision. Its outcome is shown.");
      announce(outcomeAnnouncement(now));
    } else if (now) {
      setNotice("The SQL request is still pending on the server, so you can decide now.");
    } else {
      setNotice("That SQL request is no longer in the conversation on the server.");
    }
  };

  const saveBlob = (blob: Blob, filename: string) => {
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = filename;
    document.body.append(anchor);
    anchor.click();
    anchor.remove();
    URL.revokeObjectURL(url);
  };

  const handleReportDownload = async (format: "markdown" | "pdf") => {
    if (!analysis) return;
    const operation = begin("download");
    if (!operation) return;
    setError(null);
    try {
      const report = await createReport(analysis.id, format === "pdf");
      const blob = await downloadReport(report.id, format);
      saveBlob(blob, format === "pdf" ? "business-intelligence-report.pdf" : "business-intelligence-report.md");
      operation.finish("succeeded");
    } catch (caught) {
      operation.finish("failed");
      setError(normalizeError(caught));
    }
  };

  const handleResultExport = async (message: Message, format: "csv" | "xlsx") => {
    const operation = begin("download");
    if (!operation) return;
    setError(null);
    try {
      const resultExport = await createResultExport(message.id, format);
      saveBlob(await downloadResultExport(resultExport.id), resultExport.filename);
      operation.finish("succeeded");
    } catch (caught) {
      operation.finish("failed");
      setError(normalizeError(caught));
    }
  };

  const handleWorkspaceExport = async () => {
    if (!workspace) return;
    const operation = begin("export");
    if (!operation) return;
    setError(null);
    try {
      saveBlob(await downloadWorkspaceExport(workspace.id), `workspace-${workspace.id}.zip`);
      operation.finish("succeeded");
    } catch (caught) {
      operation.finish("failed");
      setError(normalizeError(caught));
    }
  };

  const handleReset = async () => {
    if (!workspace || busy) return;
    const accepted = await confirm({
      title: "Delete this workspace?",
      consequences: [
        "Its uploaded data, documents, analysis, and conversation are deleted from the server. This cannot be undone.",
        ...(pendingApprovals > 0
          ? [`${plural(pendingApprovals, "SQL request")} waiting for approval are deleted with it and will never run.`]
          : []),
        "Export the workspace first if you need a copy.",
      ],
      confirmLabel: "Delete workspace",
      tone: "danger",
    });
    if (!accepted) return;
    const operation = begin("reset");
    if (!operation) return;
    setError(null);
    try {
      await deleteWorkspace(workspace.id);
      setWorkspace(null);
      setUploadId(null);
      setSheets([]);
      setDataset(null);
      setAnalysis(null);
      setDocuments(null);
      setConversation(null);
      setMessages([]);
      setLocalEntry(null);
      setQuestionUnconfirmed(null);
      setApprovalUnconfirmed(null);
      setSelectedFeatures([]);
      setRecovery(null);
      setNotice(null);
      setUnconfirmed(null);
      setInterrupted(null);
      epoch.current += 1;
      resetDrafts();
      writeWorkspaceHint(null);
      workspaceKey.current = crypto.randomUUID();
      navigate("overview");
      // Finish first: the new workspace is a separate operation in the same lane.
      operation.finish("succeeded");
      await initializeWorkspace();
    } catch (caught) {
      operation.finish("failed");
      setError(normalizeError(caught));
    }
  };

  const numericColumns = dataset?.profile.numeric_columns ?? [];
  const workspaceStatus = workspace
    ? "Local workspace ready"
    : isActive("workspace")
      ? "Restoring or starting workspace…"
      : "Workspace unavailable";
  const datasetLabel = dataset
    ? dataset.status === "ready"
      ? dataset.filename
      : "Schema review"
    : "Not added";
  // Only a ready collection counts as indexed; any other status, known or not, is never shown
  // as searchable (SEC-2 S4).
  const documentLabel = !documents
    ? "Not added"
    : documents.status === "ready"
      ? `${documents.document_count} indexed`
      : documents.status === "requires_reupload"
        ? "Upload again"
        : "Unavailable";
  const analysisLabel = analysis ? "Complete" : dataset?.status === "ready" ? "Available" : "Not available";
  const conversationCounts = countConversation(messages);
  const currentDataOperation =
    activeOperation(operations, "upload") ??
    activeOperation(operations, "dataset") ??
    activeOperation(operations, "schema");
  const dataOperationView = currentDataOperation
    ? {
        phase: currentDataOperation.phase,
        progress: currentDataOperation.progress,
        cancellable:
          currentDataOperation.kind === "upload" || currentDataOperation.kind === "dataset",
      }
    : null;

  const globalNotices = (
    <>
      <OperationAnnouncer announcement={announcement} />
      <ConfirmDialog
        request={confirmation?.request ?? null}
        onResolve={(confirmed) => {
          confirmation?.resolve(confirmed);
          setConfirmation(null);
        }}
      />
      {unconfirmed ? (
        <StatusBanner kind="error">
          <strong>
            The server did not confirm whether the {unconfirmed.kind === "dataset" ? "data upload" : "document replacement"}{" "}
            finished.
          </strong>{" "}
          The results shown may be out of date, so other changes are paused until the server&apos;s state is checked.
          <button className="button button--link" type="button" disabled={mutationBusy} onClick={recheckReplacement}>
            Check server state
          </button>
        </StatusBanner>
      ) : null}
      {notice ? (
        <StatusBanner kind="info">
          {notice}
          <button className="button button--link" type="button" onClick={() => setNotice(null)}>
            Dismiss
          </button>
        </StatusBanner>
      ) : null}
      {error ? (
        <StatusBanner kind="error" requestId={error.requestId} focusTarget>
          <strong>{error.message}</strong>
          {startFailed ? (
            <button
              className="button button--link"
              type="button"
              disabled={busy}
              onClick={() => void initializeWorkspace()}
            >
              Retry workspace
            </button>
          ) : null}
        </StatusBanner>
      ) : null}

      {interrupted ? (
        <StatusBanner kind="info">
          <strong>{describeAssessment(interrupted)}</strong>
          {interrupted.outcome === "unknown" ? (
            <button
              className="button button--link"
              type="button"
              disabled={busy}
              onClick={() => void initializeWorkspace()}
            >
              Check again
            </button>
          ) : null}
          <button
            className="button button--link"
            type="button"
            onClick={() => {
              setInterrupted(null);
              writeOperationMarker(null);
            }}
          >
            Dismiss
          </button>
        </StatusBanner>
      ) : null}
      {recovery?.kind === "restored" ? (
        <StatusBanner kind="info">
          <strong>Your workspace was restored.</strong> It was created{" "}
          {new Date(recovery.createdAt).toLocaleString()}
          {recovery.hasData
            ? `; your uploaded data${recovery.messageCount > 0 ? ` and ${recovery.messageCount} message(s)` : ""} are available in the workbench.`
            : "; it has no uploads yet."}{" "}
          Use <em>Reset</em> to delete it and start fresh.
          <button className="button button--link" type="button" onClick={() => setRecovery(null)}>
            Dismiss
          </button>
        </StatusBanner>
      ) : null}
      {recovery?.kind === "expired" ? (
        <StatusBanner kind="info">
          <strong>Your earlier workspace is no longer available.</strong> It may have expired
          under the retention policy or been deleted, so a new empty workspace was started.
          <button className="button button--link" type="button" onClick={() => setRecovery(null)}>
            Dismiss
          </button>
        </StatusBanner>
      ) : null}
    </>
  );

  return (
    <WorkbenchShell
      activeSection={activeSection}
      onNavigate={navigate}
      workspaceStatus={workspaceStatus}
      workspaceReady={workspace !== null}
      datasetLabel={datasetLabel}
      documentLabel={documentLabel}
      analysisLabel={analysisLabel}
      messageLabel={conversationLabel(conversationCounts)}
      actionsDisabled={!workspace || busy}
      exportBusy={isActive("export")}
      resetBusy={isActive("reset")}
      onExport={() => void handleWorkspaceExport()}
      onReset={() => void handleReset()}
      retentionNotice={
        <>
          <span>Local workbench · Workspace data is isolated. </span>
          {workspace ? (
            <span data-testid="retention-notice">
              It is deleted {workspace.retention_hours} hours after its last use (currently{" "}
              {new Date(workspace.expires_at).toLocaleString()}). You can export or delete it at any time.
            </span>
          ) : (
            "It is kept for a bounded period, and you can export or delete it at any time."
          )}
        </>
      }
    >
      {globalNotices}

      {activeSection === "overview" ? (
        <div className="section-stack" id="overview-workspace" aria-busy={mutationBusy || undefined}>
          <WorkspaceOverview
            workspace={workspace}
            dataset={dataset}
            analysis={analysis}
            documents={documents}
            conversation={conversationCounts}
            onNavigate={navigate}
          />
          <ProductOverview />
          <DemoGuide
            workspaceReady={workspace !== null}
            busy={busy}
            loading={isActive("upload") || isActive("dataset") || isActive("documents")}
            dataLoaded={dataset?.filename === DEMO_DATA_FILENAME}
            dataConfirmed={dataset?.filename === DEMO_DATA_FILENAME && dataset.status === "ready"}
            policyLoaded={
              documents?.status === "ready" && documents.filenames.includes(DEMO_POLICY_FILENAME)
            }
            analysisRun={analysis !== null}
            consentNeeded={
              consentState ? !consentState.questions_enabled : workspace !== null && workspace.consent_required
            }
            onLoad={handleLoadDemo}
          />
        </div>
      ) : null}

      {activeSection === "data" ? (
        <div className="section-stack" id="data-workspace" aria-busy={mutationBusy || undefined}>
          <LoadBoundary fallback={<LoadFailure what="The upload controls" />}>
            <Suspense fallback={<div className="panel" role="status">Loading upload controls…</div>}>
              <UploadStep
                disabled={!workspace || busy}
                capabilities={tabularCapabilities}
                capabilitiesUnavailable={capabilitiesUnavailable}
                operation={dataOperationView}
                sheets={sheets}
                file={drafts.datasetFile}
                sheet={drafts.sheet}
                onFileChange={(file) => updateDraft("datasetFile", file)}
                onSheetChange={(sheet) => updateDraft("sheet", sheet)}
                onUpload={handleUpload}
                onSelectSheet={handleSheet}
                onCancel={stopWaitingForData}
                onRetryCapabilities={() => void loadTabularCapabilities()}
              />
            </Suspense>
          </LoadBoundary>

          {dataset?.status === "review_required" ? (
            <LoadBoundary fallback={<LoadFailure what="Schema review" />}>
              <Suspense fallback={<div className="panel" role="status">Loading schema review…</div>}>
                <SchemaReview
                  dataset={dataset}
                  busy={busy}
                  draft={drafts.schema?.datasetId === dataset.id ? drafts.schema.mapping : null}
                  onDraftChange={(mapping) => updateDraft("schema", { datasetId: dataset.id, mapping })}
                  onConfirm={handleSchema}
                  focusOnMount={schemaFocusId === dataset.id}
                  onFocused={() => setSchemaFocusId(null)}
                />
              </Suspense>
            </LoadBoundary>
          ) : null}
          {dataset?.status === "ready" ? (
            <section className="panel compact-completion" aria-labelledby="data-ready-heading">
              <div>
                <p className="eyebrow">Setup complete</p>
                <h2 id="data-ready-heading" tabIndex={-1}>{dataset.filename} is ready for analysis</h2>
                <p className="section-copy">{dataset.row_count.toLocaleString()} rows and {dataset.column_count.toLocaleString()} columns are available in this workspace.</p>
              </div>
              <button className="button button--primary" type="button" onClick={() => navigate("analysis")}>Open analysis</button>
            </section>
          ) : null}
        </div>
      ) : null}

      {activeSection === "analysis" ? (
        <div className="section-stack" id="analysis-workspace" aria-busy={mutationBusy || undefined}>
          {dataset?.status === "ready" ? (
            <section className="panel" aria-labelledby="analysis-heading">
              <div className="section-heading">
                <div>
                  <p className="eyebrow">Analysis controls</p>
                  <h2 id="analysis-heading">Configure anomaly review</h2>
                </div>
              </div>
              <p className="section-copy">
                Select numeric features and the expected proportion to flag for human review.
              </p>
              <fieldset className="feature-picker">
                <legend>Numeric features</legend>
                {numericColumns.map((column) => (
                  <label key={column}>
                    <input
                      type="checkbox"
                      checked={selectedFeatures.includes(column)}
                      disabled={busy}
                      onChange={(event) =>
                        setSelectedFeatures((current) =>
                          event.target.checked
                            ? [...current, column]
                            : current.filter((item) => item !== column),
                        )
                      }
                    />
                    {column}
                  </label>
                ))}
              </fieldset>
              <div className="range-control">
                <label htmlFor="contamination">
                  Expected review proportion: <strong>{Math.round(contamination * 100)}%</strong>
                </label>
                <input
                  id="contamination"
                  type="range"
                  min="0.01"
                  max="0.5"
                  step="0.01"
                  value={contamination}
                  disabled={busy}
                  onChange={(event) => setContamination(Number(event.target.value))}
                />
              </div>
              <button
                className="button button--primary"
                type="button"
                disabled={busy}
                onClick={() => void handleAnalysis()}
              >
                {isActive("analysis")
                  ? "Running analysis…"
                  : analysis
                    ? "Run analysis again"
                    : "Run deterministic analysis"}
              </button>
            </section>
          ) : null}

          {analysis ? (
            <LoadBoundary fallback={<LoadFailure what="The analysis dashboard" />}>
              <Suspense fallback={<div className="panel" role="status">Loading analysis results…</div>}>
                <AnalysisDashboard
                  analysis={analysis}
                  downloadBusy={busy}
                  onDownloadReport={handleReportDownload}
                  focusRequest={analysisFocus}
                  onFocusRequestHandled={clearAnalysisFocus}
                />
              </Suspense>
            </LoadBoundary>
          ) : null}
          {dataset?.status !== "ready" ? (
            <section className="empty-workspace-state" aria-labelledby="analysis-empty-heading">
              <p className="eyebrow">Data required</p>
              <h2 id="analysis-empty-heading">Confirm a dataset before running analysis</h2>
              <p>Analysis remains unavailable until the uploaded table has a reviewed canonical schema.</p>
              <button className="button button--primary" type="button" onClick={() => navigate("data")}>Go to data</button>
            </section>
          ) : null}
        </div>
      ) : null}

      {activeSection === "documents" ? (
        <div className="section-stack" id="documents-workspace" aria-busy={mutationBusy || undefined}>
          <LoadBoundary fallback={<LoadFailure what="The document stage" />}>
            <Suspense fallback={<div className="panel" role="status">Loading the document stage…</div>}>
              <DocumentUpload
                disabled={!workspace || busy}
                busy={isActive("documents")}
                collection={documents}
                files={drafts.documentFiles}
                onFilesChange={(files) => updateDraft("documentFiles", files)}
                onUpload={handleDocuments}
                onRemove={handleRemoveDocuments}
              />
            </Suspense>
          </LoadBoundary>
        </div>
      ) : null}

      {activeSection === "ask" ? (
        <div className="section-stack" id="ask-workspace" aria-busy={mutationBusy || undefined}>
          {workspace ? (
            <ConsentPanel
              view={consent.view}
              busy={busy}
              pending={isActive("consent") ? "accept" : isActive("consent_withdrawal") ? "withdraw" : null}
              onAccept={handleAcceptConsent}
              onWithdraw={() => void handleWithdrawConsent()}
              onRetry={() => void consent.refresh()}
            />
          ) : null}
          {workspace ? (
            <ConversationPanel
              workspace={workspace}
              consentGate={questionGate(consent.view, workspace)}
              messages={messages}
              localEntry={localEntry}
              busy={busy}
              asking={isActive("conversation")}
              questionUnconfirmed={questionUnconfirmed !== null}
              onRecheckQuestion={() => void recheckQuestion()}
              approvalUnconfirmed={approvalUnconfirmed}
              onRecheckApproval={() => void recheckApproval()}
              hasContext={dataset?.status === "ready" || documents !== null}
              demo={{
                dataReady:
                  dataset?.filename === DEMO_DATA_FILENAME && dataset.status === "ready",
                policyReady: documents?.filenames.includes(DEMO_POLICY_FILENAME) ?? false,
              }}
              question={drafts.question}
              requireSqlApproval={drafts.requireSqlApproval}
              approvalDrafts={drafts.approvals}
              onQuestionChange={(question) => updateDraft("question", question)}
              onRequireSqlApprovalChange={(required) => updateDraft("requireSqlApproval", required)}
              onApprovalDraftChange={(messageId, draft) =>
                updateDraft("approvals", (current) => ({ ...current, [messageId]: draft }))
              }
              onAsk={handleQuestion}
              onApproval={handleApproval}
              onExport={handleResultExport}
              investigationMessageId={investigationProposal?.id ?? null}
              investigationPanel={
                investigationProposal?.proposal ? (
                  <LoadBoundary fallback={<LoadFailure what="The investigation controls" />}>
                    <Suspense fallback={<p className="field-hint" role="status">Loading investigation controls...</p>}>
                      <InvestigationPanel
                        proposal={investigationProposal.proposal}
                        availability={investigation.availability}
                        investigation={investigation.investigation}
                        sqlWave={investigation.sqlWave}
                        command={investigation.command}
                        unconfirmed={investigation.unconfirmed}
                        cancellation={investigation.cancellation}
                        error={investigation.error}
                        job={investigation.job}
                        busy={busy}
                        startBlockedReason={consentGateReason(investigationGate(consent.view, workspace))}
                        onStart={() => void investigation.start()}
                        onApprove={() => void handleInvestigationPlanDecision("approve")}
                        onReject={() => void handleInvestigationPlanDecision("reject")}
                        onCancel={() => void handleInvestigationCancel()}
                        onCheckServerState={() => void investigation.checkServerState()}
                        onRefreshJob={investigation.refreshJob}
                        onSubmitSqlWave={(decision) => void investigation.submitSqlWave(decision)}
                        onAnnounce={announce}
                        beginDownload={() => begin("download")}
                      />
                    </Suspense>
                  </LoadBoundary>
                ) : null
              }
            />
          ) : (
            <section className="empty-workspace-state"><h2>Workspace unavailable</h2><p>Retry workspace initialization before asking a question.</p></section>
          )}
        </div>
      ) : null}
    </WorkbenchShell>
  );
}
