"""The killer: runs a workload uninterrupted, then kills and resumes it."""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Any

from revenant.adapter import Adapter
from revenant.adapters.reference import KILL_ENV, KILL_MODE_ENV, KILL_WRITE_ENV
from revenant.chaos import (
    CHAOS_ENV,
    corrupt_checkpoint,
    damages_checkpoint,
    injections,
)
from revenant.conformance import BoundaryResult, ConformanceResult, aggregate
from revenant.ledger import Ledger
from revenant.result import RunResult
from revenant.scoring import (
    DeterminismScore,
    first_divergent_field,
    score_determinism,
    score_effects,
    score_steps,
)
from revenant.sink import EffectSink
from revenant.workloads import Workload

log = logging.getLogger(__name__)
AdapterFactory = Callable[[], Adapter]
KILL_VARS = (KILL_ENV, KILL_MODE_ENV, KILL_WRITE_ENV)


class UnsupportedPlatform(RuntimeError):
    """The platform cannot deliver ``SIGKILL``, so a crash cannot be simulated honestly."""


def require_sigkill() -> None:
    """Raise :class:`UnsupportedPlatform` unless ``signal.SIGKILL`` exists here."""
    if not hasattr(signal, "SIGKILL"):
        raise UnsupportedPlatform(
            f"revenant needs SIGKILL to crash the agent; not available on {sys.platform!r}"
        )


@contextmanager
def _without_fault_env() -> Iterator[None]:
    """Hide kill and chaos variables: the golden run is the fault-free baseline.

    A golden run that suffered the same duplicated deliveries as the runs scored
    against it would make a runtime that doubles every effect look exact.
    """
    saved = {k: os.environ.pop(k) for k in (*KILL_VARS, CHAOS_ENV) if k in os.environ}
    try:
        yield
    finally:
        os.environ.update(saved)


def golden_run(factory: AdapterFactory, workload: Workload, workdir: str | Path) -> RunResult:
    """Run ``workload`` to completion with no interruption in a fresh ``workdir``."""
    workdir = Path(workdir)
    if workdir.exists() and any(workdir.iterdir()):
        raise ValueError(f"golden run needs an empty workdir, got {workdir}")
    with _without_fault_env():
        # Built inside too: an adapter may read its injections before it runs.
        adapter = factory()
        adapter.build(workload, workdir)
        result = adapter.run()
    if not result.completed:
        raise RuntimeError("golden run did not complete")
    return result


class ChildStatus(Enum):
    """How a child process ended."""

    COMPLETED = "completed"
    KILLED = "killed"
    ERROR = "error"
    HANG = "hang"


@dataclass(frozen=True)
class ChildOutcome:
    """Exit classification plus captured output of one child process."""

    status: ChildStatus
    returncode: int
    stdout: str
    stderr: str


HANG_RETURNCODE = -1000  # sentinel: no exit code exists for a child we had to kill


def _text(data: str | bytes | None) -> str:
    if data is None:
        return ""
    return data.decode("utf-8", "replace") if isinstance(data, bytes) else data


def classify_exit(returncode: int) -> ChildStatus:
    """0 is completed, death by SIGKILL is killed, anything else is an error."""
    if returncode == 0:
        return ChildStatus.COMPLETED
    if returncode == -signal.SIGKILL:
        return ChildStatus.KILLED
    return ChildStatus.ERROR


def spawn_child(
    argv: Sequence[str],
    env: Mapping[str, str] | None = None,
    timeout: float = 60.0,
) -> ChildOutcome:
    """Run ``argv`` with ``env`` layered over the current environment.

    Kill variables are scrubbed from the inherited environment, so only values
    passed in ``env`` can trigger a kill in the child.
    """
    full = {k: v for k, v in os.environ.items() if k not in KILL_VARS}
    full.update(env or {})
    try:
        proc = subprocess.run(
            list(argv), env=full, capture_output=True, text=True, timeout=timeout, check=False
        )
    except subprocess.TimeoutExpired as exc:
        # A hang is not a crash: the child was still alive when we gave up on it.
        return ChildOutcome(
            ChildStatus.HANG, HANG_RETURNCODE, _text(exc.stdout), _text(exc.stderr)
        )
    return ChildOutcome(classify_exit(proc.returncode), proc.returncode, proc.stdout, proc.stderr)


def stitch(
    pre: Sequence[str], post: Sequence[str], offset: int = 0
) -> tuple[str | None, ...]:
    """Join the trace recorded before a kill with the one recorded after resume.

    ``post[i]`` is the hash of step ``offset + i + 1``. Where the two overlap
    (``offset < len(pre)``) the post-resume hash wins, because it is what the
    run ended up with. A gap (``offset > len(pre)``) is kept as ``None`` entries
    so the lost-step scorer can see it instead of the join hiding it.
    """
    if offset < 0:
        raise ValueError("offset cannot be negative")
    size = max(len(pre), offset + len(post))
    out: list[str | None] = [None] * size
    out[: len(pre)] = pre
    out[offset : offset + len(post)] = post
    return tuple(out)


@dataclass(frozen=True)
class KillResume:
    """One boundary's kill run and its resume."""

    boundary: int
    killed: ChildOutcome
    resumed: ChildOutcome
    stitched: tuple[str | None, ...]
    residue: tuple[str, ...] = ()
    #: Per-step states recorded after the resume, when the adapter keeps them.
    snapshots: tuple[dict[str, Any] | None, ...] = ()
    #: Whether chaos damaged the durable state between the kill and the resume.
    damaged: bool = False

    @property
    def refused(self) -> bool:
        """The resume stopped with a named checkpoint error instead of carrying on."""
        text = self.resumed.stderr
        return self.resumed.status is ChildStatus.ERROR and (
            "CheckpointCorrupt" in text or "CheckpointError" in text
        )


def reference_argv(workload: str, workdir: str | Path) -> list[str]:
    """Command line for the reference child entry point."""
    return [
        sys.executable, "-m", "revenant.adapters.reference",
        "--workload", workload, "--workdir", str(workdir),
    ]  # fmt: skip


def _ledger_residue(workdir: Path) -> tuple[str, ...]:
    """Keys left in ``intent`` by the killed run, read before the resume can touch them."""
    path = workdir / "ledger.db"
    if not path.exists():
        return ()
    with Ledger(path) as ledger:
        return tuple(sorted(ledger.unconfirmed()))


def kill_and_resume(
    factory: AdapterFactory,
    workload: Workload,
    workdir: str | Path,
    boundary: int,
    mode: str = "boundary",
    argv: Sequence[str] | None = None,
    timeout: float = 60.0,
    damage: Callable[[Path], bool] | None = None,
) -> KillResume:
    """Kill a child at ``boundary``, resume it in the same workdir, stitch the traces.

    ``argv`` is the child command (default: the reference entry point). ``damage``
    runs on the workdir between the kill and the resume and says whether it harmed anything.
    """
    workdir = Path(workdir)
    cmd = list(argv) if argv is not None else reference_argv(workload.name, workdir)
    killed = spawn_child(
        cmd, {KILL_ENV: str(boundary), KILL_MODE_ENV: mode}, timeout=timeout
    )
    residue = _ledger_residue(workdir)
    damaged = damage(workdir) if damage is not None else False
    adapter = factory()
    adapter.build(workload, workdir)
    if damaged:
        # The adapter may keep its trace in the damaged file, and there is no resume to compare.
        resumed = spawn_child(cmd, timeout=timeout)
        return KillResume(boundary, killed, resumed, (), residue, damaged=True)
    pre = adapter.state_trace()
    resumed = spawn_child(cmd, timeout=timeout)
    post = adapter.state_trace()
    snapshots = adapter.state_snapshots()
    # The reference trace is cumulative, so the post-resume trace starts at step 1.
    return KillResume(boundary, killed, resumed, stitch(pre, post), residue, snapshots)


def _name_field(
    score: DeterminismScore,
    golden: Sequence[dict[str, Any] | None],
    resumed: Sequence[dict[str, Any] | None],
    volatile: Sequence[str],
) -> DeterminismScore:
    """Add the first differing state field to a failed score, when states are available."""
    step = score.first_divergent_step
    if score.passed or step is None or not 0 < step <= min(len(golden), len(resumed)):
        return score
    want, got = golden[step - 1], resumed[step - 1]
    if want is None or got is None:
        return score
    field = first_divergent_field(want, got, volatile)
    if field is None:
        return score
    return replace(score, detail=f"{score.detail}; first differing field: {field}")


def tool_breakdown(workdir: Path) -> dict[str, dict[str, int | None]]:
    """Attempts (from the ledger) and effects (from the sink) for each tool in ``workdir``."""
    effects: dict[str, int] = {}
    for record in _read_effects(workdir):
        tool = str(record.get("tool", "unknown"))
        effects[tool] = effects.get(tool, 0) + 1
    attempts: dict[str, int] = {}
    path = workdir / "ledger.db"
    if path.exists():
        with Ledger(path) as ledger:
            attempts = ledger.attempts_by_tool()
    return {
        tool: {
            "attempts": attempts.get(tool) if attempts else None,
            "effects": effects.get(tool, 0),
        }
        for tool in sorted(effects.keys() | attempts.keys())
    }


def attempt_histogram(workdir: Path) -> dict[int, int]:
    """Committed effects in ``workdir``'s ledger by number of attempts; empty with no ledger."""
    path = workdir / "ledger.db"
    if not path.exists():
        return {}
    with Ledger(path) as ledger:
        return ledger.attempt_histogram()


def _read_effects(workdir: Path) -> list[dict[str, object]]:
    path = workdir / "effects.jsonl"
    return list(EffectSink(path).effects()) if path.exists() else []


def sweep(
    factory: AdapterFactory,
    workload: Workload,
    root: str | Path,
    mode: str = "boundary",
    boundaries: Sequence[int] | None = None,
    argv_for: Callable[[Path], Sequence[str]] | None = None,
    jobs: int = 1,
    chaos: str = "none",
) -> ConformanceResult:
    """Kill and resume at every boundary (default ``1..N``) and score all three properties.

    ``root`` receives a ``golden`` directory and one ``k<boundary>`` directory per kill.
    ``argv_for(workdir)`` builds the child command for an adapter other than the reference.
    ``jobs`` runs that many boundaries at once; results are always ordered by boundary.
    ``chaos`` is a mode from :data:`revenant.chaos.CHAOS_MODES`: ``dup`` and ``timeout``
    reach the children through ``REVENANT_CHAOS``; ``corrupt`` flips a checkpoint bit
    before each resume, and a boundary then passes only if the resume refused it.
    """
    require_sigkill()
    root = Path(root)
    damage = corrupt_checkpoint if damages_checkpoint(chaos) else None
    with _chaos_env(chaos):
        return _sweep(factory, workload, root, mode, boundaries, argv_for, jobs, chaos, damage)


@contextmanager
def _chaos_env(chaos: str) -> Iterator[None]:
    """Expose the mode's injections to this process and the children it spawns."""
    wanted = ",".join(sorted(injections(chaos)))
    saved = os.environ.get(CHAOS_ENV)
    if wanted:
        os.environ[CHAOS_ENV] = wanted
    else:
        os.environ.pop(CHAOS_ENV, None)
    try:
        yield
    finally:
        if saved is None:
            os.environ.pop(CHAOS_ENV, None)
        else:
            os.environ[CHAOS_ENV] = saved


def _sweep(
    factory: AdapterFactory,
    workload: Workload,
    root: Path,
    mode: str,
    boundaries: Sequence[int] | None,
    argv_for: Callable[[Path], Sequence[str]] | None,
    jobs: int,
    chaos: str,
    damage: Callable[[Path], bool] | None,
) -> ConformanceResult:
    golden = golden_run(factory, workload, root / "golden")
    log.info("golden run of %s finished: %d steps", workload.name, len(golden.trace))
    golden_effects = _read_effects(root / "golden")
    golden_probe = factory()
    golden_probe.build(workload, root / "golden")
    golden_states = golden_probe.state_snapshots()
    adapter_name = factory().name
    points = list(boundaries) if boundaries is not None else range(1, len(golden.trace) + 1)
    if jobs < 1:
        raise ValueError("jobs must be at least 1")

    def one(k: int) -> BoundaryResult:
        workdir = root / f"k{k}"
        if workdir.exists() and any(workdir.iterdir()):
            raise ValueError(f"boundary workdir must start empty, got {workdir}")
        argv = argv_for(workdir) if argv_for is not None else None
        started = time.perf_counter()
        run = kill_and_resume(
            factory, workload, workdir, k, mode=mode, argv=argv, damage=damage
        )
        wall = time.perf_counter() - started
        log.info(
            "boundary %d (%s): killed=%s resumed=%s in %.2fs",
            k, mode, run.killed.status.value, run.resumed.status.value, wall,
        )  # fmt: skip
        killed = run.killed.status is ChildStatus.KILLED
        if run.damaged:
            # A refused resume has no trace to compare, so the golden scores stand in for
            # determinism and steps. Effects are real: the run stopped early, so some may
            # not have happened yet, but none may have happened twice.
            return BoundaryResult(
                k,
                mode,
                score_determinism(golden.trace, golden.trace, k),
                replace(score_effects(golden_effects, _read_effects(workdir)), missing=()),
                score_steps(golden.trace, golden.trace),
                detected=run.refused,
                killed=killed,
                wall_seconds=wall,
            )
        return BoundaryResult(
            k,
            mode,
            _name_field(
                score_determinism(golden.trace, run.stitched, k),
                golden_states, run.snapshots, workload.volatile_fields,
            ),
            score_effects(golden_effects, _read_effects(workdir), run.residue),
            score_steps(golden.trace, run.stitched),
            killed=killed,
            resumed=run.resumed.status is ChildStatus.COMPLETED,
            wall_seconds=wall,
            tools=tool_breakdown(workdir),
            attempt_histogram=attempt_histogram(workdir),
        )

    if jobs == 1:
        results = [one(k) for k in points]
    else:
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            results = list(pool.map(one, points))
    return aggregate(adapter_name, workload.name, results, chaos)
