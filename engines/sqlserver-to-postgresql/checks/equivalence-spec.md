# Equivalence Testing Spec — SQL Server → PostgreSQL

Same methodology as the framework's other pairs, adapted to SQL Server source.
The validation phase proves the converted target behaves like the source:
*same input → same value (functions) / same net effect (procedures/DML)*.
`dbmig run-tests` executes each case on both engines inside a transaction that is
**rolled back** afterward.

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
different hash functions per engine (`CHECKSUM_AGG` on SQL Server, `md5` on PostgreSQL), so it detects change on
one side between runs and is **not** comparable across engines; the numeric aggregates
(MIN/MAX/AVG/SUM) are comparable within `float_tolerance`.

## 2. Function parity (same input → same return value)
- SQL Server: `SELECT [schema].[fn](@a);`   PostgreSQL: `SELECT schema.fn(:a);`
- Build the input matrix from real data (typical, boundary, NULL, empty-string).
- Compare the scalar return within `float_tolerance`; normalize whitespace.

## 3. Procedure parity (same input → same net effect)
- Snapshot probe queries before/after the call on each engine; compare the delta.
- SQL Server call: `EXEC [schema].[proc] @a;`   PostgreSQL call: `CALL schema.proc(:a);`
- Compare affected-row counts, resulting table state, OUT params, and IDENTITY/sequence
  advancement.

## 4. Known semantic differences to assert explicitly
- **Case sensitivity**: SQL Server is usually case-insensitive (collation-dependent);
  PostgreSQL is case-sensitive. Test string equality/`LIKE`/ORDER BY; consider `citext`
  or `lower()`.
- **Empty string vs NULL**: both treat `''` as not NULL (unlike Oracle), but watch
  `ISNULL`→`COALESCE` and concatenation with NULL.
- **IDENTITY / SCOPE_IDENTITY()**: maps to `GENERATED AS IDENTITY` / `RETURNING` /
  `currval` — verify generated keys.
- **Dates**: `GETDATE()`→`statement_timestamp()::timestamp(3)` (session zone), `DATEADD/DATEDIFF`→interval arithmetic; `datetime`
  rounding (~3.33 ms) vs `timestamp`.
- **rowversion/timestamp** is a binary row-version, NOT a datetime.
- **MERGE**: native in PostgreSQL 15+, else `INSERT ... ON CONFLICT`.
- **TOP n** → `LIMIT`; `+` string concat → `||`; `LEN`→`length`, `CHARINDEX`→`position`.
- **Booleans**: SQL Server `bit` (0/1) vs PostgreSQL `boolean` — verify comparisons.

## 5. Reporting
`run-tests` writes `03-validation/equivalence-report-<SCHEMA>.yaml` (+ `.md`); failures are recorded
to the project follow-up log (silent mode) or prompted (interactive mode), and link back to
the converted object and the relevant `sqlserver-to-postgresql-playbook` reference.

## 6. Transaction caveat
A stored procedure that issues its own `COMMIT`, or T-SQL DDL, cannot be rolled back —
flag such procedures and test them only against a disposable target.
