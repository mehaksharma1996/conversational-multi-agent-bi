"""Application commands for bounded PDF extraction and atomic indexing."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path

from src.documents.chunker import chunk_document_pages
from src.documents.embedding import TextEmbedder
from src.documents.embedding_cache import CachingTextEmbedder, EmbeddingVectorCache
from src.documents.index_selection import DocumentIndexStore, open_document_index
from src.documents.reranker import Reranker
from src.documents.retriever import DocumentRetriever
from src.ingestion.pdf_loader import count_pdf_pages, load_pdf_file
from src.utils.hashing import sha256_bytes


@dataclass(frozen=True)
class DocumentPayload:
    filename: str
    payload: bytes


@dataclass(frozen=True)
class IndexDocumentsCommand:
    documents: tuple[DocumentPayload, ...]
    # The backend's own directory (``src.documents.index_selection.index_directory``).
    persist_dir: Path
    embedding_model: str
    max_pages: int
    max_chunks: int
    retrieval_top_k: int
    retrieval_max_distance: float | None
    retrieval_hybrid: bool = True
    # Backend selection (server configuration only). The connection factory holds the DSN privately.
    index_backend: str = "chroma"
    index_scope: str | None = None
    pgvector_connect: Callable[[], object] | None = field(default=None, repr=False)
    pgvector_auto_migrate: bool = False
    cache_tenant_id: str | None = None
    cache_workspace_id: str | None = None
    # SEC-2 S2: the sqlite backend's key and the confidential-production requirement.
    encryption_key: bytes | None = field(default=None, repr=False)
    encryption_required: bool = False
    register_open: Callable[[Callable[[], DocumentIndexStore]], DocumentIndexStore] | None = field(
        default=None, repr=False, compare=False
    )


@dataclass(frozen=True)
class DocumentIndexResult:
    filenames: tuple[str, ...]
    document_hashes: tuple[str, ...]
    page_count: int
    chunk_count: int
    retriever: DocumentRetriever


class DocumentApplicationService:
    def __init__(
        self,
        embedder_factory: Callable[[str], TextEmbedder],
        embedding_cache: EmbeddingVectorCache | None = None,
        cache_observer: Callable[[str, int, int, int], None] | None = None,
        reranker: Reranker | None = None,
    ) -> None:
        self._embedder_factory = embedder_factory
        self._reranker = reranker
        self._embedding_cache = embedding_cache
        self._cache_observer = cache_observer

    def index(self, command: IndexDocumentsCommand) -> DocumentIndexResult:
        if not command.documents:
            raise ValueError("At least one PDF document is required.")

        unique_documents: list[tuple[DocumentPayload, str]] = []
        seen_hashes: set[str] = set()
        for document in command.documents:
            digest = sha256_bytes(document.payload)
            if digest not in seen_hashes:
                seen_hashes.add(digest)
                unique_documents.append((document, digest))

        page_count = sum(
            count_pdf_pages(BytesIO(document.payload), document.filename)
            for document, _ in unique_documents
        )
        if page_count > command.max_pages:
            raise ValueError(f"PDF uploads are limited to {command.max_pages:,} combined pages.")

        loaded = [
            (load_pdf_file(BytesIO(document.payload), document.filename), digest)
            for document, digest in unique_documents
        ]
        chunks = [
            chunk
            for document, digest in loaded
            for chunk in chunk_document_pages(
                document.pages,
                document.filename,
                document_id=digest,
            )
        ]
        if len(chunks) > command.max_chunks:
            raise ValueError(f"Document indexing is limited to {command.max_chunks:,} chunks.")

        store = self._open_store(command)
        try:
            store.replace_chunks(chunks)
        except Exception:
            store.close()
            raise

        retriever = DocumentRetriever(
            store,
            max_distance=command.retrieval_max_distance,
            default_top_k=command.retrieval_top_k,
            hybrid=command.retrieval_hybrid,
            reranker=self._reranker,
        )
        return DocumentIndexResult(
            filenames=tuple(document.filename for document, _ in unique_documents),
            document_hashes=tuple(digest for _, digest in unique_documents),
            page_count=page_count,
            chunk_count=len(chunks),
            retriever=retriever,
        )

    def open_existing(
        self, command: IndexDocumentsCommand, expected_chunk_count: int
    ) -> DocumentRetriever:
        """Reopen a previously built index (after a restart) and verify it is intact.

        ``command.documents`` is ignored. The index must hold exactly ``expected_chunk_count``
        chunks; anything else means it is missing, partial, or from a different build, and the
        caller must discard it rather than answer from it.
        """
        store = self._open_store(command)
        try:
            actual = store.count()
            if actual != expected_chunk_count:
                raise ValueError("The document index does not match its recorded contents.")
        except Exception:
            store.close()
            raise
        return DocumentRetriever(
            store,
            max_distance=command.retrieval_max_distance,
            default_top_k=command.retrieval_top_k,
            hybrid=command.retrieval_hybrid,
            reranker=self._reranker,
        )

    def _open_store(self, command: IndexDocumentsCommand) -> DocumentIndexStore:
        embedder: TextEmbedder = self._embedder_factory(command.embedding_model)
        if (
            self._embedding_cache is not None
            and command.cache_tenant_id is not None
            and command.cache_workspace_id is not None
        ):
            tenant_id = command.cache_tenant_id
            embedder = CachingTextEmbedder(
                embedder,
                self._embedding_cache,
                tenant_id=tenant_id,
                workspace_id=command.cache_workspace_id,
                model_identity=command.embedding_model,
                bind_workspace=True,
                observer=lambda hits, misses, entries: self._observe_cache(
                    tenant_id,
                    hits,
                    misses,
                    entries,
                ),
            )

        def open_store() -> DocumentIndexStore:
            return open_document_index(
                command.index_backend,
                directory=command.persist_dir,
                embedder=embedder,
                embedding_model=command.embedding_model,
                scope=command.index_scope,
                encryption_key=command.encryption_key,
                encryption_required=command.encryption_required,
                pgvector_connect=command.pgvector_connect,
                pgvector_auto_migrate=command.pgvector_auto_migrate,
            )

        return command.register_open(open_store) if command.register_open else open_store()

    def _observe_cache(self, tenant_id: str, hits: int, misses: int, entries: int) -> None:
        if self._cache_observer is not None:
            self._cache_observer(tenant_id, hits, misses, entries)
