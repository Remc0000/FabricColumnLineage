import json
import tempfile
import unittest
from pathlib import Path

from fabric_lineage.dbt import catalog_schema, model_lineage
from fabric_lineage.powerbi import dax_references, parse_report, parse_tmdl

COLUMNS = [
    ["seed", "orders", "order_id", "int", 1], ["seed", "orders", "quantity", "int", 2],
    ["seed", "products", "product_id", "int", 1], ["seed", "products", "unit_price", "decimal", 2],
    ["dbo", "stg_orders", "order_id", "int", 1], ["dbo", "stg_orders", "quantity", "int", 2],
    ["dbo", "dim_product", "product_id", "int", 1], ["dbo", "dim_product", "unit_price", "decimal", 2],
    ["dbo", "fct_sales", "order_id", "int", 1], ["dbo", "fct_sales", "sales_amount", "decimal", 2],
]
SCHEMA = catalog_schema("lh", COLUMNS)

TMDL = """table Sales
\tlineageTag: x

\tmeasure 'Total Sales' = SUM('Sales'[Sales Amount])
\t\tformatString: #,##0.00

\tmeasure 'Order Count' = COUNTROWS('Sales')

\tmeasure Ratio =
\t\t\tDIVIDE([Total Sales], [Order Count]) // "Sales"[Ignored]
\t\tformatString: 0.0

\tcolumn 'Sales Amount'
\t\tdataType: decimal
\t\tsourceColumn: sales_amount

\tpartition Sales = entity
\t\tmode: directLake
\t\tsource
\t\t\tentityName: fct_sales
\t\t\tschemaName: dbo
\t\t\texpressionSource: 'DirectLake - Sales'
"""
EXPRESSIONS = """expression 'DirectLake - Sales' =
\t\tlet
\t\t    Source = AzureStorage.DataLake("https://onelake.dfs.fabric.microsoft.com/b05f2032-2681-4d02-9043-74db3dbc7806/7d9a2119-8189-4c4d-9d89-397c9d75031f")
\t\tin Source
\tlineageTag: y
"""


class DbtTests(unittest.TestCase):
    def test_expands_star_and_multi_source_expression(self):
        star = {"unique_id": "model.p.dim_product", "database": "lh", "schema": "dbo", "alias": "dim_product",
                "compiled_code": "select * from `lh`.`seed`.products"}
        links, gaps = model_lineage(star, SCHEMA)
        self.assertEqual(gaps, [])
        self.assertIn((("lh", "seed", "products", "unit_price"), ("lh", "dbo", "dim_product", "unit_price")),
                      {(link.source, link.target) for link in links})
        fact = {"unique_id": "model.p.fct_sales", "database": "lh", "schema": "dbo", "alias": "fct_sales",
                "compiled_code": "select o.order_id, cast(o.quantity*p.unit_price as decimal(18,2)) sales_amount "
                                 "from `lh`.`dbo`.stg_orders o join `lh`.`dbo`.dim_product p on o.order_id=p.product_id"}
        links, _ = model_lineage(fact, SCHEMA)
        sources = {link.source for link in links if link.target[3] == "sales_amount"}
        self.assertEqual(sources, {("lh", "dbo", "stg_orders", "quantity"), ("lh", "dbo", "dim_product", "unit_price")})
        self.assertNotIn(("lh", "dbo", "dim_product", "product_id"), {link.source for link in links})


class PowerBiTests(unittest.TestCase):
    def setUp(self):
        self.model = parse_tmdl([TMDL, EXPRESSIONS])

    def test_tmdl_columns_measures_and_partition(self):
        sales = self.model.tables["Sales"]
        self.assertEqual(sales.columns, {"Sales Amount": "sales_amount"})
        self.assertEqual(sales.measures["Total Sales"], "SUM('Sales'[Sales Amount])")
        self.assertIn("DIVIDE", sales.measures["Ratio"])
        partition = sales.partitions[0]
        self.assertEqual((partition.mode, partition.kind, partition.schema, partition.entity),
                         ("directLake", "entity", "dbo", "fct_sales"))
        self.assertIn("onelake", self.model.expressions["DirectLake - Sales"])

    def test_dax_references(self):
        refs, unresolved = dax_references(self.model.tables["Sales"].measures["Ratio"], self.model, "Sales")
        self.assertEqual({(r.name, r.kind) for r in refs}, {("Total Sales", "measure"), ("Order Count", "measure")})
        self.assertEqual(unresolved, [])
        refs, _ = dax_references("COUNTROWS('Sales')", self.model, "Sales")
        self.assertEqual([(r.table, r.kind) for r in refs], [("Sales", "table")])

    def test_pbir_fields_including_filter_aliases(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "definition.pbir").write_text(json.dumps({"datasetReference": {"byConnection": {
                "connectionString": "Data Source=x;semanticmodelid=EB8B2013-3232-455E-839C-20A33911BA01"}}}))
            visual_dir = root / "definition" / "pages" / "p1" / "visuals" / "v1"
            visual_dir.mkdir(parents=True)
            (visual_dir.parent.parent / "page.json").write_text(json.dumps({"name": "p1", "displayName": "Overview"}))
            (visual_dir / "visual.json").write_text(json.dumps({
                "name": "v1",
                "visual": {"visualType": "barChart",
                           "visualContainerObjects": {"title": [{"properties": {"text": {"expr": {"Literal": {"Value": "'Sales by customer'"}}}}}]},
                           "query": {"queryState": {"Y": {"projections": [{"field": {"Measure": {
                               "Expression": {"SourceRef": {"Entity": "Sales"}}, "Property": "Total Sales"}}}]}}}},
                "filterConfig": {"filters": [{"filter": {"From": [{"Name": "c", "Entity": "Customer"}],
                                                         "Where": [{"Condition": {"In": {"Expressions": [{"Column": {
                                                             "Expression": {"SourceRef": {"Source": "c"}}, "Property": "Segment"}}]}}}]}}]},
            }))
            report = parse_report(root)
        self.assertEqual(report.model_id, "eb8b2013-3232-455e-839c-20a33911ba01")
        self.assertEqual(report.pages, {"p1": "Overview"})
        visual = report.visuals[0]
        self.assertEqual(visual.title, "Sales by customer")
        self.assertEqual({(f.entity, f.name, f.role) for f in visual.fields},
                         {("Sales", "Total Sales", "Y"), ("Customer", "Segment", "filter")})


class TableTests(unittest.TestCase):
    def test_delta_types_use_sql_endpoint_names(self):
        from fabric_lineage.fabric import sql_type
        self.assertEqual([sql_type(t) for t in ("string", "integer", "long", "decimal(10,2)", "date", "timestamp")],
                         ["varchar", "int", "bigint", "decimal", "date", "datetime2"])

    def test_snapshot_flattens_to_lineage_tables(self):
        from fabric_lineage.tables import SCHEMAS, to_tables
        snapshot = {
            "extractedAt": "2025-01-01T00:00:00+00:00", "dbtGeneratedAt": "", "workspace": "W",
            "extractorVersion": "v", "reports": 1,
            "nodes": [{"id": "a", "label": "A", "dataset": "d", "kind": "k", "layer": 0, "evidence": ["e1"]}],
            "edges": [{"id": "a>b", "source": "a", "target": "b", "kind": "extracted", "description": "x",
                       "evidence": ["e1", "e2"]}],
            "evidence": [{"id": "e1", "label": "L", "source": "S", "sha256": {"f": "h"}, "capturedAt": "t",
                          "details": "d"}],
            "gaps": ["g1", "g2"], "items": [{"id": "i", "name": "N", "type": "Lakehouse"}],
            "itemRelations": [{"item": "i", "dependsOn": "j", "type": "Default", "source": "api"}],
        }
        tables = to_tables(snapshot, "run")
        self.assertEqual(set(tables), set(SCHEMAS))
        for name, rows in tables.items():
            for row in rows:
                self.assertEqual(set(row), set(SCHEMAS[name]), name)
        self.assertEqual(json.loads(tables["lineage_edges"][0]["evidence"]), ["e1", "e2"])
        self.assertEqual(tables["lineage_gaps"][1], {"run_id": "run", "ordinal": 2, "text": "g2"})
        self.assertEqual(tables["lineage_runs"][0]["nodes"], 1)
        self.assertEqual(tables["lineage_item_relations"][0]["depends_on"], "j")


PROCEDURE = """CREATE PROCEDURE dbo.load_t @d DATE AS
BEGIN
  SET NOCOUNT ON;
  INSERT INTO dbo.t (a, b) SELECT s.x, s.y + 1 FROM dbo.s AS s WHERE s.z > @d;
  SELECT x AS q INTO #tmp FROM dbo.s;
  UPDATE t SET t.b = u.q FROM dbo.t AS t JOIN #tmp u ON t.a = u.q;
  MERGE dbo.t AS tgt USING (SELECT x, z FROM dbo.s) AS src ON tgt.a = src.x
  WHEN MATCHED THEN UPDATE SET tgt.b = src.z;
END"""

NOTEBOOK = """# Fabric notebook source

# METADATA ********************

# META {"dependencies": {"lakehouse": {"default_lakehouse": "abc", "default_lakehouse_name": "lh"}}}

# CELL ********************

from pyspark.sql import functions as F
o = spark.read.table("seed.orders")
df = o.withColumn("amount", F.col("qty") * F.col("price")).select("order_id", F.col("amount").alias("total"))
df.write.mode("overwrite").saveAsTable("dbo.silver")
df.groupBy("order_id").agg(F.sum("total").alias("sum_total")).write.save("Tables/dbo/gold")
x = spark.read.format("csv").load(path_variable)

# CELL ********************

# MAGIC %%sql
# MAGIC CREATE OR REPLACE TEMP VIEW v AS SELECT order_id FROM dbo.silver;
# MAGIC INSERT INTO dbo.gold2 SELECT order_id AS id FROM v
"""


def _pairs(links):
    return {(".".join(l.source[1:]), ".".join(l.target[1:])) for l in links}


class StatementLineageTests(unittest.TestCase):
    def test_procedure_resolves_temp_tables_update_and_merge(self):
        from fabric_lineage.sqlflow import Flow
        flow = Flow({"wh": {"dbo": {"s": {"x": "", "y": "", "z": ""}, "t": {"a": "", "b": ""}}}}, "tsql", "wh")
        flow.run(PROCEDURE, "proc")
        links, gaps = flow.result()
        self.assertEqual(_pairs(links), {("dbo.s.x", "dbo.t.a"), ("dbo.s.y", "dbo.t.b"),
                                         ("dbo.s.x", "dbo.t.b"), ("dbo.s.z", "dbo.t.b")})
        self.assertFalse(any("tmp" in l.target[2] for l in links))
        self.assertEqual(gaps, [])

    def test_spark_notebook_tracks_dataframes_sql_cells_and_reports_dynamic_reads(self):
        from fabric_lineage.spark import SparkFlow, parse_notebook
        from fabric_lineage.sqlflow import Flow
        notebook = parse_notebook(NOTEBOOK)
        self.assertEqual(notebook.lakehouse["default_lakehouse"], "abc")
        flow = Flow({"lh": {"seed": {"orders": {"order_id": "", "qty": "", "price": ""}},
                            "dbo": {"gold2": {"id": ""}}}}, "spark", "lh")
        tables = lambda p: ("lh", *p.split("/")[1:3]) if p.startswith("Tables/") else None
        SparkFlow(flow, tables, "nb").run(notebook)
        links, gaps = flow.result()
        self.assertEqual(_pairs(links), {
            ("seed.orders.order_id", "dbo.silver.order_id"), ("seed.orders.qty", "dbo.silver.total"),
            ("seed.orders.price", "dbo.silver.total"),
            ("seed.orders.order_id", "dbo.gold.order_id"),
            ("seed.orders.qty", "dbo.gold.sum_total"), ("seed.orders.price", "dbo.gold.sum_total"),
            ("dbo.silver.order_id", "dbo.gold2.id")})
        self.assertTrue(any("dynamic" in gap for gap in gaps))
        self.assertIn(("lh", "dbo", "silver"), flow.writes)


def _write(path: Path, content) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else json.dumps(content), "utf-8")


def _store(id, type, ws, name, columns, **extra):
    return {"id": id, "type": type, "workspace": ws, "displayName": name, "capturedAt": "t", "sqlEndpoint": "",
            "shortcuts": [], "method": "sql", "label": "columns", "source": "test", "columns": columns, **extra}


class CrossWorkspaceBuildTests(unittest.TestCase):
    """RAW lakehouse -> shortcut in DATA lakehouse -> notebook -> pipeline Copy -> warehouse proc and view."""

    def test_build_links_shortcuts_notebooks_pipelines_and_warehouse_sql(self):
        from fabric_lineage.graph import build
        raw_ws, data_ws = "w-raw", "w-data"
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp)
            _write(raw / "capture.json", {"scope": [{"id": data_ws, "displayName": "DATA"}],
                                          "workspaces": {raw_ws: "RAW", data_ws: "DATA"}, "capturedAt": "t"})
            items = [{"id": "lr", "type": "Lakehouse", "displayName": "raw_lh", "workspaceId": raw_ws},
                     {"id": "ld", "type": "Lakehouse", "displayName": "data_lh", "workspaceId": data_ws},
                     {"id": "wh", "type": "Warehouse", "displayName": "dwh", "workspaceId": data_ws},
                     {"id": "nb", "type": "Notebook", "displayName": "clean", "workspaceId": data_ws},
                     {"id": "pl", "type": "DataPipeline", "displayName": "copy", "workspaceId": data_ws}]
            _write(raw / "items.json", items)
            _write(raw / "stores" / "lr.json", _store("lr", "Lakehouse", raw_ws, "raw_lh",
                                                      [["dbo", "orders", "id", "int"], ["dbo", "orders", "qty", "int"]]))
            _write(raw / "stores" / "ld.json", _store(
                "ld", "Lakehouse", data_ws, "data_lh",
                [["dbo", "orders", "id", "int"], ["dbo", "orders", "qty", "int"],
                 ["dbo", "clean", "id", "int"], ["dbo", "clean", "qty2", "int"]],
                shortcuts=[{"path": "Tables/dbo", "name": "orders",
                            "target": {"oneLake": {"workspaceId": raw_ws, "itemId": "lr", "path": "Tables/dbo/orders"}}}]))
            _write(raw / "stores" / "wh.json", _store(
                "wh", "Warehouse", data_ws, "dwh",
                [["dbo", "staged", "id", "int"], ["dbo", "staged", "qty2", "int"],
                 ["dbo", "facts", "id", "int"], ["dbo", "facts", "total", "int"]], method="ddl"))
            _write(raw / "definitions" / "wh" / "dbo" / "StoredProcedures" / "load.sql",
                   "CREATE PROCEDURE dbo.load AS\nBEGIN\n INSERT INTO dbo.facts (id, total) "
                   "SELECT id, qty2 * 2 FROM dbo.staged;\nEND\nGO\n")
            _write(raw / "definitions" / "wh" / "dbo" / "Views" / "v_facts.sql",
                   "CREATE VIEW dbo.v_facts AS SELECT id, total AS amount FROM dbo.facts\nGO\n")
            _write(raw / "definitions" / "nb" / "notebook-content.py", (
                "# METADATA ********************\n\n# META {\"dependencies\": {\"lakehouse\": "
                "{\"default_lakehouse\": \"ld\"}}}\n\n# CELL ********************\n\n"
                "df = spark.read.table(\"dbo.orders\")\n"
                "df.select(\"id\", (df.qty * 2).alias(\"qty2\")).write.saveAsTable(\"dbo.clean\")\n"))
            sink = {"datasetSettings": {"type": "DataWarehouseTable", "linkedService": {"properties": {
                "typeProperties": {"artifactId": "wh", "workspaceId": data_ws}}},
                "typeProperties": {"schema": "dbo", "table": "staged"}}}
            source = {"datasetSettings": {"type": "LakehouseTable", "linkedService": {"properties": {
                "typeProperties": {"artifactId": "ld", "workspaceId": data_ws}}},
                "typeProperties": {"schema": "dbo", "table": "clean"}}}
            _write(raw / "definitions" / "pl" / "pipeline-content.json", {"properties": {"activities": [
                {"type": "ForEach", "typeProperties": {"activities": [
                    {"type": "Copy", "name": "to dwh", "typeProperties": {"source": source, "sink": sink}}]}}]}})
            snapshot = build(raw)
        edges = {(e["source"].split(":", 1)[1], e["target"].split(":", 1)[1]) for e in snapshot["edges"]}
        chain = [("lr:dbo.orders.qty", "ld:dbo.orders.qty"), ("ld:dbo.orders.qty", "ld:dbo.clean.qty2"),
                 ("ld:dbo.clean.qty2", "wh:dbo.staged.qty2"), ("wh:dbo.staged.qty2", "wh:dbo.facts.total"),
                 ("wh:dbo.facts.total", "wh:dbo.v_facts.amount")]
        for link in chain:
            self.assertIn(link, edges)
        workspaces = {n["id"]: n["workspace"] for n in snapshot["nodes"]}
        self.assertEqual(workspaces["sql:lr:dbo.orders.qty"], "RAW")
        self.assertEqual(workspaces["sql:wh:dbo.v_facts.amount"], "DATA")
        self.assertEqual(snapshot["version"], 2)

    def test_pipeline_dynamic_tables_become_gaps(self):
        from fabric_lineage.pipeline import copies
        sink = {"datasetSettings": {"type": "LakehouseTable", "linkedService": {"properties": {
            "typeProperties": {"artifactId": "x"}}}, "typeProperties": {"table": {"value": "@item()", "type": "Expression"}}}}
        [copy] = copies({"properties": {"activities": [{"type": "Copy", "typeProperties": {
            "source": {"datasetSettings": {"type": "AzureSqlTable"}}, "sink": sink}}]}}, "w")
        self.assertIsNone(copy.source)
        self.assertIsNone(copy.sink)
        self.assertEqual(len(copy.gaps), 2)


if __name__ == "__main__":
    unittest.main()


class LogicTests(unittest.TestCase):
    def test_cte_steps_and_explanation_for_concatenated_name(self):
        from fabric_lineage.sqlflow import Flow
        from fabric_lineage.logic import explain_sql
        flow = Flow({"wh": {"dbo": {"people": {"first_name": "varchar", "last_name": "varchar"}}}}, "tsql", "wh")
        flow.run("""
            CREATE VIEW dbo.v_people AS
            WITH named AS (SELECT CONCAT(first_name, ' ', last_name) AS full_name FROM dbo.people)
            SELECT UPPER(full_name) AS name FROM named
        """, "view")
        links = [l for l in flow.result()[0] if l.target[3] == "name"]
        self.assertEqual({l.source[3] for l in links}, {"first_name", "last_name"})
        code = links[0].transform
        self.assertIn("CONCAT(", code)
        self.assertLess(code.index("CONCAT("), code.index("UPPER("))
        self.assertEqual(explain_sql(code, "tsql")[:2], ["Concatenates values into one string (CONCAT)",
                                                         "Converts to upper case"])

    def test_rename_and_dax_explanations(self):
        from fabric_lineage.logic import explain_dax, explain_sql
        self.assertEqual(explain_sql("customer_name AS name", "tsql"), ["Renames the column"])
        from fabric_lineage.logic import explain_pyspark
        self.assertEqual(explain_pyspark("F.concat_ws(' ', F.col('first'), F.col('last')).alias('name')"),
                         ["Concatenates values with a separator (concat_ws)"])
        self.assertEqual(explain_pyspark("F.col('amount').alias('net_amount')"), ["Renames the column"])
        found = explain_dax("Avg = DIVIDE(SUM('Sales'[Amount]), [Orders]) // SUM in comment")
        self.assertEqual(found, ["Divides safely, returning BLANK or an alternate result on division by zero (DIVIDE)",
                                 "Adds up a column (SUM)"])


class ConfigAndMaintenanceTests(unittest.TestCase):
    def test_scan_config_rejects_unknown_keys_and_invalid_values(self):
        from fabric_lineage.config import ScanConfig
        with self.assertRaises(ValueError):
            ScanConfig.parse({"workspaces": ["a"], "bogus": 1})
        with self.assertRaises(ValueError):
            ScanConfig.parse({"workspaces": ["a"], "direction": "sideways"}).validate()
        config = ScanConfig.parse({"workspaces": ["a"], "sources": {"notebooks": False}})
        self.assertIn("Notebook", config.disabled_types)

    def test_prune_always_keeps_newest_run_per_scope(self):
        from datetime import datetime, timezone
        from fabric_lineage.maintenance import prune_candidates
        runs = [{"run_id": f"r{i}", "scope": "s", "extracted_at": f"2024-01-0{i}T00:00:00+00:00"} for i in (1, 2, 3)]
        now = datetime(2025, 1, 1, tzinfo=timezone.utc)
        self.assertEqual(sorted(prune_candidates(runs, 1, 0, now)), ["r1", "r2"])
        self.assertEqual(sorted(prune_candidates(runs, 0, 30, now)), ["r1", "r2"])

    def test_health_resolves_workspace_names_recorded_on_items(self):
        from fabric_lineage.maintenance import health

        class FakeFabric:
            def get(self, path, **params):
                return {"value": [{"id": "WS-1", "displayName": "DBTTest"}]}

            def items(self, ws):
                assert ws == "ws-1"
                return [{"id": "A", "displayName": "model", "type": "SemanticModel"}]

        runs = [{"run_id": "r", "scope": "s", "extracted_at": "2024-01-01T00:00:00+00:00"}]
        items = [{"run_id": "r", "id": "a", "name": "model", "type": "SemanticModel", "workspace": "dbttest"},
                 {"run_id": "r", "id": "b", "name": "gone", "type": "Report", "workspace": "dbttest"},
                 {"run_id": "r", "id": "c", "name": "x", "type": "Report", "workspace": "elsewhere"}]
        statuses = {row["item"]: row["status"] for row in health(FakeFabric(), runs, items, "now")}
        self.assertEqual(statuses, {"a": "ok", "b": "missing", "c": "workspace_missing"})


class StatusTests(unittest.TestCase):
    def test_gap_names_the_fabric_error_code(self):
        from fabric_lineage.fabric import _status
        error = RuntimeError('GET /lakehouses/x failed: 404 {"errorCode":"CapacityNotActive","message":"paused"}')
        self.assertEqual(_status(error), "HTTP 404 CapacityNotActive")


class AlertTests(unittest.TestCase):
    def test_healthy_run_raises_no_alert(self):
        from fabric_lineage.alerts import alert_row
        self.assertIsNone(alert_row("2026-12-10T02:00:00+00:00", {"ok": 12}, [], ""))

    def test_alert_counts_problems_and_failed_steps(self):
        from fabric_lineage.alerts import alert_row, ingest_command
        row = alert_row("2026-12-10T02:00:00+00:00", {"ok": 3, "missing": 2, "renamed": 1}, ["scan CentralLake"], "u")
        self.assertEqual((row["findings"], row["missing"], row["renamed"], row["failed_actions"]), (3, 2, 1, 1))
        self.assertEqual(row["summary"], 'Lineage health: 2 missing; 1 renamed; failed: scan CentralLake')
        command = ingest_command({**row, "summary": 'say "hi"\x01'})
        self.assertTrue(command.startswith(".set-or-append HealthAlerts <| print checked_at=datetime(2026-12-10T02:00:00Z)"))
        self.assertIn('summary="say \\"hi\\" "', command)

    def test_recipients_follow_admins(self):
        from fabric_lineage.alerts import set_recipients
        rule = {"steps": [{"name": "ActStep", "rows": [{"kind": "TeamsMessage", "arguments": [
            {"name": "recipients", "type": "array", "values": [{"type": "string", "value": "old@x.com"}]}]}]}]}
        entities = [{"type": "timeSeriesView-v1", "payload": {"definition": {"type": "Rule", "instance": json.dumps(rule)}}}]
        self.assertTrue(set_recipients(entities, ["a@x.com"]))
        self.assertIn("a@x.com", entities[0]["payload"]["definition"]["instance"])
        self.assertFalse(set_recipients(entities, ["a@x.com"]))

    def test_maintenance_weekday_is_sunday_based(self):
        from datetime import datetime, timezone
        from fabric_lineage.notebook import maintenance_due
        sunday = datetime(2026, 12, 13, 2, tzinfo=timezone.utc)
        self.assertTrue(maintenance_due({"weekday": 0}, sunday))
        self.assertFalse(maintenance_due({"weekday": 1}, sunday))
        self.assertFalse(maintenance_due({}, sunday))


class FabricGraphTests(unittest.TestCase):
    def test_current_takes_latest_run_per_scope_and_drops_dangling_edges(self):
        from fabric_lineage.fabric_graph import current
        all_runs = [{"run_id": "old", "scope": "s1", "extracted_at": "2026-01-01"},
                    {"run_id": "new", "scope": "s1", "extracted_at": "2026-02-01"},
                    {"run_id": "other", "scope": "s2", "extracted_at": "2026-01-15"}]
        node = lambda id_, run: {"id": id_, "label": id_.split(".")[-1], "run_id": run}
        tables = {
            "lineage_nodes": [node("a.x", "old"), node("a.x", "new"), node("b.y", "new"), node("c.z", "other"),
                              node("gone.q", "old")],
            "lineage_edges": [{"id": "e1", "source": "a.x", "target": "b.y", "run_id": "new"},
                              {"id": "e2", "source": "a.x", "target": "gone.q", "run_id": "old"}],
            "lineage_items": [{"id": "i1", "type": "Report", "run_id": "other"},
                              {"id": "i2", "type": "SemanticModel", "run_id": "new"}],
            "lineage_item_relations": [{"item": "i1", "depends_on": "i2", "type": "uses", "run_id": "other"},
                                       {"item": "i1", "depends_on": "i9", "type": "uses", "run_id": "other"}],
        }
        graph = current(all_runs, tables)
        nodes = {n["id"]: n for n in graph["graph_nodes"]}
        self.assertEqual(set(nodes), {"a.x", "b.y", "c.z"})
        self.assertEqual((nodes["a.x"]["run_id"], nodes["a.x"]["name"], nodes["a.x"]["scope"]), ("new", "x", "s1"))
        self.assertEqual([e["id"] for e in graph["graph_edges"]], ["e1"])
        self.assertEqual({i["id"]: i["itemType"] for i in graph["graph_items"]}, {"i1": "Report", "i2": "SemanticModel"})
        self.assertEqual([(r["id"], r["relation"]) for r in graph["graph_item_relations"]], [("i1->i2", "uses")])

    def test_definition_maps_every_graph_table_without_reserved_property_names(self):
        import base64
        from fabric_lineage.fabric_graph import GRAPH_SCHEMAS, _shape, definition
        parts = definition("ws", "lh")["parts"]
        decoded = {p["path"]: json.loads(base64.b64decode(p["payload"])) for p in parts}
        self.assertEqual({s["properties"]["path"] for s in decoded["dataSources.json"]["dataSources"]},
                         {f"abfss://ws@onelake.dfs.fabric.microsoft.com/lh/Tables/dbo/{t}" for t in GRAPH_SCHEMAS})
        names = {p["name"] for t in decoded["graphType.json"]["nodeTypes"] + decoded["graphType.json"]["edgeTypes"]
                 for p in t["properties"]}
        self.assertFalse(names & {"label", "type", "edges"})
        self.assertEqual(_shape(parts), _shape(definition("ws", "lh")["parts"]))
        self.assertNotEqual(_shape(parts), _shape(definition("ws", "other")["parts"]))
