"""Column lineage for Fabric Spark notebooks (notebook-content.py), using ast for PySpark and sqlglot for SQL.

Recognised: %%sql cells, spark.sql("..."), spark.read.table / spark.table / Delta Tables paths,
select / selectExpr / withColumn / withColumnRenamed / drop / filter / join / groupBy().agg / union,
createOrReplaceTempView, and writes via saveAsTable / insertInto / save("Tables/...").
Anything else becomes an explicit gap rather than a guessed edge.
"""
import ast
import json
import re
from dataclasses import dataclass, field
from typing import Callable

import sqlglot
from sqlglot import exp

from .sqlflow import Column, Flow, Key, Link

SECTION = re.compile(r"^# (CELL|MARKDOWN|METADATA|PARAMETERS CELL) \*+\s*$")
Frame = dict[str, tuple[frozenset[Column], str]]
PASSTHROUGH = {"filter", "where", "distinct", "dropDuplicates", "drop_duplicates", "orderBy", "sort", "limit",
               "alias", "cache", "persist", "repartition", "coalesce", "sortWithinPartitions", "hint",
               "dropna", "fillna", "sample", "checkpoint", "localCheckpoint"}
COL_FUNCTIONS = {"col", "column"}
WRITE_SINKS = {"saveAsTable", "insertInto", "save", "toTable"}
SQL_FUNCTION_MODULES = {"F", "f", "functions", "fn", "sf"}
# pyspark.sql.functions whose string arguments are not column names
NON_COLUMN_ARGS = {"lit", "expr", "col", "column", "when", "otherwise", "current_date", "current_timestamp",
                   "typedLit", "format_string", "concat_ws"}
# functions whose first string argument is a column and the rest are patterns or formats
FIRST_ARG_COLUMN = {"date_format", "to_date", "to_timestamp", "regexp_replace", "regexp_extract", "split",
                    "from_json", "get_json_object", "round", "substring", "lpad", "rpad", "date_add", "date_sub"}


def _function(call: ast.Call) -> str | None:
    """Name of a pyspark.sql.functions call such as F.sum(...), else None."""
    if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name) \
            and call.func.value.id in SQL_FUNCTION_MODULES:
        return call.func.attr
    return None


@dataclass
class Notebook:
    meta: dict = field(default_factory=dict)
    cells: list[tuple[str, str]] = field(default_factory=list)  # (python|sql, code)

    @property
    def lakehouse(self) -> dict:
        return self.meta.get("dependencies", {}).get("lakehouse", {}) or {}


def parse_notebook(text: str) -> Notebook:
    notebook, kind, lines = Notebook(), None, []

    def flush():
        if kind == "METADATA" and not notebook.meta:
            body = "\n".join(line[7:] if line.startswith("# META ") else line[6:] for line in lines
                             if line.startswith("# META"))
            try:
                notebook.meta = json.loads(body) if body.strip() else {}
            except json.JSONDecodeError:
                notebook.meta = {}
        elif kind in {"CELL", "PARAMETERS CELL"}:
            code = [line for line in lines if line.strip()]
            if code and all(line.startswith("# MAGIC") for line in code):
                magic = "\n".join(line[8:] if line.startswith("# MAGIC ") else line[7:] for line in lines
                                  if line.startswith("# MAGIC"))
                first, _, rest = magic.strip().partition("\n")
                if first.strip().lower() in {"%%sql", "%%sparksql"}:
                    notebook.cells.append(("sql", rest))
                elif first.strip().lower() == "%%pyspark":
                    notebook.cells.append(("python", rest))
            elif code:
                notebook.cells.append(("python", "\n".join(lines)))

    for line in text.splitlines():
        match = SECTION.match(line)
        if match:
            flush()
            kind, lines = match.group(1), []
        elif kind:
            lines.append(line)
    flush()
    return notebook


def _dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value)}.{node.attr}"
    if isinstance(node, ast.Call):
        return f"{_dotted(node.func)}()"
    return "?"


def _string(node: ast.AST | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _statements(body: list[ast.stmt]):
    for statement in body:
        yield statement
        for attr in ("body", "orelse", "finalbody"):
            yield from _statements(getattr(statement, attr, []) or [])
        for handler in getattr(statement, "handlers", []) or []:
            yield from _statements(handler.body)


@dataclass
class SparkFlow:
    flow: Flow
    resolve_path: Callable[[str], Key | None]
    label: str
    frames: dict[str, Frame | None] = field(default_factory=dict)

    @property
    def gaps(self) -> list[str]:
        return self.flow.gaps

    def table(self, name: str) -> Key:
        parts = [p.strip("`") for p in name.split(".")]
        table = exp.to_table(".".join(f"`{p}`" for p in parts), dialect="spark")
        key = self.flow.key(table)
        if len(parts) == 2 and not self.flow.columns(key) and parts[0].lower() in self.flow.schema:
            key = (parts[0].lower(), self.flow.db, parts[1].lower())
        return key

    def read(self, key: Key | None, origin: str) -> Frame | None:
        if key is None:
            self.gaps.append(f"{self.label}: {origin} is not a Lakehouse or Warehouse table")
            return None
        columns = self.flow.columns(key)
        if not columns:
            self.gaps.append(f"{self.label}: reads {'.'.join(key)} whose columns are not in the captured metadata")
            return None
        self.flow.reads.add(key)
        return {c: (frozenset({(*key, c)}), c) for c in columns}

    def run(self, notebook: Notebook):
        for index, (kind, code) in enumerate(notebook.cells, 1):
            if kind == "sql":
                self.sql(code, f"cell {index}")
            else:
                self.python(code, f"cell {index}")

    def sql(self, code: str, where: str) -> Frame | None:
        try:
            statements = [s for s in sqlglot.parse(code, read="spark") if s is not None]
        except Exception as error:
            self.gaps.append(f"{self.label} {where}: Spark SQL could not be parsed ({str(error).splitlines()[0][:120]})")
            return None
        frame = None
        for statement in statements:
            if isinstance(statement, exp.Query) and not statement.args.get("into"):
                try:
                    frame = self.flow.frame(statement)
                except Exception as error:
                    self.gaps.append(f"{self.label} {where}: query not resolved ({str(error).splitlines()[0][:120]})")
            else:
                self.flow.statement(statement, f"{self.label} {where}")
        return frame

    def python(self, code: str, where: str):
        lines = [line for line in code.splitlines() if not line.lstrip().startswith(("%", "!"))]
        try:
            tree = ast.parse("\n".join(lines))
        except SyntaxError as error:
            self.gaps.append(f"{self.label} {where}: Python could not be parsed ({error.msg})")
            return
        for statement in _statements(tree.body):
            if isinstance(statement, ast.Assign) and len(statement.targets) == 1 \
                    and isinstance(statement.targets[0], ast.Name):
                if self._is_spark(statement.value):
                    self.frames[statement.targets[0].id] = self.frame(statement.value, where)
            elif isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
                self.action(statement.value, where)

    def _is_spark(self, node: ast.AST) -> bool:
        text = _dotted(node.func) if isinstance(node, ast.Call) else _dotted(node)
        root = text.split(".")[0]
        return root == "spark" or root in self.frames

    def frame(self, node: ast.AST, where: str) -> Frame | None:
        if isinstance(node, ast.Name):
            return self.frames.get(node.id)
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            return None
        method, receiver, args = node.func.attr, node.func.value, node.args
        chain = _dotted(node.func)
        if chain in {"spark.read.table", "spark.table"}:
            name = _string(args[0]) if args else None
            return self.read(self.table(name), name) if name else self._dynamic(where, chain)
        if chain.startswith("spark.read") and method in {"load", "parquet", "csv", "json", "delta", "text", "orc"}:
            path = _string(args[0]) if args else next((_string(k.value) for k in node.keywords if k.arg == "path"), None)
            if not path:
                return self._dynamic(where, chain)
            return self.read(self.resolve_path(path), f"read of '{path}'")
        if chain == "spark.sql":
            sql = _string(args[0]) if args else None
            return self.sql(sql, where) if sql else self._dynamic(where, "spark.sql")
        if method == "groupBy" or method == "groupby":
            base = self.frame(receiver, where)
            return None if base is None else {"__group__": (frozenset(), json.dumps(
                [self._name(a) for a in args])), **base}
        base = self.frame(receiver, where)
        if base is None:
            return None
        if method in PASSTHROUGH:
            return base
        if method in {"select", "agg"}:
            out: Frame = {}
            if method == "agg":
                for key in json.loads(base["__group__"][1]) if "__group__" in base else []:
                    if key and key.lower() in base:
                        out[key.lower()] = base[key.lower()]
            for arg in args:
                if isinstance(arg, ast.Starred):
                    return self._dynamic(where, f".{method}(*...)")
                name = self._name(arg)
                if name == "*":
                    out.update({k: v for k, v in base.items() if k != "__group__"})
                    continue
                if not name:
                    self.gaps.append(f"{self.label} {where}: .{method}() expression {ast.unparse(arg)[:80]} "
                                     "has no alias; output column name is not determinable")
                    continue
                out[name.lower()] = self.expression(arg, base, where)
            return out
        if method == "selectExpr":
            out = {}
            for arg in args:
                text = _string(arg)
                if text is None:
                    return self._dynamic(where, ".selectExpr")
                parsed = sqlglot.parse_one(f"SELECT {text}", read="spark").selects[0]
                name = parsed.alias_or_name
                sources = frozenset(s for col in parsed.find_all(exp.Column) for s in base.get(col.name.lower(), (frozenset(), ""))[0])
                out[name.lower()] = (sources, text)
            return out
        if method == "withColumn" and len(args) >= 2 and _string(args[0]):
            return {**base, _string(args[0]).lower(): self.expression(args[1], base, where)}
        if method == "withColumns" and args and isinstance(args[0], ast.Dict):
            out = dict(base)
            for key, value in zip(args[0].keys, args[0].values):
                if _string(key):
                    out[_string(key).lower()] = self.expression(value, base, where)
            return out
        if method == "withColumnRenamed" and len(args) == 2 and _string(args[0]) and _string(args[1]):
            out = dict(base)
            if _string(args[0]).lower() in out:
                out[_string(args[1]).lower()] = out.pop(_string(args[0]).lower())
            return out
        if method == "drop":
            names = {(_string(a) or self._name(a) or "").lower() for a in args}
            return {k: v for k, v in base.items() if k not in names}
        if method == "toDF":
            names = [_string(a) for a in args]
            columns = [k for k in base if k != "__group__"]
            if None in names or len(names) != len(columns):
                return self._dynamic(where, ".toDF")
            return {n.lower(): base[c] for n, c in zip(names, columns)}
        if method in {"join", "crossJoin"} and args:
            other = self.frame(args[0], where)
            if other is None:
                return None
            merged = dict(base)
            for key, value in other.items():
                merged[key] = (value[0] | merged[key][0], value[1]) if key in merged else value
            return merged
        if method in {"union", "unionAll", "unionByName"} and args:
            other = self.frame(args[0], where)
            if other is None:
                return None
            if method == "unionByName":
                return {k: (v[0] | other.get(k, (frozenset(), ""))[0], v[1]) for k, v in base.items()}
            return {k: (v[0] | o[0], v[1]) for (k, v), o in zip(base.items(), other.values())}
        return self._dynamic(where, f".{method}()")

    def _dynamic(self, where: str, what: str) -> None:
        self.gaps.append(f"{self.label} {where}: {what} is dynamic or unsupported; column lineage stops here")
        return None

    def _name(self, node: ast.AST) -> str | None:
        if _string(node) is not None:
            return _string(node)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in {"alias", "name"}:
            return _string(node.args[0]) if node.args else None
        if isinstance(node, ast.Call) and _dotted(node.func).split(".")[-1] in COL_FUNCTIONS and node.args:
            return _string(node.args[0])
        if isinstance(node, ast.Subscript) and _string(node.slice) is not None:
            return _string(node.slice)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in self.frames:
            return node.attr
        return None

    def expression(self, node: ast.AST, base: Frame, where: str) -> tuple[frozenset[Column], str]:
        names: list[str] = []
        if _string(node) is not None:
            names.append(_string(node))
        for child in ast.walk(node):
            if isinstance(child, ast.Call) and _dotted(child.func).split(".")[-1] in COL_FUNCTIONS and child.args:
                names += [n for n in [_string(child.args[0])] if n]
            elif isinstance(child, ast.Call) and _function(child) and _function(child) not in NON_COLUMN_ARGS:
                args = child.args[:1] if _function(child) in FIRST_ARG_COLUMN else child.args
                names += [n for n in (_string(a) for a in args) if n]
            elif isinstance(child, ast.Call) and _dotted(child.func).split(".")[-1] == "expr" and child.args:
                text = _string(child.args[0])
                if text:
                    names += [c.name for c in sqlglot.parse_one(f"SELECT {text}", read="spark").find_all(exp.Column)]
            elif isinstance(child, ast.Subscript) and _string(child.slice) is not None:
                names.append(_string(child.slice))
            elif isinstance(child, ast.Attribute) and isinstance(child.value, ast.Name) and child.value.id in self.frames:
                if child.attr not in dir(object) and not child.attr.startswith("_"):
                    names.append(child.attr)
        sources = set()
        for name in names:
            if name.lower() in base:
                sources |= base[name.lower()][0]
            elif name != "*":
                self.gaps.append(f"{self.label} {where}: column '{name}' is not in the DataFrame lineage")
        return frozenset(sources), ast.unparse(node)[:200]

    def action(self, call: ast.Call, where: str):
        if not isinstance(call.func, ast.Attribute):
            return
        method = call.func.attr
        if _dotted(call.func) == "spark.sql":
            sql = _string(call.args[0]) if call.args else None
            if sql:
                self.sql(sql, where)
            else:
                self._dynamic(where, "spark.sql")
            return
        if method in {"createOrReplaceTempView", "createTempView", "createOrReplaceGlobalTempView"} and call.args:
            name = _string(call.args[0])
            frame = self.frame(call.func.value, where)
            if name and frame is not None:
                self._emit(frame, (self.flow.catalog.lower(), self.flow.db.lower(), name.lower()), temp=True)
            return
        if method not in WRITE_SINKS:
            return
        target_arg = _string(call.args[0]) if call.args else next(
            (_string(k.value) for k in call.keywords if k.arg in {"name", "tableName", "path"}), None)
        node = call.func.value
        while isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr != "write":
            if node.func.attr in {"saveAsTable", "save"}:
                break
            if node.func.attr == "option" and len(node.args) == 2 and _string(node.args[0]) == "path":
                target_arg = target_arg or _string(node.args[1])
            node = node.func.value
        if isinstance(node, ast.Attribute) and node.attr in {"write", "writeTo"}:
            source = node.value
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "writeTo":
            source, target_arg = node.func.value, _string(node.args[0]) if node.args else None
        else:
            return
        if not target_arg:
            self._dynamic(where, f".{method}() target")
            return
        key = self.resolve_path(target_arg) if method == "save" or "/" in target_arg else self.table(target_arg)
        if key is None:
            self.gaps.append(f"{self.label} {where}: writes '{target_arg}', which is not a Lakehouse table")
            return
        frame = self.frame(source, where)
        if frame is None:
            self.gaps.append(f"{self.label} {where}: writes {'.'.join(key)} but its column lineage is not "
                             "determinable")
            self.flow.writes.add(key)
            return
        self._emit(frame, key)

    def _emit(self, frame: Frame, key: Key, temp: bool = False):
        columns = [c for c in frame if c != "__group__"]
        self.flow.register(key, columns, temp=temp, replace=temp)
        if not temp:
            self.flow.writes.add(key)
        for column in columns:
            sources, transform = frame[column]
            if not sources:
                self.gaps.append(f"{self.label}: {'.'.join(key)}.{column} has no upstream column "
                                 "(literal or unresolved)")
            for source in sources:
                self.flow.links.append(Link(source, (*key, column), transform, "PySpark"))
