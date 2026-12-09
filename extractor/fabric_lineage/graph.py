"""Assemble raw Fabric metadata into the viewer's evidence-backed lineage snapshot."""
import copy
import hashlib
import json
from collections import defaultdict
from pathlib import Path

import sqlglot
import sqlglot.expressions

from . import VERSION
from .dbt import catalog_schema, manifest_lineage, relation
from .fabric import dbt_content, dbt_target
from .logic import logic as transformation
from .powerbi import dax_references, onelake_targets, parse_report, parse_tmdl
from .spark import SparkFlow, parse_notebook
from .pipeline import copies
from .sqlflow import Flow
from .warehouse import batches, scripts


def _sha(paths: list[Path]) -> str:
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(path.as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


class Graph:
    def __init__(self):
        self.nodes: dict[str, dict] = {}
        self.edges: dict[str, dict] = {}
        self.evidence: dict[str, dict] = {}
        self.gaps: list[str] = []

    def add_evidence(self, id: str, label: str, source: str, paths: list[Path], captured: str, details: str):
        self.evidence[id] = {"id": id, "label": label, "source": source, "sha256": _sha(paths),
                             "capturedAt": captured, "details": details}

    def node(self, id: str, label: str, dataset: str, kind: str, evidence: str, workspace: str = ""):
        entry = self.nodes.setdefault(id, {"id": id, "label": label, "dataset": dataset, "kind": kind,
                                           "workspace": workspace, "layer": 0, "evidence": []})
        if evidence not in entry["evidence"]:
            entry["evidence"].append(evidence)

    def edge(self, source: str, target: str, kind: str, evidence: str, description: str, logic: dict | None = None):
        id = f"{source}->{target}"
        entry = self.edges.get(id)
        if entry is None:
            entry = self.edges[id] = {"id": id, "source": source, "target": target, "kind": kind,
                                      "evidence": [evidence], "description": description}
            if logic:
                entry["logic"] = [logic]
            return
        if logic and logic not in entry.setdefault("logic", []):
            entry["logic"].append(logic)
        if evidence not in entry["evidence"]:
            entry["evidence"].append(evidence)
        if kind == "extracted" or (kind == "derived" and entry["kind"] in {"identity", "table"}):
            entry["kind"] = kind
        if description not in entry["description"]:
            entry["description"] += f" {description}"

    def layer(self):
        incoming = defaultdict(list)
        for edge in self.edges.values():
            incoming[edge["target"]].append(edge["source"])
        depth: dict[str, int] = {}

        def visit(node: str, trail: frozenset) -> int:
            if node in depth:
                return depth[node]
            if node in trail:
                self.gaps.append(f"Lineage cycle through {node}; the cycle is drawn but layered arbitrarily")
                return 0
            depth[node] = max((visit(parent, trail | {node}) + 1 for parent in incoming[node]), default=0)
            return depth[node]

        for node in self.nodes:
            self.nodes[node]["layer"] = visit(node, frozenset())


def _table_path(path: str) -> tuple[str, ...]:
    """Parts after Tables/ in a OneLake table path (abfss, /lakehouse/default or relative)."""
    parts = [p for p in path.replace("\\", "/").split("/") if p]
    if "Tables" not in parts:
        return ()
    return tuple(p.lower() for p in parts[parts.index("Tables") + 1:])


class Stores:
    """Captured Lakehouse and Warehouse column metadata, addressable per workspace by display name or by id."""

    def __init__(self, raw: Path, graph: Graph, workspaces: dict[str, str]):
        self.stores: dict[str, dict] = {}
        self.columns: dict[str, dict] = {}
        for path in sorted((raw / "stores").glob("*.json")):
            store = json.loads(path.read_text("utf-8"))
            id, name = store["id"], store["displayName"]
            self.stores[id] = store
            self.columns[id] = catalog_schema(name, store["columns"])[name.lower()]
            evidence = f"columns-{id}"
            graph.add_evidence(evidence, f"{name} {store['label']}", store["source"], [path], store["capturedAt"],
                               f"{len(store['columns'])} physical columns of {store['type']} {name} in workspace "
                               f"{workspaces.get(store['workspace'], store['workspace'])}; no business rows are read.")
            for table_schema, table, column, data_type, *_ in store["columns"]:
                graph.node(_sql_id(id, table_schema, table, column), column, f"{name}.{table_schema}.{table}",
                           f"{store['type'].lower()} column ({data_type})", evidence,
                           workspaces.get(store["workspace"], store["workspace"]))
        self.endpoints = {s["sqlEndpoint"]: id for id, s in self.stores.items() if s.get("sqlEndpoint")}

    def resolve(self, id: str) -> str | None:
        id = (id or "").lower()
        return id if id in self.stores else self.endpoints.get(id)

    def catalogs(self, workspace: str) -> tuple[dict, dict[str, str]]:
        """sqlglot schema with stores of the workspace by name and every store by id, plus catalog -> store id."""
        schema, mapping = {}, {}
        for id, store in self.stores.items():
            schema[id] = copy.deepcopy(self.columns[id])
            mapping[id] = id
            if store["workspace"] == workspace:
                schema[store["displayName"].lower()] = copy.deepcopy(self.columns[id])
                mapping[store["displayName"].lower()] = id
        return schema, mapping


def _emit(graph: Graph, links, mapping: dict[str, str], stores: Stores, evidence: list[str], prefix: str,
          workspace: str, dialect: str):
    """Add column links whose catalogs map to captured stores; derived targets (views) become nodes."""
    resolved = []
    for link in links:
        source, target = mapping.get(link.source[0]), mapping.get(link.target[0])
        if not source or not target:
            missing = link.source if not source else link.target
            graph.gaps.append(f"{prefix}: {'.'.join(missing[:3])} is not a captured Lakehouse or Warehouse table")
            continue
        resolved.append((link, _sql_id(source, *link.source[1:]), _sql_id(target, *link.target[1:]), target))
    for link, _, target_id, store in resolved:
        if target_id not in graph.nodes:
            name = stores.stores[store]["displayName"]
            graph.node(target_id, link.target[3], f"{name}.{link.target[1]}.{link.target[2]}",
                       f"{stores.stores[store]['type'].lower()} derived column", evidence[0], workspace)
    for link, source_id, target_id, _ in resolved:
        if source_id == target_id:
            continue
        if source_id not in graph.nodes:
            graph.gaps.append(f"{prefix}: {'.'.join(link.source)} -> {'.'.join(link.target)} "
                              "references a column missing from the captured metadata")
            continue
        statement = getattr(link, "statement", None) or getattr(link, "model", "")
        language = "pyspark" if statement == "PySpark" else "sql"
        graph.edge(source_id, target_id, "derived", evidence[0], f"{prefix} {statement.split('.')[-1]}",
                   transformation(language, link.transform, f"{prefix} {statement}", dialect))
        for extra in evidence[1:]:
            if extra not in graph.edges[f"{source_id}->{target_id}"]["evidence"]:
                graph.edges[f"{source_id}->{target_id}"]["evidence"].append(extra)


def _view_order(batches: list[tuple[str, str]], catalog: str) -> list[tuple[str, str]]:
    """Order CREATE VIEW batches so views are processed after the views they select from."""
    targets, reads = {}, {}
    for label, sql in batches:
        try:
            node = sqlglot.parse_one(sql, read="tsql")
        except Exception:
            node = None
        target = node.this.this if node is not None and isinstance(node.this, sqlglot.exp.Schema) else \
            (node.this if node is not None else None)
        key = (target.db or "dbo", target.name) if isinstance(target, sqlglot.exp.Table) else (label, "")
        targets[label] = tuple(p.lower() for p in key)
        reads[label] = {((t.db or "dbo").lower(), t.name.lower()) for t in node.find_all(sqlglot.exp.Table)
                        if (t.catalog or catalog).lower() == catalog} if node is not None else set()
    done, ordered, pending = set(), [], list(batches)
    while pending:
        views = {targets[label] for label, _ in pending}
        ready = [b for b in pending if not (reads[b[0]] - {targets[b[0]]}) & views] or pending[:1]
        for batch in ready:
            ordered.append(batch)
            pending.remove(batch)
            done.add(targets[batch[0]])
    return ordered


def build(raw: Path) -> dict:
    capture = json.loads((raw / "capture.json").read_text("utf-8"))
    captured = capture["capturedAt"]
    workspaces = capture["workspaces"]
    scope = capture["scope"]
    items = {item["id"]: item for item in json.loads((raw / "items.json").read_text("utf-8"))}
    bindings = json.loads((raw / "bindings.json").read_text("utf-8")) if (raw / "bindings.json").exists() else []
    graph = Graph()
    graph.gaps += json.loads((raw / "gaps.json").read_text("utf-8")) if (raw / "gaps.json").exists() else []
    graph.add_evidence("fabric-items", "Fabric items and relations (beta)",
                       "GET /v1/workspaces/{id}/items and /items/{id}/relations/upstream|downstream, "
                       f"crawled from {', '.join(s['displayName'] or s['id'] for s in scope)}",
                       [raw / "items.json", *sorted((raw / "relations").glob("*.json"))], captured,
                       "Item-level dependencies from the Fabric REST API; it has no column detail.")
    stores = Stores(raw, graph, workspaces)

    def ws_name(id: str) -> str:
        return workspaces.get(id, id)

    for id, store in stores.stores.items():
        if store["type"] != "Lakehouse" or not store.get("shortcuts"):
            continue
        evidence = f"shortcuts-{id}"
        graph.add_evidence(evidence, f"{store['displayName']} OneLake shortcuts", "Lakehouse shortcuts API",
                           [raw / "stores" / f"{id}.json"], store["capturedAt"],
                           "A shortcut exposes the target Delta table unchanged under a new name.")
        for shortcut in store["shortcuts"]:
            target = shortcut.get("target", {}).get("oneLake")
            local = _table_path(f"{shortcut.get('path', '')}/{shortcut.get('name', '')}")
            if not target or not local:
                continue
            target_store, remote = stores.resolve(target["itemId"]), _table_path(target.get("path", ""))
            if not target_store or not remote:
                continue
            mine, theirs = stores.columns[id], stores.columns[target_store]
            if len(local) == 1 and local[0] in mine and len(remote) == 1:
                pairs = [((local[0], t), (remote[0], t)) for t in mine[local[0]]]
            else:
                pairs = [(local if len(local) == 2 else ("dbo", local[0]), remote if len(remote) == 2 else ("dbo", remote[0]))]
            for (ls, lt), (rs, rt) in pairs:
                for column in mine.get(ls, {}).get(lt, {}):
                    if column in theirs.get(rs, {}).get(rt, {}):
                        graph.edge(_sql_id(target_store, rs, rt, column), _sql_id(id, ls, lt, column), "extracted",
                                   evidence, f"OneLake shortcut {store['displayName']}.{ls}.{lt} -> "
                                   f"{stores.stores[target_store]['displayName']}.{rs}.{rt}")

    for id, store in stores.stores.items():
        root = raw / "definitions" / id
        if store["type"] != "Warehouse" or not root.exists():
            continue
        views, procedures = [], []
        for kind, path in scripts(root):
            label = f"{store['displayName']} {path.parent.parent.name}.{path.stem}"
            if kind == "Views":
                views += [(label, batch) for batch in batches(path.read_text("utf-8-sig"))]
            elif kind == "StoredProcedures":
                procedures += [(label, batch) for batch in batches(path.read_text("utf-8-sig"))]
            elif kind not in {"Tables", "Security"}:
                graph.gaps.append(f"Warehouse {store['displayName']}: {kind} object {path.stem} is not parsed")
        if not views and not procedures:
            continue
        schema, mapping = stores.catalogs(store["workspace"])
        flow = Flow(schema, "tsql", store["displayName"].lower())
        for label, sql in _view_order(views, store["displayName"].lower()) + procedures:
            flow.run(sql, label)
        links, gaps = flow.result()
        evidence = f"warehouse-sql-{id}"
        graph.add_evidence(evidence, f"Warehouse {store['displayName']} views and stored procedures",
                           "Warehouse getDefinition (sqlproj)", [p for _, p in scripts(root)], store["capturedAt"],
                           f"{len(views)} view and {len(procedures)} procedure batches parsed with sqlglot "
                           f"{sqlglot.__version__} (tsql); temp tables collapsed. Dynamic SQL is not followed.")
        graph.gaps += [f"Warehouse {store['displayName']}: {gap}" for gap in gaps]
        _emit(graph, links, mapping, stores, [evidence], "T-SQL", ws_name(store["workspace"]), "tsql")
        for link in links:
            if mapping.get(link.target[0]) == id:
                stores.columns[id].setdefault(link.target[1], {}).setdefault(link.target[2], {}) \
                    .setdefault(link.target[3], "varchar")

    dbt_generated = []
    for job_dir in sorted((raw / "dbt").glob("*")):
        job = items.get(job_dir.name, {"displayName": job_dir.name, "workspaceId": ""})
        content, content_path = dbt_content(raw / "definitions" / job_dir.name)
        binding = dbt_target(content)
        manifest = json.loads((job_dir / "manifest.json").read_text("utf-8"))
        dbt_generated.append(manifest["metadata"]["generated_at"])
        store_id = stores.resolve(binding["artifactId"])
        if not store_id:
            graph.gaps.append(f"dbt job {job['displayName']}: column metadata for target {binding['artifactId']} missing")
            continue
        store = stores.stores[store_id]
        dialect = "tsql" if store["type"] == "Warehouse" else "spark"
        evidence = f"dbt-{job_dir.name}"
        graph.add_evidence(evidence, f"dbt job {job['displayName']}: manifest + compiled SQL",
                           f"OneLake {json.loads((job_dir / 'origin.json').read_text('utf-8'))['name']}",
                           [job_dir / "manifest.json"], captured,
                           f"dbt {manifest['metadata']['dbt_version']} manifest generated "
                           f"{manifest['metadata']['generated_at']}; column lineage parsed with sqlglot "
                           f"{sqlglot.__version__} ({dialect} dialect).")
        binding_evidence = f"dbt-binding-{job_dir.name}"
        graph.add_evidence(binding_evidence, f"dbt job {job['displayName']} target {store['type'].lower()}",
                           f"DataBuildToolJob getDefinition {content_path.name}",
                           [content_path], captured,
                           f"Profile binds dbt to {store['type']} {store['displayName']} in workspace "
                           f"{ws_name(store['workspace'])} (schema {binding.get('schema', content['profile'].get('schema', '?'))}).")
        schema, mapping = stores.catalogs(store["workspace"])
        known = {(c, s, t) for c, schemas in schema.items() for s, tables in schemas.items() for t in tables}
        for missing in sorted({relation(node) for node in [*manifest["nodes"].values(), *manifest["sources"].values()]
                               if node.get("resource_type") in {"model", "seed", "snapshot", "source"}
                               and relation(node) not in known}):
            graph.gaps.append(f"dbt relation {'.'.join(missing)} is not present in the captured column metadata")
        links, gaps = manifest_lineage(manifest, schema, dialect)
        graph.gaps += [f"dbt {gap}" for gap in gaps]
        _emit(graph, links, mapping, stores, [evidence, binding_evidence], "dbt", ws_name(store["workspace"]), dialect)

    for id, item in items.items():
        path = raw / "definitions" / id / "notebook-content.py"
        if item["type"] != "Notebook" or not path.exists():
            continue
        notebook = parse_notebook(path.read_text("utf-8"))
        lakehouse = notebook.lakehouse
        default = stores.resolve(lakehouse.get("default_lakehouse", ""))
        if not default:
            graph.gaps.append(f"Notebook {item['displayName']}: no captured default lakehouse; "
                              "relative table names cannot be resolved")
        home = stores.stores[default]["workspace"] if default else item["workspaceId"]
        schema, mapping = stores.catalogs(home)
        catalog = stores.stores[default]["displayName"].lower() if default else ""
        names = {(s["workspace"], s["displayName"].lower()): sid for sid, s in stores.stores.items()}

        def resolve_path(location: str, default=default, catalog=catalog):
            parts = _table_path(location)
            if not parts:
                return None
            store_id = default
            if location.startswith("abfss://"):
                host = location.split("://", 1)[1]
                ws_part, _, rest = host.partition("@")
                item_part = rest.split("/", 2)[1] if rest.count("/") >= 1 else ""
                ws_id = ws_part.lower() if ws_part.lower() in workspaces else next(
                    (w for w, n in workspaces.items() if (n or "").lower() == ws_part.lower()), ws_part.lower())
                item_name = item_part.lower().rsplit(".", 1)[0] if "." in item_part else item_part.lower()
                store_id = stores.resolve(item_name) or names.get((ws_id, item_name))
            if not store_id:
                return None
            key_catalog = catalog if store_id == default else store_id
            return (key_catalog, *(parts if len(parts) == 2 else ("dbo", parts[0])))

        evidence = f"notebook-{id}"
        flow = Flow(schema, "spark", catalog)
        SparkFlow(flow, resolve_path, f"Notebook {item['displayName']}").run(notebook)
        links, gaps = flow.result()
        graph.add_evidence(evidence, f"Notebook {item['displayName']} (PySpark / Spark SQL)",
                           "Notebook getDefinition notebook-content.py", [path], captured,
                           "DataFrame reads, transformations and writes parsed statically from the notebook source; "
                           "code is not executed and dynamic names become gaps.")
        graph.gaps += gaps
        _emit(graph, links, mapping, stores, [evidence], "Spark", ws_name(item["workspaceId"]), "spark")

    for id, item in items.items():
        path = raw / "definitions" / id / "pipeline-content.json"
        if item["type"] != "DataPipeline" or not path.exists():
            continue
        evidence = f"pipeline-{id}"
        graph.add_evidence(evidence, f"Pipeline {item['displayName']} Copy activities",
                           "DataPipeline getDefinition pipeline-content.json", [path], captured,
                           "Copy activity source, sink and translator mappings; without explicit mappings Copy "
                           "maps columns by name, so only columns present on both sides are linked.")
        for activity in copies(json.loads(path.read_text("utf-8") or "{}"), item["workspaceId"]):
            prefix = f"Pipeline {item['displayName']} / {activity.name}"
            graph.gaps += [f"{prefix}: {gap}" for gap in activity.gaps]
            if not activity.source or not activity.sink:
                continue
            ends = [(stores.resolve(e.item), e) for e in (activity.source, activity.sink)]
            if not all(store for store, _ in ends):
                graph.gaps.append(f"{prefix}: source or sink store metadata was not captured")
                continue
            (source_store, source), (sink_store, sink) = ends
            source_cols = stores.columns[source_store].get(source.schema, {}).get(source.table, {})
            sink_cols = stores.columns[sink_store].get(sink.schema, {}).get(sink.table, {})
            pairs = activity.mappings or [(c, c) for c in source_cols if c in sink_cols]
            how = "explicit mapping" if activity.mappings else "name-based default mapping"
            for source_col, sink_col in pairs:
                if source_col not in source_cols or sink_col not in sink_cols:
                    graph.gaps.append(f"{prefix}: mapping {source_col} -> {sink_col} references an uncaptured column")
                    continue
                graph.edge(_sql_id(source_store, source.schema, source.table, source_col),
                           _sql_id(sink_store, sink.schema, sink.table, sink_col), "derived", evidence,
                           f"{prefix} Copy ({how})")

    reports = [item for item in items.values() if item["type"] == "Report"]
    for model_id, model_item in ((id, item) for id, item in items.items() if item["type"] == "SemanticModel"):
        root = raw / "definitions" / model_id / "definition"
        files = sorted(root.rglob("*.tmdl"))
        if not files:
            graph.gaps.append(f"Semantic model {model_item['displayName']}: no TMDL definition captured")
            continue
        model = parse_tmdl([path.read_text("utf-8") for path in files])
        evidence = f"tmdl-{model_id}"
        workspace = ws_name(model_item["workspaceId"])
        graph.add_evidence(evidence, f"Semantic model {model_item['displayName']} (TMDL)",
                           "SemanticModel getDefinition", files, captured,
                           "Direct Lake entity partitions, sourceColumn mappings and DAX measures.")
        name = model_item["displayName"]
        targets = {key: stores.resolve(value[1]) for key, value in onelake_targets(model).items()}
        for table in model.tables.values():
            dataset = f"{name} model / {table.name}"
            source_table = None
            for partition in table.partitions:
                if partition.mode == "directLake" and partition.kind == "entity":
                    target = targets.get(partition.expression_source)
                    if target:
                        source_table = (target, partition.schema, partition.entity)
                    else:
                        graph.gaps.append(f"{name}.{table.name}: Direct Lake source "
                                          f"'{partition.expression_source}' is outside the captured stores")
                else:
                    graph.gaps.append(f"{name}.{table.name}: {partition.mode or 'unknown'} "
                                      f"{partition.kind or ''} partition is not parsed (only Direct Lake entities)")
            for column, source_column in table.columns.items():
                node = _pbi_id(model_id, table.name, column)
                graph.node(node, column, dataset, "model column", evidence, workspace)
                if not source_column:
                    graph.gaps.append(f"{name}.{table.name}[{column}]: calculated column without sourceColumn")
                elif source_table:
                    upstream = _sql_id(source_table[0], source_table[1], source_table[2], source_column)
                    if upstream in graph.nodes:
                        graph.edge(upstream, node, "extracted", evidence,
                                   f"Direct Lake sourceColumn {source_table[1]}.{source_table[2]}.{source_column}")
                    else:
                        graph.gaps.append(f"{name}.{table.name}[{column}]: source column "
                                          f"{source_table[1]}.{source_table[2]}.{source_column} not found in captured metadata")
            for measure in table.measures:
                graph.node(_pbi_id(model_id, table.name, measure), measure, dataset, "DAX measure", evidence, workspace)
        for table in model.tables.values():
            for measure, expression in table.measures.items():
                node = _pbi_id(model_id, table.name, measure)
                dax = transformation("dax", f"{measure} =\n{expression.strip()}", f"Measure {table.name}[{measure}]")
                references, unresolved = dax_references(expression, model, table.name)
                for ref in unresolved:
                    graph.gaps.append(f"{name}.{table.name}[{measure}]: unresolved DAX reference {ref}")
                for ref in references:
                    if ref.kind == "table":
                        upstream = f"pbi:{model_id}:{ref.table}"
                        graph.node(upstream, f"{ref.table} (all rows)", f"{name} model / {ref.table}",
                                   "model table", evidence, workspace)
                        source = next((p for p in model.tables[ref.table].partitions if p.kind == "entity"), None)
                        target = targets.get(source.expression_source) if source else None
                        if source and target:
                            for column in stores.columns.get(target, {}).get(source.schema.lower(), {}) \
                                    .get(source.entity.lower(), {}):
                                graph.edge(_sql_id(target, source.schema, source.entity, column), upstream,
                                           "table", evidence,
                                           f"Direct Lake table {source.schema}.{source.entity} (row count, not a column)")
                        graph.edge(upstream, node, "table", evidence, f"DAX measure {measure}", dax)
                    else:
                        graph.edge(_pbi_id(model_id, ref.table, ref.name), node, "derived", evidence,
                                   f"DAX measure {measure}", dax)

        for report in reports:
            report_root = raw / "definitions" / report["id"]
            parsed = parse_report(report_root)
            if parsed.model_id != model_id:
                continue
            evidence = f"pbir-{report['id']}"
            report_ws = ws_name(report["workspaceId"])
            graph.add_evidence(evidence, f"Report {report['displayName']} (PBIR)", "Report getDefinition?format=PBIR",
                               [p for p in report_root.rglob("*") if p.is_file() and p.suffix in {".json", ".pbir"}
                                and "StaticResources" not in p.parts], captured,
                               "Visual field projections, filters and sorts bound to the semantic model.")
            report_node = f"report:{report['id']}"
            graph.node(report_node, report["displayName"], "Power BI report", "report", evidence, report_ws)
            for page, page_name in parsed.pages.items():
                page_node = f"{report_node}:{page}"
                graph.node(page_node, page_name, report["displayName"], "report page", evidence, report_ws)
                graph.edge(page_node, report_node, "extracted", evidence, "Page in report definition")
            for visual in parsed.visuals:
                if not visual.fields:
                    continue
                visual_node = f"{report_node}:{visual.page}:{visual.id}"
                graph.node(visual_node, visual.title, f"{report['displayName']} / {parsed.pages[visual.page]}",
                           f"{visual.visual_type} visual", evidence, report_ws)
                graph.edge(visual_node, f"{report_node}:{visual.page}", "extracted", evidence, "Visual on page")
                for use in visual.fields:
                    found = model.find(use.entity, use.name)
                    if not found:
                        graph.gaps.append(f"Report {report['displayName']}: visual '{visual.title}' "
                                          f"uses unknown field {use.entity}[{use.name}]")
                        continue
                    graph.edge(_pbi_id(model_id, found[1], use.name), visual_node, "extracted", evidence,
                               f"PBIR {use.role} field {use.entity}[{use.name}]")

    item_relations = _item_relations(raw, items, bindings, workspaces)
    _prune(graph)
    graph.layer()
    scope_names = [s["displayName"] or s["id"] for s in scope]
    snapshot = {
        "version": 2,
        "extractedAt": captured,
        "dbtGeneratedAt": max(dbt_generated, default=""),
        "workspace": ", ".join(scope_names),
        "scope": scope,
        "config": capture.get("config"),
        "workspaces": [{"id": id, "displayName": name} for id, name in sorted(workspaces.items(), key=lambda w: w[1] or "")],
        "extractorVersion": f"fabric-lineage {VERSION} + sqlglot {sqlglot.__version__}",
        "reports": len(reports),
        "nodes": sorted(graph.nodes.values(), key=lambda node: (node["layer"], node["dataset"], node["label"])),
        "edges": sorted(graph.edges.values(), key=lambda edge: edge["id"]),
        "evidence": sorted(graph.evidence.values(), key=lambda entry: entry["id"]),
        "gaps": sorted(set(graph.gaps)) + [
            "SQL join, WHERE and GROUP BY predicates influence rows but are not column lineage; they are not drawn.",
            "DAX parsing resolves direct Table[Column], [Measure] and table-function references only; "
            "it does not evaluate calculation groups, USERELATIONSHIP or dynamic expressions.",
            "The Fabric relations API (beta) is item-level only and reports no relations for "
            "DataBuildToolJob or ApacheAirflowJob items; dbt, notebook and shortcut bindings come from item definitions.",
        ],
        **item_relations,
    }
    return snapshot


def _item_relations(raw: Path, items: dict, bindings: list[dict], workspaces: dict[str, str]) -> dict:
    relations = {}
    for path in sorted((raw / "relations").glob("*.json")):
        for direction in json.loads(path.read_text("utf-8")).values():
            for relation in direction.get("relations", []):
                key = (relation["itemId"].lower(), relation["dependentOnItemId"].lower())
                relations[key] = {"item": key[0], "dependsOn": key[1],
                                  "type": relation.get("relationType", "Unknown"), "source": "Fabric relations API (beta)"}
    for binding in bindings:
        relations.setdefault((binding["item"], binding["dependsOn"]), binding)
    known = {id.lower(): item for id, item in items.items()}
    return {
        "items": [{"id": id, "name": item["displayName"], "type": item["type"],
                   "workspace": workspaces.get(item["workspaceId"], item["workspaceId"])}
                  for id, item in sorted(known.items(), key=lambda entry: (entry[1]["type"], entry[1]["displayName"]))],
        "itemRelations": sorted((rel for rel in relations.values()
                                 if rel["item"].lower() in known and rel["dependsOn"].lower() in known),
                                key=lambda rel: (rel["item"], rel["dependsOn"])),
    }

def _prune(graph: Graph):
    """Drop physical columns that are not connected to anything; they add no lineage."""
    connected = {edge["source"] for edge in graph.edges.values()} | {edge["target"] for edge in graph.edges.values()}
    for node in [id for id in graph.nodes if id not in connected]:
        del graph.nodes[node]
    used = {"fabric-items"} | {ev for item in [*graph.nodes.values(), *graph.edges.values()]
                               for ev in item["evidence"]}
    for evidence in [id for id in graph.evidence if id not in used]:
        del graph.evidence[evidence]


def _sql_id(lakehouse: str, schema: str, table: str, column: str) -> str:
    return f"sql:{lakehouse.lower()}:{schema.lower()}.{table.lower()}.{column.lower()}"


def _pbi_id(model: str, table: str, name: str) -> str:
    return f"pbi:{model}:{table}[{name}]"


def write(snapshot: dict, output: Path):
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")
