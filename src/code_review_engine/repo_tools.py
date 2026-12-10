"""Bounded, read-only repository tools for review workers.

The reader exposes exactly three operations: :meth:`RepositoryReader.read_file`,
:meth:`RepositoryReader.list_dir`, and :meth:`RepositoryReader.search_text`.
There is no write, rename, delete, checkout, branch, or shell operation in this
module, and repository content is only decoded as UTF-8 text; it is never
executed.

Path safety
-----------
Every caller-supplied path is treated as repository-relative.  Absolute paths,
drive/UNC forms, alternate data streams, Windows device names, NUL bytes, and
parent-directory (``..``) segments are rejected before any filesystem access.
The remaining path is resolved with symlinks followed and must stay under the
resolved repository root.  A symlink that points outside the root is therefore
rejected.  The resolved file is opened without following a final symlink where
the platform supports ``O_NOFOLLOW``, and the opened descriptor must be a
regular file, so directories and devices cannot be read as files.

Limitations
-----------
These checks are not an operating-system sandbox.  A concurrent filesystem
attacker can still race parent-directory or file replacement between
resolution and open; only a real sandbox or read-only mount can close that
window.  This module also does not isolate subprocesses, because it never
spawns them.  Path validation here must not be presented as a substitute for
the separate sandboxed deterministic-check execution required by FR-023.

Output bounds
-------------
Every textual payload is truncated at ``max_output_bytes`` UTF-8 bytes.  Results
expose a ``truncated`` flag rather than appending a marker to reviewed content,
so returned text never contains synthetic evidence.
"""

from __future__ import annotations

import errno
import io
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Final

DEFAULT_MAX_OUTPUT_BYTES: Final[int] = 256 * 1024

_RESERVED_WINDOWS_NAMES: Final[frozenset[str]] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "CONIN$",
        "CONOUT$",
        *(f"COM{number}" for number in range(1, 10)),
        *(f"LPT{number}" for number in range(1, 10)),
    }
)


class RepositoryReaderError(Exception):
    """Base class for a rejected or failed repository read."""


class InvalidRootError(RepositoryReaderError, ValueError):
    """The configured repository root is not an existing directory."""


class InvalidPathError(RepositoryReaderError, ValueError):
    """A caller-supplied path is malformed or forbidden."""


class PathOutsideRootError(InvalidPathError):
    """A path, or a symlink it traverses, resolves outside the repository root."""


class EntryNotFoundError(RepositoryReaderError, FileNotFoundError):
    """The requested repository entry does not exist."""


class NotAFileError(RepositoryReaderError, IsADirectoryError):
    """The requested entry is not a regular file."""


class DirectoryExpectedError(RepositoryReaderError, NotADirectoryError):
    """The requested entry is not a directory."""


class InvalidTextError(RepositoryReaderError, ValueError):
    """The requested entry is not bounded, NUL-free UTF-8 text."""


@dataclass(frozen=True, slots=True)
class FileContent:
    """Bounded contents of one regular text file."""

    path: str
    text: str
    truncated: bool


@dataclass(frozen=True, slots=True)
class DirEntry:
    """One directory entry, named relative to the repository root."""

    name: str
    path: str
    is_dir: bool
    is_symlink: bool


@dataclass(frozen=True, slots=True)
class DirListing:
    """A deterministic, bounded directory listing."""

    path: str
    entries: tuple[DirEntry, ...]
    truncated: bool


@dataclass(frozen=True, slots=True)
class TextMatch:
    """One matching line in one file.

    ``line_number`` and ``column`` are one-based.  ``line`` is the matching
    line, possibly truncated at the configured output budget; when truncated,
    the match column still refers to the full line.
    """

    path: str
    line_number: int
    column: int
    line: str


@dataclass(frozen=True, slots=True)
class SearchResult:
    """Deterministic, bounded literal-search results."""

    query: str
    matches: tuple[TextMatch, ...]
    truncated: bool


class _SkipFileError(Exception):
    """Internal signal: treat the current file as non-text and skip it."""


class RepositoryReader:
    """Read-only, path-contained access to a repository working tree.

    Args:
        root: Existing repository directory.  It is resolved once and becomes
            the containment anchor for every operation.
        max_output_bytes: Positive per-call output budget in UTF-8 bytes.
    """

    __slots__ = ("_max_output_bytes", "_root")

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    ) -> None:
        if type(max_output_bytes) is not int:
            raise TypeError("max_output_bytes must be an int")
        if max_output_bytes < 1:
            raise ValueError("max_output_bytes must be a positive integer")

        raw_root = _coerce_path(root, parameter="root")
        try:
            resolved_root = Path(raw_root).resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise InvalidRootError(
                f"repository root does not exist or cannot be resolved: {raw_root!r}"
            ) from exc

        if not resolved_root.is_dir():
            raise InvalidRootError(f"repository root is not a directory: {raw_root!r}")

        self._root = resolved_root
        self._max_output_bytes = max_output_bytes

    def read_file(self, path: str | os.PathLike[str]) -> FileContent:
        """Return bounded UTF-8 contents for one repository-relative file.

        Newlines are normalized to ``\\n`` so output is identical across
        platforms.  The ``truncated`` flag means the byte budget, not a newline
        conversion, shortened the file.

        Raises:
            InvalidPathError: The path is absolute, contains traversal, a
                drive/device form, or escapes the root.
            EntryNotFoundError: The file does not exist.
            NotAFileError: The path is a directory or other non-regular entry.
            InvalidTextError: The file is binary or not valid UTF-8 text.
        """
        target = self._resolve(path, parameter="path")
        display = self._display(target)
        data, truncated = self._read_bounded_bytes(target, display=display)
        text = _decode_utf8(data, truncated=truncated, display=display)
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        return FileContent(path=display, text=text, truncated=truncated)

    def list_dir(self, path: str | os.PathLike[str] = ".") -> DirListing:
        """Return a deterministic, bounded listing of one directory.

        Entries are sorted by case-folded name with the original name as a
        tie-breaker.  The output budget counts ``path + newline`` per entry.
        """
        target = self._resolve(path, parameter="path")
        display = self._display(target)

        if not target.is_dir():
            raise DirectoryExpectedError(f"cannot list a non-directory entry: {display!r}")

        try:
            with os.scandir(target) as iterator:
                scanned = list(iterator)
        except NotADirectoryError as exc:
            raise DirectoryExpectedError(f"cannot list a non-directory entry: {display!r}") from exc
        except OSError as exc:
            raise RepositoryReaderError(f"cannot list directory {display!r}: {exc}") from exc

        scanned.sort(key=lambda entry: (entry.name.casefold(), entry.name))

        entries: list[DirEntry] = []
        used = 0
        truncated = False
        prefix = "" if display == "." else f"{display}/"

        for index, entry in enumerate(scanned):
            entry_path = f"{prefix}{entry.name}"
            cost = len(entry_path.encode("utf-8")) + 1
            if used + cost > self._max_output_bytes:
                truncated = index < len(scanned)
                break
            used += cost
            try:
                is_symlink = entry.is_symlink()
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError as exc:
                raise RepositoryReaderError(
                    f"cannot inspect directory entry {entry_path!r}: {exc}"
                ) from exc
            entries.append(
                DirEntry(
                    name=entry.name,
                    path=entry_path,
                    is_dir=is_dir,
                    is_symlink=is_symlink,
                )
            )

        return DirListing(
            path=display,
            entries=tuple(entries),
            truncated=truncated,
        )

    def search_text(
        self,
        query: str,
        path: str | os.PathLike[str] = ".",
    ) -> SearchResult:
        """Search for a case-sensitive literal string under a file or directory.

        Searches are recursive for directories, do not follow directory
        symlinks, and skip symlinked files that resolve outside the search
        root.  Non-UTF-8 or NUL-containing files are skipped.  Matches are
        ordered by repository-relative path, then line number.

        Args:
            query: Non-empty literal text without line breaks or NUL bytes.
            path: Repository-relative file or directory to search.

        Raises:
            TypeError: ``query`` is not a string.
            ValueError: ``query`` is empty or contains a line break or NUL.
            InvalidPathError: ``path`` is malformed or escapes the root.
            EntryNotFoundError: ``path`` does not exist.
        """
        if not isinstance(query, str):
            raise TypeError("query must be a string")
        if not query:
            raise ValueError("query must be a non-empty string")
        if "\x00" in query:
            raise ValueError("query must not contain NUL bytes")
        if "\n" in query or "\r" in query:
            raise ValueError("query must be a single line of literal text")

        target = self._resolve(path, parameter="path")
        candidates = self._collect_search_files(target)

        matches: list[TextMatch] = []
        remaining = self._max_output_bytes
        truncated = False
        stop = False

        for display, resolved in candidates:
            if stop:
                break

            file_match_start = len(matches)
            remaining_start = remaining
            truncated_start = truncated

            try:
                matches, remaining, stop = self._search_one_file(
                    resolved,
                    display=display,
                    query=query,
                    matches=matches,
                    remaining=remaining,
                )
            except _SkipFileError:
                # Only binary/non-UTF-8 files are deliberate exclusions.
                # Permission, I/O, and path-race errors are actionable and
                # must propagate rather than look like a clean search.
                del matches[file_match_start:]
                remaining = remaining_start
                truncated = truncated_start

            if stop:
                truncated = True

        return SearchResult(query=query, matches=tuple(matches), truncated=truncated)

    def _search_one_file(
        self,
        path: Path,
        *,
        display: str,
        query: str,
        matches: list[TextMatch],
        remaining: int,
    ) -> tuple[list[TextMatch], int, bool]:
        """Append bounded matches from one file, or raise ``_SkipFileError``."""
        descriptor = self._open_regular(path, display=display)
        stop = False

        try:
            with os.fdopen(descriptor, "rb") as binary:
                with io.TextIOWrapper(binary, encoding="utf-8", errors="strict") as text_handle:
                    for line_number, raw_line in enumerate(text_handle, 1):
                        line = raw_line.rstrip("\r\n")
                        if "\x00" in line:
                            raise _SkipFileError
                        if query not in line:
                            continue

                        column = line.find(query) + 1
                        fixed_cost = (
                            len(display.encode("utf-8"))
                            + len(str(line_number))
                            + len(str(column))
                            + 3
                        )
                        if fixed_cost >= remaining:
                            stop = True
                            break

                        available = remaining - fixed_cost
                        excerpt = _truncate_utf8(line, available)
                        matches.append(
                            TextMatch(
                                path=display,
                                line_number=line_number,
                                column=column,
                                line=excerpt,
                            )
                        )
                        remaining -= fixed_cost + len(excerpt.encode("utf-8"))

                        if len(excerpt) != len(line):
                            stop = True
                            break
        except UnicodeDecodeError as exc:
            raise _SkipFileError from exc
        except OSError as exc:
            raise RepositoryReaderError(f"cannot read file {display!r}: {exc}") from exc

        return matches, remaining, stop

    def _collect_search_files(self, target: Path) -> tuple[tuple[str, Path], ...]:
        """Return deterministically ordered (display path, resolved path) pairs."""
        if target.is_file():
            return ((self._display(target), target),)
        if not target.is_dir():
            raise NotAFileError(
                f"search path is not a regular file or directory: {self._display(target)!r}"
            )

        candidates: list[tuple[str, Path]] = []

        def _raise_walk_error(error: OSError) -> None:
            raise RepositoryReaderError(
                f"cannot traverse directory during search: {error}"
            ) from error

        try:
            for directory, _dirnames, filenames in os.walk(
                target,
                topdown=True,
                followlinks=False,
                onerror=_raise_walk_error,
            ):
                directory_path = Path(directory)
                for filename in filenames:
                    candidate = directory_path / filename
                    try:
                        resolved = candidate.resolve(strict=True)
                    except (OSError, RuntimeError):
                        continue
                    if not _is_within(resolved, target):
                        continue
                    if not resolved.is_file():
                        continue
                    candidates.append((self._display(candidate), resolved))
        except RepositoryReaderError:
            raise
        except OSError as exc:
            raise RepositoryReaderError(f"cannot traverse directory during search: {exc}") from exc

        candidates.sort(key=lambda item: (item[0].casefold(), item[0]))
        return tuple(candidates)

    def _resolve(self, value: str | os.PathLike[str], *, parameter: str) -> Path:
        raw = _coerce_path(value, parameter=parameter)
        _validate_relative_path(raw)

        try:
            resolved = (self._root / raw).resolve(strict=True)
        except FileNotFoundError as exc:
            raise EntryNotFoundError(
                f"{parameter} does not exist under the repository root: {raw!r}"
            ) from exc
        except (OSError, RuntimeError) as exc:
            raise InvalidPathError(f"cannot resolve {parameter} {raw!r}: {exc}") from exc

        if not _is_within(resolved, self._root):
            raise PathOutsideRootError(f"{parameter} resolves outside the repository root: {raw!r}")
        return resolved

    def _read_bounded_bytes(self, path: Path, *, display: str) -> tuple[bytes, bool]:
        descriptor = self._open_regular(path, display=display)
        try:
            with os.fdopen(descriptor, "rb") as handle:
                data = handle.read(self._max_output_bytes + 1)
        except OSError as exc:
            raise RepositoryReaderError(f"cannot read file {display!r}: {exc}") from exc

        if len(data) > self._max_output_bytes:
            return data[: self._max_output_bytes], True
        return data, False

    def _open_regular(self, path: Path, *, display: str) -> int:
        if path.is_dir():
            raise NotAFileError(f"cannot read directory as a file: {display!r}")

        flags = os.O_RDONLY
        flags |= getattr(os, "O_BINARY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)

        try:
            descriptor = os.open(path, flags)
        except IsADirectoryError as exc:
            raise NotAFileError(f"cannot read directory as a file: {display!r}") from exc
        except FileNotFoundError as exc:
            raise EntryNotFoundError(f"file no longer exists: {display!r}") from exc
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise InvalidPathError(
                    f"refusing to follow a changed symlink for {display!r}"
                ) from exc
            raise RepositoryReaderError(f"cannot open file {display!r}: {exc}") from exc

        try:
            mode = os.fstat(descriptor).st_mode
            if stat.S_ISDIR(mode):
                raise NotAFileError(f"cannot read directory as a file: {display!r}")
            if not stat.S_ISREG(mode):
                raise NotAFileError(f"not a regular file: {display!r}")
        except BaseException:
            os.close(descriptor)
            raise

        return descriptor

    def _display(self, path: Path) -> str:
        try:
            relative = path.relative_to(self._root)
        except ValueError as exc:
            raise PathOutsideRootError("resolved path is outside the repository root") from exc
        return relative.as_posix() or "."


def _coerce_path(value: object, *, parameter: str) -> str:
    if isinstance(value, str):
        raw = value
    elif isinstance(value, os.PathLike):
        raw_value = os.fspath(value)
        if not isinstance(raw_value, str):
            raise TypeError(f"{parameter} must be a str or os.PathLike[str]")
        raw = raw_value
    else:
        raise TypeError(f"{parameter} must be a str or os.PathLike[str]")

    if "\x00" in raw:
        raise InvalidPathError(f"{parameter} must not contain NUL bytes")
    return raw


def _validate_relative_path(raw: str) -> None:
    if not raw.strip():
        raise InvalidPathError("path must be a non-empty repository-relative path")

    if _is_absolute_like(raw):
        raise InvalidPathError(f"absolute paths are not allowed: {raw!r}")
    if ":" in raw:
        raise InvalidPathError("drive letters and alternate data streams are not allowed")

    parts = raw.replace("\\", "/").split("/")
    for part in parts:
        if part in {"", "."}:
            continue
        # Windows strips trailing dots/spaces from each component.  Reject any
        # component that could normalize into ".." (or become empty) first.
        if part.rstrip(" .") in {"", ".."}:
            raise InvalidPathError("parent-directory traversal ('..') is not allowed")
        if _is_reserved_windows_name(part):
            raise InvalidPathError(
                f"Windows device name is not allowed in a repository path: {part!r}"
            )


def _is_absolute_like(raw: str) -> bool:
    if raw.startswith(("/", "\\")):
        return True
    drive, _tail = os.path.splitdrive(raw)
    return bool(drive) or (len(raw) >= 2 and raw[1] == ":")


def _is_reserved_windows_name(part: str) -> bool:
    if not part or part in {".", ".."}:
        return False
    stem = part.split(".", 1)[0].rstrip(" ").upper()
    return stem in _RESERVED_WINDOWS_NAMES


def _is_within(path: Path, root: Path) -> bool:
    try:
        common = os.path.commonpath((os.fspath(root), os.fspath(path)))
    except ValueError:
        return False
    return os.path.normcase(common) == os.path.normcase(os.fspath(root))


def _truncate_utf8(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[:limit].decode("utf-8", errors="ignore")


def _decode_utf8(data: bytes, *, truncated: bool, display: str) -> str:
    if b"\x00" in data:
        raise InvalidTextError(f"file is binary (contains NUL bytes): {display!r}")

    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        if truncated and exc.reason == "unexpected end of data":
            try:
                return data[: exc.start].decode("utf-8")
            except UnicodeDecodeError as nested:
                raise InvalidTextError(f"file is not valid UTF-8 text: {display!r}") from nested
        raise InvalidTextError(f"file is not valid UTF-8 text: {display!r}") from exc


__all__ = [
    "DEFAULT_MAX_OUTPUT_BYTES",
    "DirEntry",
    "DirListing",
    "DirectoryExpectedError",
    "EntryNotFoundError",
    "FileContent",
    "InvalidPathError",
    "InvalidRootError",
    "InvalidTextError",
    "NotAFileError",
    "PathOutsideRootError",
    "RepositoryReader",
    "RepositoryReaderError",
    "SearchResult",
    "TextMatch",
]
