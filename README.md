# Fabric Column Lineage

Column-level lineage from **dbt** through a **Microsoft Fabric lakehouse** to
**Power BI** semantic-model columns, DAX measures, report visuals, pages and
reports. Everything is extracted from Fabric's own APIs and item definitions
and parsed locally with [sqlglot](https://github.com/tobymao/sqlglot). No
external metadata platform is needed.

The bundled snapshot is extracted from a demo workspace with the dbt **Jaffle
Shop**-style dummy data (customers, products, orders). It contains metadata
only, no business rows.

## Why not just the Fabric Relations API?

`GET /v1/workspaces/{ws}/items/{id}/relations/upstream|downstream?beta=true`
returns **item-level** dependencies only (`itemId`, `dependentOnItemId`,
`relationType` such as `Association`, `Datasource`, `CascadeDelete`). It has no
tables or columns, and in testing it reported no relations for
`DataBuildToolJob` or `ApacheAirflowJob` items. This project uses it as the
item-level backbone (shown under *Fabric item relations* in the viewer) and
derives column lineage from definitions.

## How column lineage is built

| Hop | Source | Edge kind |
| --- | --- | --- |
| dbt job → lakehouse | `dbt-content.json` `artifactId` in the DataBuildToolJob definition | item relation |
| dbt column → dbt column | latest `manifest.json` in the job's OneLake `Output` folder; compiled SQL parsed with `sqlglot.lineage` against the live SQL endpoint schema (`INFORMATION_SCHEMA.COLUMNS`) | `derived` |
| lakehouse column → model column | TMDL Direct Lake partitions (`entityName`, `schemaName`) and column `sourceColumn`, with the OneLake URL from `expressions.tmdl` | `extracted` |
| model column/measure → measure | DAX references `Table[Column]`, `[Measure]`, `COUNTROWS(Table)` | `derived` / `table` |
| model field → visual → page → report | PBIR `visual.json` query roles, filters and sort definitions | `extracted` |

`extracted` = declared in a Fabric item definition. `derived` = produced by
our own SQL/DAX parsing. `table` = a table-level dependency (for example
`COUNTROWS`) that fans in from every physical column. Every node and edge
carries evidence IDs that point to the captured source file.

Every parsed link also carries its **transformation logic**: the exact SQL
(including intermediate CTE and temp-table steps), PySpark expression or DAX
measure that computes the column, with a mechanical explanation of the
functions used (for example `CONCAT(first_name, ' ', last_name)` →
"Concatenates values into one string"). Select a column or link in the viewer
to see it. Scan configuration and maintenance actions are described in
[`specs/lineage.md`](specs/lineage.md).

## Use it on your own workspace

Prerequisites: Python 3.11+, Azure CLI signed in (`az login`) with read access
to the workspace, the SQL analytics endpoint and OneLake.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r extractor\requirements.txt
cd extractor
$env:FABRIC_TENANT_ID = '<tenant-id>'
..\.venv\Scripts\python.exe -m fabric_lineage run --workspace <workspace-id>
```

`run` = `extract` (writes raw metadata to `extractor\raw\`, git-ignored) +
`build` (writes `packages\frontend\public\lineage.json`). Only GET/read calls
are made; definitions are fetched with `getDefinition`.

To run the extractor fully inside Fabric, build the wheel and deploy the
`lineage_extractor` notebook next to a lineage Lakehouse:

```powershell
cd extractor
..\.venv\Scripts\python.exe -m pip wheel . --no-deps -w dist
..\.venv\Scripts\python.exe -m fabric_lineage deploy --lineage-workspace <workspace-id> --lineage-lakehouse <lakehouse-id> --wheel dist\<wheel-file>.whl
```

### Optional: Fabric Graph

Tick **Publish to Fabric Graph** in a scan profile (or run the notebook with `action=graph`) to
also publish the latest lineage as the GraphModel `lineage_graph` in the lineage workspace
(Fabric Graph is in preview; each reload uses capacity). It is a read-only copy built from the
`dbo.graph_*` tables, kept current by every later scan and clean-up; the viewer never depends on
it. Query it with GQL in the graph's query editor, for example:

```gql
MATCH (a:LineageNode)-[:FLOWS_TO]->{1,8}(b:LineageNode)
FILTER a.name = 'customer_id' AND a.dataset CONTAINS 'seed'
RETURN DISTINCT b.dataset AS ds, b.name AS col, b.kind AS kind

MATCH (r:FabricItem)-[:DEPENDS_ON]->(d:FabricItem)
FILTER r.itemType = 'Report'
RETURN r.name AS report, d.name AS dependsOn
```

## Viewer

A React/Vite Fabric app (Rayfin) that loads the static `lineage.json` and shows
two D3 visualisations: a zoomable **column graph** (draggable table cards per workspace,
hover to highlight the upstream/downstream path, function badges such as `SUM`
or `CONCAT` from the extracted logic) and a **dataset flow** Sankey that shows
how data moves between datasets and workspaces. The column search can be
narrowed by workspace and by Fabric item type (Lakehouse, Warehouse, Semantic
model, Report); the filters only affect the search list, not the lineage.

```powershell
npm install
npm run typecheck; npm run build; npm run lint; npm test
cd extractor; ..\.venv\Scripts\python.exe -m unittest discover -s tests
npm run dev
```

The lineage viewer is **public and read-only** (`assetAccess: public`): it
loads the published `lineage.json` snapshot (metadata only) without sign-in.

**Manage scans** (`#manage`) requires sign-in and an entry in the lineage
Lakehouse file `Files/config/admins.json`:

```json
{ "admins": ["<your user id>"] }
```

A non-admin sees their own user ID on the management screen. Admins can pick
workspaces and items to scan (optionally following lineage across
workspaces), save scan profiles, start scans, explore or delete runs, and run
health checks, cleanup, pruning and optimize. Every action runs as the
`lineage_extractor` notebook inside Fabric, using Rayfin functions as the API.

The **Admins** tab manages the allow-list with names and email addresses
(sign-in only reveals object IDs, so enter emails yourself). The **Schedule**
tab creates a daily Fabric schedule on the notebook that scans the chosen
profiles, runs maintenance (prune, cleanup, optimize) on one weekday, checks
health and, when enabled, sends **Teams alerts**: findings or failed steps are
appended to the `HealthAlerts` table of the `lineage_alerts` KQL database, and
the Fabric Activator `lineage_health_alerts` messages every admin email.
Healthy runs write no row. Cost: the Activator polls the Eventhouse hourly,
which keeps waking it on the capacity.

Deploy with the Rayfin CLI:

```powershell
npx rayfin up -n --workspace-id <workspace-id> --json   # preview
npx rayfin up --workspace-id <workspace-id> --json
```

## Live demo

Public, no sign-in: https://game-frost-f2d54e8a46-westus3.webapp.fabricapps.net

## Limits

- Granularity ends at the visual: field → visual → page → report.
- SQL join/WHERE/GROUP BY predicates affect rows, not columns, and are not drawn.
- DAX parsing covers direct references only; calculation groups,
  `USERELATIONSHIP`, RLS and dynamic expressions are not evaluated.
- Notebook internals and Airflow orchestration are not parsed.
- Import-mode Power Query (M) sources are not resolved; only Direct Lake.

See [specs/lineage.md](specs/lineage.md) for the snapshot contract.
