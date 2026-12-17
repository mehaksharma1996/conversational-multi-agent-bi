/** The owner-approved sentence for a legacy index (SEC-2 S4, contract section 11). The API's
 * `legacy_index_requires_reupload` refusal carries the same text. */
export const LEGACY_INDEX_MESSAGE =
  "These documents were indexed by a retired search backend. Upload the PDFs again to search them.";

/** Shown for an index that failed closed after a restart (`unavailable`); never the legacy text. */
export const UNAVAILABLE_INDEX_MESSAGE = "The search index for these documents cannot be used.";
