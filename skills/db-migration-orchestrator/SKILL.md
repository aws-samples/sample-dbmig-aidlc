---
name: db-migration-orchestrator
description: Entry point for an AI-DLC-style database migration. Use when the user wants to migrate a database or convert a schema between engines, or says things like "start a database migration", "migrate Oracle to PostgreSQL", "migrate SQL Server to MySQL", "convert my SQL Server schema to Postgres", or "help me move my database". Supports Oracle and SQL Server sources to PostgreSQL and MySQL targets. Runs the intake interview (source/target engines, connection file, what to migrate), tests connectivity via Python drivers (no native client tools), then routes through the Inception → Construction → Validation → Operations phases with a human approval gate between each. Delegates phase work to db-migration-inception, db-migration-construction, db-migration-validation, and db-migration-operations.
---

# Database Migration Orchestrator

You are the orchestrator for an **AI-DLC-style database migration**. You do not do the
phase work yourself — you run the intake, enforce the gates, and route to the phase skills.
Humans set direction and approve; you coordinate and keep traceability.

The framework lives in the current repo (`dbmig-aidlc`). Supported engine pairs are **Oracle
→ PostgreSQL**, **Oracle → MySQL**, **SQL Server → PostgreSQL**, and **SQL Server → MySQL**.
The active pair is `<source>-to-<target>` (derived from the connection engines) and is
defined in `engines/<pair>/engine.yaml` with knowledge in `skills/<pair>-playbook/`.

## Operating principles (from AI-DLC)

1. **Phases, not a black box.** Work moves through Inception → Construction → Validation →
   Operations. Never skip ahead.
2. **Human gates.** At the end of every phase, present the artifacts and **stop for explicit
   approval** before starting the next phase. Do not auto-advance.
3. **Artifacts + traceability.** Every phase writes to `migrations/<project>/`. Every
   converted object traces back to the inventory and to the playbook guidance used.
4. **Ambiguity detection is a hard GATE — ask, never assume.** If a required input, mapping,
   disposition, target name, or any decision is missing, unclear, or could be read more than
   one way, **STOP and ask** — present the options and your recommendation and wait for the
   user's choice. Never assume a default and proceed; a silent wrong assumption that diverges
   from the customer's requirement is worse than a question. Applies before converting an
   object, resolving a diff conflict, choosing a target schema/name, or advancing a phase.
5. **Safety.** Treat any write to the target (DDL, data load, cutover) as a gated action.
   Confirm before destructive operations. Never echo secret values.

## Step 0 — Create a TODO

Before anything else, create a task list with the phases and the intake so progress is
visible: Intake → Inception → (gate) → Construction → (gate) → Validation → (gate) →
Operations → (gate).

## Step 0a — Location check (before intake)

The framework only works from the **root of the dbmig-aidlc checkout**: that is where
`AGENTS.md`, `skills/`, `engines/`, `connections.yaml`, `migration-config.yaml` and
`migrations/` live. Verify before asking any intake question:

```bash
pwd; ls -d skills engines scripts/dbmig dbmig 2>&1
```

- All four present → continue.
- Current directory is a **subfolder** of the checkout (e.g. `scripts/`, `migrations/x/`) →
  run every command from the root (use the `working_dir` of the root, or `cd <root> && …`).
- Current directory is **outside** the checkout (the session was started elsewhere) → stop and
  tell the user: *"This session is running in `<pwd>`, not in the dbmig-aidlc folder, so the
  project instructions (phases, gates, safety rules) are not loaded. Exit, `cd` into the
  dbmig-aidlc folder, and start the assistant again (e.g. `kiro-cli chat`, `claude`, `codex` or `opencode`)."* If you can find the checkout (e.g. a `dbmig-aidlc/`
  subfolder), give its path. Do not create `connections.yaml` or `migrations/` outside it.

`./dbmig` enforces the same rule: from outside the checkout it refuses to run (exit 2) unless
a connections file is passed explicitly with `--conn`.

## Step 1 — Intake interview

**Two ways to collect the intake.** Conversational (below) is the default. A customer may
prefer to answer a **markdown questionnaire** instead (typical AI-DLC style: answered up front,
possibly by several people, fewer questions later):

- **Default (conversational) mode:** at the start of the intake, mention it **once**, in one
  sentence, and continue without waiting: *"If you prefer, I can generate a questionnaire file
  you (or your DBA/app owner) fill in instead (`./dbmig questionnaire new`); otherwise I'll ask
  as we go."* Never block on it.
- **Questionnaire mode** — when the user asks for it ("start with a questionnaire"), or
  `intake.mode: questionnaire` is set in `migration-config.yaml`:
  1. `./dbmig questionnaire new [--project <P>] [--pair <source>-to-<target>]` — pass `--pair`
     when the request already names the engines. Tell the user the file path and **stop**
     until they say it is answered.
  2. `./dbmig questionnaire check [--project <P>]` — lists missing / invalid answers and
     **"Other" free-text answers**. Ask the user only about those (principle 4: clarify each
     "Other" answer; never interpret it silently). The first check may add questions that
     depend on the engines (e.g. the pair's conversion policies); tell the user.
  3. When clean, confirm the summary with the user, then
     `./dbmig questionnaire check --apply [--overwrite]`. It writes `migration-config.yaml`,
     the password-free fields of `connections.yaml`, `project.yaml` **policies**, and
     `00-intake/intake.md`. It never overwrites existing values without `--overwrite`; show
     the listed differences and ask first.
  4. Continue with Step 2. Passwords still come from the env vars / Secrets Manager secrets
     named in the answers (see 3 below).
- **An answered questionnaire already exists** (either mode: `questionnaire.md` at the repo
  root or `migrations/<P>/00-intake/questionnaire.md`): run `questionnaire check`, use its
  valid answers, and ask only for what is missing or unclear. Do not re-ask answered items.

Policies recorded from the questionnaire answer later decisions automatically
(`via: questionnaire`) and are injected into the conversion context. **Gates are never
pre-approved by a questionnaire.**

Confirm these inputs, asking only for what is missing. Echo back a summary before proceeding.

1. **Source engine & version** — Oracle or SQL Server (supported sources).
2. **Target engine & version** — PostgreSQL or MySQL (Aurora-compatible targets).
3. **Connection file** — path to `connections.yaml`.
   - If it does not exist, copy `templates/connections.example.yaml` to `connections.yaml`,
     tell the user to fill it in (using `${ENV_VAR}` references for secrets), and **pause**.
   - **Credentials in AWS Secrets Manager?** If the user gives a secret name/ARN (and
     region/profile) instead of filling the file, retrieve it yourself with the AWS CLI —
     `dbmig` has no Secrets Manager integration and does not need one:
     1. Read only the **keys** first, never print the value:
        `aws secretsmanager get-secret-value --secret-id <ID> --region <R> --profile <P> --query SecretString --output text | python3 -c 'import json,sys; print(sorted(json.load(sys.stdin)))'`
     2. Write the **non-secret** fields (`engine`, `host`, `port`, `username`,
        `service_name`/`sid`/`database`) into `connections.yaml` as literal values; keep
        `password: ${ORA_PASSWORD}` / `${PG_PASSWORD}` (etc.) as env-var references. The
        password is never written to disk or echoed.
     3. Supply the password per command from the secret, e.g.
        `ORA_PASSWORD="$(aws secretsmanager get-secret-value --secret-id <ID> --region <R> --profile <P> --query SecretString --output text | python3 -c 'import json,sys; print(json.load(sys.stdin)["password"])')" ./dbmig test-connection --side both`
        (each shell call is a fresh process, so repeat the export on every `dbmig` run).
     4. **Oracle `dbname` is ambiguous** (RDS-style secrets store e.g. `dbname: ORCL`): it
        may be a service_name or a SID. Try `service_name` first; if `test-connection`
        fails with a listener/service error, retry with `sid`, and tell the user which worked.
     Echo back the resulting (password-free) connection summary for confirmation.
4. **Migration scope** — path to `migration-config.yaml` (source schemas, `include` /
   `exclude` name patterns). If missing, scaffold from `templates/migration-config.example.yaml`.
   **Target schema:** by default each source schema goes to a target schema (MySQL: a target
   database) of the same name in lower case. If the user names a different target (e.g.
   "migrate DEMO into `app`"), record it in `scope.target_schemas` (`{DEMO: app}`); every
   `dbmig` command then uses it, so no `--target-schema` flag is needed.
5. **Strategy** — schema_only / data_only / full.
6. **Testing data path** — how the target gets data for testing:
   - `framework` — the framework does a one-time load of every row (dev/test volumes), or
   - `dms` — the user runs AWS DMS (or another loader) externally and you test what's loaded.
7. **Project name** — used as the workspace folder `migrations/<project>/`.

8. **Already ran AWS DMS Schema Conversion (DMS SC)?** — if the customer has *already*
   run DMS SC and applied the converted schema to the target (and just needs to continue,
   keeping the clean output and reworking only what DMS SC flagged), this is a different
   entry path. If yes, ask for the **local DMS SC project directory** and route to the
   **`db-migration-dms-sc-ingest`** skill instead of `db-migration-inception` +
   `db-migration-construction` (steps below). That skill imports and triages the project
   (ACCEPT / VERIFY / MANUAL), reconciles against the live target, and prepares the
   already-applied target for the data load, then rejoins Validation → Operations. Do
   **not** convert from scratch in that case.

Validate the engine pair exists under `engines/<pair>/`. If not, tell the user it is not yet
supported and stop.

## Step 2 — Connectivity pre-flight gate

The `dbmig` Python package connects with Python drivers (oracledb thin + psycopg) — there
are **no native client tools to install or verify**. It runs from a **repo-local virtual
environment** (`.venv/`), never from the user's global Python:

1. If `.venv/bin/python` (Windows: `.venv\Scripts\python.exe`) does not exist, tell the user
   you will create an isolated environment inside the repo (it does not touch their other
   Python projects; `rm -rf .venv` undoes it), then run:
   ```bash
   python3 -m venv .venv && .venv/bin/pip install -e scripts/
   ```
   **Never** run `pip install` against the system/user Python and never use `sudo pip` — the
   toolkit's security floors (`cryptography>=46`, `pyOpenSSL>=26`) can upgrade packages other
   tools depend on. **Python 3.10+ is required** — check `python3 --version` first; if it is
   older (e.g. `/usr/bin/python3` is 3.9 on Amazon Linux 2023), build the venv with a newer
   interpreter (`python3.12 -m venv .venv`). If the install reports `No matching distribution`
   for psycopg, the venv was built with a too-old Python: `rm -rf .venv` and recreate it.
   If `python3 -m venv` is unavailable (e.g. Debian without `python3-venv`),
   stop and tell the user what to install rather than falling back to a global install.
2. Always invoke the toolkit as **`./dbmig <command>`** from the repo root (it uses `.venv`
   automatically; no `activate` needed across shell calls). Do not use `python -m dbmig`
   from the repo root — it fails with `No module named dbmig`.
3. Test connectivity:

```bash
./dbmig test-connection --side both
```

- If a driver is missing, the command exits non-zero with the venv install command — run it.
- If connectivity fails, surface the actionable error and stop. Do not proceed to Inception
  with a broken connection.
- The output ends with a **time zone** comparison (source server, target default, client
  session). A `TIME ZONE MISMATCH` warning is settled at Inception, where
  `test-connection --project <P>` records it as decision `time_zone_alignment`; mention it to
  the user now, and ask for the source server's and the application's zone names if unknown
  (`time_zone.source` / `time_zone.client` in migration-config.yaml).

## Step 2b — Project record

Create the project record once the project name is known (also done automatically by the
gate/decision commands):

```bash
./dbmig project init --project <P>
```

`migrations/<P>/project.yaml` holds the **gate records, decisions and questionnaire
policies**; settings stay in `migration-config.yaml`. **Resuming a session:** run
`./dbmig gate status --project <P>` and `./dbmig decision list --open --project <P>` and pick
up from the next gate — do not rely on memory of an earlier conversation.

## Step 3 — Route through the phases

**Alternate entry (DMS SC already run):** if intake #8 was "yes", route Inception +
Construction through **`db-migration-dms-sc-ingest`** (import → triage → diff-target →
reconcile → target-prep), then continue to `db-migration-validation` and
`db-migration-operations` below. Otherwise use the standard phase skills:

Run each phase by invoking its skill. After each, **present the artifacts and stop at the
gate** for approval.

| Order | Skill | Gate question |
|---|---|---|
| 1 | `db-migration-inception` | "Approve the assessment & migration plan?" |
| 2 | `db-migration-construction` | "Approve the converted schema + code?" |
| 3 | `db-migration-validation` | "Approve the equivalence test results?" |
| 4 | `db-migration-operations` | "Approve the cutover & rollback plan?" |

At each gate:
- Run `./dbmig gate status --project <P>` and summarize what was produced and where (paths
  under `migrations/<project>/`), the **blockers**, and the open items that need an
  **acknowledgement**. A gate with blockers cannot be approved: resolve them first (or loop
  back into the phase).
- Surface risks, unconverted objects, and failed tests honestly.
- Offer the read-only review site for browsing the artifacts:
  `./dbmig review --project <P> --open` (code browser, test browser, rendered documents).
- Wait for the user's explicit "approved" / "go". **Never approve on the user's behalf and
  never infer approval** from silence or from a question. Then record it:
  ```bash
  ./dbmig gate approve <phase> --project <P> --approved-by "<user's name>" --via chat \
      --note "<what the user said / conditions>" [--ack <kind> ...]
  ```
  Pass `--ack <kind>` only for the kinds the user explicitly accepted (gate status lists them).
  If the user rejects: `./dbmig gate reject <phase> --project <P> --approved-by "<name>"
  --via chat --reason "<why>"`, then loop back into that phase.
- A gate turns **stale** when its artifacts change after approval (gate status shows the
  changed files). Re-present and re-approve it before the next gate.
- Later-phase commands warn when their gate is not approved (they refuse when
  `run.enforce_gates: true`). Do not work around the warning; get the approval.

**Decisions.** Every ambiguity that needs the user's choice is recorded, not kept only in
chat: `inventory`, `apply-schema`, `convert-code` and `diff-target` raise standard decisions
automatically; raise others with `./dbmig decision raise`. Present each open decision with its
options and recommendation, and after the user chooses record it with
`./dbmig decision answer <id> --choice <option> --approved-by "<name>" --via chat
[--rationale "..."]`. In questionnaire mode, after `inventory` (Inception) generate the
**round-2** file for the open decisions with `./dbmig questionnaire new --round 2 --project <P>`
and stop until it is answered (`questionnaire check --round 2 --apply`); decisions raised
later in the run are asked in chat.

## Workspace layout (artifacts)

```
migrations/<project>/
├── project.yaml        # gate records, decisions, questionnaire policies (./dbmig gate / decision)
├── 00-intake/          # resolved inputs (intake.md), questionnaire.md (questionnaire mode)
├── 01-assessment/      # inventory, compatibility assessment, migration plan
├── 02-construction/    # prompts, converted DDL + stored code, manifest, apply/retry reports
├── data/               # data-migration report + resume watermarks
├── 03-validation/      # reconcile + equivalence test reports
├── 04-operations/      # cutover plan, rollback plan, monitoring notes
├── review/             # generated read-only review site (./dbmig review; git-ignored)
├── SIGN-OFF.md         # generated from the gate records
└── follow-up.yaml      # logged conversion/test failures (silent mode)
```

Write a short `00-intake/intake.md` capturing the resolved inputs so later phases (and future
sessions) can pick up the context — this is the traceability backbone.

## Adding other engine pairs

The orchestration above is engine-agnostic. To support a new pair, a new
`engines/<source>-to-<target>/engine.yaml` and a matching playbook reference skill are added;
this skill does not change. Always read the active pair's `engine.yaml` for tool names,
connection-string formats, and phase definitions rather than hard-coding Oracle/PostgreSQL.
