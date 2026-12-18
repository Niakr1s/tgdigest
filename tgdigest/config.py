"""Configuration loading: TOML file with environment-variable overrides."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


class ConfigError(Exception):
    """Raised for missing/invalid configuration. The CLI maps this to exit code 2."""


@dataclass(frozen=True)
class TelegramSettings:
    api_id: int = 0
    api_hash: str = ""
    session: Path = Path("tgdigest.session")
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
    max_tokens: int = 1600
    timeout_seconds: float = 180.0


@dataclass(frozen=True)
class DigestSettings:
    posts_per_chunk: int = 25
    max_chunk_chars: int = 14_000
    per_post_char_limit: int = 2_500
    fetch_limit: int = 200


@dataclass(frozen=True)
class PathSettings:
    db: Path = Path("tgdigest.db")
    out_dir: Path = Path("out")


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
    value = section.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"config [{section_name}].{key}: expected a non-empty string path")
    return Path(value)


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


def load_settings(path: str | Path | None = None) -> Settings:
    """Load config from *path* (or $TGDIGEST_CONFIG, or ./config.toml)."""
    if path is None:
        path = os.environ.get("TGDIGEST_CONFIG") or "config.toml"
    config_path = Path(path)
    if not config_path.is_file():
        raise ConfigError(
            f"config file not found: {config_path} — copy config.example.toml to "
            f"config.toml (or set TGDIGEST_CONFIG / pass --config)"
        )

    with open(config_path, "rb") as fh:
        data = tomllib.load(fh)

    tg = _section(data, "telegram")
    llm = _section(data, "llm")
    dig = _section(data, "digest")
    paths = _section(data, "paths")

    # Plain values first so environment overrides can be applied uniformly.
    api_id = _get_int(tg, "api_id", 0, "telegram")
    api_hash = _get_str(tg, "api_hash", "", "telegram")
    base_url = _get_str(llm, "base_url", LLMSettings.base_url, "llm")
    model = _get_str(llm, "model", LLMSettings.model, "llm")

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

    return Settings(
        telegram=TelegramSettings(
            api_id=api_id,
            api_hash=api_hash,
            session=_get_path(paths, "session", Path("tgdigest.session"), "paths"),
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
            posts_per_chunk=_get_int(dig, "posts_per_chunk", DigestSettings.posts_per_chunk, "digest"),
            max_chunk_chars=_get_int(dig, "max_chunk_chars", DigestSettings.max_chunk_chars, "digest"),
            per_post_char_limit=_get_int(
                dig, "per_post_char_limit", DigestSettings.per_post_char_limit, "digest"
            ),
            fetch_limit=_get_int(dig, "fetch_limit", DigestSettings.fetch_limit, "digest"),
        ),
        paths=PathSettings(
            db=_get_path(paths, "db", Path("tgdigest.db"), "paths"),
            out_dir=_get_path(paths, "out_dir", Path("out"), "paths"),
        ),
        config_path=config_path,
    )
