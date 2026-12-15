"""Embedding helpers for document retrieval."""

from __future__ import annotations

import os
from typing import Any, Final, Protocol, TypeGuard

import numpy as np
import numpy.typing as npt

DEFAULT_EMBEDDING_MODEL = "all-MiniLM-L6-v2"
# Pinned to the "main" commit on huggingface.co/sentence-transformers/all-MiniLM-L6-v2
# as of 2026-09-28, verified via the Hub API. Pinning an immutable revision (rather
# than a mutable branch name) means the model can't silently change out from under
# already-computed embeddings and vector indexes.
DEFAULT_EMBEDDING_MODEL_REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"


class EmbeddingError(RuntimeError):
    """Raised when embeddings cannot be generated."""


class TextEmbedder(Protocol):
    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        """Embed text strings into numeric vectors."""


class ArrayTextEmbedder(TextEmbedder, Protocol):
    """An embedder that can also return one ``(len(texts), dimensions)`` array (SEC-2 S3).

    It is an opt-in extension of ``TextEmbedder``, never a replacement: ``embed_texts`` must
    return the same numbers as Python floats, so list-only consumers (Chroma, pgvector) keep
    working. ``array_native`` must be the literal ``True``; a test double whose every attribute
    exists (``MagicMock``) therefore stays on the list path.

    Contract for ``embed_array`` (structural checks in ``validate_embedding_batch``):

    * the result is exactly ``numpy.ndarray`` (no subclass, no masked array), two-dimensional,
      with one row per input text;
    * its dtype is IEEE float16, float32 or float64, either byte order (every one widens to float64
      exactly);
    * any contiguity, writability and ownership is accepted, because the consumer copies the
      result before it is used, so mutating the array afterwards, from any thread, cannot change
      anything validated, stored or cached;
    * finiteness and dimensions are checked by the consumer exactly as for lists.
    """

    array_native: bool

    def embed_array(self, texts: list[str]) -> npt.NDArray[Any]:
        """Embed text strings into a two-dimensional floating-point array."""


#: Floating dtypes that widen to float64 without rounding.
_EXACT_FLOAT_SIZES: Final = frozenset({2, 4, 8})


def is_array_native(embedder: object) -> TypeGuard[ArrayTextEmbedder]:
    """Whether ``embedder`` has opted into ``ArrayTextEmbedder`` (``array_native is True``)."""
    return getattr(embedder, "array_native", False) is True and callable(
        getattr(embedder, "embed_array", None)
    )


def embedding_matrix(
    embedder: ArrayTextEmbedder,
    texts: list[str],
    *,
    count_error: str = "Embedding count did not match the number of inputs.",
) -> npt.NDArray[Any]:
    """Call ``embed_array`` and return a validated, owned, C-contiguous copy of its result.

    The copy keeps the returned dtype (widening happens once, in the consumer). The check is
    structural only: values are checked for finiteness where lists are, so both paths reject
    the same inputs with the same messages.
    """
    result = embedder.embed_array(texts)
    validate_embedding_batch(result, len(texts), count_error)
    owned: npt.NDArray[Any] = np.array(result, dtype=result.dtype.newbyteorder("="), order="C")
    return owned


def validate_embedding_batch(result: npt.NDArray[Any], rows: int, count_error: str) -> None:
    """Check provider output before copying it immediately into consumer-owned storage."""
    if type(result) is not np.ndarray:
        raise ValueError("The embedder must return a NumPy array.")
    if result.dtype.kind != "f" or result.dtype.itemsize not in _EXACT_FLOAT_SIZES:
        raise ValueError("Embeddings must be a float16, float32 or float64 array.")
    if result.ndim != 2:
        raise ValueError("Embeddings must form a two-dimensional array.")
    if result.shape[0] != rows:
        raise ValueError(count_error)


class SentenceTransformerEmbedder:
    """Sentence Transformers embedding wrapper.

    model_name may be a Hugging Face Hub model id (pinned to revision) or a
    local directory path to a preloaded/offline model, in which case
    revision is ignored. Setting the standard HF_HUB_OFFLINE=1 environment
    variable forces fully offline operation (failing fast rather than
    reaching the network) once a model has been cached locally once.
    """

    def __init__(
        self,
        model_name: str = DEFAULT_EMBEDDING_MODEL,
        revision: str | None = None,
    ) -> None:
        self.model_name = model_name
        self.revision = self._resolve_revision(model_name, revision)
        self._model = None

    @staticmethod
    def _resolve_revision(model_name: str, revision: str | None) -> str | None:
        if os.path.isdir(model_name):
            return None
        if revision is not None:
            return revision
        if model_name == DEFAULT_EMBEDDING_MODEL:
            # The pinned hash is specific to this model; only apply it when
            # the default model is actually in use.
            return DEFAULT_EMBEDDING_MODEL_REVISION
        return None

    #: ``model.encode`` already produces one float32 array; ``embed_array`` hands it over as is.
    array_native = True

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        vectors: list[list[float]] = self.embed_array(texts).tolist()
        return vectors

    def embed_array(self, texts: list[str]) -> npt.NDArray[Any]:
        if not texts:
            return np.empty((0, 0), dtype=np.float32)
        try:
            model = self._get_model()
            embeddings = model.encode(texts, convert_to_numpy=True)
        except Exception as exc:
            raise EmbeddingError(
                f"Could not generate embeddings with {self.model_name}: {exc}"
            ) from exc
        return np.asarray(embeddings)

    def _get_model(self):
        if self._model is None:
            from sentence_transformers import SentenceTransformer

            self._model = SentenceTransformer(self.model_name, revision=self.revision)
        return self._model
