"""MySQL / Aurora MySQL target helpers: apply DDL, bulk insert, counts.

Mirrors the function interface of ``engines/postgresql.py`` so the commands can
dispatch to either target engine. Uses an open ``pymysql`` connection.

Note: in MySQL a *schema* is a *database*. The Oracle source schema name (folded
to lower case) maps to a MySQL database; objects are referenced fully-qualified
with backtick-quoted identifiers (database.table).
"""
from __future__ import annotations

import contextlib

from typing import Any, Iterable, List, Optional, Sequence, Tuple

from ._common import adapt_value


# ---- safe SQL construction ------------------------------------------------
# Identifiers (database/table/column) cannot be passed as bound query
# parameters, so they are backtick-quoted here before interpolation. These
# builders centralize that quoting and return a finished SQL string; callers
# pass the returned string to the driver, and all *data values* are passed as
# bound parameters (never formatted). See SECURITY.md ("SQL construction").

def _quote_ident(name: str) -> str:
    """Backtick-quote a MySQL identifier, doubling any embedded backticks."""
    return "`" + str(name).replace("`", "``") + "`"


def _qualified(schema: str, table: str) -> str:
    return f"{_quote_ident(schema)}.{_quote_ident(table)}"


def build_create_database_sql(schema: str) -> str:
    return f"CREATE DATABASE IF NOT EXISTS {_quote_ident(schema)}"  # nosec B608


def build_row_count_sql(schema: str, table: str) -> str:
    return f"SELECT COUNT(*) FROM {_qualified(schema, table)}"  # nosec B608


def build_truncate_sql(schema: str, table: str) -> str:
    return f"TRUNCATE TABLE {_qualified(schema, table)}"  # nosec B608


def build_insert_sql(schema: str, table: str, columns: Sequence[str]) -> str:
    """Build a parameterized INSERT: identifiers quoted, values are %s binds."""
    col_list = ", ".join(_quote_ident(c) for c in columns)
    placeholders = ", ".join(["%s"] * len(list(columns)))
    return f"INSERT INTO {_qualified(schema, table)} ({col_list}) VALUES ({placeholders})"  # nosec B608


def build_max_plus_one_sql(schema: str, table: str, col: str) -> str:
    return f"SELECT COALESCE(MAX({_quote_ident(col)}), 0) + 1 FROM {_qualified(schema, table)}"  # nosec B608


def build_set_auto_increment_sql(schema: str, table: str, nxt: int) -> str:
    return f"ALTER TABLE {_qualified(schema, table)} AUTO_INCREMENT = {int(nxt)}"  # nosec B608


def server_version(conn) -> str:
    with conn.cursor() as cur:
        cur.execute("SELECT VERSION()")
        return cur.fetchone()[0]


def ensure_schema(conn, schema: str) -> None:
    """A MySQL 'schema' is a database — create it if missing."""
    with conn.cursor() as cur:
        cur.execute(build_create_database_sql(schema))
    conn.commit()


def apply_sql(conn, sql: str) -> Tuple[bool, Optional[str]]:
    """Apply a SQL script in its own transaction (DDL auto-commits in MySQL).

    A unit may contain several statements (the connection enables MULTI_STATEMENTS),
    so drain any extra result sets before returning to avoid 'commands out of sync'
    on the next operation.
    """
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
            while cur.nextset():
                pass
        conn.commit()
        return True, None
    except Exception as exc:  # noqa: BLE001
        with contextlib.suppress(Exception):   # connection may be broken already
            conn.rollback()
        return False, str(exc).strip()


def row_count(conn, schema: str, table: str) -> int:
    with conn.cursor() as cur:
        cur.execute(build_row_count_sql(schema, table))
        return int(cur.fetchone()[0])


def primary_key_columns(conn, schema: str, table: str) -> List[str]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT k.column_name
            FROM information_schema.table_constraints t
            JOIN information_schema.key_column_usage k
              ON t.constraint_name = k.constraint_name
             AND t.table_schema = k.table_schema
             AND t.table_name = k.table_name
            WHERE t.constraint_type = 'PRIMARY KEY'
              AND t.table_schema = %s AND t.table_name = %s
            ORDER BY k.ordinal_position
            """,
            (schema, table),
        )
        return [r[0] for r in cur.fetchall()]


def truncate(conn, schema: str, table: str) -> None:
    with conn.cursor() as cur:
        cur.execute(build_truncate_sql(schema, table))
    conn.commit()


def copy_rows(conn, schema: str, table: str, columns: Sequence[str],
              rows: Iterable[Sequence[Any]]) -> int:
    """Bulk-load rows via batched executemany INSERT (MySQL has no COPY).

    Streams from the ``rows`` iterable in batches via ``itertools.islice`` so a
    large source chunk is never fully materialized. Returns rows written.
    """
    import itertools

    cols = list(columns)
    if not cols:
        return 0
    sql = build_insert_sql(schema, table, cols)
    written = 0
    batch = 1000
    it = iter(rows)
    with conn.cursor() as cur:
        while True:
            chunk = [tuple(adapt_value(v) for v in r)
                     for r in itertools.islice(it, batch)]
            if not chunk:
                break
            cur.executemany(sql, chunk)
            written += len(chunk)
    conn.commit()
    return written


# ---- adapter -------------------------------------------------------------

from .. import connections as _connections  # noqa: E402
from .base import TargetEngine, build_value_select, rule_term  # noqa: E402


class MySQLEngine(TargetEngine):
    """MySQL / Aurora MySQL target adapter (pymysql)."""

    def connect(self):
        return _connections.db_connect(self.model)

    def ping_sql(self) -> str:
        return "SELECT 1"

    def server_version(self) -> str:
        return server_version(self.connection)

    def server_time_zone(self):
        # A dbmig session starts in the server's time_zone (dbmig never sets it), so
        # NOW() - UTC_TIMESTAMP() is the offset the application gets by default.
        cols, rows = self.fetch(
            "SELECT @@GLOBAL.time_zone, @@system_time_zone, "
            "TIMESTAMPDIFF(MINUTE, UTC_TIMESTAMP(), NOW())")
        glob, system, off = rows[0] if rows else (None, None, None)
        name = system if str(glob or "").upper() == "SYSTEM" else glob
        return {"name": str(name) if name else None,
                "offset_minutes": int(off) if off is not None else None,
                "hint": f"time_zone parameter = {glob}" + (f" (system zone {system})"
                                                           if str(glob).upper() == "SYSTEM" else "")}

    def set_session_time_zone(self, zone):
        self.execute("SET time_zone = %(z)s", {"z": zone})
        return True

    def preflight_warnings(self):
        out = []
        glob = str(self.scalar("SELECT @@GLOBAL.sql_mode") or "")
        if "STRICT_TRANS_TABLES" not in glob and "STRICT_ALL_TABLES" not in glob:
            sess = _connections.mysql_session_sql_mode(self.model)
            out.append(
                f"server GLOBAL sql_mode is '{glob}' (not strict): the APPLICATION will "
                "silently truncate long values, store invalid dates as 0000-00-00 and turn "
                "NULLs in multi-row inserts into 0/''. dbmig itself uses "
                + (f"sql_mode='{sess}' per session" if sess else "the server sql_mode "
                   "(sql_mode: server)")
                + ". Set sql_mode in the cluster parameter group before cutover "
                "(see target-baseline-aurora-mysql.md).")
        return out

    def ensure_schema(self, schema):
        ensure_schema(self.connection, schema)

    def _apply_sql(self, sql):
        return apply_sql(self.connection, sql)

    def bulk_insert(self, schema, table, columns, rows):
        return copy_rows(self.connection, schema, table, columns, rows)

    def table_exists(self, schema, table):
        with self.connection.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM information_schema.tables "
                "WHERE table_schema = %s AND table_name = %s", (schema, table))
            return cur.fetchone()[0] > 0

    def get_row_count(self, schema, table):
        return row_count(self.connection, schema, table)

    def truncate(self, schema, table):
        truncate(self.connection, schema, table)

    def primary_key_columns(self, schema, table):
        return primary_key_columns(self.connection, schema, table)

    def value_select(self, schema, table, cols, keys, spec=None, limit=None, exprs=None):
        exprs = exprs or {}
        terms, rules = [], []
        for c in cols:
            if c in exprs:
                rules.append(len(terms))
                terms.append(rule_term(exprs[c], _quote_ident(c)))
            else:
                terms.append(_quote_ident(c))
        return build_value_select(_qualified(schema, table), terms,
                                  [_quote_ident(k) for k in keys], spec, limit,
                                  style="format", limit_style="limit", rule_terms=rules)

    def set_read_only(self):
        """Make this session read-only (the value check runs user rule SQL)."""
        self.execute("SET SESSION TRANSACTION READ ONLY")
        self.commit()

    def fetch_iter(self, sql, params=None, arraysize=5000):
        """Stream rows through an unbuffered ``SSCursor``. pymysql's default cursor
        buffers the whole result set in memory at ``execute``; ``SSCursor`` reads
        rows from the socket as they are fetched. The connection must not run
        another statement until the stream is finished (``compare`` reads one
        stream per connection at a time)."""
        import pymysql.cursors

        cur = self.connection.cursor(pymysql.cursors.SSCursor)
        try:
            cur.execute(sql, params) if params else cur.execute(sql)
            while True:
                rows = cur.fetchmany(arraysize)
                if not rows:
                    break
                yield from rows
        finally:
            cur.close()

    def reset_identity(self, schema, table):
        # Set AUTO_INCREMENT to MAX(col)+1 after a data load.
        for ic in self.identity_columns(schema):
            if ic["table"] == table:
                self.sync_identity(schema, table, ic["column"], None)

    def identity_columns(self, schema):
        # MySQL has no sequences: at most one AUTO_INCREMENT column per table.
        _, rows = self.fetch(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = %s AND extra LIKE '%%auto_increment%%' "
            "ORDER BY table_name", (schema,))
        return [{"table": r[0], "column": r[1], "sequence": None} for r in rows]

    def identity_state(self, schema, table, column, sequence):
        with self.connection.cursor() as cur:
            cur.execute(f"SELECT MAX({_quote_ident(column)}) "  # nosec B608
                        f"FROM {_qualified(schema, table)}")
            mx = cur.fetchone()[0]
            # MySQL 8 caches information_schema table stats; force a fresh read.
            with contextlib.suppress(Exception):   # MySQL 5.7 has no such variable
                cur.execute("SET SESSION information_schema_stats_expiry = 0")
            cur.execute(
                "SELECT auto_increment FROM information_schema.tables "
                "WHERE table_schema = %s AND table_name = %s", (schema, table))
            row = cur.fetchone()
        nxt = row[0] if row else None
        return {"max_id": None if mx is None else int(mx),
                "next_value": None if nxt is None else int(nxt)}

    def sync_identity(self, schema, table, column, sequence):
        conn = self.connection
        with conn.cursor() as cur:
            cur.execute(build_max_plus_one_sql(schema, table, column))
            nxt = cur.fetchone()[0]
            cur.execute(build_set_auto_increment_sql(schema, table, nxt))
        conn.commit()

    # ---- live target introspection (for diff-target / capture) --------------
    # A MySQL "schema" is a database; ``schema`` below is the database name.

    def live_schema_catalog(self, schema: str) -> dict:
        """Names present in the database, by kind (lower-cased). Mirrors the
        PostgreSQL adapter. MySQL has no sequences (empty set)."""
        q = {
            "tables": ("SELECT table_name FROM information_schema.tables "
                       "WHERE table_schema=%s AND table_type='BASE TABLE'"),
            "views": ("SELECT table_name FROM information_schema.views "
                      "WHERE table_schema=%s"),
            "indexes": ("SELECT DISTINCT index_name FROM information_schema.statistics "
                        "WHERE table_schema=%s AND index_name<>'PRIMARY'"),
            "constraints": ("SELECT constraint_name FROM information_schema.table_constraints "
                            "WHERE constraint_schema=%s"),
            "triggers": ("SELECT trigger_name FROM information_schema.triggers "
                         "WHERE trigger_schema=%s"),
            "routines": ("SELECT routine_name FROM information_schema.routines "
                         "WHERE routine_schema=%s"),
        }
        out: dict = {"sequences": set()}
        for kind, sql in q.items():
            _, rows = self.fetch(sql, (schema,))
            out[kind] = {str(r[0]).lower() for r in rows}
        return out

    def routine_definitions(self, schema: str) -> dict:
        _, rows = self.fetch(
            "SELECT routine_name, routine_definition FROM information_schema.routines "
            "WHERE routine_schema=%s", (schema,))
        return {str(n).lower(): (d or "") for n, d in rows}

    def view_definitions(self, schema: str) -> dict:
        _, rows = self.fetch(
            "SELECT table_name, view_definition FROM information_schema.views "
            "WHERE table_schema=%s", (schema,))
        return {str(n).lower(): (d or "") for n, d in rows}

    def capture_secondary_objects(self, schema: str) -> dict:
        """Capture load-hostile secondary objects to drop before a bulk load and
        recreate after: foreign keys, NON-UNIQUE secondary indexes, and triggers.
        Primary keys and UNIQUE indexes are kept. DDL is rebuilt from
        information_schema (MySQL has no pg_get_*def functions)."""
        def qi(name: str) -> str:
            return _quote_ident(name)

        def cols(concat: str) -> str:
            return ", ".join(qi(c) for c in concat.split(",")) if concat else ""

        sch = qi(schema)

        # Foreign keys ------------------------------------------------------
        _, fk_rows = self.fetch(
            "SELECT rc.constraint_name, kcu.table_name, "
            " GROUP_CONCAT(kcu.column_name ORDER BY kcu.ordinal_position), "
            " kcu.referenced_table_name, "
            " GROUP_CONCAT(kcu.referenced_column_name ORDER BY kcu.ordinal_position), "
            " rc.update_rule, rc.delete_rule "
            "FROM information_schema.referential_constraints rc "
            "JOIN information_schema.key_column_usage kcu "
            "  ON kcu.constraint_schema=rc.constraint_schema "
            " AND kcu.constraint_name=rc.constraint_name "
            "WHERE rc.constraint_schema=%s "
            "GROUP BY rc.constraint_name, kcu.table_name, kcu.referenced_table_name, "
            " rc.update_rule, rc.delete_rule "
            "ORDER BY kcu.table_name, rc.constraint_name", (schema,))
        fks = []
        for name, tbl, lcols, rtbl, rcols, upd, dele in fk_rows:
            actions = ""
            if dele and dele.upper() not in ("NO ACTION", "RESTRICT"):
                actions += f" ON DELETE {dele}"
            if upd and upd.upper() not in ("NO ACTION", "RESTRICT"):
                actions += f" ON UPDATE {upd}"
            fks.append({
                "name": name, "table": tbl,
                "create_sql": (f"ALTER TABLE {sch}.{qi(tbl)} ADD CONSTRAINT {qi(name)} "
                               f"FOREIGN KEY ({cols(lcols)}) REFERENCES "
                               f"{sch}.{qi(rtbl)} ({cols(rcols)}){actions};"),
                "drop_sql": f"ALTER TABLE {sch}.{qi(tbl)} DROP FOREIGN KEY {qi(name)};",
            })

        # Non-unique secondary indexes (non_unique=1; PK/unique kept). Indexes that
        # back a foreign key (MySQL auto-creates one, named after the FK) are excluded
        # — they are managed by the FK's own drop/recreate, not separately.
        fk_names = {f["name"] for f in fks}
        _, idx_rows = self.fetch(
            "SELECT table_name, index_name, "
            " GROUP_CONCAT(column_name ORDER BY seq_in_index) "
            "FROM information_schema.statistics "
            "WHERE table_schema=%s AND non_unique=1 "
            "GROUP BY table_name, index_name "
            "ORDER BY table_name, index_name", (schema,))
        indexes = [{
            "name": name, "table": tbl,
            "create_sql": f"CREATE INDEX {qi(name)} ON {sch}.{qi(tbl)} ({cols(cc)});",
            "drop_sql": f"DROP INDEX {qi(name)} ON {sch}.{qi(tbl)};",
        } for tbl, name, cc in idx_rows if name not in fk_names]

        # Triggers ----------------------------------------------------------
        _, trg_rows = self.fetch(
            "SELECT trigger_name, event_object_table, action_timing, "
            " event_manipulation, action_statement "
            "FROM information_schema.triggers WHERE trigger_schema=%s "
            "ORDER BY event_object_table, trigger_name", (schema,))
        triggers = []
        for name, tbl, timing, event, body in trg_rows:
            body = (body or "").rstrip().rstrip(";")
            triggers.append({
                "name": name, "table": tbl,
                "create_sql": (f"CREATE TRIGGER {sch}.{qi(name)} {timing} {event} "
                               f"ON {sch}.{qi(tbl)} FOR EACH ROW {body};"),
                "drop_sql": f"DROP TRIGGER IF EXISTS {sch}.{qi(name)};",
            })

        return {"foreign_keys": fks, "indexes": indexes, "triggers": triggers}
