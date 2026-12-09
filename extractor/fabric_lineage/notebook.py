"""Entry point for a Fabric notebook: crawl, build and write the lineage Delta tables; delete runs on request."""
import json
import tempfile
import uuid
from pathlib import Path

from .fabric import STORAGE_SCOPE, TokenProvider, extract, notebook_tokens, spn_tokens
from .graph import build
from .tables import delete_runs, write_delta


def _tokens(auth: dict | None) -> TokenProvider:
    auth = auth or {}
    if auth.get("keyVaultUrl"):
        return spn_tokens(auth["tenantId"], auth["clientId"], auth["keyVaultUrl"], auth["secretName"])
    return notebook_tokens()


def _root(lineage_workspace_id: str, lineage_lakehouse_id: str) -> str:
    return f"abfss://{lineage_workspace_id}@onelake.dfs.fabric.microsoft.com/{lineage_lakehouse_id}/Tables"


def run(workspace_ids: list[str] | str, lineage_lakehouse_id: str, lineage_workspace_id: str,
        auth: dict | None = None, max_items: int = 300, replace_scope: bool = True,
        tokens: TokenProvider | None = None) -> dict:
    """Crawl the selected workspaces (following lineage into other workspaces) and append one run."""
    tokens = tokens or _tokens(auth)
    run_id = str(uuid.uuid4())
    with tempfile.TemporaryDirectory(prefix="lineage-") as folder:
        raw = Path(folder)
        extract(workspace_ids, raw, tokens=tokens, columns="delta", max_items=max_items)
        snapshot = build(raw)
    storage = {"bearer_token": tokens(STORAGE_SCOPE), "use_fabric_endpoint": "true"}
    counts = write_delta(snapshot, run_id, _root(lineage_workspace_id, lineage_lakehouse_id), storage, replace_scope)
    summary = {"action": "scan", "runId": run_id, "extractedAt": snapshot["extractedAt"],
               "scope": snapshot["scope"], "tables": counts}
    print(json.dumps(summary), flush=True)
    return summary


def delete(run_ids: list[str] | str, lineage_lakehouse_id: str, lineage_workspace_id: str,
           auth: dict | None = None, tokens: TokenProvider | None = None) -> dict:
    """Remove the given runs from every lineage table."""
    tokens = tokens or _tokens(auth)
    ids = [r.strip() for r in ([run_ids] if isinstance(run_ids, str) else run_ids) if r.strip()]
    storage = {"bearer_token": tokens(STORAGE_SCOPE), "use_fabric_endpoint": "true"}
    summary = {"action": "delete", "runIds": ids,
               "tables": delete_runs(ids, _root(lineage_workspace_id, lineage_lakehouse_id), storage)}
    print(json.dumps(summary), flush=True)
    return summary
