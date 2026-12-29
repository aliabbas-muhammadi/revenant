"""The sweep must not pass a run it never crashed, resumed or damaged."""

import sys

import pytest

from revenant.adapters.reference import ReferenceAdapter
from revenant.cli import main
from revenant.report import markdown_report, summary_line
from revenant.runner import sweep
from revenant.workloads import get_workload

IGNORES_THE_KILL = """
import os, sys
os.environ.pop("REVENANT_KILL_AT", None)
from revenant.adapters.reference import main
main(sys.argv[1:])
"""
RESUME_CRASHES = """
import sys
from revenant.adapters.reference import main
main(sys.argv[1:])
sys.exit(3)
"""


def _sweep(tmp_path, source):
    def argv(workdir):
        return [sys.executable, "-c", source, "--workload", "linear", "--workdir", str(workdir)]

    return sweep(ReferenceAdapter, get_workload("linear"), tmp_path, boundaries=[4], argv_for=argv)


def test_a_child_that_was_never_killed_fails(tmp_path):
    result = _sweep(tmp_path, IGNORES_THE_KILL)
    assert not result.passed
    assert summary_line(result).startswith("killed at 0/1 boundaries")
    assert "never killed" in markdown_report(result)


def test_a_resume_that_crashes_fails(tmp_path):
    result = _sweep(tmp_path, RESUME_CRASHES)
    assert not result.passed
    assert "resumes that crashed: 1" in summary_line(result)
    assert "resume crashed" in markdown_report(result)


@pytest.mark.parametrize("mode", ["dup", "all"])
def test_duplicated_deliveries_fail_a_runtime_without_a_ledger(mode, capsys):
    code = main(["run", "--adapter", "mutant_noledger", "--workload", "linear",
                 "--kill-at", "9", "--chaos", mode])  # fmt: skip
    assert code == 1
    assert "duplicated: " in capsys.readouterr().out


def test_corrupt_mode_fails_when_there_is_no_checkpoint_to_damage(capsys):
    code = main(["run", "--adapter", "reference_sqlite", "--workload", "linear",
                 "--kill-at", "4", "--chaos", "corrupt"])  # fmt: skip
    assert code == 1
    assert "no checkpoint to damage" in capsys.readouterr().out
