"""Column lineage for Copy activities in Fabric Data pipelines (pipeline-content.json)."""
from __future__ import annotations

from dataclasses import dataclass, field

TABLE_TYPES = {"LakehouseTable", "DataWarehouseTable"}
NESTED = ("activities", "ifTrueActivities", "ifFalseActivities", "defaultActivities")


@dataclass
class Endpoint:
    workspace: str
    item: str
    schema: str
    table: str


@dataclass
class Copy:
    name: str
    source: Endpoint | None
    sink: Endpoint | None
    mappings: list[tuple[str, str]] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)


def _activities(activities: list[dict]):
    for activity in activities or []:
        yield activity
        props = activity.get("typeProperties") or {}
        for key in NESTED:
            yield from _activities(props.get(key) or [])
        for case in props.get("cases") or []:
            yield from _activities(case.get("activities") or [])


def _text(value) -> str | None:
    """A literal string; pipeline expressions (dicts or @-strings) are dynamic and return None."""
    if isinstance(value, str) and not value.startswith("@"):
        return value
    return None


def _endpoint(side: dict, workspace: str) -> tuple[Endpoint | None, str | None]:
    settings = side.get("datasetSettings") or {}
    kind = settings.get("type", "")
    if kind not in TABLE_TYPES:
        return None, f"{kind or side.get('type', 'unknown')} source/sink is not a Fabric Lakehouse or Warehouse table"
    service = settings.get("linkedService") or {}
    props = (service.get("properties") or {}).get("typeProperties") or {}
    connection = settings.get("connectionSettings") or {}
    props = props or (connection.get("properties") or {}).get("typeProperties") or {}
    item = _text(props.get("artifactId"))
    ws = _text(props.get("workspaceId")) or workspace
    table_props = settings.get("typeProperties") or {}
    schema, table = _text(table_props.get("schema", "dbo")), _text(table_props.get("table"))
    if not item or not table or schema is None:
        return None, "table or connection is a dynamic expression"
    return Endpoint(ws.lower(), item.lower(), schema.lower(), table.lower()), None


def copies(content: dict, workspace: str) -> list[Copy]:
    found = []
    for activity in _activities((content.get("properties") or {}).get("activities") or []):
        if activity.get("type") != "Copy":
            continue
        props = activity.get("typeProperties") or {}
        copy = Copy(activity.get("name", "Copy"), None, None)
        copy.source, source_gap = _endpoint(props.get("source") or {}, workspace)
        copy.sink, sink_gap = _endpoint(props.get("sink") or {}, workspace)
        copy.gaps += [f"source: {source_gap}"] if source_gap else []
        copy.gaps += [f"sink: {sink_gap}"] if sink_gap else []
        translator = props.get("translator") or {}
        for mapping in translator.get("mappings") or []:
            source = _text((mapping.get("source") or {}).get("name") or (mapping.get("source") or {}).get("path"))
            sink = _text((mapping.get("sink") or {}).get("name") or (mapping.get("sink") or {}).get("path"))
            if source and sink:
                copy.mappings.append((source.lower().lstrip("$['").rstrip("']"), sink.lower()))
            else:
                copy.gaps.append("a column mapping uses a dynamic expression")
        found.append(copy)
    return found
