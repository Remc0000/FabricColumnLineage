# Lineage specification

## Scope

One Fabric workspace. Read-only metadata extraction; no business rows are
copied. No external metadata platform.

## Extraction (`extractor/fabric_lineage`)

1. `GET workspaces/{ws}/items` and `items/{id}/relations/{upstream,downstream}?beta=true` for every item.
2. `getDefinition` for SemanticModel (TMDL), Report (`format=PBIR`) and DataBuildToolJob items.
3. Latest dbt `manifest.json` under the dbt job's OneLake `Output` folder.
4. Lakehouses: the dbt job's `artifactId` plus OneLake URLs in TMDL expressions.
   Columns via `INFORMATION_SCHEMA.COLUMNS` on the lakehouse SQL endpoint.
5. Raw captures go to `extractor/raw/` (ignored by git).

## Graph (`graph.py`)

- Node IDs: `sql:{lakehouse}:{schema}.{table}.{column}`, `pbi:{model}:{Table}[{Name}]`,
  `pbi:{model}:{Table}` (all rows), `report:{id}`, `report:{id}:{page}`,
  `report:{id}:{page}:{visual}`.
- Edge kinds:
  - `extracted`: declared in a Fabric definition (TMDL `sourceColumn`, PBIR field/visual/page/report).
  - `derived`: sqlglot lineage over compiled dbt SQL, DAX references.
  - `table`: table-level dependencies such as `COUNTROWS`.
  - `identity`: reserved.
- Every node and edge references at least one evidence entry; the viewer rejects snapshots that do not.
- Nodes without edges are pruned. `layer` is the longest path from a root; a cycle aborts the build.
- `items` and `itemRelations` carry the item-level backbone: Relations API entries and the dbt-target
  binding from the job definition. Relations must reference known items.

## Known gaps (also in the snapshot)

- SQL predicates (join, WHERE, GROUP BY) are not column lineage.
- DAX: direct references only.
- Relations API is item-level and silent for dbt/Airflow jobs.

## Viewer

Public, read-only static app; loads `/lineage.json` only. The
"Include attributed supplements" toggle hides non-`extracted` edges.
