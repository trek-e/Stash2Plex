"""Provider configuration using pydantic-settings with env var and YAML file support.

Env vars (S2P_ prefix) take precedence over YAML config file values.
Required: S2P_STASH_URL, S2P_STASH_API_KEY — missing either causes an immediate exit.
"""

from __future__ import annotations

import json
import logging
import sys
from functools import lru_cache
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit, urlunsplit

import pydantic
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, PydanticBaseSettingsSource, SettingsConfigDict

logger = logging.getLogger(__name__)

_YAML_CONFIG_PATH = "/config/provider.yml"

try:
    from pydantic_settings import YamlConfigSettingsSource as _YamlSource

    _yaml_available = True
except ImportError:
    _yaml_available = False


class ProviderSettings(BaseSettings):
    """Stash2Plex provider configuration.

    Precedence (highest to lowest):
    1. S2P_-prefixed environment variables
    2. YAML config file at /config/provider.yml
    3. Defaults defined below
    """

    model_config = SettingsConfigDict(
        env_prefix="S2P_",
        yaml_file=_YAML_CONFIG_PATH,
        yaml_file_encoding="utf-8",
    )

    # Required — no defaults; validation will fail and cause a clean exit
    stash_url: str
    stash_api_key: str

    # Optional with sensible defaults
    host: str = "127.0.0.1"
    provider_port: int = 9090
    public_url: str = ""
    api_key: str = ""  # Empty = auth disabled (local dev)
    log_level: str = "info"
    collection_source: Literal["studio", "groups", "none"] = "studio"
    plex_library_roots: Annotated[list[str], NoDecode] = Field(default_factory=list)
    path_rules: list[dict[str, Any]] = Field(default_factory=list)
    cache_dir: str = "/cache"
    cache_ttl_seconds: int = 300
    max_concurrent_stash_requests: int = 8
    stash_timeout_seconds: float = 10.0
    gap_history_limit: int = 500
    plex_url: str = ""  # Optional, pull-only
    plex_token: str = ""  # Optional, pull-only

    @field_validator("stash_url", mode="before")
    @classmethod
    def _normalize_stash_url(cls, value: Any) -> Any:
        """Normalize wildcard bind addresses (0.0.0.0 / ::) to 127.0.0.1 and strip trailing '/'."""
        if not isinstance(value, str):
            return value
        cleaned = value.strip().rstrip("/")
        if not cleaned:
            return cleaned

        parts = urlsplit(cleaned)
        if parts.scheme and parts.netloc:
            if parts.hostname in ("0.0.0.0", "::"):
                userinfo = ""
                if parts.username is not None:
                    userinfo = parts.username
                    if parts.password is not None:
                        userinfo += f":{parts.password}"
                    userinfo += "@"
                port = f":{parts.port}" if parts.port is not None else ""
                netloc = f"{userinfo}127.0.0.1{port}"
                path = parts.path.rstrip("/")
                return urlunsplit((parts.scheme, netloc, path, parts.query, parts.fragment)).rstrip("/")
            return cleaned

        if cleaned.startswith("0.0.0.0"):
            cleaned = "127.0.0.1" + cleaned[len("0.0.0.0") :]
        elif cleaned.startswith("[::]"):
            cleaned = "127.0.0.1" + cleaned[len("[::]") :]
        elif cleaned.startswith("::"):
            cleaned = "127.0.0.1" + cleaned[len("::") :]
        return cleaned.rstrip("/")

    @field_validator("plex_library_roots", mode="before")
    @classmethod
    def _parse_plex_library_roots(cls, value: Any) -> list[str]:
        """Parse plex_library_roots from a comma-separated string, JSON list, or list."""
        if value is None or value == "":
            return []
        if isinstance(value, str):
            stripped = value.strip()
            if stripped.startswith("["):
                try:
                    parsed = json.loads(stripped)
                    if isinstance(parsed, list):
                        return [str(item).strip() for item in parsed if str(item).strip()]
                except json.JSONDecodeError:
                    pass
            return [item.strip() for item in stripped.split(",") if item.strip()]
        if isinstance(value, (list, tuple, set)):
            return [str(item).strip() for item in value if str(item).strip()]
        raise ValueError("plex_library_roots must be a list of strings or a comma-separated string")

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Return sources in priority order: env > YAML > init (defaults)."""
        if _yaml_available:
            try:
                yaml_source = _YamlSource(settings_cls)
                return (env_settings, yaml_source, init_settings)
            except Exception:
                # YAML source failed to initialise — fall through to env-only
                logger.debug("YAML config source unavailable; using env vars only")
        return (env_settings, init_settings)


@lru_cache(maxsize=1)
def get_settings() -> ProviderSettings:
    """Return the cached ProviderSettings instance.

    Exits with a helpful error message if required settings are missing.
    """
    try:
        return ProviderSettings()
    except pydantic.ValidationError as exc:
        missing: list[str] = []
        for error in exc.errors():
            if error.get("type") == "missing":
                loc = error.get("loc", ())
                if loc:
                    # Convert field name to env var name
                    field = str(loc[0])
                    missing.append(f"S2P_{field.upper()}")

        if missing:
            names = ", ".join(missing)
            print(
                f"\nMissing required configuration: {names}\n"
                f"Set these as environment variables or add them to {_YAML_CONFIG_PATH}\n"
                f"Example:\n"
                f"  export S2P_STASH_URL=http://localhost:9898\n"
                f"  export S2P_STASH_API_KEY=your-api-key\n",
                file=sys.stderr,
            )
        else:
            print(
                f"\nConfiguration error:\n{exc}\n",
                file=sys.stderr,
            )
        sys.exit(1)
