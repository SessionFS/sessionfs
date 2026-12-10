"""Runner configuration: ``~/.sessionfs/runner.toml`` plus environment.

The file (0600) holds the enrolled runner id, its name, the project ids it was
enrolled for, the poll interval and the per-project repository source map. The
model API key is never written to the file: it comes from ``SFS_RUNNER_API_KEY``
or the provider's usual environment variable.
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sessionfs.runner.workspace import https_has_userinfo

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - Python 3.10
    import tomli as tomllib

DEFAULT_INTERVAL = 15.0
MIN_INTERVAL = 2.0
MAX_INTERVAL = 3600.0
DEFAULT_MODEL = "claude-sonnet-5-5"

_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


class RunnerConfigError(ValueError):
    """The runner configuration is missing something or invalid."""


def config_path() -> Path:
    override = os.environ.get("SFS_RUNNER_CONFIG")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".sessionfs" / "runner.toml"


@dataclass
class RunnerConfig:
    runner_id: str | None = None
    name: str | None = None
    project_ids: list[str] = field(default_factory=list)
    interval: float = DEFAULT_INTERVAL
    repos: dict[str, str] = field(default_factory=dict)
    # File fallbacks for the model settings (environment wins).
    model: str | None = None
    provider: str | None = None
    base_url: str | None = None


@dataclass(frozen=True)
class ModelSettings:
    model: str
    provider: str | None
    base_url: str | None
    api_key: str


def load_config(path: Path | None = None) -> RunnerConfig:
    path = path or config_path()
    if not path.exists():
        return RunnerConfig()
    try:
        with path.open("rb") as f:
            raw = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RunnerConfigError(f"Could not read {path}: {exc}") from exc
    def _table(key: str) -> dict[str, Any]:
        value = raw.get(key)
        return value if isinstance(value, dict) else {}

    runner = _table("runner")
    model = _table("model")
    repos_raw = _table("repos")
    cfg = RunnerConfig()
    if isinstance(runner.get("id"), str) and runner["id"]:
        cfg.runner_id = runner["id"]
    if isinstance(runner.get("name"), str) and runner["name"]:
        cfg.name = runner["name"]
    pids = runner.get("project_ids")
    if isinstance(pids, list):
        cfg.project_ids = [p for p in pids if isinstance(p, str) and p]
    interval = runner.get("interval")
    if isinstance(interval, (int, float)) and not isinstance(interval, bool):
        cfg.interval = clamp_interval(float(interval))
    for key in ("model", "provider", "base_url"):
        value = model.get(key)
        if isinstance(value, str) and value:
            setattr(cfg, key, value)
    cfg.repos = {
        k: v for k, v in repos_raw.items() if isinstance(k, str) and isinstance(v, str) and v
    }
    return cfg


def clamp_interval(value: float) -> float:
    return max(MIN_INTERVAL, min(MAX_INTERVAL, value))


def _toml_string(value: str) -> str:
    # JSON string syntax is valid TOML basic-string syntax (DEL escaped).
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def render_config(cfg: RunnerConfig) -> str:
    lines = ["# SessionFS review runner. Written by `sfs runner`.", "", "[runner]"]
    if cfg.runner_id:
        lines.append(f"id = {_toml_string(cfg.runner_id)}")
    if cfg.name:
        lines.append(f"name = {_toml_string(cfg.name)}")
    lines.append(
        "project_ids = [" + ", ".join(_toml_string(p) for p in cfg.project_ids) + "]"
    )
    lines.append(f"interval = {float(cfg.interval)!r}")
    model_lines = [
        f"{key} = {_toml_string(getattr(cfg, key))}"
        for key in ("model", "provider", "base_url")
        if getattr(cfg, key)
    ]
    if model_lines:
        lines += ["", "[model]", *model_lines]
    lines += ["", "[repos]"]
    for pid in sorted(cfg.repos):
        lines.append(f"{_toml_string(pid)} = {_toml_string(cfg.repos[pid])}")
    return "\n".join(lines) + "\n"


def save_config(cfg: RunnerConfig, path: Path | None = None) -> Path:
    """Write the config with 0600 applied at creation (atomic rename)."""
    path = path or config_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(render_config(cfg))
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path


def validate_project_id(project_id: str) -> str:
    project_id = project_id.strip()
    if not _PROJECT_ID_RE.match(project_id):
        raise RunnerConfigError(f"Invalid project id: {project_id!r}")
    return project_id


def validate_source(source: str) -> str:
    """A repository source is an https:// URL or an existing local path.

    Other transports (ssh, git://, ext::, file:// with options) are refused:
    ssh would reach for inherited agent credentials and the rest are either
    unauthenticated or able to run commands."""
    source = source.strip()
    if not source:
        raise RunnerConfigError("Repository source is empty")
    if source.startswith("https://"):
        if any(c in source for c in "\n\r\t ") or len(source) > 2048:
            raise RunnerConfigError("Invalid repository URL")
        if https_has_userinfo(source):
            raise RunnerConfigError(
                "Repository URL must not contain a user name or token "
                "(user:token@); set SFS_RUNNER_GIT_TOKEN instead"
            )
        return source
    if "://" in source or "::" in source or source.startswith("-"):
        raise RunnerConfigError(
            "Repository source must be an https:// URL or a local path"
        )
    path = Path(source).expanduser().resolve()
    if not path.exists():
        raise RunnerConfigError(f"Local repository not found: {path}")
    return str(path)


def resolve_model_settings(cfg: RunnerConfig | None = None) -> ModelSettings:
    """Model, provider, base URL and API key: environment first, then file."""
    cfg = cfg or RunnerConfig()
    model = os.environ.get("SFS_RUNNER_MODEL") or cfg.model or DEFAULT_MODEL
    provider = os.environ.get("SFS_RUNNER_PROVIDER") or cfg.provider or None
    base_url = os.environ.get("SFS_RUNNER_BASE_URL") or cfg.base_url or None
    api_key = os.environ.get("SFS_RUNNER_API_KEY") or ""
    if not api_key:
        from sessionfs.judge.provider_registry import get_provider
        from sessionfs.judge.providers import _detect_provider

        pid = (provider or _detect_provider(model)).lower()
        prof = get_provider(pid)
        for var in prof.env_vars if prof else ():
            if os.environ.get(var):
                api_key = os.environ[var]
                break
    if not api_key and not base_url:
        raise RunnerConfigError(
            "No model API key: set SFS_RUNNER_API_KEY or the provider's key variable"
        )
    return ModelSettings(model=model, provider=provider, base_url=base_url, api_key=api_key)
