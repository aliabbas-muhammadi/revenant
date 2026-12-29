"""Per-boundary and aggregate conformance results."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import Enum

from revenant.chaos import damages_checkpoint
from revenant.scoring import DeterminismScore, EffectsScore, StepsScore


class Verdict(Enum):
    """Overall outcome. Unconfirmed effects soften a pass but never hide."""

    PASS = "PASS"
    PASS_WITH_UNCONFIRMED = "PASS_WITH_UNCONFIRMED"
    FAIL = "FAIL"


@dataclass(frozen=True)
class BoundaryResult:
    """Scores for one kill boundary."""

    boundary: int
    mode: str
    determinism: DeterminismScore
    effects: EffectsScore
    steps: StepsScore
    #: Chaos damage injected before the resume: ``None`` none, ``True`` the runtime
    #: refused the damaged state with a named error, ``False`` it carried on regardless.
    detected: bool | None = None
    #: Whether the child really died by SIGKILL. A sweep that never killed proves nothing.
    killed: bool = True
    #: Whether the resume exited cleanly. Not judged when chaos damaged the state.
    resumed: bool = True
    #: Wall time of this boundary's kill and resume. Volatile: excluded from equality.
    wall_seconds: float | None = field(default=None, compare=False)
    #: Per tool: ``attempts`` (None when the runtime keeps no ledger) and ``effects`` seen.
    tools: dict[str, dict[str, int | None]] = field(default_factory=dict)
    #: Committed effects grouped by how many attempts each took (``{attempts: effects}``).
    attempt_histogram: dict[int, int] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        if not self.killed:
            return False
        if self.detected is not None:
            return self.detected and self.effects.passed
        properties = (self.determinism, self.effects, self.steps)
        return self.resumed and all(p.passed for p in properties)


@dataclass(frozen=True)
class ConformanceResult:
    """All boundary results for one adapter and workload."""

    adapter: str
    workload: str
    boundaries: tuple[BoundaryResult, ...]
    chaos: str = "none"

    def __post_init__(self) -> None:
        if not isinstance(self.boundaries, tuple):
            object.__setattr__(self, "boundaries", tuple(self.boundaries))

    @property
    def total(self) -> int:
        return len(self.boundaries)

    @property
    def kills(self) -> int:
        """Boundaries where the child really died by SIGKILL."""
        return sum(1 for b in self.boundaries if b.killed)

    @property
    def failed_resumes(self) -> int:
        """Undamaged boundaries whose resume did not exit cleanly."""
        return sum(1 for b in self.boundaries if not b.resumed)

    @property
    def compared(self) -> tuple[BoundaryResult, ...]:
        """Boundaries whose resume was compared with the golden run (nothing damaged)."""
        return tuple(b for b in self.boundaries if b.detected is None)

    @property
    def identical_resumes(self) -> int:
        return sum(1 for b in self.compared if b.determinism.passed)

    @property
    def effects_once(self) -> int:
        """Effects that happened exactly once, taken from the worst boundary."""
        return min((b.effects.once for b in self.compared), default=0)

    @property
    def duplicated(self) -> int:
        return sum(len(b.effects.duplicated) for b in self.boundaries)

    @property
    def unconfirmed(self) -> int:
        return sum(len(b.effects.unconfirmed) for b in self.boundaries)

    @property
    def lost_or_phantom(self) -> int:
        return sum(len(b.steps.lost) + len(b.steps.phantom) for b in self.boundaries)

    @property
    def damaged(self) -> int:
        """Boundaries where chaos damaged the durable state before the resume."""
        return sum(1 for b in self.boundaries if b.detected is not None)

    @property
    def refused(self) -> int:
        """Damaged boundaries where the runtime refused to resume."""
        return sum(1 for b in self.boundaries if b.detected)

    @property
    def nothing_damaged(self) -> bool:
        """The chaos mode promised damage but found no checkpoint it could corrupt."""
        return damages_checkpoint(self.chaos) and not self.damaged

    @property
    def passed(self) -> bool:
        # A sweep with no boundaries killed nothing, so it has shown nothing.
        return (
            bool(self.boundaries)
            and not self.nothing_damaged
            and all(b.passed for b in self.boundaries)
        )

    @property
    def verdict(self) -> Verdict:
        """FAIL on any failed property; otherwise PASS, or PASS_WITH_UNCONFIRMED on residue."""
        if not self.passed:
            return Verdict.FAIL
        return Verdict.PASS_WITH_UNCONFIRMED if self.unconfirmed else Verdict.PASS

    def failing(self) -> tuple[int, ...]:
        """Boundaries that failed any property, in order."""
        return tuple(b.boundary for b in self.boundaries if not b.passed)


def aggregate(
    adapter: str, workload: str, results: Sequence[BoundaryResult], chaos: str = "none"
) -> ConformanceResult:
    """Build a result with boundaries sorted so ordering is deterministic."""
    return ConformanceResult(
        adapter, workload, tuple(sorted(results, key=lambda r: r.boundary)), chaos
    )
