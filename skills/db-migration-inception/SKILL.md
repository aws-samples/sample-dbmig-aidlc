---
name: db-migration-inception
description: Inception phase (assessment & planning) of an AI-DLC database migration. Use after the orchestrator has gathered intake and verified connectivity, or when the user asks to assess, scope, or plan a database migration. Engine-agnostic across all supported pairs (Oracle or SQL Server → PostgreSQL or MySQL). Verifies connectivity, inventories the source schema objects, assesses source→target compatibility against the active pair's playbook, estimates effort/risk, and produces a migration plan. Writes artifacts to migrations/<project>/01-assessment/ and stops at a human approval gate.
---

# Inception — Assessment & Planning

This is the **Inception** phase. Output is an assessment and a migration plan the human
approves before any conversion happens. Mirrors AI-DLC Inception: gather requirements,
analyze, propose a plan, stop for approval.

## Active engine pair
Determine the pair from the connection engines: `<source>-to-<target>` (e.g.
`oracle-to-postgresql`, `sqlserver-to-mysql`). Substitute it for `<pair>` below — the engine
definition is `engines/<pair>/` and the knowledge base is `skills/<pair>-playbook/`.

## Inputs
- `connections.yaml`, `migration-config.yaml` (resolved by the orchestrator)
- Active engine pair definition `engines/<pair>/engine.yaml`
- Playbook reference skill `<pair>-playbook` for compatibility lookups

## Steps

### 1. Re-verify pre-flight (idempotent)
Ensure the repo virtual environment exists (`.venv/`; if not, create it per the orchestrator's
pre-flight: `python3 -m venv .venv && .venv/bin/pip install -e scripts/` — never a global
`pip install`), then run
`./dbmig test-connection --side both --project <P>`. Record driver versions, connectivity
status and the **time zones** it prints (source server, target default, client session) into
`01-assessment/preflight.md`. Stop if it fails.

**Time zones.** Converted `SYSDATE`/`GETDATE()` code uses native functions (PostgreSQL
`statement_timestamp()::timestamp`, MySQL `NOW()`), which follow the session zone, while the source returned the
source server's zone. So the zones are checked here instead of in code: when they differ,
`test-connection --project` records decision `time_zone_alignment` (align / utc / explicit /
accept; a questionnaire policy may answer it). Present it with the other decisions. The source
server is detected only as an offset: ask for its region name (`time_zone.source`, e.g.
`Australia/Sydney`) so daylight-saving changes are compared, and for the application's session
zone (`time_zone.client`; PostgreSQL JDBC uses the JVM's zone). Re-run the command after the
user fixes a setting: an open decision is withdrawn once the zones agree. (No native client tools are
used — connectivity is via Python drivers.)

### 2. Inventory the source
For each schema in `migration-config.yaml scope.schemas`, run:
```bash
./dbmig inventory --schema <SCHEMA> --project <project>
```
This writes structured `01-assessment/inventory.yaml` and `inventory.json` (object counts,
tables + row counts, datatypes in use, stored-code volume). Summarize it into a clean
`01-assessment/inventory.md` table.

The inventory already excludes engine-internal objects (Oracle Text `DR$…` tables/indexes,
MV logs, IOT overflow) and reports them under `excluded_internal_objects` — do not list
them as user tables. It also emits **`decision_items`** (e.g. `fulltext_redesign` for a
`CTXSYS.CONTEXT` index, with its `app_impact`). Each decision item is a **Manual** item and
goes into the migration plan's *Open questions / decisions* list — present the options
(e.g. tsvector + GIN vs. dropping search) with your recommendation and get the user's choice
before Construction. Carry the `app_impact` note into the plan so the application
counterpart (CONTAINS/SCORE rewrite) is tracked together with the DB redesign.

`inventory` also **records each decision item in `project.yaml`** (`./dbmig decision list
--open --project <P>`). If a questionnaire policy already answers it, it is recorded as
decided (`via: questionnaire`); state that in the plan instead of asking again. Record other
ambiguities you find during assessment with `./dbmig decision raise --phase inception --kind
<kind> --objects <S.OBJ> --question "..." --option A="..." --option B="..." --recommend A`.
In questionnaire mode, generate the round-2 file for the open decisions
(`./dbmig questionnaire new --round 2 --project <P>`) and stop until it is answered; otherwise
ask them in chat and record each answer with `./dbmig decision answer`.

### 3. Compatibility assessment
For each object type and notable construct found, consult the active pair's playbook
references (`skills/<pair>-playbook/references/...`) and classify each item:

| Category | Meaning |
|---|---|
| **Automatic** | Direct equivalent; low risk (most tables, standard types, basic DML) |
| **Assisted** | Mechanical rewrite with a known pattern |
| **Manual** | Needs redesign / human judgment |
| **Blocked** | No supported path yet; flag for the user (source-only features) |

Use `engines/<pair>/datatype-map.yaml` for datatype risk and the pair's SQL/code references
for construct-level guidance (each topic file carries a conversion category). Cite the
specific reference file per finding so it traces to guidance.

### 4. Effort & risk
Summarize: object counts by category, stored-code line counts, top risks, and the known
semantic differences that will need explicit testing for this pair — see
`engines/<pair>/checks/equivalence-spec.md` (e.g. empty-string/NULL, date arithmetic,
numeric rounding, case sensitivity, IDENTITY/sequence handling).

### 5. Migration plan
Write `01-assessment/migration-plan.md` with:
- Scope (schemas/objects in and out).
- Conversion order (tables → constraints/indexes → sequences → views → functions →
  procedures/packages → triggers), grouped into **units of work** that can be converted and
  tested independently (AI-DLC parallel construction principle).
- Testing approach: data path (`framework` vs `dms`), and which equivalence checks apply.
- Cutover approach (high level; detailed in Operations).
- Time zones: the three zones, the comparison result and the `time_zone_alignment` decision
  (or "aligned"), plus the follow-up it implies (target parameter, application JVM zone).
- Open questions / decisions needed from the user.

## Gate
Present `migration-plan.md` and the compatibility summary, plus `./dbmig gate status --project
<P>` (the inception gate is blocked while an inception decision is open, or an inventory /
the plan is missing). **Stop and ask the orchestrator's gate question: "Approve the assessment
& migration plan?"** Do not start conversion. After the user's explicit approval, record it
(`./dbmig gate approve inception --project <P> --approved-by "<name>" --via chat`). If the
user wants changes (scope, ordering, strategy), revise the plan and re-present.

## Notes
- Read-only on the source. This phase must not modify the source or target.
- Be honest about Blocked/Manual items — surfacing them now is the point of Inception.
