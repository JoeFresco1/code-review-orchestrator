"""Bounded, deterministic location grounding for candidate findings (FR-010).

Grounding runs before adversarial verification.  It answers one question: does a
candidate cite a repository-relative text file and an ordered line range that
actually exists inside that file at the pinned revision?

Pinned-source contract
----------------------
This module never touches a working tree.  Callers inject a read-only source
callback::

    def read_source(path: str) -> bytes: ...

``path`` is always a validated repository-relative POSIX path.  The callback must
resolve it against the pinned revision/tree (for example ``git show`` output
captured earlier, an in-memory snapshot, or another pinned reader).  It must
never be handed an absolute path, a drive path, or traversal: those are rejected
before the callback is invoked, so a model-supplied path cannot escape the
repository root through this API.

Missing content is signalled by ``FileNotFoundError`` (or ``KeyError`` from a
mapping-backed fake); binary content is NUL-containing bytes; non-text content is
invalid UTF-8.  Any other callback failure is reported as a
:class:`GroundingReadError` and is *not* treated as proof that the file does not
exist.  Callers must fail, retry, or record a coverage gap for read errors rather
than emitting a finding or silently accepting one.

Counting
--------
Every rejected candidate gets exactly one :class:`RejectionRecord` with
``stage="grounding"`` and a concrete rationale.  ``disprovenCandidatesCount``
follows the literal FR-015 wording and includes grounding rejections; callers
add verifier rejections to the same report counter.  Read errors are reported
separately and are not counted as rejections because grounding could not reach a
decision.

This module is pure, deterministic Python: no model calls, git subprocesses,
filesystem access, or persistence.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Final

__all__ = [
    "GroundingReadError",
    "GroundingResult",
    "PinnedSource",
    "RejectionRecord",
    "ground_candidate",
    "ground_candidates",
]

PinnedSource = Callable[[str], bytes]

_STAGE: Final[str] = "grounding"
_MISSING: Final[object] = object()


@dataclass(frozen=True, slots=True)
class RejectionRecord:
    """One candidate rejected before verification.

    The candidate is not modified; this record is the retained rationale for the
    drop.  ``stage`` distinguishes grounding drops from verifier drops in the
    run's rejection ledger.
    """

    candidateId: str
    code: str
    rationale: str
    stage: str = _STAGE

    @property
    def candidate_id(self) -> str:
        """Snake-case alias for ``candidateId``."""

        return self.candidateId

    @property
    def reason(self) -> str:
        """Alias for ``rationale``."""

        return self.rationale


@dataclass(frozen=True, slots=True)
class GroundingReadError:
    """A pinned-source read or infrastructure failure, not a grounded rejection.

    The candidate remains undecided.  A caller must not convert this record into
    "file does not exist" or into an accepted finding.
    """

    candidateId: str
    path: str
    errorType: str
    rationale: str
    code: str = "source_read_error"

    @property
    def candidate_id(self) -> str:
        """Snake-case alias for ``candidateId``."""

        return self.candidateId

    @property
    def error_type(self) -> str:
        """Snake-case alias for ``errorType``."""

        return self.errorType


@dataclass(frozen=True, slots=True)
class GroundingResult[CandidateT]:
    """Structured outcome of grounding one candidate set.

    ``accepted`` contains the original candidate objects, unchanged and in input
    order.  ``rejected`` contains one rationale per grounded drop.  ``read_errors``
    contains source/infrastructure failures; when it is non-empty, grounding did
    not reach a decision for those candidates and the caller must not treat the
    result as complete.
    """

    accepted: tuple[CandidateT, ...]
    rejected: tuple[RejectionRecord, ...]
    read_errors: tuple[GroundingReadError, ...]

    @property
    def accepted_count(self) -> int:
        """Number of candidates that passed grounding."""

        return len(self.accepted)

    @property
    def rejected_count(self) -> int:
        """Number of candidates rejected at the grounding stage."""

        return len(self.rejected)

    @property
    def rejection_count(self) -> int:
        """Alias for :attr:`rejected_count`."""

        return len(self.rejected)

    @property
    def rejections(self) -> tuple[RejectionRecord, ...]:
        """Alias for :attr:`rejected`."""

        return self.rejected

    @property
    def disproven_candidates_count(self) -> int:
        """FR-015 count contribution: every grounding drop is a drop."""

        return len(self.rejected)

    @property
    def disprovenCandidatesCount(self) -> int:
        """Contract-spelled alias for :attr:`disproven_candidates_count`."""

        return len(self.rejected)

    @property
    def read_error_count(self) -> int:
        """Number of candidates left undecided by a source failure."""

        return len(self.read_errors)

    @property
    def is_complete(self) -> bool:
        """Whether every input candidate reached accept/reject."""

        return not self.read_errors


def ground_candidate[CandidateT](
    candidate: CandidateT,
    read_source: PinnedSource,
    *,
    index: int = 0,
) -> GroundingResult[CandidateT]:
    """Ground one candidate, returning a one-candidate :class:`GroundingResult`.

    ``index`` is only used to synthesize a stable record id when the candidate
    itself has no non-empty string ``id``.
    """

    return ground_candidates((candidate,), read_source, index_start=index)


def ground_candidates[CandidateT](
    candidates: Iterable[CandidateT],
    read_source: PinnedSource,
    *,
    index_start: int = 0,
) -> GroundingResult[CandidateT]:
    """Ground candidates against a pinned, read-only source.

    A candidate may be a mapping (the model-output shape) or an object exposing
    ``location.filePath`` / ``location.startLine`` / ``location.endLine`` such as
    the strict :class:`code_review_engine.schemas.CandidateFinding`.

    Raises:
        TypeError: ``read_source`` is not callable, or ``index_start`` is not an
            integer.  Malformed candidates are rejected, not raised.
    """

    if not callable(read_source):
        raise TypeError("read_source must be a callable returning pinned file bytes")
    if type(index_start) is not int or index_start < 0:
        raise ValueError("index_start must be a non-negative integer")

    accepted: list[CandidateT] = []
    rejected: list[RejectionRecord] = []
    read_errors: list[GroundingReadError] = []

    for offset, candidate in enumerate(candidates):
        candidate_id = _candidate_id(candidate, index_start + offset)
        outcome = _evaluate(candidate, candidate_id, read_source)
        if isinstance(outcome, RejectionRecord):
            rejected.append(outcome)
        elif isinstance(outcome, GroundingReadError):
            read_errors.append(outcome)
        else:
            accepted.append(candidate)

    return GroundingResult(
        accepted=tuple(accepted),
        rejected=tuple(rejected),
        read_errors=tuple(read_errors),
    )


def _evaluate(
    candidate: object,
    candidate_id: str,
    read_source: PinnedSource,
) -> RejectionRecord | GroundingReadError | None:
    """Return ``None`` for an accepted candidate, else a structured record."""

    location = _field(candidate, "location")
    if location is _MISSING or location is None:
        return _reject(
            candidate_id,
            "invalid_location",
            "candidate has no 'location' object with filePath/startLine/endLine",
        )

    raw_path = _field(location, "filePath")
    start_value = _field(location, "startLine")
    end_value = _field(location, "endLine")
    if raw_path is _MISSING or start_value is _MISSING or end_value is _MISSING:
        return _reject(
            candidate_id,
            "invalid_location",
            "candidate location must provide filePath, startLine and endLine",
        )

    try:
        path = _relative_path(raw_path)
    except _PathRejection as exc:
        return _reject(candidate_id, exc.code, exc.rationale)

    if type(start_value) is not int or type(end_value) is not int:
        return _reject(
            candidate_id,
            "invalid_line_range",
            f"startLine and endLine must be integers, got {type(start_value).__name__} "
            f"and {type(end_value).__name__} for {path!r}",
        )
    start_line = start_value
    end_line = end_value

    if start_line < 1:
        return _reject(
            candidate_id,
            "invalid_line_range",
            f"startLine must be at least 1, got {start_line} for {path!r}",
        )
    if end_line < start_line:
        return _reject(
            candidate_id,
            "invalid_line_range",
            f"endLine ({end_line}) must be greater than or equal to startLine "
            f"({start_line}) for {path!r}",
        )

    payload = _read_source(read_source, candidate_id, path)
    if isinstance(payload, (RejectionRecord, GroundingReadError)):
        return payload

    try:
        text = _decode_text(payload, path)
    except _TextRejection as exc:
        return _reject(candidate_id, exc.code, exc.rationale)

    line_count = _count_lines(text)
    if end_line > line_count:
        if line_count == 0:
            detail = "the file is empty (0 lines)"
        else:
            detail = f"the file has {line_count} line{'s' if line_count != 1 else ''}"
        return _reject(
            candidate_id,
            "line_out_of_range",
            f"line range {start_line}-{end_line} is outside {path!r}: {detail}",
        )

    return None


class _PathRejection(Exception):
    """Internal signal carrying a rejection code and concrete rationale."""

    def __init__(self, code: str, rationale: str) -> None:
        super().__init__(rationale)
        self.code = code
        self.rationale = rationale


class _TextRejection(Exception):
    """Internal signal for non-text pinned content."""

    def __init__(self, code: str, rationale: str) -> None:
        super().__init__(rationale)
        self.code = code
        self.rationale = rationale


def _field(container: object, name: str) -> object:
    if isinstance(container, Mapping):
        return container.get(name, _MISSING)
    return getattr(container, name, _MISSING)


def _candidate_id(candidate: object, index: int) -> str:
    value = _field(candidate, "id")
    if isinstance(value, str) and value.strip():
        return value
    return f"candidate-{index}"


def _reject(candidate_id: str, code: str, rationale: str) -> RejectionRecord:
    return RejectionRecord(candidateId=candidate_id, code=code, rationale=rationale)


def _relative_path(value: object) -> str:
    """Validate and normalize a model-supplied repository-relative file path."""

    if not isinstance(value, str):
        raise _PathRejection(
            "invalid_path",
            f"filePath must be a string, got {type(value).__name__}",
        )
    if not value.strip():
        raise _PathRejection("invalid_path", f"filePath must not be blank: {value!r}")
    if value != value.strip():
        raise _PathRejection(
            "invalid_path",
            f"filePath must not have surrounding whitespace: {value!r}",
        )
    if "\x00" in value:
        raise _PathRejection("invalid_path", f"filePath must not contain NUL bytes: {value!r}")

    if value.startswith(("/", "\\")):
        raise _PathRejection(
            "absolute_path",
            f"absolute and UNC paths are not repository-relative: {value!r}",
        )
    if _is_drive_path(value):
        raise _PathRejection(
            "drive_path",
            f"drive-qualified paths are not repository-relative: {value!r}",
        )
    if ":" in value:
        raise _PathRejection(
            "invalid_path",
            f"colon characters (drive/alternate-data-stream forms) are not allowed: {value!r}",
        )

    parts: list[str] = []
    for part in value.replace("\\", "/").split("/"):
        # Windows strips trailing spaces/dots per component.  Reject a component
        # that is, or can normalize into, the parent-directory marker.
        if part.rstrip(" ") == ".." or part.rstrip(" .") == "..":
            raise _PathRejection(
                "path_traversal",
                f"parent-directory traversal ('..') is not allowed: {value!r}",
            )
        if part in {"", "."}:
            continue
        if not part.rstrip(" ."):
            raise _PathRejection(
                "invalid_path",
                f"path component normalizes away on some platforms: {part!r}",
            )
        parts.append(part)

    if not parts:
        raise _PathRejection(
            "invalid_path",
            f"filePath does not name a repository file: {value!r}",
        )
    return "/".join(parts)


def _is_drive_path(value: str) -> bool:
    return len(value) >= 2 and value[1] == ":" and value[0].isalpha()


def _read_source(
    read_source: PinnedSource,
    candidate_id: str,
    path: str,
) -> bytes | RejectionRecord | GroundingReadError:
    """Read pinned bytes, distinguishing absent content from read failures."""

    try:
        payload = read_source(path)
    except FileNotFoundError as exc:
        return _reject(
            candidate_id,
            "nonexistent_path",
            f"file does not exist at the pinned revision: {path!r} ({exc})",
        )
    except KeyError as exc:
        return _reject(
            candidate_id,
            "nonexistent_path",
            f"file does not exist at the pinned revision: {path!r} ({exc})",
        )
    except (IsADirectoryError, NotADirectoryError) as exc:
        return _reject(
            candidate_id,
            "not_a_file",
            f"path is not a regular file at the pinned revision: {path!r} ({exc})",
        )
    except UnicodeDecodeError as exc:
        return _reject(
            candidate_id,
            "non_text_file",
            f"file at {path!r} is not valid UTF-8 text: {exc}",
        )
    except Exception as exc:  # noqa: BLE001 - infrastructure errors are reported, not hidden
        return GroundingReadError(
            candidateId=candidate_id,
            path=path,
            errorType=type(exc).__name__,
            rationale=(
                f"could not read {path!r} from the pinned revision: {type(exc).__name__}: {exc}"
            ),
        )

    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, (bytearray, memoryview)):
        return bytes(payload)
    return GroundingReadError(
        candidateId=candidate_id,
        path=path,
        errorType="InvalidSourceResult",
        code="invalid_source_result",
        rationale=(f"pinned source returned {type(payload).__name__} for {path!r}; expected bytes"),
    )


def _decode_text(payload: bytes, path: str) -> str:
    if b"\x00" in payload:
        raise _TextRejection(
            "binary_file",
            f"file is binary (contains NUL bytes): {path!r}",
        )
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _TextRejection(
            "non_text_file",
            f"file is not valid UTF-8 text: {path!r} ({exc})",
        ) from exc
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _count_lines(text: str) -> int:
    """Count physical text lines, matching editor line numbering.

    An empty file has zero lines.  A trailing newline terminates the last line
    rather than creating a phantom extra line.  UTF-8 multibyte characters do not
    affect the count because counting happens after decoding.
    """

    if not text:
        return 0
    return text.count("\n") + (0 if text.endswith("\n") else 1)
