"""Read Fabric metadata for one workspace. Never reads business rows."""
import base64
import json
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests
from azure.identity import AzureCliCredential

API = "https://api.fabric.microsoft.com/v1"
FABRIC_SCOPE = "https://api.fabric.microsoft.com/.default"
STORAGE_SCOPE = "https://storage.azure.com/.default"
DEFINITION_TYPES = {"SemanticModel", "Report", "DataBuildToolJob"}
ONELAKE_URL = re.compile(r"onelake\.dfs\.fabric\.microsoft\.com/([0-9a-f-]{36})/([0-9a-f-]{36})", re.I)


class Fabric:
    def __init__(self, tenant: str | None = None):
        self.credential = AzureCliCredential(tenant_id=tenant, process_timeout=120)
        self.session = requests.Session()

    def request(self, method: str, url: str, scope: str = FABRIC_SCOPE, **kwargs):
        for _ in range(6):
            token = self.credential.get_token(scope).token
            response = self.session.request(method, url, timeout=60,
                                            headers={"Authorization": f"Bearer {token}"}, **kwargs)
            if response.status_code != 429:
                return response
            time.sleep(int(response.headers.get("Retry-After", 10)))
        response.raise_for_status()
        return response

    def get(self, path: str, **params) -> dict:
        response = self.request("GET", f"{API}{path}", params=params)
        if not response.ok:
            raise RuntimeError(f"GET {path} failed: {response.status_code} {response.text[:300]}")
        return response.json()

    def items(self, workspace: str) -> list[dict]:
        items, token = [], None
        while True:
            page = self.get(f"/workspaces/{workspace}/items",
                            **({"continuationToken": token} if token else {}))
            items += page["value"]
            token = page.get("continuationToken")
            if not token:
                return items

    def relations(self, workspace: str, item: str, direction: str) -> dict:
        return self.get(f"/workspaces/{workspace}/items/{item}/relations/{direction}", beta="true")

    def definition(self, workspace: str, item: dict) -> list[dict]:
        url = (f"{API}/workspaces/{workspace}/reports/{item['id']}/getDefinition?format=PBIR"
               if item["type"] == "Report"
               else f"{API}/workspaces/{workspace}/items/{item['id']}/getDefinition")
        response = self.request("POST", url)
        if response.status_code == 202:
            location = response.headers["Location"]
            for _ in range(90):
                time.sleep(int(response.headers.get("Retry-After", 2)))
                response = self.request("GET", location)
                response.raise_for_status()
                status = response.json().get("status")
                if status == "Failed":
                    raise RuntimeError(f"Definition failed for {item['displayName']}: {response.text[:300]}")
                if status == "Succeeded":
                    response = self.request("GET", location.rstrip("/") + "/result")
                    break
            else:
                raise TimeoutError(f"Definition timed out: {item['displayName']}")
        if not response.ok:
            raise RuntimeError(f"Definition of {item['displayName']} failed: "
                               f"{response.status_code} {response.text[:300]}")
        return response.json()["definition"]["parts"]

    def latest_dbt_manifest(self, workspace: str, job: str) -> tuple[dict, dict]:
        root = f"https://onelake.dfs.fabric.microsoft.com/{workspace}"
        paths, token = [], None
        while True:
            params = {"resource": "filesystem", "directory": f"{job}/Output",
                      "recursive": "true", "maxResults": 500}
            if token:
                params["continuation"] = token
            response = self.request("GET", root, STORAGE_SCOPE, params=params)
            if response.status_code == 404:
                break
            response.raise_for_status()
            paths += response.json().get("paths", [])
            token = response.headers.get("x-ms-continuation")
            if not token:
                break
        manifests = sorted((p for p in paths if p["name"].endswith("/target/manifest.json")),
                           key=lambda p: parsedate_to_datetime(p["lastModified"]), reverse=True)
        if not manifests:
            raise RuntimeError(f"dbt job {job} has no executed target/manifest.json in its Output")
        response = self.request("GET", f"{root}/{manifests[0]['name']}", STORAGE_SCOPE)
        response.raise_for_status()
        return response.json(), manifests[0]


def sql_columns(server: str, database: str, tenant: str | None) -> list[list]:
    import mssql_python
    connection = mssql_python.connect(
        f"Server={server};Database={database};Encrypt=yes;TrustServerCertificate=no",
        token_provider=AzureCliCredential(tenant_id=tenant, process_timeout=600),
    )
    try:
        cursor = connection.cursor()
        cursor.execute("""
            SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, DATA_TYPE, ORDINAL_POSITION
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA NOT IN ('sys', 'INFORMATION_SCHEMA', 'queryinsights')
            ORDER BY TABLE_SCHEMA, TABLE_NAME, ORDINAL_POSITION""")
        return [list(row) for row in cursor.fetchall()]
    finally:
        connection.close()


def write_parts(target: Path, parts: list[dict]) -> None:
    for part in parts:
        path = (target / part["path"]).resolve()
        if not path.is_relative_to(target.resolve()):
            raise ValueError(f"Definition path escapes output: {part['path']}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(base64.b64decode(part["payload"]))


def dump(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, default=str), encoding="utf-8")


def extract(workspace: str, raw: Path, tenant: str | None = None) -> None:
    """Capture item relations, definitions, dbt manifests and SQL column metadata."""
    fabric = Fabric(tenant)
    captured = datetime.now(timezone.utc).isoformat(timespec="seconds")
    ws = fabric.get(f"/workspaces/{workspace}")
    items = fabric.items(workspace)
    dump(raw / "capture.json", {"workspace": {"id": ws["id"], "displayName": ws["displayName"]},
                                "capturedAt": captured})
    dump(raw / "items.json", items)
    for item in items:
        print(f"{item['type']:<20} {item['displayName']}", flush=True)
        dump(raw / "relations" / f"{item['id']}.json", {
            direction: fabric.relations(workspace, item["id"], direction)
            for direction in ("upstream", "downstream")})
        if item["type"] in DEFINITION_TYPES:
            write_parts(raw / "definitions" / item["id"], fabric.definition(workspace, item))

    lakehouses: dict[str, str] = {}
    for item in items:
        if item["type"] != "DataBuildToolJob":
            continue
        content = json.loads((raw / "definitions" / item["id"] / "dbt-content.json").read_text("utf-8"))
        props = content["profile"]["connectionSettings"]["properties"]["typeProperties"]
        lakehouses[props["artifactId"]] = props.get("workspaceId", workspace)
        manifest, origin = fabric.latest_dbt_manifest(workspace, item["id"])
        dump(raw / "dbt" / item["id"] / "manifest.json", manifest)
        dump(raw / "dbt" / item["id"] / "origin.json", origin)
    for model in (raw / "definitions").glob("*/definition/expressions.tmdl"):
        for ws_id, lh_id in ONELAKE_URL.findall(model.read_text("utf-8")):
            lakehouses.setdefault(lh_id.lower(), ws_id.lower())

    for lakehouse, lh_workspace in lakehouses.items():
        info = fabric.get(f"/workspaces/{lh_workspace}/lakehouses/{lakehouse}")
        endpoint = (info.get("properties", {}).get("sqlEndpointProperties") or {})
        if not endpoint.get("connectionString"):
            raise RuntimeError(f"Lakehouse {info['displayName']} has no provisioned SQL analytics endpoint")
        rows = sql_columns(endpoint["connectionString"], info["displayName"], tenant)
        if not rows:
            raise RuntimeError(f"No SQL column metadata for lakehouse {info['displayName']}")
        dump(raw / "sql" / f"{lakehouse}.json", {
            "lakehouse": lakehouse, "workspace": lh_workspace, "displayName": info["displayName"],
            "sqlEndpoint": endpoint.get("id"), "capturedAt": captured, "columns": rows})
        print(f"{len(rows)} columns from {info['displayName']} (metadata only)", flush=True)
