"""Deploy the extractor into a Fabric workspace: the wheel goes to the lineage lakehouse (Files/lib) and a Python
notebook runs ``notebook.main`` with job parameters, so scans and maintenance run entirely inside Fabric."""
import base64
import json
import time
from pathlib import Path

from .fabric import API, ONELAKE, STORAGE_SCOPE, Fabric

NOTEBOOK_NAME = "lineage_extractor"
# Fabric schedules cannot pass notebook parameters, so the default action is the scheduled job.
PARAMETERS = {"action": "scheduled", "config": "", "run_ids": "", "keep_runs": 0, "older_than_days": 0,
              "dry_run": False, "vacuum_hours": 168, "activity_id": "", "auth": ""}


def _meta(value: dict) -> str:
    return "\n".join(f"# META {line}" for line in json.dumps(value, indent=2).splitlines())


def notebook_source(workspace: str, lakehouse: str, wheel: str) -> str:
    """Fabric Python (non-Spark) notebook: parameters cell, wheel install from OneLake, one ``main`` call."""
    header = {"kernel_info": {"name": "jupyter", "jupyter_kernel_name": "python3.11"},
              "dependencies": {"lakehouse": {"default_lakehouse": lakehouse, "default_lakehouse_name": "lineage_lh",
                                             "default_lakehouse_workspace_id": workspace}}}
    cell = _meta({"language": "python", "language_group": "jupyter_python"})
    parameters = "\n".join(f"{key} = {value!r}" for key, value in PARAMETERS.items())
    files = f"abfss://{workspace}@onelake.dfs.fabric.microsoft.com/{lakehouse}/Files"
    # Failures are written to Files/logs/<activity_id>.txt because job APIs only report "statement failed".
    install = ("import importlib, json, subprocess, sys, traceback, uuid\n"
               "activity_id = activity_id or str(uuid.uuid4())\n"
               f'LOG = f"{files}/logs/{{activity_id}}.txt"\n\n'
               "def fail(text):\n"
               "    notebookutils.fs.put(LOG, text[-60000:], True)\n"
               "    raise RuntimeError(text[-2000:])\n\n"
               f'wheel = "{wheel}"\n'
               "try:\n"
               f'    notebookutils.fs.cp(f"{files}/lib/{{wheel}}", f"file:/tmp/{{wheel}}")\n'
               "    # Pinned minimums: the runtime's preinstalled deltalake is too old for schema_mode='merge'.\n"
               "    packages = [f\"/tmp/{wheel}\", \"deltalake>=0.25\", \"pyarrow>=14\"]\n"
               "    pip = subprocess.run([sys.executable, \"-m\", \"pip\", \"install\", \"-q\", \"--no-input\", *packages],\n"
               "                         capture_output=True, text=True)\n"
               "except Exception:\n"
               "    fail(traceback.format_exc())\n"
               "if pip.returncode:\n"
               "    fail(pip.stdout + pip.stderr)\n"
               "importlib.invalidate_caches()")
    run = ("try:\n"
           "    from fabric_lineage.notebook import main\n"
           f'    summary = main(action, "{lakehouse}", "{workspace}", config=config or None, run_ids=run_ids,\n'
           "                   keep_runs=keep_runs, older_than_days=older_than_days, dry_run=dry_run,\n"
           "                   vacuum_hours=vacuum_hours, auth=auth or None, activity_id=activity_id)\n"
           "except Exception:\n"
           "    fail(traceback.format_exc())\n"
           "notebookutils.notebook.exit(json.dumps(summary, default=str)[:8000])")
    return "\n\n".join([
        "# Fabric notebook source", "# METADATA ********************", _meta(header),
        "# MARKDOWN ********************",
        "# MARKDOWN # Fabric column lineage extractor\n# MARKDOWN Run by the management app with job parameters. "
        "Actions: scan, delete, prune, health, cleanup, optimize, scheduled (default: the "
        "Fabric schedule's job, driven by Files/config/schedule.json).",
        "# PARAMETERS CELL ********************", parameters, "# METADATA ********************", cell,
        "# CELL ********************", install, "# METADATA ********************", cell,
        "# CELL ********************", run, "# METADATA ********************", cell, ""])


def _wait(fabric: Fabric, response):
    if response.status_code != 202:
        return response
    location = response.headers["Location"]
    for _ in range(60):
        time.sleep(int(response.headers.get("Retry-After", 3)))
        poll = fabric.request("GET", location)
        status = (poll.json() if poll.content else {}).get("status")
        if status == "Failed":
            raise RuntimeError(poll.text[:500])
        if status == "Succeeded":
            return poll
    raise TimeoutError(location)


def upload(fabric: Fabric, workspace: str, lakehouse: str, path: str, data: bytes) -> None:
    url = f"{ONELAKE}/{workspace}/{lakehouse}/Files/{path}"
    steps = [("PUT", f"{url}?resource=file", b""), ("PATCH", f"{url}?action=append&position=0", data),
             ("PATCH", f"{url}?action=flush&position={len(data)}", b"")]
    for method, target, body in steps:
        response = fabric.request(method, target, scope=STORAGE_SCOPE, data=body)
        if not response.ok:
            raise RuntimeError(f"OneLake {method} {path}: {response.status_code} {response.text[:300]}")


def deploy(fabric: Fabric, workspace: str, lakehouse: str, wheel: Path, name: str = NOTEBOOK_NAME) -> dict:
    """Upload the wheel and create or update the notebook; returns the notebook item."""
    upload(fabric, workspace, lakehouse, f"lib/{wheel.name}", wheel.read_bytes())
    source = notebook_source(workspace, lakehouse, wheel.name).encode("utf-8")
    definition = {"parts": [{"path": "notebook-content.py", "payload": base64.b64encode(source).decode(),
                             "payloadType": "InlineBase64"}]}
    existing = next((i for i in fabric.items(workspace) if i["type"] == "Notebook" and i["displayName"] == name), None)
    if existing:
        response = _wait(fabric, fabric.request(
            "POST", f"{API}/workspaces/{workspace}/notebooks/{existing['id']}/updateDefinition",
            json={"definition": definition}))
    else:
        response = _wait(fabric, fabric.request("POST", f"{API}/workspaces/{workspace}/notebooks",
                                                json={"displayName": name, "definition": definition}))
    if not response.ok:
        raise RuntimeError(f"Notebook deploy failed: {response.status_code} {response.text[:300]}")
    return next(i for i in fabric.items(workspace) if i["type"] == "Notebook" and i["displayName"] == name)
