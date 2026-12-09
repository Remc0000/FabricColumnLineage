"""Assemble raw Fabric metadata into the viewer's evidence-backed lineage snapshot."""
import hashlib
import json
from collections import defaultdict
from pathlib import Path

import sqlglot

from . import VERSION
from .dbt import catalog_schema, manifest_lineage, relation
from .powerbi import dax_references, onelake_targets, parse_report, parse_tmdl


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

    def node(self, id: str, label: str, dataset: str, kind: str, evidence: str):
        entry = self.nodes.setdefault(id, {"id": id, "label": label, "dataset": dataset,
                                           "kind": kind, "layer": 0, "evidence": []})
        if evidence not in entry["evidence"]:
            entry["evidence"].append(evidence)

    def edge(self, source: str, target: str, kind: str, evidence: str, description: str):
        id = f"{source}->{target}"
        entry = self.edges.get(id)
        if entry is None:
            self.edges[id] = {"id": id, "source": source, "target": target, "kind": kind,
                              "evidence": [evidence], "description": description}
            return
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
                raise ValueError(f"Lineage cycle through {node}")
            depth[node] = max((visit(parent, trail | {node}) + 1 for parent in incoming[node]), default=0)
            return depth[node]

        for node in self.nodes:
            self.nodes[node]["layer"] = visit(node, frozenset())


def build(raw: Path) -> dict:
    capture = json.loads((raw / "capture.json").read_text("utf-8"))
    captured = capture["capturedAt"]
    workspace = capture["workspace"]
    items = {item["id"]: item for item in json.loads((raw / "items.json").read_text("utf-8"))}
    graph = Graph()
    graph.add_evidence("fabric-items", "Fabric items and relations (beta)",
                       f"GET /v1/workspaces/{workspace['id']}/items and /items/{{id}}/relations/upstream|downstream",
                       [raw / "items.json", *sorted((raw / "relations").glob("*.json"))], captured,
                       "Item-level dependencies from the Fabric REST API; it has no column detail.")

    lakehouse_names: dict[str, str] = {}
    sql_schema: dict[str, dict] = {}
    sql_tables: dict[tuple[str, str, str], str] = {}
    for sql_file in sorted((raw / "sql").glob("*.json")):
        sql = json.loads(sql_file.read_text("utf-8"))
        lakehouse, name = sql["lakehouse"], sql["displayName"]
        lakehouse_names[lakehouse] = name
        sql_schema[name.lower()] = catalog_schema(name, sql["columns"])[name.lower()]
        evidence = f"sql-{lakehouse}"
        graph.add_evidence(evidence, f"{name} SQL analytics endpoint columns",
                           "INFORMATION_SCHEMA.COLUMNS (metadata only)", [sql_file], sql["capturedAt"],
                           f"{len(sql['columns'])} physical columns; no business rows are read.")
        for table_schema, table, column, data_type, *_ in sql["columns"]:
            sql_tables[(name.lower(), table_schema.lower(), table.lower())] = lakehouse
            graph.node(_sql_id(lakehouse, table_schema, table, column), column,
                       f"{name}.{table_schema}.{table}", f"lakehouse column ({data_type})", evidence)

    dbt_generated = []
    for job_dir in sorted((raw / "dbt").glob("*")):
        job = items.get(job_dir.name, {"displayName": job_dir.name})
        content = json.loads((raw / "definitions" / job_dir.name / "dbt-content.json").read_text("utf-8"))
        binding = content["profile"]["connectionSettings"]["properties"]["typeProperties"]
        manifest = json.loads((job_dir / "manifest.json").read_text("utf-8"))
        dbt_generated.append(manifest["metadata"]["generated_at"])
        evidence = f"dbt-{job_dir.name}"
        graph.add_evidence(evidence, f"dbt job {job['displayName']}: manifest + compiled SQL",
                           f"OneLake {json.loads((job_dir / 'origin.json').read_text('utf-8'))['name']}",
                           [job_dir / "manifest.json"], captured,
                           f"dbt {manifest['metadata']['dbt_version']} manifest generated "
                           f"{manifest['metadata']['generated_at']}; column lineage parsed with sqlglot "
                           f"{sqlglot.__version__} (spark dialect).")
        binding_evidence = f"dbt-binding-{job_dir.name}"
        graph.add_evidence(binding_evidence, f"dbt job {job['displayName']} target lakehouse",
                           "DataBuildToolJob getDefinition dbt-content.json",
                           [raw / "definitions" / job_dir.name / "dbt-content.json"], captured,
                           f"Profile binds dbt to lakehouse {binding['artifactId']} "
                           f"(schema {binding.get('schema', content['profile'].get('schema', '?'))}).")
        lakehouse = binding["artifactId"].lower()
        database = lakehouse_names.get(lakehouse)
        if not database:
            graph.gaps.append(f"dbt job {job['displayName']}: SQL metadata for lakehouse {lakehouse} missing")
            continue
        missing_relations = {relation(node) for node in [*manifest["nodes"].values(), *manifest["sources"].values()]
                             if node.get("resource_type") in {"model", "seed", "snapshot", "source"}
                             and relation(node) not in sql_tables}
        for missing in sorted(missing_relations):
            graph.gaps.append(f"dbt relation {'.'.join(missing)} is not present in the SQL endpoint")
        links, gaps = manifest_lineage(manifest, {database.lower(): sql_schema[database.lower()]})
        graph.gaps += [f"dbt {gap}" for gap in gaps]
        for link in links:
            source, target = _sql_id(lakehouse, *link.source[1:]), _sql_id(lakehouse, *link.target[1:])
            if source not in graph.nodes or target not in graph.nodes:
                graph.gaps.append(f"dbt {link.model}: {'.'.join(link.source)} -> {'.'.join(link.target)} "
                                  "references a column missing from the SQL endpoint")
                continue
            graph.edge(source, target, "derived", evidence,
                       f"dbt {link.model.split('.')[-1]}: {link.transform}")
            graph.edges[f"{source}->{target}"]["evidence"].append(binding_evidence)

    reports = [item for item in items.values() if item["type"] == "Report"]
    for model_id, model_item in ((id, item) for id, item in items.items() if item["type"] == "SemanticModel"):
        root = raw / "definitions" / model_id / "definition"
        files = sorted(root.rglob("*.tmdl"))
        if not files:
            graph.gaps.append(f"Semantic model {model_item['displayName']}: no TMDL definition captured")
            continue
        model = parse_tmdl([path.read_text("utf-8") for path in files])
        evidence = f"tmdl-{model_id}"
        graph.add_evidence(evidence, f"Semantic model {model_item['displayName']} (TMDL)",
                           "SemanticModel getDefinition", files, captured,
                           "Direct Lake entity partitions, sourceColumn mappings and DAX measures.")
        name = model_item["displayName"]
        targets = onelake_targets(model)
        for table in model.tables.values():
            dataset = f"{name} model / {table.name}"
            source_table = None
            for partition in table.partitions:
                if partition.mode == "directLake" and partition.kind == "entity":
                    target = targets.get(partition.expression_source)
                    if target and target[1] in lakehouse_names:
                        source_table = (target[1], partition.schema, partition.entity)
                    else:
                        graph.gaps.append(f"{name}.{table.name}: Direct Lake source "
                                          f"'{partition.expression_source}' is outside the captured lakehouses")
                else:
                    graph.gaps.append(f"{name}.{table.name}: {partition.mode or 'unknown'} "
                                      f"{partition.kind or ''} partition is not parsed (only Direct Lake entities)")
            for column, source_column in table.columns.items():
                node = _pbi_id(model_id, table.name, column)
                graph.node(node, column, dataset, "model column", evidence)
                if not source_column:
                    graph.gaps.append(f"{name}.{table.name}[{column}]: calculated column without sourceColumn")
                elif source_table:
                    upstream = _sql_id(source_table[0], source_table[1], source_table[2], source_column)
                    if upstream in graph.nodes:
                        graph.edge(upstream, node, "extracted", evidence,
                                   f"Direct Lake sourceColumn {source_table[1]}.{source_table[2]}.{source_column}")
                    else:
                        graph.gaps.append(f"{name}.{table.name}[{column}]: source column "
                                          f"{source_table[1]}.{source_table[2]}.{source_column} not found in SQL metadata")
            for measure in table.measures:
                graph.node(_pbi_id(model_id, table.name, measure), measure, dataset, "DAX measure", evidence)
        for table in model.tables.values():
            for measure, expression in table.measures.items():
                node = _pbi_id(model_id, table.name, measure)
                references, unresolved = dax_references(expression, model, table.name)
                for ref in unresolved:
                    graph.gaps.append(f"{name}.{table.name}[{measure}]: unresolved DAX reference {ref}")
                for ref in references:
                    if ref.kind == "table":
                        upstream = f"pbi:{model_id}:{ref.table}"
                        graph.node(upstream, f"{ref.table} (all rows)", f"{name} model / {ref.table}",
                                   "model table", evidence)
                        source = next((p for p in model.tables[ref.table].partitions if p.kind == "entity"), None)
                        target = targets.get(source.expression_source) if source else None
                        if source and target:
                            for column in sql_schema.get(lakehouse_names.get(target[1], "").lower(), {}) \
                                    .get(source.schema.lower(), {}).get(source.entity.lower(), {}):
                                graph.edge(_sql_id(target[1], source.schema, source.entity, column), upstream,
                                           "table", evidence,
                                           f"Direct Lake table {source.schema}.{source.entity} (row count, not a column)")
                        graph.edge(upstream, node, "table", evidence, f"DAX: {expression}")
                    else:
                        graph.edge(_pbi_id(model_id, ref.table, ref.name), node, "derived", evidence,
                                   f"DAX: {expression}")

        for report in reports:
            report_root = raw / "definitions" / report["id"]
            parsed = parse_report(report_root)
            if parsed.model_id != model_id:
                continue
            evidence = f"pbir-{report['id']}"
            graph.add_evidence(evidence, f"Report {report['displayName']} (PBIR)", "Report getDefinition?format=PBIR",
                               [p for p in report_root.rglob("*") if p.is_file() and p.suffix in {".json", ".pbir"}
                                and "StaticResources" not in p.parts], captured,
                               "Visual field projections, filters and sorts bound to the semantic model.")
            report_node = f"report:{report['id']}"
            graph.node(report_node, report["displayName"], "Power BI report", "report", evidence)
            for page, page_name in parsed.pages.items():
                page_node = f"{report_node}:{page}"
                graph.node(page_node, page_name, report["displayName"], "report page", evidence)
                graph.edge(page_node, report_node, "extracted", evidence, "Page in report definition")
            for visual in parsed.visuals:
                if not visual.fields:
                    continue
                visual_node = f"{report_node}:{visual.page}:{visual.id}"
                graph.node(visual_node, visual.title, f"{report['displayName']} / {parsed.pages[visual.page]}",
                           f"{visual.visual_type} visual", evidence)
                graph.edge(visual_node, f"{report_node}:{visual.page}", "extracted", evidence, "Visual on page")
                for use in visual.fields:
                    found = model.find(use.entity, use.name)
                    if not found:
                        graph.gaps.append(f"Report {report['displayName']}: visual '{visual.title}' "
                                          f"uses unknown field {use.entity}[{use.name}]")
                        continue
                    graph.edge(_pbi_id(model_id, found[1], use.name), visual_node, "extracted", evidence,
                               f"PBIR {use.role} field {use.entity}[{use.name}]")

    item_relations = _item_relations(raw, items, graph)
    _prune(graph)
    graph.layer()
    snapshot = {
        "version": 1,
        "extractedAt": captured,
        "dbtGeneratedAt": max(dbt_generated, default=""),
        "workspace": workspace["displayName"],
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
            "DataBuildToolJob or ApacheAirflowJob items; the dbt-to-lakehouse binding comes from the job definition.",
        ],
        **item_relations,
    }
    return snapshot


def _item_relations(raw: Path, items: dict, graph: Graph) -> dict:
    relations = {}
    for path in sorted((raw / "relations").glob("*.json")):
        for direction in json.loads(path.read_text("utf-8")).values():
            for relation in direction.get("relations", []):
                key = (relation["itemId"], relation["dependentOnItemId"])
                relations[key] = {"item": relation["itemId"], "dependsOn": relation["dependentOnItemId"],
                                  "type": relation.get("relationType", "Unknown"), "source": "Fabric relations API (beta)"}
    for job_dir in sorted((raw / "dbt").glob("*")):
        content = json.loads((raw / "definitions" / job_dir.name / "dbt-content.json").read_text("utf-8"))
        lakehouse = content["profile"]["connectionSettings"]["properties"]["typeProperties"]["artifactId"].lower()
        relations[(job_dir.name, lakehouse)] = {"item": job_dir.name, "dependsOn": lakehouse,
                                                "type": "dbt target", "source": "dbt job definition"}
    known = {id.lower(): item for id, item in items.items()}
    return {
        "items": [{"id": id, "name": item["displayName"], "type": item["type"]}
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
