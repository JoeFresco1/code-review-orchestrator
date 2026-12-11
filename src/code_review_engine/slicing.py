"""Deterministic, read-only review slicing for diff and cold modes (FR-001/002/003).

The partitioner is a pure function over caller-supplied inputs:

* a pinned inventory of repository-relative paths,
* the changed paths of a pinned ``base..head`` range,
* an injectable per-path patch reader,
* an injectable per-path source reader used only for static Python analysis,
* the run's scope limits.

It never reads the repository itself, never writes a file, and never executes
repository code.  Python dependencies are derived from the standard library
``ast`` parser; parsing is not execution.  Slicing never consults a model.

Exclusion rules (recorded as :class:`Exclusion` values)
-------------------------------------------------------
* ``lockfile``: well-known lock files and every ``*.lock`` file.
* ``vendor``: dependency directories such as ``vendor/``, ``node_modules/``,
  ``third_party/``, and virtual environments.
* ``generated``: build/output directories (``dist/``, ``build/``,
  ``__pycache__/``, ...), generated directory names, source maps, and
  generated-code filename markers (``*.min.js``, ``*_pb2.py``, ...).
* ``binary``: binary/image/archive extensions and OS metadata files.

Python reference coverage
-------------------------
One-hop callers and callees are static import edges between reviewable Python
files (module imports and ``from`` imports, including relative imports).
Imports are matched exactly and, for normal package imports, below conventional
``src/`` and ``lib/`` source roots.  An unresolved import whose top-level
package exists below one of those roots is reported as an internal-import gap,
not as an external dependency.  The graph is one hop only.  Dynamic imports,
runtime dispatch, modules without source text, syntax errors, ambiguous module
names, and unsupported languages are reported as coverage gaps rather than
treated as "no dependencies".  Source text containing
surrogate escapes from non-UTF-8 bytes is reconstructed and decoded using its
PEP 263 coding cookie (or UTF-8 BOM) when possible; a leading BOM is tolerated.
Undecodable or unparseable source is recorded as a gap, never as an invented
dependency, and source bytes are not retained or rewritten.

When one import name maps to multiple inventory files at the same resolvable
location (for example a ``.py`` implementation and its ``.pyi`` stub, or
``pkg.py`` and ``pkg/__init__.py``), all candidates are attached to the
reference graph and an explicit ambiguity coverage gap records the collision.
Arbitrary suffix matches, such as a fixture copy or an unrelated nested module,
are never attached; a gap records the discarded candidates.  Top-level
standard-library and third-party imports are not resolved into nested internal
files with the same leaf name; such shadowing candidates are reported as gaps.
A repository-root ``__init__.py`` has no package identity but is still indexed
for absolute imports; relative imports from it are recorded as gaps.

Limits and the oversized single-file exception
----------------------------------------------
Diff slices are split deterministically by ``max_target_files`` and
``max_patch_bytes``.  Cold slices are split by ``max_target_files``.  When one
file's patch alone exceeds ``max_patch_bytes`` it cannot be split further: it
is emitted as its own one-file slice, listed in
:attr:`SlicingResult.oversized_files`, and described in ``coverage_gaps``.
:attr:`SlicingResult.compliant` is then ``False``; the result never claims
SC-009 conformance for that slice.

Context files cannot be split without duplicating targets, so a slice whose
desired context exceeds ``max_context_files`` is truncated deterministically and
the dropped count plus a bounded sample is recorded in ``coverage_gaps``.
Immediate callers/callees are attached before changed schema/config files so a
tight context budget does not hide FR-002 references behind generic JSON/YAML.
Manifests are computed by the repository's deterministic surface profiler; no
model participates in slicing.
"""

from __future__ import annotations

import ast
import io
import os
import re
import sys
import tokenize
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

from code_review_engine.git_reader import ChangedPath, NoChangedFiles
from code_review_engine.schemas import ReviewMode, ReviewSlice
from code_review_engine.surface import profile_surface

__all__ = [
    "Exclusion",
    "NoReviewableChanges",
    "PatchReader",
    "ScopeLimits",
    "SlicingError",
    "SlicingInvariantError",
    "SlicingResult",
    "SourceReader",
    "exclusion_reason",
    "partition_cold",
    "partition_diff",
    "partition_slices",
]

PatchReader = Callable[[str], str]
SourceReader = Callable[[str], str | None]

_MAX_GAP_SAMPLE = 5


class SlicingError(RuntimeError):
    """Base class for deterministic slicing failures."""


class NoReviewableChanges(NoChangedFiles):
    """The input contains no changed reviewable file (FR-002)."""


class SlicingInvariantError(SlicingError):
    """A partition invariant (coverage, disjointness, or limits) was violated."""


# ---------------------------------------------------------------------------
# Public value objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ScopeLimits:
    """Configured slice bounds.  Values are supplied by run configuration."""

    max_target_files: int
    max_context_files: int
    max_patch_bytes: int

    def __post_init__(self) -> None:
        _require_int("max_target_files", self.max_target_files, minimum=1)
        _require_int("max_context_files", self.max_context_files, minimum=0)
        _require_int("max_patch_bytes", self.max_patch_bytes, minimum=0)


@dataclass(frozen=True, slots=True)
class Exclusion:
    """One path excluded from slicing and the rule that excluded it."""

    path: str
    rule: str


@dataclass(frozen=True, slots=True)
class SlicingResult:
    """The complete deterministic partition of one run's scope."""

    mode: ReviewMode
    slices: tuple[ReviewSlice, ...]
    coverage_gaps: tuple[str, ...]
    exclusions: tuple[Exclusion, ...]
    oversized_files: tuple[str, ...]

    @property
    def compliant(self) -> bool:
        """Whether every emitted slice is within the configured scope limits."""

        return not self.oversized_files

    @property
    def target_files(self) -> tuple[str, ...]:
        """The sorted union of all slice target files."""

        union = {path for review_slice in self.slices for path in review_slice.targetFiles}
        return tuple(sorted(union, key=_path_key))


def _require_int(name: str, value: object, *, minimum: int) -> None:
    if type(value) is not int:
        raise TypeError(f"{name} must be an int")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")


# ---------------------------------------------------------------------------
# Path normalization and deterministic ordering
# ---------------------------------------------------------------------------


_DRIVE_PREFIX = re.compile(r"[A-Za-z]:")


def _path_key(path: str) -> bytes:
    """Sort by raw filesystem bytes so unicode and surrogate names are stable."""

    return os.fsencode(path)


def _normalize_path(raw: object) -> str:
    if not isinstance(raw, str):
        raise TypeError("every path must be a string")
    if not raw:
        raise ValueError("paths must be non-empty")
    if "\0" in raw:
        raise ValueError("paths must not contain NUL bytes")

    path = raw.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    if path.startswith("/") or _DRIVE_PREFIX.match(path):
        raise ValueError(f"paths must be repository-relative: {raw!r}")
    if any(segment in ("", ".", "..") for segment in path.split("/")):
        raise ValueError(f"paths must be canonical and remain inside the repository: {raw!r}")
    return path


def _normalize_inventory(inventory: Sequence[str]) -> tuple[str, ...]:
    if isinstance(inventory, (str, bytes)) or not isinstance(inventory, Sequence):
        raise TypeError("inventory must be a non-string sequence of repository-relative paths")
    unique = {_normalize_path(path) for path in inventory}
    return tuple(sorted(unique, key=_path_key))


def _normalize_changed(changed_paths: Sequence[ChangedPath]) -> tuple[ChangedPath, ...]:
    if isinstance(changed_paths, (str, bytes)) or not isinstance(changed_paths, Sequence):
        raise TypeError("changed_paths must be a non-string sequence of ChangedPath values")

    ordered: list[ChangedPath] = []
    for item in changed_paths:
        if not isinstance(item, ChangedPath):
            raise TypeError("every changed path must be a ChangedPath")
        status = item.status
        if not isinstance(status, str) or not status or status[0] not in "ACDMRTUXB":
            raise ValueError(f"unsupported changed-path status: {status!r}")
        path = _normalize_path(item.path)
        old_path = _normalize_path(item.old_path) if item.old_path is not None else None
        ordered.append(ChangedPath(status=status, path=path, old_path=old_path))

    ordered.sort(key=lambda entry: (_path_key(entry.path), entry.status, entry.old_path or ""))
    by_path: dict[str, ChangedPath] = {}
    for entry in ordered:
        by_path.setdefault(entry.path, entry)
    return tuple(by_path[path] for path in sorted(by_path, key=_path_key))


# ---------------------------------------------------------------------------
# Documented exclusions
# ---------------------------------------------------------------------------


_LOCKFILE_NAMES = frozenset(
    {
        "package-lock.json",
        "npm-shrinkwrap.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "bun.lockb",
        "poetry.lock",
        "pdm.lock",
        "pipfile.lock",
        "uv.lock",
        "cargo.lock",
        "composer.lock",
        "gemfile.lock",
        "go.sum",
        "mix.lock",
        "pubspec.lock",
        "deno.lock",
        "flake.lock",
        "packages.lock.json",
        "podfile.lock",
        "gradle.lockfile",
    }
)

_VENDOR_DIRECTORIES = frozenset(
    {
        "vendor",
        "vendors",
        "third_party",
        "third-party",
        "thirdparty",
        "node_modules",
        "bower_components",
        "site-packages",
        ".venv",
        "venv",
        "virtualenv",
        ".tox",
        ".nox",
    }
)

_GENERATED_DIRECTORIES = frozenset(
    {
        "dist",
        "build",
        "out",
        "target",
        "coverage",
        "htmlcov",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".next",
        ".nuxt",
        ".svelte-kit",
        ".gradle",
        "generated",
        "gen",
        ".git",
        ".hg",
        ".svn",
        "obj",
        ".eggs",
    }
)

_GENERATED_NAME_SUFFIXES = (
    ".min.js",
    ".min.css",
    ".bundle.js",
    ".chunk.js",
    "_pb2.py",
    "_pb2_grpc.py",
    "_grpc_pb2.py",
    ".g.dart",
    ".designer.cs",
    ".g.cs",
    ".pb.go",
    ".pb.cc",
    ".pb.h",
    ".map",
)
_GENERATED_NAME_INFIXES = (".generated.",)

_BINARY_EXTENSIONS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".bmp",
        ".tif",
        ".tiff",
        ".svgz",
        ".pdf",
        ".zip",
        ".gz",
        ".tgz",
        ".tar",
        ".bz2",
        ".xz",
        ".7z",
        ".rar",
        ".jar",
        ".war",
        ".ear",
        ".class",
        ".pyc",
        ".pyo",
        ".so",
        ".dll",
        ".dylib",
        ".exe",
        ".bin",
        ".o",
        ".a",
        ".lib",
        ".obj",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".eot",
        ".mp3",
        ".mp4",
        ".m4a",
        ".mov",
        ".avi",
        ".wav",
        ".flac",
        ".ogg",
        ".webm",
        ".mkv",
        ".wasm",
        ".db",
        ".sqlite",
        ".sqlite3",
        ".realm",
        ".pkl",
        ".pickle",
        ".npy",
        ".npz",
        ".pt",
        ".pth",
        ".onnx",
    }
)

_BINARY_NAMES = frozenset({".ds_store", "thumbs.db", "desktop.ini"})


def exclusion_reason(path: str) -> str | None:
    """Return the documented exclusion rule for *path*, or ``None``.

    Paths are normalized exactly like slicing inputs.  Rule precedence is
    lockfile, vendor, generated, then binary; the first match wins.
    """

    return _exclusion_reason(_normalize_path(path))


def _exclusion_reason(path: str) -> str | None:
    parts = path.split("/")
    name = parts[-1].lower()
    directories = [part.lower() for part in parts[:-1]]
    suffix = PurePosixPath(name).suffix.lower()

    if name in _LOCKFILE_NAMES or name.endswith(".lock") or name in {"go.sum", "gradle.lockfile"}:
        return "lockfile"
    if any(directory in _VENDOR_DIRECTORIES for directory in directories):
        return "vendor"
    if any(
        directory in _GENERATED_DIRECTORIES or directory.endswith(".egg-info")
        for directory in directories
    ):
        return "generated"
    if name.endswith(_GENERATED_NAME_SUFFIXES) or any(
        marker in name for marker in _GENERATED_NAME_INFIXES
    ):
        return "generated"
    if name in _BINARY_NAMES or suffix in _BINARY_EXTENSIONS:
        return "binary"
    return None


def _split_reviewable(
    paths: Sequence[str],
) -> tuple[tuple[str, ...], tuple[Exclusion, ...]]:
    reviewable: list[str] = []
    exclusions: list[Exclusion] = []
    for path in paths:
        reason = _exclusion_reason(path)
        if reason is None:
            reviewable.append(path)
        else:
            exclusions.append(Exclusion(path=path, rule=reason))
    exclusions.sort(key=lambda item: (_path_key(item.path), item.rule))
    return tuple(reviewable), tuple(exclusions)


# ---------------------------------------------------------------------------
# Deterministic subsystem grouping
# ---------------------------------------------------------------------------


_SUBSYSTEM_ORDER: dict[str, int] = {
    "entrypoints": 0,
    "domain": 1,
    "database": 2,
    "jobs": 3,
    "infrastructure": 4,
    "tests": 5,
    "docs": 6,
}

_TEST_DIRECTORIES = frozenset(
    {"test", "tests", "__tests__", "spec", "specs", "cypress", "e2e", "testdata"}
)
_TEST_NAMES = frozenset({"conftest.py", "pytest.ini", "tox.ini", "noxfile.py"})

_DOC_DIRECTORIES = frozenset({"doc", "docs", "documentation", "runbooks"})
_DOC_NAME_PREFIXES = (
    "readme",
    "changelog",
    "changes",
    "contributing",
    "license",
    "copying",
    "code_of_conduct",
    "security",
    "authors",
)
_DOC_SUFFIXES = (".md", ".mdx", ".markdown", ".rst", ".adoc")

_SKIP_COMPONENTS = frozenset(
    {
        "src",
        "lib",
        "libs",
        "app",
        "apps",
        "packages",
        "package",
        "services",
        "service",
        "internal",
        "pkg",
        "modules",
        "module",
        "source",
        "sources",
        "python",
        "java",
        "go",
    }
)

_DATABASE_DIRECTORIES = frozenset(
    {
        "db",
        "database",
        "databases",
        "migration",
        "migrations",
        "sql",
        "schema",
        "schemas",
        "alembic",
        "prisma",
    }
)
_DATABASE_EXTENSIONS = frozenset({".sql", ".prisma", ".graphql", ".gql", ".proto", ".avsc", ".xsd"})

_JOB_DIRECTORIES = frozenset(
    {
        "job",
        "jobs",
        "worker",
        "workers",
        "task",
        "tasks",
        "queue",
        "queues",
        "consumer",
        "consumers",
        "producer",
        "producers",
        "celery",
        "cron",
        "scheduler",
        "schedules",
    }
)
_JOB_STEMS = frozenset({"worker", "job", "task", "consumer", "producer", "cron", "scheduler"})

_ENTRYPOINT_DIRECTORIES = frozenset(
    {
        "api",
        "apis",
        "route",
        "routes",
        "router",
        "routers",
        "handler",
        "handlers",
        "controller",
        "controllers",
        "endpoint",
        "endpoints",
        "view",
        "views",
        "webhook",
        "webhooks",
    }
)
_ENTRYPOINT_NAMES = frozenset(
    {
        "main.py",
        "__main__.py",
        "app.py",
        "server.py",
        "cli.py",
        "wsgi.py",
        "asgi.py",
        "manage.py",
        "index.js",
        "index.ts",
        "index.jsx",
        "index.tsx",
        "main.js",
        "main.ts",
        "main.jsx",
        "main.tsx",
        "server.js",
        "server.ts",
        "app.js",
        "app.ts",
        "app.jsx",
        "app.tsx",
        "cmd.py",
    }
)

_INFRA_DIRECTORIES = frozenset(
    {
        "infra",
        "infrastructure",
        "deploy",
        "deployment",
        "deployments",
        "k8s",
        "kubernetes",
        "helm",
        "terraform",
        "ansible",
        "docker",
        ".github",
        "ci",
        ".ci",
        "ops",
        "config",
        "configs",
        "env",
        "environments",
    }
)
_INFRA_NAMES = frozenset(
    {
        "dockerfile",
        "docker-compose.yml",
        "docker-compose.yaml",
        "compose.yml",
        "compose.yaml",
        "makefile",
        "procfile",
        "vagrantfile",
        "pyproject.toml",
        "setup.cfg",
        "setup.py",
        "tox.ini",
        "noxfile.py",
        "package.json",
        "tsconfig.json",
        "requirements.txt",
        "pipfile",
        ".gitignore",
        ".gitattributes",
        ".editorconfig",
        ".dockerignore",
    }
)
_INFRA_EXTENSIONS = frozenset({".tf", ".tfvars", ".hcl", ".nomad"})

_CONFIG_EXTENSIONS = frozenset(
    {".ini", ".cfg", ".conf", ".toml", ".yaml", ".yml", ".json", ".xml", ".properties", ".env"}
)


def _is_test_path(path: str) -> bool:
    parts = [part.lower() for part in path.split("/")]
    name = parts[-1]
    if any(part in _TEST_DIRECTORIES for part in parts[:-1]):
        return True
    if name in _TEST_NAMES:
        return True
    if name.startswith("test_") and name.endswith((".py", ".js", ".ts", ".tsx")):
        return True
    return name.endswith(
        ("_test.py", "_test.go", "_test.rb", "_tests.py", "_spec.rb", "-test.js", "-test.ts")
    ) or any(
        marker in name
        for marker in (".test.", ".spec.", "test.java", "tests.cs", "test.kt", "test.scala")
    )


def _is_doc_path(path: str) -> bool:
    parts = [part.lower() for part in path.split("/")]
    name = parts[-1]
    if any(part in _DOC_DIRECTORIES for part in parts[:-1]):
        return True
    suffix = PurePosixPath(name).suffix.lower()
    if any(name.startswith(prefix) for prefix in _DOC_NAME_PREFIXES):
        # README/CHANGELOG/LICENSE-style names are documentation unless they
        # are actual source files (for example ``security.py``).
        return suffix not in _SOURCE_CODE_SUFFIXES
    return name.endswith(_DOC_SUFFIXES)


def _component(path: str) -> str:
    for part in path.split("/")[:-1]:
        lowered = part.lower()
        if lowered.startswith(".") or lowered in _SKIP_COMPONENTS:
            continue
        return part
    return "root"


def _subsystem(path: str) -> tuple[str, str]:
    parts = [part.lower() for part in path.split("/")]
    name = parts[-1]
    directories = parts[:-1]
    stem = name.rsplit(".", 1)[0]
    component = _component(path)

    if _is_test_path(path):
        return "tests", component
    if _is_doc_path(path):
        return "docs", component
    if any(directory in _DATABASE_DIRECTORIES for directory in directories) or any(
        part in name for part in ("migration", "schema")
    ):
        return "database", component
    if PurePosixPath(name).suffix.lower() in _DATABASE_EXTENSIONS:
        return "database", component
    if any(directory in _JOB_DIRECTORIES for directory in directories) or stem in _JOB_STEMS:
        return "jobs", component
    if any(directory in _ENTRYPOINT_DIRECTORIES for directory in directories):
        return "entrypoints", component
    if name in _ENTRYPOINT_NAMES:
        return "entrypoints", component
    if (
        any(directory in _INFRA_DIRECTORIES for directory in directories)
        or name in _INFRA_NAMES
        or name.startswith(".env")
        or PurePosixPath(name).suffix.lower() in _INFRA_EXTENSIONS
        or (len(parts) == 1 and PurePosixPath(name).suffix.lower() in _CONFIG_EXTENSIONS)
    ):
        return "infrastructure", component
    return "domain", component


def _group_sort_key(key: tuple[str, str]) -> tuple[int, bytes]:
    return _SUBSYSTEM_ORDER[key[0]], _path_key(key[1])


def _is_schema_path(path: str) -> bool:
    parts = [part.lower() for part in path.split("/")]
    name = parts[-1]
    if PurePosixPath(name).suffix.lower() in _DATABASE_EXTENSIONS:
        return True
    return (
        any(
            directory in {"migration", "migrations", "schema", "schemas", "alembic", "prisma"}
            for directory in parts[:-1]
        )
        or "schema" in name
    )


def _is_config_path(path: str) -> bool:
    name = path.split("/")[-1].lower()
    return (
        name.startswith(".env")
        or name in _INFRA_NAMES
        or PurePosixPath(name).suffix.lower() in _CONFIG_EXTENSIONS
    )


def _is_schema_or_config(path: str) -> bool:
    return _is_schema_path(path) or _is_config_path(path)


# ---------------------------------------------------------------------------
# Python static import index (one hop)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _ImportSpec:
    module: str
    level: int
    names: tuple[str, ...]
    is_from: bool


@dataclass(frozen=True, slots=True)
class _PyModule:
    path: str
    full_name: str
    is_init: bool
    imports: tuple[_ImportSpec, ...]


def _is_python(path: str) -> bool:
    return path.lower().endswith((".py", ".pyi"))


def _module_name(path: str) -> str:
    parts = path.split("/")
    filename = parts[-1]
    stem = filename.rsplit(".", 1)[0]
    if stem == "__init__":
        parts = parts[:-1]
    else:
        parts[-1] = stem
    return ".".join(parts)


_SOURCE_ROOT_NAMES = frozenset({"src", "lib"})


def _source_root_module_name(path: str) -> str | None:
    """Return the import name below a conventional source root, if any."""

    parts = path.split("/")
    if len(parts) < 2 or parts[0].lower() not in _SOURCE_ROOT_NAMES:
        return None
    name = _module_name("/".join(parts[1:]))
    return name or None


def _prepare_python_source(
    path: str,
    source: str,
    gaps: set[str],
) -> str | None:
    """Return parseable Python text without altering repository evidence.

    ``source_reader`` values normally come from bytes decoded with
    ``surrogateescape``.  Such text cannot be passed directly to ``ast.parse``
    because the parser re-encodes it as UTF-8.  When surrogate escapes are
    present, reconstruct the original bytes and decode them using PEP 263
    (coding cookie) or the UTF-8 BOM, exactly as Python's tokenizer would.
    A leading UTF-8 BOM is stripped from already-decoded text.  If recovery is
    impossible, no dependency edge is invented and an explicit gap is recorded.
    """

    if not any("\ud800" <= character <= "\udfff" for character in source):
        return source[1:] if source.startswith("\ufeff") else source

    try:
        raw = source.encode("utf-8", errors="surrogateescape")
    except UnicodeEncodeError:
        gaps.add(
            f"Python source for {path} contains unrecoverable surrogate escapes; "
            "one-hop callers/callees were not resolved"
        )
        return None

    try:
        encoding, _lines = tokenize.detect_encoding(io.BytesIO(raw).readline)
        decoded = raw.decode(encoding)
    except (LookupError, SyntaxError, UnicodeDecodeError):
        gaps.add(
            f"Python source for {path} could not be decoded using its declared "
            "encoding; one-hop callers/callees were not resolved"
        )
        return None

    if decoded.startswith("\ufeff"):
        decoded = decoded[1:]
    return decoded


def _parse_imports(tree: ast.AST) -> tuple[_ImportSpec, ...]:
    specs: list[_ImportSpec] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                specs.append(_ImportSpec(module=alias.name, level=0, names=(), is_from=False))
        elif isinstance(node, ast.ImportFrom):
            specs.append(
                _ImportSpec(
                    module=node.module or "",
                    level=node.level,
                    names=tuple(alias.name for alias in node.names),
                    is_from=True,
                )
            )
    return tuple(specs)


def _relative_base(module: _PyModule, level: int) -> str | None:
    if not module.full_name:
        # A root ``__init__.py`` has no resolvable package name; relative
        # imports from it are reported as gaps by the caller.
        return None
    parts = module.full_name.split(".")
    package = parts if module.is_init else parts[:-1]
    index = len(package) - (level - 1)
    if index <= 0:
        return None
    return ".".join(package[:index])


def _internal_top_level(
    dotted: str,
    top_levels: set[str],
    source_root_top_levels: set[str],
) -> bool:
    top = dotted.split(".", 1)[0]
    if top in sys.stdlib_module_names:
        return False
    return top in top_levels or top in source_root_top_levels


@dataclass(slots=True)
class _PythonResolver:
    """Conservative module-name resolver for one-hop import edges.

    Exact module names are always resolvable.  Imports are additionally
    matched below the conventional ``src/`` and ``lib/`` source roots, which
    supports normal package imports in a src-layout repository.  Arbitrary
    suffix matches are used only to report a coverage gap, never to create an
    edge: a fixture copy or an unrelated nested module must not be presented as
    a proven dependency.
    """

    by_name: dict[str, set[str]]
    source_root_map: dict[str, set[str]]
    suffix_map: dict[str, set[str]]
    gaps: set[str]

    def _record_ambiguity(self, label: str, dotted: str, candidates: set[str]) -> None:
        ordered = sorted(candidates, key=_path_key)
        self.gaps.add(
            f"ambiguous Python {label} {dotted!r} matched multiple files; "
            f"all candidates were attached: {', '.join(ordered[:_MAX_GAP_SAMPLE])}"
        )

    def exact(self, dotted: str) -> frozenset[str]:
        candidates = self.by_name.get(dotted)
        if not candidates:
            return frozenset()
        if len(candidates) > 1:
            self._record_ambiguity("module name", dotted, candidates)
        return frozenset(candidates)

    def absolute(self, dotted: str) -> frozenset[str]:
        exact = self.exact(dotted)
        if exact:
            return exact
        candidates = self.source_root_map.get(dotted)
        if not candidates:
            return frozenset()
        if len(candidates) > 1:
            self._record_ambiguity("source-root module name", dotted, candidates)
        return frozenset(candidates)

    def longest_exact(self, dotted: str) -> frozenset[str]:
        parts = dotted.split(".")
        for end in range(len(parts), 0, -1):
            paths = self.exact(".".join(parts[:end]))
            if paths:
                return paths
        return frozenset()

    def longest_absolute(self, dotted: str) -> frozenset[str]:
        parts = dotted.split(".")
        for end in range(len(parts), 0, -1):
            paths = self.absolute(".".join(parts[:end]))
            if paths:
                return paths
        return frozenset()

    def shadow(self, dotted: str) -> frozenset[str]:
        """Return files sharing the name, for gap reporting only."""

        return frozenset(self.suffix_map.get(dotted, ()))

    def record_shadow(
        self,
        dotted: str,
        importer: str,
        candidates: frozenset[str],
        *,
        stdlib: bool,
    ) -> None:
        ordered = sorted(candidates, key=_path_key)
        if stdlib:
            self.gaps.add(
                f"standard-library Python import {dotted!r} in {importer} was not "
                "linked to internal file(s) with the same name: "
                f"{', '.join(ordered[:_MAX_GAP_SAMPLE])}; the standard-library "
                "module was assumed"
            )
            return
        self.gaps.add(
            f"absolute Python import {dotted!r} in {importer} was not linked by "
            "suffix to internal file(s) with the same name: "
            f"{', '.join(ordered[:_MAX_GAP_SAMPLE])}; the import may be third-party "
            "or unrelated"
        )

    def record_local_stdlib_shadow(
        self, dotted: str, importer: str, candidates: frozenset[str]
    ) -> None:
        ordered = sorted(candidates, key=_path_key)
        self.gaps.add(
            f"standard-library Python import {dotted!r} in {importer} also matches "
            "local module(s); local candidates were attached: "
            f"{', '.join(ordered[:_MAX_GAP_SAMPLE])}"
        )


def _build_python_index(
    inventory: Sequence[str],
    source_reader: SourceReader,
    gaps: set[str],
) -> tuple[dict[str, frozenset[str]], dict[str, frozenset[str]], frozenset[str]]:
    modules: dict[str, _PyModule] = {}
    unavailable: list[str] = []
    parse_failures: list[str] = []
    top_levels = {path.split("/", 1)[0].lower() for path in inventory if _is_python(path)}
    source_root_top_levels: set[str] = set()
    for path in inventory:
        if not _is_python(path):
            continue
        root_name = _source_root_module_name(path)
        if root_name is not None:
            source_root_top_levels.add(root_name.split(".", 1)[0])

    for path in inventory:
        if not _is_python(path):
            continue
        source = source_reader(path)
        if source is None:
            unavailable.append(path)
            continue
        if not isinstance(source, str):
            raise TypeError(f"source_reader must return str or None for {path!r}")
        prepared = _prepare_python_source(path, source, gaps)
        if prepared is None:
            continue
        try:
            tree = ast.parse(prepared, filename=path)
        except (SyntaxError, UnicodeError, ValueError, RecursionError):
            parse_failures.append(path)
            continue
        full_name = _module_name(path)
        modules[path] = _PyModule(
            path=path,
            full_name=full_name,
            is_init=path.lower().endswith(("/__init__.py", "/__init__.pyi"))
            or path.lower() in {"__init__.py", "__init__.pyi"},
            imports=_parse_imports(tree),
        )

    by_name: dict[str, set[str]] = {}
    source_root_map: dict[str, set[str]] = {}
    suffix_map: dict[str, set[str]] = {}
    for path, module in modules.items():
        if module.full_name:
            by_name.setdefault(module.full_name, set()).add(path)
            segments = module.full_name.split(".")
            for start in range(len(segments)):
                suffix_map.setdefault(".".join(segments[start:]), set()).add(path)
        source_root_name = _source_root_module_name(path)
        if source_root_name is not None:
            source_root_map.setdefault(source_root_name, set()).add(path)

    resolver = _PythonResolver(
        by_name=by_name,
        source_root_map=source_root_map,
        suffix_map=suffix_map,
        gaps=gaps,
    )

    edges: dict[str, set[str]] = {}
    for path, module in modules.items():
        destinations: set[str] = set()
        for spec in module.imports:
            destinations.update(
                _resolve_import(
                    spec,
                    module,
                    resolver,
                    top_levels,
                    source_root_top_levels,
                    gaps,
                )
            )
        destinations.discard(path)
        edges[path] = destinations

    reverse: dict[str, set[str]] = {}
    for source_path, destinations in edges.items():
        for destination in destinations:
            reverse.setdefault(destination, set()).add(source_path)

    if unavailable:
        gaps.add(
            "one-hop Python callers may be incomplete: source was unavailable for "
            f"{len(unavailable)} inventory Python file(s) (first: "
            f"{', '.join(sorted(unavailable, key=_path_key)[:_MAX_GAP_SAMPLE])})"
        )
    if parse_failures:
        gaps.add(
            "one-hop Python callers may be incomplete: "
            f"{len(parse_failures)} inventory Python file(s) could not be parsed (first: "
            f"{', '.join(sorted(parse_failures, key=_path_key)[:_MAX_GAP_SAMPLE])})"
        )

    frozen_edges = {path: frozenset(destinations) for path, destinations in edges.items()}
    frozen_reverse = {path: frozenset(sources) for path, sources in reverse.items()}
    return frozen_edges, frozen_reverse, frozenset(modules)


def _resolve_import(
    spec: _ImportSpec,
    module: _PyModule,
    resolver: _PythonResolver,
    top_levels: set[str],
    source_root_top_levels: set[str],
    gaps: set[str],
) -> set[str]:
    if not spec.is_from:
        top_level = spec.module.split(".", 1)[0]
        if top_level in sys.stdlib_module_names:
            local = resolver.longest_exact(spec.module)
            if local:
                resolver.record_local_stdlib_shadow(spec.module, module.path, local)
                return set(local)
            shadow = resolver.shadow(spec.module)
            if shadow:
                resolver.record_shadow(spec.module, module.path, shadow, stdlib=True)
            return set()

        paths = resolver.longest_absolute(spec.module)
        if paths:
            return set(paths)
        shadow = resolver.shadow(spec.module)
        if shadow:
            resolver.record_shadow(spec.module, module.path, shadow, stdlib=False)
            return set()
        if _internal_top_level(spec.module, top_levels, source_root_top_levels):
            gaps.add(f"unresolved Python import in {module.path}: {spec.module}")
        return set()

    if spec.level:
        base = _relative_base(module, spec.level)
        if base is None:
            gaps.add(
                f"unresolved relative Python import in {module.path}: "
                f"level {spec.level} escapes the repository package"
            )
            return set()
        target = f"{base}.{spec.module}" if spec.module else base
        relative_submodules: set[str] = set()
        for name in spec.names:
            if name == "*":
                continue
            relative_submodules.update(resolver.exact(f"{target}.{name}"))
        module_paths = resolver.exact(target)
        if relative_submodules:
            result = set(module_paths)
            result.update(relative_submodules)
            return result
        if module_paths:
            return set(module_paths)
        gaps.add(f"unresolved relative Python import in {module.path}: {target}")
        return set()

    target = spec.module
    if not target:
        gaps.add(f"unresolved Python import in {module.path}: empty module name")
        return set()

    top_level = target.split(".", 1)[0]
    if top_level in sys.stdlib_module_names:
        module_paths = resolver.exact(target)
        if module_paths:
            resolver.record_local_stdlib_shadow(target, module.path, module_paths)
            result = set(module_paths)
            for name in spec.names:
                if name != "*":
                    result.update(resolver.exact(f"{target}.{name}"))
            return result
        for candidate in _import_candidates(target, spec.names):
            shadow = resolver.shadow(candidate)
            if shadow:
                resolver.record_shadow(candidate, module.path, shadow, stdlib=True)
                break
        return set()

    submodules: set[str] = set()
    for name in spec.names:
        if name == "*":
            continue
        submodules.update(resolver.absolute(f"{target}.{name}"))
    module_paths = resolver.absolute(target)
    if submodules:
        result = set(module_paths)
        result.update(submodules)
        return result
    if module_paths:
        return set(module_paths)
    for candidate in _import_candidates(target, spec.names):
        shadow = resolver.shadow(candidate)
        if shadow:
            resolver.record_shadow(candidate, module.path, shadow, stdlib=False)
            return set()
    if _internal_top_level(target, top_levels, source_root_top_levels):
        gaps.add(f"unresolved Python import in {module.path}: {target}")
    return set()


def _import_candidates(target: str, names: tuple[str, ...]) -> tuple[str, ...]:
    candidates = [target]
    candidates.extend(f"{target}.{name}" for name in names if name != "*")
    return tuple(dict.fromkeys(candidates))


_UNSUPPORTED_CODE_SUFFIXES = frozenset(
    {
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".ts",
        ".tsx",
        ".go",
        ".rb",
        ".java",
        ".kt",
        ".kts",
        ".scala",
        ".rs",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".cxx",
        ".hpp",
        ".cs",
        ".php",
        ".swift",
        ".m",
        ".mm",
        ".lua",
        ".pl",
        ".r",
        ".ex",
        ".exs",
        ".erl",
        ".hs",
        ".clj",
        ".dart",
        ".vue",
        ".svelte",
        ".astro",
        ".sol",
        ".zig",
        ".nim",
        ".jl",
        ".groovy",
        ".fs",
        ".vb",
        ".v",
        ".sv",
    }
)

_PYTHON_SUFFIXES = frozenset({".py", ".pyi"})
_SOURCE_CODE_SUFFIXES = _UNSUPPORTED_CODE_SUFFIXES | _PYTHON_SUFFIXES


def _unsupported_language_gap(path: str) -> str | None:
    suffix = PurePosixPath(path).suffix.lower()
    if suffix in _UNSUPPORTED_CODE_SUFFIXES:
        return (
            f"one-hop callers/callees were not statically resolved for {path}: "
            f"{suffix} is an unsupported language (only Python is resolved)"
        )
    return None


# ---------------------------------------------------------------------------
# Slice construction and limit splitting
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _DiffEntry:
    changed: ChangedPath
    patch: str
    size: int


def _patch_size(patch: str) -> int:
    return len(patch.encode("utf-8", errors="surrogateescape"))


def _split_diff_entries(
    entries: Sequence[_DiffEntry],
    limits: ScopeLimits,
) -> tuple[list[list[_DiffEntry]], dict[str, int]]:
    chunks: list[list[_DiffEntry]] = []
    current: list[_DiffEntry] = []
    current_bytes = 0
    oversized: dict[str, int] = {}

    for entry in entries:
        if current and (
            len(current) >= limits.max_target_files
            or current_bytes + entry.size > limits.max_patch_bytes
        ):
            chunks.append(current)
            current = []
            current_bytes = 0

        current.append(entry)
        current_bytes += entry.size

        if entry.size > limits.max_patch_bytes:
            chunks.append(current)
            current = []
            current_bytes = 0
            oversized[entry.changed.path] = entry.size
        elif len(current) >= limits.max_target_files:
            chunks.append(current)
            current = []
            current_bytes = 0

    if current:
        chunks.append(current)
    return chunks, oversized


def _chunk_paths(paths: Sequence[str], size: int) -> list[tuple[str, ...]]:
    return [tuple(paths[index : index + size]) for index in range(0, len(paths), size)]


_SLUG_PATTERN = re.compile(r"[^a-z0-9]+")


def _slugify(value: str) -> str:
    slug = _SLUG_PATTERN.sub("-", value.lower()).strip("-")
    return slug[:40].strip("-") or "slice"


def _slice_title(mode: ReviewMode, kind: str, name: str, part: int, total: int) -> str:
    base = f"Diff review: {kind} {name}" if mode == "diff" else f"Cold repo review: {kind} {name}"
    return f"{base} ({part}/{total})" if total > 1 else base


def _make_slice(
    *,
    number: int,
    mode: ReviewMode,
    kind: str,
    name: str,
    part: int,
    total: int,
    targets: Sequence[str],
    context: Sequence[str],
    patch: str | None,
    spec_context: str | None,
) -> ReviewSlice:
    profile = profile_surface(
        list(targets),
        mode=mode,
        diff_text=patch if mode == "diff" else None,
        sources=None,
    )
    return ReviewSlice(
        sliceId=f"slice-{number:02d}-{_slugify(f'{kind}-{name}')}",
        title=_slice_title(mode, kind, name, part, total),
        mode=mode,
        targetFiles=list(targets),
        contextFiles=list(context),
        diffPatch=patch,
        specContext=spec_context,
        manifest=profile.manifest,
    )


def _context_for_slice(
    *,
    slice_id: str,
    targets: Sequence[str],
    reviewable: set[str],
    touched_config: Sequence[str],
    edges: dict[str, frozenset[str]],
    reverse: dict[str, frozenset[str]],
    limits: ScopeLimits,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    target_set = set(targets)
    references: set[str] = set()
    for target in targets:
        references.update(edges.get(target, frozenset()))
        references.update(reverse.get(target, frozenset()))
    references.difference_update(target_set)
    references.intersection_update(reviewable)

    touched = [path for path in touched_config if path not in target_set and path in reviewable]
    touched_sorted = sorted(set(touched), key=_path_key)
    reference_sorted = sorted(references, key=_path_key)
    # FR-002 explicitly requires immediate callers/callees.  Keep them ahead
    # of generic changed schema/config files when the context budget is tight;
    # dropped files are still reported in the coverage gap below.
    desired = list(dict.fromkeys([*reference_sorted, *touched_sorted]))

    if len(desired) <= limits.max_context_files:
        return tuple(desired), ()

    kept = desired[: limits.max_context_files]
    dropped = desired[limits.max_context_files :]
    gap = (
        f"context scope limit (maxContextFiles={limits.max_context_files}) dropped "
        f"{len(dropped)} context file(s) for {slice_id}: "
        f"{', '.join(dropped[:_MAX_GAP_SAMPLE])}. One-hop callers/callees are "
        "attached before changed schema/config files."
    )
    return tuple(kept), (gap,)


# ---------------------------------------------------------------------------
# Public partitioners
# ---------------------------------------------------------------------------


def partition_diff(
    *,
    inventory: Sequence[str],
    changed_paths: Sequence[ChangedPath],
    patch_reader: PatchReader,
    limits: ScopeLimits,
    source_reader: SourceReader | None = None,
    spec_context: str | None = None,
) -> SlicingResult:
    """Build bounded diff slices for the changed reviewable files (FR-002).

    Args:
        inventory: Pinned repository-relative paths at the reviewed commit.
            Used for the static Python index and for validating context files.
        changed_paths: Changed paths from the pinned ``base..head`` range.
            Deletions, additions, mode-only changes, and type changes are kept.
        patch_reader: Injected ``path -> unified patch text`` function.  It must
            be pinned to ``base..head`` by the caller and must return the patch
            for that one path (empty string for a mode-only or binary change).
            The partitioner never invokes git itself.
        limits: Configured target/context/patch bounds.
        source_reader: Optional ``path -> source text or None`` function pinned
            to the reviewed commit.  It is used only for static Python import
            analysis; unavailable source becomes a coverage gap.
        spec_context: Optional linked specification or PR intent, attached
            unchanged to every diff slice.

    Raises:
        NoReviewableChanges: No changed path survives the documented exclusions.
        TypeError: An input has the wrong type or a reader returns the wrong type.
        ValueError: A path or limit is invalid.
    """

    _check_limits(limits)
    if not callable(patch_reader):
        raise TypeError("patch_reader must be callable")
    if source_reader is not None and not callable(source_reader):
        raise TypeError("source_reader must be callable or None")
    if spec_context is not None and not isinstance(spec_context, str):
        raise TypeError("spec_context must be a string or None")

    inventory_paths = _normalize_inventory(inventory)
    reviewable_inventory, _inventory_exclusions = _split_reviewable(inventory_paths)
    reviewable_set = set(reviewable_inventory)

    changed = _normalize_changed(changed_paths)
    if not changed:
        raise NoReviewableChanges("the pinned commit range contains no changed files")

    exclusions: list[Exclusion] = []
    targets: list[ChangedPath] = []
    for entry in changed:
        reason = _exclusion_reason(entry.path)
        if reason is None:
            targets.append(entry)
        else:
            exclusions.append(Exclusion(path=entry.path, rule=reason))

    if not targets:
        raise NoReviewableChanges(
            "every changed file was excluded from review; "
            f"excluded {len(exclusions)} path(s) by the documented rules"
        )

    patch_cache: dict[str, str] = {}

    def patch_for(path: str) -> str:
        cached = patch_cache.get(path)
        if cached is not None:
            return cached
        patch = patch_reader(path)
        if not isinstance(patch, str):
            raise TypeError(f"patch_reader must return str for {path!r}")
        patch_cache[path] = patch
        return patch

    entries = [
        _DiffEntry(
            changed=entry,
            patch=patch_for(entry.path),
            size=_patch_size(patch_cache[entry.path]),
        )
        for entry in targets
    ]

    gaps: set[str] = set()
    target_paths = [entry.path for entry in targets]
    python_targets = [path for path in target_paths if _is_python(path)]
    edges: dict[str, frozenset[str]] = {}
    reverse: dict[str, frozenset[str]] = {}
    indexed: frozenset[str] = frozenset()

    if python_targets:
        if source_reader is None:
            for path in python_targets:
                gaps.add(
                    f"one-hop callers/callees were not resolved for {path}: "
                    "no source reader was supplied"
                )
        else:
            edges, reverse, indexed = _build_python_index(reviewable_inventory, source_reader, gaps)
            for path in python_targets:
                if path not in indexed:
                    gaps.add(
                        f"one-hop callers/callees were not resolved for {path}: "
                        "Python source was unavailable or unparseable"
                    )

    for path in target_paths:
        if _is_python(path):
            continue
        gap = _unsupported_language_gap(path)
        if gap is not None:
            gaps.add(gap)

    touched_config = tuple(
        sorted(
            {
                entry.path
                for entry in targets
                if entry.status != "D"
                and entry.path in reviewable_set
                and _is_schema_or_config(entry.path)
            },
            key=_path_key,
        )
    )

    groups: dict[tuple[str, str], list[_DiffEntry]] = {}
    for diff_entry in entries:
        groups.setdefault(_subsystem(diff_entry.changed.path), []).append(diff_entry)

    slices: list[ReviewSlice] = []
    oversized: dict[str, int] = {}
    number = 0
    attached_context = spec_context if spec_context else None

    for key in sorted(groups, key=_group_sort_key):
        kind, name = key
        group_entries = sorted(groups[key], key=lambda item: _path_key(item.changed.path))
        chunks, group_oversized = _split_diff_entries(group_entries, limits)
        oversized.update(group_oversized)
        for part, chunk in enumerate(chunks, start=1):
            number += 1
            chunk_targets = tuple(entry.changed.path for entry in chunk)
            slice_id = f"slice-{number:02d}-{_slugify(f'{kind}-{name}')}"
            context, context_gaps = _context_for_slice(
                slice_id=slice_id,
                targets=chunk_targets,
                reviewable=reviewable_set,
                touched_config=touched_config,
                edges=edges,
                reverse=reverse,
                limits=limits,
            )
            gaps.update(context_gaps)
            slices.append(
                _make_slice(
                    number=number,
                    mode="diff",
                    kind=kind,
                    name=name,
                    part=part,
                    total=len(chunks),
                    targets=chunk_targets,
                    context=context,
                    patch="".join(entry.patch for entry in chunk),
                    spec_context=attached_context,
                )
            )

    for path in sorted(oversized, key=_path_key):
        gaps.add(
            f"oversized single-file patch: {path} is {oversized[path]} bytes, "
            f"exceeding maxPatchBytes={limits.max_patch_bytes}; it was processed as a "
            "one-file slice and is not claimed compliant with the scope limit"
        )

    exclusions_sorted = sorted(
        {(item.path, item.rule) for item in exclusions},
        key=lambda item: (_path_key(item[0]), item[1]),
    )
    return SlicingResult(
        mode="diff",
        slices=tuple(slices),
        coverage_gaps=tuple(sorted(gaps, key=_path_key)),
        exclusions=tuple(Exclusion(path=path, rule=rule) for path, rule in exclusions_sorted),
        oversized_files=tuple(sorted(oversized, key=_path_key)),
    )


def partition_cold(
    *,
    inventory: Sequence[str],
    limits: ScopeLimits,
) -> SlicingResult:
    """Partition every reviewable inventory file into bounded cold slices (FR-003).

    Grouping is by deterministic subsystem (entrypoints, domains, database,
    jobs, infrastructure, tests, docs) and by the first meaningful path
    component inside a subsystem.  Targets are pairwise disjoint, their union
    equals the reviewable inventory, and each slice is split until it fits
    ``max_target_files``.  Cold slices have no patch and no context files.

    Raises:
        NoReviewableChanges: The inventory has no reviewable file.
        TypeError: The inventory or limits have the wrong type.
        ValueError: A path or limit is invalid.
        SlicingInvariantError: The produced partition violated a hard invariant.
    """

    _check_limits(limits)
    inventory_paths = _normalize_inventory(inventory)
    reviewable, exclusions = _split_reviewable(inventory_paths)
    if not reviewable:
        raise NoReviewableChanges("the inventory contains no reviewable files")

    groups: dict[tuple[str, str], list[str]] = {}
    for path in reviewable:
        groups.setdefault(_subsystem(path), []).append(path)

    slices: list[ReviewSlice] = []
    number = 0
    for key in sorted(groups, key=_group_sort_key):
        kind, name = key
        files = tuple(sorted(groups[key], key=_path_key))
        chunks = _chunk_paths(files, limits.max_target_files)
        for part, chunk in enumerate(chunks, start=1):
            number += 1
            slices.append(
                _make_slice(
                    number=number,
                    mode="cold_repo",
                    kind=kind,
                    name=name,
                    part=part,
                    total=len(chunks),
                    targets=chunk,
                    context=(),
                    patch=None,
                    spec_context=None,
                )
            )

    _verify_cold_partition(slices, reviewable, limits)
    return SlicingResult(
        mode="cold_repo",
        slices=tuple(slices),
        coverage_gaps=(),
        exclusions=exclusions,
        oversized_files=(),
    )


def partition_slices(
    *,
    mode: ReviewMode,
    inventory: Sequence[str],
    limits: ScopeLimits,
    changed_paths: Sequence[ChangedPath] = (),
    patch_reader: PatchReader | None = None,
    source_reader: SourceReader | None = None,
    spec_context: str | None = None,
) -> SlicingResult:
    """Dispatch to the mode-specific deterministic partitioner (FR-001)."""

    if mode == "diff":
        if patch_reader is None:
            raise ValueError("diff mode requires a patch_reader")
        return partition_diff(
            inventory=inventory,
            changed_paths=changed_paths,
            patch_reader=patch_reader,
            limits=limits,
            source_reader=source_reader,
            spec_context=spec_context,
        )
    if mode == "cold_repo":
        if changed_paths:
            raise ValueError("cold_repo mode does not accept changed paths")
        if patch_reader is not None:
            raise ValueError("cold_repo mode does not accept a patch reader")
        if spec_context is not None:
            raise ValueError("cold_repo mode does not accept spec context")
        return partition_cold(inventory=inventory, limits=limits)
    raise ValueError(f"mode must be 'diff' or 'cold_repo'; got {mode!r}")


def _check_limits(limits: ScopeLimits) -> None:
    if not isinstance(limits, ScopeLimits):
        raise TypeError("limits must be a ScopeLimits instance")


def _verify_cold_partition(
    slices: Sequence[ReviewSlice],
    reviewable: Sequence[str],
    limits: ScopeLimits,
) -> None:
    seen: set[str] = set()
    for review_slice in slices:
        targets = review_slice.targetFiles
        if not targets:
            raise SlicingInvariantError("cold slice has no target files")
        if len(targets) > limits.max_target_files:
            raise SlicingInvariantError(
                f"cold slice {review_slice.sliceId} exceeds max_target_files"
            )
        if len(review_slice.contextFiles) > limits.max_context_files:
            raise SlicingInvariantError(
                f"cold slice {review_slice.sliceId} exceeds max_context_files"
            )
        for path in targets:
            if path in seen:
                raise SlicingInvariantError(f"target file appears in two slices: {path}")
            seen.add(path)
    if seen != set(reviewable):
        missing = sorted(set(reviewable) - seen, key=_path_key)
        extra = sorted(seen - set(reviewable), key=_path_key)
        raise SlicingInvariantError(
            "cold partition does not equal the reviewable inventory; "
            f"missing={missing[:_MAX_GAP_SAMPLE]}, extra={extra[:_MAX_GAP_SAMPLE]}"
        )
