# Non-portable SQL Server → PostgreSQL constructs (field-tested checklist)

Patterns that have **no direct PostgreSQL equivalent** and how to convert them, distilled from
real AdventureWorks runs (Person, Sales, HumanResources, dbo). Each item: the SQL Server
construct, the failure if converted naively, and the recommended conversion. The construction
skill should treat these as "Assisted/Manual" and **flag, never silently approximate**.

## 1. Non-IMMUTABLE CHECK constraints
**SQL Server**: `CHECK ([BirthDate] <= dateadd(year,-18,getdate()))`, `CHECK ([HireDate] <= dateadd(day,1,getdate()))`.
**Failure**: PostgreSQL requires CHECK expressions to be IMMUTABLE; `now()`/`current_date` are not →
`ERROR: functions in check constraint must be marked IMMUTABLE`.
**Convert**: keep the static portion in the CHECK (`CHECK (birthdate >= DATE '1930-01-01')`) and
enforce the dynamic rule (age ≥ 18, "not in the future") with a `BEFORE INSERT/UPDATE` trigger or
in the application. Document the moved rule.

## 2. INSTEAD OF triggers on tables
**SQL Server**: `CREATE TRIGGER dEmployee ON HumanResources.Employee INSTEAD OF DELETE AS ... RAISERROR(...)`.
**Failure**: PostgreSQL allows INSTEAD OF triggers only on **views**, not tables.
**Convert**: a `BEFORE DELETE ... FOR EACH ROW` trigger whose function `RAISE EXCEPTION` (to forbid)
or `RETURN NULL` (to silently skip). Reproduces the net effect (e.g. "employees can't be deleted").

## 3. hierarchyid + tree traversal
**SQL Server**: `OrganizationNode hierarchyid`; procs use `.GetAncestor(1)`, `.GetLevel()`, `.ToString()`.
**Failure**: no hierarchyid type; mapping to opaque `bytea`/`varchar` makes traversal impossible.
**Convert**: if traversed, use **ltree** (or a canonical text path `/1/2/`) so ancestor/descendant
→ `@>`/`<@`/`LIKE` and the procs become `WITH RECURSIVE`. If only stored, `bytea`/`varchar` is fine
**but** then any traversal proc is blocked — flag it. (AdventureWorks Employee encodes the manager
chain ONLY in OrganizationNode; with bytea, `uspGetEmployeeManagers`/`uspGetManagerEmployees` cannot
convert — they must be skipped or the column re-encoded as ltree first.)

## 4. Integrated full-text search
**SQL Server**: `CONTAINS`, `FREETEXT`, `CONTAINSTABLE`, `FREETEXTTABLE` (+ LANGUAGE/THESAURUS/INFLECTIONAL).
**Failure**: no equivalent; the proc won't compile.
**Convert**: PostgreSQL native FTS — `to_tsvector(...) @@ websearch_to_tsquery(...)`, rank with
`ts_rank`, back with a GIN index. Inflectional/thesaurus/language options don't map 1:1 — **flag**
that ranking/match semantics differ; don't assert equivalence in tests.

## 5. Result-set stored procedures
**SQL Server**: a procedure whose body is a bare `SELECT` (e.g. `uspGetBillOfMaterials`).
**Convert**: `CREATE FUNCTION ... RETURNS TABLE (...)` (or `SETOF`); callers switch from
`EXEC p @a,@b` to `SELECT * FROM p(a,b)`. `OPTION (MAXRECURSION n)` → a `recursionlevel < n` guard
inside the `WITH RECURSIVE` CTE. Note the call-convention change for the application.

## 6. Error handling (TRY/CATCH + ambient ERROR_*())
**SQL Server**: `BEGIN TRY ... END TRY BEGIN CATCH ... EXEC dbo.uspLogError END CATCH`, where
`uspLogError` reads `ERROR_NUMBER()/ERROR_MESSAGE()/...` from ambient state.
**Failure**: PostgreSQL cannot read the ambient error from a **nested** routine.
**Convert**: `BEGIN ... EXCEPTION WHEN OTHERS THEN ... END`; in the handler use `GET STACKED
DIAGNOSTICS v := MESSAGE_TEXT` and **pass** the fields into the logging proc (so `usplogerror`
takes parameters). `@@IDENTITY`/`SCOPE_IDENTITY()` → `INSERT ... RETURNING`. `PRINT` → `RAISE NOTICE`.

## 7. XML shredding
**SQL Server**: `col.nodes('/a/b')` + `ref.value('(x)[1]','type')`, `CROSS APPLY`.
**Convert**: `xpath('/ns:a/ns:b/text()', col, ARRAY[ARRAY['ns','<uri>']])` with the namespace passed
every call; for multi-node sets use `CROSS JOIN LATERAL unnest(xpath('/ns:a/ns:b', col, ns)) AS t(node)`
then `xpath('ns:child/text()', t.node, ns)`. Dates stored as text: `replace(v,'Z','')::timestamp`.

## 8. datetime precision in equivalence tests
**SQL Server** `datetime` rounds to ~3.33 ms ticks; PostgreSQL `timestamp` is exact (a `-2 ms`
expression yields `...59.997` vs `...59.998`). Test such values at **second/date** granularity, or
map the column to `datetime2`/`timestamp(p)` and validate the rounding explicitly.

## 9. Reserved / awkward identifiers
Columns named `[Schema]`, `[User]`, `[Object]`, or containing spaces (`[Database Version]`) must be
lower-cased and double-quoted (`"schema"`, `"database version"`). Prefer renaming where the app allows.

## 10. Cross-schema scope (run inventory first)
`dbmig inventory` now reports **cross-schema dependencies**. Before converting code, confirm every
referenced schema is in scope — objects referencing a non-migrated schema (e.g. dbo pricing
functions → Production, the contact TVF → Purchasing) will apply (plpgsql defers name resolution)
but are **runtime-blocked** until that schema is migrated. Flag them in the conversion log.

## 11. Spatial (geography/geometry) + moving hierarchyid/geography data
`geography`/`geometry` and `hierarchyid` come back from the driver as **opaque binary**, so a generic
COPY into a target `text` column fails or stores garbage. Convert at **read time** with the source
method: `hierarchyid` → `col.ToString()` (`/1/2/` path), `geography`/`geometry` → `col.STAsText()`
(WKT). `dbmig migrate-data` applies these conversions automatically for those types; if you load such a
table by hand, use the same expressions. Target mapping: `geography` → `text` (WKT) or PostGIS
`geography` (`CREATE EXTENSION postgis`); `hierarchyid` → `text` (or `ltree`). A computed
`OrganizationLevel` (from `OrganizationNode.GetLevel()`) → a plain `smallint` loaded from the source
value (or a generated column).

## 12. Procedures that manage their own transactions are not net-effect testable
A procedure containing `BEGIN TRANSACTION`/`COMMIT`/`ROLLBACK` cannot be validated by `run-tests`
(which wraps each case in a transaction and rolls back): an internal `COMMIT` persists to the **source**,
and an internal `ROLLBACK` unbalances the harness transaction (SQL Server **error 266**, "Transaction
count … mismatching number of BEGIN and COMMIT"). `dbmig gen-tests` flags these (`test_mode: manual`).
Write a **non-destructive** case (target a non-existent key so the mutation matches zero rows on both
engines) or leave `cases: []` and note it. Also: passing a `hierarchyid` argument to `EXEC` needs a
declared variable — `DECLARE @o hierarchyid = hierarchyid::Parse(N'/2/'); EXEC … @node=@o` — an inline
`CAST(...)` is rejected.

## 13. Partitioning: SQL Server never rejects an out-of-range row — PostgreSQL does
SQL Server partitions via a **partition function + partition scheme**
(`CREATE PARTITION FUNCTION pf (int) AS RANGE LEFT FOR VALUES (100,200)` →
`CREATE PARTITION SCHEME ps AS PARTITION pf TO (fg1,fg2,fg3)` → `CREATE TABLE ... ON ps(col)`).
Neither object exists in PostgreSQL: the boundaries become `PARTITION OF ... FOR VALUES FROM/TO`
and the filegroup list is dropped entirely.

- **N boundary values always produce N+1 partitions**, so a SQL Server partitioned table
  *inherently* has a catch-all at both ends and **cannot reject a row for being out of range**.
  Converting naively therefore **introduces a runtime failure that did not exist in the source**:
  PostgreSQL raises `23514 no partition of relation ... found for row`. The first partition must
  start at `MINVALUE`, the last must end at `MAXVALUE`, **and** add
  `CREATE TABLE t_default PARTITION OF t DEFAULT;` as a backstop. This is the single most
  important rule here — it converts cleanly and fails in production.
- **`RANGE LEFT` vs `RANGE RIGHT` changes which partition owns the boundary value.** PostgreSQL
  `FOR VALUES FROM (a) TO (b)` is always inclusive-lower / exclusive-upper, which matches
  **`RANGE RIGHT`**. For `RANGE LEFT` (the default) the boundary belongs to the *left* partition,
  so bounds must be shifted by one increment or rows land in the wrong partition — a silent
  data-placement error, not an error message. Check which was used before mapping.
- **Unique indexes/PK must include the partitioning column** (PostgreSQL:
  `unique constraint on partitioned table must include all partitioning columns`). SQL Server
  permits a non-aligned unique index; PostgreSQL does not. Adding the column **weakens uniqueness**
  to per-partition — mark it inline and get sign-off.
- Partition names are schema-global in PostgreSQL; SQL Server does not name partitions at all
  (they are numbered), so generate names and keep them unique across the schema, ≤63 bytes.
- `$PARTITION.pf(col)`, `SWITCH`/`MERGE`/`SPLIT RANGE` have no equivalent —
  `ALTER TABLE ... DETACH/ATTACH PARTITION` covers the common `SWITCH` cases.

## 14. Views: implicit coercion, and views load after functions
Views are converted in the **stored-code pass** and applied **after functions**, because a view
that calls a scalar/table-valued function cannot be created before it exists.

- **SQL Server coerces types silently in comparisons and joins (using datatype precedence);
  PostgreSQL refuses** with `operator does not exist: integer = character varying`. Add explicit
  `CAST`s. Note SQL Server's precedence converts the *string* side to the numeric type, so
  `CAST(textcol AS numeric)` reproduces its behaviour — but it will now **error** on a
  non-numeric value that SQL Server silently coerced. That makes it a data-quality question, not
  a syntax one; if dirty values are possible, cast the numeric side to `text` and flag the change.
- Keep the view's explicit column list, lower-cased consistently with the body; a
  quoted-uppercase outer alias over a lower-cased inner query fails to resolve.
- `TOP n` → `LIMIT n` (and `TOP n WITH TIES` → `FETCH FIRST n ROWS WITH TIES`);
  `ISNULL` → `COALESCE`; `+` string concat → `||` (wrap operands in `COALESCE` to keep
  SQL Server's `CONCAT_NULL_YIELDS_NULL OFF` behaviour if it was set);
  `CROSS APPLY`/`OUTER APPLY` → `CROSS JOIN LATERAL`/`LEFT JOIN LATERAL ... ON true`.
- `WITH SCHEMABINDING` has no equivalent — drop it (PostgreSQL always tracks the dependency).
- `WITH CHECK OPTION` is supported; `INSTEAD OF` triggers on views are supported (on **views**;
  see item 2 for the table case).

## 15. Table types and table-valued parameters
`CREATE TYPE x AS TABLE (...)` used as a `READONLY` table-valued parameter has no PostgreSQL
equivalent. Options, in order of preference:

1. **An array of a composite type** — `CREATE TYPE x AS (...)` then a parameter of `x[]`, expanded
   with `unnest($1)`. Closest to the original shape and keeps set-based logic.
2. **A `jsonb` parameter** expanded with `jsonb_to_recordset` — easiest for application clients
   that already send JSON.
3. A temporary table populated by the caller — most faithful to the T-SQL idiom, but changes the
   call protocol.

Either way the **caller contract changes**: clients that bind a TVP must be updated. Flag every
occurrence. `MERGE` driven by a TVP is doubly affected — see the `MERGE` guidance.

## 16. Routine parameter types: don't narrow to `smallint` (found by equivalence tests)
A `tinyint`/`smallint` **parameter** mapped to `smallint` breaks every caller that passes an integer
literal or an `int` column: PostgreSQL resolves functions by type and will not implicitly narrow
`integer` → `smallint` (`function f(integer) does not exist`). SQL Server converts silently. Declare
such parameters `integer` (keep `smallint` for *columns*). Related: `OUT`/`INOUT` procedure
parameters must receive a **variable** when called from PL/pgSQL (`CALL p(v, …)`), not a literal.
Also keep SQL Server's overflow marker where code relies on it: `CONVERT(varchar(n), int)` yields
`'*'` when the value does not fit.

## 17. Case-insensitive collation (`…_CI_…`) — the silent one
SQL Server's default collations are case-insensitive, so `LIKE '%gold%'`, `=`, `IN`, `ORDER BY` and
unique indexes ignore case; PostgreSQL's do not. Nothing errors — searches just return fewer rows
(found in a real run: the app's book search stopped matching "gold" for "Gold In The Dark").
`dbmig inventory` raises a `case_insensitive_collation` decision item. Options: (a) `citext` for the
columns the application searches/compares (no app change for `LIKE`); (b) an ICU nondeterministic
collation (no `LIKE` support before PostgreSQL 18); (c) keep case-sensitive and change the app
(`ILIKE` / `EF.Functions.ILike` / `lower()`).
- **`citext` must live in a schema on the application's `search_path`.** Its case-insensitive
  `~~` (LIKE) operator is resolved through `search_path`; an app connecting with
  `SearchPath=dbo` while the extension sits in `public` **silently** gets the built-in
  case-sensitive `text ~~ text`. Install with `CREATE EXTENSION citext SCHEMA <app schema>` (or
  include `public` in the path) and test with the app's own connection settings.
- **Write the type schema-qualified in the DDL (`dbo.citext`).** The apply session's `search_path` is
  usually `"$user", public`, so after `CREATE EXTENSION citext SCHEMA dbo` an unqualified `citext`
  column fails with `type "citext" does not exist` (found on a fresh Aurora PostgreSQL 18.6 target;
  an earlier run passed only because `citext` was already installed).
- `citext = text_parameter` stays case-sensitive (the text-typed parameter wins); only `LIKE`,
  and `=` between two citext values, ignore case. Flag equality lookups on those columns.

## 18. Server time (GETDATE(), SYSDATETIME()) and time zones

- `GETDATE()` / `CURRENT_TIMESTAMP` → `statement_timestamp()::timestamp(3)`; `SYSDATETIME()` →
  `statement_timestamp()::timestamp`; `GETUTCDATE()` / `SYSUTCDATETIME()` →
  `(statement_timestamp() AT TIME ZONE 'UTC')`; `SYSDATETIMEOFFSET()` → `statement_timestamp()`.
  The time zones are checked at Inception (`./dbmig test-connection --project <P>`, decision `time_zone_alignment`), so convert with native functions: no `AT TIME ZONE`, no wrapper functions. Only when that decision is answered **explicit**, write
  `(statement_timestamp() AT TIME ZONE '<source zone>')::timestamp(3)` with the zone it names.
- Why it is checked: `GETDATE()` is the server's local time, and SQL Server has no session time
  zone, so the source application never saw a client-dependent time. Casting
  `statement_timestamp()` to `timestamp` (or storing it in a `timestamp`) gives the session's
  local time, which the client sets (PostgreSQL JDBC uses the JVM's zone).
- **Timing.** SQL Server `GETDATE()` is evaluated once per SQL statement (every row gets the same value) and
  again for each statement, so it advances inside a transaction. `statement_timestamp()` matches
  that for SQL the application sends and for column defaults; `now()` / `LOCALTIMESTAMP` would
  stay fixed for the whole transaction (verified on PostgreSQL 18). It is `STABLE`, so an index
  on the compared column is still used. Inside one `CALL` it does not change, while `GETDATE()`
  advances between procedural statements: where code reads the time more than once and needs it
  to move (loops waiting for a deadline, elapsed-time measurement, step logging, code after a
  wait or a `COMMIT`), assign `clock_timestamp()::timestamp(p)` to a variable and use the
  variable. Never put `clock_timestamp()` itself in a `WHERE` clause: it is volatile, so
  PostgreSQL cannot use an index for it (verified on PostgreSQL 18: Seq Scan instead of Index
  Only Scan). Note each such site in the conversion log.
- The cast to `timestamp(p)` rounds fractional seconds (10:00:00.7 becomes 10:00:01); the source
  truncates. Accept it, or write `date_trunc('second', statement_timestamp())::timestamp(0)`
  where a value must never be ahead of the clock.
