"""Flatten lineage snapshots into Delta tables for the app and the graph model; one run per scan, keyed by run_id."""
import json

STRING, INT = "string", "int64"

SCHEMAS: dict[str, dict[str, str]] = {
    "lineage_runs": {"run_id": STRING, "extracted_at": STRING, "dbt_generated_at": STRING, "workspace": STRING,
                     "scope": STRING, "workspaces": STRING, "extractor_version": STRING, "reports": INT,
                     "nodes": INT, "edges": INT, "gaps": INT, "config": STRING},
    "lineage_nodes": {"run_id": STRING, "id": STRING, "label": STRING, "dataset": STRING, "kind": STRING,
                      "workspace": STRING, "layer": INT, "evidence": STRING},
    "lineage_edges": {"run_id": STRING, "id": STRING, "source": STRING, "target": STRING, "kind": STRING,
                      "description": STRING, "evidence": STRING},
    "lineage_evidence": {"run_id": STRING, "id": STRING, "label": STRING, "source": STRING, "sha256": STRING,
                         "captured_at": STRING, "details": STRING},
    "lineage_gaps": {"run_id": STRING, "ordinal": INT, "text": STRING},
    "lineage_items": {"run_id": STRING, "id": STRING, "name": STRING, "type": STRING, "workspace": STRING},
    "lineage_item_relations": {"run_id": STRING, "item": STRING, "depends_on": STRING, "type": STRING,
                               "source": STRING},
}


def scope_key(snapshot: dict) -> str:
    return json.dumps(sorted(s["id"] for s in snapshot.get("scope", [])))


def to_tables(snapshot: dict, run_id: str) -> dict[str, list[dict]]:
    """Rows per table; list values are stored as JSON strings."""
    def text(value):
        return value if isinstance(value, str) or value is None else json.dumps(value)

    tables = {
        "lineage_runs": [{
            "extracted_at": snapshot["extractedAt"], "dbt_generated_at": snapshot["dbtGeneratedAt"],
            "workspace": snapshot["workspace"], "scope": scope_key(snapshot),
            "workspaces": json.dumps(snapshot.get("workspaces", [])),
            "extractor_version": snapshot["extractorVersion"], "reports": snapshot["reports"],
            "nodes": len(snapshot["nodes"]), "edges": len(snapshot["edges"]), "gaps": len(snapshot["gaps"]),
            "config": json.dumps(snapshot["config"], sort_keys=True) if snapshot.get("config") else None}],
        "lineage_nodes": [{**{k: node.get(k, "") for k in ("id", "label", "dataset", "kind", "workspace", "layer")},
                           "evidence": text(node["evidence"])} for node in snapshot["nodes"]],
        "lineage_edges": [{**{k: edge[k] for k in ("id", "source", "target", "kind", "description")},
                           "evidence": text(edge["evidence"])} for edge in snapshot["edges"]],
        "lineage_evidence": [{"id": ev["id"], "label": ev["label"], "source": ev["source"],
                              "sha256": text(ev.get("sha256")), "captured_at": ev.get("capturedAt"),
                              "details": text(ev.get("details"))} for ev in snapshot["evidence"]],
        "lineage_gaps": [{"ordinal": i, "text": gap} for i, gap in enumerate(snapshot["gaps"], 1)],
        "lineage_items": [{k: item.get(k, "") for k in ("id", "name", "type", "workspace")}
                          for item in snapshot["items"]],
        "lineage_item_relations": [{"item": rel["item"], "depends_on": rel["dependsOn"], "type": rel["type"],
                                    "source": rel["source"]} for rel in snapshot["itemRelations"]],
    }
    return {name: [{"run_id": run_id, **row} for row in rows] for name, rows in tables.items()}


def _sql_string(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


SUPPORT_SCHEMAS: dict[str, dict[str, str]] = {
    "lineage_health": {"checked_at": STRING, "run_id": STRING, "item": STRING, "name": STRING, "type": STRING,
                       "workspace": STRING, "status": STRING, "current_name": STRING, "detail": STRING},
    "lineage_activity": {"id": STRING, "action": STRING, "started_at": STRING, "finished_at": STRING,
                         "status": STRING, "summary": STRING},
}


def arrow_table(rows: list[dict], columns: dict[str, str]):
    """Typed Arrow table built column by column; non-string values in string columns are stored as JSON.
    Fabric's Python runtime pyarrow rejects `Table.from_pylist` for these rows, so it is not used."""
    import pyarrow as pa

    def cell(value, kind):
        if value is None or kind != STRING or isinstance(value, str):
            return value
        return json.dumps(value, default=str)

    schema = pa.schema([(column, getattr(pa, kind)()) for column, kind in columns.items()])
    return pa.Table.from_arrays([pa.array([cell(row.get(f.name), columns[f.name]) for row in rows], type=f.type)
                                 for f in schema], schema=schema)


def write_rows(name: str, rows: list[dict], table_root: str, storage_options: dict, mode: str = "append") -> int:
    """Write rows to one of the support tables (health findings, activity log)."""
    from deltalake import write_deltalake
    table = arrow_table(rows, SUPPORT_SCHEMAS[name])
    write_deltalake(f"{table_root.rstrip('/')}/{name}", table, mode=mode,
                    schema_mode="overwrite" if mode == "overwrite" else "merge", storage_options=storage_options)
    return len(rows)


def read_rows(name: str, table_root: str, storage_options: dict) -> list[dict]:
    from deltalake import DeltaTable
    from deltalake.exceptions import TableNotFoundError
    try:
        return DeltaTable(f"{table_root.rstrip('/')}/{name}", storage_options=storage_options) \
            .to_pyarrow_table().to_pylist()
    except TableNotFoundError:
        return []


def runs(table_root: str, storage_options: dict) -> list[dict]:
    return read_rows("lineage_runs", table_root, storage_options)


def delete_runs(run_ids: list[str], table_root: str, storage_options: dict) -> dict[str, int]:
    """Delete every row of the given runs from all lineage tables."""
    from deltalake import DeltaTable
    from deltalake.exceptions import TableNotFoundError
    if not run_ids:
        return {}
    predicate = f"run_id IN ({', '.join(_sql_string(r) for r in run_ids)})"
    deleted = {}
    for name in [*SCHEMAS, "lineage_health"]:
        try:
            table = DeltaTable(f"{table_root.rstrip('/')}/{name}", storage_options=storage_options)
        except TableNotFoundError:
            continue
        if "run_id" not in {field.name for field in table.schema().fields}:
            continue
        deleted[name] = table.delete(predicate).get("num_deleted_rows", 0)
    return deleted


def optimize(table_root: str, storage_options: dict, vacuum_hours: int = 168) -> dict[str, dict]:
    """Compact small files and vacuum files older than the retention window in every lineage table."""
    from deltalake import DeltaTable
    from deltalake.exceptions import TableNotFoundError
    result = {}
    for name in [*SCHEMAS, *SUPPORT_SCHEMAS]:
        try:
            table = DeltaTable(f"{table_root.rstrip('/')}/{name}", storage_options=storage_options)
        except TableNotFoundError:
            continue
        compacted = table.optimize.compact()
        removed = table.vacuum(retention_hours=vacuum_hours, dry_run=False,
                               enforce_retention_duration=vacuum_hours >= 168)
        result[name] = {"filesAdded": compacted.get("numFilesAdded", 0),
                        "filesRemoved": compacted.get("numFilesRemoved", 0), "vacuumed": len(removed)}
    return result


def write_delta(snapshot: dict, run_id: str, table_root: str, storage_options: dict,
                replace_scope: bool = True) -> dict[str, int]:
    """Append the run to each lineage table; by default earlier runs of the same scope are removed first."""
    from deltalake import write_deltalake

    if replace_scope:
        previous = [r["run_id"] for r in runs(table_root, storage_options)
                    if r.get("scope") == scope_key(snapshot) and r.get("run_id") != run_id]
        delete_runs(previous, table_root, storage_options)
    counts = {}
    for name, rows in to_tables(snapshot, run_id).items():
        table = arrow_table(rows, SCHEMAS[name])
        write_deltalake(f"{table_root.rstrip('/')}/{name}", table, mode="append",
                        schema_mode="merge", storage_options=storage_options)
        counts[name] = len(rows)
    return counts
