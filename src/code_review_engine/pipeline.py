"""Deterministic, read-only review intake and planning (FR-001/002/003/006/007/008).

This module is the first bounded stage of the review pipeline.  It resolves a
repository and pinned commits, reads the pinned diff or full tracked inventory,
partitions that scope with :mod:`code_review_engine.slicing`, profiles every
slice with the deterministic surface profiler, and routes the mandatory lenses
with :func:`code_review_engine.routing.route_lenses`.

It deliberately stops there.  It does not run deterministic tools, call a
model, produce candidate findings, ground or verify findings, arbitrate, or
emit report artifacts.  A plan is therefore *not* a review result.

Pinned-content boundary
-----------------------
All repository content comes from :mod:`code_review_engine.git_reader` tree,
blob, and patch plumbing at resolved commit SHAs.  The mutable work tree is
never read: a dirty tracked file, an untracked file, or a branch switch made
after resolution cannot change a slice patch or a source-derived surface flag.
The repository is only opened to discover its root and git directory.

Diff-mode surface profiling also receives pinned head-blob text for target
files that exist at the pinned commit.  This matters for headerless changes
(mode-only, empty-file, and binary sections) where the diff has no content
lines but path-derived or source-derived surface flags still apply.

Path representation
-------------------
The deterministic slicer normalizes backslashes to slashes and strips ``./``.
A changed path for which that transformation is not identity would make the
pinned patch map ambiguous, so diff planning fails closed with
:class:`PathMappingError` rather than silently reviewing the wrong content.
Cold inventories with such paths also fail closed.  Diff-only inventory paths
that cannot be preserved exactly are recorded as coverage gaps.  Patch sections
are normalized with explicit ``---``/``+++`` headers for surface profiling so
headerless paths, including names containing a literal `` b/``, are not lost.
Paths that require control characters and invalid non-UTF-8 bytes at the same
time cannot be represented safely by the surface parser; they are reported as
coverage gaps.

Failure semantics
-----------------
Invalid intake values raise :class:`IntakeError` (a ``ValueError``).  Invalid
repositories raise ``RepositoryUnavailable``, unresolvable revisions raise
``RevisionNotFound``, a zero-change diff raises ``NoChangedFiles``, and a diff
whose changes are all excluded (or a cold inventory with no reviewable file)
raises ``NoReviewableChanges``.  These are the existing typed errors from the
git and slicing modules; the pipeline does not replace them with a generic
failure or emit a partial plan.

Coverage
--------
Coverage is explicit, never inferred as success.  The returned plan carries the
union of slicing gaps, missing pinned patch sections, unavailable pinned source
text, surface-profiling limitations, and the conservative data-integrity
uncertainty notes that force ``data_migrations`` (FR-008a).  An empty gap tuple
means no gap was *detected by these checks*; it is not proof of complete
semantic coverage.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from code_review_engine.git_reader import (
    BlobNotFound,
    BlobTooLarge,
    ChangedPath,
    Commit,
    InvalidPath,
    NotABlob,
    Repository,
    SymlinkBlob,
    list_tracked_files,
    open_repository,
    read_blob,
    read_diff,
    resolve_commit,
)
from code_review_engine.routing import LENS_ORDER, route_lenses
from code_review_engine.schemas import REVIEW_MODES, LensId, ReviewMode, ReviewSlice
from code_review_engine.slicing import (
    Exclusion,
    ScopeLimits,
    SlicingResult,
    SourceReader,
    exclusion_reason,
    partition_slices,
)
from code_review_engine.surface import SurfaceProfile, profile_surface

__all__ = [
    "IntakeError",
    "PathMappingError",
    "PlannedSlice",
    "ReviewIntake",
    "ReviewPlan",
    "plan_review",
]


class IntakeError(ValueError):
    """The supplied review intake is inconsistent or incomplete."""


class PathMappingError(RuntimeError):
    """A repository path cannot be represented safely by the planning inputs.

    The pipeline fails explicitly instead of collapsing two distinct paths or
    assigning a pinned patch section to the wrong target.
    """


@dataclass(frozen=True, slots=True)
class ReviewIntake:
    """Configuration needed before the deterministic pipeline can plan a run.

    ``base_ref`` and ``head_ref`` are required in diff mode and absent in cold
    mode, where the repository ``HEAD`` is resolved and pinned at intake.  The
    scope limits and optional spec context are immutable for the run.
    """

    repo_path: str | os.PathLike[str]
    mode: ReviewMode
    limits: ScopeLimits
    base_ref: str | None = None
    head_ref: str | None = None
    spec_context: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.repo_path, (str, os.PathLike)):
            raise TypeError("repo_path must be a str or os.PathLike")
        if self.mode not in REVIEW_MODES:
            raise IntakeError(f"mode must be one of {REVIEW_MODES}; got {self.mode!r}")
        if not isinstance(self.limits, ScopeLimits):
            raise TypeError("limits must be a ScopeLimits instance")
        for name in ("base_ref", "head_ref"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise TypeError(f"{name} must be a string or None")
        if self.spec_context is not None and not isinstance(self.spec_context, str):
            raise TypeError("spec_context must be a string or None")

        if self.mode == "diff":
            if not self.base_ref or not self.head_ref:
                raise IntakeError(
                    "diff mode requires non-empty base_ref and head_ref commit-ish values"
                )
        elif self.base_ref is not None or self.head_ref is not None:
            raise IntakeError(
                "cold_repo mode resolves repository HEAD at intake; "
                "base_ref and head_ref must be absent"
            )


@dataclass(frozen=True, slots=True)
class PlannedSlice:
    """One bounded slice plus its deterministic surface profile and lens routes."""

    slice: ReviewSlice
    surface: SurfaceProfile
    activated_lenses: tuple[LensId, ...]
    coverage_gaps: tuple[str, ...]

    @property
    def slice_id(self) -> str:
        """The contract slice identifier."""

        return self.slice.sliceId

    @property
    def target_files(self) -> tuple[str, ...]:
        """The slice's primary target files."""

        return tuple(self.slice.targetFiles)


@dataclass(frozen=True, slots=True)
class ReviewPlan:
    """Deterministic planning output for one pinned diff or cold inventory."""

    mode: ReviewMode
    repository_root: Path
    head_commit_sha: str
    base_commit_sha: str | None
    inventory: tuple[str, ...]
    reviewable_files: tuple[str, ...]
    changed_paths: tuple[ChangedPath, ...]
    slices: tuple[PlannedSlice, ...]
    activated_lenses: tuple[LensId, ...]
    coverage_gaps: tuple[str, ...]
    exclusions: tuple[Exclusion, ...]
    oversized_files: tuple[str, ...]

    @property
    def target_files(self) -> tuple[str, ...]:
        """The sorted union of every slice's target files."""

        return tuple(
            sorted({path for planned in self.slices for path in planned.slice.targetFiles})
        )


def plan_review(intake: ReviewIntake) -> ReviewPlan:
    """Resolve, ingest, slice, profile, and route one review plan.

    Args:
        intake: Immutable repository, mode, refs, limits, and spec context.

    Returns:
        A :class:`ReviewPlan` whose slices carry the deterministic surface
        manifest and the mandatory lens tuple.  No model output is created.

    Raises:
        TypeError: ``intake`` is not a :class:`ReviewIntake`.
        RepositoryUnavailable: The path is not a usable non-bare git work tree.
        RevisionNotFound: A supplied commit-ish does not resolve to a commit.
        NoChangedFiles: The pinned diff range contains no changed path.
        NoReviewableChanges: No changed path (diff) or tracked file (cold)
            survives the documented exclusion rules.
        PathMappingError: A changed path or cold inventory path would be
            collapsed or misassigned by slicing's path normalization.
    """

    if not isinstance(intake, ReviewIntake):
        raise TypeError("intake must be a ReviewIntake instance")

    repository = open_repository(intake.repo_path)

    if intake.mode == "diff":
        return _plan_diff(intake, repository)

    return _plan_cold(intake, repository)


def _plan_diff(intake: ReviewIntake, repository: Repository) -> ReviewPlan:
    assert intake.base_ref is not None
    assert intake.head_ref is not None

    base = resolve_commit(repository, intake.base_ref)
    head = resolve_commit(repository, intake.head_ref)
    diff = read_diff(repository, base, head, require_changes=True)
    inventory = list_tracked_files(repository, head)
    _ensure_changed_paths_representable(diff.changed_paths)

    patches, patch_gaps = _split_patch_by_path(
        diff.patch,
        [changed.path for changed in diff.changed_paths],
    )
    profile_patches, profile_gaps = _profile_patches(patches)
    source_gaps: set[str] = set()
    source_reader = _pinned_source_reader(repository, head, source_gaps)

    slicing = partition_slices(
        mode="diff",
        inventory=inventory,
        changed_paths=diff.changed_paths,
        patch_reader=lambda path: patches.get(path, ""),
        limits=intake.limits,
        source_reader=source_reader,
        spec_context=intake.spec_context,
    )

    planned, slice_gaps = _plan_slices(
        slicing,
        mode="diff",
        repository=repository,
        head=head,
        spec_context=intake.spec_context,
        source_reader=source_reader,
        source_paths=frozenset(inventory),
        profile_patches=profile_patches,
    )

    gaps = set(slicing.coverage_gaps)
    gaps.update(patch_gaps)
    gaps.update(profile_gaps)
    gaps.update(_inventory_representation_gaps(inventory))
    gaps.update(source_gaps)
    gaps.update(slice_gaps)

    return _build_plan(
        mode="diff",
        repository=repository,
        base=base,
        head=head,
        inventory=inventory,
        changed_paths=diff.changed_paths,
        slicing=slicing,
        planned=planned,
        gaps=gaps,
    )


def _plan_cold(intake: ReviewIntake, repository: Repository) -> ReviewPlan:
    head = resolve_commit(repository, "HEAD")
    inventory = list_tracked_files(repository, head)
    _ensure_inventory_paths_representable(inventory)

    slicing = partition_slices(
        mode="cold_repo",
        inventory=inventory,
        limits=intake.limits,
    )
    planned, slice_gaps = _plan_slices(
        slicing,
        mode="cold_repo",
        repository=repository,
        head=head,
        spec_context=intake.spec_context,
    )

    gaps = set(slicing.coverage_gaps)
    gaps.update(slice_gaps)

    return _build_plan(
        mode="cold_repo",
        repository=repository,
        base=None,
        head=head,
        inventory=inventory,
        changed_paths=(),
        slicing=slicing,
        planned=planned,
        gaps=gaps,
    )


def _plan_slices(
    slicing: SlicingResult,
    *,
    mode: ReviewMode,
    repository: Repository,
    head: Commit,
    spec_context: str | None,
    source_reader: SourceReader | None = None,
    source_paths: frozenset[str] | None = None,
    profile_patches: dict[str, str] | None = None,
) -> tuple[tuple[PlannedSlice, ...], set[str]]:
    planned: list[PlannedSlice] = []
    gaps: set[str] = set()
    attached_context = spec_context if spec_context else None

    for review_slice in slicing.slices:
        extra_gaps: list[str] = []
        if attached_context is not None:
            review_slice = review_slice.model_copy(update={"specContext": attached_context})
        if mode == "diff":
            diff_text = _slice_profile_text(review_slice, profile_patches)
            sources: dict[str, str] = {}
            if source_reader is not None and source_paths is not None:
                for path in review_slice.targetFiles:
                    if path not in source_paths:
                        continue
                    text = source_reader(path)
                    if text is None:
                        continue
                    sources[path] = text
                    if not text:
                        extra_gaps.append(
                            f"{review_slice.sliceId}: pinned source for {path} is empty; "
                            "content-based surface inference is limited"
                        )
            surface = profile_surface(
                review_slice.targetFiles,
                mode="diff",
                diff_text=diff_text,
                sources=sources,
            )
        else:
            sources, source_gaps = _cold_sources(
                repository,
                head,
                review_slice.targetFiles,
            )
            gaps.update(source_gaps)
            surface = profile_surface(
                review_slice.targetFiles,
                mode="cold_repo",
                sources=sources,
            )

        lenses = route_lenses(
            surface.manifest.model_dump(),
            non_trivial=surface.non_trivial,
            data_integrity_uncertain=surface.data_integrity_uncertain,
        )
        slice_gaps = tuple(
            [
                *extra_gaps,
                *(f"{review_slice.sliceId}: {note}" for note in surface.coverage_notes),
            ]
        )
        gaps.update(slice_gaps)
        planned.append(
            PlannedSlice(
                slice=review_slice.model_copy(update={"manifest": surface.manifest}),
                surface=surface,
                activated_lenses=lenses,
                coverage_gaps=slice_gaps,
            )
        )

    return tuple(planned), gaps


def _build_plan(
    *,
    mode: ReviewMode,
    repository: Repository,
    base: Commit | None,
    head: Commit,
    inventory: Sequence[str],
    changed_paths: Sequence[ChangedPath],
    slicing: SlicingResult,
    planned: Sequence[PlannedSlice],
    gaps: set[str],
) -> ReviewPlan:
    reviewable_inventory = {path for path in inventory if exclusion_reason(path) is None}
    reviewable_changed = {
        changed.path for changed in changed_paths if exclusion_reason(changed.path) is None
    }
    reviewable = tuple(sorted(reviewable_inventory | reviewable_changed))
    activated = tuple(
        lens
        for lens in LENS_ORDER
        if any(lens in planned_slice.activated_lenses for planned_slice in planned)
    )
    return ReviewPlan(
        mode=mode,
        repository_root=repository.root,
        head_commit_sha=head.sha,
        base_commit_sha=base.sha if base is not None else None,
        inventory=tuple(inventory),
        reviewable_files=reviewable,
        changed_paths=tuple(changed_paths),
        slices=tuple(planned),
        activated_lenses=activated,
        coverage_gaps=tuple(sorted(gaps)),
        exclusions=slicing.exclusions,
        oversized_files=slicing.oversized_files,
    )


def _cold_sources(
    repository: Repository,
    commit: Commit,
    paths: Sequence[str],
) -> tuple[dict[str, str], tuple[str, ...]]:
    sources: dict[str, str] = {}
    gaps: list[str] = []
    for path in paths:
        text, gap = _read_pinned_text(repository, commit, path)
        if text is None:
            if gap is not None:
                gaps.append(gap)
            continue
        sources[path] = text
    return sources, tuple(gaps)


def _pinned_source_reader(
    repository: Repository,
    commit: Commit,
    gaps: set[str],
) -> SourceReader:
    cache: dict[str, str | None] = {}

    def read(path: str) -> str | None:
        if path not in cache:
            text, gap = _read_pinned_text(repository, commit, path)
            cache[path] = text
            if gap is not None:
                gaps.add(gap)
        return cache[path]

    return read


def _read_pinned_text(
    repository: Repository,
    commit: Commit,
    path: str,
) -> tuple[str | None, str | None]:
    try:
        raw = read_blob(repository, commit, path)
    except (BlobNotFound, BlobTooLarge, InvalidPath, NotABlob, SymlinkBlob) as exc:
        return None, f"pinned source text unavailable for {path}: {exc}"
    return raw.decode("utf-8", errors="surrogateescape"), None


def _slicing_normalized_path(path: str) -> str:
    """Mirror the path normalization performed by the deterministic slicer."""

    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _ensure_changed_paths_representable(changed_paths: Sequence[ChangedPath]) -> None:
    """Reject changed paths the slicer would collapse or reassign.

    The slicer normalizes backslashes to slashes and strips ``./`` prefixes.
    For a changed path that is not already in that form, the pinned patch map
    would be keyed by a different string than the slice target, so a review
    could silently inspect the wrong file or no file.  This step fails closed.
    """

    for changed in changed_paths:
        for label, path in (("changed", changed.path), ("old", changed.old_path)):
            if path is None:
                continue
            normalized = _slicing_normalized_path(path)
            if normalized != path:
                raise PathMappingError(
                    f"{label} path {path!r} cannot be represented safely: the slicer "
                    f"normalizes it to {normalized!r}, which would silently collapse or "
                    "misassign pinned patch content"
                )


def _ensure_inventory_paths_representable(inventory: Sequence[str]) -> None:
    """Reject cold inventories containing paths the slicer would collapse."""

    seen: dict[str, str] = {}
    for path in inventory:
        normalized = _slicing_normalized_path(path)
        if normalized != path:
            raise PathMappingError(
                f"inventory path {path!r} cannot be represented safely: the slicer "
                f"normalizes it to {normalized!r}, which would silently collapse or "
                "misassign cold-review coverage"
            )
        previous = seen.get(normalized)
        if previous is not None and previous != path:
            raise PathMappingError(
                f"inventory paths {previous!r} and {path!r} both normalize to "
                f"{normalized!r}; cold-review coverage would be ambiguous"
            )
        seen[normalized] = path


def _inventory_representation_gaps(inventory: Sequence[str]) -> tuple[str, ...]:
    """Report diff-context inventory paths the slicer cannot preserve exactly."""

    gaps: list[str] = []
    seen: dict[str, str] = {}
    for path in inventory:
        normalized = _slicing_normalized_path(path)
        if normalized != path:
            gaps.append(
                f"inventory path {path!r} normalizes to {normalized!r}; "
                "slicing context may be incomplete"
            )
        previous = seen.get(normalized)
        if previous is not None and previous != path:
            gaps.append(
                f"inventory paths {previous!r} and {path!r} both normalize to "
                f"{normalized!r}; diff context may be ambiguous"
            )
        seen[normalized] = path
    return tuple(gaps)


def _profile_patches(patches: dict[str, str]) -> tuple[dict[str, str], tuple[str, ...]]:
    """Build surface-profiler patch text with unambiguous per-target headers."""

    normalized: dict[str, str] = {}
    gaps: list[str] = []
    for path, section in patches.items():
        text, gap = _profile_patch_text(section, path)
        normalized[path] = text
        if gap is not None:
            gaps.append(gap)
    return normalized, tuple(gaps)


def _slice_profile_text(
    review_slice: ReviewSlice,
    profile_patches: dict[str, str] | None,
) -> str:
    if profile_patches is None:
        return review_slice.diffPatch if review_slice.diffPatch is not None else ""
    return "".join(profile_patches.get(path, "") for path in review_slice.targetFiles)


def _profile_patch_text(section: str, path: str) -> tuple[str, str | None]:
    """Rewrite one patch section with explicit, unambiguous file headers.

    Headerless sections (mode-only, empty-file, and binary changes) only carry a
    ``diff --git`` line.  The surface profiler's header parser is intentionally
    separate from this module's, so those sections are normalized to carry an
    explicit ``---``/``+++`` pair.  The real :class:`ReviewSlice` patch is never
    rewritten; this text is used only for deterministic surface profiling.
    """

    if not section:
        return "", f"pinned patch section is empty for {path}; surface profiling is limited"
    lines = section.splitlines(keepends=True)
    if not lines or not lines[0].startswith("diff --git "):
        return section, (
            f"pinned patch section for {path} does not start with a diff header; "
            "surface profiling is limited"
        )

    hunk_index = next(
        (index for index, line in enumerate(lines) if line.startswith("@@")),
        len(lines),
    )
    header_end = max(hunk_index, 1)
    header_lines = [line for line in lines[1:header_end] if not line.startswith(("--- ", "+++ "))]
    repaired = "".join(
        [
            lines[0],
            _surface_header("---", "a/", path),
            _surface_header("+++", "b/", path),
            *header_lines,
            *lines[hunk_index:],
        ]
    )

    if _has_surrogates(path) and _needs_git_quote(path):
        return repaired, (
            f"path {path!r} contains non-UTF-8 bytes and control characters; "
            "it cannot be represented safely in the surface profiler, so "
            "surface classification may be incomplete"
        )
    return repaired, None


def _surface_header(marker: str, path_prefix: str, path: str) -> str:
    if _needs_git_quote(path):
        return f'{marker} "{path_prefix}{_quote_git_path(path)}"\n'
    return f"{marker} {path_prefix}{path}\n"


def _needs_git_quote(path: str) -> bool:
    if not path or path != path.strip():
        return True
    if any(character in path for character in '\n\r\t"\\'):
        return True
    return any(ord(character) < 0x20 or ord(character) == 0x7F for character in path)


def _has_surrogates(path: str) -> bool:
    return any(0xD800 <= ord(character) <= 0xDFFF for character in path)


def _quote_git_path(path: str) -> str:
    """Encode *path* in Git's C-style quoted-path form."""

    raw = path.encode("utf-8", errors="surrogateescape")
    quoted: list[str] = []
    for byte in raw:
        if byte == 0x5C:
            quoted.append("\\\\")
        elif byte == 0x22:
            quoted.append('\\"')
        elif byte == 0x0A:
            quoted.append("\\n")
        elif byte == 0x0D:
            quoted.append("\\r")
        elif byte == 0x09:
            quoted.append("\\t")
        elif 0x20 <= byte < 0x7F:
            quoted.append(chr(byte))
        else:
            quoted.append(f"\\{byte:03o}")
    return "".join(quoted)


# ---------------------------------------------------------------------------
# Unified-patch splitting
# ---------------------------------------------------------------------------


def _split_patch_by_path(
    patch: bytes,
    paths: Sequence[str],
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Split a pinned unified patch into one text section per changed path.

    The caller supplies the exact changed paths from ``git diff --name-status``
    for the same pinned range.  A section that cannot be mapped is reported as
    a coverage gap instead of being silently assigned to another slice.
    """

    text = patch.decode("utf-8", errors="surrogateescape")
    by_path: dict[str, str] = {}
    for section in _patch_sections(text):
        path = _section_path(section)
        if path is not None:
            by_path.setdefault(path, section)

    missing = tuple(path for path in paths if path not in by_path)
    gaps = tuple(f"pinned patch section not found for changed path: {path}" for path in missing)
    return {path: by_path.get(path, "") for path in paths}, gaps


def _patch_sections(text: str) -> tuple[str, ...]:
    sections: list[str] = []
    current: list[str] | None = None

    for line in text.splitlines(keepends=True):
        if line.startswith("diff --git "):
            if current is not None:
                sections.append("".join(current))
            current = [line]
        elif current is not None:
            current.append(line)

    if current is not None:
        sections.append("".join(current))
    return tuple(sections)


def _section_path(section: str) -> str | None:
    old_path: str | None = None
    new_path: str | None = None

    for line in section.splitlines():
        if line.startswith("--- "):
            old_path = _header_path(line[4:])
        elif line.startswith("+++ "):
            new_path = _header_path(line[4:])
            break
        elif line.startswith("@@"):
            break

    if new_path is not None:
        return new_path
    if old_path is not None:
        return old_path

    first_line = section.splitlines()[0]
    return _diff_header_path(first_line[len("diff --git ") :])


def _header_path(raw: str) -> str | None:
    value = raw.rstrip("\r\n")
    if value.startswith('"'):
        quoted = _consume_quoted(value)
        if quoted is None:
            return None
        return _strip_repo_prefix(_unquote_git_path(quoted))

    value = value.split("\t", 1)[0]
    return _strip_repo_prefix(value)


def _strip_repo_prefix(value: str) -> str | None:
    if not value or value == "/dev/null":
        return None
    if value.startswith(("a/", "b/")):
        value = value[2:]
    return value or None


def _diff_header_path(rest: str) -> str | None:
    value = rest.rstrip("\r\n")
    if not value:
        return None

    if value.startswith('"'):
        first = _consume_quoted(value)
        if first is None:
            return None
        remainder = value[len(first) :].lstrip()
        second = _consume_quoted(remainder) if remainder.startswith('"') else None
        old_path = _strip_repo_prefix(_unquote_git_path(first))
        new_path = _strip_repo_prefix(_unquote_git_path(second)) if second is not None else old_path
        return new_path or old_path

    if value.startswith("a/"):
        # With renames disabled, the two header paths are identical.  Try each
        # " b/" boundary and accept only the split where both sides agree, so a
        # repository path that itself contains " b/" is not misparsed.
        index = value.find(" b/")
        while index != -1:
            left = value[:index]
            right = value[index + 1 :]
            if left.startswith("a/") and right.startswith("b/") and left[2:] == right[2:]:
                return left[2:]
            index = value.find(" b/", index + 1)

    index = value.find(" b/")
    if index != -1:
        left = value[:index]
        right = value[index + 1 :]
        if left.startswith("a/"):
            left = left[2:]
        if right.startswith("b/"):
            right = right[2:]
        return right or left
    return None


def _consume_quoted(value: str) -> str | None:
    if not value.startswith('"'):
        return None
    escaped = False
    for index in range(1, len(value)):
        character = value[index]
        if escaped:
            escaped = False
            continue
        if character == "\\":
            escaped = True
            continue
        if character == '"':
            return value[: index + 1]
    return None


_UNQUOTE_ESCAPES = {
    "a": 0x07,
    "b": 0x08,
    "f": 0x0C,
    "n": 0x0A,
    "r": 0x0D,
    "t": 0x09,
    "v": 0x0B,
    "\\": 0x5C,
    '"': 0x22,
}


def _unquote_git_path(quoted: str) -> str:
    inner = quoted[1:-1]
    decoded = bytearray()
    index = 0

    while index < len(inner):
        character = inner[index]
        if character != "\\":
            decoded.extend(character.encode("utf-8", errors="surrogateescape"))
            index += 1
            continue

        index += 1
        if index >= len(inner):
            decoded.append(0x5C)
            break
        escape = inner[index]
        if escape in _UNQUOTE_ESCAPES:
            decoded.append(_UNQUOTE_ESCAPES[escape])
            index += 1
        elif escape in "01234567":
            end = index
            while end < len(inner) and end < index + 3 and inner[end] in "01234567":
                end += 1
            decoded.append(int(inner[index:end], 8) & 0xFF)
            index = end
        else:
            decoded.extend(escape.encode("utf-8", errors="surrogateescape"))
            index += 1

    return bytes(decoded).decode("utf-8", errors="surrogateescape")
