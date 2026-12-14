"""Bind one sequential question or investigation to its retrieved evidence generation."""

from src.agents.rag_agent import RAGAgentError
from src.documents.retriever import DocumentRetriever, RetrievalResult


class DispatchRetriever:
    """Keep the first generation supplying evidence across retries and subsequent calls."""

    def __init__(self, retriever: DocumentRetriever) -> None:
        self._retriever = retriever
        self._generation: int | None = None

    def retrieve(self, question: str, top_k: int = 4) -> RetrievalResult:
        result = self._retriever.retrieve(question=question, top_k=top_k)
        if result.chunks and callable(getattr(self._retriever.store, "current_generation", None)):
            if type(result.generation) is not int:
                raise RAGAgentError("Document generation could not be verified.")
            if self._generation is None:
                self._generation = result.generation
            elif self._generation != result.generation:
                raise RAGAgentError("Document generation changed.", generation_conflict=True)
        return result

    def is_current(self) -> bool:
        if self._generation is None:
            return True
        current = getattr(self._retriever.store, "current_generation", None)
        return callable(current) and current() == self._generation
