"""Table-driven tests for deterministic, bounded surface profiling (FR-006/008a)."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from code_review_engine.routing import route_lenses
from code_review_engine.surface import SurfaceProfile, profile_surface

FLAGS = (
    "touchesAuthOrPermissions",
    "touchesExternalInputOrQueries",
    "touchesSecretsOrPii",
    "touchesDbSchemaOrMigrations",
    "touchesDataIntegrity",
    "touchesExternalIoOrQueues",
    "touchesInfraEnvOrFlags",
    "touchesTests",
)


def make_diff(
    path: str,
    *,
    added: tuple[str, ...] = (),
    deleted: tuple[str, ...] = (),
    new_file: bool = False,
    deleted_file: bool = False,
) -> str:
    """Build one git-style unified diff entry for a single file."""

    lines = [f"diff --git a/{path} b/{path}"]
    if new_file:
        lines.append("new file mode 100644")
        lines.extend(("--- /dev/null", f"+++ b/{path}", f"@@ -0,0 +1,{len(added)} @@"))
        lines.extend(f"+{line}" for line in added)
        return "\n".join(lines)
    if deleted_file:
        lines.append("deleted file mode 100644")
        lines.extend((f"--- a/{path}", "+++ /dev/null", f"@@ -1,{len(deleted)} +0,0 @@"))
        lines.extend(f"-{line}" for line in deleted)
        return "\n".join(lines)

    old_start = 1 if deleted else 0
    new_start = 1 if added else 0
    lines.append(f"--- a/{path}")
    lines.append(f"+++ b/{path}")
    lines.append(f"@@ -{old_start},{len(deleted)} +{new_start},{len(added)} @@")
    lines.extend(f"-{line}" for line in deleted)
    lines.extend(f"+{line}" for line in added)
    return "\n".join(lines)


def manifest_flags(profile: SurfaceProfile) -> dict[str, bool]:
    return {flag: getattr(profile.manifest, flag) for flag in FLAGS}


@dataclass(frozen=True)
class Case:
    name: str
    mode: str
    targets: tuple[str, ...]
    true_flags: frozenset[str] = frozenset()
    non_trivial: bool = False
    uncertain: bool = False
    diff_text: str | None = None
    sources: dict[str, str] = field(default_factory=dict)
    changed_files: int = 0
    changed_lines: int = 0
    note_fragment: str = ""


CASES = (
    Case(
        name="test-only-change",
        mode="diff",
        targets=("tests/test_auth.py",),
        diff_text=make_diff(
            "tests/test_auth.py",
            added=("def test_login():", "    assert login()"),
            new_file=True,
        ),
        true_flags=frozenset({"touchesTests"}),
        non_trivial=False,
        changed_files=1,
        changed_lines=2,
        note_fragment="classified as test surfaces",
    ),
    Case(
        name="auth-change",
        mode="diff",
        targets=("src/auth/service.py",),
        diff_text=make_diff(
            "src/auth/service.py",
            added=("def authorize(user):", '    return user.role == "admin"'),
        ),
        true_flags=frozenset({"touchesAuthOrPermissions", "touchesDataIntegrity"}),
        non_trivial=True,
        uncertain=True,
        changed_files=1,
        changed_lines=2,
    ),
    Case(
        name="schema-migration",
        mode="diff",
        targets=("migrations/0002_orders.sql",),
        diff_text=make_diff(
            "migrations/0002_orders.sql",
            added=("ALTER TABLE orders ADD COLUMN status text;",),
            new_file=True,
        ),
        true_flags=frozenset({"touchesDbSchemaOrMigrations", "touchesDataIntegrity"}),
        non_trivial=True,
        uncertain=True,
        changed_files=1,
        changed_lines=1,
    ),
    Case(
        name="state-invariant-without-migration",
        mode="diff",
        targets=("src/orders/state.py",),
        diff_text=make_diff(
            "src/orders/state.py",
            added=(
                "def transition(order):",
                "    if order.status not in ALLOWED_STATUSES:",
                '        raise ValueError("invariant violated")',
            ),
        ),
        true_flags=frozenset({"touchesDataIntegrity"}),
        non_trivial=True,
        changed_files=1,
        changed_lines=3,
    ),
    Case(
        name="opaque-invariant-helper",
        mode="diff",
        targets=("src/domain/normalization.py",),
        diff_text=make_diff(
            "src/domain/normalization.py",
            added=("def apply(record):", "    return normalize(record)"),
        ),
        true_flags=frozenset({"touchesDataIntegrity"}),
        non_trivial=True,
        uncertain=True,
        changed_files=1,
        changed_lines=2,
        note_fragment="no deterministic rule establishes",
    ),
    Case(
        name="ambiguous-persistence",
        mode="cold_repo",
        targets=("src/app/service.py",),
        sources={"src/app/service.py": "def save_order(order):\n    return repo.save(order)\n"},
        true_flags=frozenset({"touchesDataIntegrity"}),
        non_trivial=True,
        uncertain=True,
        note_fragment="persistence/state-write signals are present without an explicit invariant",
    ),
    Case(
        name="comment-only-change",
        mode="diff",
        targets=("src/app/service.py",),
        diff_text=make_diff(
            "src/app/service.py",
            deleted=("# TODO: authenticate later",),
            added=("# TODO: authenticate later, maybe",),
        ),
        true_flags=frozenset({"touchesDataIntegrity"}),
        non_trivial=True,
        uncertain=True,
        changed_files=1,
        changed_lines=2,
    ),
    Case(
        name="whitespace-only-change",
        mode="diff",
        targets=("src/app/service.py",),
        diff_text=make_diff(
            "src/app/service.py",
            deleted=("value = 1",),
            added=("value    =    1",),
        ),
        true_flags=frozenset({"touchesDataIntegrity"}),
        non_trivial=True,
        uncertain=True,
        changed_files=1,
        changed_lines=2,
    ),
    Case(
        name="cold-mode-classification",
        mode="cold_repo",
        targets=("src/auth/login.py",),
        sources={
            "src/auth/login.py": "def login(request):\n    return authenticate(request.json)\n"
        },
        true_flags=frozenset(
            {
                "touchesAuthOrPermissions",
                "touchesExternalInputOrQueries",
                "touchesDataIntegrity",
            }
        ),
        non_trivial=True,
        uncertain=True,
        changed_files=0,
        changed_lines=0,
    ),
    Case(
        name="doc-only-change",
        mode="diff",
        targets=("docs/guide.md",),
        diff_text=make_diff(
            "docs/guide.md",
            added=("# Authenticate with the API",),
        ),
        non_trivial=False,
        changed_files=1,
        changed_lines=1,
        note_fragment="Documentation targets were excluded",
    ),
    Case(
        name="deleted-test-file",
        mode="diff",
        targets=("tests/test_legacy.py",),
        diff_text=make_diff(
            "tests/test_legacy.py",
            deleted=("def test_legacy():",),
            deleted_file=True,
        ),
        true_flags=frozenset({"touchesTests"}),
        non_trivial=False,
        changed_files=1,
        changed_lines=1,
    ),
    Case(
        name="external-input-and-sql",
        mode="diff",
        targets=("src/api/handler.py",),
        diff_text=make_diff(
            "src/api/handler.py",
            added=("payload = request.json", "rows = query('SELECT * FROM users')"),
        ),
        true_flags=frozenset({"touchesExternalInputOrQueries", "touchesDataIntegrity"}),
        non_trivial=True,
        uncertain=True,
        changed_files=1,
        changed_lines=2,
    ),
    Case(
        name="secrets-and-env",
        mode="diff",
        targets=("src/settings.py",),
        diff_text=make_diff(
            "src/settings.py",
            added=('API_KEY = os.environ["API_KEY"]',),
        ),
        true_flags=frozenset(
            {
                "touchesSecretsOrPii",
                "touchesInfraEnvOrFlags",
                "touchesDataIntegrity",
            }
        ),
        non_trivial=True,
        uncertain=True,
        changed_files=1,
        changed_lines=1,
    ),
    Case(
        name="external-io-queue",
        mode="diff",
        targets=("src/jobs/publish.py",),
        diff_text=make_diff(
            "src/jobs/publish.py",
            added=("kafka.publish(event)",),
        ),
        true_flags=frozenset({"touchesExternalIoOrQueues", "touchesDataIntegrity"}),
        non_trivial=True,
        uncertain=True,
        changed_files=1,
        changed_lines=1,
    ),
    Case(
        name="infra-feature-flag",
        mode="diff",
        targets=("Dockerfile",),
        diff_text=make_diff(
            "Dockerfile",
            added=("ENV FEATURE_FLAG=new-checkout",),
        ),
        true_flags=frozenset({"touchesInfraEnvOrFlags", "touchesDataIntegrity"}),
        non_trivial=True,
        uncertain=True,
        changed_files=1,
        changed_lines=1,
    ),
)


@pytest.mark.parametrize("case", CASES, ids=[case.name for case in CASES])
def test_surface_scenarios(case: Case) -> None:
    profile = profile_surface(
        case.targets,
        mode=case.mode,  # type: ignore[arg-type]
        diff_text=case.diff_text,
        sources=case.sources or None,
    )

    assert manifest_flags(profile) == {flag: flag in case.true_flags for flag in FLAGS}
    assert profile.non_trivial is case.non_trivial
    assert profile.data_integrity_uncertain is case.uncertain
    assert profile.manifest.changedFilesCount == case.changed_files
    assert profile.manifest.changedLinesCount == case.changed_lines
    if case.note_fragment:
        assert any(case.note_fragment in note for note in profile.coverage_notes)


def test_test_only_routing_semantics_are_preserved() -> None:
    case = next(case for case in CASES if case.name == "test-only-change")
    profile = profile_surface(case.targets, mode="diff", diff_text=case.diff_text)

    lenses = route_lenses(
        profile.manifest.to_contract_dict(),
        non_trivial=profile.non_trivial,
        data_integrity_uncertain=profile.data_integrity_uncertain,
    )

    assert set(lenses) == {"correctness_domain", "verification_maintainability"}


def test_ambiguous_integrity_forces_data_migrations_and_note() -> None:
    case = next(case for case in CASES if case.name == "ambiguous-persistence")
    profile = profile_surface(case.targets, mode="cold_repo", sources=case.sources)

    lenses = route_lenses(
        profile.manifest.to_contract_dict(),
        non_trivial=profile.non_trivial,
        data_integrity_uncertain=profile.data_integrity_uncertain,
    )

    assert "data_migrations" in lenses
    assert profile.manifest.touchesDataIntegrity is True
    assert any("FR-008a" in note for note in profile.coverage_notes)


def test_opaque_invariant_helper_forces_only_data_migrations() -> None:
    case = next(case for case in CASES if case.name == "opaque-invariant-helper")
    profile = profile_surface(case.targets, mode="diff", diff_text=case.diff_text)

    lenses = route_lenses(
        profile.manifest.to_contract_dict(),
        non_trivial=profile.non_trivial,
        data_integrity_uncertain=profile.data_integrity_uncertain,
    )

    assert set(lenses) == {"correctness_domain", "data_migrations"}
    assert len(lenses) < 6
    assert any("no deterministic rule establishes" in reason for reason in profile.uncertainties)
    assert any("FR-008a" in note for note in profile.coverage_notes)


def test_unparseable_diff_records_coverage_instead_of_claiming_clean() -> None:
    profile = profile_surface(
        ("src/app.py",),
        mode="diff",
        diff_text="not a unified diff\n@@ broken @@\n",
    )

    assert any("Diff could not be fully parsed" in note for note in profile.coverage_notes)
    assert profile.non_trivial is True
    assert profile.manifest.touchesDataIntegrity is True
    assert profile.data_integrity_uncertain is True


def _run_git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        },
    )
    return completed.stdout


@pytest.mark.skipif(shutil.which("git") is None, reason="git executable is required")
def test_real_git_diff_counts_space_and_quoted_non_ascii_paths(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _run_git(repo, "init", "-q")
    _run_git(repo, "config", "user.email", "surface@example.com")
    _run_git(repo, "config", "user.name", "Surface Test")
    _run_git(repo, "config", "core.autocrlf", "false")

    space_path = "src/space file.py"
    unicode_path = "src/caf\u00e9.py"
    for path, content in (
        (space_path, "old_space = 1\n"),
        (unicode_path, "old_cafe = 1\n"),
    ):
        file_path = repo / path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content, encoding="utf-8", newline="\n")
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-qm", "initial")

    (repo / space_path).write_text("new_space = 1\n", encoding="utf-8", newline="\n")
    (repo / unicode_path).write_text("new_cafe = 1\n", encoding="utf-8", newline="\n")
    patch = _run_git(
        repo,
        "-c",
        "core.quotePath=true",
        "diff",
        "--no-ext-diff",
        "--no-textconv",
    )
    assert "caf\\303\\251" in patch or "caf\u00e9" in patch

    profile = profile_surface((space_path, unicode_path), mode="diff", diff_text=patch)

    assert profile.manifest.changedFilesCount == 2
    assert profile.manifest.changedLinesCount == 4
    assert profile.non_trivial is True
    assert not any("could not be fully parsed" in note for note in profile.coverage_notes)
    assert not any("not present in the diff" in note for note in profile.coverage_notes)
    assert profile.data_integrity_uncertain is True


_NONTRIVIAL_REAL_DIFF_CASES = (
    (
        "string-whitespace",
        'def msg():\n    return "hello world"\n',
        'def msg():\n    return "helloworld"\n',
    ),
    (
        "statement-reorder",
        "def f(x):\n    x = clean(x)\n    return store(x)\n",
        "def f(x):\n    return store(x)\n    x = clean(x)\n",
    ),
    (
        "reindent",
        "def f(x):\n    return x\n",
        "def f(x):\n  return x\n",
    ),
    (
        "comment-only",
        "def f(x):\n    return x\n",
        "def f(x):\n    # note\n    return x\n",
    ),
)


@pytest.mark.parametrize(
    ("case_id", "before", "after"),
    _NONTRIVIAL_REAL_DIFF_CASES,
    ids=[case[0] for case in _NONTRIVIAL_REAL_DIFF_CASES],
)
@pytest.mark.skipif(shutil.which("git") is None, reason="git executable is required")
def test_real_git_line_modifications_activate_correctness(
    tmp_path: Path, case_id: str, before: str, after: str
) -> None:
    repo = tmp_path / case_id
    repo.mkdir()
    _run_git(repo, "init", "-q")
    _run_git(repo, "config", "user.email", "surface@example.com")
    _run_git(repo, "config", "user.name", "Surface Test")
    _run_git(repo, "config", "core.autocrlf", "false")

    path = "src/app.py"
    file_path = repo / path
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(before, encoding="utf-8", newline="\n")
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-qm", "base")

    file_path.write_text(after, encoding="utf-8", newline="\n")
    patch = _run_git(repo, "diff", "--no-ext-diff", "--no-textconv")
    profile = profile_surface((path,), mode="diff", diff_text=patch)
    lenses = route_lenses(
        profile.manifest.to_contract_dict(),
        non_trivial=profile.non_trivial,
        data_integrity_uncertain=profile.data_integrity_uncertain,
    )

    assert profile.manifest.changedFilesCount == 1
    assert profile.manifest.changedLinesCount > 0
    assert profile.non_trivial is True
    assert "correctness_domain" in lenses
    assert profile.manifest.touchesTests is False


def test_counts_only_actual_changed_target_files_and_lines() -> None:
    diff_text = "\n".join(
        (
            make_diff("src/app.py", added=("x = 1",)),
            make_diff(
                "tests/test_app.py",
                added=("def test_x():", "    assert True"),
                new_file=True,
            ),
            make_diff("src/unrelated.py", added=("y = 2",)),
            make_diff("docs/readme.md", added=("# changed",)),
        )
    )

    profile = profile_surface(("src/app.py", "tests/test_app.py"), mode="diff", diff_text=diff_text)

    assert profile.manifest.changedFilesCount == 2
    assert profile.manifest.changedLinesCount == 3
    assert any("2 file(s) outside target_files" in note for note in profile.coverage_notes)


def test_comment_only_diff_is_not_masked_by_supplied_source() -> None:
    path = "src/app/service.py"
    diff_text = make_diff(
        path,
        deleted=("# old comment",),
        added=("# new comment",),
    )

    profile = profile_surface(
        (path,),
        mode="diff",
        diff_text=diff_text,
        sources={path: "def authenticate(request):\n    return request.user\n"},
    )

    assert profile.non_trivial is True
    assert profile.manifest.touchesAuthOrPermissions is False
    assert profile.manifest.touchesExternalInputOrQueries is False


def test_missing_source_text_is_explicit_and_conservative() -> None:
    profile = profile_surface(("src/app/service.py",), mode="cold_repo")

    assert profile.manifest.touchesDataIntegrity is True
    assert profile.data_integrity_uncertain is True
    assert any("No source text was supplied" in note for note in profile.coverage_notes)
    assert any("could not be determined" in reason for reason in profile.uncertainties)


@pytest.mark.parametrize(
    ("case_id", "patch"),
    (
        (
            "mode-only",
            "diff --git a/src/auth/service.py b/src/auth/service.py\n"
            "old mode 100644\n"
            "new mode 100755\n",
        ),
        (
            "binary",
            "diff --git a/src/auth/service.py b/src/auth/service.py\n"
            "index 0000000..1111111 100644\n"
            "Binary files a/src/auth/service.py and b/src/auth/service.py differ\n",
        ),
        (
            "empty-new-file",
            "diff --git a/src/auth/service.py b/src/auth/service.py\n"
            "new file mode 100644\n"
            "index 0000000..e69de29\n"
            "--- /dev/null\n"
            "+++ b/src/auth/service.py\n",
        ),
    ),
    ids=["mode-only", "binary", "empty-new-file"],
)
def test_path_flags_apply_without_content_lines(case_id: str, patch: str) -> None:
    path = "src/auth/service.py"
    profile = profile_surface((path,), mode="diff", diff_text=patch)
    lenses = route_lenses(
        profile.manifest.to_contract_dict(),
        non_trivial=profile.non_trivial,
        data_integrity_uncertain=profile.data_integrity_uncertain,
    )

    assert profile.manifest.touchesAuthOrPermissions is True
    assert profile.manifest.changedFilesCount == 1
    assert profile.manifest.changedLinesCount == 0
    assert profile.non_trivial is False
    assert "security_trust" in lenses
    assert any(
        "contained no added or deleted content lines" in note for note in profile.coverage_notes
    )


def test_empty_auth_source_keeps_path_flag_and_records_coverage() -> None:
    path = "src/auth/service.py"
    profile = profile_surface((path,), mode="cold_repo", sources={path: ""})

    assert profile.manifest.touchesAuthOrPermissions is True
    assert profile.non_trivial is True
    assert any(
        "Source text for application target" in note and "was empty" in note
        for note in profile.coverage_notes
    )
    assert any("path-based signals were still applied" in note for note in profile.coverage_notes)


def test_limitations_are_always_documented() -> None:
    profile = profile_surface(("src/app.py",), mode="cold_repo", sources={"src/app.py": "x = 1\n"})

    assert any("not semantic proof" in note for note in profile.coverage_notes)
    assert profile.coverage_notes == tuple(sorted(set(profile.coverage_notes)))
    assert profile.uncertainties == tuple(sorted(set(profile.uncertainties)))


def test_profile_is_deterministic() -> None:
    diff_text = make_diff("src/auth/service.py", added=("def authorize(user):",))

    first = profile_surface(("src/auth/service.py",), mode="diff", diff_text=diff_text)
    second = profile_surface(("src/auth/service.py",), mode="diff", diff_text=diff_text)

    assert first == second


def test_duplicate_targets_are_collapsed() -> None:
    profile = profile_surface(
        ("src/auth/service.py", "src/auth/service.py"),
        mode="diff",
        diff_text=make_diff("src/auth/service.py", added=("def authorize(user):",)),
    )

    assert profile.manifest.changedFilesCount == 1


def test_target_files_not_in_diff_are_reported_but_not_counted() -> None:
    profile = profile_surface(
        ("src/auth/service.py", "src/app.py"),
        mode="diff",
        diff_text=make_diff("src/auth/service.py", added=("def authorize(user):",)),
    )

    assert profile.manifest.changedFilesCount == 1
    assert any("not present in the diff" in note for note in profile.coverage_notes)


def test_diff_mode_requires_diff_text() -> None:
    with pytest.raises(ValueError, match="requires diff_text"):
        profile_surface(("src/app.py",), mode="diff")


@pytest.mark.parametrize(
    ("kwargs", "error"),
    (
        ({"target_files": (), "mode": "cold_repo"}, ValueError),
        ({"target_files": ("",), "mode": "cold_repo"}, ValueError),
        ({"target_files": ("src/app.py",), "mode": "bogus"}, ValueError),
        ({"target_files": "src/app.py", "mode": "cold_repo"}, TypeError),
        ({"target_files": (1,), "mode": "cold_repo"}, TypeError),
        (
            {"target_files": ("src/app.py",), "mode": "cold_repo", "sources": {"a.py": 1}},
            TypeError,
        ),
    ),
)
def test_input_validation(kwargs: dict[str, object], error: type[Exception]) -> None:
    with pytest.raises(error):
        profile_surface(**kwargs)  # type: ignore[arg-type]
