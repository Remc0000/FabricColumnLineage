"""Optional Fabric Graph copy of the lineage, for GQL queries and the Fabric graph explorer.

The graph is a read-only side copy: the app keeps reading its own snapshots, so a missing, stale or failing
graph never affects it. ``publish`` writes the current lineage (the latest run of every scope) to the
``graph_*`` tables, creates the ``lineage_graph`` GraphModel over them when it does not exist yet, and asks
Fabric to reload it.
"""
import base64
import json
import time

from .fabric import API, Fabric
from .tables import INT, STRING, arrow_table, read_rows, runs

GRAPH_MODEL = "lineage_graph"
GRAPH_SCHEMAS: dict[str, dict[str, str]] = {
    "graph_nodes": {"id": STRING, "name": STRING, "dataset": STRING, "kind": STRING, "workspace": STRING,
                    "layer": INT, "evidence": STRING, "run_id": STRING, "scope": STRING, "extracted_at": STRING},
    "graph_edges": {"id": STRING, "source": STRING, "target": STRING, "kind": STRING, "description": STRING,
                    "evidence": STRING, "run_id": STRING},
    "graph_items": {"id": STRING, "name": STRING, "itemType": STRING, "workspace": STRING, "run_id": STRING},
    "graph_item_relations": {"id": STRING, "item": STRING, "depends_on": STRING, "relation": STRING,
                             "source": STRING, "run_id": STRING},
}
REFRESH_JOB = "RefreshGraph"
# The graph reads tables through the lakehouse catalog, which in a schema-enabled lakehouse only lists tables in a schema.
SCHEMA = "dbo"


def current(all_runs: list[dict], tables: dict[str, list[dict]]) -> dict[str, list[dict]]:
    """Latest run per scope; a node or item shared by several scopes is taken from the newest run, and edges
    whose endpoints are not in the graph are left out so the model never holds dangling relationships."""
    latest: dict[str, dict] = {}
    for run in all_runs:
        scope = run.get("scope") or run["run_id"]
        if scope not in latest or (run.get("extracted_at") or "") > (latest[scope].get("extracted_at") or ""):
            latest[scope] = run
    order = sorted(latest.values(), key=lambda r: r.get("extracted_at") or "")
    rank = {run["run_id"]: i for i, run in enumerate(order)}
    meta = {run["run_id"]: run for run in order}

    def newest(rows: list[dict], key) -> dict[str, dict]:
        picked: dict[str, dict] = {}
        for row in rows:
            if row["run_id"] in rank:
                k = key(row)
                if k not in picked or rank[row["run_id"]] > rank[picked[k]["run_id"]]:
                    picked[k] = row
        return picked

    nodes = newest(tables.get("lineage_nodes", []), lambda r: r["id"])
    edges = [e for e in newest(tables.get("lineage_edges", []), lambda r: r["id"]).values()
             if e["source"] in nodes and e["target"] in nodes]
    items = newest(tables.get("lineage_items", []), lambda r: r["id"])
    relations = [{**r, "id": f"{r['item']}->{r['depends_on']}", "relation": r.get("type")}
                 for r in newest(tables.get("lineage_item_relations", []),
                                 lambda r: f"{r['item']}->{r['depends_on']}").values()
                 if r["item"] in items and r["depends_on"] in items]
    return {
        "graph_nodes": [{**n, "name": n.get("label"), "scope": meta[n["run_id"]].get("scope"),
                         "extracted_at": meta[n["run_id"]].get("extracted_at")} for n in nodes.values()],
        "graph_edges": edges,
        "graph_items": [{**i, "itemType": i.get("type")} for i in items.values()],
        "graph_item_relations": relations,
    }


def _path(workspace: str, lakehouse: str, table: str) -> str:
    return f"abfss://{workspace}@onelake.dfs.fabric.microsoft.com/{lakehouse}/Tables/{SCHEMA}/{table}"


def _props(table: str, skip: tuple[str, ...] = ()) -> list[dict]:
    kinds = {STRING: "STRING", INT: "INT"}
    return [{"name": name, "type": kinds[kind]} for name, kind in GRAPH_SCHEMAS[table].items() if name not in skip]


def definition(workspace: str, lakehouse: str) -> dict:
    """GraphModel definition: lineage nodes connected by FLOWS_TO, Fabric items connected by DEPENDS_ON.

    Properties avoid GQL reserved words (label, type), so queries need no backticks."""
    sources = [{"name": table, "type": "DeltaTable", "properties": {"path": _path(workspace, lakehouse, table)}}
               for table in GRAPH_SCHEMAS]
    edge_skip = ("source", "target")
    relation_skip = ("item", "depends_on")
    graph_type = {
        "nodeTypes": [
            {"alias": "LineageNode", "labels": ["LineageNode"], "primaryKeyProperties": ["id"],
             "properties": _props("graph_nodes")},
            {"alias": "FabricItem", "labels": ["FabricItem"], "primaryKeyProperties": ["id"],
             "properties": _props("graph_items")},
        ],
        "edgeTypes": [
            {"alias": "FLOWS_TO", "labels": ["FLOWS_TO"], "sourceNodeType": {"alias": "LineageNode"},
             "destinationNodeType": {"alias": "LineageNode"}, "properties": _props("graph_edges", edge_skip)},
            {"alias": "DEPENDS_ON", "labels": ["DEPENDS_ON"], "sourceNodeType": {"alias": "FabricItem"},
             "destinationNodeType": {"alias": "FabricItem"},
             "properties": _props("graph_item_relations", relation_skip)},
        ],
    }

    def mappings(table: str, skip: tuple[str, ...] = ()) -> list[dict]:
        return [{"propertyName": name, "sourceColumn": name} for name in GRAPH_SCHEMAS[table] if name not in skip]

    graph_definition = {
        "nodeTables": [
            {"id": "LineageNode_graph_nodes", "nodeTypeAlias": "LineageNode", "dataSourceName": "graph_nodes",
             "propertyMappings": mappings("graph_nodes")},
            {"id": "FabricItem_graph_items", "nodeTypeAlias": "FabricItem", "dataSourceName": "graph_items",
             "propertyMappings": mappings("graph_items")},
        ],
        "edgeTables": [
            {"id": "FLOWS_TO_graph_edges", "edgeTypeAlias": "FLOWS_TO", "dataSourceName": "graph_edges",
             "sourceNodeKeyColumns": ["source"], "destinationNodeKeyColumns": ["target"],
             "propertyMappings": mappings("graph_edges", edge_skip)},
            {"id": "DEPENDS_ON_graph_item_relations", "edgeTypeAlias": "DEPENDS_ON",
             "dataSourceName": "graph_item_relations", "sourceNodeKeyColumns": ["item"],
             "destinationNodeKeyColumns": ["depends_on"], "propertyMappings": mappings("graph_item_relations",
                                                                                         relation_skip)},
        ],
    }
    aliases = ["LineageNode", "FabricItem", "FLOWS_TO", "DEPENDS_ON"]
    styling = {"modelLayout": {
        "positions": {"LineageNode": {"x": 0, "y": 0}, "FabricItem": {"x": 400, "y": 0}},
        "styles": {alias: {"size": 30} for alias in aliases}, "pan": {"x": 0, "y": 0}, "zoomLevel": 1}}
    parts = {"dataSources.json": {"dataSources": sources}, "graphDefinition.json": graph_definition,
             "graphType.json": graph_type, "stylingConfiguration.json": styling}
    return {"parts": [{"path": path, "payloadType": "InlineBase64",
                       "payload": base64.b64encode(json.dumps(body).encode("utf-8")).decode()}
                      for path, body in parts.items()]}


def _wait(fabric: Fabric, response, attempts: int = 60):
    if response.status_code != 202:
        return response
    location = response.headers["Location"]
    for _ in range(attempts):
        time.sleep(int(response.headers.get("Retry-After", 5)))
        poll = fabric.request("GET", location)
        status = (poll.json() if poll.content else {}).get("status")
        if status in ("Failed", "Cancelled", "Deduped"):
            raise RuntimeError(f"{location}: {status} {poll.text[:300]}")
        if status in ("Succeeded", "Completed"):
            return poll
    raise TimeoutError(location)


def find_model(fabric: Fabric, workspace: str) -> dict | None:
    models = fabric.get(f"/workspaces/{workspace}/graphModels").get("value", [])
    return next((m for m in models if m["displayName"] == GRAPH_MODEL), None)


def _shape(parts: list[dict]) -> dict:
    """The parts of a definition that matter here, independent of formatting the service adds on save."""
    decoded = {p["path"].removesuffix(".json"): json.loads(base64.b64decode(p["payload"])) for p in parts}
    graph_type = decoded.get("graphType", {})

    def props(entry: dict) -> list:
        return sorted((p["name"], p["type"]) for p in entry.get("properties", []))
    return {
        "sources": sorted((s["name"], s["properties"]["path"]) for s in decoded.get("dataSources", {}).get("dataSources", [])),
        "nodes": sorted((n["alias"], props(n)) for n in graph_type.get("nodeTypes", [])),
        "edges": sorted((e["alias"], e["sourceNodeType"]["alias"], e["destinationNodeType"]["alias"], props(e))
                        for e in graph_type.get("edgeTypes", [])),
        "tables": sorted((t["id"], sorted(m["sourceColumn"] for m in t.get("propertyMappings", [])))
                         for kind in ("nodeTables", "edgeTables")
                         for t in decoded.get("graphDefinition", {}).get(kind, [])),
    }


def sync_definition(fabric: Fabric, workspace: str, lakehouse: str, model_id: str) -> bool:
    """Push the definition again when the stored model differs, e.g. after a property was added here."""
    url = f"{API}/workspaces/{workspace}/graphModels/{model_id}"
    stored = _wait(fabric, fabric.request("POST", f"{url}/getDefinition"))
    if stored.status_code == 202 or not stored.ok:
        return False
    body = stored.json()
    if "definition" not in body:
        result = fabric.request("GET", f"{body.get('resourceLocation') or stored.url.rstrip('/') + '/result'}")
        body = result.json() if result.ok else {}
    wanted = definition(workspace, lakehouse)
    if _shape(body.get("definition", {}).get("parts", [])) == _shape(wanted["parts"]):
        return False
    response = _wait(fabric, fabric.request("POST", f"{url}/updateDefinition", json={"definition": wanted}))
    if not response.ok:
        raise RuntimeError(f"Updating {GRAPH_MODEL} failed: {response.status_code} {response.text[:300]}")
    return True


def ensure_model(fabric: Fabric, workspace: str, lakehouse: str) -> tuple[dict, bool]:
    model = find_model(fabric, workspace)
    if model:
        sync_definition(fabric, workspace, lakehouse, model["id"])
        return model, False
    response = _wait(fabric, fabric.request("POST", f"{API}/workspaces/{workspace}/graphModels", json={
        "displayName": GRAPH_MODEL, "description": "Column lineage (latest run per scope), written by lineage_extractor",
        "definition": definition(workspace, lakehouse)}))
    if not response.ok:
        raise RuntimeError(f"Creating {GRAPH_MODEL} failed: {response.status_code} {response.text[:300]}")
    model = find_model(fabric, workspace)
    if not model:
        raise RuntimeError(f"{GRAPH_MODEL} was created but cannot be listed yet")
    return model, True


def refresh(fabric: Fabric, workspace: str, model_id: str) -> dict:
    """Start a graph reload; the job runs on in Fabric, so the scan does not wait for it."""
    response = fabric.request("POST", f"{API}/workspaces/{workspace}/items/{model_id}/jobs/instances",
                              params={"jobType": REFRESH_JOB})
    if response.status_code not in (200, 202):
        raise RuntimeError(f"Graph refresh failed to start: {response.status_code} {response.text[:300]}")
    return {"job": response.headers.get("Location", "").rsplit("/", 1)[-1]}


def write_tables(rows: dict[str, list[dict]], table_root: str, storage_options: dict) -> dict[str, int]:
    from deltalake import write_deltalake
    for name, table_rows in rows.items():
        write_deltalake(f"{table_root.rstrip('/')}/{SCHEMA}/{name}", arrow_table(table_rows, GRAPH_SCHEMAS[name]),
                        mode="overwrite", schema_mode="overwrite", storage_options=storage_options)
    return {name: len(table_rows) for name, table_rows in rows.items()}


def published(table_root: str, storage_options: dict) -> bool:
    """Whether the graph tables exist, i.e. some scan has opted into the Fabric Graph."""
    from deltalake import DeltaTable
    from deltalake.exceptions import TableNotFoundError
    try:
        DeltaTable(f"{table_root.rstrip('/')}/{SCHEMA}/graph_nodes", storage_options=storage_options)
        return True
    except TableNotFoundError:
        return False


def publish(fabric: Fabric, workspace: str, lakehouse: str, table_root: str, storage_options: dict) -> dict:
    tables = {name: read_rows(name, table_root, storage_options)
              for name in ("lineage_nodes", "lineage_edges", "lineage_items", "lineage_item_relations")}
    counts = write_tables(current(runs(table_root, storage_options), tables), table_root, storage_options)
    model, created = ensure_model(fabric, workspace, lakehouse)
    result = {"model": model["id"], "created": created, "tables": counts}
    try:
        result.update(refresh(fabric, workspace, model["id"]))
    except RuntimeError as error:
        # Creating the model already starts its first load, so a refused reload leaves a usable graph.
        result["refresh"] = f"not started: {error}"
    return result
