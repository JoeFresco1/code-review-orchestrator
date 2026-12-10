"""Deterministic report rendering and atomic artifact publication (FR-019/023).

The module has two responsibilities and deliberately does nothing else:

* render an already validated :class:`~code_review_engine.schemas.ReviewReport`
  as the exact JSON contract plus the required Markdown summary, and
* publish both files as the only durable contents of a brand-new directory that
  is outside the reviewed repository and its git directory.

It never calls a model or provider, never inspects repository content, and never
writes to the reviewed repository.  Coverage gaps are rendered in the Markdown
summary only (C-12); the JSON artifact contains exactly the documented contract
fields and omits absent optional fields.

Publication order
-----------------
Both artifacts are first written to a private temporary sibling directory.  The
staged JSON is then parsed, re-validated against :class:`ReviewReport`, and
compared with the serialized form before the directory is renamed to its final
name in one operation.  A failure before that rename removes only the directory
this module created, so the final path never contains a partial artifact pair.

Limitations
-----------
The output guard resolves symlinks, reads a ``.git`` file pointer when present,
and rejects an existing target, but it is not an operating-system containment
boundary.  A hostile process racing the filesystem between the final existence
check and the directory rename is outside this module's guarantee; callers
requiring that property need OS-level isolation.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from pydantic import ValidationError

from code_review_engine.schemas import FinalFinding, ReviewReport

__all__ = [
    "COVERAGE_GAP_KINDS",
    "REPORT_FILENAME",
    "SUMMARY_FILENAME",
    "ArtifactPublishError",
    "CoverageGap",
    "CoverageNote",
    "OutputDirectoryError",
    "PublishResult",
    "ReportValidationError",
    "ReportingError",
    "build_markdown",
    "build_report_json",
    "publish_report",
    "render_json",
    "render_markdown",
    "render_report_json",
    "render_summary",
    "write_artifacts",
    "write_report",
    "write_report_artifacts",
]

REPORT_FILENAME: Final[str] = "review-report.json"
SUMMARY_FILENAME: Final[str] = "review-summary.md"

# Kinds from data-model.md section 12.  Plain strings remain accepted when a
# caller only has a free-form note.
COVERAGE_GAP_KINDS: Final[tuple[str, ...]] = (
    "check_unavailable",
    "tool_error",
    "guidance_absent",
    "over_limit_single_file",
    "manifest_uncertainty",
    "excluded_files",
    "reduced_context",
)

_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "runId",
        "mode",
        "criticalityTier",
        "baseCommitSha",
        "headCommitSha",
        "verdict",
        "summary",
        "shipBlockers",
        "followUps",
        "deterministicFindingsCount",
        "disprovenCandidatesCount",
        "activatedLenses",
    }
)
_REQUIRED_REPORT_KEYS: Final[frozenset[str]] = _REPORT_KEYS - {"baseCommitSha"}
_MAX_ARTIFACT_MODE: Final[int] = 0o600
_PRIVATE_DIR_MODE: Final[int] = 0o700


class ReportingError(Exception):
    """Base class for rendering and publication failures."""


class ReportValidationError(ReportingError, ValueError):
    """The supplied report or serialized JSON does not satisfy the contract."""


class OutputDirectoryError(ReportingError, ValueError):
    """The requested output directory is unsafe or already exists."""


class ArtifactPublishError(ReportingError, OSError):
    """Artifacts could not be staged or the final directory could not be created."""


def _normalise_affected_slices(value: object) -> tuple[str, ...]:
    """Validate slice ids without treating a bare string as a sequence."""

    if isinstance(value, (str, bytes, bytearray)):
        raise ValueError("affectedSlices must be a sequence of strings, not a string")
    if isinstance(value, Mapping):
        raise ValueError("affectedSlices must be a sequence of strings, not a mapping")
    if not isinstance(value, Iterable):
        raise ValueError("affectedSlices must be an iterable of strings")
    slices = tuple(value)
    if any(not isinstance(slice_id, str) or not slice_id.strip() for slice_id in slices):
        raise ValueError("affectedSlices entries must be non-empty strings")
    return slices


@dataclass(frozen=True, slots=True)
class CoverageGap:
    """One explicit coverage gap rendered into the Markdown summary.

    ``affectedSlices`` is empty for a run-level gap.  The model intentionally
    mirrors the contract spelling so it can be passed to this module without a
    translation layer.
    """

    kind: str
    detail: str
    affectedSlices: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.kind not in COVERAGE_GAP_KINDS:
            raise ValueError(
                f"unknown coverage gap kind {self.kind!r}; "
                f"expected one of {sorted(COVERAGE_GAP_KINDS)}"
            )
        if not isinstance(self.detail, str) or not self.detail.strip():
            raise ValueError("coverage gap detail must be a non-empty string")
        object.__setattr__(
            self,
            "affectedSlices",
            _normalise_affected_slices(self.affectedSlices),
        )

    @property
    def affected_slices(self) -> tuple[str, ...]:
        """Snake-case alias for ``affectedSlices``."""

        return self.affectedSlices


CoverageNote = str | CoverageGap | Mapping[str, object]


@dataclass(frozen=True, slots=True)
class PublishResult:
    """Paths of the two artifacts after a successful atomic publication."""

    output_dir: Path
    report_path: Path
    summary_path: Path

    @property
    def outputDir(self) -> Path:  # noqa: N802 - contract-style alias
        """Camel-case alias for ``output_dir``."""

        return self.output_dir

    @property
    def reportPath(self) -> Path:  # noqa: N802 - contract-style alias
        """Camel-case alias for ``report_path``."""

        return self.report_path

    @property
    def summaryPath(self) -> Path:  # noqa: N802 - contract-style alias
        """Camel-case alias for ``summary_path``."""

        return self.summary_path


# ---------------------------------------------------------------------------
# Validation and rendering
# ---------------------------------------------------------------------------


def _validated_report(report: ReviewReport) -> ReviewReport:
    """Re-validate the model so a ``model_construct`` forgery cannot be emitted."""

    if not isinstance(report, ReviewReport):
        raise ReportValidationError(
            f"expected a validated ReviewReport, got {type(report).__name__}"
        )
    try:
        validated = ReviewReport.model_validate(report.to_contract_dict())
    except (AttributeError, ValidationError, TypeError, ValueError) as exc:
        raise ReportValidationError(f"report is not contract-valid: {exc}") from exc
    _validate_utf8_strings(validated.to_contract_dict(), "report")
    return validated


def _validate_payload(payload: str) -> ReviewReport:
    """Parse and validate serialized report JSON, rejecting extra/absent keys."""

    try:
        raw = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise ReportValidationError(f"report JSON is not parseable: {exc}") from exc
    if not isinstance(raw, dict):
        raise ReportValidationError("report JSON must be an object")
    keys = set(raw)
    if keys - _REPORT_KEYS:
        raise ReportValidationError(
            f"report JSON has unknown fields: {sorted(keys - _REPORT_KEYS)}"
        )
    missing = _REQUIRED_REPORT_KEYS - keys
    if missing:
        raise ReportValidationError(f"report JSON is missing fields: {sorted(missing)}")
    if "baseCommitSha" not in keys:
        if raw.get("mode") != "cold_repo":
            raise ReportValidationError("baseCommitSha is required when mode is 'diff'")
    elif raw.get("mode") != "diff":
        raise ReportValidationError("baseCommitSha must be absent when mode is 'cold_repo'")

    try:
        validated = ReviewReport.model_validate(raw)
    except (ValidationError, TypeError, ValueError) as exc:
        raise ReportValidationError(f"report JSON violates the contract: {exc}") from exc
    if validated.to_contract_dict() != raw:
        raise ReportValidationError("report JSON changed under canonicalization")
    return validated


def _encode_utf8(text: str, label: str) -> bytes:
    """Encode artifact text, rejecting surrogate code points before publication."""

    try:
        return text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ReportValidationError(
            f"{label} contains text that cannot be encoded as UTF-8: {exc}"
        ) from exc


def _validate_utf8_strings(value: object, label: str) -> None:
    """Reject surrogates anywhere in report data, even in unreported fields."""

    if isinstance(value, str):
        _encode_utf8(value, label)
    elif isinstance(value, Mapping):
        for item in value.values():
            _validate_utf8_strings(item, label)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _validate_utf8_strings(item, label)


def _serialize_report(report: ReviewReport) -> str:
    """Serialize the exact contract fields, omitting absent optional fields."""

    data = report.to_contract_dict()
    try:
        payload = json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    except (TypeError, ValueError) as exc:
        raise ReportValidationError(f"report cannot be serialized as JSON: {exc}") from exc
    _encode_utf8(payload, "report JSON")
    _validate_payload(payload)
    return payload


def _inline(value: str) -> str:
    """Keep a contract string on one Markdown line without altering punctuation."""

    return " ".join(value.splitlines())


def _code(value: str) -> str:
    """Render a code span whose delimiter survives backticks in ``value``."""

    longest_run = 0
    current_run = 0
    for character in value:
        if character == "`":
            current_run += 1
            longest_run = max(longest_run, current_run)
        else:
            current_run = 0
    fence = "`" * (longest_run + 1)
    padded = value.startswith(("`", " ")) or value.endswith(("`", " "))
    if padded:
        return f"{fence} {value} {fence}"
    return f"{fence}{value}{fence}"


def _bullet(label: str, value: str) -> list[str]:
    lines = value.splitlines() or [""]
    if len(lines) == 1:
        return [f"- **{label}:** {lines[0]}"]
    rendered = [f"- **{label}:**"]
    rendered.extend(f"  {line}" if line else "  " for line in lines)
    return rendered


def _finding_block(finding: FinalFinding) -> list[str]:
    location = finding.location
    lines = [
        f"### {_inline(finding.title)}",
        "",
        f"- **Id:** {_code(finding.id)}",
        f"- **Severity:** {_code(finding.severity)}",
        f"- **Dimension:** {_code(finding.dimension)}",
        f"- **Location:** {_code(f'{location.filePath}:{location.startLine}-{location.endLine}')}",
    ]
    lines.extend(_bullet("Failure scenario", finding.failureScenario))
    lines.extend(_bullet("Evidence", finding.evidence))
    lines.extend(_bullet("Suggested fix", finding.suggestedFix))
    lines.extend(_bullet("Verification check", finding.verificationCheck))
    if finding.arbitrationNote is not None:
        lines.extend(_bullet("Arbitration note", finding.arbitrationNote))
    lines.append("")
    return lines


def _normalise_coverage(
    notes: CoverageNote | Iterable[CoverageNote],
) -> tuple[CoverageGap | str, ...]:
    if isinstance(notes, (str, CoverageGap, Mapping)):
        values: Iterable[CoverageNote] = (notes,)
    else:
        values = notes

    normalised: list[CoverageGap | str] = []
    for note in values:
        if isinstance(note, CoverageGap):
            normalised.append(note)
            continue
        if isinstance(note, str):
            detail = note.strip()
            if not detail:
                raise ValueError("coverage notes must be non-empty strings")
            normalised.append(detail)
            continue
        if isinstance(note, Mapping):
            kind = note.get("kind")
            mapping_detail = note.get("detail")
            affected = note.get("affectedSlices", note.get("affected_slices", ()))
            if not isinstance(kind, str) or not isinstance(mapping_detail, str):
                raise ValueError("coverage mappings require string 'kind' and 'detail'")
            slices = _normalise_affected_slices(affected)
            normalised.append(CoverageGap(kind=kind, detail=mapping_detail, affectedSlices=slices))
            continue
        raise ValueError(f"unsupported coverage note type: {type(note).__name__}")
    return tuple(normalised)


def _render_summary(report: ReviewReport, coverage: Sequence[CoverageGap | str]) -> str:
    lines: list[str] = [
        "# Code Review Summary",
        "",
        "## Run identity",
        "",
        f"- **Run id:** {_code(report.runId)}",
        f"- **Mode:** {_code(report.mode)}",
        f"- **Criticality tier:** {_code(report.criticalityTier)}",
    ]
    if report.baseCommitSha is None:
        lines.append("- **Base commit:** not applicable (`cold_repo`)")
    else:
        lines.append(f"- **Base commit:** {_code(report.baseCommitSha)}")
    lines.append(f"- **Head commit:** {_code(report.headCommitSha)}")
    lines.extend(
        [
            "",
            "## Verdict",
            "",
            f"- **Verdict:** {_code(report.verdict)}",
            f"- **Ship blockers:** {len(report.shipBlockers)}",
            "",
            "## Counts",
            "",
            f"- **Ship blockers:** {len(report.shipBlockers)}",
            f"- **Follow-ups:** {len(report.followUps)}",
            f"- **Deterministic findings:** {report.deterministicFindingsCount}",
            f"- **Disproven candidates:** {report.disprovenCandidatesCount}",
            "",
            "## Activated lenses",
            "",
        ]
    )
    if report.activatedLenses:
        lines.extend(f"- {_code(lens)}" for lens in report.activatedLenses)
    else:
        lines.append("None")
    lines.extend(["", "## Findings", ""])

    if not report.shipBlockers and not report.followUps:
        lines.append("No findings.")
        lines.append("")
    else:
        if report.shipBlockers:
            lines.extend(["### Ship blockers", ""])
            for finding in report.shipBlockers:
                lines.extend(_finding_block(finding))
        if report.followUps:
            lines.extend(["### Follow-ups", ""])
            for finding in report.followUps:
                lines.extend(_finding_block(finding))

    lines.extend(["## Coverage gaps", ""])
    if not coverage:
        lines.append("None")
    else:
        for gap in coverage:
            if isinstance(gap, CoverageGap):
                lines.append(f"- **{gap.kind}:** {_inline(gap.detail)}")
                if gap.affectedSlices:
                    slices = ", ".join(_code(item) for item in gap.affectedSlices)
                    lines.append(f"  - Affected slices: {slices}")
            else:
                rendered = gap.splitlines() or [gap]
                first, *rest = rendered
                lines.append(f"- {first}")
                lines.extend(f"  {line}" if line else "  " for line in rest)
    lines.append("")
    summary = "\n".join(lines)
    _encode_utf8(summary, "Markdown summary")
    return summary


def render_json(report: ReviewReport) -> str:
    """Return the exact, validated ``review-report.json`` content."""

    return _serialize_report(_validated_report(report))


def render_summary(
    report: ReviewReport,
    coverage_notes: CoverageNote | Iterable[CoverageNote] = (),
) -> str:
    """Return the Markdown summary, including explicit coverage gaps."""

    validated = _validated_report(report)
    coverage = _normalise_coverage(coverage_notes)
    return _render_summary(validated, coverage)


# ---------------------------------------------------------------------------
# Output containment and atomic publication
# ---------------------------------------------------------------------------


def _resolved_existing_dir(path: str | os.PathLike[str], label: str) -> Path:
    try:
        resolved = Path(path).resolve(strict=True)
    except OSError as exc:
        raise OutputDirectoryError(f"{label} is not accessible: {path}") from exc
    if not resolved.is_dir():
        raise OutputDirectoryError(f"{label} is not a directory: {path}")
    return resolved


def _git_path_from_file(marker: Path) -> Path:
    """Resolve a ``gitdir:`` pointer, failing closed on unreadable metadata."""

    try:
        first_line = marker.read_text(encoding="utf-8").splitlines()[0]
    except (OSError, IndexError, UnicodeDecodeError) as exc:
        raise OutputDirectoryError(f"cannot read git directory pointer {marker}: {exc}") from exc
    prefix, separator, raw_path = first_line.partition(":")
    if not separator or prefix.strip().lower() != "gitdir" or not raw_path.strip():
        raise OutputDirectoryError(f"invalid git directory pointer in {marker}")
    candidate = Path(raw_path.strip())
    if not candidate.is_absolute():
        candidate = marker.parent / candidate
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise OutputDirectoryError(f"git directory pointer does not resolve: {candidate}") from exc
    if not resolved.is_dir():
        raise OutputDirectoryError(f"git directory pointer is not a directory: {resolved}")
    return resolved


def _git_common_dir(git_dir: Path) -> Path:
    """Resolve ``commondir`` when present, failing closed on malformed metadata.

    A normal non-worktree git directory has no ``commondir`` file, so the common
    directory is the git directory itself.
    """

    marker = git_dir / "commondir"
    try:
        marker.lstat()
    except FileNotFoundError:
        return git_dir
    except OSError as exc:
        raise OutputDirectoryError(f"cannot inspect git common directory: {marker}") from exc
    try:
        entry = marker.stat()
    except OSError as exc:
        raise OutputDirectoryError(f"cannot read git common directory: {marker}") from exc
    if not stat.S_ISREG(entry.st_mode):
        raise OutputDirectoryError(f"git common directory pointer is not a file: {marker}")
    try:
        raw_path = marker.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise OutputDirectoryError(f"cannot read git common directory: {marker}") from exc
    if not raw_path:
        raise OutputDirectoryError(f"empty git common directory pointer: {marker}")
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = git_dir / candidate
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise OutputDirectoryError(f"git common directory does not resolve: {candidate}") from exc
    if not resolved.is_dir():
        raise OutputDirectoryError(f"git common directory pointer is not a directory: {resolved}")
    return resolved


def _discover_git_dir(repo_root: Path) -> Path | None:
    """Resolve the repository's own git directory marker, failing closed."""

    marker = repo_root / ".git"
    try:
        marker.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise OutputDirectoryError(f"cannot inspect git directory marker: {marker}") from exc
    try:
        entry = marker.stat()
    except OSError as exc:
        raise OutputDirectoryError(f"cannot resolve git directory marker: {marker}") from exc
    if stat.S_ISDIR(entry.st_mode):
        try:
            return marker.resolve(strict=True)
        except OSError as exc:
            raise OutputDirectoryError(f"cannot resolve git directory: {marker}") from exc
    if stat.S_ISREG(entry.st_mode):
        return _git_path_from_file(marker)
    raise OutputDirectoryError(f"unsupported git directory marker: {marker}")


def _git_roots(repo_root: Path, git_dir: str | os.PathLike[str] | None) -> tuple[Path, ...]:
    """Return every git directory whose subtree the output must avoid.

    The repository's own per-worktree git directory is discovered even when an
    explicit ``git_dir`` is supplied.  For every git directory, a ``commondir``
    pointer is followed so the shared directory of a linked worktree is guarded
    too.  Discovery failures raise rather than silently dropping a root.
    """

    roots: list[Path] = []
    if git_dir is not None:
        explicit = _resolved_existing_dir(git_dir, "git directory")
        roots.extend((explicit, _git_common_dir(explicit)))

    discovered = _discover_git_dir(repo_root)
    if discovered is not None:
        roots.extend((discovered, _git_common_dir(discovered)))
    return tuple(dict.fromkeys(roots))


def _is_within(path: Path, root: Path) -> bool:
    candidate = os.path.normcase(os.path.abspath(path))
    container = os.path.normcase(os.path.abspath(root))
    if candidate == container:
        return True
    return candidate.startswith(container.rstrip(os.sep) + os.sep)


def _validate_output_target(
    output_dir: str | os.PathLike[str],
    repo_root: Path,
    git_roots: tuple[Path, ...],
) -> Path:
    raw = Path(output_dir)
    if any(part == ".." for part in raw.parts):
        raise OutputDirectoryError("output directory must not contain '..' components")
    if raw.exists() or raw.is_symlink():
        raise OutputDirectoryError(f"output directory already exists: {raw}")

    try:
        resolved = raw.resolve(strict=False)
    except OSError as exc:
        raise OutputDirectoryError(f"output directory cannot be resolved: {raw}") from exc
    parent = resolved.parent
    if not parent.is_dir():
        raise OutputDirectoryError(f"output directory parent does not exist: {parent}")
    if resolved.name in {"", ".", ".."}:
        raise OutputDirectoryError("output directory must have a concrete name")

    for container in (repo_root, *git_roots):
        if _is_within(resolved, container):
            raise OutputDirectoryError(
                f"output directory resolves inside the reviewed repository: {resolved}"
            )
    if _is_within(parent, repo_root) or any(_is_within(parent, root) for root in git_roots):
        raise OutputDirectoryError(
            f"output directory parent resolves inside the reviewed repository: {parent}"
        )
    return resolved


def _write_new_file(path: Path, content: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_BINARY", 0)
    descriptor = os.open(path, flags, _MAX_ARTIFACT_MODE)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        # ``fdopen`` takes ownership on success, so close only when it failed.
        try:
            os.close(descriptor)
        except OSError:
            pass
        raise
    try:
        os.chmod(path, _MAX_ARTIFACT_MODE)
    except OSError as exc:
        raise ArtifactPublishError(f"cannot set artifact permissions on {path}") from exc


def _validate_staged_json(path: Path, expected: str) -> None:
    try:
        content = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ReportValidationError(f"staged report cannot be read: {exc}") from exc
    if content != expected:
        raise ReportValidationError("staged report does not match the serialized contract")
    _validate_payload(content)


def _rename_directory(source: Path, destination: Path) -> None:
    os.rename(source, destination)


def write_report_artifacts(
    report: ReviewReport,
    coverage_notes: CoverageNote | Iterable[CoverageNote],
    output_dir: str | os.PathLike[str],
    repo_root: str | os.PathLike[str],
    git_dir: str | os.PathLike[str] | None = None,
) -> PublishResult:
    """Render and atomically publish both artifacts into a new directory.

    ``repo_root`` and, when supplied, ``git_dir`` are resolved and the output
    directory must resolve outside both.  The directory must not already exist;
    existing artifacts are never overwritten.  On any failure the final
    directory is absent and only this call's temporary sibling is removed.
    """

    validated = _validated_report(report)
    coverage = _normalise_coverage(coverage_notes)
    repository = _resolved_existing_dir(repo_root, "repository root")
    git_roots = _git_roots(repository, git_dir)
    destination = _validate_output_target(output_dir, repository, git_roots)

    payload = _serialize_report(validated)
    summary = _render_summary(validated, coverage)
    payload_bytes = _encode_utf8(payload, "report JSON")
    summary_bytes = _encode_utf8(summary, "Markdown summary")

    temp_path: Path | None = None
    try:
        temp_path = Path(
            tempfile.mkdtemp(prefix=f".{destination.name}.tmp-", dir=destination.parent)
        )
        try:
            os.chmod(temp_path, _PRIVATE_DIR_MODE)
        except OSError as exc:
            raise ArtifactPublishError(f"cannot set staging directory permissions: {exc}") from exc

        staged_report = temp_path / REPORT_FILENAME
        staged_summary = temp_path / SUMMARY_FILENAME
        _write_new_file(staged_report, payload_bytes)
        _write_new_file(staged_summary, summary_bytes)
        _validate_staged_json(staged_report, payload)

        if destination.exists() or destination.is_symlink():
            raise OutputDirectoryError(f"output directory already exists: {destination}")
        _rename_directory(temp_path, destination)
        temp_path = None
    except ReportValidationError:
        raise
    except OutputDirectoryError:
        raise
    except ArtifactPublishError:
        raise
    except OSError as exc:
        raise ArtifactPublishError(f"cannot publish report artifacts: {exc}") from exc
    finally:
        if temp_path is not None:
            shutil.rmtree(temp_path, ignore_errors=True)

    return PublishResult(
        output_dir=destination,
        report_path=destination / REPORT_FILENAME,
        summary_path=destination / SUMMARY_FILENAME,
    )


# Convenience names used by different call sites in the pipeline.
publish_report = write_report_artifacts
write_report = write_report_artifacts
write_artifacts = write_report_artifacts
render_report_json = render_json
build_report_json = render_json
render_markdown = render_summary
build_markdown = render_summary
