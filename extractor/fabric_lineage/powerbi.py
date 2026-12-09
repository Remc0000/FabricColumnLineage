"""Parsers for Power BI TMDL semantic models, DAX references and PBIR reports."""
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

NAME = r"(?:'((?:[^']|'')+)'|([^\s=']+))"
OBJECT = re.compile(rf"^(\t*)(table|column|measure|partition|expression)\s+{NAME}\s*(=\s*(.*))?$")
PROPERTY = re.compile(r"^\t*(\w+)\s*:\s*(.*)$")
ONELAKE = re.compile(r"onelake\.dfs\.fabric\.microsoft\.com/([0-9a-f-]{36})/([0-9a-f-]{36})", re.I)
SQL_DATABASE = re.compile(r'Sql\.Database\(\s*"([^"]+)"\s*,\s*"([0-9a-f-]{36})"', re.I)
DAX_COLUMN = re.compile(r"(?:'((?:[^']|'')+)'|([A-Za-z_][\w]*))?\s*\[([^\]]+)\]")
DAX_STRING = re.compile(r'"(?:[^"]|"")*"')
TABLE_FUNCTIONS = re.compile(
    r"\b(COUNTROWS|ALL|ALLEXCEPT|ALLSELECTED|FILTER|VALUES|DISTINCT|RELATEDTABLE|SUMMARIZE|"
    r"CALCULATETABLE|ADDCOLUMNS|SELECTCOLUMNS|TOPN)\s*\(\s*(?:'((?:[^']|'')+)'|([A-Za-z_]\w*))", re.I)


def _name(quoted: str | None, bare: str | None) -> str:
    return quoted.replace("''", "'") if quoted is not None else bare


@dataclass
class Partition:
    mode: str = ""
    kind: str = ""
    entity: str = ""
    schema: str = "dbo"
    expression_source: str = ""


@dataclass
class Table:
    name: str
    columns: dict[str, str | None] = field(default_factory=dict)
    measures: dict[str, str] = field(default_factory=dict)
    partitions: list[Partition] = field(default_factory=list)


@dataclass
class Model:
    tables: dict[str, Table] = field(default_factory=dict)
    expressions: dict[str, str] = field(default_factory=dict)

    def find(self, table: str, name: str) -> tuple[str, str] | None:
        owner = self.tables.get(table)
        if owner and name in owner.columns:
            return "column", table
        if owner and name in owner.measures:
            return "measure", table
        for candidate in self.tables.values():
            if name in candidate.measures:
                return "measure", candidate.name
        return None


def parse_tmdl(files: list[str]) -> Model:
    model = Model()
    for text in files:
        lines = text.splitlines()
        table: Table | None = None
        current: tuple[str, str, int] | None = None
        partition: Partition | None = None
        index = 0
        while index < len(lines):
            line = lines[index]
            index += 1
            if not line.strip() or line.lstrip().startswith("///"):
                continue
            match = OBJECT.match(line)
            if match:
                indent, kind = len(match.group(1)), match.group(2)
                name = _name(match.group(3), match.group(4))
                body = [match.group(6)] if match.group(6) else []
                if kind in {"measure", "expression"}:
                    if body and body[0].strip().startswith("```"):
                        body = [body[0].strip()[3:]]
                        while index < len(lines) and "```" not in lines[index]:
                            body.append(lines[index])
                            index += 1
                        index += 1
                    else:
                        while index < len(lines) and (not lines[index].strip() or
                                                      _indent(lines[index]) > indent + 1):
                            body.append(lines[index])
                            index += 1
                    expression = "\n".join(body).strip()
                if kind == "table":
                    table = model.tables.setdefault(name, Table(name))
                elif kind == "column" and table:
                    table.columns[name] = None
                elif kind == "measure" and table:
                    table.measures[name] = expression
                elif kind == "expression":
                    model.expressions[name] = expression
                elif kind == "partition" and table:
                    partition = Partition(kind=(match.group(6) or "").strip())
                    table.partitions.append(partition)
                current = (kind, name, indent)
                continue
            prop = PROPERTY.match(line)
            if not prop or not current:
                continue
            key, value = prop.group(1), prop.group(2).strip()
            kind, name, _ = current
            if kind == "column" and key == "sourceColumn" and table:
                table.columns[name] = value.strip("'\"")
            elif kind == "partition" and partition:
                unquoted = value.strip("'").replace("''", "'")
                if key == "mode":
                    partition.mode = value
                elif key == "entityName":
                    partition.entity = unquoted
                elif key == "schemaName":
                    partition.schema = unquoted
                elif key == "expressionSource":
                    partition.expression_source = unquoted
    return model


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip("\t"))


@dataclass(frozen=True)
class DaxReference:
    table: str
    name: str
    kind: str  # column | measure | table


def dax_references(expression: str, model: Model, home: str) -> tuple[list[DaxReference], list[str]]:
    clean = DAX_STRING.sub('""', re.sub(r"//[^\n]*|/\*.*?\*/", "", expression, flags=re.S))
    found, unresolved = [], []
    for match in DAX_COLUMN.finditer(clean):
        table = _name(match.group(1), match.group(2)) or home
        name = match.group(3)
        resolved = model.find(table, name)
        if resolved:
            found.append(DaxReference(resolved[1], name, resolved[0]))
        else:
            unresolved.append(f"{table}[{name}]")
    for match in TABLE_FUNCTIONS.finditer(clean):
        table = _name(match.group(2), match.group(3))
        if table in model.tables:
            found.append(DaxReference(table, table, "table"))
    return list(dict.fromkeys(found)), unresolved


@dataclass(frozen=True)
class FieldUse:
    entity: str
    name: str
    role: str


@dataclass
class Visual:
    id: str
    page: str
    title: str
    visual_type: str
    fields: list[FieldUse]


@dataclass
class Report:
    model_id: str | None
    pages: dict[str, str]
    visuals: list[Visual]


def _literal(node) -> str | None:
    try:
        return node["expr"]["Literal"]["Value"].strip("'")
    except (KeyError, TypeError, AttributeError):
        return None


def _fields(node, role: str, aliases: dict[str, str], out: list[FieldUse]) -> None:
    if isinstance(node, dict):
        for key in ("From",):
            for source in node.get(key, []) if isinstance(node.get(key), list) else []:
                if isinstance(source, dict) and "Name" in source and "Entity" in source:
                    aliases[source["Name"]] = source["Entity"]
        ref = node.get("Expression", {}).get("SourceRef") if isinstance(node.get("Expression"), dict) else None
        if isinstance(ref, dict) and "Property" in node:
            entity = ref.get("Entity") or aliases.get(ref.get("Source", ""))
            if entity:
                out.append(FieldUse(entity, node["Property"], role))
        for key, value in node.items():
            _fields(value, role, aliases, out)
    elif isinstance(node, list):
        for value in node:
            _fields(value, role, aliases, out)


def parse_visual(data: dict, page: str) -> Visual:
    visual = data.get("visual", {})
    fields: list[FieldUse] = []
    aliases: dict[str, str] = {}
    _fields(data.get("filterConfig", {}), "filter", aliases, fields)
    for role, state in visual.get("query", {}).get("queryState", {}).items():
        _fields(state, role, aliases, fields)
    _fields(visual.get("query", {}).get("sortDefinition", {}), "sort", aliases, fields)
    objects = visual.get("visualContainerObjects", {})
    title = None
    for group, key in (("title", "text"), ("general", "altText")):
        for entry in objects.get(group, []):
            title = title or _literal(entry.get("properties", {}).get(key))
    return Visual(data["name"], page, title or visual.get("visualType", "visual"),
                  visual.get("visualType", ""), list(dict.fromkeys(fields)))


def parse_report(root: Path) -> Report:
    model_id = None
    pbir = root / "definition.pbir"
    if pbir.exists():
        reference = json.loads(pbir.read_text("utf-8")).get("datasetReference", {})
        connection = reference.get("byConnection", {}).get("connectionString", "")
        match = re.search(r"semanticmodelid=([0-9a-f-]{36})", connection, re.I)
        model_id = match.group(1).lower() if match else None
    pages, visuals = {}, []
    for page_file in sorted((root / "definition" / "pages").glob("*/page.json")):
        page = json.loads(page_file.read_text("utf-8"))
        pages[page["name"]] = page.get("displayName", page["name"])
        for visual_file in sorted(page_file.parent.glob("visuals/*/visual.json")):
            visuals.append(parse_visual(json.loads(visual_file.read_text("utf-8")), page["name"]))
    return Report(model_id, pages, visuals)


def onelake_targets(model: Model) -> dict[str, tuple[str, str]]:
    """Expression name -> (workspace id or '', item id) for Direct Lake on OneLake and Direct Lake on SQL."""
    targets = {}
    for name, expression in model.expressions.items():
        match = ONELAKE.search(expression)
        sql = SQL_DATABASE.search(expression)
        if match:
            targets[name] = (match.group(1).lower(), match.group(2).lower())
        elif sql:
            targets[name] = ("", sql.group(2).lower())
    return targets
