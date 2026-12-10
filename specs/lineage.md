# Lineage specification

## Scope

Workspaces chosen in a scan configuration, plus every upstream/downstream workspace their lineage reaches
when `crossWorkspace` is on. Read-only metadata extraction; no business rows are copied. No external
metadata platform. Runs locally (CLI) or inside Fabric (notebook, `notebook.main`).

## Scan configuration (`config.py`)

`ScanConfig` is a JSON object; unknown keys are rejected.

| Key | Default | Meaning |
| --- | --- | --- |
| `workspaces` | required | Workspaces that seed the scan |
| `crossWorkspace` | `true` | Follow lineage into workspaces outside the seeds |
| `direction` | `both` | `upstream`, `downstream` or `both` from the seeds |
| `itemTypes`, `items` | all | Seed only these Fabric item types or item IDs |
| `excludeItems`, `excludeWorkspaces` | none | Never crawl these |
| `sources` | all on | `dbt`, `notebooks`, `pipelines`, `semanticModels`, `reports`; a disabled source becomes a gap per item |
| `columns` | `delta` | Column metadata from Delta logs or the SQL endpoint |
| `maxItems` | 300 | Crawl limit (1-5000) |
| `replaceScope` | `true` | Remove earlier runs of the same scope after success |
| `keepRuns` | 0 | Keep at most N runs per scope (0: no limit) |
| `graph` | `false` | Publish to the Fabric Graph model `lineage_graph`; once published, every later change keeps it current |

The configuration is stored in `capture.json`, the snapshot and `lineage_runs.config`.

## Extraction (`extractor/fabric_lineage`)

1. Items and `relations/{upstream,downstream}` per workspace; the crawl follows relations, shortcuts,
   dbt targets, pipeline connections and Direct Lake sources across workspaces within the configuration.
2. `getDefinition` for SemanticModel (TMDL), Report (PBIR), DataBuildToolJob, Notebook, DataPipeline and
   Warehouse (sqlproj: views, procedures, functions).
3. Latest dbt `manifest.json` in the dbt job's OneLake `Output` folder (Lakehouse or Warehouse target).
4. Columns of every Lakehouse and Warehouse reached.

## Graph (`graph.py`)

- Node IDs: `sql:{store}:{schema}.{table}.{column}`, `pbi:{model}:{Table}[{Name}]`,
  `pbi:{model}:{Table}` (all rows), `report:{id}`, `report:{id}:{page}`, `report:{id}:{page}:{visual}`.
- Order: Copy activities, warehouse views/procedures, dbt, notebooks, semantic models, reports. View
  columns are registered before dbt so dbt sources on views resolve.
- Edge kinds: `extracted` (declared in a definition), `derived` (parsed SQL, PySpark, DAX, Copy mappings),
  `table` (table-level such as `COUNTROWS`), `identity` (reserved).
- Every node and edge references at least one evidence entry; the viewer rejects snapshots that do not.

### Transformation logic (`logic.py`)

Derived edges carry `logic: [{language, statement, code, explanation[]}]`:

- `sql`: every non-trivial expression on the sqlglot lineage path of the target column, upstream steps
  first and separated by a blank line, so CTE and temporary-table steps stay visible
  (`CONCAT(first_name, ' ', last_name) AS full_name` then `UPPER(full_name) AS name`).
- `dax`: the full measure expression.
- `pyspark`: the column expression from the DataFrame call.
- `explanation` lists only the functions and operators found in the code (or "Renames the column" /
  "Copies the column unchanged"); it never infers business intent.

## Results and maintenance (`notebook.py`, `maintenance.py`, `tables.py`)

`notebook.main(action, ...)` writes Delta tables to the lineage Lakehouse and logs every action in
`lineage_activity`.

| Action | Effect |
| --- | --- |
| `scan` | Extract and build; append to `lineage_*`; apply `replaceScope`/`keepRuns` |
| `delete` | Delete given run IDs from every lineage table |
| `prune` | Remove runs beyond `keep_runs` or older than `older_than_days`; the newest run per scope is always kept; `dry_run` previews |
| `health` | Compare captured items with live workspaces (item workspace names resolve to IDs via the identity's workspace list): `ok`, `renamed`, `changed`, `missing`, `workspace_missing` -> `lineage_health` |
| `cleanup` | Delete runs whose workspaces return HTTP 404 (403 is lost access and is kept); `dry_run` previews; then `health` |
| `optimize` | Compact and vacuum the lineage tables |
| `graph` | Publish the current lineage to Fabric Graph (see below) |
| `scheduled` | Default action (Fabric schedules cannot pass parameters). Reads `Files/config/schedule.json`: scans each listed profile from `profiles.json`, runs maintenance (prune/cleanup/optimize) when the UTC weekday equals `maintenance.weekday` (0 = Sunday, -1 = never), always runs `health`, and with `alerts` on raises a Teams alert. Each step is isolated; any failed step fails the job after all steps ran |

**Teams alerts** (`alerts.py`): when health reports `missing`, `renamed`, `changed` or
`workspace_missing` items, or a scheduled step failed, one row is appended (`.set-or-append`) to
`HealthAlerts` in the KQL database `lineage_alerts` (Eventhouse in the lineage workspace; columns
`checked_at, findings, missing, renamed, changed, workspace_missing, failed_actions, summary,
app_url`). A healthy run writes nothing. The Fabric Activator `lineage_health_alerts` polls the
table hourly (KQL source with a 120 s ingestion delay) and its event rule `Lineage health problem`
(fires on every row) sends a Teams message per row to the admins: headline "Lineage health alert",
the row's `summary` and `app_url`, plus the counts as details; the job then syncs the rule's recipients
with the `people[].email` entries of `admins.json` (only when they changed).

**Fabric Graph** (`fabric_graph.py`, preview): a read-only side copy for GQL and the Fabric graph
explorer; the app never reads it, so a missing or failing graph cannot affect the viewer. `publish`
takes the latest run per scope (a node or item shared by scopes comes from the newest run; edges and
relations with a missing endpoint are dropped), overwrites `dbo.graph_nodes`, `dbo.graph_edges`,
`dbo.graph_items` and `dbo.graph_item_relations` (the graph reads schema-enabled lakehouses only
through a schema, hence `Tables/dbo/`), creates the GraphModel `lineage_graph` when absent (creation
starts the first load) or syncs its definition when the shape differs, and starts a `RefreshGraph`
job without waiting. Node types `LineageNode` (`id, name, dataset, kind, workspace, layer, evidence,
run_id, scope, extracted_at`) and `FabricItem` (`id, name, itemType, workspace, run_id`); edge types
`FLOWS_TO` (`id, kind, description, evidence, run_id`) and `DEPENDS_ON` (`id, relation, source,
run_id`). Property names avoid the GQL reserved words `label`, `type` and `edges`. Publishing runs
after `scan` when `graph` is on, and after `delete`, `prune`, `cleanup` and `scheduled` whenever the
graph tables exist; it is best effort: failures are reported in the result (`graph.error`, a failed
`graph` step for `scheduled`) and never undo or fail the scan itself. Graph tables are rewritten,
so `delete`/`optimize` skip them. Each reload uses capacity.

`scan` also writes the run's snapshot (same contract as `lineage.json`, plus `runId`) to
`Files/snapshots/<runId>.json`; `delete`/`prune`/`cleanup` remove the snapshot files of removed runs.

### Management API (`packages/functions/src/function_app.ts`)

Rayfin functions with application auth; every call except `whoami` requires the caller's user ID
in `Files/config/admins.json` (`{"admins": ["<user id>"]}`) of the lineage Lakehouse. Fabric calls
use the caller's token, so a user only sees workspaces and items they can access.

| Function | Purpose |
| --- | --- |
| `whoami` | `{userId, isAdmin, adminsConfigured}` |
| `listWorkspaces`, `listItems({workspaceId})` | Scope pickers |
| `getProfiles`, `saveProfile`, `deleteProfile` | Named scan configs in `Files/config/profiles.json` (validated against the ScanConfig contract) |
| `startAction({request})` | Runs the `lineage_extractor` notebook with an action; returns `{jobId, activityId}` |
| `getJob({jobId, activityId})` | Job status, failure and the activity summary |
| `listRuns`, `listHealth`, `listActivity` | Read the lineage tables via the SQL analytics endpoint |
| `getSnapshot({runId})` | The stored snapshot JSON of a run, or `null` |
| `listAdmins`, `saveAdmins({people})` | Admins with name and email; writes `{admins, people}` to `admins.json`. IDs must be GUIDs, emails valid, and the caller cannot remove themselves |
| `getSchedule`, `saveSchedule({settings})` | `schedule.json` (time, Windows time zone, profiles, maintenance, alerts) plus the Daily Fabric schedule on the notebook (created or patched; owned by the app identity) |

Sign-in exposes only the user's Entra object ID, so admin names and emails are entered manually.

## Known gaps (also in the snapshot)

- SQL predicates (join, WHERE, GROUP BY) are not column lineage.
- DAX: direct references only.
- Dynamic SQL, dynamic PySpark and parameterized pipeline tables become gaps.

## Viewer

Read-only static app; loads `/lineage.json`. The column browser search can be narrowed by
workspace and by Fabric item type (Lakehouse, Warehouse, Semantic model, Report, Other — derived
from the node kind); these filters only narrow the search list, never the traced lineage. The "Include attributed supplements" toggle hides
non-`extracted` edges. The "Transformation logic" panel shows the logic of the selected link, or of
all incoming links of the selected column.

Visualisation (D3, `graph-layout.ts`, `LineageGraph.tsx`, `FlowView.tsx`):

- **Column graph**: layered layout with columns grouped into table cards per workspace/dataset,
  coloured per workspace. Zoom/pan (d3-zoom), "Fit all" and "Focus" (centres the selected column
  at a readable scale when the full graph would be too small). Hovering a column highlights its
  upstream and downstream path and dims the rest. Clicking a column selects it and keeps the other
  cards visible but greyed out; "Show only the path" narrows the graph to that lineage and
  "← Back" restores the previous view. Card captions (type labels) move with dragged cards. Edge style shows evidence: declared, parsed or
  table-level; dataflow is animated along the active path (disabled with reduced motion).
  Cards can be dragged (header or rows, d3-drag); edges follow. A 4px threshold keeps a click
  on a row a selection. Manual positions are not persisted: they reset when the layout changes
  or via "Reset layout".
- **Function badges** on edges (e.g. `SUM`, `CONCAT`, `+`) come only from the extracted logic
  explanation of that edge; no badge is shown when no logic was extracted.
- **Dataset flow**: d3-sankey of datasets; band width is the number of column links, solid bands
  contain declared/extracted links, faint bands only parsed ones. Width grows with the number of
  layers (horizontal scroll). Clicking a dataset opens its columns in the column graph.
- **Management screen** (`#manage`, `Manage.tsx`): sign-in (AuthGate) and the admin allow-list
  are required; the public viewer stays anonymous. Tabs: *Scan* (workspace role Scan / Never
  follow into, per-item Seed / Exclude, options, saved profiles, run), *Runs* (explore a run's
  stored snapshot, delete runs), *Maintenance* (health, cleanup and prune with preview, optimize;
  destructive actions confirm first), *Schedule* (daily time and time zone, profiles to scan,
  maintenance day and options, Teams alerts), *Admins* (names, emails, add by object ID, remove
  others with confirmation) and *Activity*. Jobs are polled (first after 2 s, then every
  5 s) until Fabric reports a terminal state. While a job runs, a sticky banner shows its status
  and elapsed time, the button that started it reads "Running…", its panel shows an inline
  running note, and all other job buttons are disabled; on completion the panel reports the
  outcome and its data refreshes. Non-admins see the `admins.json` entry for their own ID.
- Power BI has no native column-lineage visual (the Fabric lineage view is item-level), so the
  visualisation lives in the app rather than in a report.
