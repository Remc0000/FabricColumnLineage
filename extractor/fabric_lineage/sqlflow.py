"""Column lineage for SQL statements (stored procedures, views, Spark SQL) parsed with sqlglot.

Tables are keyed as (catalog, schema, table) where catalog is the Lakehouse or Warehouse display name.
Temporary tables and temporary views are followed through and collapsed out of the result.
"""
from collections import defaultdict
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.lineage import lineage
from sqlglot.optimizer.qualify import qualify

from .logic import STEP_SEPARATOR, lineage_code

Key = tuple[str, str, str]
Column = tuple[str, str, str, str]


@dataclass(frozen=True)
class Link:
    source: Column
    target: Column
    transform: str
    statement: str


def _branches(query: exp.Expression) -> list[exp.Select]:
    if isinstance(query, exp.SetOperation):
        return _branches(query.this) + _branches(query.expression)
    if isinstance(query, exp.Subquery):
        return _branches(query.this)
    return [query] if isinstance(query, exp.Select) else []


def _short(error: Exception) -> str:
    return str(error).strip().splitlines()[0][:160] if str(error).strip() else type(error).__name__


@dataclass
class Flow:
    schema: dict
    dialect: str
    catalog: str
    db: str = "dbo"
    links: list[Link] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)
    temps: set[Key] = field(default_factory=set)
    writes: set[Key] = field(default_factory=set)
    reads: set[Key] = field(default_factory=set)

    def key(self, table: exp.Table) -> Key:
        return ((table.catalog or self.catalog).lower(), (table.db or self.db).lower(), table.name.lower())

    def columns(self, key: Key) -> list[str]:
        return list(self.schema.get(key[0], {}).get(key[1], {}).get(key[2], {}))

    def register(self, key: Key, columns: list[str], temp: bool = False, replace: bool = False):
        tables = self.schema.setdefault(key[0], {}).setdefault(key[1], {})
        if replace or not tables.get(key[2]):
            tables[key[2]] = {column.lower(): "unknown" for column in columns}
        if temp:
            self.temps.add(key)

    def run(self, sql: str, label: str):
        try:
            statements = sqlglot.parse(sql, read=self.dialect)
        except Exception as error:  # sqlglot raises several error types for unsupported SQL
            self.gaps.append(f"{label}: SQL could not be parsed ({_short(error)})")
            return
        for statement in statements:
            if statement is not None:
                self.statement(statement, label)

    def statement(self, node: exp.Expression, label: str):
        try:
            self._statement(node, label)
        except Exception as error:
            self.gaps.append(f"{label}: {node.key.upper()} statement not resolved ({_short(error)})")

    def _statement(self, node: exp.Expression, label: str):
        if isinstance(node, exp.Create):
            kind = str(node.args.get("kind") or "").upper()
            if kind == "PROCEDURE":
                body = node.expression
                for inner in (body.expressions if isinstance(body, exp.Block) else [body]):
                    if inner is not None:
                        self.statement(inner, label)
                return
            target = node.this.this if isinstance(node.this, exp.Schema) else node.this
            if not isinstance(target, exp.Table) or kind not in {"TABLE", "VIEW"}:
                return
            properties = node.args.get("properties")
            temp = target.name.startswith("#") or bool(
                properties and any(isinstance(p, exp.TemporaryProperty) for p in properties.expressions))
            key = self.key(target)
            if isinstance(node.this, exp.Schema):
                self.register(key, [c.name for c in node.this.expressions if isinstance(c, exp.ColumnDef)], temp)
            query = node.expression
            if isinstance(query, exp.Query):
                self.flow(query, key, None, label, f"CREATE {kind}", temp=temp, replace=kind == "VIEW")
        elif isinstance(node, exp.Insert):
            target, columns = node.this, None
            if isinstance(target, exp.Schema):
                columns = [c.name for c in target.expressions]
                target = target.this
            if isinstance(target, exp.Table) and isinstance(node.expression, exp.Query):
                self.flow(node.expression, self.key(target), columns, label, "INSERT")
        elif isinstance(node, exp.Select) and node.args.get("into"):
            into = node.args["into"]
            query = node.copy()
            query.set("into", None)
            self.flow(query, self.key(into.this), None, label, "SELECT INTO",
                      temp=bool(into.args.get("temporary")) or into.this.name.startswith("#"), replace=True)
        elif isinstance(node, exp.Update):
            source = node.args.get("from_") or node.args.get("from")
            target = node.this
            if source is not None:
                aliases = {t.alias_or_name.lower(): t for t in source.find_all(exp.Table)}
                target = aliases.get(target.name.lower(), target)
            pairs = [(eq.this.name, eq.expression) for eq in node.expressions if isinstance(eq, exp.EQ)]
            from_sql = source.sql(self.dialect) if source is not None else f"FROM {node.this.sql(self.dialect)}"
            self._assign(pairs, from_sql, self.key(target), label, "UPDATE")
        elif isinstance(node, exp.Merge):
            target, using = node.this, node.args["using"]
            from_sql = (f"FROM {using.sql(self.dialect)} JOIN {target.sql(self.dialect)} "
                        f"ON {node.args['on'].sql(self.dialect)}")
            for when in node.args["whens"].expressions:
                then = when.args.get("then")
                if isinstance(then, exp.Update):
                    pairs = [(eq.this.name, eq.expression) for eq in then.expressions if isinstance(eq, exp.EQ)]
                elif isinstance(then, exp.Insert) and isinstance(then.expression, exp.Tuple):
                    names = then.this.expressions if isinstance(then.this, (exp.Tuple, exp.Schema)) else []
                    pairs = list(zip([n.name for n in names], then.expression.expressions))
                else:
                    continue
                self._assign(pairs, from_sql, self.key(target), label, "MERGE")

    def _assign(self, pairs: list, from_sql: str, key: Key, label: str, kind: str):
        if not pairs:
            return
        projections = ", ".join(f"{value.sql(self.dialect)} AS {exp.to_identifier(name).sql(self.dialect)}"
                                for name, value in pairs)
        query = sqlglot.parse_one(f"SELECT {projections} {from_sql}", read=self.dialect)
        self.flow(query, key, [name for name, _ in pairs], label, kind)

    def frame(self, query: exp.Query) -> dict[str, tuple[frozenset[Column], str]]:
        """Output columns of a query with their upstream source columns (used by notebook DataFrames)."""
        query = self._qualify(query)
        result = {}
        for projection in query.selects:
            name = projection.alias_or_name
            if name:
                sources, transform = self._sources(name, query)
                result[name.lower()] = (frozenset(sources), transform)
        return result

    def _qualify(self, query: exp.Expression) -> exp.Expression:
        return qualify(query.copy(), schema=self.schema, dialect=self.dialect, catalog=self.catalog, db=self.db,
                       validate_qualify_columns=False, quote_identifiers=False, identify=False)

    def _sources(self, name: str, query: exp.Expression) -> tuple[list[Column], str]:
        root = lineage(name, query, schema=self.schema, dialect=self.dialect)
        sources = []
        for leaf in root.walk():
            if leaf.downstream or not isinstance(leaf.source, exp.Table):
                continue
            table = self.key(leaf.source)
            self.reads.add(table)
            sources.append((*table, leaf.name.split(".")[-1].lower()))
        return sources, lineage_code(root, self.dialect)

    def flow(self, query: exp.Query, key: Key, columns: list[str] | None, label: str, kind: str,
             temp: bool = False, replace: bool = False):
        query = self._qualify(query)
        names = [p.alias_or_name for p in query.selects]
        if columns is None:
            columns = names
        elif len(columns) != len(names) or any(isinstance(p, exp.Star) for p in query.selects):
            self.gaps.append(f"{label}: {kind} into {'.'.join(key)} has {len(columns)} target columns "
                             f"but {len(names)} projections")
            return
        if not columns or any(not name for name in columns):
            self.gaps.append(f"{label}: {kind} into {'.'.join(key)} has unnamed projections")
            return
        for branch in _branches(query):
            branch.set("expressions", [exp.alias_(p.unalias() if isinstance(p, exp.Alias) else p, name)
                                       for p, name in zip(branch.expressions, columns)])
        self.register(key, columns, temp, replace)
        if not temp:
            self.writes.add(key)
        for name in columns:
            sources, transform = self._sources(name, query)
            if not sources:
                self.gaps.append(f"{label}: {'.'.join(key)}.{name.lower()} has no upstream column "
                                 f"(literal or unresolved) in {kind}")
            for source in sources:
                self.links.append(Link(source, (*key, name.lower()), transform, f"{kind} {'.'.join(key[1:])}"))

    def result(self) -> tuple[list[Link], list[str]]:
        """Links with temporary tables and views collapsed into their sources."""
        into: dict[Column, list[Link]] = defaultdict(list)
        for link in self.links:
            if link.target[:3] in self.temps:
                into[link.target].append(link)

        def expand(link: Link, depth: int):
            if link.source[:3] not in self.temps:
                yield link
                return
            if depth > 25:
                return
            upstream = into.get(link.source, [])
            if not upstream:
                self.gaps.append(f"temporary {'.'.join(link.source)} has no resolved upstream column")
            for up in upstream:
                yield from expand(Link(up.source, link.target, f"{up.transform}{STEP_SEPARATOR}{link.transform}",
                                       f"{up.statement} -> {link.statement}"), depth + 1)

        final = {link for original in self.links if original.target[:3] not in self.temps
                 for link in expand(original, 0)}
        self.reads -= self.temps
        return sorted(final, key=lambda l: (l.target, l.source)), list(dict.fromkeys(self.gaps))
