"""Maintenance of the lineage tables: retention, health checks against live Fabric items, cleanup and compaction."""
import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from .fabric import Fabric

GONE = {"missing", "workspace_missing"}


def _when(value: str | None) -> datetime:
    try:
        parsed = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)


def prune_candidates(runs: list[dict], keep_runs: int = 0, older_than_days: int = 0,
                     now: datetime | None = None) -> list[str]:
    """Runs to remove: beyond the newest ``keep_runs`` per scope, or older than ``older_than_days``.

    The newest run of every scope is always kept so pruning never empties a scope.
    """
    now = now or datetime.now(timezone.utc)
    by_scope: dict[str, list[dict]] = defaultdict(list)
    for run in runs:
        by_scope[run.get("scope") or ""].append(run)
    doomed = []
    for scoped in by_scope.values():
        scoped.sort(key=lambda r: _when(r.get("extracted_at")), reverse=True)
        for index, run in enumerate(scoped[1:], 1):
            too_many = keep_runs > 0 and index >= keep_runs
            too_old = older_than_days > 0 and _when(run.get("extracted_at")) < now - timedelta(days=older_than_days)
            if too_many or too_old:
                doomed.append(run["run_id"])
    return doomed


def classify(item: dict, live: dict[str, dict] | None) -> tuple[str, str | None, str]:
    """Compare a captured item with the live listing of its workspace (None: the workspace is gone or unreadable)."""
    if live is None:
        return "workspace_missing", None, "The workspace no longer exists or the scan identity lost access"
    current = live.get((item.get("id") or "").lower())
    if current is None:
        return "missing", None, "The item no longer exists in its workspace"
    if current.get("displayName") != item.get("name"):
        return "renamed", current.get("displayName"), f"Renamed from {item.get('name')}"
    if current.get("type") != item.get("type"):
        return "changed", current.get("displayName"), f"Type changed from {item.get('type')} to {current.get('type')}"
    return "ok", current.get("displayName"), ""


def latest_runs(runs: list[dict]) -> list[dict]:
    """The newest run per scope."""
    newest: dict[str, dict] = {}
    for run in runs:
        key = run.get("scope") or ""
        if key not in newest or _when(run.get("extracted_at")) > _when(newest[key].get("extracted_at")):
            newest[key] = run
    return list(newest.values())


def _workspace_ids(fabric: Fabric) -> dict[str, str]:
    """Accessible workspaces by lower-cased display name and by id; captured items record the workspace name."""
    ids, token = {}, None
    while True:
        page = fabric.get("/workspaces", **({"continuationToken": token} if token else {}))
        for ws in page.get("value", []):
            ids[ws["displayName"].lower()] = ws["id"].lower()
            ids[ws["id"].lower()] = ws["id"].lower()
        token = page.get("continuationToken")
        if not token:
            return ids


def health(fabric: Fabric, runs: list[dict], items: list[dict], checked_at: str) -> list[dict]:
    """One finding per captured item of the newest run of every scope."""
    current = {r["run_id"] for r in latest_runs(runs)}
    workspace_ids = _workspace_ids(fabric)
    listings: dict[str, dict[str, dict] | None] = {}
    rows = []
    for item in (i for i in items if i["run_id"] in current):
        ws = (item.get("workspace") or "").lower()
        if ws not in listings:
            ws_id = workspace_ids.get(ws)
            try:
                listings[ws] = {i["id"].lower(): i for i in fabric.items(ws_id)} if ws_id else None
            except RuntimeError:
                listings[ws] = None
        status, name, detail = classify(item, listings[ws])
        rows.append({"checked_at": checked_at, "run_id": item["run_id"], "item": item["id"], "name": item["name"],
                     "type": item["type"], "workspace": ws, "status": status, "current_name": name,
                     "detail": detail})
    return rows


def stale_runs(runs: list[dict], gone_workspaces: set[str]) -> list[str]:
    """Runs whose every scope workspace is gone: nothing left to describe, so their lineage is obsolete."""
    doomed = []
    for run in runs:
        scope = json.loads(run.get("scope") or "[]")
        if scope and all(ws.lower() in gone_workspaces for ws in scope):
            doomed.append(run["run_id"])
    return doomed


def gone_workspaces(fabric: Fabric, runs: list[dict]) -> set[str]:
    """Scope workspaces that Fabric reports as not found; access errors are not treated as deletion."""
    from .fabric import API
    gone = set()
    for ws in {ws.lower() for run in runs for ws in json.loads(run.get("scope") or "[]")}:
        if fabric.request("GET", f"{API}/workspaces/{ws}").status_code == 404:
            gone.add(ws)
    return gone
