"""Durable plan-approval checkpoints: keyed store and strict JSON envelope (INV-12, #275).

ADR 0025 decisions 5 and 6 (owner decisions D1 and D2):

- **D1, keyed store.** Checkpoints live in an ``investigation_checkpoints`` table of the
  workspace's ``investigations.db``, opened only through ``src.storage.keyed_sqlite`` (SQLCipher,
  key required, no plaintext fallback, nothing converted or replaced on failure). The feature is
  off unless ``INVESTIGATION_DURABLE_CHECKPOINTS`` is set, and then startup refuses without
  ``APP_ENCRYPTION_KEY`` (``Settings.validate_investigation_checkpoint_configuration``).
- **D2, envelope.** A checkpoint is canonical JSON only (never LangGraph msgpack or pickle): the
  binding fields, the fully revalidated investigation state, the validated review inputs, and the
  closed planning usage. Every review input is required, so an omitted field is distinguishable
  from a present empty one. The binding digest is SHA-256 over the canonical bytes; it detects a
  swap or mismatch, not an attacker who holds the key (SQLCipher's page HMAC protects at rest).

Nothing here restores a record, re-occupies an approval slot, or authorizes work. ``decode``
returns validated data only; the trusted restorer (D3) decides what, if anything, it may do with
it. Every failure is a ``CheckpointError`` carrying a fixed code, never content, a path, or a key.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, Strict, ValidationError

from packages.investigation import BudgetUsage, InvestigationProposal, InvestigationStatus
from packages.investigation.approval import PendingPlanApproval
from packages.investigation.contracts import FieldName
from packages.investigation.planning import MAX_SCHEMA_FIELDS, LogicalType
from packages.investigation.state import (
    Digest,
    Identifier,
    InvestigationStateError,
    InvestigationStateView,
    plan_digest,
    restore_state,
)
from src.storage.keyed_sqlite import KeyedStoreError, connect_keyed

CHECKPOINT_SCHEMA_VERSION = 1
# A checkpoint holds one bounded plan and its review; anything larger is refused unread.
MAX_CHECKPOINT_BYTES = 1_048_576
CHECKPOINT_TABLE = "investigation_checkpoints"
_SHA256 = re.compile(r"[0-9a-f]{64}")

CheckpointErrorCode = Literal[
    "checkpoint_too_large",
    "checkpoint_not_json",
    "checkpoint_not_canonical",
    "schema_unsupported",
    "envelope_invalid",
    "review_incomplete",
    "state_invalid",
    "state_not_awaiting_plan_approval",
    "usage_not_closed",
    "review_mismatch",
    "binding_mismatch",
    "digest_mismatch",
    "store_unavailable",
    "checkpoint_missing",
]


class CheckpointError(RuntimeError):
    """A checkpoint could not be written, read, or trusted. The message is the code alone."""

    def __init__(self, code: CheckpointErrorCode) -> None:
        super().__init__(code)
        self.code: CheckpointErrorCode = code


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


Sequence = Annotated[int, Strict(), Field(ge=1)]


class CheckpointBinding(_Strict):
    """The record fields a checkpoint is bound to (ADR 0025 decision 3). Content-free."""

    tenant_id: Identifier
    workspace_id: Identifier
    investigation_id: Identifier
    conversation_id: Identifier
    state_version: Literal[1]
    plan_digest: Digest
    authority_epoch: Annotated[int, Strict(), Field(ge=0)]
    expires_at: AwareDatetime
    sequence: Sequence


class CheckpointSchemaField(_Strict):
    """One confirmed schema field the plan was proposed against: name and type, no description."""

    name: FieldName
    logical_type: LogicalType


class CheckpointReview(_Strict):
    """Validated inputs that reconstruct the original approval review (D2).

    No field has a default: omitting one is an incomplete review, never an empty one. Model text
    (missing information) is display-only and grants nothing.
    """

    proposal: InvestigationProposal
    missing_information: tuple[Annotated[str, Field(min_length=1, max_length=300)], ...]
    pending_approval: PendingPlanApproval
    planning_consent_recipients: tuple[Annotated[str, Field(min_length=1, max_length=64)], ...]
    # D3: the reviewed schema binds the restored source; a changed workspace schema refuses it.
    schema_fields: tuple[CheckpointSchemaField, ...] = Field(max_length=MAX_SCHEMA_FIELDS)

    @property
    def schema_pairs(self) -> tuple[tuple[str, str], ...]:
        """The reviewed schema as ``InvestigationProposalRun.schema_fields`` reports it."""
        return tuple((field.name, field.logical_type) for field in self.schema_fields)


class _Envelope(_Strict):
    schema_version: Literal[1]
    binding: CheckpointBinding
    review: CheckpointReview
    planning_usage: BudgetUsage
    state: dict[str, Any]


class CheckpointContent(BaseModel):
    """What a checkpoint decodes to after every check passed. Display and binding data only."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    binding: CheckpointBinding
    review: CheckpointReview
    planning_usage: BudgetUsage
    state: InvestigationStateView


def _canonical(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def checkpoint_digest(data: bytes) -> str:
    """SHA-256 of the stored canonical bytes: what the content-free metadata publishes."""
    return hashlib.sha256(data).hexdigest()


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _reject_constant(_: str) -> None:
    raise ValueError("non-finite number")


def encode_checkpoint(
    *,
    binding: CheckpointBinding,
    review: CheckpointReview,
    planning_usage: BudgetUsage,
    state: dict[str, Any],
) -> bytes:
    """Canonical JSON bytes for a checkpoint, refused unless ``decode_checkpoint`` accepts them.

    Encoding validates exactly as decoding does, so no writer can publish a checkpoint that a
    restore would later have to refuse.
    """
    envelope = {
        "schema_version": CHECKPOINT_SCHEMA_VERSION,
        "binding": binding.model_dump(mode="json"),
        "review": review.model_dump(mode="json"),
        "planning_usage": planning_usage.model_dump(mode="json"),
        "state": state,
    }
    try:
        data = _canonical(envelope)
    except (TypeError, ValueError):
        raise CheckpointError("checkpoint_not_json") from None
    decode_checkpoint(data, expected_binding=binding, expected_digest=checkpoint_digest(data))
    return data


def _parse(data: bytes) -> dict[str, Any]:
    if len(data) > MAX_CHECKPOINT_BYTES:
        raise CheckpointError("checkpoint_too_large")
    try:
        text = data.decode("utf-8")
        parsed = json.loads(
            text, object_pairs_hook=_reject_duplicates, parse_constant=_reject_constant
        )
    except (UnicodeDecodeError, ValueError):
        raise CheckpointError("checkpoint_not_json") from None
    if not isinstance(parsed, dict):
        raise CheckpointError("envelope_invalid")
    if _canonical(parsed) != data:
        raise CheckpointError("checkpoint_not_canonical")
    if (
        parsed.get("schema_version") != CHECKPOINT_SCHEMA_VERSION
        or type(parsed.get("schema_version")) is not int
    ):
        raise CheckpointError("schema_unsupported")
    return parsed


def _validate(parsed: dict[str, Any]) -> _Envelope:
    review = parsed.get("review")
    if isinstance(review, dict):
        try:
            CheckpointReview.model_validate_json(_canonical(review))
        except ValidationError:
            raise CheckpointError("review_incomplete") from None
    try:
        return _Envelope.model_validate_json(_canonical(parsed))
    except ValidationError:
        raise CheckpointError("envelope_invalid") from None


def _check_consistency(envelope: _Envelope) -> InvestigationStateView:
    binding, review, usage = envelope.binding, envelope.review, envelope.planning_usage
    try:
        state = restore_state(envelope.state)
    except InvestigationStateError:
        raise CheckpointError("state_invalid") from None
    if state.status is not InvestigationStatus.AWAITING_PLAN_APPROVAL:
        raise CheckpointError("state_not_awaiting_plan_approval")
    if usage.closed_reason != "completed" or usage.outstanding_reservations:
        raise CheckpointError("usage_not_closed")
    scope = state.scope
    record = state.proposal_record
    pending = review.pending_approval
    proposal = review.proposal
    if (
        scope is None
        or state.plan is None
        or record is None
        or (scope.tenant_id, scope.workspace_id, scope.investigation_id)
        != (binding.tenant_id, binding.workspace_id, binding.investigation_id)
        or state.state_version != binding.state_version
        or plan_digest(state.plan) != binding.plan_digest
        or record.plan_digest != binding.plan_digest
        or record.planning_usage != usage
    ):
        raise CheckpointError("binding_mismatch")
    if (
        pending.scope != scope
        or pending.conversation_id != binding.conversation_id
        or pending.plan_digest != binding.plan_digest
        or pending.authority_epoch != binding.authority_epoch
        or pending.expires_at != binding.expires_at
        or pending.task_count != len(state.plan.tasks)
        or plan_digest(proposal.plan) != binding.plan_digest
        or tuple(proposal.missing_information) != review.missing_information
        or record.cost_estimate != proposal.cost_estimate
        or len({name.casefold() for name, _ in review.schema_pairs}) != len(review.schema_fields)
    ):
        raise CheckpointError("review_mismatch")
    return state


def decode_checkpoint(
    data: bytes, *, expected_binding: CheckpointBinding, expected_digest: str
) -> CheckpointContent:
    """Validate stored bytes against the record's published binding and digest.

    Order: the digest the metadata published, then strict canonical JSON, then the schema, the
    review inputs, the revalidated state, the closed planning usage, and every binding field. A
    matching digest alone establishes neither authenticity nor validity.
    """
    if not hmac.compare_digest(checkpoint_digest(data), expected_digest):
        raise CheckpointError("digest_mismatch")
    return _content(_validate(_parse(data)), expected_binding)


def _content(envelope: _Envelope, expected_binding: CheckpointBinding) -> CheckpointContent:
    if envelope.binding != expected_binding:
        raise CheckpointError("binding_mismatch")
    state = _check_consistency(envelope)
    return CheckpointContent(
        binding=envelope.binding,
        review=envelope.review,
        planning_usage=envelope.planning_usage,
        state=state,
    )


def decode_published(
    data: bytes,
    *,
    expected_digest: str,
    tenant_id: str,
    workspace_id: str,
    investigation_id: str,
    conversation_id: str,
    plan_digest_value: str,
    authority_epoch: int,
    sequence: int,
) -> CheckpointContent:
    """``decode_checkpoint`` against a record's published digest and its own binding fields.

    The metadata record holds no approval deadline: the digest it published covers the stored
    bytes, so once the digest matches, the ``expires_at`` inside is the one that was published,
    and every other binding field must equal the record's.
    """
    if not hmac.compare_digest(checkpoint_digest(data), expected_digest):
        raise CheckpointError("digest_mismatch")
    envelope = _validate(_parse(data))
    try:
        expected = CheckpointBinding(
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            investigation_id=investigation_id,
            conversation_id=conversation_id,
            state_version=1,
            plan_digest=plan_digest_value,
            authority_epoch=authority_epoch,
            expires_at=envelope.binding.expires_at,
            sequence=sequence,
        )
    except ValidationError:
        raise CheckpointError("binding_mismatch") from None
    return _content(envelope, expected)


class InvestigationCheckpointStore:
    """Encrypted checkpoint rows in one workspace's ``investigations.db`` (D1).

    Opened only with the key, through ``connect_keyed``: a missing or wrong key, a plaintext or
    corrupt file, or a missing SQLCipher driver is ``store_unavailable`` and leaves the file as it
    was. Publication order and retirement against the content-free metadata are D4.
    """

    def __init__(self, database: Path, *, encryption_key: bytes | None) -> None:
        self._database = Path(database)
        self._key = encryption_key

    @contextmanager
    def _connection(self, *, create: bool) -> Iterator[Any]:
        try:
            connection = connect_keyed(self._database, encryption_key=self._key, create=create)
        except KeyedStoreError:
            raise CheckpointError("store_unavailable") from None
        with closing(connection):
            yield connection

    def _ensure_table(self, connection: Any) -> None:
        connection.execute(
            f"CREATE TABLE IF NOT EXISTS {CHECKPOINT_TABLE} ("
            "investigation_id TEXT NOT NULL, sequence INTEGER NOT NULL, digest TEXT NOT NULL, "
            "payload BLOB NOT NULL, PRIMARY KEY (investigation_id, sequence))"
        )

    def write(self, binding: CheckpointBinding, data: bytes) -> str:
        """Commit encrypted content for ``binding``; return the digest the metadata will publish.

        A sequence is written once: a second write of the same sequence is refused, so an older
        checkpoint can never be overwritten into place.
        """
        digest = checkpoint_digest(data)
        decode_checkpoint(data, expected_binding=binding, expected_digest=digest)
        with self._connection(create=True) as connection:
            try:
                self._ensure_table(connection)
                connection.execute(
                    f"INSERT INTO {CHECKPOINT_TABLE} (investigation_id, sequence, digest, payload) "
                    "VALUES (?, ?, ?, ?)",
                    (binding.investigation_id, binding.sequence, digest, data),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise CheckpointError("store_unavailable") from None
        return digest

    def read(self, binding: CheckpointBinding, expected_digest: str) -> CheckpointContent:
        """Read and fully validate the checkpoint the metadata names; never repairs anything."""
        return decode_checkpoint(
            self.load(binding.investigation_id, binding.sequence),
            expected_binding=binding,
            expected_digest=expected_digest,
        )

    def load(self, investigation_id: str, sequence: int) -> bytes:
        """Validate the encrypted row's digest before handing its bytes to the envelope decoder."""
        with self._connection(create=False) as connection:
            try:
                row = connection.execute(
                    f"SELECT digest, payload FROM {CHECKPOINT_TABLE} "
                    "WHERE investigation_id = ? AND sequence = ?",
                    (investigation_id, sequence),
                ).fetchone()
            except Exception:
                raise CheckpointError("store_unavailable") from None
        if row is None:
            raise CheckpointError("checkpoint_missing")
        digest, payload = row
        if type(payload) is not bytes:
            raise CheckpointError("envelope_invalid")
        if len(payload) > MAX_CHECKPOINT_BYTES:
            raise CheckpointError("checkpoint_too_large")
        if (
            type(digest) is not str
            or _SHA256.fullmatch(digest) is None
            or not hmac.compare_digest(digest, checkpoint_digest(payload))
        ):
            raise CheckpointError("digest_mismatch")
        return payload

    def remove(self, investigation_id: str) -> int:
        """Delete every checkpoint row of one investigation; return how many were removed."""
        with self._connection(create=False) as connection:
            try:
                if not self._has_table(connection):
                    return 0
                cursor = connection.execute(
                    f"DELETE FROM {CHECKPOINT_TABLE} WHERE investigation_id = ?",
                    (investigation_id,),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise CheckpointError("store_unavailable") from None
        return int(cursor.rowcount)

    def prune_orphans(self, keep: set[tuple[str, int]]) -> None:
        """Sweep one workspace after startup durably settles all published checkpoint metadata."""
        with self._connection(create=False) as connection:
            try:
                if not self._has_table(connection):
                    return
                keys = connection.execute(
                    f"SELECT investigation_id, sequence FROM {CHECKPOINT_TABLE}"
                ).fetchall()
                connection.executemany(
                    f"DELETE FROM {CHECKPOINT_TABLE} WHERE investigation_id = ? AND sequence = ?",
                    (key for key in keys if key not in keep),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise CheckpointError("store_unavailable") from None

    @staticmethod
    def _has_table(connection: Any) -> bool:
        return (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (CHECKPOINT_TABLE,),
            ).fetchone()
            is not None
        )


__all__ = [
    "CHECKPOINT_SCHEMA_VERSION",
    "CHECKPOINT_TABLE",
    "MAX_CHECKPOINT_BYTES",
    "CheckpointBinding",
    "CheckpointContent",
    "CheckpointError",
    "CheckpointErrorCode",
    "CheckpointReview",
    "InvestigationCheckpointStore",
    "checkpoint_digest",
    "decode_checkpoint",
    "decode_published",
    "encode_checkpoint",
]
