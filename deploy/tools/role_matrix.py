"""Print the role x permission matrix seeded by the database migrations, as Markdown.

    python deploy/tools/role_matrix.py            # from the repository root; stdlib only, no ARGUS import

Applies every backend/src/argus/db/migrations/NNNN_*.sql in order to an in-memory SQLite database and reads
`roles` and `role_permissions`. The matrix in docs/ops/security_configuration.md is this script's output;
backend/tests/test_ops_build.py fails when the two differ.
"""

import sqlite3
import sys
from pathlib import Path

MIGRATIONS = Path(__file__).resolve().parents[2] / "backend" / "src" / "argus" / "db" / "migrations"


def seeded_grants(migrations: Path = MIGRATIONS) -> tuple[list[str], dict[str, set[str]]]:
    """(roles in seed order, permission -> roles holding it) after all migrations."""
    conn = sqlite3.connect(":memory:")
    try:
        for script in sorted(migrations.glob("[0-9][0-9][0-9][0-9]_*.sql")):
            conn.executescript(script.read_text(encoding="utf-8"))
        roles = [r[0] for r in conn.execute("SELECT name FROM roles ORDER BY rowid")]
        grants: dict[str, set[str]] = {}
        for role, permission in conn.execute("SELECT role, permission FROM role_permissions"):
            grants.setdefault(permission, set()).add(role)
        return roles, grants
    finally:
        conn.close()


def markdown(roles: list[str], grants: dict[str, set[str]]) -> str:
    lines = ["| Permission | " + " | ".join(f"`{r}`" for r in roles) + " |",
             "|---|" + "---|" * len(roles)]
    for permission in sorted(grants):
        cells = ("yes" if r in grants[permission] else "" for r in roles)
        lines.append(f"| `{permission}` | " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    sys.stdout.write(markdown(*seeded_grants()))
