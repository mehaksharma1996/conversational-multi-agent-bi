"""Bind one sequential question or investigation to its retrieved evidence generation."""

from collections.abc import Callable

from src.agents.rag_agent import RAGAgentError
from src.documents.retriever import DocumentRetriever, RetrievalResult


class DispatchRetriever:
    """Keep the first generation supplying evidence across retries and subsequent calls.

    ``version`` is the workspace's document-change version (``None`` while a replacement runs).
    It is read before each retrieval, so a replacement that starts during the retrieval is seen
    at dispatch. It covers a replacement before the old collection is unregistered, including on
    backends without an index generation (pgvector), and a resumed SQL approval whose criteria
    were retrieved by an earlier request (#262).
    """

    def __init__(
        self,
        retriever: DocumentRetriever,
        version: Callable[[], int | None] | None = None,
    ) -> None:
        self._retriever = retriever
        self._version = version
        self._generation: int | None = None
        self._pinned_version: int | None = None
        self._pinned = False

    def retrieve(self, question: str, top_k: int = 4) -> RetrievalResult:
        before = self._version() if self._version is not None else None
        if self._version is not None and before is None:
            raise RAGAgentError("Document generation changed.", generation_conflict=True)
        result = self._retriever.retrieve(question=question, top_k=top_k)
        if not result.chunks:
            return result
        if self._pinned and self._pinned_version != before:
            raise RAGAgentError("Document generation changed.", generation_conflict=True)
        self._pinned, self._pinned_version = True, before
        if callable(getattr(self._retriever.store, "current_generation", None)):
            if type(result.generation) is not int:
                raise RAGAgentError("Document generation could not be verified.")
            if self._generation is None:
                self._generation = result.generation
            elif self._generation != result.generation:
                raise RAGAgentError("Document generation changed.", generation_conflict=True)
        return result

    def is_current(self) -> bool:
        if self._version is not None:
            version = self._version()
            if version is None or (self._pinned and version != self._pinned_version):
                return False
        if self._generation is None:
            return True
        current = getattr(self._retriever.store, "current_generation", None)
        return callable(current) and current() == self._generation
