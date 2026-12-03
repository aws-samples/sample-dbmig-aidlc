# Migration Guide — Oracle → MySQL

> **Engine pair:** `oracle` (source) → `mysql` (target, Aurora MySQL compatible)
> **Engine definition:** [`engines/oracle-to-mysql/`](../engines/oracle-to-mysql/)
> **Playbook:** [`skills/oracle-to-mysql-playbook/`](../skills/oracle-to-mysql-playbook/)
>
> One of several engine-pair guides — see the [guides index](README.md). The orchestration,
> the `dbmig` CLI, and the AI-DLC lifecycle are identical to the other pairs; only the engine
> definition, the playbook references, and the target driver differ.

A step-by-step guide to migrating an **Oracle** schema to **MySQL** (Aurora MySQL compatible)
with **dbmig-aidlc**. The `dbmig` Python package does the deterministic work; **the AI assistant performs
the schema conversion** via the `db-migration-construction` skill (the LLM is your AI assistant).

## 1. Prerequisites

- **Python 3.10+** (`python3 --version`; the PostgreSQL driver floor needs 3.10 — on Amazon Linux 2023 the system `/usr/bin/python3` is 3.9, use `python3.12 -m venv .venv`); network access to the source Oracle and target MySQL/Aurora MySQL.
- Install into a **repo-local virtual environment** (never your global Python; pure-Python drivers — no native clients):
  ```bash
  python3 -m venv .venv && .venv/bin/pip install -e scripts/   # isolated; see README "Getting started"
  ```
- Run commands from the **repository root** via `./dbmig` (it uses `.venv` automatically).
- **Oracle 11.2 sources** (oldest supported): thin mode connects to 12.1+. For 11.2 install
  Oracle Instant Client 19+ (x86-64 only; on Amazon Linux 2023 also `libaio libnsl`) and set
  `driver_mode: thick` and `oracle_client_lib: <dir>` on the `source` connection.

## 2. Configure connections

```bash
cp templates/connections.example.yaml connections.yaml
cp templates/migration-config.example.yaml migration-config.yaml
```

Set the target to MySQL (both files are git-ignored; use `${ENV_VAR}` for secrets):

```yaml
source:
  engine: oracle
  host: ${ORA_HOST}
  port: 1521
  service_name: ${ORA_SERVICE}
  username: ${ORA_USER}
  password: ${ORA_PASSWORD}

target:
  engine: mysql            # mysql | aurora-mysql
  host: ${MYSQL_HOST}
  port: 3306
  database: ${MYSQL_DATABASE}
  username: ${MYSQL_USER}
  password: ${MYSQL_PASSWORD}
  sslmode: require         # require enables TLS; 'disable' turns it off
```

In `migration-config.yaml`, set the schema(s) and (optionally) `run.mode` and `llm.max_retries`.
The engine pair is detected automatically from the connection engines, so conversion uses the
**Oracle→MySQL** datatype map and the **oracle-to-mysql-playbook** references.

## 3. Run the migration

Conversationally: in your AI assistant say *"start a database migration from Oracle to MySQL"* — the
orchestrator runs the phases with approval gates. Or drive the CLI:

```bash
./dbmig test-connection --side both
./dbmig inventory       --schema APP --project myproject

# Construction — the AI assistant converts each object-unit to MySQL DDL, then apply (auto error-retry)
./dbmig convert-schema  --schema APP --project myproject
./dbmig apply-schema    --schema APP --project myproject
./dbmig convert-code    --schema APP --project myproject
./dbmig apply-schema    --schema APP --project myproject --code

# Data + validation (foreign keys + triggers are deferred to --post-data, after the load)
./dbmig migrate-data    --schema APP --workers 8 --project myproject
./dbmig apply-schema    --schema APP --project myproject --post-data
./dbmig compare         --schema APP --project myproject   # row counts + values by key
./dbmig gen-tests       --schema APP --project myproject
./dbmig run-tests       --schema APP --project myproject
```

The conversion hand-off, object-unit grouping, multi-pass apply, **error-retry loop**
(`RETRY_AVAILABLE`/`MAX_RETRIES_EXHAUSTED`), **silent/interactive run modes**, the follow-up
log, and **equivalence testing** (functions/procedures, real data, rolled-back transaction)
all work exactly as in the [Oracle → PostgreSQL guide](oracle-to-postgresql.md) §5–§7 —
re-read those sections for the mechanics. **Foreign keys and triggers are deferred** and
applied by `apply-schema --post-data` after the load; data is loaded in **foreign-key
dependency order** and identity/`AUTO_INCREMENT` values are reset afterward (OPG guide §5.3).
Data is loaded with batched `INSERT` (MySQL has no COPY); for production-scale movement use
AWS DMS (`testing.data_load: dms`).


**Gates, decisions, questionnaire, review site.** Work the same for every pair: each phase
ends with `./dbmig gate status` / `gate approve <phase>` (recorded in `project.yaml`),
ambiguities are `./dbmig decision` items, `./dbmig review --open` builds the read-only
review site, and an optional markdown questionnaire (`./dbmig questionnaire new --pair
oracle-to-mysql`) collects the intake and the Oracle → MySQL conversion policies up front.
See [docs/questionnaire.md](../docs/questionnaire.md) and [docs/gates-and-review.md](../docs/gates-and-review.md).

## 4. MySQL-specific things to expect

The conversion (done by the AI assistant using the MySQL playbook + datatype map) accounts for these; the
validation phase tests for them:

- **A MySQL schema is a database.** The Oracle schema (lower-cased) maps to a MySQL database;
  `apply-schema` issues `CREATE DATABASE IF NOT EXISTS`. Tables are referenced
  `` `db`.`table` ``.
- **Identifiers** use backticks; **InnoDB** is the storage engine; charset **utf8mb4**.
- **No packages** — each public subprogram becomes its own stored routine, named
  `<package>_<subprogram>`. `convert-code` flags cases where that underscore-join collides
  (two routines mapping to one name) — see the OPG guide and `engines/*/checks/package-naming.md`.
- **No `MERGE`** — converted to `INSERT ... ON DUPLICATE KEY UPDATE`.
- **No sequences pre-8.0** — Oracle sequences map to `AUTO_INCREMENT` (one per table); shared
  or multi-sequence logic needs redesign (flagged for follow-up).
- **Dates**: Oracle `DATE` → `datetime`; date arithmetic uses `DATE_ADD(... INTERVAL ...)`.
- **`TIMESTAMP WITH TIME ZONE`** has no native MySQL type — verify tz handling.
- **Empty string `''`** is not NULL in MySQL (it is in Oracle).
- **`ROWID`/`BFILE`/`UROWID`** unsupported — redesign dependent logic.
- **DDL auto-commits** in MySQL; a procedure that issues `COMMIT` can't be rolled back during
  testing — test those only against a disposable target.

## 5. Reference

- Datatype mapping: [`engines/oracle-to-mysql/datatype-map.yaml`](../engines/oracle-to-mysql/datatype-map.yaml)
- Equivalence-testing spec: [`engines/oracle-to-mysql/checks/equivalence-spec.md`](../engines/oracle-to-mysql/checks/equivalence-spec.md)
- Conversion knowledge base: [`skills/oracle-to-mysql-playbook/`](../skills/oracle-to-mysql-playbook/)
- Command reference, run modes, follow-up, workspace artifacts, troubleshooting, safety:
  see the [Oracle → PostgreSQL guide](oracle-to-postgresql.md) §9–§12 (identical for MySQL,
  with `database`/`3306`/`mysql` engine values).

> Reference only — the playbook references are distilled from the AWS *Oracle to Aurora MySQL
> Migration Playbook*. Test everything in a non-production environment first.

## Optional: convert the application too

After this migration, application code still speaks the source dialect. The opt-in
**app-modernization** module converts it — driven by this migration's own artifacts
(conversion log, validation carry-forwards) and the pair's `engines/oracle-to-mysql/app/` rules,
with a gated change plan before any edit and mirrored backups (never `.bak` files).
Start it explicitly: *"convert my application to work with the migrated database"*.
