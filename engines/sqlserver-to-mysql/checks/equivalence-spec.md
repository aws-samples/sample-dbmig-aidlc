# Equivalence Testing Spec — SQL Server → MySQL

Same methodology as the framework's other pairs, adapted to a SQL Server source and a MySQL
(Aurora MySQL) target. The validation phase proves the converted target behaves like the
source: *same input → same value (functions) / same net effect (procedures/DML)*.
`dbmig run-tests` executes each case on both engines inside a transaction that is **rolled
back** afterward.

## 1. Data reconciliation (table level)

`dbmig compare` does this, per `testing.equivalence.column_checksums`
(`auto | full | sample | off`, default `auto`; `--values` overrides):

| Check | Method | Pass condition |
|---|---|---|
| Row count | `COUNT(*)` per table on both sides | exact match |
| Values | every row (or a sample spread over the key range) by primary key or NOT NULL unique key, column by column, in partitions compared in parallel (`dbmig.value_check`) | equal after normalisation (decimal scale, date vs timestamp, CHAR padding, LOB content, JSON, intervals); `''` vs NULL is a difference |
| Comparison rules | per column in `03-validation/value-rules-<S>.yaml`: SQL per side or built-in comparators, for format-only differences or an accepted loss | as the rule says; the rule id is reported |

A second path, `dbmig dms-validation prepare | import`, runs the same check as an AWS DMS
validation-only task (no AWS calls by the toolkit; DMS cannot check every type, the command
lists which).

The templates in `reconcile.sql.tmpl` are manual aids only. The column checksum there uses
different hash functions per engine (`CHECKSUM_AGG` on SQL Server, `MD5` on MySQL), so it detects change on
one side between runs and is **not** comparable across engines; the numeric aggregates
(MIN/MAX/AVG/SUM) are comparable within `float_tolerance`.

Reminder: a MySQL *schema* is a *database*.

## 2. Function parity (same input → same return value)
- SQL Server: `SELECT [schema].[fn](@a);`   MySQL: `SELECT schema.fn(:a);`
- Build the input matrix from real data (typical, boundary, NULL, empty-string).
- Compare the scalar return within `float_tolerance`; normalize whitespace.

## 3. Procedure parity (same input → same net effect)
- Snapshot probe queries before/after the call on each engine; compare the delta.
- SQL Server call: `EXEC [schema].[proc] @a;`   MySQL call: `CALL schema.proc(:a);`
- Compare affected-row counts, resulting table state, OUT params, and AUTO_INCREMENT
  advancement.

## 4. Known semantic differences to assert explicitly
- **Case sensitivity**: SQL Server usually case-insensitive (collation-dependent); MySQL
  depends on collation + `lower_case_table_names`. Choose a MySQL collation matching the app
  (e.g. `utf8mb4_0900_ai_ci`) and verify string comparisons.
- **IDENTITY → AUTO_INCREMENT** (one per table); `SCOPE_IDENTITY()`/`@@IDENTITY` →
  `LAST_INSERT_ID()`.
- **Dates**: `GETDATE()`→`NOW()`, `DATEADD/DATEDIFF`→`DATE_ADD`/`TIMESTAMPDIFF`; `datetime`
  rounding (~3.33 ms) vs `datetime(3)`.
- **rowversion/timestamp** is a binary row-version, NOT a datetime.
- **No MERGE** → `INSERT ... ON DUPLICATE KEY UPDATE`; verify upsert outcomes.
- **bit vs tinyint(1)**; `TOP n`→`LIMIT`; `+` concat→`CONCAT()`; `LEN`→`CHAR_LENGTH`;
  `ISNULL`→`IFNULL`/`COALESCE`; `CHARINDEX`→`LOCATE`.
- **No equivalent / redesign**: CLR, Service Broker, linked servers (use FEDERATED/app),
  full-text search (MySQL FULLTEXT differs), columnstore, `hierarchyid`, `sql_variant`.

## 5. Reporting
`run-tests` writes `03-validation/equivalence-report-<SCHEMA>.yaml` (+ `.md`); failures are recorded
to the project follow-up log (silent mode) or prompted (interactive mode), and link back to
the converted object and the relevant `sqlserver-to-mysql-playbook` reference.

## 6. Transaction caveat
MySQL DDL causes an implicit commit, and a stored procedure that issues `COMMIT` cannot be
rolled back — flag such procedures and test them only against a disposable target.
