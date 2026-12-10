"""Entry point for a Fabric notebook: one ``main(action, ...)`` call per job run, driven by the management app.

Actions: scan, delete, prune, health, cleanup, optimize, graph, scheduled (the default, used by the Fabric schedule).
Every action is recorded in ``lineage_activity``.
"""
import json
import tempfile
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import fabric_graph
from .config import ScanConfig
from .fabric import ONELAKE, STORAGE_SCOPE, Fabric, TokenProvider, extract, notebook_tokens, spn_tokens
from .graph import build
from .maintenance import gone_workspaces, health as health_rows, prune_candidates, stale_runs
from .tables import delete_runs, optimize as optimize_tables, read_rows, runs, write_delta, write_rows

ACTIONS = ("scan", "delete", "prune", "health", "cleanup", "optimize", "graph", "scheduled")


def _tokens(auth: dict | None) -> TokenProvider:
    auth = auth or {}
    if auth.get("keyVaultUrl"):
        return spn_tokens(auth["tenantId"], auth["clientId"], auth["keyVaultUrl"], auth["secretName"])
    return notebook_tokens()


def _root(lineage_workspace_id: str, lineage_lakehouse_id: str) -> str:
    return f"abfss://{lineage_workspace_id}@onelake.dfs.fabric.microsoft.com/{lineage_lakehouse_id}/Tables"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _ids(values: list[str] | str | None) -> list[str]:
    if not values:
        return []
    if isinstance(values, str):
        values = json.loads(values) if values.strip().startswith("[") else values.split(",")
    return [v.strip() for v in values if v and v.strip()]


class Target:
    def __init__(self, lineage_workspace_id: str, lineage_lakehouse_id: str, tokens: TokenProvider):
        self.tokens = tokens
        self.workspace, self.lakehouse = lineage_workspace_id, lineage_lakehouse_id
        self.root = _root(lineage_workspace_id, lineage_lakehouse_id)

    @property
    def storage(self) -> dict:
        return {"bearer_token": self.tokens(STORAGE_SCOPE), "use_fabric_endpoint": "true"}


def snapshot_file(target: Target, run_id: str, data: bytes) -> None:
    """Full snapshot JSON per run in Files/snapshots, read by the app to show live lineage."""
    from .deploy import upload
    upload(Fabric(target.tokens), target.workspace, target.lakehouse, f"snapshots/{run_id}.json", data)


def remove_snapshots(target: Target, run_ids) -> None:
    fabric = Fabric(target.tokens)
    for run_id in run_ids:
        fabric.request("DELETE", f"{ONELAKE}/{target.workspace}/{target.lakehouse}/Files/snapshots/{run_id}.json",
                       scope=STORAGE_SCOPE)


def graph(target: Target, wanted: bool = False) -> dict | None:
    """Refresh the optional Fabric Graph copy when it was asked for or is already published. Best effort: the
    app never reads the graph, so a graph failure is reported in the result instead of failing the action."""
    try:
        if not (wanted or fabric_graph.published(target.root, target.storage)):
            return None
        return fabric_graph.publish(Fabric(target.tokens), target.workspace, target.lakehouse, target.root,
                                    target.storage)
    except Exception as error:
        return {"error": str(error)[:500]}


def scan(target: Target, config: ScanConfig, sync_graph: bool = True) -> dict:
    run_id = str(uuid.uuid4())
    with tempfile.TemporaryDirectory(prefix="lineage-") as folder:
        raw = Path(folder)
        extract(config.workspaces, raw, tokens=target.tokens, config=config)
        snapshot = build(raw)
    previous = {r["run_id"] for r in runs(target.root, target.storage)}
    counts = write_delta(snapshot, run_id, target.root, target.storage, config.replaceScope)
    snapshot_file(target, run_id, json.dumps({**snapshot, "runId": run_id}, default=str).encode("utf-8"))
    pruned = []
    if config.keepRuns:
        pruned = prune_candidates(runs(target.root, target.storage), keep_runs=config.keepRuns)
        delete_runs(pruned, target.root, target.storage)
    remove_snapshots(target, previous - {r["run_id"] for r in runs(target.root, target.storage)})
    result = {"runId": run_id, "extractedAt": snapshot["extractedAt"], "scope": snapshot["scope"],
              "nodes": len(snapshot["nodes"]), "edges": len(snapshot["edges"]), "gaps": len(snapshot["gaps"]),
              "tables": counts, "pruned": pruned}
    if sync_graph and (published := graph(target, config.graph)) is not None:
        result["graph"] = published
    return result


def delete(target: Target, run_ids: list[str]) -> dict:
    if not run_ids:
        raise ValueError("Select at least one run to delete")
    tables = delete_runs(run_ids, target.root, target.storage)
    remove_snapshots(target, run_ids)
    return _with_graph(target, {"runIds": run_ids, "tables": tables})


def prune(target: Target, keep_runs: int, older_than_days: int, dry_run: bool) -> dict:
    if keep_runs <= 0 and older_than_days <= 0:
        raise ValueError("Set keepRuns or olderThanDays")
    doomed = prune_candidates(runs(target.root, target.storage), keep_runs, older_than_days)
    tables = {} if dry_run else delete_runs(doomed, target.root, target.storage)
    result = {"runIds": doomed, "dryRun": dry_run, "tables": tables}
    if not dry_run and doomed:
        remove_snapshots(target, doomed)
        return _with_graph(target, result)
    return result


def _with_graph(target: Target, result: dict) -> dict:
    published = graph(target)
    return result if published is None else {**result, "graph": published}


def health(target: Target) -> dict:
    checked = _now()
    rows = health_rows(Fabric(target.tokens), runs(target.root, target.storage),
                       read_rows("lineage_items", target.root, target.storage), checked)
    write_rows("lineage_health", rows, target.root, target.storage, mode="overwrite")
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    return {"checkedAt": checked, "items": len(rows), "findings": counts}


def cleanup(target: Target, dry_run: bool) -> dict:
    """Remove runs whose scope workspaces were all deleted, then refresh the health findings."""
    all_runs = runs(target.root, target.storage)
    gone = gone_workspaces(Fabric(target.tokens), all_runs)
    doomed = stale_runs(all_runs, gone)
    tables = {} if dry_run else delete_runs(doomed, target.root, target.storage)
    if not dry_run:
        remove_snapshots(target, doomed)
    result = {"goneWorkspaces": sorted(gone), "runIds": doomed, "dryRun": dry_run, "tables": tables}
    if not dry_run:
        result["health"] = health(target)
        if doomed:
            return _with_graph(target, result)
    return result


def maintenance_due(maintenance: dict | None, now: datetime) -> bool:
    """Weekly maintenance runs on ``weekday`` (0 = Sunday ... 6 = Saturday, UTC)."""
    weekday = (maintenance or {}).get("weekday")
    return isinstance(weekday, int) and weekday == (now.weekday() + 1) % 7


def scheduled(target: Target, now: datetime | None = None) -> dict:
    """The schedule's job: scan the selected profiles, run weekly maintenance, check health and raise an alert.

    Driven by Files/config/schedule.json (written by the app); without it only the health check runs. Each step
    is isolated so one failure does not skip the rest, and failures are counted in the alert."""
    from .alerts import alert_row, ingest, read_json, sync_recipients
    now = now or datetime.now(timezone.utc)
    fabric = Fabric(target.tokens)
    schedule = read_json(fabric, target.workspace, target.lakehouse, "config/schedule.json") or {}
    profiles = {p["name"]: p for p in
                (read_json(fabric, target.workspace, target.lakehouse, "config/profiles.json") or {})
                .get("profiles", [])}
    steps: list[dict] = []
    wants_graph = False

    def step(name: str, work):
        try:
            result = work()
            steps.append({"step": name, "status": "succeeded", "result": result})
            return result
        except Exception as error:
            steps.append({"step": name, "status": "failed", "error": str(error)[:500]})
            return None

    for name in schedule.get("scans", []):
        profile = profiles.get(name)
        if profile is None:
            steps.append({"step": f"scan {name}", "status": "failed", "error": "profile not found"})
            continue
        config = ScanConfig.parse(profile["config"])
        wants_graph = wants_graph or config.graph
        step(f"scan {name}", lambda c=config: scan(target, c, sync_graph=False))
    maintenance = schedule.get("maintenance") or {}
    if maintenance_due(maintenance, now):
        keep, days = int(maintenance.get("keepRuns", 0)), int(maintenance.get("olderThanDays", 0))
        if keep > 0 or days > 0:
            step("prune", lambda: prune(target, keep, days, False))
        if maintenance.get("cleanup"):
            step("cleanup", lambda: cleanup(target, False))
        if maintenance.get("optimize"):
            step("optimize", lambda: {"tables": optimize_tables(target.root, target.storage,
                                                                int(maintenance.get("vacuumHours", 168)))})
    if steps:
        # One graph reload after all scans and maintenance; scans skip their own reload above.
        published = graph(target, wants_graph)
        if published is not None:
            steps.append({"step": "graph", "status": "failed" if "error" in published else "succeeded",
                          "result": published})
    checked = step("health", lambda: health(target)) or {"checkedAt": _now(), "findings": {}}
    failed = [s["step"] for s in steps if s["status"] == "failed"]
    result = {"steps": steps, "health": checked, "failed": failed}
    if schedule.get("alerts"):
        row = alert_row(checked["checkedAt"], checked["findings"], failed, schedule.get("appUrl", ""))
        if row:
            step("alert", lambda: ingest(fabric, target.workspace, row))
        admins = read_json(fabric, target.workspace, target.lakehouse, "config/admins.json") or {}
        emails = sorted({p["email"] for p in admins.get("people", []) if p.get("email")})
        step("recipients", lambda: sync_recipients(fabric, target.workspace, emails))
        result["failed"] = [s["step"] for s in steps if s["status"] == "failed"]
    return result


def main(action: str, lineage_lakehouse_id: str, lineage_workspace_id: str, config: str | dict | None = None,
         run_ids: list[str] | str | None = None, keep_runs: int = 0, older_than_days: int = 0,
         dry_run: bool = False, vacuum_hours: int = 168, auth: dict | str | None = None,
         tokens: TokenProvider | None = None, activity_id: str | None = None) -> dict:
    """Run one action and log it to ``lineage_activity`` (under ``activity_id`` when the caller supplies one, so the app can find its row); errors are logged and re-raised so the job fails."""
    if action not in ACTIONS:
        raise ValueError(f"action must be one of {', '.join(ACTIONS)}")
    if isinstance(auth, str):
        auth = json.loads(auth) if auth.strip() else None
    target = Target(lineage_workspace_id, lineage_lakehouse_id, tokens or _tokens(auth))
    activity = {"id": activity_id or str(uuid.uuid4()), "action": action, "started_at": _now()}
    summary = None
    try:
        if action == "scan":
            if config is None:
                raise ValueError("A scan needs a configuration")
            result = scan(target, ScanConfig.parse(config))
        elif action == "delete":
            result = delete(target, _ids(run_ids))
        elif action == "prune":
            result = prune(target, int(keep_runs), int(older_than_days), bool(dry_run))
        elif action == "health":
            result = health(target)
        elif action == "cleanup":
            result = cleanup(target, bool(dry_run))
        elif action == "graph":
            result = graph(target, True)
            if "error" in result:
                raise RuntimeError(f"Fabric Graph publish failed: {result['error']}")
        elif action == "scheduled":
            result = scheduled(target)
            if result["failed"]:
                summary = {"action": action, **result, "status": "failed"}
                raise RuntimeError(f"Scheduled steps failed: {', '.join(result['failed'])}")
        else:
            result = {"tables": optimize_tables(target.root, target.storage, int(vacuum_hours))}
        summary = {"action": action, **result, "status": "succeeded"}
    except Exception as error:
        if summary is None:
            summary = {"action": action, "status": "failed", "error": str(error),
                       "trace": traceback.format_exc(limit=5)}
        raise
    finally:
        try:
            write_rows("lineage_activity", [{**activity, "finished_at": _now(), "status": summary["status"],
                                             "summary": json.dumps(summary, default=str)}],
                       target.root, target.storage)
        finally:
            print(json.dumps(summary, default=str), flush=True)
    return summary


def run(workspace_ids: list[str] | str, lineage_lakehouse_id: str, lineage_workspace_id: str,
        auth: dict | None = None, max_items: int = 300, replace_scope: bool = True,
        tokens: TokenProvider | None = None) -> dict:
    """Backwards-compatible scan of the given workspaces with default settings."""
    config = {"workspaces": _ids(workspace_ids), "maxItems": max_items, "replaceScope": replace_scope}
    return main("scan", lineage_lakehouse_id, lineage_workspace_id, config=config, auth=auth, tokens=tokens)
