"""Health alerts: one row per alerting run in the Eventhouse table ``HealthAlerts``, which a Fabric Activator rule
watches to send a Teams message to every lineage admin. The Activator's recipients follow ``admins.json``."""
import base64
import json
import re
import time
from datetime import datetime

from .fabric import API, KUSTO_SCOPE, ONELAKE, STORAGE_SCOPE, Fabric

DATABASE = "lineage_alerts"
TABLE = "HealthAlerts"
REFLEX = "lineage_health_alerts"
PROBLEMS = ("missing", "renamed", "changed", "workspace_missing")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def read_json(fabric: Fabric, workspace: str, lakehouse: str, path: str) -> dict | None:
    response = fabric.request("GET", f"{ONELAKE}/{workspace}/{lakehouse}/Files/{path}", scope=STORAGE_SCOPE)
    if response.status_code == 404:
        return None
    if not response.ok:
        raise RuntimeError(f"OneLake read of {path} failed: {response.status_code}")
    return json.loads(response.content or b"{}")


def alert_row(checked_at: str, findings: dict, failed: list[str], app_url: str) -> dict | None:
    """The alert for one scheduled run, or None when every item is healthy and every step succeeded."""
    counts = {status: int(findings.get(status, 0)) for status in PROBLEMS}
    total = sum(counts.values())
    if not total and not failed:
        return None
    parts = [f"{count} {status.replace('_', ' ')}" for status, count in counts.items() if count]
    if failed:
        parts.append(f"failed: {', '.join(failed)}")
    summary = "Lineage health: " + "; ".join(parts)
    return {"checked_at": checked_at, "findings": total, **counts, "failed_actions": len(failed),
            "summary": summary[:1000], "app_url": app_url}


def _kql(value) -> str:
    if isinstance(value, bool):
        return f"bool({str(value).lower()})"
    if isinstance(value, int):
        return f"int({value})"
    return json.dumps(_CONTROL.sub(" ", str(value)), ensure_ascii=False)


def ingest_command(row: dict) -> str:
    checked = datetime.fromisoformat(row["checked_at"]).strftime("%Y-%m-%dT%H:%M:%SZ")
    fields = [f"checked_at=datetime({checked})"] + [f"{k}={_kql(v)}" for k, v in row.items() if k != "checked_at"]
    return f".set-or-append {TABLE} <| print " + ", ".join(fields)


def ingest(fabric: Fabric, workspace: str, row: dict) -> dict:
    databases = fabric.get(f"/workspaces/{workspace}/kqlDatabases").get("value", [])
    database = next((d for d in databases if d["displayName"] == DATABASE), None)
    if not database:
        raise RuntimeError(f"KQL database {DATABASE} is not in the lineage workspace")
    uri = database["properties"]["queryServiceUri"]
    response = fabric.request("POST", f"{uri}/v1/rest/mgmt", scope=KUSTO_SCOPE,
                              json={"db": DATABASE, "csl": ingest_command(row)})
    if not response.ok:
        raise RuntimeError(f"Alert ingestion failed: {response.status_code} {response.text[:300]}")
    return {"database": DATABASE, "table": TABLE}


def set_recipients(entities: list[dict], emails: list[str]) -> bool:
    """Point every Teams action in the Activator's rules at ``emails``; returns whether anything changed."""
    changed = False
    wanted = [{"type": "string", "value": email} for email in emails]
    for entity in entities:
        definition = entity.get("payload", {}).get("definition", {})
        if entity.get("type") != "timeSeriesView-v1" or definition.get("type") != "Rule":
            continue
        instance = json.loads(definition["instance"])
        touched = False
        for step in instance.get("steps", []):
            for row in step.get("rows", []):
                if row.get("kind") != "TeamsMessage":
                    continue
                for argument in row.get("arguments", []):
                    if argument.get("name") == "recipients" and argument.get("values") != wanted:
                        argument["values"], touched = wanted, True
        if touched:
            definition["instance"] = json.dumps(instance)
            changed = True
    return changed


def _lro(fabric: Fabric, response):
    if response.status_code != 202:
        return response
    location = response.headers["Location"]
    for _ in range(40):
        time.sleep(int(response.headers.get("Retry-After", 3)))
        poll = fabric.request("GET", location)
        status = (poll.json() if poll.content else {}).get("status")
        if status == "Failed":
            raise RuntimeError(poll.text[:300])
        if status == "Succeeded":
            result = fabric.request("GET", f"{location}/result")
            return result if result.content else poll
    raise TimeoutError(location)


def sync_recipients(fabric: Fabric, workspace: str, emails: list[str]) -> dict:
    reflexes = fabric.get(f"/workspaces/{workspace}/reflexes").get("value", [])
    reflex = next((r for r in reflexes if r["displayName"] == REFLEX), None)
    if not reflex:
        return {"skipped": f"Activator {REFLEX} not found"}
    if not emails:
        return {"skipped": "no admin email addresses in admins.json"}
    base = f"{API}/workspaces/{workspace}/reflexes/{reflex['id']}"
    response = _lro(fabric, fabric.request("POST", f"{base}/getDefinition", json={}))
    if not response.ok:
        raise RuntimeError(f"Activator getDefinition failed: {response.status_code}")
    parts = response.json()["definition"]["parts"]
    part = next(p for p in parts if p["path"] == "ReflexEntities.json")
    entities = json.loads(base64.b64decode(part["payload"]))
    if not set_recipients(entities, emails):
        return {"recipients": len(emails), "updated": False}
    payload = base64.b64encode(json.dumps(entities).encode("utf-8")).decode()
    update = _lro(fabric, fabric.request("POST", f"{base}/updateDefinition", json={"definition": {"parts": [
        {"path": "ReflexEntities.json", "payload": payload, "payloadType": "InlineBase64"}]}}))
    if not update.ok:
        raise RuntimeError(f"Activator updateDefinition failed: {update.status_code} {update.text[:300]}")
    return {"recipients": len(emails), "updated": True}
