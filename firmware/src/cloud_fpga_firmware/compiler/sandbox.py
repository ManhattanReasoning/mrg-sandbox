"""Runs build-stage subprocesses under a memory ceiling and a wall-clock limit.

This module is resource limiting only. The security boundary is one level up:
the whole compiler (this module included) runs in a process that the caller
has already confined: in the cloud build service, an unprivileged user with
nothing secret in its environment; locally, whatever container the SDK
started. Nothing here adds privilege separation of its own.
"""

import logging
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

try:
    import resource
except ImportError:
    resource = None

logger = logging.getLogger(__name__)

# getrusage reports ru_maxrss in KB on Linux and in bytes on macOS. The build
# runs on Linux; the macOS arm is only so a local run doesn't print a
# number a thousand times too large.
_RU_MAXRSS_PER_MB = 1024 * 1024 if sys.platform == "darwin" else 1024


@dataclass
class SandboxResult:
    """The outcome of a sandboxed subprocess invocation."""

    returncode: int
    stdout: str
    stderr: str
    max_memory_mb: int = 0
    peak_rss_mb: int = 0
    peak_rss_is_exact: bool = False

    @property
    def output(self) -> str:
        """Combined stdout and stderr, stripped of leading/trailing whitespace."""
        return (self.stdout + self.stderr).strip()

    @property
    def success(self) -> bool:
        """True if the process exited with code 0."""
        return self.returncode == 0


def _child_peak_rss_mb() -> int:
    """Return the high-water peak RSS of every child reaped so far, in MB."""
    if resource is None:
        return 0
    return resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // _RU_MAXRSS_PER_MB


def run_sandboxed(
    cmd: list[str],
    cwd: Path,
    timeout: int = 300,
    max_memory_mb: int = 4096,
    extra_env: dict[str, str] | None = None,
    label: str | None = None,
) -> SandboxResult:
    """Run a command in a resource-limited subprocess.

    Logs the ceiling that was actually in force and how close the child came to
    it, at INFO, whether the command succeeds, fails, or times out. Without
    that line a build killed by this limit is undiagnosable after the fact: the
    ceiling comes from an env var read at import time (see ``stages.py``), which
    can be set by the image, overridden by the ECS task definition, or missing
    from both, and the resulting ``std::bad_alloc`` looks identical whichever
    number was in force.

    Args:
        cmd: Command and arguments to execute.
        cwd: Working directory for the subprocess.
        timeout: Wall-clock time limit in seconds before the process is killed.
        max_memory_mb: Virtual memory ceiling in megabytes.
        extra_env: Extra environment variables layered over the parent
            environment for this subprocess (e.g. MRG_SYS_CLK_FREQ).
        label: Name for this invocation in the log line; defaults to the
            executable's basename, which for the build stages is an
            uninformative ``python``/``make``.

    Returns:
        A SandboxResult containing the exit code, captured output, and the
        memory ceiling and peak usage observed.

    Raises:
        subprocess.TimeoutExpired: If the process exceeds `timeout` seconds.
    """

    def _set_limits() -> None:
        if resource is not None:
            limit = max_memory_mb * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (limit, limit))

    name = label or Path(cmd[0]).name
    # RUSAGE_CHILDREN's ru_maxrss is a high-water mark across every child this
    # process has ever reaped, not this one's usage. Reading it before and
    # after tells us which: if it rose, this child set the new mark and the
    # figure is its own peak; if it didn't, all we know is that this child
    # stayed under a mark some earlier stage set.
    rss_before = _child_peak_rss_mb()
    started = time.monotonic()
    env = {**os.environ, **extra_env} if extra_env else None
    preexec = _set_limits if resource is not None and sys.platform != "win32" else None
    try:
        result = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            preexec_fn=preexec,
            env=env,
        )
    finally:
        rss_after = _child_peak_rss_mb()
        exact = rss_after > rss_before
        logger.info(
            "%s: RLIMIT_AS=%dMB peak_rss=%s%dMB elapsed=%.1fs",
            name,
            max_memory_mb,
            "" if exact else "<=",
            rss_after,
            time.monotonic() - started,
        )

    return SandboxResult(
        returncode=result.returncode,
        stdout=result.stdout,
        stderr=result.stderr,
        max_memory_mb=max_memory_mb,
        peak_rss_mb=rss_after,
        peak_rss_is_exact=exact,
    )
