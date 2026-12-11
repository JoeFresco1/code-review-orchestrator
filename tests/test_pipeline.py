"""Integration tests for deterministic review intake and planning (FR-001/002/003/006/007/008).

Every repository below is a temporary real git repository.  The tests exercise
the actual pinned Git reader, diff/cold inventory, slicing, surface profiling,
and routing together.  They also snapshot tracked content, status, refs, and
HEAD around each plan to prove the planning stage is read-only and never uses
mutable work-tree content as pinned content.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from code_review_engine.git_reader import ChangedPath, NoChangedFiles, RepositoryUnavailable
from code_review_engine.pipeline import (
    IntakeError,
    PathMappingError,
    PlannedSlice,
    ReviewIntake,
    ReviewPlan,
    _ensure_changed_paths_representable,
    _ensure_inventory_paths_representable,
    _profile_patch_text,
    _split_patch_by_path,
    plan_review,
)
from code_review_engine.slicing import NoReviewableChanges, ScopeLimits

_GIT = shutil.which("git") or "git"
_GIT_ENV = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
_GIT_ENV.update(
    {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_AUTHOR_NAME": "Pipeline Tests",
        "GIT_AUTHOR_EMAIL": "tests@example.invalid",
        "GIT_COMMITTER_NAME": "Pipeline Tests",
        "GIT_COMMITTER_EMAIL": "tests@example.invalid",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00+0000",
        "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+0000",
    }
)


def _git(repo: Path, *args: str) -> bytes:
    command = [
        _GIT,
        "--no-pager",
        "-C",
        str(repo),
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.pager=cat",
        *args,
    ]
    completed = subprocess.run(  # noqa: S603 - fixed argument list, shell=False
        command,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        shell=False,
        env=_GIT_ENV,
    )
    if completed.returncode != 0:
        stderr = completed.stderr.decode("utf-8", errors="replace")
        raise AssertionError(f"git {' '.join(args)} failed: {stderr}")
    return completed.stdout


def _text(data: bytes) -> str:
    return data.decode("utf-8")


def _init_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Pipeline Tests")
    _git(root, "config", "user.email", "tests@example.invalid")
    _git(root, "config", "commit.gpgsign", "false")
    _git(root, "config", "core.autocrlf", "false")
    return root


def _write_text(repo: Path, relative: str, content: str) -> None:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="")


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _text(_git(repo, "rev-parse", "HEAD")).strip()


def _limits(
    *,
    target: int = 10,
    context: int = 10,
    patch: int = 100_000,
) -> ScopeLimits:
    return ScopeLimits(
        max_target_files=target,
        max_context_files=context,
        max_patch_bytes=patch,
    )


def _snapshot(repo: Path) -> dict[str, object]:
    head = _text(_git(repo, "rev-parse", "HEAD")).strip()
    branch = _text(_git(repo, "rev-parse", "--abbrev-ref", "HEAD")).strip()
    refs = _git(repo, "for-each-ref", "--format=%(refname) %(objectname) %(symref)")
    status = _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    files: dict[str, str] = {}

    tree = _git(repo, "ls-tree", "-r", "-z", "--full-tree", "HEAD")
    for entry in tree.split(b"\0"):
        if not entry:
            continue
        header, _separator, raw_path = entry.partition(b"\t")
        _mode, object_type, _object_id = header.split(b" ")
        if object_type != b"blob":
            continue
        path = os.fsdecode(raw_path)
        full_path = repo / path
        files[path] = (
            hashlib.sha256(full_path.read_bytes()).hexdigest()
            if full_path.is_file()
            else "<missing>"
        )

    return {
        "head": head,
        "branch": branch,
        "refs": refs,
        "status": status,
        "files": files,
    }


def _slice_for(plan: ReviewPlan, target: str) -> PlannedSlice:
    matches = [planned for planned in plan.slices if target in planned.slice.targetFiles]
    assert len(matches) == 1, f"expected one slice for {target}, got {len(matches)}"
    return matches[0]


def test_test_only_diff_routes_exactly_correctness_and_verification(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "src/app.py", "def run():\n    return 1\n")
    _write_text(repo, "tests/test_app.py", "def test_run():\n    assert run() == 1\n")
    base = _commit(repo, "base")

    _write_text(
        repo,
        "tests/test_app.py",
        "def test_run():\n    assert run() == 1\n\n\n"
        "def test_failure_path():\n    assert run() == 1\n",
    )
    head = _commit(repo, "add test")

    plan = plan_review(
        ReviewIntake(
            repo_path=repo,
            mode="diff",
            base_ref=base,
            head_ref=head,
            limits=_limits(),
        )
    )

    assert plan.mode == "diff"
    assert plan.base_commit_sha == base
    assert plan.head_commit_sha == head
    assert plan.changed_paths == (ChangedPath("M", "tests/test_app.py"),)

    planned = _slice_for(plan, "tests/test_app.py")
    assert planned.surface.non_trivial is False
    assert planned.slice.manifest.touchesTests is True
    assert planned.slice.manifest is planned.surface.manifest
    assert set(planned.activated_lenses) == {
        "correctness_domain",
        "verification_maintainability",
    }
    assert plan.activated_lenses == (
        "correctness_domain",
        "verification_maintainability",
    )
    assert any("Test targets" in gap for gap in planned.coverage_gaps)


def test_data_integrity_uncertainty_forces_data_migrations(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "src/ledger.py", "def total(values):\n    return sum(values)\n")
    base = _commit(repo, "base")

    _write_text(repo, "src/ledger.py", "def total(values):\n    return sum(values) + 1\n")
    head = _commit(repo, "change total")

    plan = plan_review(
        ReviewIntake(
            repo_path=repo,
            mode="diff",
            base_ref=base,
            head_ref=head,
            limits=_limits(),
        )
    )

    planned = _slice_for(plan, "src/ledger.py")
    assert planned.surface.non_trivial is True
    assert planned.surface.data_integrity_uncertain is True
    assert planned.slice.manifest.touchesDataIntegrity is True
    assert set(planned.activated_lenses) == {"correctness_domain", "data_migrations"}
    assert any("Data-integrity uncertainty" in gap for gap in plan.coverage_gaps)


def test_diff_plan_uses_pinned_patches_and_does_not_use_dirty_worktree(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    _write_text(
        repo,
        "src/auth/service.py",
        "from src.billing.helpers import charge\n\n\n"
        "def authenticate(user):\n    return charge(user)\n",
    )
    _write_text(repo, "src/billing/helpers.py", "def charge(amount):\n    return amount\n")
    _write_text(repo, "src/billing/service.py", "def charge(amount):\n    return amount\n")
    _write_text(repo, "src/secret/leak.py", "password = 'committed'\n")
    base = _commit(repo, "base")

    _write_text(
        repo,
        "src/auth/service.py",
        "from src.billing.helpers import charge\n\n\n"
        "def authenticate(user):\n    return charge(user) if user else None\n",
    )
    _write_text(
        repo,
        "src/billing/service.py",
        "def charge(amount):\n    return amount * 2\n",
    )
    head = _commit(repo, "head")

    _write_text(
        repo,
        "src/auth/service.py",
        "from src.secret.leak import password\n\nUNCOMMITTED_AUTH_CONTENT = password\n",
    )
    _write_text(repo, "src/billing/service.py", "UNCOMMITTED_BILLING_CONTENT = 1\n")
    _write_text(repo, "src/untracked.py", "password = 'not-committed'\n")
    before = _snapshot(repo)

    plan = plan_review(
        ReviewIntake(
            repo_path=repo,
            mode="diff",
            base_ref=base,
            head_ref=head,
            limits=_limits(),
        )
    )

    after = _snapshot(repo)
    assert after == before
    assert plan.head_commit_sha == head
    assert "src/untracked.py" not in plan.inventory

    auth = _slice_for(plan, "src/auth/service.py")
    billing = _slice_for(plan, "src/billing/service.py")

    assert auth.slice.diffPatch is not None
    assert billing.slice.diffPatch is not None
    assert "return charge(user) if user else None" in auth.slice.diffPatch
    assert "UNCOMMITTED_AUTH_CONTENT" not in auth.slice.diffPatch
    assert "src/billing/service.py" not in auth.slice.diffPatch

    assert "return amount * 2" in billing.slice.diffPatch
    assert "UNCOMMITTED_BILLING_CONTENT" not in billing.slice.diffPatch
    assert "src/auth/service.py" not in billing.slice.diffPatch

    # One-hop context must come from the pinned head blob, not the dirty file
    # that now imports src.secret.leak.
    assert "src/billing/helpers.py" in auth.slice.contextFiles
    assert "src/secret/leak.py" not in auth.slice.contextFiles

    assert "security_trust" in auth.activated_lenses
    assert "security_trust" not in billing.activated_lenses


def test_diff_plan_maps_added_and_deleted_patch_sections(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "src/old.py", "def old():\n    return 1\n")
    _write_text(repo, "src/keep.py", "def keep():\n    return 1\n")
    base = _commit(repo, "base")

    (repo / "src" / "old.py").unlink()
    _write_text(repo, "src/new.py", "def new():\n    return 2\n")
    _write_text(repo, "src/keep.py", "def keep():\n    return 2\n")
    head = _commit(repo, "add, delete, modify")

    plan = plan_review(
        ReviewIntake(
            repo_path=repo,
            mode="diff",
            base_ref=base,
            head_ref=head,
            limits=_limits(),
        )
    )

    old_slice = _slice_for(plan, "src/old.py")
    new_slice = _slice_for(plan, "src/new.py")
    keep_slice = _slice_for(plan, "src/keep.py")

    assert old_slice.slice.diffPatch is not None
    assert new_slice.slice.diffPatch is not None
    assert keep_slice.slice.diffPatch is not None
    assert "def old" in old_slice.slice.diffPatch
    assert "def new" in new_slice.slice.diffPatch
    assert "return 2" in keep_slice.slice.diffPatch
    assert set(plan.target_files) <= set(plan.reviewable_files)
    assert "src/old.py" in plan.reviewable_files
    assert not any("patch section not found" in gap for gap in plan.coverage_gaps)


def test_zero_change_diff_fails_explicitly(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "app.py", "value = 1\n")
    base = _commit(repo, "base")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "empty")
    empty = _text(_git(repo, "rev-parse", "HEAD")).strip()

    with pytest.raises(NoChangedFiles) as excinfo:
        plan_review(
            ReviewIntake(
                repo_path=repo,
                mode="diff",
                base_ref=base,
                head_ref=empty,
                limits=_limits(),
            )
        )

    assert base in str(excinfo.value)
    assert empty in str(excinfo.value)


def test_diff_with_only_excluded_changes_fails_explicitly(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "package-lock.json", "{}\n")
    base = _commit(repo, "base")

    _write_text(repo, "package-lock.json", '{"changed": true}\n')
    head = _commit(repo, "lockfile only")

    with pytest.raises(NoReviewableChanges):
        plan_review(
            ReviewIntake(
                repo_path=repo,
                mode="diff",
                base_ref=base,
                head_ref=head,
                limits=_limits(),
            )
        )


def test_invalid_repository_fails_explicitly(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()

    with pytest.raises(RepositoryUnavailable):
        plan_review(
            ReviewIntake(
                repo_path=plain,
                mode="cold_repo",
                limits=_limits(),
            )
        )


def test_cold_plan_covers_pinned_inventory_exclusions_and_routing(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "src/api/handler.py", "def handle(request):\n    return request\n")
    _write_text(repo, "src/domain/model.py", "class Model:\n    value = 1\n")
    _write_text(
        repo,
        "db/migrations/001_init.sql",
        "CREATE TABLE items (id INTEGER PRIMARY KEY);\n",
    )
    _write_text(repo, "tests/test_model.py", "def test_value():\n    assert True\n")
    _write_text(repo, "docs/README.md", "# Docs\n")
    _write_text(repo, "infra/Dockerfile", "FROM python:3.12\n")
    _write_text(repo, "package-lock.json", "{}\n")
    head = _commit(repo, "cold inventory")

    _write_text(repo, "src/domain/model.py", "SECRET = 'hunter2'\n")
    before = _snapshot(repo)

    plan = plan_review(
        ReviewIntake(
            repo_path=repo,
            mode="cold_repo",
            limits=_limits(),
            spec_context="cold-plan-context",
        )
    )

    after = _snapshot(repo)
    assert after == before
    assert plan.base_commit_sha is None
    assert plan.head_commit_sha == head
    assert all(planned.slice.specContext == "cold-plan-context" for planned in plan.slices)
    assert "package-lock.json" not in plan.reviewable_files
    assert any(
        exclusion.path == "package-lock.json" and exclusion.rule == "lockfile"
        for exclusion in plan.exclusions
    )

    targets = [path for planned in plan.slices for path in planned.slice.targetFiles]
    assert len(targets) == len(set(targets))
    assert set(targets) == set(plan.reviewable_files)
    assert "package-lock.json" not in targets

    # The dirty work tree contains a secret signal, but cold profiling must read
    # the pinned commit blob, not the mutable file.
    assert not any(planned.slice.manifest.touchesSecretsOrPii for planned in plan.slices)

    test_slice = _slice_for(plan, "tests/test_model.py")
    assert set(test_slice.activated_lenses) == {
        "correctness_domain",
        "verification_maintainability",
    }

    migration_slice = _slice_for(plan, "db/migrations/001_init.sql")
    assert "data_migrations" in migration_slice.activated_lenses

    api_slice = _slice_for(plan, "src/api/handler.py")
    assert "security_trust" in api_slice.activated_lenses


@pytest.mark.skipif(
    os.name == "nt",
    reason="Windows file names reject control characters",
)
def test_diff_plan_splits_git_quoted_patch_paths(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    name = "line\nbreak.py"
    _write_text(repo, name, "def run():\n    return 1\n")
    base = _commit(repo, "base")

    _write_text(repo, name, "def run():\n    return 2\n")
    head = _commit(repo, "head")

    plan = plan_review(
        ReviewIntake(
            repo_path=repo,
            mode="diff",
            base_ref=base,
            head_ref=head,
            limits=_limits(),
        )
    )

    planned = _slice_for(plan, name)
    assert planned.slice.diffPatch is not None
    assert "return 2" in planned.slice.diffPatch
    assert planned.slice.manifest.changedLinesCount == 2
    assert not any("patch section not found" in gap for gap in plan.coverage_gaps)


def test_chmod_only_auth_change_uses_pinned_source_not_dirty_worktree(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    source = "def authenticate(user):\n    return user\n"
    _write_text(repo, "src/auth/service.py", source)
    base = _commit(repo, "base")

    _git(repo, "update-index", "--chmod=+x", "src/auth/service.py")
    _git(repo, "commit", "-q", "-m", "chmod only")
    head = _text(_git(repo, "rev-parse", "HEAD")).strip()

    # The mutable work tree no longer contains an auth signal.  The plan must
    # still profile the pinned head blob.
    _write_text(repo, "src/auth/service.py", "NOT_AUTH = 1\n")
    before = _snapshot(repo)

    plan = plan_review(
        ReviewIntake(
            repo_path=repo,
            mode="diff",
            base_ref=base,
            head_ref=head,
            limits=_limits(),
        )
    )

    after = _snapshot(repo)
    assert after == before
    planned = _slice_for(plan, "src/auth/service.py")
    assert planned.slice.manifest.changedFilesCount == 1
    assert planned.slice.manifest.changedLinesCount == 0
    assert planned.surface.non_trivial is False
    assert planned.slice.manifest.touchesAuthOrPermissions is True
    assert set(planned.activated_lenses) == {"security_trust"}
    assert planned.slice.diffPatch is not None
    assert "old mode 100644" in planned.slice.diffPatch
    assert "new mode 100755" in planned.slice.diffPatch
    assert "NOT_AUTH" not in planned.slice.diffPatch


def test_headerless_patch_path_with_space_b_is_not_dropped(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "src/keep.py", "x = 1\n")
    base = _commit(repo, "base")

    _write_text(repo, "src/img b/empty_auth.py", "")
    head = _commit(repo, "add empty file in a ' b/' directory")

    plan = plan_review(
        ReviewIntake(
            repo_path=repo,
            mode="diff",
            base_ref=base,
            head_ref=head,
            limits=_limits(),
        )
    )

    planned = _slice_for(plan, "src/img b/empty_auth.py")
    assert planned.slice.manifest.changedFilesCount == 1
    assert planned.slice.manifest.changedLinesCount == 0
    assert planned.slice.manifest.touchesAuthOrPermissions is True
    assert planned.surface.non_trivial is False
    assert "security_trust" in planned.activated_lenses
    assert not any("not present in the diff" in gap for gap in planned.coverage_gaps)
    assert not any("outside target_files" in gap for gap in planned.coverage_gaps)
    assert any("pinned source" in gap and "empty" in gap for gap in planned.coverage_gaps)


def test_headerless_binary_path_with_space_b_is_not_dropped(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "src/keep.py", "x = 1\n")
    base = _commit(repo, "base")

    binary_path = repo / "src" / "img b" / "payload.txt"
    binary_path.parent.mkdir(parents=True)
    binary_path.write_bytes(b"A\x00B\x00C")
    head = _commit(repo, "add NUL-containing file in a ' b/' directory")

    plan = plan_review(
        ReviewIntake(
            repo_path=repo,
            mode="diff",
            base_ref=base,
            head_ref=head,
            limits=_limits(),
        )
    )

    planned = _slice_for(plan, "src/img b/payload.txt")
    assert planned.slice.manifest.changedFilesCount == 1
    assert planned.slice.manifest.changedLinesCount == 0
    assert not any("not present in the diff" in gap for gap in planned.coverage_gaps)
    assert not any("outside target_files" in gap for gap in planned.coverage_gaps)


def test_leading_dash_path_records_source_gap_without_crashing(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "-weird.py", "x = 1\n")
    base = _commit(repo, "base")

    _write_text(repo, "-weird.py", "x = 2\n")
    head = _commit(repo, "head")

    plan = plan_review(
        ReviewIntake(
            repo_path=repo,
            mode="diff",
            base_ref=base,
            head_ref=head,
            limits=_limits(),
        )
    )

    planned = _slice_for(plan, "-weird.py")
    assert planned.slice.manifest.changedLinesCount == 2
    assert planned.surface.non_trivial is True
    assert any(
        "pinned source text unavailable" in gap and "must not start with '-'" in gap
        for gap in plan.coverage_gaps
    )


def test_cold_leading_dash_path_records_source_gap_without_crashing(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "-weird.py", "x = 1\n")
    _commit(repo, "cold inventory")

    plan = plan_review(
        ReviewIntake(
            repo_path=repo,
            mode="cold_repo",
            limits=_limits(),
        )
    )

    planned = _slice_for(plan, "-weird.py")
    assert planned.slice.manifest.touchesDataIntegrity is True
    assert any(
        "pinned source text unavailable" in gap and "must not start with '-'" in gap
        for gap in plan.coverage_gaps
    )


def test_synthetic_quoted_invalid_byte_path_maps_without_crashing() -> None:
    name = "caf\udce9\n.py"
    escaped = b"caf\xe9\\n.py"
    patch = (
        b'diff --git "a/'
        + escaped
        + b'" "b/'
        + escaped
        + b'"\n'
        + b"index 1111111..2222222 100644\n"
        + b'--- "a/'
        + escaped
        + b'"\n'
        + b'+++ "b/'
        + escaped
        + b'"\n'
        + b"@@ -0,0 +1 @@\n+x\n"
    )

    patches, gaps = _split_patch_by_path(patch, [name])
    assert gaps == ()
    assert patches[name]

    repaired, gap = _profile_patch_text(patches[name], name)
    assert repaired.startswith("diff --git ")
    assert gap is not None
    assert "cannot be represented safely" in gap


def test_synthetic_backslash_paths_fail_closed_on_every_platform() -> None:
    changed = ChangedPath("M", "src\\a.py")

    with pytest.raises(PathMappingError):
        _ensure_changed_paths_representable([changed])
    with pytest.raises(PathMappingError):
        _ensure_inventory_paths_representable(["src\\a.py"])


@pytest.mark.skipif(
    os.name == "nt",
    reason="backslash is a path separator on Windows",
)
def test_backslash_changed_path_fails_explicitly(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "src\\a.py", "x = 1\n")
    base = _commit(repo, "base")

    _write_text(repo, "src\\a.py", "x = 2\n")
    head = _commit(repo, "head")

    with pytest.raises(PathMappingError) as excinfo:
        plan_review(
            ReviewIntake(
                repo_path=repo,
                mode="diff",
                base_ref=base,
                head_ref=head,
                limits=_limits(),
            )
        )

    assert "normalizes" in str(excinfo.value)
    assert "silently" in str(excinfo.value)


@pytest.mark.skipif(
    os.name == "nt",
    reason="backslash is a path separator on Windows",
)
def test_cold_backslash_inventory_fails_explicitly(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "src\\a.py", "x = 1\n")
    _commit(repo, "cold inventory")

    with pytest.raises(PathMappingError) as excinfo:
        plan_review(
            ReviewIntake(
                repo_path=repo,
                mode="cold_repo",
                limits=_limits(),
            )
        )

    assert "normalizes" in str(excinfo.value)
    assert "cold-review coverage" in str(excinfo.value)


@pytest.mark.skipif(
    os.name == "nt",
    reason="Windows cannot represent non-UTF-8 file names",
)
def test_invalid_utf8_filename_is_profiled_without_crashing(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    raw_name = b"src/caf\xe9.py"
    (repo / "src").mkdir()
    path = os.path.join(os.fsencode(repo), raw_name)

    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT, 0o644)
    os.write(descriptor, b"def run():\n    return 1\n")
    os.close(descriptor)
    base = _commit(repo, "base")

    descriptor = os.open(path, os.O_WRONLY | os.O_TRUNC)
    os.write(descriptor, b"def run():\n    return 2\n")
    os.close(descriptor)
    head = _commit(repo, "head")

    plan = plan_review(
        ReviewIntake(
            repo_path=repo,
            mode="diff",
            base_ref=base,
            head_ref=head,
            limits=_limits(),
        )
    )

    name = os.fsdecode(raw_name)
    planned = _slice_for(plan, name)
    assert planned.slice.manifest.changedLinesCount == 2
    assert planned.slice.diffPatch is not None
    assert "return 2" in planned.slice.diffPatch
    assert not any("patch section not found" in gap for gap in plan.coverage_gaps)


def test_intake_rejects_mode_and_ref_conflicts() -> None:
    limits = _limits()

    with pytest.raises(IntakeError):
        ReviewIntake(repo_path=".", mode="diff", limits=limits)
    with pytest.raises(IntakeError):
        ReviewIntake(
            repo_path=".",
            mode="cold_repo",
            base_ref="main",
            limits=limits,
        )
    with pytest.raises(IntakeError):
        ReviewIntake(repo_path=".", mode="unknown", limits=limits)  # type: ignore[arg-type]
