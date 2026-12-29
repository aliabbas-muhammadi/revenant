"""Human-readable renderings of a :class:`~revenant.conformance.ConformanceResult`."""

from __future__ import annotations

from revenant.conformance import ConformanceResult


def summary_line(result: ConformanceResult, planned: int | None = None) -> str:
    """The headline line from DESIGN.md.

    ``planned`` is the number of boundaries the sweep set out to kill at; it
    defaults to the number actually scored. Resumes and effects cover only
    boundaries compared with the golden run, not those where chaos damaged the
    checkpoint. Duplicated and lost/phantom counts appear only when non-zero, so a
    clean pass keeps the canonical shape.
    """
    total = result.total
    parts = [
        f"killed at {result.kills}/{planned if planned is not None else total} boundaries",
    ]
    if result.compared or not total:
        parts.append(f"resumes: {result.identical_resumes}/{len(result.compared)} identical")
        parts.append(f"effects: {result.effects_once} once each")
    if result.failed_resumes:
        parts.append(f"resumes that crashed: {result.failed_resumes}")
    if result.duplicated:
        parts.append(f"duplicated: {result.duplicated}")
    if result.lost_or_phantom:
        parts.append(f"lost/phantom steps: {result.lost_or_phantom}")
    parts.append(f"unconfirmed: {result.unconfirmed}")
    if result.chaos != "none":
        parts.append(f"chaos: {result.chaos}")
        if result.damaged:
            parts.append(f"damage refused: {result.refused}/{result.damaged}")
        elif result.nothing_damaged:
            parts.append("no checkpoint to damage")
    parts.append(f"verdict: {result.verdict.value}")
    return " · ".join(parts)


def markdown_report(result: ConformanceResult, planned: int | None = None) -> str:
    """A heading, the summary line and one table row per boundary."""
    return markdown_from_dict(report_dict(result, planned, versions={}))


REPORT_SCHEMA_VERSION = 1


def _installed(dist: str) -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version(dist)
    except PackageNotFoundError:
        return "unknown"


def versions_header(adapter: str | None = None) -> dict[str, str]:
    """Library and platform versions; durability behaviour changes across releases.

    Adapters built on a third-party runtime add that runtime's version, since its
    checkpointing behaviour is what the report is really about.
    """
    import platform
    import sys

    from revenant import __version__

    header = {
        "python": sys.version.split()[0],
        "revenant": __version__,
        "platform": platform.platform(),
    }
    if adapter == "langgraph_sqlite":
        header["langgraph"] = _installed("langgraph")
        header["langgraph-checkpoint-sqlite"] = _installed("langgraph-checkpoint-sqlite")
    return header


def report_dict(
    result: ConformanceResult,
    planned: int | None = None,
    versions: dict[str, str] | None = None,
) -> dict[str, object]:
    """The full report as plain data, ready for ``json.dumps``."""
    boundaries: list[dict[str, object]] = [
        {
            "boundary": b.boundary,
            "mode": b.mode,
            "passed": b.passed,
            "determinism": {
                "passed": b.determinism.passed,
                "first_divergent_step": b.determinism.first_divergent_step,
                "final_state_matches": b.determinism.final_state_matches,
                "detail": b.determinism.detail,
            },
            "effects": {
                "once": b.effects.once,
                "duplicated": list(b.effects.duplicated),
                "missing": list(b.effects.missing),
                "unexpected": list(b.effects.unexpected),
                "unconfirmed": list(b.effects.unconfirmed),
            },
            "steps": {"lost": list(b.steps.lost), "phantom": list(b.steps.phantom)},
        }
        for b in result.boundaries
    ]
    for entry, b in zip(boundaries, result.boundaries, strict=True):
        # Additive keys: present only when the crash or the resume went wrong.
        if not b.killed:
            entry["killed"] = False
        if not b.resumed:
            entry["resumed"] = False
        if b.wall_seconds is not None:
            entry["wall_seconds"] = round(b.wall_seconds, 3)
        if b.attempt_histogram:
            entry["attempt_histogram"] = {str(n): c for n, c in b.attempt_histogram.items()}
        if b.tools:
            # Additive key: absent when a boundary recorded no tool activity.
            entry["tools"] = {name: dict(counts) for name, counts in b.tools.items()}
    data: dict[str, object] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "versions": versions if versions is not None else versions_header(result.adapter),
        "adapter": result.adapter,
        "workload": result.workload,
        "verdict": result.verdict.value,
        "summary": summary_line(result, planned),
        "boundaries": boundaries,
    }
    if result.chaos != "none":
        # Additive keys: reports of plain runs keep their original shape.
        data["chaos"] = result.chaos
        for entry, b in zip(boundaries, result.boundaries, strict=True):
            if b.detected is not None:
                entry["detected"] = b.detected
    return data


def json_report(
    result: ConformanceResult,
    planned: int | None = None,
    versions: dict[str, str] | None = None,
) -> str:
    """Stable JSON text: sorted keys, two-space indent, trailing newline."""
    import json

    return json.dumps(report_dict(result, planned, versions), indent=2, sort_keys=True) + "\n"


def markdown_from_dict(data: dict[str, object]) -> str:
    """Render the markdown report from a parsed JSON report (see :func:`report_dict`)."""
    chaos = data.get("chaos")
    lines = [
        f"# {data['adapter']} · {data['workload']}",
        "",
        str(data["summary"]),
        "",
        "| boundary | mode | resume | effects once | duplicated | missing | unconfirmed "
        "| lost | phantom |" + (" chaos | damage |" if chaos else "") + " result |",
        "|---:|---|---|---:|---:|---:|---:|---:|---:|" + ("---|---|" if chaos else "") + "---|",
    ]
    for b in data["boundaries"]:  # type: ignore[attr-defined]
        det, eff, steps = b["determinism"], b["effects"], b["steps"]
        if det["passed"]:
            resume = "identical"
        elif det["first_divergent_step"] is not None:
            resume = f"diverged at step {det['first_divergent_step']}"
        else:
            resume = "final state differs"
        if b.get("resumed") is False:
            resume = "resume crashed"
        if b.get("killed") is False:
            resume = "never killed"
        extra = ""
        if chaos:
            detected = b.get("detected")
            damage = "-" if detected is None else ("refused" if detected else "NOT detected")
            extra = f"| {chaos} | {damage} "
            if detected and b.get("killed") is not False:
                resume = "refused (damage detected)"
        lines.append(
            f"| {b['boundary']} | {b['mode']} | {resume} | {eff['once']} "
            f"| {len(eff['duplicated'])} | {len(eff['missing'])} | {len(eff['unconfirmed'])} "
            f"| {len(steps['lost'])} | {len(steps['phantom'])} {extra}"
            f"| {'pass' if b['passed'] else 'FAIL'} |"
        )
    histogram = _total_histogram(data["boundaries"])  # type: ignore[arg-type]
    if histogram:
        lines += ["", "## Attempts per effect", "", "| attempts | effects |", "|---:|---:|"]
        lines += [f"| {n} | {histogram[n]} |" for n in sorted(histogram)]
    return "\n".join(lines) + "\n"


def _total_histogram(boundaries: list[dict[str, object]]) -> dict[int, int]:
    """Sum the per-boundary attempt histograms across a whole sweep."""
    total: dict[int, int] = {}
    for b in boundaries:
        raw = b.get("attempt_histogram") or {}
        for n, count in raw.items():  # type: ignore[attr-defined]
            total[int(n)] = total.get(int(n), 0) + int(count)
    return total
