"""Scan configuration: what to crawl, how far to follow lineage, which sources to parse and how long to keep runs."""
import json
from dataclasses import asdict, dataclass, field, fields

DIRECTIONS = {"both", "upstream", "downstream"}
COLUMN_METHODS = {"sql", "delta"}
SOURCES = {
    "dbt": "DataBuildToolJob",
    "notebooks": "Notebook",
    "pipelines": "DataPipeline",
    "semanticModels": "SemanticModel",
    "reports": "Report",
}


@dataclass
class ScanConfig:
    workspaces: list[str] = field(default_factory=list)
    """Workspaces that seed the scan."""
    crossWorkspace: bool = True
    """Follow lineage into workspaces outside the scan scope."""
    direction: str = "both"
    """Follow lineage upstream, downstream or both from the seeds."""
    itemTypes: list[str] = field(default_factory=list)
    """Seed only items of these Fabric types; empty seeds every item of the scoped workspaces."""
    items: list[str] = field(default_factory=list)
    """Seed only these item IDs; empty seeds by workspace and type."""
    excludeItems: list[str] = field(default_factory=list)
    excludeWorkspaces: list[str] = field(default_factory=list)
    sources: dict[str, bool] = field(default_factory=lambda: {name: True for name in SOURCES})
    """Parsers to enable; a disabled source is recorded as a gap instead of being read."""
    columns: str = "delta"
    maxItems: int = 300
    replaceScope: bool = True
    """Remove earlier runs of the same scope after a successful scan."""
    keepRuns: int = 0
    """Keep at most this many runs per scope (0 keeps every run that replaceScope leaves)."""
    graph: bool = False
    """Publish the lineage to the Fabric Graph model ``lineage_graph`` (GQL); once published, every later change
    keeps it current. The app never reads the graph."""

    @classmethod
    def parse(cls, value: "ScanConfig | dict | str | None") -> "ScanConfig":
        if isinstance(value, ScanConfig):
            config = value
        else:
            data = json.loads(value) if isinstance(value, str) and value.strip() else (value or {})
            if not isinstance(data, dict):
                raise ValueError("Scan configuration must be a JSON object")
            known = {f.name for f in fields(cls)}
            unknown = sorted(set(data) - known)
            if unknown:
                raise ValueError(f"Unknown scan configuration keys: {', '.join(unknown)}")
            config = cls(**data)
        config.validate()
        return config

    def validate(self) -> None:
        lower = lambda values: [v.strip().lower() for v in values if v and v.strip()]  # noqa: E731
        self.workspaces = lower(self.workspaces)
        self.items = lower(self.items)
        self.excludeItems = lower(self.excludeItems)
        self.excludeWorkspaces = lower(self.excludeWorkspaces)
        if not self.workspaces:
            raise ValueError("Select at least one workspace")
        if self.direction not in DIRECTIONS:
            raise ValueError(f"direction must be one of {sorted(DIRECTIONS)}")
        if self.columns not in COLUMN_METHODS:
            raise ValueError(f"columns must be one of {sorted(COLUMN_METHODS)}")
        unknown = sorted(set(self.sources) - set(SOURCES))
        if unknown:
            raise ValueError(f"Unknown sources: {', '.join(unknown)}")
        self.sources = {name: bool(self.sources.get(name, True)) for name in SOURCES}
        if not 1 <= int(self.maxItems) <= 5000:
            raise ValueError("maxItems must be between 1 and 5000")
        if int(self.keepRuns) < 0:
            raise ValueError("keepRuns cannot be negative")
        self.maxItems, self.keepRuns = int(self.maxItems), int(self.keepRuns)

    @property
    def disabled_types(self) -> set[str]:
        return {SOURCES[name] for name, enabled in self.sources.items() if not enabled}

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)
