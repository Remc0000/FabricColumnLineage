"""CLI: python -m fabric_lineage extract|build|run --workspace <id>, or deploy --lineage-workspace <id> --lineage-lakehouse <id> --wheel <file>."""
import argparse
import json
import os
from pathlib import Path

from .config import ScanConfig
from .fabric import extract
from .graph import build, write

ROOT = Path(__file__).resolve().parents[2]


def main() -> None:
    parser = argparse.ArgumentParser(prog="fabric_lineage", description=__doc__)
    parser.add_argument("command", choices=["extract", "build", "run", "deploy"])
    parser.add_argument("--workspace", action="append", default=[],
                        help="Fabric workspace ID to scan; repeat for several. Lineage is followed into other "
                             "workspaces as far as the identity can read")
    parser.add_argument("--max-items", type=int, default=300, help="Crawl limit across all workspaces")
    parser.add_argument("--tenant", default=os.environ.get("FABRIC_TENANT_ID"),
                        help="Entra tenant ID; defaults to FABRIC_TENANT_ID or the Azure CLI default")
    parser.add_argument("--columns", choices=["sql", "delta"], default="sql",
                        help="Read column metadata from the SQL analytics endpoint or the Delta logs")
    parser.add_argument("--raw", type=Path, default=ROOT / "extractor" / "raw")
    parser.add_argument("--output", type=Path, default=ROOT / "packages" / "frontend" / "public" / "lineage.json")
    parser.add_argument("--config", type=Path,
                        help="Scan configuration JSON file (see specs/lineage.md); --workspace values are added to "
                             "its workspaces and --columns/--max-items are ignored")
    parser.add_argument("--lineage-workspace", help="deploy: workspace that holds the lineage lakehouse")
    parser.add_argument("--lineage-lakehouse", help="deploy: lineage lakehouse item ID")
    parser.add_argument("--wheel", type=Path, help="deploy: fabric_lineage wheel to upload to Files/lib")
    args = parser.parse_args()
    if args.command == "deploy":
        if not (args.lineage_workspace and args.lineage_lakehouse and args.wheel):
            parser.error("deploy needs --lineage-workspace, --lineage-lakehouse and --wheel")
        from .deploy import deploy
        from .fabric import Fabric, cli_tokens
        notebook = deploy(Fabric(cli_tokens(args.tenant)), args.lineage_workspace, args.lineage_lakehouse,
                          args.wheel)
        print(f"Notebook {notebook['displayName']} {notebook['id']} deployed")
        return
    if args.command in {"extract", "run"}:
        config = None
        if args.config:
            data = json.loads(args.config.read_text("utf-8"))
            data["workspaces"] = [*data.get("workspaces", []), *args.workspace]
            config = ScanConfig.parse(data)
        elif not args.workspace:
            parser.error("--workspace or --config is required")
        extract(args.workspace, args.raw, args.tenant, columns=args.columns, max_items=args.max_items,
                config=config)
    if args.command in {"build", "run"}:
        snapshot = build(args.raw)
        write(snapshot, args.output)
        print(f"{len(snapshot['nodes'])} nodes, {len(snapshot['edges'])} edges, "
              f"{len(snapshot['gaps'])} gaps -> {args.output}")


if __name__ == "__main__":
    main()
