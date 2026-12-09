"""Transformation logic shown in the viewer: the exact SQL/DAX that computes a column, plus a plain explanation.

The explanation is derived mechanically from the functions and operators in the code; it never guesses intent.
"""
import re

from sqlglot import exp

SQL_EXPLAIN: list[tuple[type, str]] = [
    (exp.Concat, "Concatenates values into one string (CONCAT)"),
    (exp.ConcatWs, "Concatenates values with a separator (CONCAT_WS)"),
    (exp.DPipe, "Concatenates strings (||)"),
    (exp.Cast, "Converts the data type (CAST)"),
    (exp.TryCast, "Converts the data type, NULL on failure (TRY_CAST)"),
    (exp.Case, "Chooses a value per condition (CASE WHEN)"),
    (exp.If, "Chooses a value per condition (IIF/IF)"),
    (exp.Coalesce, "Replaces NULL with the first non-NULL value (COALESCE/ISNULL)"),
    (exp.Nullif, "Turns a matching value into NULL (NULLIF)"),
    (exp.Upper, "Converts to upper case"),
    (exp.Lower, "Converts to lower case"),
    (exp.Trim, "Removes surrounding whitespace (TRIM)"),
    (exp.Substring, "Takes part of a string (SUBSTRING)"),
    (exp.Left, "Takes the leftmost characters (LEFT)"),
    (exp.Right, "Takes the rightmost characters (RIGHT)"),
    (exp.Round, "Rounds the number (ROUND)"),
    (exp.Sum, "Adds up values per group (SUM)"),
    (exp.Avg, "Averages values per group (AVG)"),
    (exp.Count, "Counts rows or values per group (COUNT)"),
    (exp.Min, "Takes the minimum per group (MIN)"),
    (exp.Max, "Takes the maximum per group (MAX)"),
    (exp.Window, "Computes over a window of rows (OVER)"),
    (exp.Mul, "Multiplies values"),
    (exp.Div, "Divides values"),
    (exp.Add, "Adds values"),
    (exp.Sub, "Subtracts values"),
    (exp.DateTrunc, "Truncates a date to a period"),
    (exp.TsOrDsToDate, "Converts to a date"),
    (exp.CurrentTimestamp, "Uses the current timestamp"),
]

DAX_EXPLAIN = {
    "SUM": "Adds up a column (SUM)",
    "SUMX": "Evaluates an expression per row and adds the results (SUMX)",
    "AVERAGE": "Averages a column (AVERAGE)",
    "AVERAGEX": "Averages an expression evaluated per row (AVERAGEX)",
    "COUNT": "Counts non-blank values (COUNT)",
    "COUNTA": "Counts non-blank values (COUNTA)",
    "COUNTROWS": "Counts the rows of a table (COUNTROWS)",
    "DISTINCTCOUNT": "Counts distinct values (DISTINCTCOUNT)",
    "MIN": "Takes the minimum (MIN)",
    "MAX": "Takes the maximum (MAX)",
    "MINX": "Takes the minimum of an expression per row (MINX)",
    "MAXX": "Takes the maximum of an expression per row (MAXX)",
    "DIVIDE": "Divides safely, returning BLANK or an alternate result on division by zero (DIVIDE)",
    "CALCULATE": "Evaluates the expression in a modified filter context (CALCULATE)",
    "CALCULATETABLE": "Returns a table in a modified filter context (CALCULATETABLE)",
    "FILTER": "Keeps only rows that meet a condition (FILTER)",
    "ALL": "Removes filters from a table or column (ALL)",
    "ALLEXCEPT": "Removes all filters except the listed columns (ALLEXCEPT)",
    "ALLSELECTED": "Keeps only filters from outside the visual (ALLSELECTED)",
    "REMOVEFILTERS": "Removes filters (REMOVEFILTERS)",
    "KEEPFILTERS": "Intersects a filter with existing filters (KEEPFILTERS)",
    "VALUES": "Returns the distinct visible values (VALUES)",
    "RELATED": "Looks up a value over a many-to-one relationship (RELATED)",
    "RELATEDTABLE": "Returns the related rows over a one-to-many relationship (RELATEDTABLE)",
    "USERELATIONSHIP": "Activates an inactive relationship (USERELATIONSHIP)",
    "IF": "Chooses a value per condition (IF)",
    "SWITCH": "Chooses a value from a list of cases (SWITCH)",
    "BLANK": "Returns BLANK",
    "COALESCE": "Returns the first non-blank value (COALESCE)",
    "FORMAT": "Formats a value as text (FORMAT)",
    "TOTALYTD": "Year-to-date total (TOTALYTD)",
    "DATESYTD": "Dates from the start of the year (DATESYTD)",
    "SAMEPERIODLASTYEAR": "Shifts the dates one year back (SAMEPERIODLASTYEAR)",
    "DATEADD": "Shifts the dates by an interval (DATEADD)",
    "RANKX": "Ranks rows by an expression (RANKX)",
    "SELECTEDVALUE": "Returns the single selected value, or an alternate result (SELECTEDVALUE)",
    "HASONEVALUE": "Checks that exactly one value is visible (HASONEVALUE)",
    "ISBLANK": "Checks for BLANK (ISBLANK)",
    "CONCATENATE": "Joins two strings (CONCATENATE)",
    "CONCATENATEX": "Joins an expression per row into one string (CONCATENATEX)",
    "ROUND": "Rounds the number (ROUND)",
}
PYSPARK_EXPLAIN = {
    "concat": "Concatenates values into one string (concat)",
    "concat_ws": "Concatenates values with a separator (concat_ws)",
    "upper": "Converts to upper case", "lower": "Converts to lower case",
    "trim": "Removes surrounding whitespace (trim)", "substring": "Takes part of a string (substring)",
    "to_date": "Converts to a date (to_date)", "to_timestamp": "Converts to a timestamp (to_timestamp)",
    "date_format": "Formats a date as text (date_format)", "when": "Chooses a value per condition (when)",
    "coalesce": "Replaces NULL with the first non-NULL value (coalesce)", "round": "Rounds the number (round)",
    "sum": "Adds up values per group (sum)", "avg": "Averages values per group (avg)",
    "count": "Counts values per group (count)", "countdistinct": "Counts distinct values (countDistinct)",
    "min": "Takes the minimum per group (min)", "max": "Takes the maximum per group (max)",
    "regexp_replace": "Replaces text matching a pattern (regexp_replace)", "lit": "Uses a constant value (lit)",
}
DAX_FUNCTION = re.compile(r"(?<![\w\[\]'.])([A-Z][A-Z0-9.]*)\s*\(", re.I)
DAX_STRIPPED = re.compile(r"'[^']*'|\[[^\]]*\]|\"(?:[^\"]|\"\")*\"|//[^\n]*|--[^\n]*|/\*.*?\*/", re.S)


def _trivial(node: exp.Expression) -> bool:
    """A projection that only passes a column through, possibly renamed."""
    inner = node.unalias() if isinstance(node, exp.Alias) else node
    return isinstance(inner, (exp.Column, exp.Star, exp.Table))


STEP_SEPARATOR = "\n\n"


def lineage_code(root, dialect: str) -> str:
    """Every non-trivial expression on the lineage tree of one column, upstream steps first.

    ``root`` is a ``sqlglot.lineage.Node``. Steps are separated by a blank line; the final projection is
    always kept so a rename stays visible.
    """
    ordered: list[str] = []

    def visit(node, depth: int):
        if depth > 50:
            return
        for child in node.downstream:
            visit(child, depth + 1)
        expression = node.expression
        if isinstance(expression, exp.Table) or (_trivial(expression) and node is not root):
            return
        text = expression.sql(dialect=dialect, pretty=True)
        if text not in ordered:
            ordered.append(text)

    visit(root, 0)
    return STEP_SEPARATOR.join(ordered)


def _parse(step: str, dialect: str) -> exp.Expression | None:
    import sqlglot
    for text in (step, f"SELECT {step}"):
        try:
            return sqlglot.parse_one(text, read=dialect)
        except Exception:
            continue
    return None


def explain_sql(code: str, dialect: str) -> list[str]:
    found: list[str] = []
    trees = [tree for step in code.split(STEP_SEPARATOR) if step.strip()
             for tree in [_parse(step, dialect)] if tree is not None]
    for tree in trees:
        for node in tree.walk():
            for kind, text in SQL_EXPLAIN:
                if isinstance(node, kind) and text not in found:
                    found.append(text)
    projections = [t.selects[0] if isinstance(t, exp.Select) and t.selects else t for t in trees]
    if not found and projections and all(_trivial(p) for p in projections):
        renamed = any(isinstance(p, exp.Alias) and p.alias.lower() != p.unalias().name.lower() for p in projections)
        found.append("Renames the column" if renamed else "Copies the column unchanged")
    return found


def explain_dax(code: str) -> list[str]:
    found: list[str] = []
    for name in DAX_FUNCTION.findall(DAX_STRIPPED.sub(" ", code)):
        text = DAX_EXPLAIN.get(name.upper())
        if text and text not in found:
            found.append(text)
    return found


def explain_pyspark(code: str) -> list[str]:
    found: list[str] = []
    for name in re.findall(r"\b(?:F|f|fn|sf|functions)\.(\w+)\s*\(", code):
        text = PYSPARK_EXPLAIN.get(name.lower())
        if text and text not in found:
            found.append(text)
    if not found:
        found.append("Renames the column" if re.search(r"\.alias\(|withColumnRenamed", code) else
                     "Copies the column unchanged" if re.fullmatch(r"\s*(['\"]\w+['\"]|F\.col\(['\"]\w+['\"]\))\s*", code)
                     else "")
    return [text for text in found if text]


def logic(language: str, code: str, statement: str, dialect: str = "tsql") -> dict:
    code = code.strip()
    if language == "sql":
        explanation = explain_sql(code, dialect)
    elif language == "dax":
        explanation = explain_dax(code)
    elif language == "pyspark":
        explanation = explain_pyspark(code)
    else:
        explanation = []
    return {"language": language, "statement": statement, "code": code, "explanation": explanation}
