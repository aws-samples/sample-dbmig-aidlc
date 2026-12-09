"""Configuration loading: connections.yaml + migration-config.yaml.

- Expands ``${ENV_VAR}`` references from the environment.
- ``CONN_FILE`` env var overrides the connections path (default ``./connections.yaml``).
- ``MIGRATION_CONFIG`` env var overrides the migration-config path
  (default ``./migration-config.yaml``).
- Locates the repository root (the directory containing ``skills/`` and ``engines/``)
  so skill/playbook context can be injected into conversion prompts.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, Optional

import yaml

_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class ConfigError(Exception):
    pass


def expand_env(value: Any) -> Any:
    """Recursively expand ${VAR} references in strings within a structure.

    Warns (once, listing the names) when a referenced variable is unset — an unset
    ``${DB_PASSWORD}`` would otherwise silently become an empty string (e.g. a blank
    password), which is hard to diagnose."""
    missing: list = []

    def _exp(v: Any) -> Any:
        if isinstance(v, str):
            def _repl(m):
                name = m.group(1)
                if name not in os.environ and name not in missing:
                    missing.append(name)
                return os.environ.get(name, "")
            return _ENV_RE.sub(_repl, v)
        if isinstance(v, dict):
            return {k: _exp(x) for k, x in v.items()}
        if isinstance(v, list):
            return [_exp(x) for x in v]
        return v

    out = _exp(value)
    if missing:
        try:
            from . import console
            console.warn("unset environment variable(s) referenced in config, using "
                         "empty string: " + ", ".join("${%s}" % n for n in missing))
        except ImportError:   # console unavailable during early import
            pass
    return out


def _load_yaml(path: Path) -> Dict[str, Any]:
    if not path.exists():
        raise ConfigError(f"file not found: {path}")
    with path.open() as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"expected a YAML mapping at top level of {path}")
    return expand_env(data)


def connections_path() -> Path:
    return Path(os.environ.get("CONN_FILE", "connections.yaml")).expanduser()


def migration_config_path() -> Path:
    return Path(os.environ.get("MIGRATION_CONFIG", "migration-config.yaml")).expanduser()


def load_connections() -> Dict[str, Any]:
    return _load_yaml(connections_path())


def load_migration_config(required: bool = False) -> Dict[str, Any]:
    path = migration_config_path()
    if not path.exists():
        if required:
            raise ConfigError(f"migration config not found: {path}")
        return {}
    data = _load_yaml(path)
    _warn_unused_keys(path, data, MIGRATION_CONFIG_KEYS, REMOVED_CONFIG_KEYS)
    return data


# ---- known keys -----------------------------------------------------------
# Every key dbmig (or a skill) reads. A key outside these trees has no effect, so it
# is reported once per run instead of silently ignored. A leaf of None = any value;
# "*" = a mapping whose keys are free-form (e.g. source schema names).
MIGRATION_CONFIG_KEYS: Dict[str, Any] = {
    "project": None,
    "run": {"mode": None, "enforce_gates": None},
    "intake": {"mode": None},
    "scope": {"schemas": None, "target_schemas": "*", "include": None, "exclude": None},
    "strategy": {"mode": None},
    "llm": {"provider": None, "model": None, "max_retries": None,
            "batch_row_threshold": None, "batch_max_units": None,
            "code_batch_max_units": None, "code_batch_max_bytes": None,
            "test_batch_max_units": None, "test_batch_max_bytes": None},
    "testing": {
        "data_load": None, "data_method": None, "sample_rows_per_table": None,
        "equivalence": {
            "column_checksums": None, "float_tolerance": None,
            "normalize_whitespace": None, "sort_unordered_results": None,
            "values": {"auto_full_max_rows": None, "partition_size": None, "workers": None,
                       "table_failure_max": None, "failure_max": None, "lob": None,
                       "redact": None},
        },
    },
    "cutover": {"require_rollback_plan": None},
    # Time zone alignment check (dbmig.timezones): IANA names; the source server's zone
    # is detected only as an offset, the client's cannot be detected.
    "time_zone": {"source": None, "client": None},
}

# Keys earlier templates documented but dbmig never implemented, with what to do instead.
REMOVED_CONFIG_KEYS: Dict[str, str] = {
    "scope.object_types": "every object type is migrated; narrow the scope with "
                          "scope.include / scope.exclude",
    "strategy.identifier_case": "identifiers are always folded to lower case",
    "testing.data_volume": "migrate-data loads every row; use testing.data_load: dms "
                           "for large volumes",
    "cutover.monitoring": "the operations gate always requires monitoring.md",
    "llm.max_tokens": "unused",
    "testing.equivalence.function_parity": "unused",
    "testing.equivalence.procedure_parity": "unused",
    "testing.equivalence.query_parity": "unused",
    "testing.equivalence.reconcile_row_counts": "compare always checks row counts",
}

CONNECTION_KEYS = {
    "engine", "host", "port", "username", "password", "service_name", "sid", "database",
    "sslmode", "ssl_ca", "protocol", "default_schema", "version", "driver_mode",
    "oracle_client_lib", "sql_mode",
}


def unknown_keys(data: Any, known: Any, prefix: str = "") -> list:
    """Dotted paths in ``data`` that are not in the ``known`` key tree."""
    if known is None or known == "*" or not isinstance(data, dict):
        return []
    out = []
    for k, v in data.items():
        path = f"{prefix}{k}"
        if not isinstance(known, dict) or k not in known:
            out.append(path)
        else:
            out.extend(unknown_keys(v, known[k], path + "."))
    return out


_warned_paths: set = set()


def _warn_unused_keys(path: Path, data: Dict[str, Any], known: Any,
                      removed: Optional[Dict[str, str]] = None) -> None:
    key = str(path.resolve())
    if key in _warned_paths:
        return
    _warned_paths.add(key)
    extra = unknown_keys(data, known)
    if not extra:
        return
    try:
        from . import console
    except ImportError:   # console unavailable during early import
        return
    removed = removed or {}
    old = [k for k in extra if k in removed]
    if old:
        console.warn(f"{path.name}: not supported, no effect — remove: "
                     + "; ".join(f"{k} ({removed[k]})" for k in old))
    rest = [k for k in extra if k not in removed]
    if rest:
        console.warn(f"{path.name}: unknown key(s) ignored: {', '.join(rest)}")


def check_connection_keys(path: Path, data: Dict[str, Any]) -> None:
    """Warn about connection-block keys no driver or command reads."""
    known = {side: {k: None for k in CONNECTION_KEYS} for side in ("source", "target")}
    _warn_unused_keys(path, data, known)


def target_schema_map(mig_cfg: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """``scope.target_schemas`` as {SOURCE_SCHEMA_UPPER: target_schema}."""
    if mig_cfg is None:
        mig_cfg = load_migration_config()
    raw = ((mig_cfg.get("scope") or {}).get("target_schemas")) or {}
    if not isinstance(raw, dict):
        return {}
    return {str(k).strip().upper(): str(v).strip() for k, v in raw.items()
            if str(k).strip() and v is not None and str(v).strip()}


def _like_regex(pattern: str) -> "re.Pattern[str]":
    """SQL LIKE pattern (% = any text, _ = one character) as a case-insensitive regex."""
    parts = []
    for ch in str(pattern).strip():
        parts.append(".*" if ch == "%" else "." if ch == "_" else re.escape(ch))
    return re.compile("".join(parts), re.IGNORECASE | re.DOTALL)


class ScopeFilter:
    """``scope.include`` / ``scope.exclude`` from migration-config.yaml.

    A name is in scope when it matches an include pattern (or include is empty) and no
    exclude pattern. Patterns are SQL LIKE, case-insensitive, matched against the whole
    object name (table, view, function, procedure, package or sequence; a table's
    indexes, constraints and triggers go with the table)."""

    def __init__(self, include=None, exclude=None):
        self.include = [str(x) for x in (include or []) if str(x).strip()]
        self.exclude = [str(x) for x in (exclude or []) if str(x).strip()]
        self._inc = [_like_regex(x) for x in self.include]
        self._exc = [_like_regex(x) for x in self.exclude]

    @property
    def active(self) -> bool:
        return bool(self._inc or self._exc)

    def match(self, name: str) -> bool:
        n = str(name or "")
        if self._inc and not any(r.fullmatch(n) for r in self._inc):
            return False
        return not any(r.fullmatch(n) for r in self._exc)

    def split(self, names):
        """(kept, dropped) preserving order; ``names`` items may be str or (type, name)."""
        kept, dropped = [], []
        for x in names:
            nm = x[-1] if isinstance(x, (tuple, list)) else x
            (kept if self.match(nm) else dropped).append(x)
        return kept, dropped

    def describe(self) -> str:
        bits = []
        if self.include:
            bits.append("include " + ", ".join(self.include))
        if self.exclude:
            bits.append("exclude " + ", ".join(self.exclude))
        return "; ".join(bits)


def note_scope(sf: "ScopeFilter", dropped, what: str = "object") -> None:
    """Tell the user which objects a scope filter left out."""
    if not dropped:
        return
    from . import console
    names = [d[-1] if isinstance(d, (tuple, list)) else d for d in dropped]
    console.info(f"scope ({sf.describe()}): {len(names)} {what}(s) out of scope: "
                 + ", ".join(names[:10]) + (" …" if len(names) > 10 else ""))


def scope_filter(mig_cfg: Optional[Dict[str, Any]] = None) -> ScopeFilter:
    if mig_cfg is None:
        mig_cfg = load_migration_config()
    scope = mig_cfg.get("scope") or {}

    def _lst(v):
        if isinstance(v, str):
            return [x.strip() for x in v.split(",") if x.strip()]
        return list(v or [])
    return ScopeFilter(_lst(scope.get("include")), _lst(scope.get("exclude")))


def find_repo_root(start: Optional[Path] = None) -> Path:
    """Walk upward from ``start`` (and this module) to find the repo root.

    The repo root is the first ancestor that contains both ``skills/`` and
    ``engines/`` directories. Falls back to the current working directory.
    """
    candidates = []
    if start:
        candidates.append(Path(start).resolve())
    candidates.append(Path.cwd().resolve())
    candidates.append(Path(__file__).resolve())

    for base in candidates:
        for d in [base, *base.parents]:
            if (d / "skills").is_dir() and (d / "engines").is_dir():
                return d
    # Sentinels not found anywhere upward — conversions read repo files (skills,
    # engines, playbook) relative to this root, so a wrong root silently yields an
    # empty knowledge base. Warn loudly rather than fail (some standalone steps work).
    try:
        from . import console
        console.warn("could not locate the repo root (no directory with both "
                     "skills/ and engines/ found upward); falling back to the current "
                     "directory — conversion context may be incomplete.")
    except ImportError:   # console unavailable during early import
        pass
    return Path.cwd().resolve()


# ---- LLM config -----------------------------------------------------------

DEFAULT_LLM = {
    # The LLM is the AI assistant running the framework. The package prepares prompt
    # bundles and hands them to the assistant's db-migration-construction skill for
    # conversion; it makes no API calls. "provider: handoff" selects this behavior
    # ("kiro" is still accepted as an alias). "model" is only a label in the manifests.
    "provider": "handoff",
    "model": "ai-assistant",
    # Error-retry loop: max apply attempts per unit before a unit is marked
    # needs_human. On a failed apply, the database error is fed back to the assistant
    # (via a remediation prompt) and the unit is re-converted and re-applied,
    # up to this many attempts. Minimizes human-in-the-loop.
    "max_retries": 3,
    # Tables with <= this many rows are eligible to be batched into a shared
    # prompt to reduce conversion round-trips.
    "batch_row_threshold": 100000,
    # Maximum object-units grouped into a single batch prompt.
    "batch_max_units": 5,
}


def llm_config(mig_cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    cfg = dict(DEFAULT_LLM)
    if mig_cfg is None:
        mig_cfg = load_migration_config()
    user_llm = mig_cfg.get("llm") or {}
    if isinstance(user_llm, dict):
        cfg.update({k: v for k, v in user_llm.items() if v is not None})
    return cfg


def migrations_root() -> Path:
    """Root directory that holds per-project run workspaces.

    Defaults to ``<repo>/migrations`` but can be redirected anywhere with the
    ``DBMIG_MIGRATIONS_DIR`` env var — point it outside the repo for fully
    isolated test runs that can be deleted without touching the project folder.
    """
    override = os.environ.get("DBMIG_MIGRATIONS_DIR")
    if override:
        return Path(override).expanduser()
    return find_repo_root() / "migrations"


def workspace_dir(project: str) -> Path:
    """Per-project run workspace (created on demand by callers). Honors
    DBMIG_MIGRATIONS_DIR for out-of-repo, easily-cleaned-up test runs."""
    return migrations_root() / project


def resolve_target_schema(args) -> str:
    """Target schema (PostgreSQL) / database (MySQL) for ``args.schema``.

    Precedence: ``--target-schema`` on the command line, else ``scope.target_schemas``
    in migration-config.yaml, else the ``target_schema`` recorded by ``import-dms-sc`` in
    ``01-assessment/dms-sc-map-<SCHEMA>.json`` (AWS DMS SC names it
    ``<database>_<schema>``, e.g. ``adventureworks_person``), else the source schema
    lower-cased (the framework's own convention).
    """
    explicit = (getattr(args, "target_schema", None) or "").strip()
    if explicit:
        return explicit.lower()
    schema = getattr(args, "schema", "") or ""
    return target_schema_for(schema, getattr(args, "project", None))


def target_schema_for(schema: str, project: Optional[str] = None) -> str:
    """Target schema for a source schema, without a command-line override."""
    mapped = target_schema_map().get((schema or "").upper())
    if mapped:
        return mapped.lower()
    if project:
        p = workspace_dir(project) / "01-assessment" / f"dms-sc-map-{schema.upper()}.json"
        if p.exists():
            try:
                ts = (json.loads(p.read_text()).get("target_schema") or "").strip()
                if ts:
                    return ts.lower()
            except (OSError, ValueError):
                pass
    return schema.lower()


_PROJECT_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def sanitize_project(name: Optional[str]) -> str:
    """Normalize an arbitrary project label into a safe single-segment folder name.

    Rather than rejecting odd input, it repairs it: drops quotes/apostrophes, turns
    whitespace into dashes, replaces any other filesystem-unsafe character with a
    dash, collapses repeats, and trims leading/trailing separators. Path separators
    become dashes and leading dots are trimmed, so the result is always a single,
    traversal-safe segment. Falls back to ``default`` if nothing usable remains.
    Example: ``"my's test run"`` -> ``"mys-test-run"``.
    """
    s = (name or "").strip()
    for q in ("'", '"', "`"):
        s = s.replace(q, "")               # omit quotes/apostrophes
    s = re.sub(r"\s+", "-", s)              # whitespace -> dash
    s = _PROJECT_UNSAFE_RE.sub("-", s)      # any other unsafe char -> dash
    s = re.sub(r"-{2,}", "-", s).strip("-._")
    if not s or set(s) <= {"."}:            # empty or all-dots -> not usable
        return "default"
    return s


def resolve_project(cli_value: Optional[str]) -> str:
    """Effective project name: the CLI ``--project`` if given, else the
    ``project:`` key in migration-config.yaml, else ``default`` — then sanitized to
    a safe folder name via :func:`sanitize_project`."""
    raw = (cli_value or "").strip()
    if not raw:
        try:
            raw = str((load_migration_config().get("project") or "")).strip()
        except Exception:
            raw = ""
    return sanitize_project(raw or "default")


def manifest_file(base: str, schema: Optional[str]) -> str:
    """Manifest filename, scoped by schema so one project can hold multiple
    schemas. ``base`` is ``manifest`` / ``code-manifest`` / ``test-manifest``."""
    if schema:
        return f"{base}-{schema.upper()}.yaml"
    return f"{base}.yaml"


def resolve_manifest(ws: Path, base: str, schema: Optional[str],
                     *, for_write: bool = False) -> Path:
    """Resolve a (schema-scoped) manifest path under workspace ``ws``.

    Writes always use the schema-scoped name (``manifest-<SCHEMA>.yaml``) so two
    schemas in the same project don't overwrite each other. Reads prefer the
    scoped name but fall back to the legacy unscoped ``manifest.yaml`` if only
    that exists — keeping older single-schema runs working.
    """
    scoped = ws / manifest_file(base, schema)
    legacy = ws / f"{base}.yaml"
    if for_write or not schema:
        return scoped if schema else legacy
    if scoped.exists():
        return scoped
    return legacy if legacy.exists() else scoped


# ---- engine pair resolution ----------------------------------------------

def normalize_engine(engine: Optional[str]) -> str:
    e = (engine or "").strip().lower()
    if e in ("postgres", "aurora-postgresql"):
        return "postgresql"
    if e in ("aurora-mysql", "mariadb"):
        return "mysql"
    if e in ("mssql", "sql-server", "sql_server", "sql server"):
        return "sqlserver"
    return e or ""


def active_pair() -> str:
    """Return the active engine pair id, e.g. 'oracle-to-postgresql' or
    'oracle-to-mysql', derived from the connections file. Falls back to
    oracle-to-postgresql if connections can't be read."""
    try:
        raw = load_connections()
    except Exception:
        return "oracle-to-postgresql"
    src = normalize_engine((raw.get("source") or {}).get("engine")) or "oracle"
    tgt = normalize_engine((raw.get("target") or {}).get("engine")) or "postgresql"
    return f"{src}-to-{tgt}"


def target_version() -> str:
    """The target engine version declared in the connections file (``target.version``,
    e.g. ``17.7`` or ``8.4``), or '' when it is not set or the file can't be read."""
    try:
        raw = load_connections()
    except Exception:
        return ""
    return str((raw.get("target") or {}).get("version") or "").strip()
