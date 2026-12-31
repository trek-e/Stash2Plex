"""
Configuration validation for Stash2Plex.

Provides pydantic v2 models for validating plugin configuration
with fail-fast behavior and sensible defaults.
"""

from pydantic import BaseModel, Field, field_validator, ValidationError, AliasChoices
from typing import Optional

from shared.log import create_logger
_, log_debug, log_info, log_warn, _ = create_logger("Config")

# Bounds for the Plex request timeouts. Values arriving from the Stash UI are
# clamped to this range rather than rejected: the setting is a free-form number
# box, and refusing to start is a worse outcome than a sane ceiling.
CONNECT_TIMEOUT_MIN, CONNECT_TIMEOUT_MAX = 1.0, 30.0
READ_TIMEOUT_MIN, READ_TIMEOUT_MAX = 5.0, 120.0


class Stash2PlexConfig(BaseModel):
    """
    Stash2Plex plugin configuration with validation.

    Required:
        plex_url: Plex server URL (e.g., http://192.168.1.100:32400)
        plex_token: Plex authentication token

    Optional tunables:
        enabled: Master on/off switch (default: True)
        max_retries: Retry attempts before DLQ (default: 5, range: 1-20)
        poll_interval: Worker poll interval in seconds (default: 1.0, range: 0.1-60.0)
        strict_mode: If True, reject invalid metadata; if False, sanitize and continue (default: False)
        plex_connect_timeout: Connection timeout in seconds (default: 5.0, range: 1.0-30.0).
            Accepts the `connect_timeout` name Stash2Plex.yml exposes in the Stash UI.
        plex_read_timeout: Read timeout in seconds (default: 30.0, range: 5.0-120.0).
            Accepts the `read_timeout` name Stash2Plex.yml exposes in the Stash UI.
        dlq_retention_days: Days to retain failed jobs in DLQ (default: 30, range: 1-365)
    """

    # Required fields
    plex_url: str
    plex_token: str = Field(repr=False)

    # Optional tunables with defaults
    enabled: bool = True
    max_retries: int = Field(default=5, ge=1, le=20)
    poll_interval: float = Field(default=1.0, ge=0.1, le=60.0)
    strict_mode: bool = False

    # Plex connection timeouts (in seconds).
    # `connect_timeout`/`read_timeout` are the names declared in Stash2Plex.yml,
    # i.e. the names Stash persists and hands back to the plugin.
    plex_connect_timeout: float = Field(
        default=5.0,
        ge=CONNECT_TIMEOUT_MIN,
        le=CONNECT_TIMEOUT_MAX,
        validation_alias=AliasChoices('plex_connect_timeout', 'connect_timeout'),
    )
    plex_read_timeout: float = Field(
        default=30.0,
        ge=READ_TIMEOUT_MIN,
        le=READ_TIMEOUT_MAX,
        validation_alias=AliasChoices('plex_read_timeout', 'read_timeout'),
    )

    # DLQ settings
    dlq_retention_days: int = Field(default=30, ge=1, le=365)

    # Plex library to sync (e.g., "Adult", "Movies", or "Adult, Movies, TV Shows")
    plex_library: Optional[str] = Field(
        default=None,
        description="Plex library name(s) to sync. Comma-separated for multiple. If not set, searches all libraries (slow)."
    )

    @property
    def plex_libraries(self) -> list[str]:
        """Parse plex_library into a list of library names.

        Returns:
            List of library names (empty list means "search all").
            Single name: "Adult" -> ["Adult"]
            Multiple: "Adult, Movies, TV Shows" -> ["Adult", "Movies", "TV Shows"]
        """
        if not self.plex_library:
            return []
        return [name.strip() for name in self.plex_library.split(',') if name.strip()]

    # Late update detection flags
    strict_matching: bool = Field(
        default=True,
        description="Skip sync on low-confidence matches (safer). False = sync anyway with warning logged."
    )
    full_path_matching: bool = Field(
        default=True,
        description="Prefer the Plex item whose full path is the Stash file (after plex_unmatched_path_map "
                    "translation) over same-named files elsewhere, and update every library holding that "
                    "file. False = match by filename only."
    )
    preserve_plex_edits: bool = Field(
        default=False,
        description="Preserve manual Plex edits. True = only update empty fields, False = Stash always wins."
    )

    # =========================================================================
    # Field Sync Toggles (all default True = enabled)
    # =========================================================================

    sync_master: bool = Field(
        default=True,
        description="Master toggle to enable/disable all metadata field syncing"
    )
    sync_studio: bool = Field(
        default=True,
        description="Sync studio name from Stash to Plex"
    )
    sync_summary: bool = Field(
        default=True,
        description="Sync summary/details from Stash to Plex"
    )
    sync_tagline: bool = Field(
        default=True,
        description="Sync tagline from Stash to Plex"
    )
    sync_date: bool = Field(
        default=True,
        description="Sync release date from Stash to Plex"
    )
    sync_performers: bool = Field(
        default=True,
        description="Sync performers as Plex actors"
    )
    performer_photos: str = Field(
        default="auto",
        description="Performer photos Plex can show: 'auto' uses the performer's photo "
                    "from a linked stash-box site (StashDB, FansDB, JAVStash, ThePornDB...) "
                    "or else uploads the Stash photo into Plex; 'stash-box' never uploads; "
                    "'off' leaves photos alone"
    )
    performer_disambiguation: bool = Field(
        default=False,
        description="Append Stash performer disambiguation in parentheses (e.g. 'Mike (2)') "
                    "so Plex keeps same-named performers separate"
    )
    sync_tags: bool = Field(
        default=True,
        description="Sync tags as Plex genres"
    )
    sync_director: bool = Field(
        default=False,
        description="Sync director(s) from Stash to Plex (Movie libraries)"
    )
    sync_poster: bool = Field(
        default=True,
        description="Sync poster image from Stash to Plex"
    )
    sync_background: bool = Field(
        default=True,
        description="Sync background/fanart image from Stash to Plex"
    )
    sync_collection: bool = Field(
        default=True,
        description="Add items to Plex collection based on studio name"
    )
    collection_site_prefix: str = Field(
        default="",
        description="Text put in front of the studio collection's name, e.g. 'Site: '. "
                    "Empty (default) keeps the plain studio name."
    )
    collection_network: bool = Field(
        default=False,
        description="Also add items to a collection named after the studio's parent "
                    "studio (its network)"
    )
    collection_network_prefix: str = Field(
        default="",
        description="Text put in front of the network collection's name, e.g. 'Network: '"
    )
    collection_details: bool = Field(
        default=True,
        description="Set the summary and poster of the studio and network collections "
                    "from the studio's details and logo in Stash"
    )
    collection_text_posters: bool = Field(
        default=False,
        description="When a studio has no usable logo, give its collection a poster "
                    "with the name written on it instead of Plex's tiled one"
    )
    collection_sort_ignore_prefix: bool = Field(
        default=False,
        description="Sort prefixed collections by the name without the prefix, so "
                    "'Site: Brazzers' sorts under B"
    )
    poster_style: str = Field(
        default="fit",
        description="How a scene's screenshot becomes its portrait poster: 'fit' shows "
                    "the whole screenshot on a blurred backdrop, 'crop' leaves the "
                    "cropping to Plex"
    )
    poster_backdrop_visibility: int = Field(
        default=25,
        description="With poster_style 'fit', how much of the blurred backdrop shows, "
                    "in percent: 0 is black, 100 is full brightness"
    )

    # Plex library scan trigger
    trigger_plex_scan: bool = Field(
        default=False,
        description="Trigger Plex library scan when Stash identifies a new scene"
    )

    # Partial-library mode: skip scenes not present in Plex instead of retrying
    skip_not_found: bool = Field(
        default=False,
        description="When True, scenes not found in Plex are silently skipped instead of "
                    "retried. Use when your Plex library is a deliberate subset of your "
                    "Stash library (e.g. offline/travel collection)."
    )

    # Plex list limits
    max_tags: int = Field(
        default=100,
        ge=10,
        le=500,
        description="Maximum number of tags/genres to sync per item (Plex has no documented limit; default: 100)"
    )

    # Database maintenance cadence (0 = manual task only)
    db_maintenance_interval_days: int = Field(
        default=7,
        ge=0,
        le=365,
        description="Days between automatic database maintenance runs (0 = manual task only; default: 7)"
    )

    # Pause after each synced scene
    job_delay_ms: int = Field(
        default=150,
        ge=0,
        le=5000,
        description="Milliseconds to pause after each synced scene (0 = no pause; default: 150)"
    )

    # Debug / privacy settings
    debug_logging: bool = Field(
        default=False,
        description="Enable verbose step-by-step debug logging (intensive, for troubleshooting only)"
    )
    obfuscate_paths: bool = Field(
        default=False,
        description="Replace file paths in logs with deterministic word substitutions for privacy"
    )

    show_sync_buttons: bool = Field(
        default=True,
        description="Show the Sync to Plex buttons on scene pages and in scene lists"
    )

    # Reconciliation settings
    reconcile_interval: str = Field(
        default="never",
        description="Auto-reconciliation interval: never, hourly, daily, weekly"
    )
    reconcile_scope: str = Field(
        default="24h",
        description="Default reconciliation scope: all, 24h, 7days"
    )
    reconcile_missing: bool = Field(
        default=True,
        description="Include 'missing from Plex' detection in reconciliation (scenes in Stash with no Plex match)"
    )
    reconcile_batch_size: int = Field(
        default=100,
        ge=10,
        le=1000,
        description="Batch size for reconciliation Plex matching (lower = less memory, higher = faster)"
    )
    plex_unmatched_path_map: Optional[str] = Field(
        default=None,
        description="Optional path prefix mappings for split-path deployments. Used for full-path "
                    "matching, by the Plex unmatched pre-filter, and to translate the path used when "
                    "triggering a Plex scan on PlexNotFound. Format: '/plex/prefix=>/stash/prefix; /plex2=>/stash2'"
    )

    # Stash connection (for fetching images)
    stash_url: Optional[str] = Field(
        default=None,
        description="Stash server URL (extracted from connection)"
    )
    stash_api_key: Optional[str] = Field(
        default=None,
        repr=False,
        description="Stash API key for authenticated image fetching"
    )
    stash_session_cookie: Optional[str] = Field(
        default=None,
        repr=False,
        description="Stash session cookie for authenticated image fetching"
    )

    @field_validator('plex_url', mode='after')
    @classmethod
    def validate_plex_url(cls, v: str) -> str:
        """Validate plex_url is a valid HTTP/HTTPS URL."""
        if not v:
            raise ValueError('plex_url is required')
        if not v.startswith(('http://', 'https://')):
            raise ValueError('plex_url must start with http:// or https://')
        return v.rstrip('/')  # Normalize: remove trailing slash

    @field_validator('plex_token', mode='after')
    @classmethod
    def validate_plex_token(cls, v: str) -> str:
        """Validate plex_token is present and reasonable length."""
        if not v:
            raise ValueError('plex_token is required')
        if len(v) < 10:
            raise ValueError('plex_token appears invalid (too short)')
        return v

    @field_validator('plex_connect_timeout', 'plex_read_timeout', mode='before')
    @classmethod
    def _clamp_timeout(cls, value, info):
        if value is None:
            return value
        bounds = {
            'plex_connect_timeout': (CONNECT_TIMEOUT_MIN, CONNECT_TIMEOUT_MAX, 5.0),
            'plex_read_timeout': (READ_TIMEOUT_MIN, READ_TIMEOUT_MAX, 30.0),
        }
        low, high, default = bounds[info.field_name]
        try:
            number = float(value)
        except (TypeError, ValueError):
            log_warn(f"{info.field_name}: {value!r} is not a number, using {default}s")
            return default
        clamped = min(max(number, low), high)
        if clamped != number:
            log_warn(
                f"{info.field_name}: {number}s is outside the supported "
                f"{low}-{high}s range, using {clamped}s"
            )
        return clamped

    @field_validator('reconcile_interval', mode='before')
    @classmethod
    def validate_reconcile_interval(cls, v):
        """Validate reconcile_interval is one of: never, hourly, daily, weekly."""
        valid = ('never', 'hourly', 'daily', 'weekly')
        if v is None or (isinstance(v, str) and v.strip() == ''):
            return 'never'
        if isinstance(v, str):
            normalized = v.strip().lower()
            if normalized in valid:
                return normalized
        raise ValueError(f"reconcile_interval must be one of {valid}, got: {v}")

    @field_validator('reconcile_scope', mode='before')
    @classmethod
    def validate_reconcile_scope(cls, v):
        """Validate reconcile_scope is one of: all, 24h, 7days."""
        valid = ('all', '24h', '7days')
        if v is None or (isinstance(v, str) and v.strip() == ''):
            return '24h'
        if isinstance(v, str):
            normalized = v.strip().lower()
            if normalized in valid:
                return normalized
        raise ValueError(f"reconcile_scope must be one of {valid}, got: {v}")

    @field_validator('db_maintenance_interval_days', mode='before')
    @classmethod
    def _clamp_db_maintenance_interval(cls, value):
        default = 7
        if value is None or (isinstance(value, str) and not value.strip()):
            return default
        try:
            if isinstance(value, bool):
                raise TypeError
            number = float(str(value).strip()) if isinstance(value, str) else float(value)
            if number != number:  # NaN
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            log_warn(f"db_maintenance_interval_days: {value!r} is not a number, using {default}")
            return default
        if number < 0 or number > 365:
            clamped = 0 if number < 0 else 365
            log_warn(f"db_maintenance_interval_days: {value!r} is outside 0-365, using {clamped}")
            return clamped
        return int(round(number))

    @field_validator('job_delay_ms', mode='before')
    @classmethod
    def _clamp_job_delay(cls, value):
        default = 150
        if value is None or (isinstance(value, str) and not value.strip()):
            return default
        try:
            if isinstance(value, bool):
                raise TypeError
            number = float(str(value).strip().removesuffix('ms').strip()) if isinstance(value, str) else float(value)
            if number != number:  # NaN
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            log_warn(f"job_delay_ms: {value!r} is not a number, using {default} ms")
            return default
        if number < 0 or number > 5000:
            clamped = 0 if number < 0 else 5000
            log_warn(f"job_delay_ms: {value!r} is outside 0-5000, using {clamped} ms")
            return clamped
        return int(round(number))

    @field_validator('collection_site_prefix', 'collection_network_prefix', mode='before')
    @classmethod
    def validate_prefix(cls, v):
        """Blank means no prefix; otherwise end the prefix with exactly one space.

        Stash's settings box makes a trailing space easy to lose, so 'Site:' and
        'Site: ' both give 'Site: Brazzers'.
        """
        if v is None:
            return ""
        if not isinstance(v, str):
            raise ValueError(f"Expected text, got {type(v).__name__}")
        v = v.strip()
        return f"{v} " if v else ""

    @field_validator('poster_style', mode='before')
    @classmethod
    def validate_poster_style(cls, v):
        """poster_style is fit or crop; anything else means fit.

        A typo shouldn't stop the whole plugin, so it is warned about and
        the default used instead.
        """
        valid = ('fit', 'crop')
        if v is None or (isinstance(v, str) and v.strip() == ''):
            return 'fit'
        if isinstance(v, str) and v.strip().lower() in valid:
            return v.strip().lower()
        log_warn(f"poster_style must be 'fit' or 'crop', got {v!r}; using 'fit'")
        return 'fit'

    @field_validator('poster_backdrop_visibility', mode='before')
    @classmethod
    def validate_poster_backdrop_visibility(cls, v):
        """A whole percentage from 0 to 100; out of range is clamped, junk means 25.

        Like poster_style, a bad value shouldn't stop the whole plugin.
        """
        if v is None or (isinstance(v, str) and v.strip() == ''):
            return 25
        try:
            n = float(str(v).strip().rstrip('%')) if not isinstance(v, bool) else None
        except (ValueError, OverflowError):
            n = None
        if n is None or n != n:
            log_warn(f"poster_backdrop_visibility must be a number from 0 to 100, got {v!r}; using 25")
            return 25
        if n < 0 or n > 100:
            # Clamped before rounding, so infinity is fine too.
            clamped = 0 if n < 0 else 100
            log_warn(f"poster_backdrop_visibility must be from 0 to 100, got {v!r}; using {clamped}")
            return clamped
        return int(round(n))

    @field_validator('performer_photos', mode='before')
    @classmethod
    def validate_performer_photos(cls, v):
        """auto, stash-box or off; anything else means auto, with a warning."""
        valid = ('auto', 'stash-box', 'off')
        if v is None or (isinstance(v, str) and v.strip() == ''):
            return 'auto'
        if isinstance(v, str):
            normalized = v.strip().lower().replace('_', '-').replace(' ', '-')
            if normalized == 'stashbox':
                normalized = 'stash-box'
            if normalized in valid:
                return normalized
        log_warn(f"performer_photos must be one of {valid}, got {v!r}; using 'auto'")
        return 'auto'

    @field_validator(
        'strict_matching', 'full_path_matching', 'preserve_plex_edits', 'performer_disambiguation',
        'sync_master', 'sync_studio', 'sync_summary', 'sync_tagline',
        'sync_date', 'sync_performers', 'sync_tags', 'sync_director', 'sync_poster',
        'sync_background', 'sync_collection', 'trigger_plex_scan',
        'skip_not_found', 'collection_network', 'collection_details',
        'collection_text_posters', 'collection_sort_ignore_prefix',
        'debug_logging', 'obfuscate_paths', 'reconcile_missing',
        'show_sync_buttons',
        mode='before'
    )
    @classmethod
    def validate_booleans(cls, v, info):
        """Ensure boolean fields are actual booleans, not truthy strings."""
        if v is None or (isinstance(v, str) and v.strip() == ''):
            return cls.model_fields[info.field_name].default
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            lower = v.strip().lower()
            if lower in ('true', '1', 'yes'):
                return True
            if lower in ('false', '0', 'no'):
                return False
            raise ValueError(f"Invalid boolean value: {v}")
        raise ValueError(f"Expected boolean, got {type(v).__name__}")

    def log_config(self) -> None:
        """Log configuration with masked token for security."""
        if len(self.plex_token) > 8:
            masked = self.plex_token[:4] + '****' + self.plex_token[-4:]
        else:
            masked = '****'
        libs = self.plex_libraries
        lib_info = f"libraries={libs}" if libs else "libraries=ALL (none configured)"
        log_info(
            f"Stash2Plex config: url={self.plex_url}, token={masked}, "
            f"{lib_info}, "
            f"max_retries={self.max_retries}, enabled={self.enabled}, "
            f"strict_mode={self.strict_mode}, "
            f"connect_timeout={self.plex_connect_timeout}s, "
            f"read_timeout={self.plex_read_timeout}s, "
            f"dlq_retention_days={self.dlq_retention_days}, "
            f"strict_matching={self.strict_matching}, "
            f"full_path_matching={self.full_path_matching}, "
            f"preserve_plex_edits={self.preserve_plex_edits}, "
            f"job_delay_ms={self.job_delay_ms}"
        )
        # Debug/privacy settings
        if self.debug_logging:
            log_warn(
                "DEBUG LOGGING ENABLED — this is very intensive and will produce "
                "large volumes of output. Use only when providing a log to "
                "troubleshoot a problem. Run for a few sequences only, then disable."
            )
        if self.obfuscate_paths:
            log_info("Path obfuscation enabled — file paths will be replaced with word substitutions in logs")

        # Log field sync toggle summary
        toggles_off = [k.replace('sync_', '') for k in [
            'sync_studio', 'sync_summary', 'sync_tagline', 'sync_date',
            'sync_performers', 'sync_tags', 'sync_director', 'sync_poster', 'sync_background', 'sync_collection'
        ] if not getattr(self, k, True)]
        if not self.sync_master:
            log_info("Field sync: MASTER OFF (all fields disabled)")
        elif toggles_off:
            log_info(f"Field sync: enabled except {toggles_off}")
        else:
            log_info("Field sync: all fields enabled")
        if self.sync_master and self.sync_collection:
            log_info(
                f"Collections: site_prefix={self.collection_site_prefix!r}, "
                f"network={self.collection_network}, "
                f"network_prefix={self.collection_network_prefix!r}, "
                f"details={self.collection_details}, "
                f"text_posters={self.collection_text_posters}, "
                f"sort_ignore_prefix={self.collection_sort_ignore_prefix}"
            )
        if self.poster_style == 'fit':
            log_info(f"Scene poster style: fit, backdrop visibility {self.poster_backdrop_visibility}%")
        else:
            log_info(f"Scene poster style: {self.poster_style}")
        if self.sync_master and self.sync_performers:
            log_info(f"Performer photos: {self.performer_photos}")
            log_info(f"Performer disambiguation: {self.performer_disambiguation}")


def accepted_setting_names() -> set[str]:
    """
    Every key name Stash2PlexConfig will accept as input.

    This is the plugin's configuration contract: field names plus any aliases
    declared for the names Stash2Plex.yml exposes to the user.
    """
    names: set[str] = set()
    for field_name, field in Stash2PlexConfig.model_fields.items():
        names.add(field_name)
        alias = field.validation_alias
        if isinstance(alias, AliasChoices):
            names.update(c for c in alias.choices if isinstance(c, str))
        elif isinstance(alias, str):
            names.add(alias)
        if isinstance(field.alias, str):
            names.add(field.alias)
    return names


def validate_config(config_dict: dict) -> tuple[Optional[Stash2PlexConfig], Optional[str]]:
    """
    Validate configuration dictionary and return Stash2PlexConfig or error message.

    Args:
        config_dict: Dictionary containing configuration values

    Returns:
        Tuple of (Stash2PlexConfig, None) on success,
        or (None, error_message) on validation failure
    """
    unknown = sorted(set(config_dict) - accepted_setting_names())
    if unknown:
        log_warn(
            f"Ignoring unrecognised setting(s): {', '.join(unknown)} — "
            f"these have no effect"
        )
    try:
        config = Stash2PlexConfig(**config_dict)
        return (config, None)
    except ValidationError as e:
        # Extract user-friendly error messages
        errors = []
        for error in e.errors():
            field = '.'.join(str(loc) for loc in error['loc'])
            msg = error['msg']
            errors.append(f"{field}: {msg}")
        error_message = '; '.join(errors)
        return (None, error_message)


# Re-export ValidationError for external use
__all__ = ['Stash2PlexConfig', 'validate_config', 'ValidationError', 'accepted_setting_names']
