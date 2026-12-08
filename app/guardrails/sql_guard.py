"""Deterministic SQL guardrail ("permissions on data access").

Pre-execution:  validate(sql) -> GuardResult
  1. single statement, SELECT only (CTEs ok); no DDL/DML/PRAGMA/ATTACH/COPY/file readers
  2. allow-listed tables + columns; blocked columns (names, address) rejected anywhere
  3. aggregate-only output: final projection = aggregates or GROUP BY keys, and no key/aggregate
     may expose an identifier column (traced through CTEs/subqueries)
  4. LIMIT enforced

Post-execution: postprocess(result, guard) -> masked rows
  5. small-cell suppression: any row with a count in 1..10 has its metric columns masked
  6. backstop: reject results containing UUID-looking values (patient/encounter ids)

No LLM involved. Every violation carries a fix-it hint for the SQL agent.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError, ParseError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, build_scope

DIALECT = "duckdb"
MAX_ROWS = 1000
MIN_CELL = 11  # CMS small-cell rule: suppress counts 1..10

ALLOWED_TABLES = {
    "patients", "encounters", "organizations", "providers", "payers",
    "conditions", "observations", "medications", "immunizations", "procedures",
}

# Never usable anywhere (no metric needs them).
BLOCKED_COLUMNS = {
    "patients": {"prefix", "first", "middle", "last", "suffix", "maiden", "address"},
    "providers": {"address"},
}

# Usable in joins/filters, never exposed in output (directly, as a group key, or via min/max).
IDENTIFIER_COLUMNS = {
    "patients": {"id", "birthdate", "deathdate", "zip", "fips", "birthplace"},
    "encounters": {"id", "patient", "provider"},
    "conditions": {"patient", "encounter"},
    "observations": {"patient", "encounter"},
    "medications": {"patient", "encounter"},
    "immunizations": {"patient", "encounter"},
    "procedures": {"patient", "encounter"},
    "providers": {"id", "name", "npi"},
}

# Statement / expression types that must never appear.
FORBIDDEN_NODES = tuple(
    getattr(exp, n) for n in [
        "Insert", "Update", "Delete", "Drop", "Create", "Alter", "Merge", "TruncateTable",
        "Copy", "Set", "Use", "Attach", "Detach", "Pragma", "Command", "Transaction",
        "Commit", "Rollback", "Install", "ReadCSV", "ReadParquet",
    ] if hasattr(exp, n)
)
FORBIDDEN_FUNCS = re.compile(
    r"^(read_\w+|glob|query|query_table|getenv|current_setting|sniff_csv|parquet_\w+|"
    r"duckdb_\w+|pragma_\w+|load|install|system)$", re.I)

# Aggregates that return raw row values instead of a summary.
ROW_LEAKING_AGGS = re.compile(
    r"^(list|array_agg|string_agg|group_concat|listagg|any_value|first|last|arbitrary|arg_min|"
    r"arg_max|argmin|argmax|min_by|max_by|mode|histogram|list_distinct)$", re.I)

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


@dataclass
class Violation:
    rule: str
    message: str
    hint: str


@dataclass
class GuardResult:
    ok: bool
    sql: str | None = None                       # rewritten, safe-to-run SQL
    violations: list[Violation] = field(default_factory=list)
    count_columns: list[str] = field(default_factory=list)   # output cols holding counts
    metric_columns: list[str] = field(default_factory=list)  # all aggregate output cols
    group_columns: list[str] = field(default_factory=list)

    def hint(self) -> str:
        """Fix-it text for the SQL agent."""
        return "\n".join(f"- [{v.rule}] {v.message} Fix: {v.hint}" for v in self.violations)


def _fail(rule: str, message: str, hint: str) -> GuardResult:
    return GuardResult(ok=False, violations=[Violation(rule, message, hint)])


# ---------------------------------------------------------------- schema

def load_schema(con) -> dict[str, dict[str, str]]:
    """{table: {column: type}} for allow-listed tables, from a DuckDB connection."""
    rows = con.execute(
        "SELECT table_name, column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = 'main'").fetchall()
    schema: dict[str, dict[str, str]] = {}
    for t, c, ty in rows:
        if t in ALLOWED_TABLES:
            schema.setdefault(t, {})[c] = ty
    return schema


# ---------------------------------------------------------------- lineage

def _base_columns(node: exp.Expression, scope: Scope, depth: int = 0) -> set[tuple[str, str]]:
    """All (base_table, column) pairs that `node` ultimately reads, traced through CTEs/subqueries."""
    out: set[tuple[str, str]] = set()
    if depth > 20:
        return out
    for col in node.find_all(exp.Column):
        src = scope.sources.get(col.table)
        if isinstance(src, exp.Table):
            out.add((src.name.lower(), col.name.lower()))
        elif isinstance(src, Scope):
            out |= _scope_output_lineage(src, col.name, depth + 1)
    return out


def _scope_output_lineage(scope: Scope, name: str, depth: int) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    branches = scope.set_operation_scopes or [scope]
    for b in branches:
        if b.set_operation_scopes:
            for u in b.set_operation_scopes:
                out |= _scope_output_lineage(u, name, depth + 1)
            continue
        sel = b.expression
        if not isinstance(sel, exp.Select):
            continue
        for proj in sel.expressions:
            if proj.alias_or_name.lower() == name.lower():
                out |= _base_columns(proj, b, depth)
    return out


def _is_identifier(table: str, column: str) -> bool:
    return column in IDENTIFIER_COLUMNS.get(table, set()) or column in BLOCKED_COLUMNS.get(table, set())


PASSTHROUGH = (exp.Alias, exp.Cast, exp.TryCast, exp.Paren)


def _direct_identifiers(node: exp.Expression, scope: Scope, depth: int = 0) -> set[str]:
    """Identifier columns that `node` IS (after renames/casts), traced through CTEs/subqueries.

    A computed value (age band from birthdate, year(...), CASE ...) is not a direct identifier.
    """
    while isinstance(node, PASSTHROUGH):
        node = node.this
    if not isinstance(node, exp.Column) or depth > 20:
        return set()
    src = scope.sources.get(node.table)
    if isinstance(src, exp.Table):
        t, c = src.name.lower(), node.name.lower()
        return {f"{t}.{c}"} if _is_identifier(t, c) else set()
    if isinstance(src, Scope):
        out: set[str] = set()
        for b in (src.set_operation_scopes or [src]):
            sel = b.expression
            if isinstance(sel, exp.Select):
                for proj in sel.expressions:
                    if proj.alias_or_name.lower() == node.name.lower():
                        out |= _direct_identifiers(proj, b, depth + 1)
        return out
    return set()


# ---------------------------------------------------------------- validate

def validate(sql: str, schema: dict[str, dict[str, str]], max_rows: int = MAX_ROWS) -> GuardResult:
    sql = (sql or "").strip().rstrip(";").strip()
    if not sql:
        return _fail("empty", "No SQL was provided.", "Return a single SELECT statement.")

    # 1. parse, single statement, SELECT only
    try:
        stmts = [s for s in sqlglot.parse(sql, read=DIALECT) if s is not None]
    except ParseError as e:
        return _fail("parse", f"SQL could not be parsed: {str(e).splitlines()[0]}",
                     "Write valid DuckDB SQL.")
    if len(stmts) != 1:
        return _fail("single_statement", f"Found {len(stmts)} statements.",
                     "Return exactly one SELECT statement, no semicolons in between.")
    tree = stmts[0]
    if not isinstance(tree, (exp.Select, exp.SetOperation)):
        return _fail("select_only", f"Only SELECT queries are allowed (got {tree.key.upper()}).",
                     "This is a read-only analytics database. Rewrite as a SELECT that aggregates.")
    for node in tree.walk():
        if isinstance(node, FORBIDDEN_NODES):
            return _fail("forbidden_operation", f"Forbidden operation: {node.key.upper()}.",
                         "Only read from the allow-listed tables.")
        if isinstance(node, (exp.Anonymous, exp.Func)):
            fname = node.name if isinstance(node, exp.Anonymous) else node.sql_name()
            if fname and FORBIDDEN_FUNCS.match(fname):
                return _fail("forbidden_function", f"Function {fname}() is not allowed.",
                             "Do not read files or system settings; query the tables only.")

    # 2. allow-list tables (CTE names are fine)
    cte_names = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    for t in tree.find_all(exp.Table):
        name = t.name.lower()
        if name in cte_names:
            continue
        if t.args.get("db") or t.args.get("catalog") or name not in ALLOWED_TABLES or name not in schema:
            return _fail("table_not_allowed", f"Table '{t.sql(dialect=DIALECT)}' is not allowed.",
                         f"Use only: {', '.join(sorted(ALLOWED_TABLES))}.")

    # qualify: resolves every column to a source, expands *, errors on unknown columns
    try:
        tree = qualify(tree, schema=schema, dialect=DIALECT, validate_qualify_columns=True,
                       quote_identifiers=False)
    except OptimizeError as e:
        return _fail("unknown_column", f"Column resolution failed: {e}",
                     "Use only columns listed by get_schema(), qualified with their table alias.")

    root = build_scope(tree)
    if root is None:
        return _fail("parse", "Could not analyse query scopes.", "Simplify the query.")

    # blocked columns anywhere
    for scope in root.traverse():
        for col in scope.columns:
            src = scope.sources.get(col.table)
            if isinstance(src, exp.Table):
                t, c = src.name.lower(), col.name.lower()
                if c in BLOCKED_COLUMNS.get(t, set()):
                    return _fail("blocked_column", f"Column {t}.{c} is never accessible.",
                                 "Patient names and addresses cannot be queried. Return aggregate counts instead.")

    # 3. aggregate-only output on the outermost select(s)
    outer_scopes = root.set_operation_scopes or [root]
    flat: list[Scope] = []
    while outer_scopes:
        s = outer_scopes.pop(0)
        if s.set_operation_scopes:
            outer_scopes = list(s.set_operation_scopes) + outer_scopes
        else:
            flat.append(s)

    count_cols: list[str] = []
    metric_cols: list[str] = []
    group_cols: list[str] = []
    violations: list[Violation] = []

    for scope in flat:
        sel = scope.expression
        if not isinstance(sel, exp.Select):
            continue
        group = sel.args.get("group")
        group_exprs = [g for g in (group.expressions if group else [])]
        group_sql = {g.sql(dialect=DIALECT) for g in group_exprs}
        has_agg = any(p.find(exp.AggFunc) for p in sel.expressions)
        if not has_agg:
            violations.append(Violation(
                "aggregate_only", "The final SELECT returns row-level data (no aggregate).",
                "Return only aggregates such as COUNT(DISTINCT patient), optionally GROUP BY a "
                "category like payer name, gender, or age band."))
            continue

        for g in group_exprs:
            if isinstance(g, exp.Literal) and g.is_int and 0 < int(g.name) <= len(sel.expressions):
                g = sel.expressions[int(g.name) - 1]  # GROUP BY 1 -> first projection
            leaked = sorted(_direct_identifiers(g, scope))
            if leaked:
                violations.append(Violation(
                    "identifier_group_key", f"GROUP BY exposes identifiers: {', '.join(leaked)}.",
                    "Group by a category (payer name, gender, race, age band, year), never by "
                    "patient/encounter id, birthdate, or zip."))

        for proj in sel.expressions:
            name = proj.alias_or_name
            inner = proj.this if isinstance(proj, exp.Alias) else proj
            aggs = list(inner.find_all(exp.AggFunc))
            for a in aggs:
                fname = a.sql_name() if not isinstance(a, exp.Anonymous) else a.name
                if ROW_LEAKING_AGGS.match(fname or "") or isinstance(a, (exp.ArrayAgg, exp.GroupConcat)):
                    violations.append(Violation(
                        "row_leaking_aggregate", f"{fname}() returns individual values.",
                        "Use COUNT/SUM/AVG/percentages instead."))
                if isinstance(a, (exp.Min, exp.Max)):
                    leaked = [f"{t}.{c}" for t, c in _base_columns(a, scope) if _is_identifier(t, c)]
                    if leaked:
                        violations.append(Violation(
                            "identifier_in_aggregate", f"{fname}() over identifier {', '.join(leaked)}.",
                            "Do not output min/max of ids or dates of birth/death."))
            if aggs:
                metric_cols.append(name)
                # a pure count (not a rate/ratio built from counts) drives small-cell suppression
                if any(isinstance(a, exp.Count) for a in aggs) and inner.find(exp.Avg, exp.Div, exp.Mul) is None:
                    count_cols.append(name)
                continue
            # non-aggregate projection: must be a group key (or a literal) and not an identifier
            if not list(inner.find_all(exp.Column)):
                continue
            if inner.sql(dialect=DIALECT) not in group_sql and not any(
                    c.sql(dialect=DIALECT) in group_sql for c in inner.find_all(exp.Column)):
                violations.append(Violation(
                    "aggregate_only", f"Output column '{name}' is neither aggregated nor grouped.",
                    "Every non-aggregate output column must appear in GROUP BY."))
                continue
            leaked = sorted(_direct_identifiers(inner, scope))
            if leaked:
                violations.append(Violation(
                    "identifier_in_output", f"Output column '{name}' exposes {', '.join(leaked)}.",
                    "Output categories and counts only."))
            else:
                group_cols.append(name)

    if violations:
        return GuardResult(ok=False, violations=violations)

    # 4. enforce LIMIT
    limit = tree.args.get("limit")
    current = None
    if limit is not None:
        try:
            current = int(limit.expression.name)
        except (AttributeError, ValueError):
            current = None
    if current is None or current > max_rows:
        tree = tree.limit(max_rows, copy=False)

    return GuardResult(ok=True, sql=tree.sql(dialect=DIALECT), count_columns=count_cols,
                       metric_columns=metric_cols, group_columns=group_cols)


# ---------------------------------------------------------------- post-execution

@dataclass
class GuardedResult:
    columns: list[str]
    rows: list[list[Any]]
    masked_rows: int = 0
    blocked: bool = False
    message: str = ""


def postprocess(columns: list[str], rows: list[tuple], guard: GuardResult,
                min_cell: int = MIN_CELL) -> GuardedResult:
    """Small-cell suppression + UUID backstop. Masked cells become None."""
    for r in rows:
        for v in r:
            if isinstance(v, str) and UUID_RE.match(v.strip()):
                return GuardedResult(columns, [], blocked=True,
                                     message="Result contained record identifiers and was withheld.")

    count_idx = [columns.index(c) for c in guard.count_columns if c in columns]
    metric_idx = [columns.index(c) for c in guard.metric_columns if c in columns]
    # If we could not tell which columns are counts, treat every integer metric as one.
    if not count_idx:
        count_idx = [i for i in metric_idx if rows and all(isinstance(r[i], int) or r[i] is None for r in rows)]

    out, masked = [], 0
    for r in rows:
        r = list(r)
        small = any(isinstance(r[i], (int, float)) and 0 < r[i] < min_cell for i in count_idx)
        if small:
            for i in metric_idx:
                r[i] = None
            masked += 1
        out.append(r)
    msg = f"{masked} group(s) with fewer than {min_cell} patients were masked." if masked else ""
    return GuardedResult(columns, out, masked_rows=masked, message=msg)
