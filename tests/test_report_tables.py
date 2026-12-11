"""The reports of HW 4 and of the course project: every number in their tables comes from a file.

`REPORT-hw4.md` (plan Task 39.1) and `REPORT-Course-Project.md` (step 40).

A table of the report has a last column `From` with one or more repository paths in backticks.
Every number in the row's other cells, the first (the row's name) excepted, must occur as a whole
number in one of those files: `0.93` does not match `0.9301` and `38` does not match `38.2`, so a
table shows the file's value as it is, and the prose rounds. When a row names as many files as it
has value cells, each cell is checked against its own file, in order (before / after cannot be
swapped). What this does not check: that a number is the value of its column rather than another
field of the file (a small integer such as 0 or 1 occurs almost anywhere), and the prose.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
# the number of sourced tables each report has: a table that loses its `From` column fails
MIN_SOURCED = {"REPORT-hw4.md": 5, "REPORT-Course-Project.md": 7}
REPORTS = [ROOT / name for name in MIN_SOURCED]
NUMBER = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?")


def tables(text: str) -> list[list[list[str]]]:
    """The Markdown tables of the text, each a list of rows of cells (the separator row dropped)."""
    found, current = [], []
    for line in text.splitlines():
        if line.startswith("|"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if not all(re.fullmatch(r":?-{3,}:?", c) for c in cells):
                current.append(cells)
        elif current:
            found.append(current)
            current = []
    if current:
        found.append(current)
    return found


def numbers(cell: str) -> list[str]:
    return [n.replace(",", "") for n in NUMBER.findall(cell)]


def occurs(number: str, text: str) -> bool:
    return re.search(rf"(?<![\d.]){re.escape(number)}(?!\d|\.\d)", text) is not None


def sourced_tables(report: Path) -> list[list[list[str]]]:
    return [t for t in tables(report.read_text(encoding="utf-8")) if t[0][-1] == "From"]


@pytest.mark.parametrize("report", REPORTS, ids=lambda p: p.name)
def test_the_report_has_its_sourced_tables(report):
    assert report.exists()
    # HW 4: benchmark, cost, before / after, guardrails, the outage; the course project: the
    # best-practice count, the agent runs and their mean, the HW 2 gate, the guardrails, the
    # end-to-end scenario, cost and latency
    assert len(sourced_tables(report)) >= MIN_SOURCED[report.name]


@pytest.mark.parametrize("report", REPORTS, ids=lambda p: p.name)
def test_every_number_in_a_table_occurs_in_the_file_its_row_names(report):
    missing = []
    for table in sourced_tables(report):
        for row in table[1:]:
            paths = re.findall(r"`([^`]+)`", row[-1])
            texts = []
            for p in paths:
                path = ROOT / p
                assert path.is_file(), (
                    f"{p} (named in the row {row[0]!r}) is not a file"
                )
                texts.append(path.read_text(encoding="utf-8"))
            cells = row[1:-1]
            paired = len(texts) == len(cells) > 1
            for i, cell in enumerate(cells):
                own = [texts[i]] if paired else texts
                for n in numbers(cell):
                    if not own or not any(occurs(n, t) for t in own):
                        where = [paths[i]] if paired else paths
                        missing.append(f"{row[0]!r}: {n} not in {where}")
    assert not missing, "\n".join(missing)


def test_the_check_itself_tells_a_rounded_number_from_the_files():
    assert occurs("0.9301", '"cost_per_1000_usd": 0.9301')
    assert not occurs("0.93", '"cost_per_1000_usd": 0.9301')
    assert not occurs("301", '"cost_per_1000_usd": 0.9301')
    assert numbers("$0.9301 · 4,232 / 829") == ["0.9301", "4232", "829"]
    # an integer is not the integer part of a decimal: 38 is not in 38.2
    assert not occurs("38", '"seconds": 38.2')
    assert occurs("38", '"seconds": 38, "n": 2')
    assert occurs("38", "38.")  # a full stop after a number in prose is not a decimal
