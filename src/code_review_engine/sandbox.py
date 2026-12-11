"""Fail-closed container sandbox for deterministic analysis checks.

Implements the FR-004 deterministic-check execution boundary under FR-023's
read-only requirement.  The sandbox does not itself prove SC-005; it removes
the unsandboxed execution path and supplies the isolation flags that the
separate pre/post repository snapshot oracle verifies.

The engine must never run a deterministic check on the host.  Every check is
executed as one ``runtime run`` invocation against a locally available
Docker-compatible image, with the reviewed repository bind-mounted read-only
and every isolation control passed explicitly:

* ``--network none`` (no network namespace connectivity),
* ``--read-only`` (immutable container root filesystem),
* ``--user 65534:65534`` (non-root),
* ``--cap-drop ALL`` and ``--security-opt no-new-privileges``,
* a size-bounded ``tmpfs`` at ``/tmp`` for caches and temporary files,
* memory, swap, pid, and CPU limits,
* ``--pull never`` so an absent image is never fetched,
* ``--log-driver none`` so container output cannot grow host-side logs,
* a bounded pre-run scan that rejects actual Unix-domain socket files under
  the repository,
* a wall-clock timeout and a per-stream output cap.

If the runtime binary, the image, or the check is unavailable, the result is a
:class:`CoverageGap`; the check is *not* executed.  The same fail-closed result
is returned when the repository contains an actual Unix-domain socket, when
the socket scan cannot traverse part of the tree, or when the scan exceeds its
configured entry/depth limits.  There is deliberately no host fallback: the
only execution path is ``runtime run``.  Arguments are arrays, never shell
strings, and ``shell=False`` is always used.  The deterministic tool registry
owns the fixed argv templates; this layer enforces exact allowlisted executable
names, the literal-array form, and safe placement after the image reference.

Trust model and limitations
---------------------------
Container isolation is enforced by the local Docker-compatible daemon and the
host kernel.  The engine does **not** audit the daemon: a compromised daemon, a
malicious image, a host-level attacker, or a runtime configured to weaken
isolation can defeat every flag below.  ``DOCKER_HOST``, ``DOCKER_CONTEXT``,
and related endpoint-selection variables are dropped from the child
environment so an explicitly local runtime is used; the daemon remains the
authority for the actual mount and namespace creation.  The image must already
exist locally because pulling is disabled.

The repository path is canonicalized and validated before use, but this is not
an atomic operation (a path TOCTOU window remains).  A local attacker who can
replace a parent directory or the path itself between validation and the
daemon's mount can redirect what is mounted; only the read-only mount plus the
separate pre/post repository snapshot oracle (SC-005) detect that class of
race.  This module does not claim to provide an independently verified OS
sandbox, and it does not include hostile-write probes; those must be separate
opt-in live tests.  In particular, no test in the default suite proves that a
hostile process cannot write to a real mounted repository.

A read-only bind mount does not make Unix-domain socket files inert: a
container process can still connect to a socket inode under the mounted tree,
bypassing ``--network none``.  The pre-run scan detects actual socket entries
and fails closed.  It does not follow symlinks or junctions, which avoids
traversing host paths outside the repository; target sockets that are real
entries under the root are still found.  The scan is bounded by entry and
depth limits, and exceeding a limit is itself a fail-closed coverage gap.  It
is not bounded by wall clock; callers that need a hard time bound must enforce
one at the orchestration layer.  Detection relies on the host filesystem
reporting ``S_IFSOCK``; a platform or filesystem that represents an AF_UNIX
endpoint as an ordinary file cannot be distinguished by this scan and remains
a residual platform risk.  The scan is not atomic with the daemon mount: a
socket can be created, hard-linked, or exposed by a mount change after the scan
and before or during the check.  Closing that race requires a
quiescent/snapshot source, a helper that performs the scan and mount
atomically, or a live adversarial probe; this module documents the residual
race rather than claiming it is eliminated.

Operator-managed Docker CLI configuration (for example a context stored in the
user's home directory) is part of the trusted runtime and is not audited here;
endpoint-selection environment variables are simply not forwarded to the
child.

The executable allowlist is a name allowlist, not a binary-identity pin: the
image's ``PATH`` and contents determine which file an allowlisted name
resolves to.  A malicious image, or a ``PATH`` that includes repository
directories, could resolve an allowlisted name to repository-controlled
content; image trust and the registry's fixed argv templates are therefore
part of the boundary.  The image is inspected by reference and then run by the
same reference, so a local retag between the probe and the run is not
revalidated.  Timeout cleanup is best-effort: if the daemon is unresponsive,
the result reports that container removal could not be confirmed.

Output handling
---------------
``stdout`` and ``stderr`` are each capped at ``max_output_bytes``.  Bytes past
the cap are read and discarded so the child cannot block on a full pipe, and
the corresponding ``*_truncated`` flag is set.  Text is decoded as UTF-8 with
replacement characters; no synthetic marker is appended to tool output.
"""

from __future__ import annotations

import math
import os
import re
import shutil
import stat
import subprocess
import threading
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Final, Literal

#: Container runtimes accepted by :class:`ContainerSandbox`.  The value is a
#: name, not an arbitrary path, so configuration cannot select an unrelated
#: executable.  Both runtimes implement the Docker CLI surface used here.
SUPPORTED_RUNTIMES: Final[frozenset[str]] = frozenset({"docker", "podman"})

#: Executables a deterministic check may invoke inside the container.  Each
#: entry is an exact, simple name; path-like forms are rejected before lookup.
#: The list intentionally excludes shells and general command launchers whose
#: arguments would amount to running an arbitrary shell string.
ALLOWED_CHECK_EXECUTABLES: Final[frozenset[str]] = frozenset(
    {
        "alembic",
        "bandit",
        "checkov",
        "eslint",
        "gitleaks",
        "golangci-lint",
        "hadolint",
        "mypy",
        "npx",
        "phpstan",
        "python",
        "python3",
        "ruff",
        "semgrep",
        "shellcheck",
        "sqlfluff",
        "trivy",
        "tsc",
    }
)

DEFAULT_MAX_OUTPUT_BYTES: Final[int] = 256 * 1024

_IMAGE_REFERENCE_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]*")
_CHECK_ID_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9][a-z0-9._-]*")
_CHUNK_SIZE: Final[int] = 16 * 1024
_GAP_STDERR_CHARS: Final[int] = 500

CheckStatus = Literal["ok", "nonzero", "timeout", "unavailable", "error"]
CoverageGapKind = Literal["check_unavailable", "tool_error"]


class SandboxError(Exception):
    """Base class for sandbox configuration and input errors."""


class InvalidSandboxConfigError(SandboxError, ValueError):
    """The runtime, image, or limits are invalid or unsupported."""


class InvalidRepositoryPathError(SandboxError, ValueError):
    """The repository path is relative, unsafe, or not a local directory."""


class InvalidCheckError(SandboxError, ValueError):
    """A check command is a shell string or uses a non-allowlisted executable."""


@dataclass(frozen=True, slots=True)
class SandboxLimits:
    """Bounded resources applied to every check container.

    ``timeout_seconds`` bounds the runtime CLI process.  If it expires, the CLI
    is killed and the named container is force-removed; the removal itself is
    bounded by ``cleanup_timeout_seconds``.  ``max_output_bytes`` applies
    independently to stdout and stderr.  ``socket_scan_max_entries`` and
    ``socket_scan_max_depth`` bound the fail-closed repository socket scan; a
    repository over either limit is reported as a coverage gap.
    """

    timeout_seconds: float = 120.0
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES
    memory_mb: int = 1024
    pids_limit: int = 128
    cpus: float = 1.0
    tmpfs_mb: int = 64
    probe_timeout_seconds: float = 15.0
    cleanup_timeout_seconds: float = 10.0
    socket_scan_max_entries: int = 250_000
    socket_scan_max_depth: int = 128

    def __post_init__(self) -> None:
        _require_positive_number(self.timeout_seconds, "timeout_seconds")
        _require_positive_int(self.max_output_bytes, "max_output_bytes")
        _require_positive_int(self.memory_mb, "memory_mb")
        _require_positive_int(self.pids_limit, "pids_limit")
        _require_positive_number(self.cpus, "cpus")
        _require_positive_int(self.tmpfs_mb, "tmpfs_mb")
        _require_positive_number(self.probe_timeout_seconds, "probe_timeout_seconds")
        _require_positive_number(self.cleanup_timeout_seconds, "cleanup_timeout_seconds")
        _require_positive_int(self.socket_scan_max_entries, "socket_scan_max_entries")
        _require_positive_int(self.socket_scan_max_depth, "socket_scan_max_depth")
        object.__setattr__(self, "cpus", float(self.cpus))


@dataclass(frozen=True, slots=True)
class CoverageGap:
    """A check that could not produce trustworthy output.

    ``kind`` follows the Markdown coverage-gap taxonomy: an unavailable
    runtime/image/check, an unsafe repository socket/scan result, or a scan
    limit breach is ``check_unavailable``; a timed-out or crashed container is
    ``tool_error``.  Unavailable checks are never converted into findings.
    """

    kind: CoverageGapKind
    detail: str
    affected_slices: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.kind not in {"check_unavailable", "tool_error"}:
            raise ValueError(f"unsupported coverage gap kind: {self.kind!r}")
        if not self.detail.strip():
            raise ValueError("coverage gap detail must be non-empty")


@dataclass(frozen=True, slots=True)
class AnalysisCheck:
    """One deterministic check expressed as an allowlisted argument array.

    ``argv`` is a sequence of literal tokens; it is not parsed or executed by a
    shell.  The first token must be an exact, simple executable name from
    :data:`ALLOWED_CHECK_EXECUTABLES`; path-like, absolute, traversal, Windows
    drive/UNC, and ``.exe`` alias forms are rejected.  The executable runs
    inside the container, after the image reference, so its arguments cannot
    become runtime options.
    """

    check_id: str
    argv: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.check_id, str):
            raise TypeError("check_id must be a string")
        if not _CHECK_ID_RE.fullmatch(self.check_id):
            raise InvalidCheckError(
                "check_id must start with a lowercase letter or digit and contain only "
                "lowercase letters, digits, '.', '_' or '-'"
            )
        object.__setattr__(self, "argv", _validate_check_argv(self.argv))


@dataclass(frozen=True, slots=True)
class CheckResult:
    """Outcome of one sandboxed check.

    ``ok`` and ``nonzero`` are trustworthy tool executions (many analyzers exit
    non-zero when they report findings).  ``timeout``, ``unavailable``, and
    ``error`` always carry a :class:`CoverageGap`.  A check executable missing
    inside the image exits with 127 and is classified as unavailable.
    """

    check_id: str
    status: CheckStatus
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    coverage_gap: CoverageGap | None = None

    def __post_init__(self) -> None:
        if self.status in {"timeout", "unavailable", "error"} and self.coverage_gap is None:
            raise ValueError(f"{self.status} result must carry a coverage gap")
        if self.status in {"ok", "nonzero"} and self.coverage_gap is not None:
            raise ValueError(f"{self.status} result must not carry a coverage gap")

    @property
    def completed(self) -> bool:
        """Whether the tool actually ran and its output can be parsed."""
        return self.status in {"ok", "nonzero"}


@dataclass(frozen=True, slots=True)
class _ProcessOutput:
    exit_code: int | None
    stdout: bytes
    stderr: bytes
    stdout_truncated: bool
    stderr_truncated: bool
    timed_out: bool


class _BoundedBuffer:
    """Accumulate at most ``limit`` bytes while counting the rest as dropped."""

    __slots__ = ("_data", "_limit", "_truncated")

    def __init__(self, limit: int) -> None:
        self._data = bytearray()
        self._limit = limit
        self._truncated = False

    def feed(self, chunk: bytes) -> None:
        room = self._limit - len(self._data)
        if room > 0:
            self._data.extend(chunk[:room])
        if len(chunk) > max(room, 0):
            self._truncated = True

    @property
    def data(self) -> bytes:
        return bytes(self._data)

    @property
    def truncated(self) -> bool:
        return self._truncated


class ContainerSandbox:
    """Run deterministic checks only inside an explicit local container.

    Args:
        runtime: ``docker`` or ``podman``.  The binary is resolved with
            :func:`shutil.which` at execution time; an absolute path cannot be
            supplied through configuration.
        image: A local image reference.  It is validated for argument safety
            and inspected locally; it is never pulled.
        limits: Resource, timeout, and output bounds.  Defaults are bounded.

    Raises:
        InvalidSandboxConfigError: The runtime, image, or limits are invalid.
    """

    __slots__ = ("_image", "_limits", "_runtime")

    def __init__(
        self,
        *,
        runtime: str,
        image: str,
        limits: SandboxLimits | None = None,
    ) -> None:
        if not isinstance(runtime, str):
            raise TypeError("runtime must be a string")
        normalized_runtime = runtime.strip().lower()
        if normalized_runtime not in SUPPORTED_RUNTIMES:
            supported = ", ".join(sorted(SUPPORTED_RUNTIMES))
            raise InvalidSandboxConfigError(
                f"unsupported container runtime {runtime!r}; expected one of: {supported}"
            )

        if not isinstance(image, str):
            raise TypeError("image must be a string")
        image_value = image.strip()
        if not image_value or image_value.startswith("-"):
            raise InvalidSandboxConfigError("image must be a non-empty reference, not an option")
        if not _IMAGE_REFERENCE_RE.fullmatch(image_value):
            raise InvalidSandboxConfigError(
                f"image reference contains characters that are not allowed: {image!r}"
            )

        if limits is None:
            limits = SandboxLimits()
        elif not isinstance(limits, SandboxLimits):
            raise TypeError("limits must be a SandboxLimits instance")

        self._runtime = normalized_runtime
        self._image = image_value
        self._limits = limits

    @property
    def runtime(self) -> str:
        """Configured runtime name (``docker`` or ``podman``)."""
        return self._runtime

    @property
    def image(self) -> str:
        """Validated local image reference."""
        return self._image

    @property
    def limits(self) -> SandboxLimits:
        """Resource, timeout, and output limits."""
        return self._limits

    def run_check(
        self,
        repo_root: str | os.PathLike[str],
        check: AnalysisCheck,
        *,
        affected_slices: Sequence[str] = (),
    ) -> CheckResult:
        """Execute one check against ``repo_root`` inside the container.

        Validation and availability probes happen before any execution.  If
        the runtime binary, local image, or check is unavailable, a coverage
        gap is returned and the runtime is never asked to run the check.  A
        repository containing a Unix-domain socket, or a repository whose
        socket scan cannot traverse or exceeds its configured bounds, also
        returns a coverage gap.  A launch failure is a gap; the check is never
        retried on the host.

        Args:
            repo_root: Existing local directory, mounted at ``/workspace``
                read-only.
            check: Allowlisted argument array to execute in the image.
            affected_slices: Slice ids attached to any coverage gap.

        Raises:
            InvalidRepositoryPathError: ``repo_root`` is relative, unsafe, a
                filesystem root, or not a local directory.
            InvalidCheckError: ``check`` is malformed or not allowlisted.
            TypeError: ``check`` or ``affected_slices`` has the wrong type.
        """
        if not isinstance(check, AnalysisCheck):
            raise TypeError("check must be an AnalysisCheck instance")
        slices = _validate_affected_slices(affected_slices)
        repository = _validate_repository_root(repo_root)

        socket_problem = _scan_repository_for_unix_sockets(repository, self._limits)
        if socket_problem is not None:
            return self._unavailable(check, socket_problem, slices)

        # The scan is deliberately repeated per check and is not atomic with the
        # daemon mount; the module docstring records the residual race.
        runtime_binary = shutil.which(self._runtime)
        if runtime_binary is None:
            return self._unavailable(
                check,
                f"container runtime {self._runtime!r} is not available on this host",
                slices,
            )

        image_problem = self._probe_image(runtime_binary)
        if image_problem is not None:
            return self._unavailable(check, image_problem, slices)

        container_name = f"code-review-sandbox-{uuid.uuid4().hex}"
        command = self._build_run_argv(
            runtime_binary,
            repository,
            check,
            container_name=container_name,
        )

        cleanup_confirmed = True

        def cleanup_container() -> None:
            nonlocal cleanup_confirmed
            cleanup_confirmed = self._remove_container(runtime_binary, container_name)

        try:
            output = _run_bounded(
                command,
                timeout_seconds=self._limits.timeout_seconds,
                max_output_bytes=self._limits.max_output_bytes,
                env=self._host_environment(),
                on_timeout=cleanup_container,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            self._remove_container(runtime_binary, container_name)
            return self._failed(
                check,
                "error",
                f"container runtime failed to start check {check.check_id!r}: {exc}",
                slices,
            )

        stdout = _decode(output.stdout)
        stderr = _decode(output.stderr)

        if output.timed_out:
            detail = (
                f"check {check.check_id!r} exceeded the {self._limits.timeout_seconds:g}s "
                "sandbox timeout"
            )
            if not cleanup_confirmed:
                detail += "; container removal could not be confirmed"
            return CheckResult(
                check_id=check.check_id,
                status="timeout",
                exit_code=output.exit_code,
                stdout=stdout,
                stderr=stderr,
                stdout_truncated=output.stdout_truncated,
                stderr_truncated=output.stderr_truncated,
                coverage_gap=CoverageGap("tool_error", detail, slices),
            )

        exit_code = output.exit_code
        if exit_code == 0:
            return CheckResult(
                check_id=check.check_id,
                status="ok",
                exit_code=exit_code,
                stdout=stdout,
                stderr=stderr,
                stdout_truncated=output.stdout_truncated,
                stderr_truncated=output.stderr_truncated,
            )

        if exit_code == 127:
            detail = (
                f"check {check.check_id!r} executable is not available in image "
                f"{self._image!r} (exit 127)"
            )
            return CheckResult(
                check_id=check.check_id,
                status="unavailable",
                exit_code=exit_code,
                stdout=stdout,
                stderr=stderr,
                stdout_truncated=output.stdout_truncated,
                stderr_truncated=output.stderr_truncated,
                coverage_gap=CoverageGap(
                    "check_unavailable",
                    _append_stderr(detail, output.stderr),
                    slices,
                ),
            )

        if exit_code is None or exit_code < 0 or exit_code in {125, 126} or exit_code >= 128:
            terminated = exit_code is None or exit_code < 0 or exit_code >= 128
            reason = "was terminated" if terminated else "failed"
            detail = (
                f"container runtime {reason} while running check {check.check_id!r} "
                f"(exit {exit_code})"
            )
            return CheckResult(
                check_id=check.check_id,
                status="error",
                exit_code=exit_code,
                stdout=stdout,
                stderr=stderr,
                stdout_truncated=output.stdout_truncated,
                stderr_truncated=output.stderr_truncated,
                coverage_gap=CoverageGap(
                    "tool_error", _append_stderr(detail, output.stderr), slices
                ),
            )

        return CheckResult(
            check_id=check.check_id,
            status="nonzero",
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            stdout_truncated=output.stdout_truncated,
            stderr_truncated=output.stderr_truncated,
        )

    def _probe_image(self, runtime_binary: str) -> str | None:
        """Return a gap detail when the local image cannot be confirmed."""
        try:
            completed = subprocess.run(
                [
                    runtime_binary,
                    "image",
                    "inspect",
                    "--format",
                    "{{.Id}}",
                    self._image,
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=self._limits.probe_timeout_seconds,
                env=self._host_environment(),
                shell=False,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return (
                f"container image {self._image!r} could not be confirmed locally: "
                "image inspection timed out"
            )
        except OSError as exc:
            return f"container runtime {self._runtime!r} could not be queried: {exc}"

        if completed.returncode != 0:
            detail = _append_stderr(
                f"container image {self._image!r} is not available locally "
                f"(image inspection exited {completed.returncode})",
                completed.stderr,
            )
            return detail
        return None

    def _build_run_argv(
        self,
        runtime_binary: str,
        repository: str,
        check: AnalysisCheck,
        *,
        container_name: str,
    ) -> tuple[str, ...]:
        """Build the fixed, fail-closed ``runtime run`` argument array."""
        limits = self._limits
        return (
            runtime_binary,
            "run",
            "--rm",
            "--name",
            container_name,
            "--pull",
            "never",
            "--log-driver",
            "none",
            "--network",
            "none",
            "--read-only",
            "--user",
            "65534:65534",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            str(limits.pids_limit),
            "--memory",
            f"{limits.memory_mb}m",
            "--memory-swap",
            f"{limits.memory_mb}m",
            "--cpus",
            str(limits.cpus),
            "--tmpfs",
            f"/tmp:rw,noexec,nosuid,nodev,mode=1777,size={limits.tmpfs_mb}m",
            "--mount",
            f"type=bind,source={repository},target=/workspace,readonly",
            "--workdir",
            "/workspace",
            "--env",
            "HOME=/tmp",
            "--env",
            "TMPDIR=/tmp",
            "--env",
            "XDG_CACHE_HOME=/tmp/.cache",
            "--env",
            "PYTHONDONTWRITEBYTECODE=1",
            "--env",
            "PYTHONPYCACHEPREFIX=/tmp/.cache/pycache",
            "--env",
            "MYPY_CACHE_DIR=/tmp/.cache/mypy",
            "--env",
            "RUFF_CACHE_DIR=/tmp/.cache/ruff",
            "--env",
            "PIP_CACHE_DIR=/tmp/.cache/pip",
            "--env",
            "npm_config_cache=/tmp/.cache/npm",
            "--env",
            "NO_COLOR=1",
            self._image,
            *check.argv,
        )

    def _remove_container(self, runtime_binary: str, container_name: str) -> bool:
        """Force-remove a timed-out container; return whether it was confirmed."""
        try:
            completed = subprocess.run(
                [runtime_binary, "rm", "-f", container_name],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=self._limits.cleanup_timeout_seconds,
                env=self._host_environment(),
                shell=False,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return completed.returncode == 0

    def _host_environment(self) -> dict[str, str]:
        """Return a minimal environment with endpoint and secret variables dropped."""
        allowed = ("PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "HOME", "USERPROFILE")
        return {name: value for name in allowed if (value := os.environ.get(name)) is not None}

    def _unavailable(
        self,
        check: AnalysisCheck,
        detail: str,
        slices: tuple[str, ...],
    ) -> CheckResult:
        return CheckResult(
            check_id=check.check_id,
            status="unavailable",
            coverage_gap=CoverageGap("check_unavailable", detail, slices),
        )

    def _failed(
        self,
        check: AnalysisCheck,
        status: CheckStatus,
        detail: str,
        slices: tuple[str, ...],
    ) -> CheckResult:
        return CheckResult(
            check_id=check.check_id,
            status=status,
            coverage_gap=CoverageGap("tool_error", detail, slices),
        )


def _run_bounded(
    argv: tuple[str, ...],
    *,
    timeout_seconds: float,
    max_output_bytes: int,
    env: dict[str, str],
    on_timeout: Callable[[], None] | None,
) -> _ProcessOutput:
    """Run one argument array with a process timeout and bounded output."""
    process = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        shell=False,
        close_fds=True,
    )

    stdout_stream = process.stdout
    stderr_stream = process.stderr
    if stdout_stream is None or stderr_stream is None:  # pragma: no cover - PIPE guarantees streams
        process.kill()
        raise OSError("container runtime process did not expose output pipes")

    stdout_sink = _BoundedBuffer(max_output_bytes)
    stderr_sink = _BoundedBuffer(max_output_bytes)
    readers = (
        threading.Thread(
            target=_drain_stream,
            args=(stdout_stream, stdout_sink),
            name="code-review-sandbox-stdout",
            daemon=True,
        ),
        threading.Thread(
            target=_drain_stream,
            args=(stderr_stream, stderr_sink),
            name="code-review-sandbox-stderr",
            daemon=True,
        ),
    )
    for reader in readers:
        reader.start()

    timed_out = False
    exit_code: int | None
    try:
        exit_code = process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        exit_code = None
        _kill(process)
        if on_timeout is not None:
            on_timeout()
    finally:
        for reader in readers:
            reader.join(timeout=5.0)
        for stream in (stdout_stream, stderr_stream):
            try:
                stream.close()
            except OSError:
                pass

    return _ProcessOutput(
        exit_code=exit_code,
        stdout=stdout_sink.data,
        stderr=stderr_sink.data,
        stdout_truncated=stdout_sink.truncated,
        stderr_truncated=stderr_sink.truncated,
        timed_out=timed_out,
    )


def _drain_stream(stream: IO[bytes], sink: _BoundedBuffer) -> None:
    try:
        while True:
            chunk = stream.read(_CHUNK_SIZE)
            if not chunk:
                return
            sink.feed(chunk)
    except (OSError, ValueError):
        # The parent may close the pipe after a timeout; retained bytes are
        # still valid and the timeout status already fails closed.
        return


def _kill(process: subprocess.Popen[bytes]) -> None:
    try:
        process.kill()
    except OSError:
        pass
    try:
        process.wait(timeout=5.0)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _validate_check_argv(value: object) -> tuple[str, ...]:
    if isinstance(value, (str, bytes, bytearray)):
        raise InvalidCheckError("check command must be an argument array, not a shell string")
    if not isinstance(value, Sequence):
        raise TypeError("check argv must be a sequence of strings")

    argv = tuple(value)
    if not argv:
        raise InvalidCheckError("check argv must contain an executable and its arguments")
    for token in argv:
        if type(token) is not str:
            raise TypeError("check argv tokens must be plain strings")
        if not token:
            raise InvalidCheckError("check argv tokens must be non-empty")
        if "\x00" in token or "\n" in token or "\r" in token:
            raise InvalidCheckError("check argv tokens must not contain NUL or line breaks")

    executable = _validate_check_executable(argv[0])
    return (executable, *argv[1:])


def _validate_check_executable(token: str) -> str:
    """Require one exact, simple executable name from the allowlist."""
    if token.startswith("-"):
        raise InvalidCheckError("check executable must not start with '-'")
    if token in {".", ".."} or ".." in token:
        raise InvalidCheckError(
            f"check executable {token!r} must be a simple executable name, not a path or traversal"
        )
    if "/" in token or "\\" in token or ":" in token:
        raise InvalidCheckError(
            f"check executable {token!r} must be a simple executable name without path "
            "separators, drive letters, or alternate data streams"
        )
    if os.path.isabs(token) or os.path.splitdrive(token)[0]:
        raise InvalidCheckError(
            f"check executable {token!r} must be a simple executable name, not an "
            "absolute or drive-qualified path"
        )
    if any(character.isspace() for character in token):
        raise InvalidCheckError(
            f"check executable {token!r} must be a simple executable name without whitespace"
        )
    if token not in ALLOWED_CHECK_EXECUTABLES:
        allowed = ", ".join(sorted(ALLOWED_CHECK_EXECUTABLES))
        raise InvalidCheckError(
            f"check executable {token!r} is not allowlisted; allowed: {allowed}"
        )
    return token


def _validate_repository_root(repo_root: str | os.PathLike[str]) -> str:
    if isinstance(repo_root, (bytes, bytearray)):
        raise TypeError("repo_root must be a str or os.PathLike[str]")
    raw = os.fspath(repo_root)
    if not isinstance(raw, str):
        raise TypeError("repo_root must be a str or os.PathLike[str]")
    if not raw:
        raise InvalidRepositoryPathError("repository path must not be empty")
    if "\x00" in raw or "\n" in raw or "\r" in raw:
        raise InvalidRepositoryPathError("repository path must not contain NUL or line breaks")
    if not os.path.isabs(raw):
        raise InvalidRepositoryPathError("repository path must be absolute")

    repository = os.path.realpath(raw)
    if "," in repository:
        raise InvalidRepositoryPathError(
            "repository path must not contain ',' because it would inject a mount option"
        )
    if os.name == "nt" and repository.startswith("\\\\"):
        raise InvalidRepositoryPathError("UNC repository paths are not supported")

    try:
        info = os.stat(repository)
    except OSError as exc:
        raise InvalidRepositoryPathError(
            f"repository path does not exist or cannot be accessed: {repository!r}"
        ) from exc
    if not stat.S_ISDIR(info.st_mode):
        raise InvalidRepositoryPathError(f"repository path is not a directory: {repository!r}")
    if Path(repository).parent == Path(repository):
        raise InvalidRepositoryPathError("repository path must not be a filesystem root")
    return repository


def _scan_repository_for_unix_sockets(repository: str, limits: SandboxLimits) -> str | None:
    """Return a fail-closed detail when a repository socket is unsafe.

    The scan walks real directories and entries only.  Symlinks and junctions
    are never followed, so a link to a host path outside the root cannot make
    the scanner traverse that path.  A socket that is a real entry under the
    root is detected even through a hard link.  Any traversal error and any
    entry/depth limit breach is treated as unsafe and returned as a detail.
    """
    max_entries = limits.socket_scan_max_entries
    max_depth = limits.socket_scan_max_depth
    stack: list[tuple[str, int]] = [(repository, 0)]
    seen = 0

    while stack:
        directory, depth = stack.pop()
        if depth > max_depth:
            return (
                f"repository socket scan exceeded the configured depth limit "
                f"({max_depth}) at {_repository_display(repository, directory)!r}; "
                "refusing to run the check"
            )

        display_directory = _repository_display(repository, directory)
        try:
            entries: list[os.DirEntry[str]] = []
            remaining = max_entries - seen
            with os.scandir(directory) as iterator:
                for entry in iterator:
                    if len(entries) >= remaining:
                        return (
                            f"repository socket scan exceeded the configured entry limit "
                            f"({max_entries}) at {display_directory!r}; refusing to run "
                            "the check"
                        )
                    entries.append(entry)
            seen += len(entries)
        except OSError as exc:
            return f"repository socket scan failed (unsafe) at {display_directory!r}: {exc}"

        entries.sort(key=lambda entry: (entry.name.casefold(), entry.name))
        for entry in entries:
            display_entry = _repository_display(repository, entry.path)
            try:
                is_junction = getattr(entry, "is_junction", None)
                if entry.is_symlink() or (is_junction is not None and is_junction()):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append((entry.path, depth + 1))
                    continue
                if _entry_is_unix_socket(entry):
                    return (
                        "repository contains a Unix-domain socket that could bypass "
                        f"network isolation: {display_entry!r}"
                    )
            except (OSError, NotImplementedError) as exc:
                return f"repository socket scan failed (unsafe) at {display_entry!r}: {exc}"
    return None


def _entry_is_unix_socket(entry: os.DirEntry[str]) -> bool:
    """Return whether a non-symlink directory entry is a Unix socket."""
    return stat.S_ISSOCK(entry.stat(follow_symlinks=False).st_mode)


def _repository_display(repository: str, path: str) -> str:
    """Return a repository-relative display path with forward slashes."""
    try:
        relative = os.path.relpath(path, repository)
    except ValueError:
        return path
    return relative.replace(os.sep, "/")


def _validate_affected_slices(value: Sequence[str]) -> tuple[str, ...]:
    if isinstance(value, (str, bytes, bytearray)):
        raise TypeError("affected_slices must be a sequence of slice ids, not a string")
    slices = tuple(value)
    for slice_id in slices:
        if not isinstance(slice_id, str):
            raise TypeError("affected_slices entries must be strings")
        if not slice_id.strip():
            raise ValueError("affected_slices entries must be non-empty")
    return slices


def _append_stderr(detail: str, stderr: bytes) -> str:
    excerpt = _decode(stderr).strip()
    if not excerpt:
        return detail
    excerpt = excerpt[:_GAP_STDERR_CHARS]
    return f"{detail}: {excerpt}"


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _require_positive_int(value: object, name: str) -> None:
    if type(value) is not int:
        raise TypeError(f"{name} must be an integer")
    if value < 1:
        raise ValueError(f"{name} must be a positive integer")


def _require_positive_number(value: object, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a positive number")
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a finite positive number")


__all__ = [
    "ALLOWED_CHECK_EXECUTABLES",
    "SUPPORTED_RUNTIMES",
    "AnalysisCheck",
    "CheckResult",
    "CheckStatus",
    "ContainerSandbox",
    "CoverageGap",
    "CoverageGapKind",
    "InvalidCheckError",
    "InvalidRepositoryPathError",
    "InvalidSandboxConfigError",
    "SandboxError",
    "SandboxLimits",
]
