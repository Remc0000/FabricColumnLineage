"""Read Fabric metadata for one workspace. Never reads business rows."""
import base64
import json
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable

import requests

from .config import ScanConfig
from .powerbi import SQL_DATABASE

API = "https://api.fabric.microsoft.com/v1"
ONELAKE = "https://onelake.dfs.fabric.microsoft.com"
FABRIC_SCOPE = "fabric"
STORAGE_SCOPE = "storage"
KUSTO_SCOPE = "kusto"
SCOPES = {FABRIC_SCOPE: "https://api.fabric.microsoft.com/.default",
          STORAGE_SCOPE: "https://storage.azure.com/.default",
          KUSTO_SCOPE: "https://kusto.kusto.windows.net/.default"}
TokenProvider = Callable[[str], str]
DEFINITION_TYPES = {"SemanticModel", "Report", "DataBuildToolJob"}
ONELAKE_URL = re.compile(r"onelake\.dfs\.fabric\.microsoft\.com/([0-9a-f-]{36})/([0-9a-f-]{36})", re.I)


def cli_tokens(tenant: str | None = None) -> TokenProvider:
    """Tokens from the signed-in Azure CLI account (local runs)."""
    from azure.identity import AzureCliCredential
    credential = AzureCliCredential(tenant_id=tenant, process_timeout=120)
    return lambda scope: credential.get_token(SCOPES[scope]).token


def notebook_tokens() -> TokenProvider:
    """Tokens of the identity running a Fabric notebook."""
    import notebookutils  # type: ignore[import-not-found]
    audiences = {FABRIC_SCOPE: "pbi", STORAGE_SCOPE: "storage", KUSTO_SCOPE: "kusto"}
    return lambda scope: notebookutils.credentials.getToken(audiences[scope])


def spn_tokens(tenant: str, client_id: str, key_vault_url: str, secret_name: str) -> TokenProvider:
    """Tokens of a service principal whose secret is read from Key Vault by the notebook identity."""
    import notebookutils  # type: ignore[import-not-found]
    from azure.identity import ClientSecretCredential
    credential = ClientSecretCredential(tenant, client_id,
                                        notebookutils.credentials.getSecret(key_vault_url, secret_name))
    return lambda scope: credential.get_token(SCOPES[scope]).token


DELTA_TO_SQL = {"string": "varchar", "long": "bigint", "integer": "int", "short": "smallint", "byte": "smallint",
                "double": "float", "float": "real", "boolean": "bit", "date": "date", "timestamp": "datetime2",
                "timestamp_ntz": "datetime2", "binary": "varbinary"}


def sql_type(delta_type: str) -> str:
    """Name a Delta primitive type the way the SQL analytics endpoint reports it."""
    base = delta_type.split("(")[0]
    return "decimal" if base == "decimal" else DELTA_TO_SQL.get(base, base)


class Fabric:
    def __init__(self, tokens: TokenProvider):
        self.tokens = tokens
        self.session = requests.Session()

    def request(self, method: str, url: str, scope: str = FABRIC_SCOPE, **kwargs):
        for _ in range(6):
            token = self.tokens(scope)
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

    def list_paths(self, workspace: str, directory: str, recursive: bool) -> list[dict]:
        root = f"{ONELAKE}/{workspace}"
        paths, token = [], None
        while True:
            params = {"resource": "filesystem", "directory": directory,
                      "recursive": str(recursive).lower(), "maxResults": 5000}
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
        return paths

    def latest_dbt_manifest(self, workspace: str, job: str) -> tuple[dict, dict]:
        root = f"{ONELAKE}/{workspace}"
        paths = self.list_paths(workspace, f"{job}/Output", recursive=True)
        manifests = sorted((p for p in paths if p["name"].endswith("/target/manifest.json")),
                           key=lambda p: parsedate_to_datetime(p["lastModified"]), reverse=True)
        if not manifests:
            raise RuntimeError(f"dbt job {job} has no executed target/manifest.json in its Output")
        response = self.request("GET", f"{root}/{manifests[0]['name']}", STORAGE_SCOPE)
        response.raise_for_status()
        return response.json(), manifests[0]

    def delta_columns(self, workspace: str, lakehouse: str) -> list[list]:
        """Column metadata from each table's Delta log schema; never reads data files."""
        from deltalake import DeltaTable
        tables = [p["name"].split("/")[2:] for p in self.list_paths(workspace, f"{lakehouse}/Tables", recursive=True)
                  if p["name"].endswith("/_delta_log") and p.get("isDirectory") == "true"]
        rows = []
        for parts in sorted(tables):
            schema, table = (parts[0], parts[1]) if len(parts) == 3 else ("dbo", parts[0])
            uri = f"abfss://{workspace}@onelake.dfs.fabric.microsoft.com/{lakehouse}/Tables/{'/'.join(parts[:-1])}"
            fields = DeltaTable(uri, storage_options={"bearer_token": self.tokens(STORAGE_SCOPE),
                                                      "use_fabric_endpoint": "true"}).schema().fields
            rows += [[schema, table, field.name, sql_type(getattr(field.type, "type", "struct")), position]
                     for position, field in enumerate(fields, 1)]
        return rows


def sql_columns(server: str, database: str, tenant: str | None) -> list[list]:
    import mssql_python
    from azure.identity import AzureCliCredential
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


COLUMN_METHODS = {
    "sql": ("SQL analytics endpoint columns", "INFORMATION_SCHEMA.COLUMNS (metadata only)"),
    "delta": ("Delta table schemas", "OneLake Tables/*/_delta_log schema (metadata only)"),
    "ddl": ("Warehouse table DDL", "Warehouse getDefinition CREATE TABLE scripts (metadata only)"),
}
STORE_TYPES = {"Lakehouse", "Warehouse"}
PRODUCER_TYPES = {"DataBuildToolJob", "Notebook", "DataPipeline"}


DBT_PARTS = ("dbt-content.json", "dbtjob-content.json")


def dbt_content(folder: Path) -> tuple[dict, Path] | None:
    """The dbt job content part; it has been returned under both documented part names."""
    for name in DBT_PARTS:
        if (folder / name).exists():
            return json.loads((folder / name).read_text("utf-8") or "{}"), folder / name
    return None


def dbt_target(content: dict) -> dict:
    """Profile connection properties; Lakehouse jobs nest them under typeProperties, Warehouse jobs do not."""
    props = content.get("profile", {}).get("connectionSettings", {}).get("properties", {}) or {}
    return props.get("typeProperties") or props


def bindings(item: dict, folder: Path) -> list[dict]:
    """Stores an item is bound to by its own definition: {workspaceId, id, relation}."""
    ws = item["workspaceId"]
    found = []
    if item["type"] == "DataBuildToolJob" and dbt_content(folder):
        props = dbt_target(dbt_content(folder)[0])
        if props.get("artifactId"):
            found.append({"workspaceId": (props.get("workspaceId") or ws).lower(), "id": props["artifactId"].lower(),
                          "relation": "dbt target"})
    elif item["type"] == "Notebook" and (folder / "notebook-content.py").exists():
        from .spark import parse_notebook
        meta = parse_notebook((folder / "notebook-content.py").read_text("utf-8")).meta.get("dependencies", {})
        lakehouse, warehouse = meta.get("lakehouse") or {}, meta.get("warehouse") or {}
        lh_ws = (lakehouse.get("default_lakehouse_workspace_id") or ws).lower()
        if lakehouse.get("default_lakehouse"):
            found.append({"workspaceId": lh_ws, "id": lakehouse["default_lakehouse"].lower(),
                          "relation": "notebook default lakehouse"})
        for known in lakehouse.get("known_lakehouses") or []:
            if known.get("id") and known["id"].lower() != (lakehouse.get("default_lakehouse") or "").lower():
                found.append({"workspaceId": lh_ws, "id": known["id"].lower(), "relation": "notebook lakehouse"})
        for known in [{"id": warehouse.get("default_warehouse")}, *(warehouse.get("known_warehouses") or [])]:
            if known.get("id"):
                found.append({"workspaceId": ws, "id": known["id"].lower(), "relation": "notebook warehouse"})
    elif item["type"] == "DataPipeline" and (folder / "pipeline-content.json").exists():
        from .pipeline import copies
        content = json.loads((folder / "pipeline-content.json").read_text("utf-8") or "{}")
        for copy in copies(content, ws):
            found += [{"workspaceId": e.workspace, "id": e.item, "relation": f"pipeline copy {side}"}
                      for side, e in (("source", copy.source), ("sink", copy.sink)) if e]
    elif item["type"] == "SemanticModel":
        for path in folder.rglob("expressions.tmdl"):
            text = path.read_text("utf-8")
            found += [{"workspaceId": w.lower(), "id": i.lower(), "relation": "Direct Lake source"}
                      for w, i in ONELAKE_URL.findall(text)]
            found += [{"workspaceId": "", "id": i.lower(), "relation": "Direct Lake source"}
                      for _, i in SQL_DATABASE.findall(text)]
    unique = {(b["workspaceId"], b["id"]): b for b in found}
    return list(unique.values())


class Crawl:
    """Follow item relations and definition bindings across workspaces from a scope of seed workspaces."""

    def __init__(self, fabric: Fabric, raw: Path, max_items: int, config: ScanConfig | None = None):
        self.fabric, self.raw, self.max_items = fabric, raw, max_items
        self.config = config
        self.scope: set[str] = set()
        self.items: dict[str, dict] = {}
        self.workspaces: dict[str, str] = {}
        self.listed: dict[str, list[dict]] = {}
        self.up: set[str] = set()
        self.down: set[str] = set()
        self.related: set[str] = set()
        self.defined: set[str] = set()
        self.inspected: set[str] = set()
        self.lakehouses: dict[str, dict] = {}
        self.bindings: list[dict] = []
        self.gaps: list[str] = []

    def workspace(self, ws: str) -> str | None:
        if ws not in self.workspaces:
            try:
                self.workspaces[ws] = self.fabric.get(f"/workspaces/{ws}")["displayName"]
            except RuntimeError as error:
                self.gaps.append(f"Workspace {ws} is not accessible to the extracting identity ({_status(error)})")
                self.workspaces[ws] = None
        return self.workspaces[ws]

    def listing(self, ws: str) -> list[dict]:
        if ws not in self.listed:
            self.listed[ws] = []
            if self.workspace(ws):
                try:
                    self.listed[ws] = [{**item, "id": item["id"].lower(), "workspaceId": ws}
                                       for item in self.fabric.items(ws)]
                except RuntimeError as error:
                    self.gaps.append(f"Items of workspace {self.workspaces[ws]} could not be listed ({_status(error)})")
        return self.listed[ws]

    def allowed(self, item: dict, reason: str) -> bool:
        """Apply the exclusions and the cross-workspace switch of the scan configuration."""
        config, ws = self.config, item["workspaceId"].lower()
        if config is None:
            return True
        name = f"{item['type']} {item.get('displayName', item['id'])}"
        if item["id"].lower() in config.excludeItems or ws in config.excludeWorkspaces:
            self.gaps.append(f"{name} ({reason}) is excluded by the scan configuration; lineage stops there")
            return False
        if not config.crossWorkspace and ws not in self.scope:
            self.gaps.append(f"{name} ({reason}) lies in workspace {self.workspace(ws) or ws} outside the scan "
                             f"scope; cross-workspace lineage is switched off")
            return False
        return True

    def add(self, item: dict, up: bool, down: bool, reason: str) -> bool:
        id = item["id"].lower()
        if id not in self.items:
            if not self.allowed(item, reason):
                return False
            if len(self.items) >= self.max_items:
                self.gaps.append(f"Crawl limit of {self.max_items} items reached; {item.get('displayName', id)} "
                                 f"({reason}) and further items were not captured")
                return False
            self.items[id] = {"id": id, "type": item["type"], "displayName": item.get("displayName", id),
                              "workspaceId": item["workspaceId"].lower()}
            self.workspace(self.items[id]["workspaceId"])
        changed = (up and id not in self.up) or (down and id not in self.down)
        if up:
            self.up.add(id)
        if down:
            self.down.add(id)
        return changed

    def resolve(self, ws: str, id: str, reason: str, up: bool = True) -> dict | None:
        id = id.lower()
        if id in self.items:
            self.add(self.items[id], up, False, reason)
            return self.items[id]
        candidates = [ws] if ws else list(self.listed)
        for workspace in candidates:
            match = next((item for item in self.listing(workspace) if item["id"] == id), None)
            if match:
                self.add(match, up, False, reason)
                return self.items.get(id)
        self.gaps.append(f"{reason}: item {id}{' in workspace ' + ws if ws else ''} is not accessible or not found")
        return None

    def seeds(self, scope: list[str]) -> list[dict]:
        config = self.config
        found = [item for ws in scope for item in self.listing(ws)]
        if config and config.items:
            missing = set(config.items) - {item["id"] for item in found}
            self.gaps += [f"Seed item {id} was not found in the scanned workspaces" for id in sorted(missing)]
            found = [item for item in found if item["id"] in config.items]
        if config and config.itemTypes:
            found = [item for item in found if item["type"] in config.itemTypes]
        return found

    def run(self, scope: list[str], definitions: set[str]) -> None:
        self.scope = set(scope)
        direction = self.config.direction if self.config else "both"
        for item in self.seeds(scope):
            self.add(item, direction != "downstream", direction != "upstream", "scope")
        while True:
            changed = False
            for id in list(self.items):
                item = self.items[id]
                if id not in self.related:
                    self.related.add(id)
                    changed = True
                    self.relations(item)
                if item["type"] in definitions and id not in self.defined:
                    self.defined.add(id)
                    changed = True
                    self.definition(item)
                if item["type"] in {"Lakehouse", "SQLEndpoint"} and id not in self.inspected and id in self.up:
                    self.inspected.add(id)
                    changed = True
                    self.lakehouse(item) if item["type"] == "Lakehouse" else self.endpoint(item)
            if self.producers(definitions):
                changed = True
            if not changed:
                return

    def relations(self, item: dict) -> None:
        result = {}
        for direction in ("upstream", "downstream"):
            if (direction == "upstream" and item["id"] not in self.up) or \
                    (direction == "downstream" and item["id"] not in self.down):
                continue
            try:
                result[direction] = self.fabric.relations(item["workspaceId"], item["id"], direction)
            except RuntimeError as error:
                self.gaps.append(f"{item['type']} {item['displayName']}: {direction} relations unavailable "
                                 f"({_status(error)})")
                continue
            for ws in result[direction].get("workspaces", []):
                self.workspaces.setdefault(ws["id"].lower(), ws.get("displayName"))
            for related in result[direction].get("items", []):
                if related["id"].lower() != item["id"] and related.get("workspaceId"):
                    self.add(related, direction == "upstream", direction == "downstream",
                             f"{direction} of {item['displayName']}")
        dump(self.raw / "relations" / f"{item['id']}.json", result)

    def definition(self, item: dict) -> None:
        folder = self.raw / "definitions" / item["id"]
        try:
            write_parts(folder, self.fabric.definition(item["workspaceId"], item))
        except (RuntimeError, TimeoutError) as error:
            self.gaps.append(f"{item['type']} {item['displayName']}: definition unavailable ({_status(error)})")
            return
        if item["id"] in self.up or item["type"] in {"SemanticModel", *PRODUCER_TYPES}:
            for binding in bindings(item, folder):
                store = self.resolve(binding["workspaceId"], binding["id"],
                                     f"{item['type']} {item['displayName']} {binding['relation']}")
                if store:
                    self.bindings.append({"item": item["id"], "dependsOn": store["id"], "type": binding["relation"],
                                          "source": f"{item['type']} definition"})

    def lakehouse(self, item: dict) -> None:
        ws = item["workspaceId"]
        try:
            info = self.fabric.get(f"/workspaces/{ws}/lakehouses/{item['id']}")
        except RuntimeError as error:
            self.gaps.append(f"Lakehouse {item['displayName']}: properties unavailable ({_status(error)})")
            return
        shortcuts = []
        try:
            shortcuts = self.fabric.get(f"/workspaces/{ws}/items/{item['id']}/shortcuts").get("value", [])
        except RuntimeError as error:
            self.gaps.append(f"Lakehouse {item['displayName']}: shortcuts unavailable ({_status(error)})")
        self.lakehouses[item["id"]] = {"info": info, "shortcuts": shortcuts}
        for shortcut in shortcuts:
            target = shortcut.get("target", {})
            onelake = target.get("oneLake")
            label = f"Shortcut {item['displayName']}/{shortcut.get('path', '')}/{shortcut.get('name', '')}"
            if not onelake:
                kind = next((k for k in target if k != "type"), target.get("type", "external"))
                self.gaps.append(f"{label} points to external {kind} storage; lineage stops at the shortcut")
                continue
            store = self.resolve(onelake["workspaceId"], onelake["itemId"], label)
            if store:
                self.bindings.append({"item": item["id"], "dependsOn": store["id"], "type": "OneLake shortcut",
                                      "source": "Lakehouse shortcuts API"})

    def endpoint(self, item: dict) -> None:
        for candidate in self.listing(item["workspaceId"]):
            if candidate["type"] != "Lakehouse":
                continue
            if candidate["id"] not in self.lakehouses:
                self.add(candidate, False, False, "SQL endpoint lookup")
                try:
                    info = self.fabric.get(f"/workspaces/{item['workspaceId']}/lakehouses/{candidate['id']}")
                except RuntimeError:
                    continue
                endpoint = (info.get("properties", {}).get("sqlEndpointProperties") or {}).get("id", "")
                if endpoint.lower() != item["id"]:
                    continue
            self.add(candidate, True, False, f"SQL analytics endpoint {item['displayName']}")
            self.bindings.append({"item": item["id"], "dependsOn": candidate["id"], "type": "SQL analytics endpoint",
                                  "source": "Lakehouse properties"})
            return

    def producers(self, definitions: set[str]) -> bool:
        """Add dbt jobs and notebooks in reached store workspaces that write to a reached store."""
        stores = {id for id, item in self.items.items() if item["type"] in STORE_TYPES and id in self.up}
        changed = False
        for ws in sorted({self.items[id]["workspaceId"] for id in stores}):
            for candidate in self.listing(ws):
                if candidate["type"] not in PRODUCER_TYPES or candidate["id"] in self.items \
                        or candidate["type"] not in definitions:
                    continue
                folder = self.raw / "candidates" / candidate["id"]
                if not folder.exists():
                    try:
                        write_parts(folder, self.fabric.definition(ws, candidate))
                    except (RuntimeError, TimeoutError) as error:
                        folder.mkdir(parents=True, exist_ok=True)
                        self.gaps.append(f"{candidate['type']} {candidate['displayName']}: definition unavailable "
                                         f"({_status(error)})")
                        continue
                if any(b["id"] in stores for b in bindings(candidate, folder)):
                    changed |= self.add(candidate, True, False, "writes to a reached store")
        return changed


def _status(error: Exception) -> str:
    text = str(error)
    match = re.search(r"failed: (\d{3})", text)
    code = re.search(r'"errorCode"\s*:\s*"([^"]+)"', text)
    if match:
        return f"HTTP {match.group(1)}" + (f" {code.group(1)}" if code else "")
    return text.splitlines()[0][:160]


def extract(workspaces: list[str] | str, raw: Path, tenant: str | None = None, tokens: TokenProvider | None = None,
            columns: str = "sql", max_items: int = 300, config: ScanConfig | None = None) -> None:
    """Crawl the selected workspaces plus everything up- and downstream, then capture metadata only."""
    if config is not None:
        workspaces, columns, max_items = config.workspaces, config.columns, config.maxItems
    if columns not in {"sql", "delta"}:
        raise ValueError("columns must be 'sql' or 'delta'")
    scope = [w.strip().lower() for w in ([workspaces] if isinstance(workspaces, str) else workspaces) if w.strip()]
    if not scope:
        raise ValueError("Select at least one workspace")
    fabric = Fabric(tokens or cli_tokens(tenant))
    import shutil
    for stale in ("definitions", "relations", "stores", "dbt", "candidates", "sql"):
        shutil.rmtree(raw / stale, ignore_errors=True)
    captured = datetime.now(timezone.utc).isoformat(timespec="seconds")
    disabled = config.disabled_types if config else set()
    definitions = (DEFINITION_TYPES | {"Warehouse", "Notebook", "DataPipeline"}) - disabled
    crawl = Crawl(fabric, raw, max_items, config)
    crawl.run(scope, definitions)
    for item in crawl.items.values():
        if item["type"] in disabled:
            crawl.gaps.append(f"{item['type']} {item['displayName']}: parsing is switched off in the scan "
                              f"configuration; only item-level relations are captured")
    items = sorted(crawl.items.values(), key=lambda item: (item["workspaceId"], item["type"], item["displayName"]))
    for item in items:
        print(f"{crawl.workspaces.get(item['workspaceId']) or item['workspaceId']:<24} "
              f"{item['type']:<20} {item['displayName']}", flush=True)

    for id, item in crawl.items.items():
        if item["type"] == "DataBuildToolJob" and id in crawl.up and (raw / "definitions" / id).exists():
            try:
                manifest, origin = fabric.latest_dbt_manifest(item["workspaceId"], id)
            except RuntimeError as error:
                crawl.gaps.append(f"dbt job {item['displayName']}: {_status(error)}")
                continue
            dump(raw / "dbt" / id / "manifest.json", manifest)
            dump(raw / "dbt" / id / "origin.json", origin)

    for id, item in crawl.items.items():
        if item["type"] not in STORE_TYPES or id not in crawl.up:
            continue
        ws = item["workspaceId"]
        store = {"id": id, "type": item["type"], "workspace": ws, "displayName": item["displayName"],
                 "capturedAt": captured, "sqlEndpoint": None, "shortcuts": []}
        if item["type"] == "Warehouse":
            from .warehouse import table_columns
            folder = raw / "definitions" / id
            if not folder.exists():
                continue
            rows, gaps = table_columns(folder)
            crawl.gaps += [f"Warehouse {item['displayName']}: {gap}" for gap in gaps]
            method = "ddl"
        else:
            details = crawl.lakehouses.get(id)
            if details is None:
                continue
            endpoint = details["info"].get("properties", {}).get("sqlEndpointProperties") or {}
            store["sqlEndpoint"] = (endpoint.get("id") or "").lower() or None
            store["shortcuts"] = details["shortcuts"]
            try:
                if columns == "delta":
                    rows = fabric.delta_columns(ws, id)
                elif not endpoint.get("connectionString"):
                    raise RuntimeError("no provisioned SQL analytics endpoint")
                else:
                    rows = sql_columns(endpoint["connectionString"], item["displayName"], tenant)
            except Exception as error:  # one unreadable store must not stop the whole crawl
                crawl.gaps.append(f"Lakehouse {item['displayName']}: column metadata unavailable ({_status(error)})")
                continue
            method = columns
        label, source = COLUMN_METHODS[method]
        dump(raw / "stores" / f"{id}.json", {**store, "method": method, "label": label, "source": source,
                                             "columns": rows})
        print(f"{len(rows)} columns from {item['displayName']} ({label})", flush=True)

    dump(raw / "capture.json", {
        "scope": [{"id": ws, "displayName": crawl.workspaces.get(ws)} for ws in scope],
        "config": json.loads(config.to_json()) if config else None,
        "workspaces": {ws: name for ws, name in crawl.workspaces.items() if name},
        "capturedAt": captured})
    dump(raw / "items.json", items)
    dump(raw / "bindings.json", crawl.bindings)
    dump(raw / "gaps.json", sorted(set(crawl.gaps)))
