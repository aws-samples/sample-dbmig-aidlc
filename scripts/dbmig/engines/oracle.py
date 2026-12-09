"""Oracle source helpers: catalog inventory, DDL extraction, code objects.

Uses an open ``oracledb`` (thin-mode) connection. DDL is extracted with
``DBMS_METADATA`` so the output reflects exactly what the source defines.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from . import _common


def server_version(conn) -> str:
    cur = conn.cursor()
    try:
        cur.execute("SELECT banner FROM v$version WHERE ROWNUM = 1")
        row = cur.fetchone()
        return row[0] if row else "unknown"
    except Exception:
        return getattr(conn, "version", "unknown")
    finally:
        cur.close()


def _set_metadata_transform(conn) -> None:
    """Make DBMS_METADATA output clean, portable DDL (best-effort)."""
    cur = conn.cursor()
    try:
        cur.execute(
            """
            BEGIN
              DBMS_METADATA.SET_TRANSFORM_PARAM(
                DBMS_METADATA.SESSION_TRANSFORM, 'PRETTY', TRUE);
              DBMS_METADATA.SET_TRANSFORM_PARAM(
                DBMS_METADATA.SESSION_TRANSFORM, 'SQLTERMINATOR', TRUE);
              DBMS_METADATA.SET_TRANSFORM_PARAM(
                DBMS_METADATA.SESSION_TRANSFORM, 'SEGMENT_ATTRIBUTES', FALSE);
              DBMS_METADATA.SET_TRANSFORM_PARAM(
                DBMS_METADATA.SESSION_TRANSFORM, 'STORAGE', FALSE);
              DBMS_METADATA.SET_TRANSFORM_PARAM(
                DBMS_METADATA.SESSION_TRANSFORM, 'TABLESPACE', FALSE);
              DBMS_METADATA.SET_TRANSFORM_PARAM(
                DBMS_METADATA.SESSION_TRANSFORM, 'CONSTRAINTS_AS_ALTER', TRUE);
              DBMS_METADATA.SET_TRANSFORM_PARAM(
                DBMS_METADATA.SESSION_TRANSFORM, 'REF_CONSTRAINTS', FALSE);
            END;
            """
        )
    except Exception as exc:  # noqa: BLE001
        # Defaults still produce valid DDL if the session transform can't be set,
        # but the DDL will carry storage clauses — say so.
        from .. import console
        console.warn(f"DBMS_METADATA session transform not set ({exc}); DDL keeps storage clauses")
    finally:
        cur.close()


def _read(val) -> str:
    if val is None:
        return ""
    if hasattr(val, "read"):
        return val.read()
    return str(val)


def foreign_key_pairs(conn, schema: str):
    """Return [(child_table, parent_table)] for FK (R) constraints in the schema."""
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT c.table_name, r.table_name "
            "FROM all_constraints c "
            "JOIN all_constraints r ON c.r_owner = r.owner "
            " AND c.r_constraint_name = r.constraint_name "
            "WHERE c.owner = :o AND c.constraint_type = 'R' AND r.owner = :o",
            o=schema.upper(),
        )
        return [(row[0], row[1]) for row in cur.fetchall()]
    except Exception:
        return []
    finally:
        cur.close()


def package_routines(conn, schema: str):
    """Return [{package, name, kind, overload}] for package subprograms and
    standalone procedures/functions in the schema, from ALL_PROCEDURES — used to
    detect package-flattening naming conflicts."""
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT object_name, procedure_name, object_type, overload "
            "FROM all_procedures "
            "WHERE owner = :o AND object_type IN ('PACKAGE','PROCEDURE','FUNCTION')",
            o=schema.upper(),
        )
        rows = cur.fetchall()
    except Exception:
        return []
    finally:
        cur.close()

    out = []
    seen_standalone = set()
    for object_name, procedure_name, object_type, overload in rows:
        if object_type == "PACKAGE":
            if procedure_name:  # skip the package-init row (NULL procedure_name)
                out.append({"package": object_name, "name": procedure_name,
                            "kind": "PACKAGE_ROUTINE", "overload": overload})
        elif object_name not in seen_standalone:
            seen_standalone.add(object_name)
            out.append({"package": None, "name": object_name,
                        "kind": object_type, "overload": overload})
    return out


# Oracle-generated internal/secondary tables that appear in ALL_TABLES but are
# NOT user objects and must never be migrated: Oracle Text (CONTEXT) index
# tables (DR$<idx>$I/K/N/U...), materialized-view logs (MLOG$/RUPD$), IOT
# overflow segments, nested-table storage and domain-index secondary tables.
# Applied (alias ``t``) to every ALL_TABLES read — list_tables AND inventory.
INTERNAL_TABLE_FILTER = (
    "t.table_name NOT LIKE 'DR$%' AND t.table_name NOT LIKE 'MLOG$%' AND t.table_name NOT LIKE 'RUPD$%' AND t.table_name NOT LIKE 'SYS_IOT_OVER_%' AND t.nested = 'NO' AND (t.secondary = 'N' OR t.secondary IS NULL)")

# Same exclusion for ALL_OBJECTS names (DR$ tables *and* their DR$ indexes).
INTERNAL_OBJECT_FILTER = (
    "object_name NOT LIKE 'DR$%' AND object_name NOT LIKE 'MLOG$%' AND object_name NOT LIKE 'RUPD$%' AND object_name NOT LIKE 'SYS_IOT_OVER_%'")

# Complete query texts are static literals (no string formatting); the filter text is
# repeated verbatim and a unit test asserts each query embeds its filter exactly.
SQL_LIST_TABLES = ("SELECT table_name FROM all_tables t WHERE owner = :owner AND t.table_name NOT LIKE 'DR$%' AND t.table_name NOT LIKE 'MLOG$%' AND t.table_name NOT LIKE 'RUPD$%' AND t.table_name NOT LIKE 'SYS_IOT_OVER_%' AND t.nested = 'NO' AND (t.secondary = 'N' OR t.secondary IS NULL) ORDER BY table_name")
SQL_OBJECT_COUNTS = ("SELECT object_type, COUNT(*) FROM all_objects WHERE owner = :o AND object_name NOT LIKE 'DR$%' AND object_name NOT LIKE 'MLOG$%' AND object_name NOT LIKE 'RUPD$%' AND object_name NOT LIKE 'SYS_IOT_OVER_%' GROUP BY object_type ORDER BY object_type")
SQL_EXCLUDED_COUNTS = ("SELECT object_type, COUNT(*) FROM all_objects WHERE owner = :o AND NOT (object_name NOT LIKE 'DR$%' AND object_name NOT LIKE 'MLOG$%' AND object_name NOT LIKE 'RUPD$%' AND object_name NOT LIKE 'SYS_IOT_OVER_%') GROUP BY object_type ORDER BY object_type")
SQL_TABLES = ("SELECT t.table_name, NVL(t.num_rows, -1), (SELECT COUNT(*) FROM all_tab_columns c WHERE c.owner = t.owner AND c.table_name = t.table_name) FROM all_tables t WHERE t.owner = :o AND t.table_name NOT LIKE 'DR$%' AND t.table_name NOT LIKE 'MLOG$%' AND t.table_name NOT LIKE 'RUPD$%' AND t.table_name NOT LIKE 'SYS_IOT_OVER_%' AND t.nested = 'NO' AND (t.secondary = 'N' OR t.secondary IS NULL) ORDER BY t.table_name")
SQL_DATATYPES = ("SELECT c.data_type, COUNT(*) FROM all_tab_columns c JOIN all_tables t ON t.owner = c.owner AND t.table_name = c.table_name WHERE c.owner = :o AND t.table_name NOT LIKE 'DR$%' AND t.table_name NOT LIKE 'MLOG$%' AND t.table_name NOT LIKE 'RUPD$%' AND t.table_name NOT LIKE 'SYS_IOT_OVER_%' AND t.nested = 'NO' AND (t.secondary = 'N' OR t.secondary IS NULL) GROUP BY c.data_type ORDER BY COUNT(*) DESC")

FULLTEXT_DECISION = "fulltext_redesign"


def domain_indexes(conn, schema: str) -> List[Dict[str, Any]]:
    """Domain indexes (Oracle Text CONTEXT/CTXCAT, Spatial, ...) in ``schema``:
    ``[{index, table, columns, indextype, parameters}]``. They have no 1:1 port —
    each needs a target redesign decision."""
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT i.index_name, i.table_name, i.ityp_owner || '.' || i.ityp_name, "
            "       i.parameters, "
            "       (SELECT LISTAGG(c.column_name, ',') WITHIN GROUP "
            "               (ORDER BY c.column_position) "
            "          FROM all_ind_columns c "
            "         WHERE c.index_owner = i.owner AND c.index_name = i.index_name) "
            "FROM all_indexes i "
            "WHERE i.owner = :o AND i.index_type = 'DOMAIN' "
            "ORDER BY i.table_name, i.index_name", o=schema.upper())
        return [{"index": r[0], "table": r[1], "indextype": r[2],
                 "parameters": _read(r[3]).strip() if r[3] else "",
                 "columns": (r[4] or "").split(",") if r[4] else []}
                for r in cur.fetchall()]
    except Exception:
        return []
    finally:
        cur.close()


def fulltext_advisory(idx: Dict[str, Any]) -> str:
    """SQL-comment advisory injected into the owning table's object-unit so the
    conversion stops at a decision instead of porting the domain index 1:1."""
    cols = ", ".join(idx.get("columns") or []) or "?"
    return "\n".join([
        f"-- DECISION REQUIRED ({FULLTEXT_DECISION}): {idx['indextype']} domain index "  # nosemgrep: string-concat-in-list -- intentional: one long message split across lines
        f"{idx['index']} ON {idx['table']}({cols})",
        f"--   parameters: {idx.get('parameters') or '(none)'}",
        "--   This is Oracle Text. It has NO 1:1 equivalent and must be redesigned on",
        "--   the target (see the engine checks: PostgreSQL = tsvector + GIN index,",
        "--   MySQL = FULLTEXT index). Its DR$" + idx['index'] + "$* internal tables are",
        "--   excluded from migration automatically — do NOT create them. Any trigger",
        "--   that only maintains the indexed text column and any ROWID/TOKEN_INFO",
        "--   columns belong to Oracle Text, not to the application data model.",
        "--   ASK the user to confirm the redesign before converting (ambiguity gate).",
        "--   Application counterpart: every CONTAINS(" + cols + ", ...) / SCORE(n)",
        "--   query must be rewritten so its expression matches the new index",
        "--   expression VERBATIM, or the planner silently falls back to a seq scan.",
    ])


def list_tables(conn, schema: str, only: Optional[List[str]] = None) -> List[str]:
    cur = conn.cursor()
    try:
        # Exclude Oracle-generated secondary/internal tables that show up in
        # all_tables but are not user objects: Oracle Text (CONTEXT) index tables
        # (DR$...), materialized-view logs (MLOG$/RUPD$), and IOT overflow segments.
        cur.execute(SQL_LIST_TABLES, owner=schema.upper())
        tables = [r[0] for r in cur.fetchall()]
    finally:
        cur.close()
    if only:
        wanted = {t.upper() for t in only}
        tables = [t for t in tables if t.upper() in wanted]
    return tables


def table_row_estimate(conn, schema: str, table: str) -> int:
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT NVL(num_rows, -1) FROM all_tables "
            "WHERE owner = :o AND table_name = :t",
            o=schema.upper(), t=table.upper(),
        )
        row = cur.fetchone()
        return int(row[0]) if row else -1
    finally:
        cur.close()


def primary_key_columns(conn, schema: str, table: str) -> List[str]:
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT cc.column_name
            FROM all_constraints c
            JOIN all_cons_columns cc
              ON c.owner = cc.owner AND c.constraint_name = cc.constraint_name
            WHERE c.owner = :o AND c.table_name = :t AND c.constraint_type = 'P'
            ORDER BY cc.position
            """,
            o=schema.upper(), t=table.upper(),
        )
        return [r[0] for r in cur.fetchall()]
    finally:
        cur.close()


def unique_key_columns(conn, schema: str, table: str) -> List[str]:
    """Columns of the first UNIQUE constraint whose columns are all NOT NULL (a
    usable row key when the table has no primary key), else []."""
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT c.constraint_name, cc.column_name
            FROM all_constraints c
            JOIN all_cons_columns cc
              ON c.owner = cc.owner AND c.constraint_name = cc.constraint_name
            JOIN all_tab_columns tc
              ON tc.owner = cc.owner AND tc.table_name = cc.table_name
             AND tc.column_name = cc.column_name
            WHERE c.owner = :o AND c.table_name = :t AND c.constraint_type = 'U'
              AND c.status = 'ENABLED'
              AND NOT EXISTS (
                  SELECT 1 FROM all_cons_columns x
                  JOIN all_tab_columns xt
                    ON xt.owner = x.owner AND xt.table_name = x.table_name
                   AND xt.column_name = x.column_name
                  WHERE x.owner = c.owner AND x.constraint_name = c.constraint_name
                    AND xt.nullable = 'Y')
            ORDER BY c.constraint_name, cc.position
            """,
            o=schema.upper(), t=table.upper(),
        )
        rows = cur.fetchall()
    finally:
        cur.close()
    if not rows:
        return []
    first = rows[0][0]
    return [col for name, col in rows if name == first]


def table_columns(conn, schema: str, table: str) -> List[Tuple[str, str]]:
    """Return [(column_name, data_type)] in column order."""
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT column_name, data_type
            FROM all_tab_columns
            WHERE owner = :o AND table_name = :t
            ORDER BY column_id
            """,
            o=schema.upper(), t=table.upper(),
        )
        return [(r[0], r[1]) for r in cur.fetchall()]
    finally:
        cur.close()


_TS_PRECISION_RE = re.compile(r"TIMESTAMP\((\d)\)")


def read_term(col: str, data_type: str) -> str:
    """SELECT-list term reading one column for data movement and the value check.

    ``TIMESTAMP WITH [LOCAL] TIME ZONE`` is read as the same instant in UTC with an
    explicit ``+00:00`` zone: python-oracledb returns these values without their
    offset, so the plain column would be written to a ``timestamptz`` as if it were in
    the toolkit's session time zone (shifted by the offset)."""
    q = '"' + str(col).replace('"', '""') + '"'
    t = str(data_type or "").upper()
    if "TIME ZONE" in t:
        m = _TS_PRECISION_RE.search(t)
        p = m.group(1) if m else "6"
        return f"FROM_TZ(CAST(SYS_EXTRACT_UTC({q}) AS TIMESTAMP({p})), '+00:00') AS {q}"
    return q


def virtual_columns(conn, schema: str, table: str) -> set:
    """Return the names of VIRTUAL (computed) columns for a table.

    A virtual column's value is derived from an expression and is not stored, so
    it must be excluded from data movement — the converted PostgreSQL/MySQL target
    defines it as a GENERATED column, which rejects an explicit inserted value.

    Read from ALL_TAB_COLS, which (unlike ALL_TAB_COLUMNS) exposes the
    VIRTUAL_COLUMN flag. Hidden columns are skipped: the system-generated virtual
    columns backing function-based indexes (SYS_NC...) are HIDDEN and never appear
    in ``table_columns``, so they must not be reported here either."""
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT column_name FROM all_tab_cols "
            "WHERE owner = :o AND table_name = :t "
            "  AND virtual_column = 'YES' AND hidden_column = 'NO' "
            # An XMLTYPE column stored as binary XML is flagged VIRTUAL too (its data
            # lives in a hidden SYS_NC...$ BLOB), but it holds real data to move.
            "  AND data_type <> 'XMLTYPE'",
            o=schema.upper(), t=table.upper(),
        )
        return {r[0] for r in cur.fetchall()}
    except Exception:
        # If the catalog view/flag is unavailable, fail open (copy everything) —
        # the alignment guard still protects against true mismatches.
        return set()
    finally:
        cur.close()


def _get_ddl(conn, object_type: str, name: str, schema: str) -> str:
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT DBMS_METADATA.GET_DDL(:typ, :name, :owner) FROM dual",
            typ=object_type, name=name, owner=schema.upper(),
        )
        row = cur.fetchone()
        return _read(row[0]).strip() if row else ""
    except Exception:
        return ""
    finally:
        cur.close()


def _get_dependent_ddl(conn, object_type: str, table: str, schema: str) -> str:
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT DBMS_METADATA.GET_DEPENDENT_DDL(:typ, :name, :owner) FROM dual",
            typ=object_type, name=table.upper(), owner=schema.upper(),
        )
        row = cur.fetchone()
        return _read(row[0]).strip() if row else ""
    except Exception:
        # ORA-31608 is raised when there are no dependent objects of that type.
        return ""
    finally:
        cur.close()


def object_unit_ddl(conn, schema: str, table: str) -> Dict[str, str]:
    """Extract a table's full object-unit DDL grouped by component.

    Components: table, indexes, constraints (PK/UK/CHECK), ref_constraints (FK),
    triggers, comments, grants. Missing components return ''.
    """
    _set_metadata_transform(conn)
    sch = schema.upper()
    tbl = table.upper()
    return {
        "table": _get_ddl(conn, "TABLE", tbl, sch),
        "indexes": _get_dependent_ddl(conn, "INDEX", tbl, sch),
        "constraints": _get_dependent_ddl(conn, "CONSTRAINT", tbl, sch),
        "ref_constraints": _get_dependent_ddl(conn, "REF_CONSTRAINT", tbl, sch),
        "triggers": _get_dependent_ddl(conn, "TRIGGER", tbl, sch),
        "comments": _get_dependent_ddl(conn, "COMMENT", tbl, sch),
        "grants": _get_dependent_ddl(conn, "OBJECT_GRANT", tbl, sch),
    }


# ---- code objects (separate conversion pass) ------------------------------

# Object types extracted for the stored-code conversion pass.
#
# VIEW is included deliberately: a view is DDL, but converting it needs the same
# context as PL/SQL (it embeds Oracle expressions — NVL, DECODE, ROWNUM, (+) joins,
# implicit casts) and it depends on the functions it calls, so it belongs in this
# pass rather than with table object-units.
CODE_OBJECT_TYPES = [
    "TYPE", "TYPE BODY", "FUNCTION", "VIEW", "PACKAGE", "PROCEDURE",
    "PACKAGE BODY",
]

# Dependency tiers for load ordering (lower tier is created first).
#
# Ordering alone removes whole classes of "does not exist" failures that are pure
# sequencing artifacts rather than conversion defects:
#   * types first     — a function/view signature referencing a composite type
#                       cannot compile before the type exists;
#   * functions before views — views call functions;
#   * package bodies last   — a body may reference any other routine, view or type.
# ``apply_units`` still retries across passes (see engines/_common.multipass_apply),
# so this is an optimisation for the common case, not a correctness requirement:
# genuinely mutually-recursive objects still resolve on a later pass.
CODE_OBJECT_TIERS = {
    "TYPE": 1,
    "TYPE BODY": 2,
    "FUNCTION": 3,
    "VIEW": 4,
    "PACKAGE": 5,          # spec before body, and before routines that call it
    "PROCEDURE": 6,
    "PACKAGE BODY": 7,     # bodies reference everything else
}


def code_object_tier(object_type: str) -> int:
    """Dependency tier for an object type; unknown types load last."""
    return CODE_OBJECT_TIERS.get((object_type or "").upper(), 99)


def build_list_code_objects_sql() -> str:
    """SELECT for stored-code objects, ordered by dependency tier.

    The IN-list and the CASE arms are built from the trusted module constants
    CODE_OBJECT_TYPES / CODE_OBJECT_TIERS (never user input); owner is a bind (:o).
    """
    placeholders = ", ".join(f"'{t}'" for t in CODE_OBJECT_TYPES)
    arms = " ".join(
        f"WHEN '{t}' THEN {code_object_tier(t)}" for t in CODE_OBJECT_TYPES)
    return (
        f"SELECT object_type, object_name FROM all_objects "  # nosec B608
        f"WHERE owner = :o AND object_type IN ({placeholders}) "
        f"ORDER BY CASE object_type {arms} ELSE 99 END, object_name"
    )


def list_code_objects(conn, schema: str) -> List[Tuple[str, str]]:
    """Return [(object_type, object_name)] for PL/SQL code objects."""
    cur = conn.cursor()
    try:
        cur.execute(build_list_code_objects_sql(), o=schema.upper())
        return [(r[0], r[1]) for r in cur.fetchall()]
    finally:
        cur.close()


_DDL_TYPE_MAP = {
    "PACKAGE": "PACKAGE",
    "PACKAGE BODY": "PACKAGE_BODY",
    "TYPE": "TYPE",
    "TYPE BODY": "TYPE_BODY",
    "PROCEDURE": "PROCEDURE",
    "FUNCTION": "FUNCTION",
    "VIEW": "VIEW",
}


def code_object_ddl(conn, schema: str, object_type: str, name: str) -> str:
    meta_type = _DDL_TYPE_MAP.get(object_type, object_type.replace(" ", "_"))
    return _get_ddl(conn, meta_type, name, schema)


# ---- callables + real-data sampling (for equivalence testing) -------------

def list_callables(conn, schema: str) -> List[Tuple[str, str]]:
    """Return [(object_type, name)] for testable callables: functions, procedures,
    and packages (whose public subprograms the AI assistant can target in test specs)."""
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT object_type, object_name
            FROM all_objects
            WHERE owner = :o AND object_type IN ('FUNCTION', 'PROCEDURE', 'PACKAGE')
            ORDER BY object_type, object_name
            """,
            o=schema.upper(),
        )
        return [(r[0], r[1]) for r in cur.fetchall()]
    finally:
        cur.close()


def build_sample_rows_sql(schema: str, table: str, n: int,
                          legacy: bool = False) -> str:
    """Build a 'SELECT * ... FETCH FIRST n ROWS ONLY' statement for sampling.

    ``legacy=True`` (Oracle 11g and older, which have no row-limiting clause)
    uses ``WHERE ROWNUM <= n`` instead.

    Identifiers cannot be bound parameters, so they are validated against a
    strict allowlist (``assert_identifier``) before interpolation; ``n`` is
    coerced to a positive int. See SECURITY.md ("SQL construction").
    """
    assert_identifier(schema, table)
    n = max(1, int(n))
    if legacy:
        return f"SELECT * FROM {schema}.{table} WHERE ROWNUM <= {n}"  # nosec B608
    return f"SELECT * FROM {schema}.{table} FETCH FIRST {n} ROWS ONLY"  # nosec B608


def sample_rows(conn, schema: str, table: str, n: int = 5, legacy: bool = False):
    """Return (columns, rows) of up to ``n`` REAL rows from a source table.

    Used to ground test-case generation in data that actually exists, so the
    generated tests reference real keys/values rather than invented ones.
    """
    sql = build_sample_rows_sql(schema, table, n, legacy=legacy)
    cur = conn.cursor()
    try:
        cur.execute(sql)
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
        return cols, rows
    except Exception:
        return [], []
    finally:
        cur.close()


# ---- inventory ------------------------------------------------------------

def inventory(conn, schema: str) -> Dict[str, Any]:
    """Structured inventory of a schema for the assessment phase."""
    cur = conn.cursor()
    sch = schema.upper()
    result: Dict[str, Any] = {"schema": sch}
    try:
        cur.execute(SQL_OBJECT_COUNTS, o=sch)
        result["object_counts"] = {r[0]: int(r[1]) for r in cur.fetchall()}

        # Report what was excluded, so the counts above are explainable.
        cur.execute(SQL_EXCLUDED_COUNTS, o=sch)
        excluded = {r[0]: int(r[1]) for r in cur.fetchall()}
        if excluded:
            result["excluded_internal_objects"] = excluded

        cur.execute(SQL_TABLES, o=sch)
        result["tables"] = [
            {"name": r[0], "num_rows": int(r[1]), "columns": int(r[2])}
            for r in cur.fetchall()
        ]

        # Datatypes of USER tables only (DR$ tables would add ROWID/BLOB noise).
        cur.execute(SQL_DATATYPES, o=sch)
        result["datatypes"] = {r[0]: int(r[1]) for r in cur.fetchall()}

        cur.execute(
            "SELECT type, name, MAX(line) FROM all_source "
            "WHERE owner = :o GROUP BY type, name ORDER BY MAX(line) DESC",
            o=sch,
        )
        result["code_units"] = [
            {"type": r[0], "name": r[1], "lines": int(r[2])} for r in cur.fetchall()
        ]

        # Cross-schema dependencies: objects in this schema that reference objects in
        # OTHER (non-system) schemas — surfaced so a partial migration sees out-of-scope
        # dependencies up front. (ALL_DEPENDENCIES; SYS/SYSTEM/PUBLIC filtered out.)
        try:
            cur.execute(
                "SELECT name, referenced_owner, referenced_name FROM all_dependencies "
                "WHERE owner = :o AND referenced_owner IS NOT NULL "
                "AND referenced_owner <> :o "
                "AND referenced_owner NOT IN ('SYS','SYSTEM','PUBLIC','XDB','MDSYS','CTXSYS')",
                o=sch,
            )
            result["cross_schema_dependencies"] = _common.summarize_cross_schema_deps(
                [(r[0], r[1], r[2]) for r in cur.fetchall()], sch)
        except Exception:
            result["cross_schema_dependencies"] = []
    finally:
        cur.close()

    # Domain indexes → first-class decision items (not a model-noticed detail).
    didx = domain_indexes(conn, schema)
    if didx:
        result["domain_indexes"] = didx
        result["decision_items"] = [
            {"id": f"{FULLTEXT_DECISION}:{d['table']}.{d['index']}",
             "kind": FULLTEXT_DECISION if "CTXSYS" in d["indextype"].upper()
             else "domain_index_redesign",
             "object": f"{sch}.{d['table']}",
             "index": d["index"], "columns": d["columns"],
             "indextype": d["indextype"],
             "summary": (f"{d['indextype']} index {d['index']} on "
                         f"{d['table']}({', '.join(d['columns'])}) has no 1:1 target "
                         "equivalent — choose a redesign (e.g. PostgreSQL tsvector + "
                         "GIN, MySQL FULLTEXT); internal DR$ tables are excluded."),
             "app_impact": ("rewrite application CONTAINS()/SCORE() queries on "
                            f"{d['table']}.{', '.join(d['columns'])} to the chosen "
                            "target full-text expression, matching the index verbatim"),
             "status": "open"}
            for d in didx]
    return result


# ---- adapter -------------------------------------------------------------

from numbers import Number as _Number  # noqa: E402

from .. import connections as _connections  # noqa: E402
from .base import (CodeObject, ObjectUnit, SourceEngine, assert_identifier,  # noqa: E402
                   build_value_select, rule_term)


class OracleEngine(SourceEngine):
    """Oracle source adapter.

    Minimum supported source: Oracle 11.2. python-oracledb thin mode (default)
    connects to 12.1+; 11.2 needs thick mode (``driver_mode: thick`` + Oracle
    Instant Client 19 or later). SQL newer than 11.2 (FETCH FIRST, 12c) switches to
    a legacy form only when the detected major version is older.
    """

    # FETCH FIRST n ROWS ONLY and identity columns first shipped in 12c.
    ROW_LIMIT_MIN_MAJOR = 12

    def connect(self):
        return _connections.db_connect(self.model)

    def ping_sql(self) -> str:
        return "SELECT 1 FROM dual"

    def server_version(self) -> str:
        return server_version(self.connection)

    def server_time_zone(self):
        # SYSDATE and SYSTIMESTAMP use the database server's operating-system zone,
        # whatever the session time zone is. Oracle reports it only as an offset.
        off = self.scalar(
            "SELECT EXTRACT(TIMEZONE_HOUR FROM SYSTIMESTAMP) * 60 "
            "+ EXTRACT(TIMEZONE_MINUTE FROM SYSTIMESTAMP) FROM dual")
        return {"name": None, "offset_minutes": int(off) if off is not None else None,
                "hint": "offset of SYSTIMESTAMP (the server operating-system zone SYSDATE uses)"}

    def set_session_time_zone(self, zone):
        from ..timezones import safe_zone_name
        # ALTER SESSION cannot bind a value, so the name is bound into a PL/SQL block and
        # quoted there by DBMS_ASSERT; it is also checked for zone-name characters first.
        self.execute("BEGIN EXECUTE IMMEDIATE 'ALTER SESSION SET TIME_ZONE = ' "
                     "|| DBMS_ASSERT.ENQUOTE_LITERAL(:z); END;", {"z": safe_zone_name(zone)})
        return True

    def _detect_major_version(self):
        # oracledb exposes the server version on the connection in both modes.
        return SourceEngine.parse_major_version(getattr(self.connection, "version", None))

    def _legacy(self) -> bool:
        v = self.major_version()
        return v is not None and v < self.ROW_LIMIT_MIN_MAJOR

    def legacy_syntax_note(self) -> str:
        if not self._legacy():
            return ""
        return (f"SOURCE VERSION: Oracle major version {self.major_version()}. Every "
                "source_sql / call_source statement runs on this server, so use only "
                "syntax it supports. NOT available: FETCH FIRST / OFFSET row limiting, "
                "identity columns, DEFAULT ON NULL, sequence.NEXTVAL as a column "
                "DEFAULT, JSON functions (JSON_VALUE, JSON_TABLE, JSON_OBJECT), "
                "LISTAGG ... ON OVERFLOW, VALIDATE_CONVERSION, CAST ... DEFAULT ON "
                "CONVERSION ERROR, APPROX_COUNT_DISTINCT, inline PL/SQL WITH FUNCTION. "
                "Use legacy equivalents (ROWNUM in a subquery, NVL/DECODE, "
                "sequence.NEXTVAL in the INSERT).")

    def list_tables(self, schema, only=None):
        return list_tables(self.connection, schema, only=only)

    def get_table_list(self, schema):
        inv = inventory(self.connection, schema)
        return [{"name": t["name"], "row_count": t["num_rows"],
                 "columns": t["columns"]} for t in inv.get("tables", [])]

    def extract_object_unit(self, schema, table) -> ObjectUnit:
        components = object_unit_ddl(self.connection, schema, table)
        notes = [fulltext_advisory(d) for d in self._domain_indexes(schema)
                 if d["table"].upper() == table.upper()]
        if notes:
            components["advisories"] = "\n\n".join(notes)
        return ObjectUnit(
            schema=schema.upper(), name=table,
            components=components,
            num_rows=table_row_estimate(self.connection, schema, table))

    def extract_code_objects(self, schema):
        out = []
        for object_type, name in list_code_objects(self.connection, schema):
            ddl = code_object_ddl(self.connection, schema, object_type, name)
            if ddl.strip():
                out.append(CodeObject(schema.upper(), object_type, name, ddl))
        return out

    def list_callables(self, schema):
        return list_callables(self.connection, schema)

    def code_object_ddl(self, schema, object_type, name):
        return code_object_ddl(self.connection, schema, object_type, name)

    def sample_rows(self, schema, table, n=5):
        assert_identifier(schema, table)
        return sample_rows(self.connection, schema, table, n=n, legacy=self._legacy())

    def _domain_indexes(self, schema):
        # Cached per schema: extract_units calls extract_object_unit per table.
        cache = self.__dict__.setdefault("_didx_cache", {})
        key = schema.upper()
        if key not in cache:
            cache[key] = domain_indexes(self.connection, schema)
        return cache[key]

    def set_session_schema(self, schema):
        # ALTER SESSION is not transactional, so it survives the per-case
        # rollbacks in run-tests. The schema name cannot be a bind in ALTER SESSION,
        # so a static PL/SQL block receives it as a BIND and validates it server-side
        # with DBMS_ASSERT.SIMPLE_SQL_NAME before use (plus the client-side check).
        assert_identifier(schema)
        self.execute(
            "BEGIN EXECUTE IMMEDIATE 'ALTER SESSION SET CURRENT_SCHEMA = ' || "
            "DBMS_ASSERT.SIMPLE_SQL_NAME(:s); END;", {"s": schema.upper()})

    def standalone_sequences(self, schema):
        # System identity sequences are ISEQ$$_<n>; everything else is a
        # user sequence the identity reset does not cover.
        _, rows = self.fetch(
            "SELECT sequence_name, last_number FROM all_sequences "
            "WHERE sequence_owner = :o AND sequence_name NOT LIKE 'ISEQ$$%' "
            "ORDER BY sequence_name", {"o": schema.upper()})
        return [{"name": r[0], "last_value": int(r[1])} for r in rows]

    def primary_key_columns(self, schema, table):
        return primary_key_columns(self.connection, schema, table)

    def unique_key_columns(self, schema, table):
        return unique_key_columns(self.connection, schema, table)

    def fetch_iter_exact(self, sql, params=None, arraysize=5000):
        """Stream rows with NUMBER fetched as ``Decimal``: python-oracledb returns
        fractional NUMBERs as float by default, which would compare inexactly."""
        import decimal
        import oracledb

        import datetime as _dt

        def _utc(v):
            return v.replace(tzinfo=_dt.timezone.utc) if v is not None else v

        def _number_as_decimal(cursor, metadata):
            if metadata.type_code is oracledb.DB_TYPE_NUMBER:
                return cursor.var(decimal.Decimal, arraysize=cursor.arraysize)
            # read_term() reads time-zone columns as UTC ('+00:00'); the driver drops
            # the offset, so mark the value as UTC for the target driver.
            if metadata.type_code in (oracledb.DB_TYPE_TIMESTAMP_TZ,
                                      oracledb.DB_TYPE_TIMESTAMP_LTZ):
                return cursor.var(metadata.type_code, arraysize=cursor.arraysize,
                                  outconverter=_utc)
            return None

        cur = self.connection.cursor()
        try:
            cur.arraysize = arraysize
            cur.outputtypehandler = _number_as_decimal
            cur.execute(sql, params or {}) if params else cur.execute(sql)
            while True:
                rows = cur.fetchmany(arraysize)
                if not rows:
                    break
                yield from rows
        finally:
            cur.close()

    def value_select(self, schema, table, typed_cols, keys, spec=None, limit=None,
                     exprs=None):
        # Same identifier handling as chunk_iterator: schema/table unquoted (catalog
        # folding), column names quoted. ROWNUM, not FETCH FIRST, so 11.2 works.
        assert_identifier(schema, table, *keys)
        q = lambda c: '"' + str(c).replace('"', '""') + '"'  # noqa: E731
        exprs = exprs or {}
        terms = [rule_term(exprs[c], q(c)) if c in exprs else read_term(c, t)
                 for c, t in typed_cols]
        return build_value_select(f"{schema}.{table}", terms, [q(k) for k in keys], spec,
                                  limit, style="named", limit_style="rownum")

    def key_scan_sql(self, schema, table, keys):
        assert_identifier(schema, table, *keys)
        ks = ", ".join(f'"{k}"' for k in keys)
        return f"SELECT {ks} FROM {schema}.{table} ORDER BY {ks}"  # nosec B608

    def table_columns(self, schema, table):
        return table_columns(self.connection, schema, table)

    def virtual_columns(self, schema, table):
        return virtual_columns(self.connection, schema, table)

    def chunk_iterator(self, schema, table, pk_cols, batch_size,
                       pk_lo=None, pk_hi=None):
        # Identifiers are interpolated (not bound), so validate them. Oracle is
        # case-insensitive for unquoted names, so schema/table stay unquoted to
        # preserve the catalog's folding behavior.
        assert_identifier(schema, table, *pk_cols)
        # data_columns excludes VIRTUAL (computed) columns: they are derived on the
        # source and land in a GENERATED target column, which rejects writes.
        col_list = ", ".join(read_term(c, t) for c, t in self.data_columns(schema, table)) or "*"
        base = f"SELECT {col_list} FROM {schema}.{table}"  # nosec B608
        if len(pk_cols) == 1:
            pk = pk_cols[0]
            # A shard passes its own [pk_lo, pk_hi); otherwise cover the whole table.
            if pk_lo is not None and pk_hi is not None:
                lo, hi = pk_lo, pk_hi - 1  # hi is exclusive upstream; make inclusive
            else:
                lo = self.scalar(f'SELECT MIN("{pk}") FROM {schema}.{table}')  # nosec B608
                hi = self.scalar(f'SELECT MAX("{pk}") FROM {schema}.{table}')  # nosec B608
            if isinstance(lo, _Number) and isinstance(hi, _Number) and hi >= lo:
                lo_i, hi_i = int(lo), int(hi)
                upper_excl = hi_i + 1  # exclusive end of this reader's range
                # Size the step by estimated ROWS, not raw key span, so a sparse PK
                # range does not explode into thousands of near-empty chunks.
                step = self._adaptive_chunk_step(
                    lo_i, hi_i, batch_size, self.row_estimate(schema, table))
                cur = lo_i
                while cur < upper_excl:
                    nxt = min(cur + step, upper_excl)  # clamp so shards never overlap
                    yield (f'{base} WHERE "{pk}" >= :lo AND "{pk}" < :hi '
                           f'ORDER BY "{pk}"', {"lo": cur, "hi": nxt})
                    cur = nxt
                return
        # Fallback: a single full-table chunk (non-numeric / composite / no PK).
        yield (base, {})

    def numeric_pk_bounds(self, schema, table, pk):
        assert_identifier(schema, table, pk)
        lo = self.scalar(f'SELECT MIN("{pk}") FROM {schema}.{table}')  # nosec B608
        hi = self.scalar(f'SELECT MAX("{pk}") FROM {schema}.{table}')  # nosec B608
        if isinstance(lo, _Number) and isinstance(hi, _Number) and hi >= lo:
            return int(lo), int(hi)
        return None

    def row_estimate(self, schema, table):
        return table_row_estimate(self.connection, schema, table)

    def inventory(self, schema):
        return inventory(self.connection, schema)

    def count_rows(self, schema, table):
        assert_identifier(schema, table)
        return int(self.scalar(f"SELECT COUNT(*) FROM {schema}.{table}") or 0)  # nosec B608

    def foreign_key_deps(self, schema, tables):
        up = {t.upper() for t in tables}
        deps = {t: set() for t in up}
        for child, parent in foreign_key_pairs(self.connection, schema):
            c, p = child.upper(), parent.upper()
            if c in up and p in up and c != p:
                deps[c].add(p)
        return deps

    def package_routines(self, schema):
        return package_routines(self.connection, schema)

    # ---- FDW push-down descriptor (oracle_fdw) ----------------------------
    def fdw_wrapper(self):
        return "oracle_fdw"

    def fdw_server_options(self):
        """``dbserver`` connect string for oracle_fdw. EZConnect ``//host:port/service``
        when a service name is configured; otherwise a full TNS DESCRIPTOR carrying
        the SID (EZConnect cannot express a SID)."""
        m = self.model
        host = m.host
        port = int(m.port or 1521)
        if m.service_name:
            dbserver = f"//{host}:{port}/{m.service_name}"
        elif m.sid:
            dbserver = (f"(DESCRIPTION=(ADDRESS=(PROTOCOL=TCP)(HOST={host})(PORT={port}))"
                        f"(CONNECT_DATA=(SID={m.sid})))")
        else:
            dbserver = f"//{host}:{port}"
        return {"dbserver": dbserver}

    def fdw_user_mapping_options(self):
        return {"user": self.model.username, "password": self.model.password}

    def fdw_foreign_table_options(self, schema, table):
        # oracle_fdw addresses the remote table by Oracle's (uppercase) catalog names.
        return {"schema": schema.upper(), "table": table.upper()}
