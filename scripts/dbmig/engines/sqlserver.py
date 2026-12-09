"""SQL Server source adapter (python-tds / pytds).

SQL Server has no ``DBMS_METADATA``-style DDL generator, so this adapter
reconstructs an object-unit's DDL from the system catalogs
(``INFORMATION_SCHEMA`` + ``sys.*``): a CREATE TABLE from column metadata plus
PK/UNIQUE/FK/CHECK constraints, secondary indexes, and triggers. Code objects
(procedures, functions, views) come from ``sys.sql_modules`` / ``OBJECT_DEFINITION``.

The reconstructed DDL is *context for the LLM (the AI assistant)* to convert — it reflects the
source faithfully but is not required to be byte-for-byte the original script.

String literals are inlined (single quotes doubled) to stay driver-paramstyle
agnostic; identifiers are bracket-quoted.
"""
from __future__ import annotations

from numbers import Number
from typing import Any, Dict, List, Optional, Tuple

from .. import connections as _connections
from . import _common
from .base import (CodeObject, ObjectUnit, SourceEngine, assert_identifier,
                   build_value_select, rule_term)


def _lit(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def _q(ident: str) -> str:
    return "[" + str(ident).replace("]", "]]") + "]"


def _xml_agg(item_expr: str, from_where: str, order_by: str) -> str:
    """SQL Server 2008-2016 replacement for ``STRING_AGG(x, ', ') WITHIN GROUP
    (ORDER BY o)`` as a correlated scalar subquery. ``item_expr`` must start with
    the ``', ' +`` separator; STUFF strips the leading one. ``FOR XML PATH(''),
    TYPE`` + ``.value()`` returns the text with XML entities (&, <, >) decoded.
    All arguments are trusted module-level SQL fragments, never user input."""
    return (f"STUFF((SELECT {item_expr} FROM {from_where} ORDER BY {order_by} "  # nosec B608
            "FOR XML PATH(''), TYPE).value('.', 'nvarchar(max)'), 1, 2, '')")


# Types whose binary wire representation is unusable by a generic COPY: extract a
# portable text form at read time so the value lands in a target text column.
#   hierarchyid       -> the '/1/2/' path string  (col.ToString())
#   geography/geometry-> WKT, e.g. 'POINT (...)'   (col.STAsText())
_READ_EXPR_TEMPLATES = {
    "hierarchyid": "{col}.ToString()",
    "geography": "{col}.STAsText()",
    "geometry": "{col}.STAsText()",
}


def read_expr_template(type_name: str):
    """Return a ``{col}``-templated source read expression for a SQL Server type
    that needs read-time conversion (hierarchyid/geography/geometry), or None."""
    return _READ_EXPR_TEMPLATES.get((type_name or "").strip().lower())


def _select_term(col: str, type_name: str) -> str:
    """Build one SELECT-list term for a column: a converting expression aliased
    back to the column name when the type needs it, else the plain quoted column."""
    tmpl = read_expr_template(type_name)
    if tmpl:
        return f"{tmpl.format(col=_q(col))} AS {_q(col)}"
    return _q(col)


def _select_list(typed_cols) -> str:
    """SELECT list from [(name, type), ...], applying read-time conversions."""
    return ", ".join(_select_term(c, t) for c, t in typed_cols) or "*"


def _coltype(dt: str, charlen, prec, scale) -> str:
    d = (dt or "").lower()
    if d in ("varchar", "nvarchar", "char", "nchar", "varbinary", "binary"):
        if charlen in (-1, None):
            return f"{d}(max)" if d.startswith(("var", "n")) else d
        return f"{d}({charlen})"
    if d in ("decimal", "numeric"):
        if prec is not None:
            return f"{d}({prec},{scale or 0})"
        return d
    if d in ("datetime2", "time", "datetimeoffset") and prec is not None:
        return f"{d}({prec})"
    return d


def summarize_cross_schema_deps(rows, schema: str) -> List[Dict[str, Any]]:
    """Re-exported from engines._common (shared with the Oracle adapter)."""
    return _common.summarize_cross_schema_deps(rows, schema)


class SQLServerEngine(SourceEngine):
    """Microsoft SQL Server source adapter.

    Minimum supported source: SQL Server 2008 (major version 10). Catalog reads use
    one modern query each; where a construct is newer than 2008 (STRING_AGG, 2017)
    a legacy form is used only when the detected major version is older.
    """

    # STRING_AGG ... WITHIN GROUP first shipped in SQL Server 2017 (major 14).
    STRING_AGG_MIN_MAJOR = 14

    # Product year -> major version, so ``source.version: 2008`` also works.
    _YEAR_TO_MAJOR = {2008: 10, 2012: 11, 2014: 12, 2016: 13, 2017: 14,
                      2019: 15, 2022: 16, 2025: 17}

    def connect(self):
        return _connections.db_connect(self.model)

    def ping_sql(self) -> str:
        return "SELECT 1"

    def server_version(self) -> str:
        v = self.scalar("SELECT @@VERSION")
        return str(v).splitlines()[0].strip() if v else "unknown"

    @classmethod
    def parse_major_version(cls, value) -> Optional[int]:
        v = SourceEngine.parse_major_version(value)
        return cls._YEAR_TO_MAJOR.get(v, v) if v is not None else None

    # CURRENT_TIMEZONE() (the Windows zone description) first shipped in SQL Server 2019.
    CURRENT_TIMEZONE_MIN_MAJOR = 15

    def server_time_zone(self):
        # GETDATE()/SYSDATETIME() are the server's operating-system local time; SQL
        # Server has no session time zone. SYSDATETIMEOFFSET() exists from 2008.
        off = self.scalar("SELECT DATEPART(TZOFFSET, SYSDATETIMEOFFSET())")
        hint = "offset of SYSDATETIMEOFFSET() (the server zone GETDATE() uses)"
        v = self.major_version()
        if v is not None and v >= self.CURRENT_TIMEZONE_MIN_MAJOR:
            try:
                desc = self.scalar("SELECT CURRENT_TIMEZONE()")
                if desc:
                    hint = f"{desc} (CURRENT_TIMEZONE(); map it to an IANA name for time_zone.source)"
            except Exception:  # noqa: BLE001 - e.g. a restricted login; the offset is enough
                pass
        return {"name": None, "offset_minutes": int(off) if off is not None else None,
                "hint": hint}

    def _detect_major_version(self) -> Optional[int]:
        # SERVERPROPERTY('ProductMajorVersion') does not exist on 2008/2008 R2;
        # 'ProductVersion' ('10.50.6000.34') does on every version.
        v = self.scalar("SELECT CONVERT(varchar(32), SERVERPROPERTY('ProductVersion'))")
        return SourceEngine.parse_major_version(v)

    def _has_string_agg(self) -> bool:
        v = self.major_version()
        return v is None or v >= self.STRING_AGG_MIN_MAJOR

    def legacy_syntax_note(self) -> str:
        v = self.major_version()
        if v is None or v >= self.STRING_AGG_MIN_MAJOR:
            return ""
        missing = ["STRING_AGG", "TRIM", "CONCAT_WS", "TRANSLATE"]
        if v < 13:
            missing += ["STRING_SPLIT", "JSON functions (OPENJSON, FOR JSON, JSON_VALUE)",
                        "DROP ... IF EXISTS"]
        if v < 11:
            missing += ["IIF", "CHOOSE", "TRY_CONVERT/TRY_CAST/TRY_PARSE", "CONCAT",
                        "FORMAT", "EOMONTH/DATEFROMPARTS", "OFFSET ... FETCH",
                        "THROW", "sequences (NEXT VALUE FOR)"]
        return (f"SOURCE VERSION: SQL Server major version {v}. Every source_sql / "
                f"call_source statement runs on this server, so use only syntax it "
                f"supports. NOT available: {', '.join(missing)}. Use legacy equivalents "
                "(CASE, CAST/CONVERT, '+' concatenation, TOP / ROW_NUMBER(), "
                "RAISERROR, STUFF(... FOR XML PATH(''))).")

    # ---- inventory / listings --------------------------------------------
    def list_tables(self, schema: str, only: Optional[List[str]] = None) -> List[str]:
        assert_identifier(schema)
        _, rows = self.fetch(
            "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES "  # nosec B608
            f"WHERE TABLE_SCHEMA = {_lit(schema)} AND TABLE_TYPE = 'BASE TABLE' "
            "ORDER BY TABLE_NAME")
        names = [r[0] for r in rows]
        if only:
            wanted = {t.upper() for t in only}
            names = [n for n in names if n.upper() in wanted]
        return names

    def table_columns(self, schema: str, table: str) -> List[Tuple[str, str]]:
        assert_identifier(schema, table)
        _, rows = self.fetch(
            "SELECT COLUMN_NAME, DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS "  # nosec B608
            f"WHERE TABLE_SCHEMA = {_lit(schema)} AND TABLE_NAME = {_lit(table)} "
            "ORDER BY ORDINAL_POSITION")
        return [(r[0], r[1]) for r in rows]

    def virtual_columns(self, schema: str, table: str) -> set:
        """Computed columns are derived on the source and are converted to GENERATED
        columns on the target, which reject inserted values — so they are excluded
        from data movement (see ``SourceEngine.data_columns``)."""
        assert_identifier(schema, table)
        return set(self._computed_columns(schema, table).keys())

    def primary_key_columns(self, schema: str, table: str) -> List[str]:
        return self._primary_key_columns(schema, table)

    def value_select(self, schema, table, typed_cols, keys, spec=None, limit=None,
                     exprs=None):
        assert_identifier(schema, table, *keys)
        exprs = exprs or {}
        terms, rules = [], []
        for c, t in typed_cols:
            if c in exprs:
                rules.append(len(terms))
                terms.append(rule_term(exprs[c], _q(c)))
            else:
                terms.append(_select_term(c, t))
        return build_value_select(f"{_q(schema)}.{_q(table)}", terms, [_q(k) for k in keys],
                                  spec, limit, style="pyformat", limit_style="top",
                                  row_in=False, rule_terms=rules)

    def key_scan_sql(self, schema, table, keys):
        assert_identifier(schema, table, *keys)
        ks = ", ".join(_q(k) for k in keys)
        return f"SELECT {ks} FROM {_q(schema)}.{_q(table)} ORDER BY {ks}"  # nosec B608

    def _primary_key_columns(self, schema: str, table: str) -> List[str]:
        assert_identifier(schema, table)
        _, rows = self.fetch(
            "SELECT kcu.COLUMN_NAME "  # nosec B608
            "FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc "
            "JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE kcu "
            "  ON tc.CONSTRAINT_NAME = kcu.CONSTRAINT_NAME "
            " AND tc.TABLE_SCHEMA = kcu.TABLE_SCHEMA "
            f"WHERE tc.CONSTRAINT_TYPE = 'PRIMARY KEY' "
            f"  AND tc.TABLE_SCHEMA = {_lit(schema)} AND tc.TABLE_NAME = {_lit(table)} "
            "ORDER BY kcu.ORDINAL_POSITION")
        return [r[0] for r in rows]

    def unique_key_columns(self, schema: str, table: str) -> List[str]:
        """Columns of the first unfiltered unique index whose columns are all NOT
        NULL (a usable row key when the table has no primary key), else []."""
        assert_identifier(schema, table)
        _, rows = self.fetch(
            "SELECT i.name, c.name "  # nosec B608
            "FROM sys.indexes i "
            "JOIN sys.tables t ON i.object_id = t.object_id "
            "JOIN sys.schemas s ON t.schema_id = s.schema_id "
            "JOIN sys.index_columns ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id "
            "JOIN sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id "
            f"WHERE s.name = {_lit(schema)} AND t.name = {_lit(table)} "
            "  AND i.is_unique = 1 AND i.is_primary_key = 0 AND i.has_filter = 0 "
            "  AND i.is_disabled = 0 AND ic.is_included_column = 0 "
            "  AND NOT EXISTS (SELECT 1 FROM sys.index_columns ic2 "
            "      JOIN sys.columns c2 ON c2.object_id = ic2.object_id AND c2.column_id = ic2.column_id "
            "      WHERE ic2.object_id = i.object_id AND ic2.index_id = i.index_id "
            "        AND c2.is_nullable = 1) "
            "ORDER BY i.name, ic.key_ordinal")
        if not rows:
            return []
        first = rows[0][0]
        return [col for name, col in rows if name == first]

    def _row_count_estimate(self, schema: str, table: str) -> int:
        v = self.scalar(
            "SELECT SUM(p.rows) FROM sys.partitions p "  # nosec B608
            "JOIN sys.tables t ON p.object_id = t.object_id "
            "JOIN sys.schemas s ON t.schema_id = s.schema_id "
            f"WHERE s.name = {_lit(schema)} AND t.name = {_lit(table)} "
            "AND p.index_id IN (0,1)")
        return int(v) if v is not None else -1

    # ---- DDL reconstruction ----------------------------------------------
    def _computed_columns(self, schema: str, table: str) -> Dict[str, str]:
        """Map of computed-column name -> its SQL Server definition. These appear
        in INFORMATION_SCHEMA.COLUMNS as ordinary columns (no expression), so we
        annotate them for the converter (migrate as a stored value, or convert to
        a PostgreSQL GENERATED column)."""
        oid = f"OBJECT_ID({_lit(schema + '.' + table)})"
        try:
            _, rows = self.fetch(
                f"SELECT name, definition FROM sys.computed_columns WHERE object_id = {oid}")  # nosec B608
            return {r[0]: (r[1] or "").strip() for r in rows}
        except Exception:
            return {}

    def _table_ddl(self, schema: str, table: str) -> str:
        _, rows = self.fetch(
            "SELECT COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH, "  # nosec B608
            "NUMERIC_PRECISION, NUMERIC_SCALE, IS_NULLABLE, COLUMN_DEFAULT, "
            f"COLUMNPROPERTY(OBJECT_ID({_lit(schema + '.' + table)}), COLUMN_NAME, 'IsIdentity') "
            "FROM INFORMATION_SCHEMA.COLUMNS "
            f"WHERE TABLE_SCHEMA = {_lit(schema)} AND TABLE_NAME = {_lit(table)} "
            "ORDER BY ORDINAL_POSITION")
        cols = []
        computed = self._computed_columns(schema, table)
        for name, dt, clen, prec, scale, nullable, default, is_identity in rows:
            parts = [f"    {_q(name)} {_coltype(dt, clen, prec, scale)}"]
            if is_identity:
                parts.append("IDENTITY(1,1)")
            if (nullable or "").upper() == "NO":
                parts.append("NOT NULL")
            if default is not None:
                parts.append(f"DEFAULT {default}")
            line = " ".join(parts)
            if name in computed:
                # Computed in source — flag so the converter chooses a stored
                # value (migrate the computed result) or a GENERATED column.
                line = f"    -- computed in source: {computed[name]}\n" + line
            cols.append(line)
        body = ",\n".join(cols)
        return f"CREATE TABLE {_q(schema)}.{_q(table)} (\n{body}\n);"

    def _constraints_ddl(self, schema: str, table: str) -> str:
        oid = f"OBJECT_ID({_lit(schema + '.' + table)})"
        out = []
        # PK / UNIQUE
        if self._has_string_agg():
            sql = (
                "SELECT tc.CONSTRAINT_NAME, tc.CONSTRAINT_TYPE, "  # nosec B608
                "(SELECT STRING_AGG(QUOTENAME(kcu.COLUMN_NAME), ', ') "
                "   WITHIN GROUP (ORDER BY kcu.ORDINAL_POSITION) "
                " FROM INFORMATION_SCHEMA.KEY_COLUMN_USAGE kcu "
                " WHERE kcu.CONSTRAINT_NAME = tc.CONSTRAINT_NAME "
                "   AND kcu.TABLE_SCHEMA = tc.TABLE_SCHEMA) AS cols "
                "FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc "
                f"WHERE tc.TABLE_SCHEMA = {_lit(schema)} AND tc.TABLE_NAME = {_lit(table)} "
                "AND tc.CONSTRAINT_TYPE IN ('PRIMARY KEY','UNIQUE')")
        else:  # SQL Server 2008-2016: ordered list via FOR XML PATH
            sql = (
                "SELECT tc.CONSTRAINT_NAME, tc.CONSTRAINT_TYPE, "  # nosec B608
                + _xml_agg("', ' + QUOTENAME(kcu.COLUMN_NAME)",
                           "INFORMATION_SCHEMA.KEY_COLUMN_USAGE kcu "
                           "WHERE kcu.CONSTRAINT_NAME = tc.CONSTRAINT_NAME "
                           "AND kcu.TABLE_SCHEMA = tc.TABLE_SCHEMA",
                           "kcu.ORDINAL_POSITION") + " AS cols "
                "FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc "
                f"WHERE tc.TABLE_SCHEMA = {_lit(schema)} AND tc.TABLE_NAME = {_lit(table)} "
                "AND tc.CONSTRAINT_TYPE IN ('PRIMARY KEY','UNIQUE')")
        _, rows = self.fetch(sql)
        for cname, ctype, cols in rows:
            if cols:
                out.append(f"ALTER TABLE {_q(schema)}.{_q(table)} ADD CONSTRAINT "
                           f"{_q(cname)} {ctype} ({cols});")
        # CHECK
        _, rows = self.fetch(
            f"SELECT name, definition FROM sys.check_constraints WHERE parent_object_id = {oid}")  # nosec B608
        for cname, definition in rows:
            out.append(f"ALTER TABLE {_q(schema)}.{_q(table)} ADD CONSTRAINT "
                       f"{_q(cname)} CHECK {definition};")
        return "\n".join(out)

    def _foreign_keys_ddl(self, schema: str, table: str) -> str:
        oid = f"OBJECT_ID({_lit(schema + '.' + table)})"
        if self._has_string_agg():
            sql = (
                "SELECT fk.name, "  # nosec B608
                " STRING_AGG(QUOTENAME(COL_NAME(fkc.parent_object_id, fkc.parent_column_id)), ', ') "
                "   WITHIN GROUP (ORDER BY fkc.constraint_column_id) AS cols, "
                " OBJECT_SCHEMA_NAME(fk.referenced_object_id) AS ref_schema, "
                " OBJECT_NAME(fk.referenced_object_id) AS ref_name, "
                " STRING_AGG(QUOTENAME(COL_NAME(fkc.referenced_object_id, fkc.referenced_column_id)), ', ') "
                "   WITHIN GROUP (ORDER BY fkc.constraint_column_id) AS ref_cols "
                "FROM sys.foreign_keys fk "
                "JOIN sys.foreign_key_columns fkc ON fk.object_id = fkc.constraint_object_id "
                f"WHERE fk.parent_object_id = {oid} "
                "GROUP BY fk.name, fk.referenced_object_id")
        else:  # SQL Server 2008-2016: one correlated FOR XML PATH list per side
            fkc_from = ("sys.foreign_key_columns fkc "
                        "WHERE fkc.constraint_object_id = fk.object_id")
            sql = (
                "SELECT fk.name, "  # nosec B608
                + _xml_agg("', ' + QUOTENAME(COL_NAME(fkc.parent_object_id, "
                           "fkc.parent_column_id))", fkc_from,
                           "fkc.constraint_column_id") + " AS cols, "
                " OBJECT_SCHEMA_NAME(fk.referenced_object_id) AS ref_schema, "
                " OBJECT_NAME(fk.referenced_object_id) AS ref_name, "
                + _xml_agg("', ' + QUOTENAME(COL_NAME(fkc.referenced_object_id, "
                           "fkc.referenced_column_id))", fkc_from,
                           "fkc.constraint_column_id") + " AS ref_cols "
                "FROM sys.foreign_keys fk "
                f"WHERE fk.parent_object_id = {oid}")
        _, rows = self.fetch(sql)
        out = []
        for name, cols, ref_schema, ref_name, ref_cols in rows:
            ref_table = f"{_q(ref_schema)}.{_q(ref_name)}"
            out.append(f"ALTER TABLE {_q(schema)}.{_q(table)} ADD CONSTRAINT "
                       f"{_q(name)} FOREIGN KEY ({cols}) REFERENCES {ref_table} ({ref_cols});")
        return "\n".join(out)

    def _indexes_ddl(self, schema: str, table: str) -> str:
        oid = f"OBJECT_ID({_lit(schema + '.' + table)})"
        if self._has_string_agg():
            sql = (
                "SELECT i.name, i.is_unique, i.type_desc, "  # nosec B608
                " STRING_AGG(c.name, ', ') WITHIN GROUP (ORDER BY ic.key_ordinal) AS cols "
                "FROM sys.indexes i "
                "JOIN sys.index_columns ic ON i.object_id = ic.object_id "
                " AND i.index_id = ic.index_id AND ic.is_included_column = 0 "
                "JOIN sys.columns c ON ic.object_id = c.object_id AND ic.column_id = c.column_id "
                f"WHERE i.object_id = {oid} AND i.is_primary_key = 0 "
                "AND i.is_unique_constraint = 0 AND i.type IN (1,2) AND i.name IS NOT NULL "
                "GROUP BY i.name, i.is_unique, i.type_desc")
        else:  # SQL Server 2008-2016: ordered key-column list via FOR XML PATH
            sql = (
                "SELECT i.name, i.is_unique, i.type_desc, "  # nosec B608
                + _xml_agg("', ' + c.name",
                           "sys.index_columns ic JOIN sys.columns c "
                           "ON ic.object_id = c.object_id AND ic.column_id = c.column_id "
                           "WHERE ic.object_id = i.object_id AND ic.index_id = i.index_id "
                           "AND ic.is_included_column = 0",
                           "ic.key_ordinal") + " AS cols "
                "FROM sys.indexes i "
                f"WHERE i.object_id = {oid} AND i.is_primary_key = 0 "
                "AND i.is_unique_constraint = 0 AND i.type IN (1,2) AND i.name IS NOT NULL")
        _, rows = self.fetch(sql)
        out = []
        for name, is_unique, type_desc, cols in rows:
            uniq = "UNIQUE " if is_unique else ""
            out.append(f"-- {type_desc}\nCREATE {uniq}INDEX {_q(name)} "
                       f"ON {_q(schema)}.{_q(table)} ({cols});")
        return "\n".join(out)

    def _triggers_ddl(self, schema: str, table: str) -> str:
        oid = f"OBJECT_ID({_lit(schema + '.' + table)})"
        _, rows = self.fetch(
            "SELECT m.definition FROM sys.triggers t "  # nosec B608
            "JOIN sys.sql_modules m ON t.object_id = m.object_id "
            f"WHERE t.parent_id = {oid}")
        return "\n\n".join((r[0] or "").strip() for r in rows if r[0])

    def extract_object_unit(self, schema: str, table: str) -> ObjectUnit:
        assert_identifier(schema, table)
        components = {
            "table": self._table_ddl(schema, table),
            "constraints": self._constraints_ddl(schema, table),
            "ref_constraints": self._foreign_keys_ddl(schema, table),
            "indexes": self._indexes_ddl(schema, table),
            "triggers": self._triggers_ddl(schema, table),
            "comments": "",
            "grants": "",
        }
        return ObjectUnit(schema=schema, name=table, components=components,
                          num_rows=self._row_count_estimate(schema, table))

    # ---- code objects -----------------------------------------------------
    _TYPE_DESC = {"P": "PROCEDURE", "FN": "FUNCTION", "IF": "FUNCTION",
                  "TF": "FUNCTION", "V": "VIEW"}

    # Dependency tiers for load ordering (lower is created first).
    #
    # ``ORDER BY o.type`` sorts by SQL Server's *type code*, which alphabetically
    # yields FN, IF, P, TF, V — loading PROCEDUREs (P) before table-valued functions
    # (TF) and views (V), even though procedures routinely reference both. That
    # produces "Invalid object name" failures that are pure sequencing artifacts
    # rather than conversion defects. Order by dependency instead:
    #   scalar/inline functions -> table-valued functions -> views -> procedures.
    # ``apply_units`` still retries across passes (engines/_common.multipass_apply),
    # so this is an optimisation for the common case, not a correctness requirement.
    _TYPE_TIERS = {"FN": 1, "IF": 2, "TF": 3, "V": 4, "P": 5}

    # Emitted once and reused by both code-object queries below. Built from the
    # trusted module constant above, never from user input.
    _TYPE_ORDER_SQL = (
        "CASE o.type " + " ".join(f"WHEN '{t}' THEN {n}"
                                  for t, n in sorted(_TYPE_TIERS.items(),
                                                     key=lambda kv: kv[1]))
        + " ELSE 99 END, o.name"
    )

    def list_callables(self, schema: str) -> List[Tuple[str, str]]:
        _, rows = self.fetch(
            "SELECT o.type, o.name FROM sys.objects o "  # nosec B608
            "JOIN sys.schemas s ON o.schema_id = s.schema_id "
            f"WHERE s.name = {_lit(schema)} AND o.type IN ('P','FN','IF','TF','V') "
            f"ORDER BY {self._TYPE_ORDER_SQL}")
        return [(self._TYPE_DESC.get(t.strip(), t.strip()), n) for t, n in rows]

    def code_object_ddl(self, schema: str, object_type: str, name: str) -> str:
        assert_identifier(schema, name)
        v = self.scalar(f"SELECT OBJECT_DEFINITION(OBJECT_ID({_lit(schema + '.' + name)}))")
        return (v or "").strip()

    def extract_code_objects(self, schema: str) -> List[CodeObject]:
        _, rows = self.fetch(
            "SELECT o.type, o.name, m.definition FROM sys.sql_modules m "  # nosec B608
            "JOIN sys.objects o ON m.object_id = o.object_id "
            "JOIN sys.schemas s ON o.schema_id = s.schema_id "
            f"WHERE s.name = {_lit(schema)} AND o.type IN ('P','FN','IF','TF','V') "
            f"ORDER BY {self._TYPE_ORDER_SQL}")
        out = []
        for t, name, definition in rows:
            if (definition or "").strip():
                out.append(CodeObject(schema, self._TYPE_DESC.get(t.strip(), t.strip()),
                                      name, definition.strip()))
        return out

    # ---- sampling / chunking ---------------------------------------------
    def sample_rows(self, schema: str, table: str, n: int = 5):
        assert_identifier(schema, table)
        try:
            cols, rows = self.fetch(
                f"SELECT TOP {int(n)} * FROM {_q(schema)}.{_q(table)}")  # nosec B608
            return cols, rows
        except Exception:
            return [], []

    def standalone_sequences(self, schema):
        # SQL Server identity columns do not use sequence objects, so every row
        # of sys.sequences is a standalone user sequence.
        try:
            _, rows = self.fetch(
                "SELECT s.name, CAST(s.current_value AS BIGINT) FROM sys.sequences s "
                "JOIN sys.schemas sc ON sc.schema_id = s.schema_id "
                f"WHERE sc.name = {_lit(schema)} ORDER BY s.name")  # nosec B608
        except Exception:
            return []
        return [{"name": r[0], "last_value": int(r[1])} for r in rows]

    def chunk_iterator(self, schema, table, pk_cols, batch_size,
                       pk_lo=None, pk_hi=None):
        assert_identifier(schema, table, *pk_cols)
        # data_columns excludes computed columns: they are derived on the source
        # and land in a GENERATED target column, which rejects writes.
        typed = self.data_columns(schema, table)
        # Convert hierarchyid/geography/geometry to portable text at read time so
        # a generic COPY into a target text column works (no opaque binary).
        col_list = _select_list(typed)
        base = f"SELECT {col_list} FROM {_q(schema)}.{_q(table)}"  # nosec B608
        if len(pk_cols) == 1:
            pk = pk_cols[0]
            if pk_lo is not None and pk_hi is not None:
                lo, hi = pk_lo, pk_hi - 1
            else:
                lo = self.scalar(f"SELECT MIN({_q(pk)}) FROM {_q(schema)}.{_q(table)}")  # nosec B608
                hi = self.scalar(f"SELECT MAX({_q(pk)}) FROM {_q(schema)}.{_q(table)}")  # nosec B608
            if isinstance(lo, Number) and isinstance(hi, Number) and hi >= lo:
                lo_i, hi_i = int(lo), int(hi)
                upper_excl = hi_i + 1  # exclusive end of this reader's range
                # Size the step by estimated ROWS, not raw key span, so a sparse PK
                # range does not explode into thousands of near-empty chunks.
                step = self._adaptive_chunk_step(
                    lo_i, hi_i, batch_size, self.row_estimate(schema, table))
                cur = lo_i
                while cur < upper_excl:
                    nxt = min(cur + step, upper_excl)  # clamp so shards never overlap
                    yield (f"{base} WHERE {_q(pk)} >= {cur} AND {_q(pk)} < {nxt} "
                           f"ORDER BY {_q(pk)}", {})
                    cur = nxt
                return
        yield (base, {})

    def numeric_pk_bounds(self, schema, table, pk):
        assert_identifier(schema, table, pk)
        lo = self.scalar(f"SELECT MIN({_q(pk)}) FROM {_q(schema)}.{_q(table)}")  # nosec B608
        hi = self.scalar(f"SELECT MAX({_q(pk)}) FROM {_q(schema)}.{_q(table)}")  # nosec B608
        if isinstance(lo, Number) and isinstance(hi, Number) and hi >= lo:
            return int(lo), int(hi)
        return None

    def row_estimate(self, schema, table):
        return self._row_count_estimate(schema, table)

    # ---- aggregate / inventory -------------------------------------------
    def count_rows(self, schema: str, table: str) -> int:
        assert_identifier(schema, table)
        return int(self.scalar(f"SELECT COUNT(*) FROM {_q(schema)}.{_q(table)}") or 0)  # nosec B608

    def foreign_key_deps(self, schema: str, tables):
        up = {t.upper() for t in tables}
        deps = {t: set() for t in up}
        _, rows = self.fetch(
            "SELECT OBJECT_NAME(fk.parent_object_id), "  # nosec B608
            "       OBJECT_SCHEMA_NAME(fk.referenced_object_id), "
            "       OBJECT_NAME(fk.referenced_object_id) "
            "FROM sys.foreign_keys fk "
            "JOIN sys.objects o ON fk.parent_object_id = o.object_id "
            "JOIN sys.schemas s ON o.schema_id = s.schema_id "
            f"WHERE s.name = {_lit(schema)}")
        for child, ref_schema, parent in rows:
            # Only FKs whose referenced table is in the SAME schema affect this
            # schema's load ordering. Without the schema check, a parent in another
            # schema that happens to share a name with an in-scope table would be
            # wrongly treated as in-scope and distort the topological order.
            if (ref_schema or "").upper() != schema.upper():
                continue
            c, p = (child or "").upper(), (parent or "").upper()
            if c in up and p in up and c != p:
                deps[c].add(p)
        return deps

    def get_table_list(self, schema: str) -> List[Dict[str, Any]]:
        out = []
        for name in self.list_tables(schema):
            out.append({"name": name,
                        "row_count": self._row_count_estimate(schema, name),
                        "columns": len(self.table_columns(schema, name))})
        return out

    def cross_schema_dependencies(self, schema: str) -> List[Dict[str, Any]]:
        """Objects in ``schema`` that reference objects in OTHER schemas, grouped by the
        referenced schema (via sys.sql_expression_dependencies). Useful for partial
        migrations: it flags up front what a schema depends on outside its own boundary."""
        assert_identifier(schema)
        try:
            _, rows = self.fetch(
                "SELECT OBJECT_NAME(d.referencing_id) AS obj, "  # nosec B608
                "       rs.name AS ref_schema, ro.name AS ref_obj "
                "FROM sys.sql_expression_dependencies d "
                "JOIN sys.objects o ON o.object_id = d.referencing_id "
                "JOIN sys.schemas s ON s.schema_id = o.schema_id "
                "LEFT JOIN sys.objects ro ON ro.object_id = d.referenced_id "
                "LEFT JOIN sys.schemas rs ON rs.schema_id = ro.schema_id "
                f"WHERE s.name = {_lit(schema)} "
                "AND rs.name IS NOT NULL AND rs.name <> s.name")
        except Exception:
            return []
        return summarize_cross_schema_deps([(r[0], r[1], r[2]) for r in rows], schema)

    def inventory(self, schema: str) -> Dict[str, Any]:
        result: Dict[str, Any] = {"schema": schema}
        _, rows = self.fetch(
            "SELECT o.type_desc, COUNT(*) FROM sys.objects o "  # nosec B608
            "JOIN sys.schemas s ON o.schema_id = s.schema_id "
            f"WHERE s.name = {_lit(schema)} "
            "AND o.type IN ('U','V','P','FN','IF','TF','TR') "
            "GROUP BY o.type_desc ORDER BY o.type_desc")
        result["object_counts"] = {r[0]: int(r[1]) for r in rows}
        result["tables"] = self.get_table_list(schema)
        _, rows = self.fetch(
            "SELECT DATA_TYPE, COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS "  # nosec B608
            f"WHERE TABLE_SCHEMA = {_lit(schema)} GROUP BY DATA_TYPE ORDER BY COUNT(*) DESC")
        result["datatypes"] = {r[0]: int(r[1]) for r in rows}
        result["code_units"] = [
            {"type": t, "name": n} for t, n in self.list_callables(schema)]
        result["cross_schema_dependencies"] = self.cross_schema_dependencies(schema)
        # Collation: SQL Server defaults are case-INSENSITIVE (…_CI_…); PostgreSQL compares
        # case-sensitively (LIKE, =, ORDER BY, unique indexes). A silent behaviour change for
        # every string comparison — surfaced as a first-class decision item.
        try:
            coll = self.scalar("SELECT CONVERT(varchar(128), DATABASEPROPERTYEX(DB_NAME(), 'Collation'))")
            _, crows = self.fetch(
                "SELECT c.TABLE_NAME, c.COLUMN_NAME, c.COLLATION_NAME FROM INFORMATION_SCHEMA.COLUMNS c "  # nosec B608
                f"WHERE c.TABLE_SCHEMA = {_lit(schema)} AND c.COLLATION_NAME IS NOT NULL")
        except Exception:  # noqa: BLE001
            coll, crows = None, []
        result["collation"] = coll
        ci_cols = [f"{t}.{c}" for t, c, cn in crows if "_CI_" in str(cn).upper()]
        if ci_cols:
            result["decision_items"] = [{
                "id": f"case_insensitive_collation:{schema}",
                "kind": "case_insensitive_collation",
                "object": schema,
                "collation": coll,
                "columns": len(ci_cols),
                "summary": (f"{len(ci_cols)} string column(s) use a case-insensitive collation ({coll}); "
                            "PostgreSQL compares case-sensitively, so LIKE/=/IN/ORDER BY/unique "
                            "indexes change behaviour. Choose: (a) citext for the columns that are "
                            "searched/compared, (b) ICU nondeterministic collation (no LIKE before "
                            "PostgreSQL 18), or (c) keep case-sensitive and make the application use "
                            "ILIKE / lower() at the call sites."),
                "app_impact": ("every string comparison in app code/ORM queries (EF `.Contains`/"
                               "`.StartsWith`/`==`, JPA LIKE, raw SQL) becomes case-sensitive unless (a)/(b)"),
                "status": "open"}]
        return result

    # ---- FDW push-down descriptor (tds_fdw) -------------------------------
    def fdw_wrapper(self):
        return "tds_fdw"

    def fdw_server_options(self):
        m = self.model
        opts = {"servername": m.host, "port": str(int(m.port or 1433)),
                # 'blackhole' silences remote informational messages that would
                # otherwise surface as PostgreSQL notices during the scan.
                "msg_handler": "blackhole"}
        if m.database:
            opts["database"] = m.database
        return opts

    def fdw_user_mapping_options(self):
        # tds_fdw's user-mapping option is 'username' (NOT 'user', unlike oracle_fdw).
        return {"username": self.model.username, "password": self.model.password}

    def fdw_foreign_table_options(self, schema, table):
        # match_column_names '1' makes tds_fdw map by column name (so it also pushes
        # down the shard WHERE and column list); row_estimate_method avoids a remote
        # COUNT during planning. The foreign table is declared with the SOURCE column
        # names, so name-matching resolves against SQL Server's catalog.
        return {"schema_name": schema, "table_name": table,
                "row_estimate_method": "showplan_all", "match_column_names": "1"}

    def fdw_column_decl(self, target_type):
        # tds_fdw returns SQL Server DATE/DATETIME/TIME values as locale-formatted
        # strings, e.g. 'Sep  6 2026 10:17:19:500AM' (with ms) or 'Jan  1 1985
        # 12:00:00:AM' (midnight/DATE, no ms). PostgreSQL cannot ingest either form
        # directly into date/timestamp. So declare the foreign column as TEXT (tds_fdw
        # hands over the raw string), then normalize on the target side to a form PG
        # parses and CAST to the real target type. The two regexp_replace steps turn
        # ':<ms>(AM|PM)' -> '.<ms> \1' and a bare ':(AM|PM)' -> ' \1', preserving
        # sub-second precision and handling midnight. Non-temporal types map directly.
        t = (target_type or "").lower()
        if t.startswith(("date", "timestamp", "time")):
            tmpl = ("CAST(regexp_replace(regexp_replace({col}, "
                    "':([0-9]+)(AM|PM)$', '.\\1 \\2'), ':(AM|PM)$', ' \\1') AS "
                    + target_type + ")")
            return ("text", tmpl)
        return (target_type, None)
