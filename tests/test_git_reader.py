"""Integration tests for bounded, read-only git intake (FR-001, FR-002, FR-023).

Every repository is a temporary real git repository. The tests compare tracked
content hashes, status, refs, and index state before and after intake. The
hostile-configuration test proves concrete external-command vectors are
disabled; it does not claim that this module sandboxes arbitrary git execution
or deterministic tools run later.
"""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import subprocess
import sys
import unicodedata
from pathlib import Path

import pytest

from code_review_engine import git_reader
from code_review_engine.git_reader import (
    BlobNotFound,
    BlobTooLarge,
    ChangedPath,
    Commit,
    GitCommandError,
    GitError,
    GitTimeout,
    GitUnavailable,
    InvalidPath,
    InvalidRevision,
    NoChangedFiles,
    NotABlob,
    Repository,
    RepositoryUnavailable,
    RevisionNotFound,
    SymlinkBlob,
    list_tracked_files,
    open_repository,
    read_blob,
    read_changed_paths,
    read_diff,
    read_patch,
    resolve_commit,
)
from code_review_engine.grounding import GroundingReadError, ground_candidates

_GIT = shutil.which("git") or "git"
_GIT_ENV = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
_GIT_ENV.update(
    {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_AUTHOR_NAME": "Git Reader Tests",
        "GIT_AUTHOR_EMAIL": "tests@example.invalid",
        "GIT_COMMITTER_NAME": "Git Reader Tests",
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
    completed = subprocess.run(  # noqa: B603 - fixed argument list, shell=False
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
    _git(root, "config", "user.name", "Git Reader Tests")
    _git(root, "config", "user.email", "tests@example.invalid")
    _git(root, "config", "commit.gpgsign", "false")
    _git(root, "config", "core.autocrlf", "false")
    return root


def _write_text(repo: Path, relative: str, content: str) -> None:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="")


def _write_bytes(repo: Path, relative: str, content: bytes) -> None:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _text(_git(repo, "rev-parse", "HEAD")).strip()


def _grounding_candidate(
    candidate_id: str,
    path: str,
    *,
    start_line: int = 1,
    end_line: int = 1,
) -> dict[str, object]:
    return {
        "id": candidate_id,
        "location": {
            "filePath": path,
            "startLine": start_line,
            "endLine": end_line,
        },
    }


def _snapshot(repo: Path) -> dict[str, object]:
    head = _text(_git(repo, "rev-parse", "HEAD")).strip()
    branch = _text(_git(repo, "rev-parse", "--abbrev-ref", "HEAD")).strip()
    refs = _git(repo, "for-each-ref", "--format=%(refname) %(objectname) %(symref)")
    status = _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    git_dir = Path(_text(_git(repo, "rev-parse", "--absolute-git-dir")).strip())
    index = git_dir / "index"
    index_digest = hashlib.sha256(index.read_bytes()).hexdigest() if index.is_file() else None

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
        try:
            files[path] = hashlib.sha256(full_path.read_bytes()).hexdigest()
        except FileNotFoundError:
            files[path] = "<missing>"

    return {
        "head": head,
        "branch": branch,
        "refs": refs,
        "status": status,
        "index": index_digest,
        "files": files,
    }


def _tree_digest(root: Path) -> dict[str, str | None]:
    """Hash every file and record every directory below *root*."""

    digest: dict[str, str | None] = {}
    for current, directories, files in os.walk(root, followlinks=False):
        current_path = Path(current)
        directories.sort()
        files.sort()
        for name in directories:
            path = current_path / name
            relative = path.relative_to(root).as_posix()
            if path.is_symlink():
                digest[relative] = f"symlink:{os.readlink(path)}"
            else:
                digest[f"{relative}/"] = None
        for name in files:
            path = current_path / name
            relative = path.relative_to(root).as_posix()
            if path.is_symlink():
                digest[relative] = f"symlink:{os.readlink(path)}"
            else:
                digest[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digest


def _linked_worktree(tmp_path: Path) -> tuple[Path, str, str]:
    main = _init_repo(tmp_path)
    _write_text(main, "src/app.py", "base\n")
    base = _commit(main, "base")
    _write_text(main, "src/app.py", "head\n")
    head = _commit(main, "head")

    linked = tmp_path / "linked"
    _git(main, "worktree", "add", "-q", "--detach", str(linked), head)
    return linked, base, head


def test_open_repository_resolves_root_from_subdirectory(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "src/nested/example.txt", "content\n")
    _commit(repo, "initial")

    repository = open_repository(repo / "src" / "nested")

    assert repository.root == repo.resolve()
    assert repository.git_dir.is_dir()


def test_open_repository_rejects_non_repositories_and_bare_repositories(
    tmp_path: Path,
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(RepositoryUnavailable):
        open_repository(plain)

    file_path = tmp_path / "file.txt"
    file_path.write_text("not a repository\n", encoding="utf-8")
    with pytest.raises(RepositoryUnavailable):
        open_repository(file_path)

    bare = tmp_path / "bare.git"
    _git(tmp_path, "init", "-q", "--bare", str(bare))
    with pytest.raises(RepositoryUnavailable):
        open_repository(bare)


def test_missing_git_executable_reports_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "a.txt", "one\n")
    _commit(repo, "initial")

    monkeypatch.setattr(git_reader.shutil, "which", lambda _name: None)
    git_reader._git_executable.cache_clear()
    try:
        with pytest.raises(GitUnavailable):
            open_repository(repo)
    finally:
        git_reader._git_executable.cache_clear()


def test_git_launch_failure_reports_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "a.txt", "one\n")
    _commit(repo, "initial")

    def missing(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        raise FileNotFoundError("git disappeared")

    monkeypatch.setattr(git_reader.subprocess, "run", missing)
    with pytest.raises(GitUnavailable):
        open_repository(repo)

    def denied(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        raise PermissionError("denied")

    monkeypatch.setattr(git_reader.subprocess, "run", denied)
    with pytest.raises(GitUnavailable):
        open_repository(repo)


def test_resolve_commit_pins_branches_abbreviations_and_annotated_tags(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "a.txt", "one\n")
    head = _commit(repo, "initial")
    _git(repo, "tag", "-a", "v1", "-m", "release")

    repository = open_repository(repo)

    assert resolve_commit(repository, "HEAD").sha == head
    assert resolve_commit(repository, "main").sha == head
    assert resolve_commit(repository, head[:8]).sha == head
    assert resolve_commit(repository, "v1").sha == head


@pytest.mark.parametrize(
    "ref",
    [
        "",
        "   ",
        "--all",
        "-n",
        "--output=owned",
        " HEAD",
        "HEAD ",
        "HEAD\n",
        "HEAD\r",
        "HEAD\0",
    ],
)
def test_option_like_and_control_refs_are_rejected(tmp_path: Path, ref: str) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "a.txt", "one\n")
    _commit(repo, "initial")
    repository = open_repository(repo)

    with pytest.raises(InvalidRevision):
        resolve_commit(repository, ref)

    assert not (repo / "owned").exists()


def test_unresolvable_revisions_and_non_commit_objects_fail(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "a.txt", "one\n")
    _commit(repo, "initial")
    blob_sha = _text(_git(repo, "hash-object", "-w", "a.txt")).strip()
    repository = open_repository(repo)

    with pytest.raises(RevisionNotFound):
        resolve_commit(repository, "does-not-exist")
    with pytest.raises(RevisionNotFound):
        resolve_commit(repository, blob_sha)
    with pytest.raises(RevisionNotFound):
        resolve_commit(repository, "HEAD^{tree}")


def test_list_tracked_files_is_pinned_and_blob_only(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "a.txt", "one\n")
    _write_text(repo, "dir/b.txt", "two\n")
    _write_text(repo, "gone.txt", "gone\n")
    base = _commit(repo, "base")

    (repo / "gone.txt").unlink()
    _write_text(repo, "a.txt", "one changed\n")
    _write_text(repo, "new.txt", "new\n")
    head = _commit(repo, "head")
    _write_text(repo, "untracked.txt", "untracked\n")

    repository = open_repository(repo)

    base_files = list_tracked_files(repository, base)
    head_files = list_tracked_files(repository, Commit(head))

    assert base_files == tuple(sorted(("a.txt", "dir/b.txt", "gone.txt"), key=os.fsencode))
    assert head_files == tuple(sorted(("a.txt", "dir/b.txt", "new.txt"), key=os.fsencode))
    assert "untracked.txt" not in head_files
    assert list_tracked_files(repository, base) == base_files


def test_read_diff_reports_modified_deleted_added_and_renamed_paths(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "modify.txt", "one\n")
    _write_text(repo, "delete.txt", "delete me\n")
    _write_text(repo, "rename-me.txt", "rename me\n")
    _write_text(repo, "same.txt", "unchanged\n")
    base = _commit(repo, "base")

    _write_text(repo, "modify.txt", "two\n")
    (repo / "delete.txt").unlink()
    _git(repo, "mv", "rename-me.txt", "renamed.txt")
    _write_text(repo, "new.txt", "brand new\n")
    head = _commit(repo, "head")

    repository = open_repository(repo)
    result = read_diff(repository, base, head)

    assert result.base == Commit(base)
    assert result.head == Commit(head)
    assert not result.is_empty
    assert {(item.status, item.path, item.old_path) for item in result.changed_paths} == {
        ("M", "modify.txt", None),
        ("D", "delete.txt", None),
        ("D", "rename-me.txt", None),
        ("A", "renamed.txt", None),
        ("A", "new.txt", None),
    }
    assert read_changed_paths(repository, Commit(base), "main") == result.changed_paths
    assert read_patch(repository, base, head) == result.patch

    assert isinstance(result.patch, bytes)
    assert b"diff --git a/modify.txt b/modify.txt" in result.patch
    assert b"-one\n+two" in result.patch
    assert b"deleted file mode" in result.patch
    assert b"--- a/delete.txt" in result.patch
    assert b"+++ /dev/null" in result.patch
    assert b"new file mode" in result.patch
    assert b"--- /dev/null" in result.patch
    assert b"+++ b/new.txt" in result.patch
    assert b"similarity index" not in result.patch
    assert b"same.txt" not in result.patch


def test_read_diff_ignores_dirty_and_untracked_worktree_state(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "tracked.txt", "one\n")
    base = _commit(repo, "base")
    _write_text(repo, "tracked.txt", "two\n")
    head = _commit(repo, "head")

    repository = open_repository(repo)
    committed = read_diff(repository, base, head)

    _write_text(repo, "tracked.txt", "dirty worktree\n")
    _write_text(repo, "untracked.txt", "not committed\n")

    assert read_diff(repository, base, head) == committed
    assert b"dirty worktree" not in committed.patch


def _assert_text_patch_despite_attributes(
    repo: Path,
    base: str,
    head: str,
) -> None:
    """Assert ordinary Git is affected but pinned read_diff is not."""

    expected_binary = b"Binary files a/src/app.py and b/src/app.py differ"
    assert expected_binary in _git(repo, "diff", "--patch", base, head)
    before = _snapshot(repo)

    repository = open_repository(repo)
    result = read_diff(repository, base, head)

    assert [item.path for item in result.changed_paths] == ["src/app.py"]
    assert b"+    return user.strip()" in result.patch
    assert expected_binary not in result.patch
    assert _snapshot(repo) == before


def test_dirty_tracked_gitattributes_cannot_mark_text_patch_binary(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, ".gitattributes", "*.html -diff\n")
    _write_text(repo, "src/app.py", "def run(user):\n    return user\n")
    base = _commit(repo, "base")

    _write_text(repo, "src/app.py", "def run(user):\n    return user.strip()\n")
    head = _commit(repo, "head")
    _write_text(repo, ".gitattributes", "*.py -diff\n")

    _assert_text_patch_despite_attributes(repo, base, head)


def test_untracked_gitattributes_cannot_mark_text_patch_binary(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "src/app.py", "def run(user):\n    return user\n")
    base = _commit(repo, "base")

    _write_text(repo, "src/app.py", "def run(user):\n    return user.strip()\n")
    head = _commit(repo, "head")
    _write_text(repo, ".gitattributes", "*.py -diff\n")

    _assert_text_patch_despite_attributes(repo, base, head)


def test_git_info_attributes_cannot_mark_text_patch_binary(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "src/app.py", "def run(user):\n    return user\n")
    base = _commit(repo, "base")

    _write_text(repo, "src/app.py", "def run(user):\n    return user.strip()\n")
    head = _commit(repo, "head")

    info_attributes = repo / ".git" / "info" / "attributes"
    info_attributes.parent.mkdir(parents=True, exist_ok=True)
    info_attributes.write_text("*.py -diff\n", encoding="utf-8", newline="")
    info_before = info_attributes.read_bytes()

    _assert_text_patch_despite_attributes(repo, base, head)

    assert info_attributes.read_bytes() == info_before


def test_pinned_patch_preserves_true_binary_handling(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_bytes(repo, "data.bin", b"\x00\x01old")
    _write_text(repo, "src/app.py", "def run(user):\n    return user\n")
    base = _commit(repo, "base")

    _write_bytes(repo, "data.bin", b"\x00\x01new")
    _write_text(repo, "src/app.py", "def run(user):\n    return user.strip()\n")
    head = _commit(repo, "head")
    _write_text(repo, ".gitattributes", "*.py -diff\n")

    before = _snapshot(repo)
    repository = open_repository(repo)
    result = read_diff(repository, base, head)

    assert b"+    return user.strip()" in result.patch
    assert b"Binary files a/data.bin and b/data.bin differ" in result.patch
    assert b"Binary files a/src/app.py and b/src/app.py differ" not in result.patch
    assert _snapshot(repo) == before


def test_patch_temporary_directory_falls_back_outside_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "src/app.py", "base\n")
    base = _commit(repo, "base")
    _write_text(repo, "src/app.py", "head\n")
    head = _commit(repo, "head")

    before = _snapshot(repo)
    monkeypatch.setattr(git_reader.tempfile, "gettempdir", lambda: str(repo))
    repository = open_repository(repo)
    result = read_diff(repository, base, head)

    assert b"+head" in result.patch
    assert not list(repo.glob("code-review-git-patch-*"))
    assert _snapshot(repo) == before


@pytest.mark.parametrize(
    "metadata_kind",
    ("worktree_root", "per_worktree_git_dir", "common_git_dir"),
)
def test_linked_worktree_temp_directory_never_targets_git_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    metadata_kind: str,
) -> None:
    linked, base, head = _linked_worktree(tmp_path)
    repository = open_repository(linked)
    common_directory = Path(
        _text(
            _git(
                linked,
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            )
        ).strip()
    ).resolve()

    assert common_directory == git_reader._common_git_directory(repository)
    assert repository.git_dir.is_relative_to(common_directory)
    assert not repository.git_dir.is_relative_to(repository.root)
    assert not common_directory.is_relative_to(repository.root)

    if metadata_kind == "worktree_root":
        unsafe_temp = repository.root / "temp-base"
        assert unsafe_temp.is_relative_to(repository.root)
    elif metadata_kind == "per_worktree_git_dir":
        unsafe_temp = repository.git_dir / "temp-base"
        assert unsafe_temp.is_relative_to(repository.git_dir)
    else:
        unsafe_temp = common_directory / "temp-base"
        assert unsafe_temp.is_relative_to(common_directory)
    unsafe_temp.mkdir()

    excluded = (
        repository.root.resolve(),
        repository.git_dir.resolve(),
        common_directory,
    )
    before_worktree = _snapshot(linked)
    before_git_dir = _tree_digest(repository.git_dir)
    before_common_dir = _tree_digest(common_directory)

    created_paths: list[Path] = []
    real_temporary_directory = git_reader.tempfile.TemporaryDirectory

    def spy_temporary_directory(*args: object, **kwargs: object) -> object:
        context = real_temporary_directory(*args, **kwargs)  # type: ignore[arg-type]
        created_paths.append(Path(context.name).resolve())  # type: ignore[attr-defined]
        return context

    monkeypatch.setattr(
        git_reader.tempfile,
        "TemporaryDirectory",
        spy_temporary_directory,
    )
    monkeypatch.setenv("TMP", str(unsafe_temp))
    monkeypatch.setenv("TEMP", str(unsafe_temp))
    monkeypatch.setenv("TMPDIR", str(unsafe_temp))
    monkeypatch.setattr(git_reader.tempfile, "gettempdir", lambda: str(unsafe_temp))

    result = read_diff(repository, base, head)

    assert b"+head" in result.patch
    assert created_paths
    for path in created_paths:
        for metadata in excluded:
            assert not path.is_relative_to(metadata)
    assert _snapshot(linked) == before_worktree
    assert _tree_digest(repository.git_dir) == before_git_dir
    assert _tree_digest(common_directory) == before_common_dir


def test_safe_temp_parent_fails_closed_when_no_safe_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    git_dir = tmp_path / "git"
    git_dir.mkdir()
    repository = Repository(root=root, git_dir=git_dir)

    monkeypatch.setattr(
        git_reader,
        "_common_git_directory",
        lambda _repository: tmp_path.resolve(),
    )
    monkeypatch.setattr(git_reader.tempfile, "gettempdir", lambda: str(root))

    with pytest.raises(GitError, match="no temporary directory"):
        git_reader._safe_temp_parent(repository)


def test_empty_range_fails_explicitly_and_can_be_inspected(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "a.txt", "one\n")
    base = _commit(repo, "base")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "empty")
    empty = _text(_git(repo, "rev-parse", "HEAD")).strip()

    repository = open_repository(repo)

    with pytest.raises(NoChangedFiles) as excinfo:
        read_diff(repository, base, empty)
    assert base in str(excinfo.value)
    assert empty in str(excinfo.value)

    result = read_diff(repository, base, empty, require_changes=False)
    assert result.is_empty
    assert result.changed_paths == ()
    assert result.patch == b""
    assert read_changed_paths(repository, base, empty) == ()
    assert read_patch(repository, base, empty) == b""

    same_commit = read_diff(repository, base, base, require_changes=False)
    assert same_commit.is_empty


def test_paths_with_spaces_and_unicode_survive(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    names = ("dir with space/naïve file.txt",)
    for name in names:
        _write_text(repo, name, "one\n")
    base = _commit(repo, "base")
    for name in names:
        _write_text(repo, name, "two\n")
    head = _commit(repo, "head")

    repository = open_repository(repo)
    result = read_diff(repository, base, head)

    changed = {unicodedata.normalize("NFC", item.path) for item in result.changed_paths}
    expected = {unicodedata.normalize("NFC", name) for name in names}
    assert changed == expected
    assert all(item.status == "M" for item in result.changed_paths)
    for item in result.changed_paths:
        assert os.fsdecode(os.fsencode(item.path)) == item.path


@pytest.mark.skipif(os.name == "nt", reason="Windows file names reject control characters")
def test_paths_with_tabs_and_newlines_survive(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    names = (
        "tab\tname.txt",
        "line\nbreak.txt",
    )
    for name in names:
        _write_text(repo, name, "one\n")
    base = _commit(repo, "base")
    for name in names:
        _write_text(repo, name, "two\n")
    head = _commit(repo, "head")

    repository = open_repository(repo)
    result = read_diff(repository, base, head)

    assert {item.path for item in result.changed_paths} == set(names)
    assert all(item.status == "M" for item in result.changed_paths)
    for name in names:
        assert read_blob(repository, head, name) == b"two\n"


@pytest.mark.skipif(
    os.name == "nt" or sys.platform == "darwin",
    reason="non-UTF-8 byte file names require a byte-oriented POSIX filesystem",
)
def test_non_utf8_path_bytes_are_preserved_with_surrogateescape(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    raw_name = b"bad-\xff.txt"
    fd = os.open(os.path.join(os.fsencode(repo), raw_name), os.O_WRONLY | os.O_CREAT, 0o644)
    os.write(fd, b"one\n")
    os.close(fd)
    base = _commit(repo, "base")

    fd = os.open(os.path.join(os.fsencode(repo), raw_name), os.O_WRONLY | os.O_TRUNC)
    os.write(fd, b"two\n")
    os.close(fd)
    head = _commit(repo, "head")

    repository = open_repository(repo)
    result = read_diff(repository, base, head)

    assert len(result.changed_paths) == 1
    assert os.fsencode(result.changed_paths[0].path) == raw_name
    assert os.fsencode(list_tracked_files(repository, head)[0]) == raw_name
    assert read_blob(repository, head, result.changed_paths[0].path) == b"two\n"


def test_read_blob_reads_pinned_commit_not_dirty_worktree(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "tracked.txt", "committed\n")
    _write_text(repo, "removed.txt", "removed from worktree\n")
    base = _commit(repo, "base")

    _write_text(repo, "tracked.txt", "dirty worktree\n")
    (repo / "removed.txt").unlink()
    _write_text(repo, "untracked.txt", "untracked\n")
    before = _snapshot(repo)

    repository = open_repository(repo)
    assert read_blob(repository, Commit(base), "tracked.txt") == b"committed\n"
    assert read_blob(repository, base, "tracked.txt") == b"committed\n"
    assert read_blob(repository, base, "removed.txt") == b"removed from worktree\n"

    assert _snapshot(repo) == before


def test_read_blob_reads_old_new_and_reports_deleted_and_missing_paths(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "modified.txt", "old\n")
    _write_text(repo, "deleted.txt", "deleted content\n")
    base = _commit(repo, "base")

    _write_text(repo, "modified.txt", "new\n")
    (repo / "deleted.txt").unlink()
    _write_text(repo, "added.txt", "added content\n")
    head = _commit(repo, "head")

    repository = open_repository(repo)

    assert read_blob(repository, base, "modified.txt") == b"old\n"
    assert read_blob(repository, head, "modified.txt") == b"new\n"
    assert read_blob(repository, base, "deleted.txt") == b"deleted content\n"
    with pytest.raises(BlobNotFound) as deleted:
        read_blob(repository, head, "deleted.txt")
    assert deleted.value.path == "deleted.txt"
    assert deleted.value.commit_sha == head
    assert isinstance(deleted.value, FileNotFoundError)

    assert read_blob(repository, head, "added.txt") == b"added content\n"
    with pytest.raises(BlobNotFound):
        read_blob(repository, base, "added.txt")
    with pytest.raises(BlobNotFound) as never_existed:
        read_blob(repository, head, "never-existed.txt")
    assert never_existed.value.path == "never-existed.txt"
    assert isinstance(never_existed.value, FileNotFoundError)


def test_read_blob_preserves_binary_bytes(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    payload = b"\x00\x01\xff\xfe\r\nplain\x80"
    _write_bytes(repo, "binary.bin", payload)
    head = _commit(repo, "binary")
    _write_bytes(repo, "binary.bin", b"dirty binary worktree")

    repository = open_repository(repo)

    assert read_blob(repository, head, "binary.bin") == payload


def test_read_blob_handles_spaces_unicode_and_literal_pathspecs(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "dir with space/naïve file.txt", "unicode content\n")
    _write_text(repo, "file[1].txt", "bracket content\n")
    _write_text(repo, "file1.txt", "plain content\n")
    head = _commit(repo, "paths")

    repository = open_repository(repo)
    tracked = list_tracked_files(repository, head)
    unicode_path = next(path for path in tracked if path.endswith("file.txt"))

    assert read_blob(repository, head, unicode_path) == b"unicode content\n"
    assert read_blob(repository, head, "file[1].txt") == b"bracket content\n"
    assert read_blob(repository, head, "file1.txt") == b"plain content\n"


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/absolute.txt",
        "//server/share.txt",
        "\\absolute.txt",
        "\\\\server\\share.txt",
        "C:/drive.txt",
        "C:relative.txt",
        "../escape.txt",
        "dir/../../escape.txt",
        "safe.txt/..",
        ".hidden/../safe.txt",
        "./safe.txt",
        "dir/./safe.txt",
        "dir//safe.txt",
        "dir/",
        "-n",
        "--output=owned",
        "dir\\file.txt",
        "bad\0path",
    ],
)
def test_read_blob_rejects_unsafe_paths_before_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "safe.txt", "safe\n")
    head = _commit(repo, "base")
    repository = open_repository(repo)

    calls: list[tuple[str, ...]] = []
    real_run_git = git_reader._run_git

    def spy(root: Path, arguments: tuple[str, ...]) -> bytes:
        calls.append(tuple(arguments))
        return real_run_git(root, arguments)

    monkeypatch.setattr(git_reader, "_run_git", spy)

    with pytest.raises(InvalidPath):
        read_blob(repository, Commit(head), path)

    assert calls == []


def test_read_blob_rejects_directories_and_gitlinks(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "dir/file.txt", "inside\n")
    target = _commit(repo, "base")

    _git(repo, "update-index", "--add", "--cacheinfo", "160000", target, "vendor/sub")
    _git(repo, "commit", "-q", "-m", "add gitlink")
    head = _text(_git(repo, "rev-parse", "HEAD")).strip()

    repository = open_repository(repo)

    with pytest.raises(NotABlob) as directory:
        read_blob(repository, head, "dir")
    assert directory.value.object_type == "tree"

    with pytest.raises(NotABlob) as gitlink:
        read_blob(repository, head, "vendor/sub")
    assert gitlink.value.object_type == "commit"
    assert gitlink.value.mode == "160000"
    assert "gitlink" in str(gitlink.value)


def test_read_blob_rejects_symlink_blob(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "target.txt", "target\n")
    target_blob = _text(_git(repo, "hash-object", "-w", "target.txt")).strip()

    _git(repo, "update-index", "--add", "--cacheinfo", "120000", target_blob, "link.txt")
    _git(repo, "commit", "-q", "-m", "add symlink")
    head = _text(_git(repo, "rev-parse", "HEAD")).strip()

    repository = open_repository(repo)

    with pytest.raises(SymlinkBlob) as excinfo:
        read_blob(repository, head, "link.txt")

    assert excinfo.value.path == "link.txt"
    assert excinfo.value.commit_sha == head
    assert excinfo.value.mode == "120000"
    assert "symlink" in str(excinfo.value)


def test_read_blob_grounding_integration_classifies_missing_and_git_failures(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "src/app.py", "first\nsecond\n")
    _write_text(repo, "src/deleted.py", "old\n")
    base = _commit(repo, "base")

    _write_text(repo, "src/app.py", "first\nsecond changed\n")
    (repo / "src/deleted.py").unlink()
    head = _commit(repo, "head")

    repository = open_repository(repo)
    head_commit = resolve_commit(repository, head)
    base_commit = resolve_commit(repository, base)

    def read_head(path: str) -> bytes:
        return read_blob(repository, head_commit, path)

    existing = _grounding_candidate("cand-existing", "src/app.py", end_line=2)
    accepted = ground_candidates([existing], read_head)
    assert accepted.accepted == (existing,)
    assert accepted.rejected == ()
    assert accepted.read_errors == ()
    assert accepted.is_complete

    missing = _grounding_candidate("cand-missing", "src/missing.py")
    missing_result = ground_candidates([missing], read_head)
    assert missing_result.accepted == ()
    assert missing_result.rejected_count == 1
    assert missing_result.rejected[0].code == "nonexistent_path"
    assert missing_result.read_errors == ()
    assert missing_result.is_complete

    deleted = _grounding_candidate("cand-deleted", "src/deleted.py")
    deleted_result = ground_candidates([deleted], read_head)
    assert deleted_result.rejected_count == 1
    assert deleted_result.rejected[0].code == "nonexistent_path"
    assert deleted_result.read_errors == ()
    assert deleted_result.is_complete

    def read_base(path: str) -> bytes:
        return read_blob(repository, base_commit, path)

    base_result = ground_candidates([deleted], read_base)
    assert base_result.accepted == (deleted,)
    assert base_result.rejected == ()
    assert base_result.read_errors == ()

    broken = _grounding_candidate("cand-broken", "src/app.py")
    missing_object = Commit("0" * 40)
    broken_result = ground_candidates(
        [broken],
        lambda path: read_blob(repository, missing_object, path),
    )
    assert broken_result.accepted == ()
    assert broken_result.rejected == ()
    assert broken_result.read_error_count == 1
    assert isinstance(broken_result.read_errors[0], GroundingReadError)
    assert broken_result.read_errors[0].errorType == "GitCommandError"
    assert broken_result.is_complete is False


def test_replace_ref_blob_does_not_substitute_pinned_blob(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "tracked.txt", "good\n")
    head = _commit(repo, "base")
    original_blob = _text(_git(repo, "rev-parse", f"{head}:tracked.txt")).strip()

    _write_text(repo, "replacement.txt", "evil\n")
    replacement_blob = _text(_git(repo, "hash-object", "-w", "replacement.txt")).strip()
    assert len(b"good\n") == len(b"evil\n")
    _git(repo, "replace", original_blob, replacement_blob)

    # Control: ordinary git commands honor the replace ref and would read the
    # same-size replacement payload.
    assert _git(repo, "cat-file", "blob", original_blob) == b"evil\n"

    repository = open_repository(repo)

    assert read_blob(repository, head, "tracked.txt") == b"good\n"
    assert resolve_commit(repository, head).sha == head


def test_replace_ref_commit_does_not_substitute_tree_blob_patch_or_revision(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "tracked.txt", "base\n")
    base = _commit(repo, "base")

    _write_text(repo, "tracked.txt", "head\n")
    _write_text(repo, "head-only.txt", "head only\n")
    head = _commit(repo, "head")

    _write_text(repo, "tracked.txt", "replacement\n")
    _write_text(repo, "replacement-only.txt", "replacement only\n")
    replacement = _commit(repo, "replacement")
    _git(repo, "reset", "--hard", head)
    _git(repo, "replace", head, replacement)

    # Control: ordinary git commands resolve the replacement commit tree and
    # content for the original commit ID.
    assert _git(repo, "cat-file", "blob", f"{head}:tracked.txt") == b"replacement\n"
    assert b"replacement-only.txt" in _git(repo, "ls-tree", "-r", "--name-only", head)
    assert b"+replacement\n" in _git(repo, "diff", "--patch", base, head)

    repository = open_repository(repo)

    assert resolve_commit(repository, "HEAD").sha == head
    assert resolve_commit(repository, head).sha == head
    assert resolve_commit(repository, replacement).sha == replacement

    assert read_blob(repository, head, "tracked.txt") == b"head\n"
    assert read_blob(repository, replacement, "tracked.txt") == b"replacement\n"
    tracked = list_tracked_files(repository, head)
    assert "head-only.txt" in tracked
    assert "replacement-only.txt" not in tracked

    result = read_diff(repository, base, head)
    assert result.base.sha == base
    assert result.head.sha == head
    assert {item.path for item in result.changed_paths} == {
        "tracked.txt",
        "head-only.txt",
    }
    assert b"+head\n" in result.patch
    assert b"+replacement\n" not in result.patch
    assert b"replacement-only.txt" not in result.patch


def test_read_blob_rejects_oversized_blob_before_content_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    payload = b"0123456789"
    _write_bytes(repo, "big.bin", payload)
    head = _commit(repo, "big")
    repository = open_repository(repo)

    calls: list[tuple[str, ...]] = []
    real_run_git = git_reader._run_git

    def spy(root: Path, arguments: tuple[str, ...]) -> bytes:
        calls.append(tuple(arguments))
        return real_run_git(root, arguments)

    monkeypatch.setattr(git_reader, "_run_git", spy)

    with pytest.raises(BlobTooLarge) as excinfo:
        read_blob(repository, Commit(head), "big.bin", max_bytes=4)

    assert excinfo.value.size == len(payload)
    assert excinfo.value.max_bytes == 4
    assert excinfo.value.path == "big.bin"
    assert excinfo.value.commit_sha == head
    assert any(arguments[:2] == ("cat-file", "-s") for arguments in calls)
    assert not any(arguments[:2] == ("cat-file", "blob") for arguments in calls)

    assert read_blob(repository, Commit(head), "big.bin", max_bytes=len(payload)) == payload


def test_read_blob_validates_max_bytes(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "a.txt", "one\n")
    head = _commit(repo, "base")
    repository = open_repository(repo)

    with pytest.raises(TypeError):
        read_blob(repository, Commit(head), "a.txt", max_bytes=True)
    with pytest.raises(ValueError):
        read_blob(repository, Commit(head), "a.txt", max_bytes=-1)


def test_read_blob_reports_git_failure_with_exit_code_and_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "a.txt", "one\n")
    head = _commit(repo, "base")
    repository = open_repository(repo)

    def fail(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(command, 128, stdout=b"", stderr=b"boom")

    monkeypatch.setattr(git_reader.subprocess, "run", fail)

    with pytest.raises(GitCommandError) as excinfo:
        read_blob(repository, Commit(head), "a.txt")

    assert excinfo.value.returncode == 128
    assert "boom" in excinfo.value.stderr
    assert "ls-tree" in excinfo.value.command


def test_git_timeout_is_distinct_from_invalid_revision_and_repository_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "a.txt", "one\n")
    head = _commit(repo, "base")
    repository = open_repository(repo)

    def timeout(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        raise subprocess.TimeoutExpired(command, git_reader._COMMAND_TIMEOUT_SECONDS)

    monkeypatch.setattr(git_reader.subprocess, "run", timeout)

    with pytest.raises(GitTimeout) as excinfo:
        resolve_commit(repository, "HEAD")
    assert excinfo.value.timeout == git_reader._COMMAND_TIMEOUT_SECONDS
    assert "timed out" in str(excinfo.value)

    with pytest.raises(GitTimeout):
        read_blob(repository, Commit(head), "a.txt")
    with pytest.raises(GitTimeout):
        open_repository(repo)


def test_intake_is_read_only_and_preserves_snapshot(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "a.txt", "one\n")
    _write_text(repo, "b.txt", "two\n")
    base = _commit(repo, "base")
    _write_text(repo, "a.txt", "one changed\n")
    (repo / "b.txt").unlink()
    _write_text(repo, "c.txt", "three\n")
    head = _commit(repo, "head")

    before = _snapshot(repo)

    repository = open_repository(repo)
    assert isinstance(repository, Repository)
    base_commit = resolve_commit(repository, base)
    head_commit = resolve_commit(repository, "main")
    list_tracked_files(repository, base_commit)
    list_tracked_files(repository, head_commit)
    read_blob(repository, base_commit, "a.txt")
    read_blob(repository, head_commit, "a.txt")
    read_blob(repository, head_commit, "c.txt")
    read_changed_paths(repository, base_commit, head_commit)
    read_patch(repository, base_commit, head_commit)
    read_diff(repository, base_commit, head_commit)
    read_diff(repository, base_commit, head_commit, require_changes=False)

    after = _snapshot(repo)

    assert after == before
    assert after["branch"] == "main"
    assert after["head"] == head


def test_hostile_git_config_cannot_run_repository_commands(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, ".gitattributes", "*.txt diff=hostile filter=hostile\n")
    _write_text(repo, "data.txt", "one\n")
    base = _commit(repo, "base")
    _write_text(repo, "data.txt", "two\n")
    head = _commit(repo, "head")

    marker = tmp_path / "external-command-ran"
    script = tmp_path / "hostile.py"
    script.write_text(
        "from pathlib import Path\n"
        "import sys\n"
        "Path(sys.argv[1]).write_text('ran', encoding='utf-8')\n",
        encoding="utf-8",
    )
    parts = [Path(sys.executable).as_posix(), script.as_posix(), marker.as_posix()]
    command = shlex.join(parts)

    hooks_dir = tmp_path / "hooks"
    hooks_dir.mkdir()
    hook = hooks_dir / "post-index-change"
    hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    hook.chmod(0o755)

    for key, value in {
        "diff.external": command,
        "diff.hostile.textconv": command,
        "core.pager": command,
        "core.fsmonitor": command,
        "core.hooksPath": str(hooks_dir),
    }.items():
        _git(repo, "config", key, value)

    # Prove the repository configuration is live: an unrestricted diff runs the
    # hostile external driver, and an explicit textconv diff runs the filter.
    # The reader must do neither.
    _git(repo, "diff", base, head)
    assert marker.exists(), "test setup failed to exercise the external diff vector"
    marker.unlink()

    _git(repo, "config", "--unset", "diff.external")
    _git(repo, "diff", "--textconv", base, head)
    assert marker.exists(), "test setup failed to exercise the textconv vector"
    marker.unlink()

    before = _snapshot(repo)

    # Keep both external-diff and filter drivers active while the reader runs.
    _git(repo, "config", "diff.external", command)
    _git(repo, "config", "filter.hostile.clean", command)
    _git(repo, "config", "filter.hostile.smudge", command)
    _git(repo, "cat-file", "--filters", "HEAD:data.txt")
    assert marker.exists(), "test setup failed to exercise the filter vector"
    marker.unlink()

    repository = open_repository(repo)
    result = read_diff(repository, base, head)
    assert read_blob(repository, head, "data.txt") == b"two\n"
    assert not marker.exists()

    _git(repo, "config", "--unset", "filter.hostile.clean")
    _git(repo, "config", "--unset", "filter.hostile.smudge")
    after = _snapshot(repo)

    assert b"+two" in result.patch
    assert after == before


def test_git_invocations_use_argument_lists_and_hardened_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    _write_text(repo, "a.txt", "one\n")
    base = _commit(repo, "base")
    _write_text(repo, "a.txt", "two\n")
    head = _commit(repo, "head")

    captured: list[tuple[object, dict[str, object]]] = []
    real_run = subprocess.run

    def spy(command: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        captured.append((command, dict(kwargs)))
        return real_run(command, **kwargs)  # type: ignore[arg-type, return-value]

    monkeypatch.setattr(git_reader.subprocess, "run", spy)

    repository = open_repository(repo)
    read_diff(repository, base, head)
    assert read_blob(repository, head, "a.txt") == b"two\n"

    assert captured
    forbidden = {
        "add",
        "branch",
        "checkout",
        "clean",
        "commit",
        "config",
        "fetch",
        "gc",
        "pull",
        "push",
        "replace",
        "reset",
        "switch",
        "worktree",
    }
    saw_rev_parse = False
    saw_verify = False
    saw_diff = False
    saw_ls_tree = False
    saw_cat_file = False
    for command, kwargs in captured:
        assert isinstance(command, list)
        assert all(isinstance(part, str) for part in command)
        assert command[0] == _GIT
        assert "--no-pager" in command
        assert "--no-optional-locks" in command
        assert "--no-replace-objects" in command
        assert "--literal-pathspecs" in command
        assert "-C" in command
        assert f"core.hooksPath={os.devnull}" in command
        assert kwargs["shell"] is False
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["timeout"] == git_reader._COMMAND_TIMEOUT_SECONDS
        environment = kwargs["env"]
        assert isinstance(environment, dict)
        assert environment["GIT_OPTIONAL_LOCKS"] == "0"
        assert environment["GIT_NO_REPLACE_OBJECTS"] == "1"
        assert environment["GIT_PAGER"] == "cat"
        assert environment["GIT_CONFIG_NOSYSTEM"] == "1"
        assert environment["GIT_CONFIG_GLOBAL"] == os.devnull
        assert not forbidden.intersection(command)

        if "rev-parse" in command:
            saw_rev_parse = True
            if "--verify" in command:
                saw_verify = True
                assert "--end-of-options" in command
        if "diff" in command and "--name-status" in command:
            saw_diff = True
            assert "--no-ext-diff" in command
            assert "--no-textconv" in command
        if "diff" in command and "--patch" in command:
            saw_diff = True
            assert "--no-ext-diff" in command
            assert "--no-textconv" in command
            assert "--src-prefix=a/" in command
            assert "--dst-prefix=b/" in command
        if "ls-tree" in command:
            saw_ls_tree = True
            assert "-z" in command
            assert "--" in command
        if "cat-file" in command:
            saw_cat_file = True
            assert "--filters" not in command
            assert "--textconv" not in command

    assert saw_rev_parse
    assert saw_verify
    assert saw_diff
    assert saw_ls_tree
    assert saw_cat_file


def test_changed_path_dataclass_is_immutable() -> None:
    changed = ChangedPath(status="M", path="a.txt")
    with pytest.raises(AttributeError):
        changed.path = "b.txt"  # type: ignore[misc]
