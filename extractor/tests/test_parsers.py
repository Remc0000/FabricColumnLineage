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


if __name__ == "__main__":
    unittest.main()
