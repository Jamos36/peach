"""Cross-check the 21A release acceptance matrix against the task graph and the progress record.

    python deploy/tools/acceptance_matrix.py          # from the repository root; stdlib only, no ARGUS import

Reads tasks.json, progress.json and docs/validation/release_acceptance.md and reports every inconsistency:

- every task id of tasks.json appears exactly once in the "Task traceability" table, with its owner role, and no
  other id appears;
- the Status cell equals the task's progress.json status ("-" when it has none) and the Verdict follows from it:
  done -> "accepted (local)", review -> "local pass; gated", site_pending -> "site pending", blocked ->
  "blocked", none -> "open";
- every row names at least one local check or a blocker; site_pending, blocked and open rows name a blocker;
- every backticked local check exists: `path::test_name` needs the file and a `def test_name`, a bare path needs
  the file;
- connectors: only PostgreSQL and MySQL may be "verified locally (throwaway server)", and only while the 03D
  progress note says so; every other connector is "unverified";
- every defect id 21A-D<n> named in backend/tests/acceptance is listed under Exceptions, and vice versa;
- the overall status is "locally accepted; site acceptance pending" while any task is site_pending or open.

Exit status 1 when a problem is found (each printed on its own line), else 0.
"""

import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DOC = Path("docs/validation/release_acceptance.md")
VERDICTS = {"done": "accepted (local)", "review": "local pass; gated", "site_pending": "site pending",
            "blocked": "blocked", None: "open"}
LOCALLY_VERIFIED = {"PostgreSQL", "MySQL"}  # 03D: drivers exercised against throwaway local servers
CONNECTOR_VERDICTS = {"verified locally (throwaway server)", "unverified"}
OVERALL_PENDING = "locally accepted; site acceptance pending"
DEFECT = re.compile(r"\b21A-D\d+\b")


def _section(text: str, title: str) -> list[str]:
    """Lines of the `## title` section (up to the next `## ` heading)."""
    out, inside = [], False
    for line in text.splitlines():
        if line.startswith("## "):
            inside = line[3:].strip().lower() == title.lower()
            continue
        if inside:
            out.append(line)
    return out


def _table(lines: list[str]) -> list[list[str]]:
    """Body rows of the first Markdown table in `lines` (header and separator skipped), cells stripped."""
    rows, seen_header = [], False
    for line in lines:
        if not line.startswith("|"):
            if seen_header and rows:
                break
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if not seen_header:
            seen_header = True
            continue
        if all(set(c) <= set("-: ") for c in cells):
            continue
        rows.append(cells)
    return rows


def _refs(cell: str) -> list[str]:
    return re.findall(r"`([^`]+)`", cell)


def _check_ref(repo: Path, ref: str) -> str | None:
    path, _, name = ref.partition("::")
    if not path.startswith(("backend/", "frontend/", "docs/", "deploy/")):
        return None  # not a file reference (command, setting or code literal)
    f = repo / path
    if not f.is_file():
        return f"missing file {path}"
    text = f.read_text(encoding="utf-8")
    if name and not re.search(rf"^(async )?def {re.escape(name)}\(", text, re.MULTILINE):
        return f"missing test {ref}"
    return None


def check(repo: Path = REPO) -> list[str]:
    problems: list[str] = []
    tasks = {t["id"]: t for t in json.loads((repo / "tasks.json").read_text(encoding="utf-8"))}
    progress = json.loads((repo / "progress.json").read_text(encoding="utf-8"))
    doc_path = repo / DOC
    if not doc_path.is_file():
        return [f"missing {DOC}"]
    text = doc_path.read_text(encoding="utf-8")

    # Task traceability ---------------------------------------------------------------------------------------
    rows = _table(_section(text, "Task traceability"))
    if not rows:
        problems.append("no Task traceability table")
    seen: dict[str, int] = {}
    for cells in rows:
        if len(cells) != 6:
            problems.append(f"row needs 6 cells (Task | Owner | Status | Local checks | Blockers | Verdict): "
                            f"{cells[:1]}")
            continue
        tid, owner, status, checks, blockers, verdict = cells
        seen[tid] = seen.get(tid, 0) + 1
        if tid not in tasks:
            problems.append(f"{tid}: not a task in tasks.json")
            continue
        if owner != tasks[tid]["owner"]:
            problems.append(f"{tid}: owner {owner!r} != tasks.json {tasks[tid]['owner']!r}")
        actual = progress.get(tid, {}).get("status")
        if status != (actual or "-"):
            problems.append(f"{tid}: status {status!r} != progress.json {actual or '-'!r}")
        expected = VERDICTS.get(actual)
        if expected is None:
            problems.append(f"{tid}: progress.json status {actual!r} has no verdict rule")
        elif not verdict.startswith(expected):
            problems.append(f"{tid}: verdict {verdict!r} must start with {expected!r} for status {actual or '-'}")
        has_checks, has_blocker = bool(_refs(checks)), blockers not in ("", "-", "none")
        if not (has_checks or has_blocker):
            problems.append(f"{tid}: neither a local check nor a named blocker")
        if actual in ("site_pending", "blocked", None) and not has_blocker:
            problems.append(f"{tid}: {actual or 'open'} task must name its blocker")
        for ref in _refs(checks):
            if (p := _check_ref(repo, ref)) is not None:
                problems.append(f"{tid}: {p}")
    for tid in tasks:
        if seen.get(tid, 0) != 1:
            problems.append(f"{tid}: listed {seen.get(tid, 0)} times in the matrix (need exactly 1)")

    # Connectors ----------------------------------------------------------------------------------------------
    conn_rows = _table(_section(text, "Connectors"))
    if not conn_rows:
        problems.append("no Connectors table")
    note_03d = progress.get("03D", {}).get("note", "")
    for cells in conn_rows:
        if len(cells) < 3:
            problems.append(f"connector row needs at least 3 cells: {cells[:1]}")
            continue
        name, verdict = cells[0], cells[2]
        if verdict not in CONNECTOR_VERDICTS:
            problems.append(f"connector {name}: verdict {verdict!r} not one of {sorted(CONNECTOR_VERDICTS)}")
        elif verdict.startswith("verified"):
            if name not in LOCALLY_VERIFIED:
                problems.append(f"connector {name}: marked verified without local evidence (only "
                                f"{sorted(LOCALLY_VERIFIED)} may be)")
            elif not re.search(rf"\b{name}\b[^;]{{0,80}}?verified locally", note_03d):
                problems.append(f"connector {name}: 03D progress note does not record local verification")
        for ref in _refs(" ".join(cells[3:])):
            if (p := _check_ref(repo, ref)) is not None:
                problems.append(f"connector {name}: {p}")

    # Exceptions ----------------------------------------------------------------------------------------------
    exceptions = "\n".join(_section(text, "Exceptions"))
    listed = set(DEFECT.findall(exceptions))
    named = set()
    for f in sorted((repo / "backend" / "tests" / "acceptance").glob("*.py")):
        named |= set(DEFECT.findall(f.read_text(encoding="utf-8")))
    for d in sorted(named - listed):
        problems.append(f"{d}: named in backend/tests/acceptance but not listed under Exceptions")
    for d in sorted(listed - named):
        problems.append(f"{d}: listed under Exceptions but no acceptance test names it")

    # Overall status ------------------------------------------------------------------------------------------
    m = re.search(r"\*\*Overall status:\s*([^*]+)\*\*", text)
    pending = [t for t in tasks if progress.get(t, {}).get("status") in ("site_pending", "blocked", None)]
    if m is None:
        problems.append("no **Overall status: ...** line")
    elif pending and m.group(1).strip() != OVERALL_PENDING:
        problems.append(f"overall status must be {OVERALL_PENDING!r} while {len(pending)} tasks are site_pending "
                        f"blocked or open")
    return problems


def main(argv: list[str]) -> int:
    repo = Path(argv[1]).resolve() if len(argv) > 1 else REPO
    problems = check(repo)
    for p in problems:
        print(p)
    if not problems:
        print(f"{DOC}: consistent with tasks.json and progress.json")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
