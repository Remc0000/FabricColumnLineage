"""Column-level lineage for dbt models, parsed from executed compiled SQL with sqlglot."""
from dataclasses import dataclass

from sqlglot import exp, parse_one
from sqlglot.lineage import lineage

from .logic import lineage_code


@dataclass(frozen=True)
class ColumnLink:
    model: str
    source: tuple[str, str, str]
    target: tuple[str, str, str]
    transform: str


def relation(node: dict) -> tuple[str, str, str]:
    return (node["database"].lower(), node["schema"].lower(),
            (node.get("alias") or node.get("identifier") or node["name"]).lower())


def catalog_schema(database: str, columns: list[list]) -> dict:
    schema: dict = {database.lower(): {}}
    for table_schema, table, column, data_type, *_ in columns:
        schema[database.lower()].setdefault(table_schema.lower(), {}) \
            .setdefault(table.lower(), {})[column.lower()] = data_type
    return schema


def output_columns(sql: str, target: tuple[str, str, str], schema: dict, dialect: str) -> list[str]:
    database, schema_name, table = target
    known = schema.get(database, {}).get(schema_name, {}).get(table)
    if known:
        return list(known)
    select = parse_one(sql, read=dialect).find(exp.Select)
    return [projection.alias_or_name for projection in select.expressions
            if not isinstance(projection, exp.Star) and projection.alias_or_name]


def model_lineage(node: dict, schema: dict, dialect: str = "spark") -> tuple[list[ColumnLink], list[str]]:
    target = relation(node)
    sql = node.get("compiled_code") or node.get("compiled_sql")
    if not sql:
        return [], [f"{node['unique_id']}: manifest has no compiled SQL; run dbt before extracting"]
    links, gaps = [], []
    for column in output_columns(sql, target, schema, dialect):
        try:
            root = lineage(column, sql, schema=schema, dialect=dialect)
        except Exception as error:  # sqlglot raises several error types for unsupported SQL
            gaps.append(f"{target[1]}.{target[2]}.{column}: sqlglot could not resolve ({error})")
            continue
        transform = lineage_code(root, dialect)
        leaves = [item for item in root.walk() if not item.downstream]
        found = False
        for leaf in leaves:
            if not isinstance(leaf.source, exp.Table):
                continue
            table = leaf.source
            source = ((table.catalog or target[0]).lower(), (table.db or target[1]).lower(),
                      table.name.lower())
            links.append(ColumnLink(node["unique_id"], (*source, leaf.name.split(".")[-1].lower()),
                                    (*target, column.lower()), transform))
            found = True
        if not found:
            gaps.append(f"{target[1]}.{target[2]}.{column}: no upstream column (literal or unresolved)")
    return links, gaps


def manifest_lineage(manifest: dict, schema: dict, dialect: str = "spark") -> tuple[list[ColumnLink], list[str]]:
    links, gaps = [], []
    for node in manifest["nodes"].values():
        if node.get("resource_type") in {"model", "snapshot"} and \
                node.get("config", {}).get("materialized") != "ephemeral":
            found, missing = model_lineage(node, schema, dialect)
            links += found
            gaps += missing
    return sorted(set(links), key=lambda link: (link.target, link.source)), gaps
