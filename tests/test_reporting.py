"""Focused contract tests for report rendering and atomic artifact publication."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest

from code_review_engine.reporting import (
    REPORT_FILENAME,
    SUMMARY_FILENAME,
    ArtifactPublishError,
    CoverageGap,
    OutputDirectoryError,
    ReportValidationError,
    render_json,
    render_summary,
    write_report_artifacts,
)
from code_review_engine.schemas import (
    CodeLocation,
    FinalFinding,
    FindingSeverity,
    ReviewMode,
    ReviewReport,
)

BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40


def _finding(
    finding_id: str,
    severity: FindingSeverity,
    *,
    title: str = "Unchecked return value",
    file_path: str = "src/app.py",
    start_line: int = 10,
    end_line: int = 12,
    arbitration_note: str | None = None,
) -> FinalFinding:
    return FinalFinding(
        id=finding_id,
        dimension="business_logic",
        severity=severity,
        title=title,
        location=CodeLocation(
            filePath=file_path,
            startLine=start_line,
            endLine=end_line,
        ),
        failureScenario="A caller passes an unchecked result into the next step.",
        evidence="The branch at src/app.py:10 returns a value without checking `err`.",
        suggestedFix="Handle the error before using the result.",
        verificationCheck="pytest tests/test_app.py::test_error_is_handled",
        arbitrationNote=arbitration_note,
    )


def _report(
    *,
    mode: ReviewMode = "diff",
    ship_blockers: Iterable[FinalFinding] = (),
    follow_ups: Iterable[FinalFinding] = (),
) -> ReviewReport:
    blockers = list(ship_blockers)
    followups = list(follow_ups)
    return ReviewReport(
        runId="cr-20261210T101500Z-1a2b3c4d",
        mode=mode,
        criticalityTier="standard",
        baseCommitSha=BASE_SHA if mode == "diff" else None,
        headCommitSha=HEAD_SHA,
        verdict="request_changes" if blockers else "approve",
        summary="One blocker was confirmed by the adversarial verifier.",
        shipBlockers=blockers,
        followUps=followups,
        deterministicFindingsCount=3,
        disprovenCandidatesCount=2,
        activatedLenses=["correctness_domain", "verification_maintainability"],
    )


def _snapshot(root: Path) -> dict[str, Any]:
    snapshot: dict[str, Any] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_file():
            snapshot[relative] = ("file", path.read_bytes())
        elif path.is_dir():
            snapshot[relative] = ("dir", None)
    return snapshot


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "reviewed-repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("print('repo content')\n", encoding="utf-8")
    (repo / "README.md").write_text("# Fixture\n", encoding="utf-8")
    return repo


def _run_git(*args: str) -> subprocess.CompletedProcess[str]:
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is not available")
    env = os.environ.copy()
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    return subprocess.run(
        [git, *args],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )


def _linked_worktree(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Create an isolated real linked worktree and return worktree/git/common paths."""

    repo = tmp_path / "main-repo"
    repo.mkdir()
    _run_git("-C", str(repo), "init")
    (repo / "app.py").write_text("value = 1\n", encoding="utf-8")
    _run_git("-C", str(repo), "add", "app.py")
    _run_git(
        "-C",
        str(repo),
        "-c",
        "user.name=Reporting Test",
        "-c",
        "user.email=reporting@example.invalid",
        "commit",
        "-m",
        "initial",
    )

    worktree = tmp_path / "linked-worktree"
    _run_git("-C", str(repo), "worktree", "add", "--detach", str(worktree), "HEAD")
    marker = (worktree / ".git").read_text(encoding="utf-8").strip()
    prefix, separator, raw_path = marker.partition(":")
    assert separator and prefix == "gitdir"
    git_dir = Path(raw_path.strip())
    if not git_dir.is_absolute():
        git_dir = worktree / git_dir
    return worktree, git_dir.resolve(strict=True), (repo / ".git").resolve(strict=True)


def test_render_json_matches_the_exact_contract_and_omits_absent_optionals() -> None:
    blocker = _finding("fnd-1", "ship_blocker", arbitration_note="Merged two lenses.")
    follow_up = _finding("fnd-2", "follow_up", start_line=20, end_line=21)
    report = _report(ship_blockers=[blocker], follow_ups=[follow_up])

    data = json.loads(render_json(report))

    assert list(data) == [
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
    ]
    assert data["baseCommitSha"] == BASE_SHA
    assert data["headCommitSha"] == HEAD_SHA
    assert data["verdict"] == "request_changes"
    assert data["shipBlockers"][0]["arbitrationNote"] == "Merged two lenses."
    assert "arbitrationNote" not in data["followUps"][0]
    assert data["deterministicFindingsCount"] == 3
    assert data["disprovenCandidatesCount"] == 2
    assert data["activatedLenses"] == ["correctness_domain", "verification_maintainability"]


def test_render_summary_contains_identity_verdict_counts_lenses_and_full_findings() -> None:
    blocker = _finding("fnd-1", "ship_blocker", arbitration_note="Merged two lenses.")
    follow_up = _finding("fnd-2", "follow_up", start_line=20, end_line=21)
    report = _report(ship_blockers=[blocker], follow_ups=[follow_up])

    summary = render_summary(report, [CoverageGap("tool_error", "Semgrep crashed.")])

    for expected in (
        "## Run identity",
        report.runId,
        "## Verdict",
        "`request_changes`",
        "Ship blockers:** 1",
        "## Counts",
        "Follow-ups:** 1",
        "Deterministic findings:** 3",
        "Disproven candidates:** 2",
        "## Activated lenses",
        "correctness_domain",
        "verification_maintainability",
        "## Findings",
        "Unchecked return value",
        "`ship_blocker`",
        "`src/app.py:10-12`",
        "Failure scenario:",
        "A caller passes an unchecked result into the next step.",
        "Evidence:",
        "without checking `err`",
        "Suggested fix:",
        "Handle the error before using the result.",
        "Verification check:",
        "pytest tests/test_app.py::test_error_is_handled",
        "Arbitration note:",
        "Merged two lenses.",
        "`src/app.py:20-21`",
        "## Coverage gaps",
        "tool_error:",
        "Semgrep crashed.",
    ):
        assert expected in summary


def test_cold_reports_omit_base_commit_and_render_it_as_not_applicable() -> None:
    report = _report(mode="cold_repo")

    data = json.loads(render_json(report))
    summary = render_summary(report)

    assert "baseCommitSha" not in data
    assert "not applicable" in summary
    assert "`cold_repo`" in summary
    assert "No findings." in summary
    assert "None" in summary


def test_coverage_gaps_and_free_form_notes_are_markdown_only() -> None:
    report = _report()
    gaps: list[object] = [
        CoverageGap("check_unavailable", "pytest is not installed", ("slice-01",)),
        {
            "kind": "manifest_uncertainty",
            "detail": "Invariant intent could not be determined.",
            "affectedSlices": ["slice-02"],
        },
        "Reduced context: caller graph was truncated.",
    ]

    data = json.loads(render_json(report))
    summary = render_summary(report, gaps)  # type: ignore[arg-type]

    assert "coverageGaps" not in data
    assert "Coverage gaps" not in json.dumps(data)
    assert "check_unavailable:" in summary
    assert "pytest is not installed" in summary
    assert "`slice-01`" in summary
    assert "manifest_uncertainty:" in summary
    assert "Invariant intent could not be determined." in summary
    assert "`slice-02`" in summary
    assert "- Reduced context: caller graph was truncated." in summary


def test_blank_coverage_note_is_rejected() -> None:
    with pytest.raises(ValueError):
        render_summary(_report(), ["   "])
    with pytest.raises(ValueError):
        CoverageGap("check_unavailable", " ")


def test_string_affected_slices_is_rejected_but_lists_are_normalised() -> None:
    with pytest.raises(ValueError, match="not a string"):
        CoverageGap("manifest_uncertainty", "detail", "slice-01")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="not a string"):
        render_summary(
            _report(),
            [
                {
                    "kind": "manifest_uncertainty",
                    "detail": "detail",
                    "affectedSlices": "slice-01",
                }
            ],
        )

    gap = CoverageGap(
        "manifest_uncertainty",
        "detail",
        ["slice-01", "slice-02"],  # type: ignore[arg-type]
    )
    assert gap.affectedSlices == ("slice-01", "slice-02")


@pytest.mark.parametrize("path", ["src/a`b.py", "src/a``b.py"])
def test_backtick_in_location_is_rendered_exactly_not_rewritten(path: str) -> None:
    blocker = _finding("fnd-1", "ship_blocker", file_path=path)
    summary = render_summary(_report(ship_blockers=[blocker]))

    location_line = next(line for line in summary.splitlines() if "**Location:**" in line)
    longest_run = 0
    current_run = 0
    for character in path:
        if character == "`":
            current_run += 1
            longest_run = max(longest_run, current_run)
        else:
            current_run = 0
    fence = "`" * (longest_run + 1)
    assert location_line == f"- **Location:** {fence}{path}:10-12{fence}"
    assert "src/a'b.py" not in summary


def test_unencodable_surrogate_fails_before_any_artifact_is_published(tmp_path: Path) -> None:
    bad = _report().model_copy(update={"summary": "ok\ud800bad"})
    bad_finding = _finding("fnd-1", "ship_blocker").model_copy(
        update={"evidence": "bad\ud800evidence"}
    )
    with pytest.raises(ReportValidationError, match="UTF-8"):
        render_json(bad)
    with pytest.raises(ReportValidationError, match="UTF-8"):
        render_summary(bad)
    with pytest.raises(ReportValidationError, match="UTF-8"):
        render_summary(_report(ship_blockers=[bad_finding]))
    with pytest.raises(ReportValidationError, match="UTF-8"):
        render_summary(_report(), ["bad\ud800coverage"])

    repo = _repo(tmp_path)
    parent = tmp_path / "reviews"
    parent.mkdir()
    output = parent / "run"
    with pytest.raises(ReportValidationError, match="UTF-8"):
        write_report_artifacts(bad, [], output, repo)
    assert not output.exists()
    assert list(parent.iterdir()) == []


def _constructed_invalid_report() -> ReviewReport:
    blocker = _finding("fnd-1", "ship_blocker")
    return ReviewReport.model_construct(
        runId="cr-bad",
        mode="diff",
        criticalityTier="standard",
        baseCommitSha=BASE_SHA,
        headCommitSha=HEAD_SHA,
        verdict="approve",
        summary="Contradictory verdict.",
        shipBlockers=[blocker],
        followUps=[],
        deterministicFindingsCount=0,
        disprovenCandidatesCount=0,
        activatedLenses=["correctness_domain"],
    )


def test_invalid_report_is_rejected_before_any_output(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    parent = tmp_path / "reviews"
    parent.mkdir()
    output = parent / "run"

    with pytest.raises(ReportValidationError):
        render_json(_constructed_invalid_report())
    with pytest.raises(ReportValidationError):
        write_report_artifacts(_constructed_invalid_report(), [], output, repo)
    with pytest.raises(ReportValidationError):
        write_report_artifacts({"runId": "not-a-model"}, [], output, repo)  # type: ignore[arg-type]

    assert not output.exists()
    assert list(parent.iterdir()) == []


def test_publication_writes_only_two_readable_non_executable_artifacts(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    parent = tmp_path / "reviews"
    parent.mkdir()
    output = parent / "run"
    report = _report(ship_blockers=[_finding("fnd-1", "ship_blocker")])

    result = write_report_artifacts(
        report,
        [CoverageGap("guidance_absent", "No repository AGENTS.md was found.")],
        output,
        repo,
    )

    assert result.output_dir == output
    assert result.report_path == output / REPORT_FILENAME
    assert result.summary_path == output / SUMMARY_FILENAME
    assert sorted(path.name for path in output.iterdir()) == [REPORT_FILENAME, SUMMARY_FILENAME]
    assert [path.name for path in parent.iterdir()] == [output.name]

    data = json.loads((output / REPORT_FILENAME).read_text(encoding="utf-8"))
    assert data["runId"] == report.runId
    assert "No repository AGENTS.md was found." in (output / SUMMARY_FILENAME).read_text(
        encoding="utf-8"
    )

    assert b"\r\n" not in (output / REPORT_FILENAME).read_bytes()
    assert b"\r\n" not in (output / SUMMARY_FILENAME).read_bytes()
    for artifact in (result.report_path, result.summary_path):
        assert artifact.is_file()
        assert os.access(artifact, os.R_OK)
        mode = stat.S_IMODE(artifact.stat().st_mode)
        assert mode & 0o111 == 0
        if os.name != "nt":
            assert mode & 0o077 == 0


def test_existing_output_directory_is_preserved_and_never_overwritten(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    output = tmp_path / "existing"
    output.mkdir()
    sentinel = output / "keep.txt"
    sentinel.write_text("do not touch\n", encoding="utf-8")
    before = _snapshot(output)

    with pytest.raises(OutputDirectoryError):
        write_report_artifacts(_report(), [], output, repo)

    assert _snapshot(output) == before
    assert sorted(path.name for path in output.iterdir()) == ["keep.txt"]


def test_output_inside_repository_or_git_directory_is_rejected(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    before = _snapshot(repo)

    for output in (repo / "reviews", repo / ".git" / "reviews"):
        with pytest.raises(OutputDirectoryError):
            write_report_artifacts(_report(), [], output, repo)
        assert not output.exists()

    external_git = tmp_path / "separate.git"
    external_git.mkdir()
    with pytest.raises(OutputDirectoryError):
        write_report_artifacts(_report(), [], external_git / "reviews", repo, external_git)
    assert not (external_git / "reviews").exists()

    assert _snapshot(repo) == before


def test_git_file_pointer_and_common_directory_are_guarded(tmp_path: Path) -> None:
    repo = tmp_path / "worktree"
    repo.mkdir()
    (repo / "src.py").write_text("value = 1\n", encoding="utf-8")
    common = tmp_path / "main.git"
    worktree_git = common / "worktrees" / "wt"
    worktree_git.mkdir(parents=True)
    (worktree_git / "commondir").write_text("../..\n", encoding="utf-8")
    (repo / ".git").write_text(f"gitdir: {worktree_git}\n", encoding="utf-8")

    for output in (worktree_git / "reviews", common / "reviews"):
        with pytest.raises(OutputDirectoryError):
            write_report_artifacts(_report(), [], output, repo)
        assert not output.exists()


def test_explicit_linked_worktree_git_dir_guards_the_common_directory(tmp_path: Path) -> None:
    worktree, git_dir, common = _linked_worktree(tmp_path)
    unrelated_git = tmp_path / "unrelated.git"
    unrelated_git.mkdir()
    assert git_dir != common

    for explicit_index, explicit in enumerate((git_dir, common, unrelated_git)):
        for container_index, container in enumerate((git_dir, common)):
            parent = container / f"reviews-{explicit_index}-{container_index}"
            parent.mkdir()
            output = parent / "run"
            with pytest.raises(OutputDirectoryError):
                write_report_artifacts(_report(), [], output, worktree, explicit)
            assert not output.exists()


def test_git_discovery_errors_fail_closed(tmp_path: Path) -> None:
    parent = tmp_path / "reviews"
    parent.mkdir()
    output = parent / "run"

    bad_pointer_repo = tmp_path / "bad-pointer-repo"
    bad_pointer_repo.mkdir()
    (bad_pointer_repo / ".git").write_text("not-a-gitdir\n", encoding="utf-8")
    with pytest.raises(OutputDirectoryError):
        write_report_artifacts(_report(), [], output, bad_pointer_repo)
    assert not output.exists()

    broken_common = tmp_path / "broken-worktree.git"
    broken_common.mkdir()
    (broken_common / "commondir").write_text("missing-common\n", encoding="utf-8")
    with pytest.raises(OutputDirectoryError):
        write_report_artifacts(_report(), [], output, _repo(tmp_path), broken_common)
    assert not output.exists()


def test_broken_git_marker_symlink_fails_closed(tmp_path: Path) -> None:
    repo = tmp_path / "broken-marker-repo"
    repo.mkdir()
    try:
        (repo / ".git").symlink_to(tmp_path / "does-not-exist.git", target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is not permitted on this platform")
    parent = tmp_path / "reviews"
    parent.mkdir()
    output = parent / "run"

    with pytest.raises(OutputDirectoryError):
        write_report_artifacts(_report(), [], output, repo)
    assert not output.exists()


def test_traversal_components_and_symlink_escapes_are_rejected(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    parent = tmp_path / "reviews"
    parent.mkdir()

    with pytest.raises(OutputDirectoryError):
        write_report_artifacts(_report(), [], parent / ".." / "escaped", repo)
    assert not (tmp_path / "escaped").exists()

    link = tmp_path / "repo-link"
    try:
        link.symlink_to(repo, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is not permitted on this platform")
    with pytest.raises(OutputDirectoryError):
        write_report_artifacts(_report(), [], link / "reviews", repo)
    assert not (repo / "reviews").exists()


@pytest.mark.parametrize("failure_point", ["staged_json", "rename"])
def test_failed_publication_cleans_only_its_staging_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_point: str
) -> None:
    repo = _repo(tmp_path)
    parent = tmp_path / "reviews"
    parent.mkdir()
    output = parent / "run"
    unrelated = parent / ".run.tmp-unrelated"
    unrelated.mkdir()
    (unrelated / "keep.txt").write_text("not ours\n", encoding="utf-8")

    if failure_point == "staged_json":

        def fail_validation(path: Path, expected: str) -> None:
            raise ReportValidationError("injected validation failure")

        monkeypatch.setattr("code_review_engine.reporting._validate_staged_json", fail_validation)
        expected_error = ReportValidationError
    else:

        def fail_rename(source: Path, destination: Path) -> None:
            raise OSError("injected publication failure")

        monkeypatch.setattr("code_review_engine.reporting._rename_directory", fail_rename)
        expected_error = ArtifactPublishError

    with pytest.raises(expected_error):
        write_report_artifacts(_report(), [], output, repo)

    assert not output.exists()
    assert [path.name for path in parent.iterdir()] == [unrelated.name]
    assert (unrelated / "keep.txt").read_text(encoding="utf-8") == "not ours\n"


def test_publication_does_not_mutate_the_reviewed_repository(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    before = _snapshot(repo)
    parent = tmp_path / "reviews"
    parent.mkdir()

    write_report_artifacts(_report(), [], parent / "run", repo)

    assert _snapshot(repo) == before
