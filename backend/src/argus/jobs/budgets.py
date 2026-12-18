"""Budget revisions (05C): the frozen RunPlan keeps its original budgets and config_hash; later analyst revisions
are rows in `budget_revisions`, and the worker applies the latest one when it starts the job. Spent counters
(`job_usage`) are never touched here."""

import sqlite3

from argus.contracts import Budgets, RunPlan
from argus.inference.scheduler import JobBudget


def latest_revision(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM budget_revisions WHERE job_id = ? ORDER BY revision DESC LIMIT 1",
                        (job_id,)).fetchone()


def effective_budgets(conn: sqlite3.Connection, job_id: str, plan: RunPlan) -> Budgets:
    row = latest_revision(conn, job_id)
    return plan.budgets if row is None else Budgets.model_validate_json(row["budgets_json"])


def effective_plan(conn: sqlite3.Connection, job_id: str, plan: RunPlan) -> RunPlan:
    """The plan with the latest revised budgets (a copy; the stored plan and its hash are unchanged)."""
    row = latest_revision(conn, job_id)
    if row is None:
        return plan
    return plan.model_copy(update={"budgets": Budgets.model_validate_json(row["budgets_json"])})


def job_budget(conn: sqlite3.Connection, job_id: str, plan: RunPlan) -> JobBudget:
    """The 07C inference budget of a job under its latest revision (tokens and model requests)."""
    return JobBudget.from_plan(effective_plan(conn, job_id, plan))
