"""CLI: python -m fabric_lineage extract|build|run --workspace <id>."""
import argparse
import os
from pathlib import Path

from .fabric import extract
from .graph import build, write

ROOT = Path(__file__).resolve().parents[2]


def main() -> None:
    parser = argparse.ArgumentParser(prog="fabric_lineage", description=__doc__)
    parser.add_argument("command", choices=["extract", "build", "run"])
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
    args = parser.parse_args()
    if args.command in {"extract", "run"}:
        if not args.workspace:
            parser.error("--workspace is required")
        extract(args.workspace, args.raw, args.tenant, columns=args.columns, max_items=args.max_items)
    if args.command in {"build", "run"}:
        snapshot = build(args.raw)
        write(snapshot, args.output)
        print(f"{len(snapshot['nodes'])} nodes, {len(snapshot['edges'])} edges, "
              f"{len(snapshot['gaps'])} gaps -> {args.output}")


if __name__ == "__main__":
    main()
