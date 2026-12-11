"""Bounded, read-only git intake for diff and cold reviews (FR-001, FR-002, FR-023).

The module exposes only the operations needed before slicing:

* resolve a repository root and pin commit-ish references to commit SHAs;
* enumerate tracked blobs at a pinned commit;
* read exact raw blob bytes from a pinned commit for grounding;
* read changed paths and the unified patch for ``base..head``;
* fail explicitly when the pinned range contains no changed files.

Read-only boundary
------------------
Every invocation is an argument-list ``git`` subprocess with no shell. The
commands used are a fixed read-only allowlist (``rev-parse``, ``ls-tree``,
``diff``, ``cat-file``); there is no checkout, switch, branch, reset, fetch, gc,
or write command in this module. External diff drivers, textconv filters, pagers,
repository hooks, fsmonitors, and optional index locks are disabled explicitly,
so no repository-configured command is intentionally executed by these
commands. Git replacement refs are disabled explicitly so pinned object IDs
cannot silently resolve to substituted tree, commit, or blob content. The
caller's git environment and global/system git configuration are scrubbed so
they cannot redirect the repository or inject behaviour.

This is defensive invocation, not a sandbox. It does not confine an arbitrary
``git`` binary, arbitrary installed git extensions, or deterministic tools that
other modules may run. Repository content is still untrusted, and a caller must
not treat successful intake as proof that later tool execution is isolated.

Path and payload fidelity
-------------------------
Git path bytes are decoded with :func:`os.fsdecode`, which round-trips through
:func:`os.fsencode` even for non-UTF-8 names (surrogate escapes). Unified patch
and blob payloads stay as raw ``bytes`` so arbitrary file content is never
silently re-encoded or lossily decoded. Blob reads use ``cat-file`` plumbing,
which does not apply worktree filters or textconv conversion. Git symlink blobs
(mode ``120000``) are rejected instead of returning link-target text as source.

Pinned patch generation deliberately runs with no attribute source: a temporary
bare Git directory holds no ``info/attributes``, no worktree exists, and global
and system attribute files are disabled. Git's content-based binary detection
still identifies true NUL-containing binaries, while mutable or committed
``-diff``/``binary`` attributes cannot turn a text change into an unexamined
binary notice.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

__all__ = [
    "BlobNotFound",
    "BlobTooLarge",
    "ChangedPath",
    "Commit",
    "DEFAULT_MAX_BLOB_BYTES",
    "DiffResult",
    "GitCommandError",
    "GitError",
    "GitOutputError",
    "GitTimeout",
    "GitUnavailable",
    "InvalidPath",
    "InvalidRevision",
    "NoChangedFiles",
    "NotABlob",
    "Repository",
    "RepositoryUnavailable",
    "RevisionNotFound",
    "SymlinkBlob",
    "list_tracked_files",
    "open_repository",
    "read_blob",
    "read_changed_paths",
    "read_diff",
    "read_patch",
    "resolve_commit",
]

DEFAULT_MAX_BLOB_BYTES = 1_048_576
_HEX_OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_DRIVE_PREFIX = re.compile(r"[A-Za-z]:")
_NAME_STATUS_CODES = frozenset("ACDMRTUXB")
_COMMAND_TIMEOUT_SECONDS = 60.0
_STDERR_LIMIT = 2_000

# Command-line configuration has the highest precedence in git, so these values
# override hostile repository-local configuration for the duration of a call.
_CONFIG_OVERRIDES: tuple[tuple[str, str], ...] = (
    ("core.hooksPath", os.devnull),
    ("core.fsmonitor", "false"),
    ("core.pager", "cat"),
    ("core.quotePath", "false"),
    ("core.worktree", ""),
    ("core.attributesFile", os.devnull),
    ("core.autocrlf", "false"),
    ("core.safecrlf", "false"),
    ("pager.diff", "false"),
    ("color.ui", "false"),
    ("diff.relative", "false"),
    ("diff.noprefix", "false"),
    ("diff.mnemonicPrefix", "false"),
    ("diff.ignoreSubmodules", "none"),
    ("diff.renames", "false"),
    ("diff.algorithm", "myers"),
    ("diff.context", "3"),
    ("diff.suppressBlankEmpty", "false"),
    ("gc.auto", "0"),
    ("maintenance.auto", "false"),
)

# Environment variables that could redirect git at the repository, inject
# configuration, start a pager/askpass helper, or emit trace files.
_ENV_VARS_TO_DROP = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_REPLACE_REF_BASE",
    "GIT_ATTR_SOURCE",
    "GIT_EXTERNAL_DIFF",
    "GIT_DIFF_OPTS",
    "GIT_ASKPASS",
    "SSH_ASKPASS",
    "GIT_TRACE",
    "GIT_TRACE_PACKET",
    "GIT_TRACE_PERFORMANCE",
    "GIT_TRACE_SETUP",
    "GIT_TRACE_CURL",
    "GIT_TRACE2",
    "GIT_TRACE2_EVENT",
    "GIT_TRACE2_PERF",
)


class GitError(RuntimeError):
    """Base class for git intake failures."""


class GitUnavailable(GitError):
    """The ``git`` executable could not be found or started."""


class RepositoryUnavailable(GitError):
    """The supplied path is not a usable non-bare git work tree."""


class InvalidRevision(GitError):
    """A revision argument is empty, malformed, or option-like."""


class RevisionNotFound(InvalidRevision):
    """A revision is syntactically acceptable but does not resolve to a commit."""


class NoChangedFiles(GitError):
    """The pinned ``base..head`` range contains no changed paths (FR-002)."""


class GitTimeout(GitError):
    """A git subprocess exceeded the wall-clock timeout."""

    def __init__(self, command: Sequence[str], timeout: float) -> None:
        self.command = tuple(command)
        self.timeout = timeout
        super().__init__(f"git command timed out after {timeout:g} seconds")


class InvalidPath(GitError):
    """A repository-relative path is absolute, traversal-bearing, or ambiguous."""


class BlobNotFound(GitError, FileNotFoundError):
    """The requested path does not exist as a blob at the pinned commit.

    This is intentionally a :class:`FileNotFoundError` as well as a
    :class:`GitError`: the grounding pinned-source callback contract uses
    ``FileNotFoundError`` to mean missing content, not an infrastructure failure.
    """

    def __init__(self, commit_sha: str, path: str) -> None:
        self.commit_sha = commit_sha
        self.path = path
        super().__init__(f"no blob for path {path!r} at commit {commit_sha}")


class NotABlob(GitError):
    """The requested path is a tree or gitlink, not a readable blob."""

    def __init__(self, commit_sha: str, path: str, mode: str, object_type: str) -> None:
        self.commit_sha = commit_sha
        self.path = path
        self.mode = mode
        self.object_type = object_type
        kind = "gitlink" if object_type == "commit" or mode == "160000" else object_type
        super().__init__(f"path {path!r} at commit {commit_sha} is a {kind} entry, not a blob")


class SymlinkBlob(GitError):
    """The requested path is a git symlink blob, not a regular source file.

    Git stores a symbolic link as mode ``120000`` blob whose payload is the link
    target text.  Returning that payload as source would be misleading, so
    pinned-source readers reject it explicitly.
    """

    def __init__(self, commit_sha: str, path: str, mode: str = "120000") -> None:
        self.commit_sha = commit_sha
        self.path = path
        self.mode = mode
        super().__init__(
            f"path {path!r} at commit {commit_sha} is a symlink blob, not a regular file"
        )


class BlobTooLarge(GitError):
    """The blob exceeds the caller's allocation bound."""

    def __init__(self, commit_sha: str, path: str, size: int, max_bytes: int) -> None:
        self.commit_sha = commit_sha
        self.path = path
        self.size = size
        self.max_bytes = max_bytes
        super().__init__(
            f"blob for path {path!r} at commit {commit_sha} is {size} bytes, "
            f"exceeding max_bytes={max_bytes}"
        )


class GitCommandError(GitError):
    """A git subprocess exited unsuccessfully."""

    def __init__(self, command: Sequence[str], returncode: int, stderr: str) -> None:
        self.command = tuple(command)
        self.returncode = returncode
        self.stderr = stderr[:_STDERR_LIMIT]
        detail = self.stderr.strip() or "<no stderr>"
        super().__init__(f"git command failed with exit code {returncode}: {detail}")


class GitOutputError(GitError):
    """Git produced output this module refuses to interpret."""


@dataclass(frozen=True, slots=True)
class Repository:
    """A resolved, non-bare git work tree."""

    root: Path
    git_dir: Path


@dataclass(frozen=True, slots=True)
class Commit:
    """A commit-ish pinned to an immutable commit SHA."""

    sha: str


@dataclass(frozen=True, slots=True)
class ChangedPath:
    """One changed path from ``git diff --name-status``.

    ``status`` is the git status letter (``A``, ``C``, ``D``, ``M``, ``R``,
    ``T``, ``U``, ``X``, or ``B``). For a copy or rename, ``old_path`` holds the
    source path and ``path`` holds the destination; otherwise ``old_path`` is
    ``None``. This module always asks git to disable rename detection, so a
    rename normally appears as one deletion plus one addition.
    """

    status: str
    path: str
    old_path: str | None = None


@dataclass(frozen=True, slots=True)
class DiffResult:
    """Changed paths and the raw unified patch for one pinned commit range."""

    base: Commit
    head: Commit
    changed_paths: tuple[ChangedPath, ...]
    patch: bytes

    @property
    def is_empty(self) -> bool:
        """Whether the range changed no paths."""

        return not self.changed_paths


def open_repository(path: str | os.PathLike[str]) -> Repository:
    """Resolve *path* to the root of a non-bare git work tree.

    Raises:
        RepositoryUnavailable: The path is missing, is not a git work tree, or
            is a bare repository.
        GitUnavailable: No ``git`` executable is available.
        GitOutputError: Git output cannot be interpreted unambiguously.
    """

    if not isinstance(path, (str, os.PathLike)):
        raise TypeError("repository path must be a str or os.PathLike")

    try:
        candidate = Path(path).expanduser().resolve(strict=True)
    except OSError as exc:
        raise RepositoryUnavailable(f"repository path is unavailable: {path!r}") from exc

    if not candidate.is_dir():
        raise RepositoryUnavailable(f"repository path is not a directory: {candidate}")

    try:
        top_level = _run_git(candidate, ("rev-parse", "--show-toplevel"))
    except GitCommandError as exc:
        raise RepositoryUnavailable(f"not a usable git work tree: {candidate}") from exc

    root = Path(_decode_single_line(top_level, "repository root")).resolve(strict=True)
    if not root.is_dir():
        raise RepositoryUnavailable(f"git work tree root is not a directory: {root}")
    if not candidate.is_relative_to(root):
        raise RepositoryUnavailable(f"path {candidate} is outside the reported work tree {root}")

    bare = _run_git(root, ("rev-parse", "--is-bare-repository")).strip()
    if bare == b"true":
        raise RepositoryUnavailable(f"bare repositories are not supported: {root}")
    if bare != b"false":
        raise GitOutputError(f"unexpected --is-bare-repository output: {bare!r}")

    git_dir_output = _run_git(root, ("rev-parse", "--absolute-git-dir"))
    git_dir = Path(_decode_single_line(git_dir_output, "git directory")).resolve(strict=True)
    if not git_dir.is_dir():
        raise RepositoryUnavailable(f"git directory is not a directory: {git_dir}")

    return Repository(root=root, git_dir=git_dir)


def resolve_commit(repository: Repository, ref: str) -> Commit:
    """Resolve an untrusted commit-ish *ref* to a pinned commit SHA.

    The ref is rejected before any subprocess when it is empty, control-bearing,
    or starts with ``-``; git additionally receives ``--end-of-options`` so a
    revision can never be interpreted as an option.
    """

    _validate_ref(ref)
    try:
        output = _run_git(
            repository.root,
            (
                "rev-parse",
                "--verify",
                "--end-of-options",
                f"{ref}^{{commit}}",
            ),
        )
    except GitCommandError as exc:
        raise RevisionNotFound(f"revision does not resolve to a commit: {ref!r}") from exc

    return Commit(sha=_parse_commit_sha(output))


def list_tracked_files(repository: Repository, commit: Commit | str) -> tuple[str, ...]:
    """List tracked blobs at a pinned *commit*, independent of the work tree.

    Submodule gitlink entries are not files and are omitted. Paths are returned
    sorted by raw git path bytes for deterministic intake; decode with
    :func:`os.fsencode` if the original byte sequence is required.
    """

    pinned = _coerce_commit(repository, commit)
    output = _run_git(
        repository.root,
        ("ls-tree", "-r", "-z", "--full-tree", pinned.sha, "--"),
    )

    raw_paths: list[bytes] = []
    for entry in _split_nul(output):
        mode, object_type, _object_id, path = _parse_ls_tree_entry(entry)
        if object_type == b"blob" and mode != b"160000":
            raw_paths.append(path)

    return tuple(os.fsdecode(path) for path in sorted(raw_paths))


def read_blob(
    repository: Repository,
    commit: Commit | str,
    path: str,
    *,
    max_bytes: int = DEFAULT_MAX_BLOB_BYTES,
) -> bytes:
    """Read the exact raw blob at a pinned *commit* for grounding.

    The blob is looked up in the commit tree and read with ``cat-file`` plumbing,
    so worktree edits, index state, filters, textconv drivers, hooks, and pagers
    cannot change or observe the payload. The returned bytes are never decoded
    or re-encoded. This function runs only ``ls-tree`` and ``cat-file``; it does
    not write the worktree, index, refs, or configuration.

    Args:
        repository: Resolved repository from :func:`open_repository`.
        commit: Pinned commit or a commit-ish resolved to one.
        path: Repository-relative path using ``/`` separators.
        max_bytes: Maximum blob size accepted before content is read. Defaults
            to :data:`DEFAULT_MAX_BLOB_BYTES`; callers may supply a larger bound
            explicitly.

    Raises:
        InvalidPath: The path is empty, NUL-bearing, absolute, drive/UNC-prefixed,
            backslash-separated, option-like, or contains ``.``/``..``/empty
            segments.
        BlobNotFound: The path is absent from the pinned tree. This includes a
            path that was deleted at that commit; callers that need to
            distinguish deletion from never-existence combine base/head reads.
            This exception is also a :class:`FileNotFoundError` for grounding
            pinned-source interoperability.
        NotABlob: The path names a tree or a gitlink/submodule entry.
        SymlinkBlob: The path names a git mode ``120000`` symlink; its target
            text is not source file content.
        BlobTooLarge: ``cat-file -s`` reports a size above ``max_bytes``; the
            content is not read.
        GitTimeout: Git did not finish within the command timeout.
        GitCommandError: Git exited unsuccessfully.
        GitOutputError: Git output is malformed or inconsistent.
        TypeError: ``max_bytes`` is not an integer.
        ValueError: ``max_bytes`` is negative.
    """

    _validate_repo_relative_path(path)
    if type(max_bytes) is not int:
        raise TypeError("max_bytes must be an int")
    if max_bytes < 0:
        raise ValueError("max_bytes must be non-negative")

    pinned = _coerce_commit(repository, commit)
    output = _run_git(
        repository.root,
        ("ls-tree", "-z", "--full-tree", pinned.sha, "--", path),
    )

    entries = _split_nul(output)
    if not entries:
        raise BlobNotFound(pinned.sha, path)
    if len(entries) != 1:
        raise GitOutputError(f"expected one ls-tree entry for {path!r}, got {len(entries)}")

    mode, object_type, object_id, raw_path = _parse_ls_tree_entry(entries[0])
    if raw_path != os.fsencode(path):
        raise GitOutputError(
            f"ls-tree returned path {raw_path[:200]!r} for requested path {path!r}"
        )
    if mode == b"120000":
        raise SymlinkBlob(
            pinned.sha,
            path,
            mode.decode("ascii", errors="replace"),
        )
    if object_type != b"blob" or mode == b"160000":
        raise NotABlob(
            pinned.sha,
            path,
            mode.decode("ascii", errors="replace"),
            object_type.decode("ascii", errors="replace"),
        )

    object_id_text = _decode_object_id(object_id)
    size = _parse_blob_size(_run_git(repository.root, ("cat-file", "-s", object_id_text)))
    if size > max_bytes:
        raise BlobTooLarge(pinned.sha, path, size, max_bytes)

    content = _run_git(repository.root, ("cat-file", "blob", object_id_text))
    if len(content) != size:
        raise GitOutputError(f"cat-file returned {len(content)} bytes for a {size}-byte blob")
    return content


def read_changed_paths(
    repository: Repository,
    base: Commit | str,
    head: Commit | str,
) -> tuple[ChangedPath, ...]:
    """Read NUL-delimited changed paths for the pinned ``base..head`` range."""

    base_commit = _coerce_commit(repository, base)
    head_commit = _coerce_commit(repository, head)
    output = _run_git(
        repository.root,
        (
            "diff",
            "--name-status",
            "-z",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--no-relative",
            "--ignore-submodules=none",
            base_commit.sha,
            head_commit.sha,
            "--",
        ),
    )
    return _parse_name_status(output)


def read_patch(
    repository: Repository,
    base: Commit | str,
    head: Commit | str,
) -> bytes:
    """Return the raw unified patch for the pinned ``base..head`` range.

    Patch generation runs in a temporary bare Git directory outside the
    repository root, its per-worktree Git directory, and its common Git
    directory. It has no attribute source, so dirty or untracked worktree
    ``.gitattributes``, ``.git/info/attributes``, index state, and committed
    attribute overrides cannot mark a text change as binary. Git's content-based
    binary detection is retained, so true NUL-containing binaries still produce
    binary notices. External diff drivers and textconv filters are disabled,
    colour is disabled, relocations are disabled, and prefixes/context are fixed.
    """

    base_commit = _coerce_commit(repository, base)
    head_commit = _coerce_commit(repository, head)
    object_directory = _object_directory(repository)
    temp_parent = _safe_temp_parent(repository)

    with tempfile.TemporaryDirectory(prefix="code-review-git-patch-", dir=temp_parent) as temp:
        git_directory = Path(temp)
        _write_attribute_free_git_directory(git_directory, head_commit.sha)
        return _run_git(
            repository.root,
            (
                "diff",
                "--patch",
                "--full-index",
                "--unified=3",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                "--no-renames",
                "--no-ext-diff",
                "--no-textconv",
                "--no-color",
                "--no-relative",
                "--ignore-submodules=none",
                base_commit.sha,
                head_commit.sha,
                "--",
            ),
            environment_overrides={
                "GIT_DIR": os.fspath(git_directory),
                "GIT_OBJECT_DIRECTORY": os.fspath(object_directory),
            },
        )


def read_diff(
    repository: Repository,
    base: Commit | str,
    head: Commit | str,
    *,
    require_changes: bool = True,
) -> DiffResult:
    """Read changed paths and the unified patch for ``base..head``.

    Args:
        repository: Resolved repository from :func:`open_repository`.
        base: Base commit-ish or an already pinned :class:`Commit`.
        head: Head commit-ish or an already pinned :class:`Commit`.
        require_changes: When true (the default), an empty range raises
            :class:`NoChangedFiles` explicitly. Set false only for callers that
            intentionally inspect an empty range.

    Raises:
        NoChangedFiles: The range has zero changed paths and
            ``require_changes`` is true.
    """

    if type(require_changes) is not bool:
        raise TypeError("require_changes must be a bool")

    base_commit = _coerce_commit(repository, base)
    head_commit = _coerce_commit(repository, head)
    changed_paths = read_changed_paths(repository, base_commit, head_commit)

    if not changed_paths:
        if require_changes:
            raise NoChangedFiles(
                "the pinned commit range contains no changed files: "
                f"{base_commit.sha}..{head_commit.sha}"
            )
        return DiffResult(
            base=base_commit,
            head=head_commit,
            changed_paths=(),
            patch=b"",
        )

    patch = read_patch(repository, base_commit, head_commit)
    return DiffResult(
        base=base_commit,
        head=head_commit,
        changed_paths=changed_paths,
        patch=patch,
    )


def _coerce_commit(repository: Repository, commit: Commit | str) -> Commit:
    if isinstance(commit, Commit):
        _validate_sha(commit.sha)
        return commit
    if isinstance(commit, str):
        return resolve_commit(repository, commit)
    raise TypeError("commit must be a Commit or a commit-ish string")


def _validate_ref(ref: str) -> None:
    if not isinstance(ref, str):
        raise TypeError("revision must be a string")
    if not ref or not ref.strip():
        raise InvalidRevision("revision must not be empty")
    if ref != ref.strip():
        raise InvalidRevision(f"revision has surrounding whitespace: {ref!r}")
    if ref.startswith("-"):
        raise InvalidRevision(f"revision must not start with '-': {ref!r}")
    if any(character in ref for character in ("\0", "\n", "\r")):
        raise InvalidRevision("revision must not contain NUL or line separators")


def _validate_repo_relative_path(path: str) -> None:
    if not isinstance(path, str):
        raise TypeError("path must be a repository-relative string")
    if not path:
        raise InvalidPath("path must not be empty")
    if "\0" in path:
        raise InvalidPath("path must not contain NUL")
    if path.startswith(("/", "\\")):
        raise InvalidPath(f"path must be repository-relative, not absolute: {path!r}")
    if _DRIVE_PREFIX.match(path):
        raise InvalidPath(f"path must not use a drive prefix: {path!r}")
    if "\\" in path:
        raise InvalidPath(f"path must use '/' separators, not backslashes: {path!r}")
    if path.startswith("-"):
        raise InvalidPath(f"path must not start with '-': {path!r}")
    if any(segment in ("", ".", "..") for segment in path.split("/")):
        raise InvalidPath(f"path must be canonical and remain inside the repository: {path!r}")
    try:
        os.fsencode(path)
    except UnicodeEncodeError as exc:
        raise InvalidPath(f"path cannot be encoded for this filesystem: {path!r}") from exc


def _validate_sha(sha: str) -> None:
    if not isinstance(sha, str) or _HEX_OBJECT_ID.fullmatch(sha) is None:
        raise InvalidRevision(f"commit SHA must be 40 or 64 lowercase hex digits: {sha!r}")


def _parse_commit_sha(output: bytes) -> str:
    raw = _strip_trailing_newline(output)
    if not raw or b"\n" in raw or b"\r" in raw:
        raise GitOutputError(f"unexpected rev-parse output: {output[:200]!r}")
    try:
        sha = raw.decode("ascii")
    except UnicodeDecodeError as exc:
        raise GitOutputError("rev-parse returned a non-ASCII commit id") from exc
    if _HEX_OBJECT_ID.fullmatch(sha) is None:
        raise GitOutputError(f"rev-parse returned an invalid commit id: {sha!r}")
    return sha


def _parse_ls_tree_entry(entry: bytes) -> tuple[bytes, bytes, bytes, bytes]:
    header, separator, path = entry.partition(b"\t")
    if not separator or not path:
        raise GitOutputError(f"malformed ls-tree entry: {entry[:200]!r}")
    fields = header.split(b" ")
    if len(fields) != 3 or not all(fields):
        raise GitOutputError(f"malformed ls-tree header: {header[:200]!r}")
    mode, object_type, object_id = fields
    return mode, object_type, object_id, path


def _decode_object_id(raw: bytes) -> str:
    try:
        object_id = raw.decode("ascii")
    except UnicodeDecodeError as exc:
        raise GitOutputError(f"non-ASCII object id: {raw[:200]!r}") from exc
    if _HEX_OBJECT_ID.fullmatch(object_id) is None:
        raise GitOutputError(f"invalid object id: {object_id!r}")
    return object_id


def _parse_blob_size(output: bytes) -> int:
    raw = _strip_trailing_newline(output)
    if not raw or not raw.isdigit():
        raise GitOutputError(f"unexpected cat-file size output: {output[:200]!r}")
    return int(raw)


def _parse_name_status(output: bytes) -> tuple[ChangedPath, ...]:
    tokens = _split_nul(output)
    changed: list[ChangedPath] = []
    index = 0

    while index < len(tokens):
        status_bytes = tokens[index]
        try:
            status = status_bytes.decode("ascii")
        except UnicodeDecodeError as exc:
            raise GitOutputError(f"non-ASCII diff status: {status_bytes!r}") from exc
        if not status or status[0] not in _NAME_STATUS_CODES:
            raise GitOutputError(f"unexpected diff status: {status!r}")

        if status[0] in "RC":
            if index + 2 >= len(tokens):
                raise GitOutputError("truncated rename/copy entry in name-status output")
            changed.append(
                ChangedPath(
                    status=status,
                    path=os.fsdecode(tokens[index + 2]),
                    old_path=os.fsdecode(tokens[index + 1]),
                )
            )
            index += 3
        else:
            if index + 1 >= len(tokens):
                raise GitOutputError("truncated entry in name-status output")
            changed.append(ChangedPath(status=status, path=os.fsdecode(tokens[index + 1])))
            index += 2

    return tuple(changed)


def _split_nul(output: bytes) -> list[bytes]:
    if not output:
        return []
    if not output.endswith(b"\0"):
        raise GitOutputError("NUL-delimited git output is missing its terminator")
    return output[:-1].split(b"\0")


def _strip_trailing_newline(output: bytes) -> bytes:
    if output.endswith(b"\r\n"):
        return output[:-2]
    if output.endswith(b"\n"):
        return output[:-1]
    return output


def _decode_single_line(output: bytes, label: str) -> str:
    raw = _strip_trailing_newline(output)
    if not raw:
        raise GitOutputError(f"git returned an empty {label}")
    if b"\n" in raw or b"\r" in raw:
        raise GitOutputError(f"git returned a multi-line {label}")
    return os.fsdecode(raw)


@lru_cache(maxsize=1)
def _git_executable() -> str:
    executable = shutil.which("git")
    if executable is None:
        raise GitUnavailable("git executable was not found on PATH")
    return executable


def _git_environment() -> dict[str, str]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in _ENV_VARS_TO_DROP and not key.startswith("GIT_TRACE")
    }
    environment.update(
        {
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_PAGER": "cat",
            "PAGER": "cat",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1",
        }
    )
    return environment


def _build_command(root: Path, arguments: Sequence[str]) -> list[str]:
    command = [
        _git_executable(),
        "--no-pager",
        "--no-optional-locks",
        # Replacement refs can substitute object content without changing IDs.
        "--no-replace-objects",
        "--literal-pathspecs",
        "-C",
        os.fspath(root),
    ]
    for key, value in _CONFIG_OVERRIDES:
        command.extend(("-c", f"{key}={value}"))
    command.extend(arguments)
    return command


@lru_cache(maxsize=64)
def _object_directory(repository: Repository) -> Path:
    output = _run_git(
        repository.root,
        ("rev-parse", "--path-format=absolute", "--git-path", "objects"),
    )
    path = Path(_decode_single_line(output, "object directory"))
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise RepositoryUnavailable(f"object directory is unavailable: {path}") from exc
    if not resolved.is_dir():
        raise RepositoryUnavailable(f"object directory is not a directory: {resolved}")
    return resolved


def _safe_temp_parent(repository: Repository) -> Path:
    # Linked worktrees keep the per-worktree git dir and common git dir outside
    # the worktree root, so all three locations must be excluded.
    excluded = {
        repository.root.resolve(),
        repository.git_dir.resolve(),
        _common_git_directory(repository),
    }
    candidates = (
        Path(tempfile.gettempdir()).resolve(),
        repository.root.parent.resolve(),
    )
    for candidate in candidates:
        if not any(candidate.is_relative_to(metadata) for metadata in excluded):
            return candidate
    raise GitError(
        "no temporary directory outside the repository and its Git metadata is available"
    )


@lru_cache(maxsize=64)
def _common_git_directory(repository: Repository) -> Path:
    output = _run_git(
        repository.root,
        ("rev-parse", "--path-format=absolute", "--git-common-dir"),
    )
    path = Path(_decode_single_line(output, "common git directory"))
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise RepositoryUnavailable(f"common Git directory is unavailable: {path}") from exc
    if not resolved.is_dir():
        raise RepositoryUnavailable(f"common Git directory is not a directory: {resolved}")
    return resolved


def _write_attribute_free_git_directory(git_directory: Path, head_sha: str) -> None:
    """Populate a minimal bare git dir with no local config or attributes."""

    object_format_version = 1 if len(head_sha) == 64 else 0
    config_lines = [
        "[core]",
        f"\trepositoryformatversion = {object_format_version}",
        "\tbare = true",
    ]
    if object_format_version == 1:
        config_lines.extend(("[extensions]", "\tobjectformat = sha256"))

    (git_directory / "refs").mkdir()
    (git_directory / "HEAD").write_text(
        "ref: refs/heads/main\n",
        encoding="ascii",
        newline="",
    )
    (git_directory / "config").write_text(
        "\n".join(config_lines) + "\n",
        encoding="ascii",
        newline="",
    )


def _run_git(
    root: Path,
    arguments: Sequence[str],
    *,
    environment_overrides: Mapping[str, str] | None = None,
) -> bytes:
    command = _build_command(root, arguments)
    environment = _git_environment()
    if environment_overrides is not None:
        environment.update(environment_overrides)
    try:
        completed = subprocess.run(  # noqa: B603 - fixed argument list, shell=False
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            shell=False,
            timeout=_COMMAND_TIMEOUT_SECONDS,
            env=environment,
        )
    except FileNotFoundError as exc:
        raise GitUnavailable("git executable was not found") from exc
    except subprocess.TimeoutExpired as exc:
        # Keep timeouts distinct so callers do not misread them as an invalid
        # revision or an unavailable repository.
        raise GitTimeout(command, _COMMAND_TIMEOUT_SECONDS) from exc
    except OSError as exc:
        raise GitUnavailable(f"git executable could not be started: {exc}") from exc

    if completed.returncode != 0:
        stderr = completed.stderr.decode("utf-8", errors="replace")
        raise GitCommandError(command, completed.returncode, stderr)

    return completed.stdout
