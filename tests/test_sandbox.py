"""Tests for the fail-closed container sandbox (FR-004, FR-023, SC-005).

Every test uses a mocked subprocess layer.  No Docker daemon, image, or
container is required, and no test claims that a real hostile write is blocked.
Socket detection uses real ``AF_UNIX`` files where the platform supports them
and a mocked socket entry otherwise; no test connects to a socket or proves
host-service isolation.  Those live probes belong in separate opt-in tests.
"""

from __future__ import annotations

import io
import socket
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pytest

from code_review_engine import sandbox
from code_review_engine.sandbox import (
    AnalysisCheck,
    ContainerSandbox,
    InvalidCheckError,
    InvalidRepositoryPathError,
    InvalidSandboxConfigError,
    SandboxLimits,
)

RUNTIME = "docker"
IMAGE = "python:3.12-slim"


# ---------------------------------------------------------------------------
# Subprocess fakes
# ---------------------------------------------------------------------------


class _FakeStream:
    def __init__(self, data: bytes) -> None:
        self._buffer = io.BytesIO(data)

    def read(self, size: int = -1) -> bytes:
        return self._buffer.read(size)

    def close(self) -> None:
        pass


class FakePopen:
    """Minimal Popen double with configurable exit, output, and timeout."""

    instances: list[FakePopen] = []
    stdout_data: bytes = b""
    stderr_data: bytes = b""
    returncode: int = 0
    times_out: bool = False

    def __init__(self, argv: tuple[str, ...], **kwargs: object) -> None:
        self.argv = argv
        self.kwargs = kwargs
        self.stdout = _FakeStream(type(self).stdout_data)
        self.stderr = _FakeStream(type(self).stderr_data)
        self._returncode = type(self).returncode
        self._timed_out = type(self).times_out
        self.killed = False
        type(self).instances.append(self)

    @classmethod
    def reset(cls) -> None:
        cls.instances = []
        cls.stdout_data = b""
        cls.stderr_data = b""
        cls.returncode = 0
        cls.times_out = False

    def wait(self, timeout: float | None = None) -> int:
        if self._timed_out and not self.killed:
            raise subprocess.TimeoutExpired(self.argv, timeout)
        return self._returncode

    def kill(self) -> None:
        self.killed = True
        self._returncode = -9


@dataclass
class FakeRun:
    """Double for ``subprocess.run`` used by image inspection and cleanup."""

    probe_returncode: int = 0
    probe_stdout: bytes = b"sha256:local\n"
    probe_stderr: bytes = b""
    cleanup_returncode: int = 0
    calls: list[tuple[tuple[str, ...], dict[str, object]]] = field(default_factory=list)

    def __call__(self, argv: tuple[str, ...], **kwargs: object) -> SimpleNamespace:
        argv = tuple(argv)
        self.calls.append((argv, kwargs))
        if len(argv) > 1 and argv[1] == "image":
            return SimpleNamespace(
                returncode=self.probe_returncode,
                stdout=self.probe_stdout,
                stderr=self.probe_stderr,
            )
        if len(argv) > 1 and argv[1] == "rm":
            return SimpleNamespace(
                returncode=self.cleanup_returncode,
                stdout=b"",
                stderr=b"",
            )
        raise AssertionError(f"unexpected subprocess.run call: {argv!r}")

    @property
    def probe_calls(self) -> list[tuple[str, ...]]:
        return [argv for argv, _kwargs in self.calls if len(argv) > 1 and argv[1] == "image"]

    @property
    def cleanup_calls(self) -> list[tuple[str, ...]]:
        return [argv for argv, _kwargs in self.calls if len(argv) > 1 and argv[1] == "rm"]


@dataclass
class Harness:
    run: FakeRun
    runtime_path: str


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Harness:
    FakePopen.reset()
    fake_run = FakeRun()
    runtime_path = str(tmp_path / "bin" / "docker")
    monkeypatch.setattr(sandbox.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)
    monkeypatch.setattr(sandbox.shutil, "which", lambda _name: runtime_path)
    return Harness(run=fake_run, runtime_path=runtime_path)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    (path / "src").mkdir()
    (path / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    return path


@pytest.fixture
def make_unix_socket() -> Iterator[Callable[[Path], Path]]:
    """Create real AF_UNIX sockets where the platform supports them."""
    created: list[tuple[socket.socket, Path]] = []

    def create(path: Path) -> Path:
        if not hasattr(socket, "AF_UNIX"):
            pytest.skip("AF_UNIX sockets are not available on this platform")
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        except OSError as exc:
            pytest.skip(f"cannot create a Unix socket here: {exc}")
        try:
            sock.bind(str(path))
        except OSError as exc:
            sock.close()
            pytest.skip(f"cannot bind a Unix socket here: {exc}")
        created.append((sock, path))
        return path

    yield create

    for sock, path in created:
        sock.close()
        try:
            path.unlink()
        except OSError:
            pass


def make_symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks are not supported here: {exc}")


def make_sandbox(
    *,
    max_output_bytes: int = 4096,
    timeout_seconds: float = 10.0,
    socket_scan_max_entries: int = 250_000,
    socket_scan_max_depth: int = 128,
) -> ContainerSandbox:
    return ContainerSandbox(
        runtime=RUNTIME,
        image=IMAGE,
        limits=SandboxLimits(
            timeout_seconds=timeout_seconds,
            max_output_bytes=max_output_bytes,
            memory_mb=256,
            pids_limit=32,
            cpus=0.5,
            tmpfs_mb=8,
            probe_timeout_seconds=3.0,
            cleanup_timeout_seconds=2.0,
            socket_scan_max_entries=socket_scan_max_entries,
            socket_scan_max_depth=socket_scan_max_depth,
        ),
    )


def only_run_argv() -> tuple[str, ...]:
    assert len(FakePopen.instances) == 1
    return FakePopen.instances[0].argv


def value_after(argv: tuple[str, ...], flag: str) -> str:
    return argv[argv.index(flag) + 1]


# ---------------------------------------------------------------------------
# Exact fail-closed command construction
# ---------------------------------------------------------------------------


def test_builds_exact_fail_closed_container_flags(harness: Harness, repo: Path) -> None:
    sandbox_runner = make_sandbox()
    check = AnalysisCheck("python-lint", ("ruff", "check", "--no-cache", "."))

    result = sandbox_runner.run_check(repo, check)

    assert result.status == "ok"
    argv = only_run_argv()
    assert argv[0] == harness.runtime_path
    assert argv[1] == "run"
    assert value_after(argv, "--name").startswith("code-review-sandbox-")
    assert value_after(argv, "--pull") == "never"
    assert value_after(argv, "--log-driver") == "none"
    assert value_after(argv, "--network") == "none"
    assert "--read-only" in argv
    assert value_after(argv, "--user") == "65534:65534"
    assert value_after(argv, "--cap-drop") == "ALL"
    assert value_after(argv, "--security-opt") == "no-new-privileges"
    assert value_after(argv, "--pids-limit") == "32"
    assert value_after(argv, "--memory") == "256m"
    assert value_after(argv, "--memory-swap") == "256m"
    assert value_after(argv, "--cpus") == "0.5"
    assert value_after(argv, "--tmpfs") == ("/tmp:rw,noexec,nosuid,nodev,mode=1777,size=8m")
    assert value_after(argv, "--workdir") == "/workspace"
    assert value_after(argv, "--mount") == (
        f"type=bind,source={repo.resolve()},target=/workspace,readonly"
    )

    image_index = argv.index(IMAGE)
    assert argv[image_index + 1 :] == ("ruff", "check", "--no-cache", ".")

    # No escape hatches, no host fallback, and no Docker socket mount.
    assert "--privileged" not in argv
    assert "--cap-add" not in argv
    assert "--volume" not in argv
    assert "-v" not in argv
    assert not any("docker.sock" in token for token in argv)
    assert "--network" in argv and "host" not in argv

    kwargs = FakePopen.instances[0].kwargs
    assert kwargs["shell"] is False
    assert kwargs["stdin"] is subprocess.DEVNULL


def test_image_probe_and_cleanup_never_use_a_shell(harness: Harness, repo: Path) -> None:
    sandbox_runner = make_sandbox()
    check = AnalysisCheck("typecheck", ("mypy", "--no-incremental", "."))

    sandbox_runner.run_check(repo, check)

    assert len(harness.run.calls) == 1
    argv, kwargs = harness.run.calls[0]
    assert argv == (
        harness.runtime_path,
        "image",
        "inspect",
        "--format",
        "{{.Id}}",
        IMAGE,
    )
    assert kwargs["shell"] is False
    assert kwargs["timeout"] == 3.0
    assert kwargs["stdin"] is subprocess.DEVNULL


def test_host_environment_is_scrubbed_of_endpoint_and_secrets(
    harness: Harness,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DOCKER_HOST", "tcp://remote.example:2376")
    monkeypatch.setenv("DOCKER_CONTEXT", "remote")
    monkeypatch.setenv("CODE_REVIEW_MODEL_API_KEY", "secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")

    sandbox_runner = make_sandbox()
    sandbox_runner.run_check(repo, AnalysisCheck("lint", ("ruff", "check", ".")))

    env = FakePopen.instances[0].kwargs["env"]
    assert isinstance(env, dict)
    for forbidden in (
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "CODE_REVIEW_MODEL_API_KEY",
        "AWS_SECRET_ACCESS_KEY",
    ):
        assert forbidden not in env

    argv = only_run_argv()
    container_env = [argv[index + 1] for index, token in enumerate(argv) if token == "--env"]
    assert container_env == [
        "HOME=/tmp",
        "TMPDIR=/tmp",
        "XDG_CACHE_HOME=/tmp/.cache",
        "PYTHONDONTWRITEBYTECODE=1",
        "PYTHONPYCACHEPREFIX=/tmp/.cache/pycache",
        "MYPY_CACHE_DIR=/tmp/.cache/mypy",
        "RUFF_CACHE_DIR=/tmp/.cache/ruff",
        "PIP_CACHE_DIR=/tmp/.cache/pip",
        "npm_config_cache=/tmp/.cache/npm",
        "NO_COLOR=1",
    ]


# ---------------------------------------------------------------------------
# Input rejection: shells, allowlist, paths, options
# ---------------------------------------------------------------------------


def test_shell_string_is_rejected_before_execution(harness: Harness, repo: Path) -> None:
    with pytest.raises(InvalidCheckError, match="argument array"):
        AnalysisCheck("lint", "ruff check .")  # type: ignore[arg-type]

    assert FakePopen.instances == []
    assert harness.run.calls == []


def test_non_allowlisted_executable_is_rejected(harness: Harness, repo: Path) -> None:
    with pytest.raises(InvalidCheckError, match="not allowlisted"):
        AnalysisCheck("shell", ("bash", "-c", "id"))

    assert FakePopen.instances == []
    assert harness.run.calls == []


@pytest.mark.parametrize(
    "executable",
    [
        "./python",
        "node_modules/.bin/eslint",
        "../../ruff",
        "/usr/bin/python3",
        r"C:\tools\ruff",
        "C:/tools/ruff",
        r"\\server\share\ruff",
        "//server/share/ruff",
        r"..\ruff",
        r".\ruff",
        "C:ruff",
        "~/ruff",
        "..",
        ".",
    ],
)
def test_path_like_executables_are_rejected(harness: Harness, executable: str) -> None:
    with pytest.raises(InvalidCheckError, match="simple executable name"):
        AnalysisCheck("lint", (executable, "--version"))

    assert FakePopen.instances == []
    assert harness.run.calls == []


@pytest.mark.parametrize(
    "executable",
    ["ruff.exe", "RUFF", "Ruff", "python.EXE", "bash"],
)
def test_executable_name_must_be_exact_allowlist_entry(harness: Harness, executable: str) -> None:
    with pytest.raises(InvalidCheckError, match="not allowlisted"):
        AnalysisCheck("lint", (executable, "--version"))

    assert FakePopen.instances == []
    assert harness.run.calls == []


def test_option_like_executable_is_rejected(harness: Harness) -> None:
    with pytest.raises(InvalidCheckError, match="must not start with '-'"):
        AnalysisCheck("lint", ("-ruff", "--version"))

    assert FakePopen.instances == []
    assert harness.run.calls == []


@pytest.mark.parametrize(
    "executable",
    ["ruff", "python3", "mypy", "gitleaks", "golangci-lint", "npx", "sqlfluff"],
)
def test_exact_simple_allowlisted_executable_names_are_accepted(
    executable: str,
) -> None:
    check = AnalysisCheck("lint", (executable, "--version"))

    assert check.argv == (executable, "--version")


def test_check_argv_rejects_line_breaks_and_empty_tokens() -> None:
    with pytest.raises(InvalidCheckError, match="line breaks"):
        AnalysisCheck("lint", ("ruff", "check\n."))
    with pytest.raises(InvalidCheckError, match="non-empty"):
        AnalysisCheck("lint", ("ruff", ""))


def test_relative_repository_path_is_rejected(harness: Harness) -> None:
    with pytest.raises(InvalidRepositoryPathError, match="absolute"):
        make_sandbox().run_check(Path("relative/repo"), AnalysisCheck("lint", ("ruff", ".")))

    assert FakePopen.instances == []
    assert harness.run.calls == []


def test_repository_path_cannot_inject_mount_options(harness: Harness, tmp_path: Path) -> None:
    hostile = tmp_path / "repo,readonly=false"
    hostile.mkdir()

    with pytest.raises(InvalidRepositoryPathError, match="mount option"):
        make_sandbox().run_check(hostile, AnalysisCheck("lint", ("ruff", ".")))

    assert FakePopen.instances == []


def test_actual_unix_socket_at_repository_root_is_coverage_gap(
    harness: Harness,
    repo: Path,
    make_unix_socket: Callable[[Path], Path],
) -> None:
    socket_path = make_unix_socket(repo / "docker.sock")
    assert socket_path.is_socket()

    result = make_sandbox().run_check(
        repo,
        AnalysisCheck("lint", ("ruff", ".")),
        affected_slices=["slice-07"],
    )

    assert result.status == "unavailable"
    assert result.completed is False
    assert result.exit_code is None
    assert result.coverage_gap is not None
    assert result.coverage_gap.kind == "check_unavailable"
    assert "Unix-domain socket" in result.coverage_gap.detail
    assert "docker.sock" in result.coverage_gap.detail
    assert "bypass network isolation" in result.coverage_gap.detail
    assert result.coverage_gap.affected_slices == ("slice-07",)
    assert FakePopen.instances == []
    assert harness.run.calls == []


def test_actual_nested_repository_socket_is_coverage_gap(
    harness: Harness,
    repo: Path,
    make_unix_socket: Callable[[Path], Path],
) -> None:
    nested = repo / "vendor" / "runtime" / "host.sock"
    make_unix_socket(nested)

    result = make_sandbox().run_check(repo, AnalysisCheck("lint", ("ruff", ".")))

    assert result.status == "unavailable"
    assert result.coverage_gap is not None
    assert "vendor/runtime/host.sock" in result.coverage_gap.detail
    assert FakePopen.instances == []
    assert harness.run.calls == []


def test_mocked_socket_entry_is_coverage_gap_on_all_platforms(
    harness: Harness,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker = repo / "nested" / "host.sock"
    marker.parent.mkdir()
    marker.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        sandbox,
        "_entry_is_unix_socket",
        lambda entry: entry.name == "host.sock",
    )

    result = make_sandbox().run_check(
        repo,
        AnalysisCheck("lint", ("ruff", ".")),
        affected_slices=["slice-09"],
    )

    assert result.status == "unavailable"
    assert result.coverage_gap is not None
    assert result.coverage_gap.kind == "check_unavailable"
    assert "nested/host.sock" in result.coverage_gap.detail
    assert result.coverage_gap.affected_slices == ("slice-09",)
    assert marker.exists()
    assert FakePopen.instances == []
    assert harness.run.calls == []


def test_regular_file_with_sock_suffix_is_not_a_coverage_gap(harness: Harness, repo: Path) -> None:
    (repo / "not-a-socket.sock").write_text("ordinary file", encoding="utf-8")

    result = make_sandbox().run_check(repo, AnalysisCheck("lint", ("ruff", ".")))

    assert result.status == "ok"
    assert result.completed is True
    assert FakePopen.instances


def test_symlinked_socket_tree_outside_root_is_not_followed(
    harness: Harness,
    repo: Path,
    tmp_path: Path,
    make_unix_socket: Callable[[Path], Path],
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_socket = make_unix_socket(outside / "host.sock")
    make_symlink(repo / "linked-dir", outside, directory=True)
    make_symlink(repo / "linked.sock", outside_socket)

    result = make_sandbox().run_check(repo, AnalysisCheck("lint", ("ruff", ".")))

    assert result.status == "ok"
    assert result.completed is True
    assert FakePopen.instances


def test_socket_scan_traversal_error_is_coverage_gap(
    harness: Harness,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def deny(_path: object) -> None:
        raise PermissionError("directory access denied")

    monkeypatch.setattr(sandbox.os, "scandir", deny)

    result = make_sandbox().run_check(repo, AnalysisCheck("lint", ("ruff", ".")))

    assert result.status == "unavailable"
    assert result.coverage_gap is not None
    assert result.coverage_gap.kind == "check_unavailable"
    assert "unsafe" in result.coverage_gap.detail
    assert "directory access denied" in result.coverage_gap.detail
    assert FakePopen.instances == []
    assert harness.run.calls == []


def test_socket_scan_entry_limit_is_coverage_gap(harness: Harness, repo: Path) -> None:
    (repo / "extra.txt").write_text("x", encoding="utf-8")

    result = make_sandbox(socket_scan_max_entries=1).run_check(
        repo, AnalysisCheck("lint", ("ruff", "."))
    )

    assert result.status == "unavailable"
    assert result.coverage_gap is not None
    assert result.coverage_gap.kind == "check_unavailable"
    assert "entry limit" in result.coverage_gap.detail
    assert FakePopen.instances == []
    assert harness.run.calls == []


def test_socket_scan_depth_limit_is_coverage_gap(harness: Harness, repo: Path) -> None:
    (repo / "src" / "nested").mkdir()

    result = make_sandbox(socket_scan_max_depth=1).run_check(
        repo, AnalysisCheck("lint", ("ruff", "."))
    )

    assert result.status == "unavailable"
    assert result.coverage_gap is not None
    assert result.coverage_gap.kind == "check_unavailable"
    assert "depth limit" in result.coverage_gap.detail
    assert FakePopen.instances == []
    assert harness.run.calls == []


def test_repository_path_must_be_a_directory(harness: Harness, tmp_path: Path) -> None:
    file_path = tmp_path / "not-a-repo"
    file_path.write_text("nope", encoding="utf-8")

    with pytest.raises(InvalidRepositoryPathError, match="not a directory"):
        make_sandbox().run_check(file_path, AnalysisCheck("lint", ("ruff", ".")))

    assert FakePopen.instances == []


def test_filesystem_root_is_rejected(harness: Harness) -> None:
    root = Path(Path.cwd().anchor)

    with pytest.raises(InvalidRepositoryPathError, match="filesystem root"):
        make_sandbox().run_check(root, AnalysisCheck("lint", ("ruff", ".")))

    assert FakePopen.instances == []


@pytest.mark.parametrize("bad_runtime", ["sh", "bash", "/usr/bin/docker", "DOCKER!"])
def test_runtime_must_be_an_explicit_supported_name(bad_runtime: str) -> None:
    with pytest.raises(InvalidSandboxConfigError, match="unsupported container runtime"):
        ContainerSandbox(runtime=bad_runtime, image=IMAGE)


@pytest.mark.parametrize(
    "bad_image",
    ["", "--privileged", "python:3.12-slim;rm -rf /", "python:3.12-slim --network host"],
)
def test_image_rejects_option_and_shell_injection(bad_image: str) -> None:
    with pytest.raises(InvalidSandboxConfigError):
        ContainerSandbox(runtime=RUNTIME, image=bad_image)


# ---------------------------------------------------------------------------
# Availability and nonzero behavior
# ---------------------------------------------------------------------------


def test_missing_runtime_is_a_coverage_gap_and_never_runs(
    harness: Harness, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox.shutil, "which", lambda _name: None)

    result = make_sandbox().run_check(
        repo,
        AnalysisCheck("secret-scan", ("gitleaks", "detect", ".")),
        affected_slices=["slice-01"],
    )

    assert result.status == "unavailable"
    assert result.completed is False
    assert result.coverage_gap is not None
    assert result.coverage_gap.kind == "check_unavailable"
    assert "docker" in result.coverage_gap.detail
    assert result.coverage_gap.affected_slices == ("slice-01",)
    assert FakePopen.instances == []
    assert harness.run.calls == []


def test_missing_local_image_is_a_coverage_gap_and_never_runs(harness: Harness, repo: Path) -> None:
    harness.run.probe_returncode = 1
    harness.run.probe_stderr = b"Error: No such image: python:3.12-slim\n"

    result = make_sandbox().run_check(repo, AnalysisCheck("lint", ("ruff", "check", ".")))

    assert result.status == "unavailable"
    assert result.completed is False
    assert result.coverage_gap is not None
    assert result.coverage_gap.kind == "check_unavailable"
    assert "not available locally" in result.coverage_gap.detail
    assert "No such image" in result.coverage_gap.detail
    assert FakePopen.instances == []
    assert len(harness.run.probe_calls) == 1


def test_image_probe_timeout_is_a_coverage_gap(
    harness: Harness,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def timeout_run(argv: tuple[str, ...], **kwargs: object) -> SimpleNamespace:
        raise subprocess.TimeoutExpired(argv, 3.0)

    monkeypatch.setattr(sandbox.subprocess, "run", timeout_run)

    result = make_sandbox().run_check(repo, AnalysisCheck("lint", ("ruff", ".")))

    assert result.status == "unavailable"
    assert result.coverage_gap is not None
    assert "timed out" in result.coverage_gap.detail
    assert FakePopen.instances == []


def test_nonzero_exit_is_a_completed_tool_result_without_a_gap(
    harness: Harness, repo: Path
) -> None:
    FakePopen.returncode = 1
    FakePopen.stdout_data = b"src/app.py:1:1: E501 line too long\n"
    FakePopen.stderr_data = b"finding detail\n"

    result = make_sandbox().run_check(repo, AnalysisCheck("lint", ("ruff", "check", ".")))

    assert result.status == "nonzero"
    assert result.completed is True
    assert result.exit_code == 1
    assert result.coverage_gap is None
    assert result.stdout == "src/app.py:1:1: E501 line too long\n"
    assert result.stderr == "finding detail\n"


def test_exit_127_means_check_unavailable_inside_image(harness: Harness, repo: Path) -> None:
    FakePopen.returncode = 127
    FakePopen.stderr_data = b'exec: "semgrep": executable file not found in $PATH\n'

    result = make_sandbox().run_check(
        repo, AnalysisCheck("sast", ("semgrep", "--config", "p/default", "."))
    )

    assert result.status == "unavailable"
    assert result.completed is False
    assert result.coverage_gap is not None
    assert result.coverage_gap.kind == "check_unavailable"
    assert "exit 127" in result.coverage_gap.detail
    assert "executable file not found" in result.coverage_gap.detail


@pytest.mark.parametrize("exit_code", [-9, 125, 126, 137, 143])
def test_runtime_or_signal_failures_are_tool_errors(
    harness: Harness, repo: Path, exit_code: int
) -> None:
    FakePopen.returncode = exit_code
    FakePopen.stderr_data = b"container failure\n"

    result = make_sandbox().run_check(repo, AnalysisCheck("lint", ("ruff", ".")))

    assert result.status == "error"
    assert result.completed is False
    assert result.coverage_gap is not None
    assert result.coverage_gap.kind == "tool_error"
    assert "container failure" in result.coverage_gap.detail


def test_launch_failure_is_a_tool_error_and_never_falls_back_to_host(
    harness: Harness, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(*args: object, **kwargs: object) -> None:
        raise OSError("runtime disappeared")

    monkeypatch.setattr(sandbox.subprocess, "Popen", explode)

    result = make_sandbox().run_check(repo, AnalysisCheck("lint", ("ruff", ".")))

    assert result.status == "error"
    assert result.coverage_gap is not None
    assert result.coverage_gap.kind == "tool_error"
    assert "runtime disappeared" in result.coverage_gap.detail


# ---------------------------------------------------------------------------
# Timeout and output bounds
# ---------------------------------------------------------------------------


def test_timeout_kills_process_and_force_removes_named_container(
    harness: Harness, repo: Path
) -> None:
    FakePopen.times_out = True

    result = make_sandbox(timeout_seconds=0.25).run_check(
        repo, AnalysisCheck("sast", ("semgrep", ".")), affected_slices=["slice-02"]
    )

    assert result.status == "timeout"
    assert result.completed is False
    assert result.exit_code is None
    assert result.coverage_gap is not None
    assert result.coverage_gap.kind == "tool_error"
    assert "0.25s" in result.coverage_gap.detail
    assert result.coverage_gap.affected_slices == ("slice-02",)
    assert FakePopen.instances[0].killed is True

    container_name = value_after(FakePopen.instances[0].argv, "--name")
    assert harness.run.cleanup_calls == [(harness.runtime_path, "rm", "-f", container_name)]


def test_timeout_reports_when_container_removal_cannot_be_confirmed(
    harness: Harness, repo: Path
) -> None:
    FakePopen.times_out = True
    harness.run.cleanup_returncode = 1

    result = make_sandbox().run_check(repo, AnalysisCheck("lint", ("ruff", ".")))

    assert result.status == "timeout"
    assert result.coverage_gap is not None
    assert "could not be confirmed" in result.coverage_gap.detail


def test_stdout_and_stderr_are_each_bounded(harness: Harness, repo: Path) -> None:
    FakePopen.stdout_data = b"0123456789ABCDEF"
    FakePopen.stderr_data = b"abcdefghijKLMNOP"

    result = make_sandbox(max_output_bytes=10).run_check(repo, AnalysisCheck("lint", ("ruff", ".")))

    assert result.stdout == "0123456789"
    assert result.stderr == "abcdefghij"
    assert result.stdout_truncated is True
    assert result.stderr_truncated is True


def test_output_within_bound_is_not_flagged(harness: Harness, repo: Path) -> None:
    FakePopen.stdout_data = b"short"
    FakePopen.stderr_data = b""

    result = make_sandbox(max_output_bytes=10).run_check(repo, AnalysisCheck("lint", ("ruff", ".")))

    assert result.stdout == "short"
    assert result.stdout_truncated is False
    assert result.stderr_truncated is False


# ---------------------------------------------------------------------------
# Configuration and documentation boundaries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field_name", "bad_value"),
    [
        ("timeout_seconds", 0),
        ("max_output_bytes", 0),
        ("memory_mb", 0),
        ("pids_limit", 0),
        ("cpus", 0),
        ("tmpfs_mb", 0),
        ("probe_timeout_seconds", 0),
        ("cleanup_timeout_seconds", 0),
        ("socket_scan_max_entries", 0),
        ("socket_scan_max_depth", 0),
    ],
)
def test_non_positive_limits_are_rejected(field_name: str, bad_value: int) -> None:
    values: dict[str, object] = {
        "timeout_seconds": 10.0,
        "max_output_bytes": 1024,
        "memory_mb": 256,
        "pids_limit": 32,
        "cpus": 0.5,
        "tmpfs_mb": 8,
        "probe_timeout_seconds": 3.0,
        "cleanup_timeout_seconds": 2.0,
        "socket_scan_max_entries": 250_000,
        "socket_scan_max_depth": 128,
    }
    values[field_name] = bad_value

    with pytest.raises((TypeError, ValueError)):
        SandboxLimits(**values)  # type: ignore[arg-type]


def test_boolean_limits_are_rejected() -> None:
    with pytest.raises(TypeError):
        SandboxLimits(max_output_bytes=True)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        SandboxLimits(cpus=True)  # type: ignore[arg-type]


def test_affected_slices_must_not_be_a_bare_string(repo: Path) -> None:
    with pytest.raises(TypeError, match="sequence of slice ids"):
        make_sandbox().run_check(
            repo,
            AnalysisCheck("lint", ("ruff", ".")),
            affected_slices="slice-01",  # type: ignore[arg-type]
        )


def test_module_documents_daemon_authority_and_path_toctou() -> None:
    doc = sandbox.__doc__ or ""
    normalized = " ".join(doc.lower().split())
    assert "daemon" in normalized
    assert "TOCTOU" in doc
    assert "host fallback" in normalized
    assert "separate opt-in live tests" in normalized
    assert "unix-domain socket" in normalized
    assert "not atomic with the daemon mount" in normalized
    assert "symlinks or junctions" in normalized
