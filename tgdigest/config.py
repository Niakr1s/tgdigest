"""Configuration loading: XDG-aware discovery, TOML parsing, env-var overrides.

Config-file discovery order: $TGDIGEST_CONFIG > ./config.toml in the working directory
(project-local override) > ~/.config/tgdigest/config.toml (XDG default). Since v0.57 there is no
--config flag anywhere on the CLI — the environment variable is the explicit-path route; load_settings'
optional *path* argument is a programmatic hook for tests/tools only, never user-facing. Telegram API
credentials never live in the config file: they come from a credentials file ([paths].credentials,
default ~/.config/tgdigest/credentials.toml), with TGDIGEST_API_ID / TGDIGEST_API_HASH taking
precedence. State defaults to the XDG data dir (~/.local/share/tgdigest/) and is kept owner-only;
the [paths] keys themselves are overridable by environment too — TGDIGEST_DB, TGDIGEST_OUT_DIR,
TGDIGEST_SESSION and TGDIGEST_CREDENTIALS beat the config file (empty value = not set).
"""

from __future__ import annotations

import os
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


class ConfigError(Exception):
    """Raised for missing/invalid configuration. The CLI maps this to exit code 2."""


def xdg_config_home() -> Path:
    """$XDG_CONFIG_HOME when set, else ~/.config (XDG Base Directory Specification)."""
    v = os.environ.get("XDG_CONFIG_HOME")
    return Path(v) if v else Path.home() / ".config"


def xdg_data_home() -> Path:
    """$XDG_DATA_HOME when set, else ~/.local/share."""
    v = os.environ.get("XDG_DATA_HOME")
    return Path(v) if v else Path.home() / ".local" / "share"


def _default_data_dir() -> Path:
    """Where the SQLite store and the Telegram session live unless [paths] says otherwise."""
    return xdg_data_home() / "tgdigest"


@dataclass(frozen=True)
class TelegramSettings:
    api_id: int = 0
    api_hash: str = ""
    # The session file holds the account authorization key — owner-only, XDG data dir by default.
    session: Path = field(default_factory=lambda: _default_data_dir() / "tgdigest.session")
    # Telethon proxy tuple (scheme, host, port, rdns, username, password), or None
    proxy: tuple | None = None

    @property
    def configured(self) -> bool:
        return self.api_id > 0 and bool(self.api_hash.strip())


@dataclass(frozen=True)
class LLMSettings:
    base_url: str = "http://localhost:8080/v1"
    model: str = "local-model"
    temperature: float = 0.2
    max_tokens: int = 0          # 0 = unlimited (omitted from the request; server decides)
    timeout_seconds: float = 180.0


@dataclass(frozen=True)
class DigestSettings:
    per_post_char_limit: int = 0  # 0 = off; >0 truncates unusually long posts before sending
    fetch_limit: int = 200        # caps how many new posts a single digest prompt can cover
    context_min: int = 5          # pre-window context floor: at least this many stored text posts
    #                              before the window (never summarized/cited, never in the tail)
    context_max: int = 30         # pre-window context ceiling; actual depth = clamp(in-range
    #                              text posts, context_min, context_max); 0 disables context
    language: str = "auto"        # summarizer output language: "auto" (majority of posts) or any natural-language name ("russian", ...)


@dataclass(frozen=True)
class PathSettings:
    # XDG defaults, each overridable via [paths] in the config file. The session path lives on
    # TelegramSettings (a Telegram concern) but shares the same data-dir default.
    db: Path = field(default_factory=lambda: _default_data_dir() / "tgdigest.db")
    out_dir: Path = Path("out")  # digest artifacts — user content, cwd-relative by design
    credentials: Path = field(
        default_factory=lambda: xdg_config_home() / "tgdigest" / "credentials.toml"
    )


@dataclass(frozen=True)
class Settings:
    telegram: TelegramSettings = field(default_factory=TelegramSettings)
    llm: LLMSettings = field(default_factory=LLMSettings)
    digest: DigestSettings = field(default_factory=DigestSettings)
    paths: PathSettings = field(default_factory=PathSettings)
    config_path: Path | None = None


def _section(data: dict, name: str) -> dict:
    value = data.get(name) or {}
    if not isinstance(value, dict):
        raise ConfigError(f"config [{name}] must be a table")
    return value


def _get_int(section: dict, key: str, default: int, section_name: str) -> int:
    try:
        return int(section.get(key, default))
    except (TypeError, ValueError):
        raise ConfigError(f"config [{section_name}].{key}: expected an integer") from None


def _non_negative_int(section: dict, key: str, default: int, section_name: str) -> int:
    """_get_int plus a >= 0 guard (0 means off/disabled for its key)."""
    value = _get_int(section, key, default, section_name)
    if value < 0:
        raise ConfigError(f"config [{section_name}].{key}: must be >= 0, got {value}")
    return value


def _context_bound(section: dict, key: str, default: int, section_name: str) -> int:
    """One context bound (context_min/context_max): non-negative int, and the retired
    [digest].context_posts key is a migration error — silently ignoring it would quietly
    revert an old config to the new defaults."""
    if "context_posts" in section:
        raise ConfigError(
            "[digest].context_posts was replaced by [digest].context_min / [digest].context_max "
            f"(defaults {DigestSettings.context_min}/{DigestSettings.context_max}) — "
            "set those instead"
        )
    return _non_negative_int(section, key, default, section_name)


def _get_float(section: dict, key: str, default: float, section_name: str) -> float:
    try:
        return float(section.get(key, default))
    except (TypeError, ValueError):
        raise ConfigError(f"config [{section_name}].{key}: expected a number") from None


def _get_str(section: dict, key: str, default: str, section_name: str) -> str:
    value = section.get(key, default)
    if not isinstance(value, str):
        raise ConfigError(f"config [{section_name}].{key}: expected a string")
    return value


def _get_path(section: dict, key: str, default: Path, section_name: str) -> Path:
    if key not in section:
        return default  # every [paths] key is optional; the XDG/cwd defaults apply
    value = section[key]
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"config [{section_name}].{key}: expected a non-empty string path")
    return Path(value).expanduser()  # "~/.local/share/..." in a config file does what it looks like


def _env_path(env_name: str, base: Path) -> Path:
    """Env override for one [paths] key (v0.49): the TGDIGEST_* variable beats the config file.

    Truthy check like the other overrides — an explicitly-empty value means "not set" and the
    config-file/default path applies — and ~ expands exactly like a config-file path does; a
    relative value stays cwd-relative, same semantics as writing it in the file."""
    v = os.environ.get(env_name)
    return Path(v).expanduser() if v else base


_PROXY_SCHEMES = ("socks5", "socks4", "http")


def parse_proxy(url: str) -> tuple | None:
    """Parse 'scheme://[user:pass@]host:port' into a Telethon proxy tuple.

    Returns None for an empty/unset value. Tuple order matches Telethon's
    (proxy_type, addr, port, rdns, username, password); rdns=True resolves the
    destination DNS at the proxy side.
    """
    from urllib.parse import unquote, urlsplit

    if not url or not url.strip():
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        raise ConfigError(f"proxy setting: cannot parse {url!r}") from None

    scheme = (parts.scheme or "").lower()
    if scheme not in _PROXY_SCHEMES:
        detail = f" unsupported scheme {scheme!r}" if scheme else ""
        raise ConfigError(
            f"proxy setting{detail}: use socks5://host:port, socks4://... or http://..."
            " (optional user:pass@ prefix)"
        )
    host = parts.hostname
    if not host:
        raise ConfigError("proxy setting: missing host — e.g. socks5://127.0.0.1:1080")
    try:
        port = parts.port
    except ValueError:
        raise ConfigError(f"proxy setting: invalid port in {url!r}") from None
    if port is None:
        raise ConfigError("proxy setting: missing port — e.g. socks5://127.0.0.1:1080")

    username = unquote(parts.username) if parts.username else None
    password = unquote(parts.password) if parts.password else None
    return (scheme, host, int(port), True, username, password)


def _read_credentials(path: Path) -> tuple[int, str]:
    """Load api_id/api_hash from the credentials file; a missing file is fine (env may supply).

    Keeping these out of config.toml is deliberate: the config file is shareable, dotfile-safe
    material, while api_id/api_hash are client secrets — they belong in their own owner-only
    file or environment variables (which take precedence over anything read here).
    """
    if not path.is_file():
        return 0, ""
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except (tomllib.TOMLDecodeError, OSError) as exc:
        raise ConfigError(f"cannot read credentials file {path}: {exc}") from None
    table = data.get("telegram") or {}
    if not isinstance(table, dict):
        raise ConfigError(f"{path}: [telegram] must be a table")
    try:
        api_id = int(table.get("api_id", 0))
    except (TypeError, ValueError):
        raise ConfigError(f"{path}: [telegram].api_id must be an integer") from None
    api_hash = table.get("api_hash", "")
    if not isinstance(api_hash, str):
        raise ConfigError(f"{path}: [telegram].api_hash must be a string")
    try:
        loose = path.stat().st_mode & 0o077
    except OSError:
        loose = 0
    if loose:  # warn about loose perms but never chmod the user's own file
        print(
            f"warning: credentials file {path} is readable by group/others — run: chmod 600 {path}",
            file=sys.stderr,
        )
    return api_id, api_hash


def load_settings(path: str | Path | None = None) -> Settings:
    """Load config from *path* (PROGRAMMATIC hook only — never a CLI surface since v0.57 killed the
    --config flag), else $TGDIGEST_CONFIG, else ./config.toml in the working directory (project-local
    override), else ~/.config/tgdigest/config.toml."""
    if path is not None:
        config_path = Path(path)
        if not config_path.is_file():
            raise ConfigError(
                f"config file not found: {config_path} — copy config.example.toml to it, "
                "or unset the explicit path to use discovery ($TGDIGEST_CONFIG / ./config.toml / XDG)"
            )
    else:
        env_cfg = os.environ.get("TGDIGEST_CONFIG")
        if env_cfg:
            config_path = Path(env_cfg)
            if not config_path.is_file():
                raise ConfigError(
                    f"config file not found: {config_path} — TGDIGEST_CONFIG points here; "
                    "copy config.example.toml there or unset the variable"
                )
        elif Path("config.toml").is_file():
            config_path = Path("config.toml")  # project-local override, kept for repo usage
        else:
            config_path = xdg_config_home() / "tgdigest" / "config.toml"
            if not config_path.is_file():
                raise ConfigError(
                    f"no config file found — looked for ./config.toml and {config_path}; copy "
                    f"config.example.toml to {config_path} or set TGDIGEST_CONFIG"
                )

    with open(config_path, "rb") as fh:
        data = tomllib.load(fh)

    tg = _section(data, "telegram")
    llm = _section(data, "llm")
    dig = _section(data, "digest")
    paths = _section(data, "paths")

    # Credentials never come from the config file anymore — a leftover [telegram].api_id is a
    # migration error, not a silent fallback (one source of truth per run).
    pdefaults = PathSettings()
    # TGDIGEST_CREDENTIALS redirects WHICH file gets read (and is named in the leftover-api_id error),
    # so it must be applied before both checks below.
    creds_path = _env_path("TGDIGEST_CREDENTIALS", _get_path(paths, "credentials", pdefaults.credentials, "paths"))
    if "api_id" in tg or "api_hash" in tg:
        raise ConfigError(
            "[telegram].api_id / [telegram].api_hash no longer live in the config file — move them "
            f"to {creds_path} under a [telegram] table, or export TGDIGEST_API_ID / TGDIGEST_API_HASH"
        )
    api_id, api_hash = _read_credentials(creds_path)

    # Plain values first so environment overrides can be applied uniformly.
    base_url = _get_str(llm, "base_url", LLMSettings.base_url, "llm")
    model = _get_str(llm, "model", LLMSettings.model, "llm")
    fetch_limit = _get_int(dig, "fetch_limit", DigestSettings.fetch_limit, "digest")

    env_api_id = os.environ.get("TGDIGEST_API_ID")
    if env_api_id:
        try:
            api_id = int(env_api_id)
        except ValueError:
            raise ConfigError("TGDIGEST_API_ID must be an integer") from None
    if os.environ.get("TGDIGEST_API_HASH"):
        api_hash = os.environ["TGDIGEST_API_HASH"]
    if os.environ.get("TGDIGEST_LLM_BASE_URL"):
        base_url = os.environ["TGDIGEST_LLM_BASE_URL"]
    if os.environ.get("TGDIGEST_MODEL"):
        model = os.environ["TGDIGEST_MODEL"]

    # v0.45: the ONE window-depth knob — env beats [digest].fetch_limit for every consumer
    # (sub's first import, telegram fetch, update's empty-bookmark bootstrap); 0 = unlimited.
    # Truthy check like the other overrides: an explicitly-empty value means "not set".
    env_fetch_limit = os.environ.get("TGDIGEST_FETCH_LIMIT")
    if env_fetch_limit:
        try:
            fetch_limit = int(env_fetch_limit)
        except ValueError:
            raise ConfigError(
                f"TGDIGEST_FETCH_LIMIT must be an integer (posts per window; 0 = unlimited), "
                f"got {env_fetch_limit!r}"
            ) from None
        if fetch_limit < 0:
            raise ConfigError(f"TGDIGEST_FETCH_LIMIT must be >= 0 (0 = unlimited window), got {fetch_limit}")

    context_min = _context_bound(dig, "context_min", DigestSettings.context_min, "digest")
    context_max = _context_bound(dig, "context_max", DigestSettings.context_max, "digest")
    if context_max > 0 and context_min > context_max:  # max == 0 disables context outright
        raise ConfigError(
            f"config [digest].context_min ({context_min}) must be <= [digest].context_max ({context_max})"
        )

    return Settings(
        telegram=TelegramSettings(
            api_id=api_id,
            api_hash=api_hash,
            session=_env_path("TGDIGEST_SESSION", _get_path(paths, "session", _default_data_dir() / "tgdigest.session", "paths")),
            proxy=parse_proxy(os.environ.get("TGDIGEST_PROXY") or _get_str(tg, "proxy", "", "telegram")),
        ),
        llm=LLMSettings(
            base_url=base_url,
            model=model,
            temperature=_get_float(llm, "temperature", LLMSettings.temperature, "llm"),
            max_tokens=_get_int(llm, "max_tokens", LLMSettings.max_tokens, "llm"),
            timeout_seconds=_get_float(
                llm, "timeout_seconds", LLMSettings.timeout_seconds, "llm"
            ),
        ),
        digest=DigestSettings(
            per_post_char_limit=_get_int(
                dig, "per_post_char_limit", DigestSettings.per_post_char_limit, "digest"
            ),
            context_min=context_min,
            context_max=context_max,
            fetch_limit=fetch_limit,   # [digest].fetch_limit; TGDIGEST_FETCH_LIMIT env override (env wins)
            # free-form natural-language name; blank/whitespace falls back to the default ("auto")
            language=(_get_str(dig, "language", DigestSettings.language, "digest").strip()
                      or DigestSettings.language),
        ),
        paths=PathSettings(
            db=_env_path("TGDIGEST_DB", _get_path(paths, "db", pdefaults.db, "paths")),
            out_dir=_env_path("TGDIGEST_OUT_DIR", _get_path(paths, "out_dir", pdefaults.out_dir, "paths")),
            credentials=creds_path,
        ),
        config_path=config_path,
    )
