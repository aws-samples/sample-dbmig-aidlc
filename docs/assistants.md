# AI assistants

dbmig-aidlc runs in any AI coding assistant that reads project rules and
[Agent Skills](https://agentskills.io). It needs no hooks or plugins: the rules tell the
assistant to follow the phases and gates, the skills carry each phase's procedure, and the
`./dbmig` toolkit does the deterministic work. Gates are enforced by `./dbmig gate` and by the
rules, so every assistant gets the same workflow.

## How the repository is wired

| File | Purpose |
|---|---|
| [`AGENTS.md`](../AGENTS.md) | The rules: phases, gates, ask-never-assume, safety, where the skills are. Kiro, Codex CLI, opencode and Cursor read it automatically. |
| [`CLAUDE.md`](../CLAUDE.md) | Claude Code entry; imports `AGENTS.md`. |
| `skills/<name>/SKILL.md` | The canonical skills. Edit these. |
| `.claude/skills/`, `.agents/skills/` | Generated pointer stubs (name + description + "read `skills/<name>/SKILL.md`"), so each assistant discovers the skills by name. Do not edit. |
| `.codex/config.toml` | Codex CLI: lets `./dbmig` reach your databases from Codex's sandbox. |
| `opencode.json` | opencode: asks before destructive shell commands (`rm -r`, `git push`, ...). |

After adding or renaming a skill, or changing its `description`, run
`python3 scripts/sync-harness-skills.py`. A unit test fails while the stubs are stale, and
another fails if a skill's frontmatter is not strict YAML or breaks the Agent Skills limits
(name = folder name, description up to 1024 characters).

## Per assistant

Start every assistant from the repository root: assistants load project rules only from the
folder they were started in. Then say *"start a database migration from Oracle to
PostgreSQL"* (or your pair); the rules route it to `db-migration-orchestrator`. You can also
call a skill by name: `/db-migration-orchestrator` (Claude Code, Cursor) or
`$db-migration-orchestrator` (Codex CLI).

### Kiro (CLI and IDE)

- Start: `kiro-cli chat`, or open the folder in Kiro IDE.
- Kiro includes the root `AGENTS.md` in every chat. Check with `/context show`.
- A custom Kiro agent does not load it automatically: add `"file://AGENTS.md"` to the
  agent's `resources`.

### Claude Code

- Start: `claude`. Check with `/memory`: it lists `CLAUDE.md`, which imports `AGENTS.md`.
- Skills come from `.claude/skills/`. Per-user settings (`.claude/settings.local.json`) are
  git-ignored.

### Codex CLI

- Start: `codex`. When Codex asks whether to trust the folder, trust it, or Codex ignores
  `.codex/config.toml`.
- Codex reads `AGENTS.md` and the skills in `.agents/skills/` (`/skills` lists them).
- Codex's default `workspace-write` sandbox blocks network access, so `./dbmig` cannot reach
  the databases or AWS Secrets Manager. `.codex/config.toml` turns on
  `sandbox_workspace_write.network_access`. Without a trusted folder, start Codex with
  `codex -c sandbox_workspace_write.network_access=true`.

### opencode

- Start: `opencode`. It reads `AGENTS.md` and discovers the skills in `.agents/skills/`
  (it also scans `.claude/skills/`; the stubs share names, so each skill appears once).
- opencode runs shell commands without asking by default. `opencode.json` makes it ask
  before `rm -r`, `rm -f`, `git push` and `git reset --hard`; the framework's own gates
  still cover writes to the target database.
- Use a model provider your organization approves for your schema and data (for example
  Amazon Bedrock): the source DDL, code and sampled rows are sent to the model. For Bedrock,
  opencode takes AWS credentials from its environment, e.g.
  `AWS_PROFILE=<bedrock-profile> AWS_REGION=<region> opencode -m amazon-bedrock/<model-id>`
  (`opencode models` lists the IDs). opencode runs a background service by default; give it
  the same variables with `opencode service set env` and `opencode service restart`, or start
  with `--standalone`.
- If your databases' secrets are in a different AWS account than Bedrock, name that profile
  in your first message (*"use AWS profile `<db-profile>` for Secrets Manager and RDS"*); the
  assistant then passes it only to the commands that need it.

### Cursor

- Open the folder in Cursor (agent chat). Cursor reads `AGENTS.md` and the skills in
  `.agents/skills/`; check under Customize → Skills.
- Cursor also reads `.claude/skills/` for compatibility. If a skill shows twice, both
  entries point to the same canonical skill.

## Behavior that differs between assistants

- **Shell approvals.** Each assistant asks before commands in its own way (Kiro and Claude
  Code ask per tool, Codex per sandbox escape, opencode only for the rules in
  `opencode.json`). Whatever you allow, the framework still stops at every phase gate and
  before any write to the target.
- **Long outputs.** `./dbmig` prints summaries and writes details to files under
  `migrations/<project>/`, and caps long success lists (`DBMIG_ITEM_LIMIT`), so its output
  fits the shell-result limits of every assistant.
