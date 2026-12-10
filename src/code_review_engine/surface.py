"""Deterministic, bounded surface profiling for review slices (FR-006/008a).

The profiler consumes only caller-supplied data:

* repository-relative ``target_files``,
* the slice's unified diff text in diff mode,
* optional full source text per target file.

It deliberately performs **no repository I/O**, never mutates anything, and
never asks a model for a classification.  Every flag is produced by a bounded,
explainable path-token or regular-expression rule so the same inputs always
produce the same :class:`SurfaceProfile`.

Limitations (also returned as a coverage note)
----------------------------------------------
* Flags are **signals, not semantic proof**.  A matched keyword does not prove
  an exploitable auth flaw, an unsafe migration, or a broken invariant.
* Comment-only, docstring-only, generated, and binary changes are not analyzed
  semantically.  Full-line comments are ignored; diff line counts still count
  every added/deleted line as reported by the diff.
* A comment-only or whitespace-only non-test application change is not
  ``non_trivial`` even though its lines appear in ``changedLinesCount``.
* When any substantive application change has no explicit invariant rule match,
  or when an in-scope application file has no supplied text, the profiler
  cannot establish that persistent invariants are unaffected.  It then sets
  ``touchesDataIntegrity`` conservatively, reports
  ``data_integrity_uncertain``, and records a coverage note so the router can
  activate ``data_migrations`` per FR-008a.  Keyword absence is never treated
  as proof of absence.
* Unparseable diff text is reported as a coverage gap and makes the application
  data-integrity surface uncertain; the profiler does not silently report a
  clean zero-change profile.
* A diff file outside ``target_files`` is excluded from counts and
  classification; the exclusion is reported as a coverage note.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from code_review_engine.schemas import REVIEW_MODES, ReviewMode, SurfaceManifest

# ---------------------------------------------------------------------------
# Public result
# ---------------------------------------------------------------------------

_LIMITATIONS_NOTE = (
    "Surface profiling is a bounded deterministic path/keyword heuristic over "
    "supplied text with no repository I/O; flags are signals, not semantic "
    "proof, and specialist verification remains required."
)


@dataclass(frozen=True, slots=True)
class SurfaceProfile:
    """The deterministic surface result for one review slice.

    Attributes:
        manifest: The existing contract ``SurfaceManifest`` including the
            eight touch flags and non-negative change counts.
        non_trivial: Explicit non-trivial-change determination.  Diff mode
            requires a substantive (non-comment, non-whitespace) added,
            modified, or deleted line in a changed non-test, non-documentation
            target file.  Cold mode uses the presence of reviewable
            non-test application code in ``target_files``.
        data_integrity_uncertain: True when the data-integrity surface could
            not be determined.  In that case ``touchesDataIntegrity`` is set
            conservatively and the router must also activate ``data_migrations``
            (FR-008a).  Pass this value to
            :func:`code_review_engine.routing.route_lenses`.
        coverage_notes: Sorted, deduplicated notes about reduced coverage,
            exclusions, and profiling limitations.
        uncertainties: Sorted, deduplicated reasons contributing to
            ``data_integrity_uncertain``.
    """

    manifest: SurfaceManifest
    non_trivial: bool
    data_integrity_uncertain: bool
    coverage_notes: tuple[str, ...]
    uncertainties: tuple[str, ...]


# ---------------------------------------------------------------------------
# Bounded classification rules
# ---------------------------------------------------------------------------

_TEST_DIRS = frozenset(
    {"test", "tests", "__tests__", "spec", "specs", "cypress", "e2e", "testdata"}
)
_TEST_NAME_PREFIXES = ("test_",)
_TEST_NAME_SUFFIXES = (
    "_test.py",
    "_test.go",
    "_test.rb",
    "_tests.py",
    "_spec.rb",
    "-test.js",
    "-test.ts",
)
_TEST_NAME_MARKERS = (".test.", ".spec.", "Test.java", "Tests.cs", "Test.kt", "Test.scala")
_TEST_CONFIG_NAMES = frozenset({"conftest.py", "pytest.ini", "tox.ini", "noxfile.py"})

_DOC_DIRS = frozenset({"doc", "docs", "documentation", "runbooks"})
_DOC_NAMES = (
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

_PATH_TOKEN_RULES: dict[str, frozenset[str]] = {
    "touchesAuthOrPermissions": frozenset(
        {
            "auth",
            "authentication",
            "authorization",
            "permission",
            "permissions",
            "rbac",
            "acl",
            "login",
            "logout",
            "session",
            "sessions",
            "oauth",
            "jwt",
            "security",
            "iam",
        }
    ),
    "touchesExternalInputOrQueries": frozenset(
        {
            "api",
            "apis",
            "route",
            "routes",
            "router",
            "routers",
            "controller",
            "controllers",
            "handler",
            "handlers",
            "endpoint",
            "endpoints",
            "view",
            "views",
            "graphql",
            "resolver",
            "resolvers",
            "request",
            "requests",
            "http",
            "webhook",
            "webhooks",
        }
    ),
    "touchesSecretsOrPii": frozenset(
        {
            "secret",
            "secrets",
            "credential",
            "credentials",
            "private",
            "pii",
            "ssn",
        }
    ),
    "touchesDbSchemaOrMigrations": frozenset(
        {
            "migration",
            "migrations",
            "alembic",
            "prisma",
            "schema",
            "schemas",
            "sql",
            "db",
            "database",
            "orm",
            "tables",
            "ddl",
        }
    ),
    "touchesExternalIoOrQueues": frozenset(
        {
            "queue",
            "queues",
            "worker",
            "workers",
            "job",
            "jobs",
            "consumer",
            "producer",
            "messaging",
            "events",
            "kafka",
            "rabbitmq",
            "celery",
            "pubsub",
            "sqs",
            "sns",
        }
    ),
    "touchesInfraEnvOrFlags": frozenset(
        {
            "dockerfile",
            "docker",
            "compose",
            "terraform",
            "kubernetes",
            "k8s",
            "helm",
            "deploy",
            "deployment",
            "infra",
            "github",
            "ci",
            "pipeline",
            "ansible",
            "nginx",
            "env",
            "config",
            "configs",
            "configuration",
            "settings",
            "flags",
            "feature",
        }
    ),
}


def _content_pattern(*alternatives: str) -> re.Pattern[str]:
    return re.compile("|".join(alternatives), re.IGNORECASE)


_CONTENT_RULES: dict[str, re.Pattern[str]] = {
    "touchesAuthOrPermissions": _content_pattern(
        r"\b(authenticate|authenticated|authentication|authorize|authorized|"
        r"authorization|permission|permissions|rbac|acl|login|logout|jwt|oauth|"
        r"bearer|sessions?)\b",
        r"\b(roles?|policy|policies)\b",
    ),
    "touchesExternalInputOrQueries": _content_pattern(
        r"\b(request|req)\.(args|form|json|body|query|params|headers|files|"
        r"cookies|data|GET|POST|get_json|values)\b",
        r"@(RequestBody|RequestParam|PathVariable|RequestHeader|ModelAttribute)\b",
        r"\b(input|payload)\s*(\.|\[|\()",
        r"\b(query|params|form)\s*\[",
        r"\b(get_json|query_params|form_data)\s*\(",
        r"\b(SELECT|INSERT\s+INTO|UPDATE|DELETE\s+FROM)\b",
        r"\b(execute|executemany|cursor|query)\s*\(",
    ),
    "touchesSecretsOrPii": _content_pattern(
        r"\b(api[_-]?key|secrets?|secret[_-]?key|password|passwd|private[_-]?key|"
        r"access[_-]?key|access[_-]?token|client[_-]?secret|credentials?|ssn|pii|"
        r"credit[_-]?card)\b"
    ),
    "touchesDbSchemaOrMigrations": _content_pattern(
        r"\b(CREATE|ALTER|DROP)\s+(TABLE|INDEX|SCHEMA|DATABASE|VIEW)\b",
        r"\b(ADD|DROP|RENAME|ALTER)\s+(COLUMN|CONSTRAINT)\b",
        r"\b(__tablename__|UniqueConstraint|CheckConstraint|ForeignKey|"
        r"schema_version)\b",
        r"\bIndex\s*\(",
        r"\bCREATE\s+UNIQUE\s+INDEX\b",
    ),
    "touchesDataIntegrity": _content_pattern(
        r"\b(invariant|invariants)\b",
        r"\b(validate|validated|validator|validation)\b",
        r"\b(constraint|constraints|UniqueConstraint|CheckConstraint|ForeignKey)\b",
        r"\b(unique|not\s+null|foreign\s+key|primary\s+key)\b",
        r"\b(__table_args__|field_validator|model_validator)\b",
        r"\b(assert|raise)\b[^\n]*\b(invalid|violat|must|invariant|constraint|duplicate)\b",
        r"\b(state\s*machine|transition|transitions)\b",
        r"\b(status|state)\b\s*(==|!=|\bin\b)",
        r"\b(CHECK|UNIQUE|REFERENCES)\b",
    ),
    "touchesExternalIoOrQueues": _content_pattern(
        r"\b(requests|httpx|aiohttp|urllib3?|boto3|botocore|redis|pymongo)\.",
        r"\b(google\.cloud|azure\.|googleapiclient)\b",
        r"\b(kafka|pika|rabbitmq|celery|sqs|sns|pubsub|nats)\b",
        r"\b(publish|subscribe|enqueue|dequeue|send_message)\s*\(",
        r"\b(fetch|socket|smtp|grpc)\s*\(",
        r"\bopen\s*\(",
    ),
    "touchesInfraEnvOrFlags": _content_pattern(
        r"\b(os\.environ|os\.getenv|getenv\s*\(|process\.env|ENV\[)",
        r"\b(feature[_-]?flag|FeatureFlag|launchdarkly|unleash)\b",
        r"\b(settings|config)\.(get|load|from_env)\b",
        r"\b(Settings|Config)\s*\(",
    ),
}

# Persistence/state-write signals without an explicit invariant rule mean the
# invariant surface is ambiguous.  This is intentionally narrower than the
# data-integrity rule: merely assigning a local variable is not persistence.
_PERSISTENCE_PATTERN = _content_pattern(
    r"\.(save|create|update|delete|upsert|merge|flush|commit|rollback)\s*\(",
    r"\bsession\.(add|merge|delete|flush|commit)\b",
    r"\b(INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|UPSERT)\b",
    r"\b(bulk_create|bulk_update|bulk_delete)\b",
    r"\b(transaction|atomic|persist|repository|dao)\b",
    r"\b\w+\.(status|state|balance|total|count|amount|quantity|inventory|version)"
    r"\s*(=|\+=|-=)",
    r"\b(setattr|delattr)\s*\(",
)

_COMMENT_PREFIXES = ("#", "//", "/*", "*", "*/", "--", "<!--", ";", "%")


def _is_test_path(path: str) -> bool:
    parts = PurePosixPath(path).parts
    if not parts:
        return False
    name = parts[-1].lower()
    if any(part.lower() in _TEST_DIRS for part in parts[:-1]):
        return True
    if name in _TEST_CONFIG_NAMES:
        return True
    if name.startswith(_TEST_NAME_PREFIXES) and name.endswith((".py", ".js", ".ts", ".tsx")):
        return True
    return name.endswith(_TEST_NAME_SUFFIXES) or any(
        marker.lower() in name for marker in _TEST_NAME_MARKERS
    )


def _is_doc_path(path: str) -> bool:
    parts = PurePosixPath(path).parts
    if not parts:
        return False
    name = parts[-1].lower()
    if any(part.lower() in _DOC_DIRS for part in parts[:-1]):
        return True
    if any(name.startswith(prefix) for prefix in _DOC_NAMES):
        return True
    return name.endswith(_DOC_SUFFIXES)


def _path_tokens(path: str) -> set[str]:
    return {token for token in re.split(r"[^a-z0-9]+", path.lower()) if token}


def _code_lines(lines: Sequence[str]) -> tuple[str, ...]:
    """Drop full-line comments and blanks before keyword classification."""

    return tuple(
        line for line in lines if line.strip() and not line.lstrip().startswith(_COMMENT_PREFIXES)
    )


def _is_comment_only(line: str) -> bool:
    stripped = line.lstrip()
    return not stripped or stripped.startswith(_COMMENT_PREFIXES)


def _normalize_whitespace(line: str) -> str:
    return "".join(line.split())


def _has_substantive_change(deleted: Sequence[str], added: Sequence[str]) -> bool:
    """Return True when a hunk changes more than whitespace or comments."""

    unmatched_deleted = Counter(_normalize_whitespace(line) for line in deleted)
    unmatched_added: list[str] = []
    for line in added:
        key = _normalize_whitespace(line)
        if unmatched_deleted.get(key, 0) > 0:
            unmatched_deleted[key] -= 1
        else:
            unmatched_added.append(line)

    leftover = list(unmatched_deleted.elements()) + unmatched_added
    return any(
        line.strip() and not _is_comment_only(line) and _normalize_whitespace(line)
        for line in leftover
    )


# ---------------------------------------------------------------------------
# Diff parsing
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _DiffFile:
    old_path: str | None = None
    new_path: str | None = None
    added_lines: list[str] = field(default_factory=list)
    deleted_lines: list[str] = field(default_factory=list)
    substantive: bool = False
    has_headers: bool = False

    def matched_targets(self, targets: set[str]) -> set[str]:
        matched = set()
        if self.old_path in targets:
            matched.add(self.old_path)
        if self.new_path in targets:
            matched.add(self.new_path)
        return matched


def _normalize_path(raw: str) -> str:
    path = raw.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path


_GIT_ESCAPES = {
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

_METADATA_PREFIXES = (
    "index ",
    "new file mode ",
    "deleted file mode ",
    "old mode ",
    "new mode ",
    "similarity index ",
    "dissimilarity index ",
    "rename from ",
    "rename to ",
    "copy from ",
    "copy to ",
    "Binary files ",
    "GIT binary patch",
    "literal ",
    "delta ",
)

_GIT_PATH_TOKEN = re.compile(r'"(?:\\.|[^"])*"|\S+')


def _unquote_git_path(value: str) -> str:
    """Decode Git's quoted C-style path form, including octal UTF-8 bytes."""

    inner = value[1:-1]
    decoded = bytearray()
    index = 0
    while index < len(inner):
        character = inner[index]
        if character != "\\":
            decoded.extend(character.encode("utf-8"))
            index += 1
            continue
        index += 1
        if index >= len(inner):
            decoded.append(0x5C)
            break
        escape = inner[index]
        if escape in _GIT_ESCAPES:
            decoded.append(_GIT_ESCAPES[escape])
            index += 1
        elif escape in "01234567":
            end = index
            while end < len(inner) and end < index + 3 and inner[end] in "01234567":
                end += 1
            decoded.append(int(inner[index:end], 8) & 0xFF)
            index = end
        else:
            decoded.extend(escape.encode("utf-8"))
            index += 1
    return decoded.decode("utf-8", errors="replace")


def _header_path(raw: str) -> str | None:
    value = raw.strip()
    if not value or value == "/dev/null":
        return None
    if "\t" in value:
        value = value.split("\t", 1)[0]
    if value.startswith('"') and value.endswith('"'):
        value = _unquote_git_path(value)
    if value.startswith(("a/", "b/")):
        value = value[2:]
    return _normalize_path(value)


def _git_header_paths(rest: str) -> tuple[str | None, str | None]:
    marker = " b/"
    index = rest.find(marker)
    if index != -1 and not rest.startswith('"'):
        return _header_path(rest[:index]), _header_path(rest[index + 1 :])
    tokens = [match.group(0) for match in _GIT_PATH_TOKEN.finditer(rest)]
    if len(tokens) < 2:
        return _header_path(rest), None
    return _header_path(tokens[0]), _header_path(tokens[1])


def _hunk_counts(header: str) -> tuple[int, int] | None:
    match = re.match(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", header)
    if match is None:
        return None
    old_count = 1 if match.group(2) is None else int(match.group(2))
    new_count = 1 if match.group(4) is None else int(match.group(4))
    return old_count, new_count


def _record_hunk(entry: _DiffFile, deleted: list[str], added: list[str]) -> None:
    entry.deleted_lines.extend(deleted)
    entry.added_lines.extend(added)
    if _has_substantive_change(deleted, added):
        entry.substantive = True


@dataclass(slots=True)
class _DiffParseResult:
    files: list[_DiffFile]
    issues: list[str]
    issue_count: int


def _parse_diff(diff_text: str) -> _DiffParseResult:
    files: list[_DiffFile] = []
    current: _DiffFile | None = None
    in_hunk = False
    hunk_tracked = False
    remaining_old = 0
    remaining_new = 0
    deleted: list[str] = []
    added: list[str] = []
    issues: list[str] = []
    issue_count = 0
    in_binary_patch = False

    def add_issue(reason: str) -> None:
        nonlocal issue_count
        issue_count += 1
        if len(issues) < 5:
            issues.append(reason)

    def finish_hunk() -> None:
        nonlocal in_hunk, hunk_tracked, deleted, added
        if in_hunk:
            if current is None:
                add_issue("hunk appeared before a file header")
            else:
                _record_hunk(current, deleted, added)
            if hunk_tracked and (remaining_old > 0 or remaining_new > 0):
                add_issue("hunk line counts did not match the @@ header")
        in_hunk = False
        hunk_tracked = False
        deleted = []
        added = []

    def finish_file() -> None:
        nonlocal current
        if current is not None:
            if current.old_path is None and current.new_path is None:
                add_issue("file section had no parseable path header")
            else:
                files.append(current)
            current = None

    for line_number, line in enumerate(diff_text.splitlines(), start=1):
        if line.startswith("diff --git "):
            finish_hunk()
            finish_file()
            in_binary_patch = False
            old_path, new_path = _git_header_paths(line[len("diff --git ") :].strip())
            current = _DiffFile(old_path=old_path, new_path=new_path)
            continue

        if line.startswith("@@"):
            finish_hunk()
            if current is None:
                current = _DiffFile()
            counts = _hunk_counts(line)
            if counts is None:
                add_issue(f"unrecognized hunk header at line {line_number}")
                in_hunk = True
                hunk_tracked = False
                remaining_old = 0
                remaining_new = 0
            else:
                in_hunk = True
                hunk_tracked = True
                remaining_old, remaining_new = counts
            continue

        if in_hunk:
            if line.startswith("\\"):
                continue
            if line.startswith("+"):
                added.append(line[1:])
                remaining_new -= 1
                if hunk_tracked and remaining_old <= 0 and remaining_new <= 0:
                    finish_hunk()
                continue
            if line.startswith("-"):
                deleted.append(line[1:])
                remaining_old -= 1
                if hunk_tracked and remaining_old <= 0 and remaining_new <= 0:
                    finish_hunk()
                continue
            if line.startswith(" "):
                remaining_old -= 1
                remaining_new -= 1
                if hunk_tracked and remaining_old <= 0 and remaining_new <= 0:
                    finish_hunk()
                continue
            finish_hunk()
            # Fall through: this line may be the next file's header or metadata.

        if line.startswith("--- "):
            if current is None or current.has_headers:
                finish_file()
                current = _DiffFile()
            current.old_path = _header_path(line[4:])
            continue

        if line.startswith("+++ "):
            if current is None:
                current = _DiffFile()
            current.new_path = _header_path(line[4:])
            current.has_headers = True
            continue

        if line == "GIT binary patch":
            in_binary_patch = True
            continue

        if in_binary_patch:
            continue

        if not line.strip() or line.startswith(_METADATA_PREFIXES):
            continue

        add_issue(f"unrecognized diff line at line {line_number}")

    finish_hunk()
    finish_file()
    return _DiffParseResult(files=files, issues=issues, issue_count=issue_count)


# ---------------------------------------------------------------------------
# Profiling
# ---------------------------------------------------------------------------


def _validate_targets(target_files: Sequence[str]) -> tuple[str, ...]:
    if isinstance(target_files, (str, bytes)) or not isinstance(target_files, Sequence):
        raise TypeError("target_files must be a non-string sequence of repository-relative paths")
    if not target_files:
        raise ValueError("target_files must contain at least one path")

    normalized: set[str] = set()
    for raw in target_files:
        if not isinstance(raw, str):
            raise TypeError("every target file path must be a string")
        if not raw.strip():
            raise ValueError("target file paths must be non-empty")
        if "\x00" in raw:
            raise ValueError("target file paths must not contain NUL bytes")
        path = _normalize_path(raw)
        if not path:
            raise ValueError("target file paths must be non-empty")
        normalized.add(path)
    return tuple(sorted(normalized))


def _validate_sources(sources: Mapping[str, str] | None) -> dict[str, str]:
    if sources is None:
        return {}
    if not isinstance(sources, Mapping):
        raise TypeError("sources must be a mapping of target path to source text")

    normalized: dict[str, str] = {}
    for raw_path, text in sources.items():
        if not isinstance(raw_path, str):
            raise TypeError("source keys must be strings")
        if not isinstance(text, str):
            raise TypeError("source values must be strings")
        normalized[_normalize_path(raw_path)] = text
    return normalized


def _apply_rules(
    target: str,
    lines: Sequence[str],
    flags: dict[str, bool],
    uncertainties: list[str],
    *,
    nontrivial_change: bool,
) -> None:
    tokens = _path_tokens(target)
    for flag, expected_tokens in _PATH_TOKEN_RULES.items():
        if tokens & expected_tokens:
            flags[flag] = True

    code = _code_lines(lines)
    content = "\n".join(code)

    for flag, pattern in _CONTENT_RULES.items():
        if flag == "touchesDataIntegrity":
            continue
        if pattern.search(content):
            flags[flag] = True

    if _CONTENT_RULES["touchesDataIntegrity"].search(content):
        flags["touchesDataIntegrity"] = True
    elif nontrivial_change:
        # Keyword absence is not proof of invariant absence.  Unless an explicit
        # rule established the surface, a substantive application change is
        # conservatively treated as potentially invariant-affecting.
        flags["touchesDataIntegrity"] = True
        if _PERSISTENCE_PATTERN.search(content):
            uncertainties.append(
                f"data-integrity surface is ambiguous in {target}: persistence/"
                "state-write signals are present without an explicit invariant rule"
            )
        else:
            uncertainties.append(
                f"no deterministic rule establishes whether {target} affects a "
                "persistent data invariant"
            )


def _build_manifest(
    flags: Mapping[str, bool], changed_files: int, changed_lines: int
) -> SurfaceManifest:
    return SurfaceManifest(
        touchesAuthOrPermissions=flags["touchesAuthOrPermissions"],
        touchesExternalInputOrQueries=flags["touchesExternalInputOrQueries"],
        touchesSecretsOrPii=flags["touchesSecretsOrPii"],
        touchesDbSchemaOrMigrations=flags["touchesDbSchemaOrMigrations"],
        touchesDataIntegrity=flags["touchesDataIntegrity"],
        touchesExternalIoOrQueues=flags["touchesExternalIoOrQueues"],
        touchesInfraEnvOrFlags=flags["touchesInfraEnvOrFlags"],
        touchesTests=flags["touchesTests"],
        changedFilesCount=changed_files,
        changedLinesCount=changed_lines,
    )


def profile_surface(
    target_files: Sequence[str],
    *,
    mode: ReviewMode,
    diff_text: str | None = None,
    sources: Mapping[str, str] | None = None,
) -> SurfaceProfile:
    """Profile the supplied slice inputs without reading the repository.

    Args:
        target_files: Repository-relative primary file paths in slice scope.
            Duplicates are collapsed deterministically.
        mode: ``"diff"`` or ``"cold_repo"``.  Cold mode always reports zero
            change counts and derives non-triviality from the presence of
            reviewable non-test application code.
        diff_text: Unified diff text for diff mode.  Required in diff mode
            (an empty string means no changed files).  Ignored in cold mode.
        sources: Optional full source text keyed by target path.  Used for
            cold-mode profiling and for changed files that emit no diff lines
            (for example binary or mode-only changes).  In diff mode the
            changed lines are authoritative so unchanged code cannot raise a
            flag.  Missing text is reported as reduced coverage rather than
            assumed clean.

    Returns:
        A frozen :class:`SurfaceProfile` with the contract manifest, explicit
        non-trivial and data-integrity-uncertainty determinations, and sorted
        coverage notes.

    Raises:
        TypeError: If an input has the wrong container or scalar type.
        ValueError: If ``mode`` is invalid, targets are empty, or diff mode is
            used without ``diff_text``.
    """

    if mode not in REVIEW_MODES:
        raise ValueError(f"mode must be one of {REVIEW_MODES}; got {mode!r}")
    targets = _validate_targets(target_files)
    supplied_sources = _validate_sources(sources)

    if diff_text is not None and not isinstance(diff_text, str):
        raise TypeError("diff_text must be a string or None")
    if mode == "diff" and diff_text is None:
        raise ValueError("diff mode requires diff_text (use an empty string for no changes)")

    target_set = set(targets)
    flags = dict.fromkeys(_PATH_TOKEN_RULES, False)
    flags["touchesTests"] = False
    flags["touchesDataIntegrity"] = False
    notes: list[str] = [_LIMITATIONS_NOTE]
    uncertainties: list[str] = []

    test_targets = [target for target in targets if _is_test_path(target)]
    doc_targets = [
        target for target in targets if not _is_test_path(target) and _is_doc_path(target)
    ]
    application_targets = [
        target for target in targets if target not in test_targets and target not in doc_targets
    ]
    if test_targets:
        flags["touchesTests"] = True
        notes.append(
            "Test targets were classified as test surfaces; application flags were "
            f"not inferred from test content: {', '.join(test_targets)}."
        )
    if doc_targets:
        notes.append(
            "Documentation targets were excluded from application surface "
            f"classification: {', '.join(doc_targets)}."
        )

    changed_targets: set[str] = set()
    changed_lines_total = 0
    non_trivial = False
    source_by_target: dict[str, list[str]] = {
        target: list(text.splitlines())
        for target, text in supplied_sources.items()
        if target in target_set
    }
    diff_lines_by_target: dict[str, list[str]] = {}
    substantive_targets: set[str] = set()

    if mode == "cold_repo":
        if diff_text is not None:
            notes.append("Cold mode ignores supplied diff text; change counts are zero.")
        non_trivial = bool(application_targets)
    else:
        assert diff_text is not None
        parsed = _parse_diff(diff_text)
        outside_scope = 0
        for entry in parsed.files:
            matched = entry.matched_targets(target_set)
            if not matched:
                outside_scope += 1
                continue
            changed_targets.update(matched)
            changed_lines_total += len(entry.added_lines) + len(entry.deleted_lines)
            for target in matched:
                target_lines = diff_lines_by_target.setdefault(target, [])
                target_lines.extend(entry.added_lines)
                target_lines.extend(entry.deleted_lines)
            if entry.substantive:
                substantive_targets.update(
                    target for target in matched if target in application_targets
                )
                if any(target in application_targets for target in matched):
                    non_trivial = True

        if parsed.issue_count:
            details = "; ".join(parsed.issues[:3])
            notes.append(
                f"Diff could not be fully parsed ({parsed.issue_count} issue(s): "
                f"{details}); change counts and surface classification may be incomplete."
            )
            if application_targets:
                non_trivial = True
                flags["touchesDataIntegrity"] = True
                uncertainties.append(
                    "diff text could not be fully parsed, so application data-integrity "
                    "impact could not be determined"
                )

        missing = sorted(target_set - changed_targets)
        if missing:
            notes.append(
                "Target files were not present in the diff and were excluded from "
                f"counts and classification: {', '.join(missing)}."
            )
        if outside_scope:
            notes.append(
                f"Diff includes {outside_scope} file(s) outside target_files; they were "
                "excluded from counts and classification."
            )

    changed_files_count = 0 if mode == "cold_repo" else len(changed_targets)
    changed_lines_count = 0 if mode == "cold_repo" else changed_lines_total

    for target in application_targets:
        if mode == "diff" and target not in changed_targets:
            continue
        lines = (
            source_by_target.get(target)
            if mode == "cold_repo"
            else diff_lines_by_target.get(target) or source_by_target.get(target)
        )
        if not lines:
            notes.append(
                f"No source text was supplied for application target {target}; only "
                "path-based signals are available."
            )
            changed = mode == "cold_repo" or target in changed_targets
            if changed:
                flags["touchesDataIntegrity"] = True
                uncertainties.append(
                    f"no source text was supplied for application target {target}, so "
                    "its data-integrity surface could not be determined"
                )
            continue
        _apply_rules(
            target,
            lines,
            flags,
            uncertainties,
            nontrivial_change=(mode == "cold_repo" or target in substantive_targets),
        )

    for uncertainty in uncertainties:
        notes.append(
            f"Data-integrity uncertainty: {uncertainty}; data_migrations must "
            "activate conservatively (FR-008a)."
        )

    unique_notes = tuple(sorted(set(notes)))
    unique_uncertainties = tuple(sorted(set(uncertainties)))

    return SurfaceProfile(
        manifest=_build_manifest(flags, changed_files_count, changed_lines_count),
        non_trivial=non_trivial,
        data_integrity_uncertain=bool(unique_uncertainties),
        coverage_notes=unique_notes,
        uncertainties=unique_uncertainties,
    )
