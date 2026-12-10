---
name: db-migration-validation
description: Validation & Testing phase of an AI-DLC database migration. Use after Construction is approved, or when the user asks to validate, test, reconcile, or verify a database migration — to prove the converted target behaves the same as the source. Loads test data (one-time load via dbmig for dev/test, or consumes data already loaded via AWS DMS), reconciles row counts and row values, and runs LLM-generated equivalence tests for functions/procedures/packages — same input → same return value (functions) and same net effect (procedures) — executed inside a rolled-back transaction. You (the AI assistant) generate the test specs from sampled real data. Failures are logged for follow-up (silent mode) or prompted (interactive mode). Writes artifacts to migrations/<project>/03-validation/.
---

# Validation & Testing — Equivalence

This is the **Validation** phase. Prove that *same input → same value* (functions/queries)
and *same input → same net effect* (procedures/DML) between source and target. The
methodology is in `engines/<pair>/checks/equivalence-spec.md` (substitute the active
engine pair, e.g. `oracle-to-postgresql` or `sqlserver-to-mysql`, derived from the
connection engines).

Conversion-style hand-off: `dbmig` does the deterministic work (sample data, run tests,
compare, report); **you (the AI assistant) generate the test cases** from real data.

## Run mode & follow-up (applies to this whole phase)
Per `migration-config.yaml run.mode` (or `--mode`):
- **silent** (default): any test/reconcile failure is recorded to
  `migrations/<project>/follow-up.yaml` (+ `follow-up.md`) and the run **continues** — never
  blocks. Summarize open follow-up items at the end for later human resolution.
- **interactive**: also prompt for input/correction; failures surface via a non-zero exit.

## Step 1 — Get data into the target
Per `migration-config.yaml testing.data_load`:
- **`framework`** (dev/test): `./dbmig migrate-data --schema <S> --workers 8 --project <P>`
  - **Method** (`testing.data_method`, or `--method`): `toolkit` (default) pulls rows through
    this host and `COPY`s into the target; **`fdw`** makes the target PostgreSQL read directly
    from the source via a foreign data wrapper (`oracle_fdw`/`tds_fdw`) so data moves
    source→target **server-side** — use it when the toolkit host is on-prem across a slow VPN
    while source and target are both in the cloud (PostgreSQL target only). FDW objects are
    dropped after the load by default (the user mapping stores the source credentials); pass
    `--fdw-keep` to retain them and `--fdw-cleanup` to remove them later:
    `./dbmig migrate-data --schema <S> --method fdw --shards 16 --workers 16 --project <P>`
- **`dms`** (prod/large): the user runs AWS DMS externally; confirm the target is populated.

## Step 2 — Apply deferred foreign keys + triggers
```bash
./dbmig apply-schema --schema <S> --project <P> --post-data
```
Construction deferred `FOREIGN KEY` constraints and triggers; apply them **now that the data
is loaded** (enforced FKs would otherwise dictate load order, and row triggers would rewrite
loaded data). Writes `02-construction/apply_report_postdata.yaml`; the same automated
error-retry loop applies. This is a **gated** target write — confirm before running.

## Step 3 — Reconcile data (row counts and values)
```bash
./dbmig compare --schema <S> --project <P>
```
Compares row counts and the value of every column, keyed by the primary key (or a NOT NULL
unique key), per `testing.equivalence.column_checksums` (`auto | full | sample | off`, default
`auto`; `--values` overrides it for one run). `auto` checks every row of tables up to
`testing.equivalence.values.auto_full_max_rows` (default 5,000,000) and a sample of
`sample_rows_per_table` rows, spread across the key range, of larger ones; the summary and the
gate list tables matched on a sample only, so say so in the gate summary.

The check works like AWS DMS data validation: tables are split into partitions of
`values.partition_size` rows (default 10,000) compared by `values.workers` processes
(default 5; `--partition-size`, `--workers`). A single numeric key is split into key ranges read
on both sides; text, date and composite keys are cut on the source and looked up on the target
by key, so collation order never matters. Memory stays at about partition size × 2 × workers
rows. Mismatched keys are re-read once before they count; a table stops at
`values.table_failure_max` mismatches (`suspended`).

Values are normalised first (decimal scale, date vs timestamp, LOB content, fixed CHAR
padding, JSON formatting); a source NULL against a target `''` is reported as
`empty_string_vs_null`, not treated as equal. A value difference sets the table to `mismatch`
and logs a `value_mismatch` follow-up, which only a later FULL value check closes. Tables
without a usable key, or whose target lacks a column of the same (lower-cased) name, match on
row counts only: they are reported `values: skipped` with the reason and listed as a
validation gate warning; carry them into the gate summary.

**Comparison rules.** When values differ only in format, or the user accepts a known loss
(e.g. `TIMESTAMP(9)` kept as `timestamp(6)`), the user writes a rule in
`03-validation/value-rules-<S>.yaml` (format in `scripts/dbmig/value_rules.py`): SQL per side
with `${column}` (like DMS `override-validation-function`), or built-in comparators
(`numeric_scale`, `timestamp_precision`, `float_tolerance`, `trim`, `case_insensitive`,
`empty_string_as_null`, `ignore`). `compare` writes suggestions for known patterns to
`value-rules-<S>.proposed.yaml`; **never copy a proposal into the rules file yourself** —
accepting a difference is the user's decision (ask, show the proposal and the affected rows).
Changing the rules file after approval makes the validation gate stale.

Outputs: `reconcile_report-<S>.yaml` (per table), `value-mismatches-<S>.yaml` (the mismatched
rows; `--redact` keeps key, column and kind only), `value-checks/<S>/<TABLE>.sql` (the SQL each
check runs, for the user to read).

**Second path — AWS DMS validation-only task** (offer it when `testing.data_load: dms`, or when
the user wants DMS to check, e.g. from inside the VPC or with CDC re-validation later):
```bash
./dbmig compare --schema <S> --project <P> --values off          # row counts first
./dbmig dms-validation prepare --schema <S> --project <P>        # writes the task files
#   the USER runs the aws dms commands in 03-validation/dms-validation/<S>/README.md
./dbmig dms-validation import --schema <S> --project <P> --stats <table-statistics.json> --task-id <id>
```
`prepare` writes `task-settings.json` (validation-only, same partition / thread / limit / LOB
settings as `compare`), `table-mappings.json` (schema rename, lower-case tables and columns,
SQL rules from `value-rules-<S>.yaml` as `override-validation-function`) and a README with the
prerequisites and commands. The toolkit makes no AWS calls; the DMS task **writes the
`awsdms_control` schema to the target**, so treat starting it as a gated target write and get
the user's go-ahead. `import` puts the result into the same `values` block
(`strategy: dms`). DMS cannot check LONG / LONG RAW columns, RAW/BLOB keys or tables without a
key (`prepare` lists them; `import` reports them `skipped`, use `compare` for them), and it
compares JSON as text (jsonb key order shows as a difference).
Writes `03-validation/reconcile_report-<S>.yaml`. Mismatches are logged to the follow-up file
(silent) or surfaced (interactive). Do not write your own row comparison script; extend
`compare` if something is missing.

## Step 4 — Generate equivalence tests from REAL data (you do this)
```bash
./dbmig gen-tests --schema <S> --project <P>
```
`gen-tests` extracts callables (functions, procedures, packages), **samples real rows** only
from the tables each object reads, and writes batched prompt bundles to
`03-validation/test_prompts/` plus `test-manifest.yaml`. **Run it after the code objects are
converted** — each bundle then includes the *converted target code*, so your `target_sql` /
`call_target` use the real flattened names and signatures instead of guesses. The spec
format, its Rules, the test-relevant engine checks and the target-version **behavior
differences** (from the pair's target baseline, verified on the target version: e.g. MySQL
collation and trailing-space rules, `'a' + 'b' = 0`, `ON DELETE SET DEFAULT` acting as
`RESTRICT`) are in the shared `03-validation/_context-tests.md` — read it once per session,
and add a case for each listed difference the object can hit. Then, for each `pending` unit,
**you generate a test spec**:
- Read the prompt bundle (source + converted target code + sampled real data; the bundle
  header lists one spec file per object in the batch, plus CAUTION / LOW_COVERAGE notes).
- Write a `.test.yaml` to the unit's `spec_file` (`03-validation/tests/<S>/<obj>.test.yaml`)
  using **only real values from the sample** so tests hit rows that exist.
- For **functions**: cases with `source_sql`/`target_sql` whose return value is compared.
- For **procedures**: choose probe queries that capture the procedure's effect; the runner
  snapshots each probe **before and after** the call on both engines and compares the
  **delta** (net effect). This is where you decide *how to verify* the net result.
- **Schema-qualify source probe tables** (`<SCHEMA>.<table>`). The source login is often not
  the schema owner (e.g. Oracle `admin` vs `DEMO`), and unqualified names then fail with
  `ORA-00942`. `run-tests` also runs `ALTER SESSION SET CURRENT_SCHEMA` on Oracle, but
  qualification is the portable guard (SQL Server has no per-session equivalent).
- **Set-returning functions** (Oracle PIPELINED/table functions, SQL Server TVFs →
  `RETURNS TABLE`/`SETOF`): always include an **execution** case that selects *from* the
  function (row count + an aggregate over a returned column). A `RETURNS TABLE` column type
  that differs from the query's real type (`numeric` vs `bigint`) compiles cleanly and fails
  only when executed — this is how such bugs are caught.
- **Data coverage**: each manifest unit carries `data_coverage: {level, tables}` computed from
  the source row counts of the tables the object reads. `LOW_COVERAGE` = every referenced
  table is empty, so the cases can only hit the "no rows / default" path — write them, state
  it in `notes:`, and do not present a pass as proof of the populated-data path. `PARTIAL` =
  some referenced tables are empty.
- Set the unit's `status` to `generated` in `test-manifest.yaml`.

## Step 5 — Run the tests (txn + rollback)
```bash
./dbmig run-tests --schema <S> --project <P>
```
Each case runs on **both engines inside a transaction that is rolled back** afterward — real
data, real writes, but non-destructive. Functions compare the return value; procedures
compare before/after deltas per probe (tolerance/normalization from
`testing.equivalence`). Results go to `03-validation/equivalence-report-<S>.yaml` (+ `.md`).
Failures are logged to the follow-up file (silent) or prompted (interactive).

With `time_zone.client` set, both sessions run in that zone (the application's), so a
converted `statement_timestamp()::timestamp`/`NOW()` that disagrees with the source's `SYSDATE`/`GETDATE()`
shows up as a failure. Without it the target session uses the server default; say so in the
report when the `time_zone_alignment` decision is open or the client zone is unknown.

**Re-runs keep the ledger honest automatically:** a case that failed earlier and passes now
has its `follow-up.yaml` item set to `resolved` (with timestamp); a case that fails again
updates its existing open item (`occurrences`) instead of adding a duplicate. `compare` does
the same for tables that now match. Do not hand-edit resolved items.

The report lists `LOW_COVERAGE` objects separately; carry them into the gate summary and into
the application carry-forward (the app's code paths over those tables are untested too).

> Caveat: if a procedure issues its own `COMMIT`, rollback cannot undo it — flag such
> procedures and test them only against a disposable target.

## Step 6 — Triage
- **silent**: present the open follow-up items (conversion failures from Construction +
  test/reconcile failures here) as the to-do list; the run did not block.
- For each failure, link to the converted object and the relevant playbook reference; the
  fix loops back to `db-migration-construction` (re-convert), then re-run the affected tests.

## Gate
Summarize pass/fail counts, `LOW_COVERAGE` objects, and open follow-up items, plus
`./dbmig gate status --project <P>` (blockers and the item kinds that need acknowledgement:
open follow-ups, failed test cases, row-count mismatches, value mismatches (`value_mismatch`), failed DMS SC VERIFY items). Point
reviewers to the test browser (`./dbmig review --project <P> --open`, *Tests* page). **Stop at
the gate: "Approve the equivalence test results?"** Proceeding with open follow-up items is
allowed (silent mode) but must be explicitly acknowledged: record the approval with
`./dbmig gate approve validation --project <P> --approved-by "<name>" --via chat --ack <kind>
...`, passing only the kinds the user accepted. On approval, hand off to
`db-migration-operations`.

## Safety
- Test data loads and procedure tests write to the target — gated actions. Prefer a
  dedicated test schema/database; never run net-effect procedure tests against a populated
  production target.
