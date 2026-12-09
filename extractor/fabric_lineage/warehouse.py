"""Read a Warehouse getDefinition (sqlproj) export: table columns, views and stored procedures."""
import re
from pathlib import Path

import sqlglot
from sqlglot import exp

GO = re.compile(r"^\s*GO\s*;?\s*$", re.I | re.M)


def batches(text: str) -> list[str]:
    return [batch.strip() for batch in GO.split(text) if batch.strip()]


def scripts(root: Path) -> list[tuple[str, Path]]:
    """(kind, file) for every .sql object in the export; kind is the parent folder (Tables, Views, ...)."""
    return [(path.parent.name, path) for path in sorted(root.rglob("*.sql"))]


def table_columns(root: Path) -> tuple[list[list], list[str]]:
    """[schema, table, column, type, ordinal] rows parsed from CREATE TABLE DDL (metadata only)."""
    rows, gaps = [], []
    for kind, path in scripts(root):
        if kind != "Tables":
            continue
        for batch in batches(path.read_text("utf-8-sig")):
            try:
                statement = sqlglot.parse_one(batch, read="tsql")
            except Exception as error:
                gaps.append(f"{path.name}: CREATE TABLE could not be parsed ({str(error).splitlines()[0][:120]})")
                continue
            if not isinstance(statement, exp.Create) or not isinstance(statement.this, exp.Schema):
                continue
            table = statement.this.this
            columns = [c for c in statement.this.expressions if isinstance(c, exp.ColumnDef)]
            rows += [[table.db or "dbo", table.name, column.name,
                      (column.args["kind"].this.name.lower() if column.args.get("kind") else "unknown"), position]
                     for position, column in enumerate(columns, 1)]
    return rows, gaps
