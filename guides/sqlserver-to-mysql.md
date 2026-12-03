# Migration Guide — SQL Server → MySQL

> **Engine pair:** `sqlserver` (source) → `mysql` (target, Aurora MySQL compatible)
> **Engine definition:** [`engines/sqlserver-to-mysql/`](../engines/sqlserver-to-mysql/)
> **Playbook:** [`skills/sqlserver-to-mysql-playbook/`](../skills/sqlserver-to-mysql-playbook/)
>
> One of several engine-pair guides — see the [guides index](README.md). This pair reuses the
> existing **SQL Server source adapter** and **MySQL target adapter** — it required **no new
> Python code**, only an engine definition, a playbook, and this guide. That is the engine
> adapter pattern paying off.

A step-by-step guide to migrating a **Microsoft SQL Server** database to **MySQL** (Aurora
MySQL compatible) with **dbmig-aidlc**. The `dbmig` Python package does the deterministic
work; **the AI assistant performs the schema/T-SQL conversion** via the `db-migration-construction`
skill (the LLM is your AI assistant).

## 1. Prerequisites

- **Python 3.10+** (`python3 --version`; the PostgreSQL driver floor needs 3.10 — on Amazon Linux 2023 the system `/usr/bin/python3` is 3.9, use `python3.12 -m venv .venv`); network access to the source SQL Server and target MySQL.
- Install into a **repo-local virtual environment** (never your global Python; pure-Python drivers — no native clients):
  ```bash
  python3 -m venv .venv && .venv/bin/pip install -e scripts/   # isolated; see README "Getting started"
  ```
- Run commands from the **repository root** via `./dbmig` (it uses `.venv` automatically).
- **Source versions:** SQL Server 2008 and later. The version is detected at connect time;
  on 2008–2016 catalog reads avoid `STRING_AGG` (2017+) and the test-generation prompt lists
  the T-SQL the source does not support. Set `source.version` (e.g. `"2008"`) only to override.

## 2. Configure connections

```bash
cp templates/connections.example.yaml connections.yaml
cp templates/migration-config.example.yaml migration-config.yaml
```

Set source = SQL Server, target = MySQL (git-ignored files; use `${ENV_VAR}` for secrets):

```yaml
source:
  engine: sqlserver        # sqlserver | mssql | sql-server
  host: ${MSSQL_HOST}
  port: 1433
  database: ${MSSQL_DATABASE}
  username: ${MSSQL_USER}
  password: ${MSSQL_PASSWORD}

target:
  engine: mysql            # mysql | aurora-mysql
  host: ${MYSQL_HOST}
  port: 3306
  database: ${MYSQL_DATABASE}
  username: ${MYSQL_USER}
  password: ${MYSQL_PASSWORD}
  sslmode: require
```

The engine pair is detected automatically, so conversion uses the **SQL Server → MySQL**
datatype map and the **sqlserver-to-mysql-playbook** references. The SQL Server schema is
typically `dbo` — pass it as `--schema dbo`.

## 3. Run the migration

Conversationally: in your AI assistant say *"start a database migration from SQL Server to MySQL"* — the
orchestrator runs the phases with approval gates. Or drive the CLI:

```bash
./dbmig test-connection --side both
./dbmig inventory       --schema dbo --project myproject
./dbmig convert-schema  --schema dbo --project myproject
./dbmig apply-schema    --schema dbo --project myproject
./dbmig convert-code    --schema dbo --project myproject
./dbmig apply-schema    --schema dbo --project myproject --code
./dbmig migrate-data    --schema dbo --workers 8 --project myproject
./dbmig apply-schema    --schema dbo --project myproject --post-data
./dbmig compare         --schema dbo --project myproject   # row counts + values by key
./dbmig gen-tests       --schema dbo --project myproject
./dbmig run-tests       --schema dbo --project myproject
```

The conversion hand-off, object-unit grouping, multi-pass apply, **error-retry loop**,
**silent/interactive run modes**, the follow-up log, and **equivalence testing** all work
exactly as in the [Oracle → PostgreSQL guide](oracle-to-postgresql.md) §5–§7. **Foreign keys
and triggers are deferred** and applied by `apply-schema --post-data` after the load; data is
loaded in **foreign-key dependency order** and `AUTO_INCREMENT` values are reset afterward
(OPG guide §5.3). Data is loaded via batched INSERT (MySQL has no COPY); for production-scale
movement use AWS DMS (`testing.data_load: dms`).

The SQL Server source DDL is reconstructed from the system catalogs by the `SQLServerEngine`
adapter (see the [SQL Server → PostgreSQL guide](sqlserver-to-postgresql.md) §3 for details).


**Gates, decisions, questionnaire, review site.** Work the same for every pair: each phase
ends with `./dbmig gate status` / `gate approve <phase>` (recorded in `project.yaml`),
ambiguities are `./dbmig decision` items, `./dbmig review --open` builds the read-only
review site, and an optional markdown questionnaire (`./dbmig questionnaire new --pair
sqlserver-to-mysql`) collects the intake and the SQL Server → MySQL conversion policies up front.
See [docs/questionnaire.md](../docs/questionnaire.md) and [docs/gates-and-review.md](../docs/gates-and-review.md).

## 4. SQL Server → MySQL specifics to expect

The conversion (the AI assistant, using the SQL Server→MySQL playbook + datatype map) accounts for these;
the validation phase tests for them:

- **Schema = `dbo`** → a MySQL **database**; identifiers use backticks; InnoDB; utf8mb4.
- **Case sensitivity**: SQL Server usually case-insensitive; MySQL depends on collation +
  `lower_case_table_names` — choose a collation matching the app (e.g. `utf8mb4_0900_ai_ci`).
- **IDENTITY → AUTO_INCREMENT** (one per table); `SCOPE_IDENTITY()` → `LAST_INSERT_ID()`.
- **No MERGE** → `INSERT ... ON DUPLICATE KEY UPDATE`; no sequences pre-8.0.
- **T-SQL → MySQL stored programs**; `TRY/CATCH` → `DECLARE ... HANDLER`.
- **Datatypes**: `money`→`decimal(19,4)`, `datetime`→`datetime(3)`, `bit`→`tinyint(1)`,
  `uniqueidentifier`→`char(36)`/`binary(16)`, `nvarchar(max)`→`longtext`; **`rowversion` is
  binary, not a datetime**.
- **Functions**: `GETDATE()`→`NOW()`, `ISNULL`→`IFNULL`/`COALESCE`, `LEN`→`CHAR_LENGTH`,
  `TOP n`→`LIMIT`, `+` concat → `CONCAT()`, `CHARINDEX`→`LOCATE`.
- **No equivalent / redesign**: CLR, Service Broker, linked servers, full-text search
  (MySQL FULLTEXT differs), columnstore, `hierarchyid`, `sql_variant`.
- MySQL DDL and procedures that `COMMIT` can't be rolled back during testing — test those
  only against a disposable target.

## 5. Reference

- Datatype mapping: [`engines/sqlserver-to-mysql/datatype-map.yaml`](../engines/sqlserver-to-mysql/datatype-map.yaml)
- Equivalence-testing spec: [`engines/sqlserver-to-mysql/checks/equivalence-spec.md`](../engines/sqlserver-to-mysql/checks/equivalence-spec.md)
- Conversion knowledge base: [`skills/sqlserver-to-mysql-playbook/`](../skills/sqlserver-to-mysql-playbook/)
- Command reference, run modes, follow-up, workspace artifacts, troubleshooting, safety:
  see the [Oracle → PostgreSQL guide](oracle-to-postgresql.md) §9–§12 (identical, with
  `sqlserver`/`1433` source and `mysql`/`3306` target engine values and `--schema dbo`).

> Reference only — the playbook references are distilled from the AWS *Microsoft SQL Server
> 2019 to Amazon Aurora MySQL Migration Playbook*. Test everything in a non-production
> environment first.

## Optional: convert the application too

After this migration, application code still speaks the source dialect. The opt-in
**app-modernization** module converts it — driven by this migration's own artifacts
(conversion log, validation carry-forwards) and the pair's `engines/sqlserver-to-mysql/app/` rules,
with a gated change plan before any edit and mirrored backups (never `.bak` files).
Start it explicitly: *"convert my application to work with the migrated database"*.
