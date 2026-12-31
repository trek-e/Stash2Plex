#!/usr/bin/env python3
"""
Stash2Plex - Stash plugin for syncing metadata to Plex

Entry point for the Stash plugin. Initializes queue infrastructure,
starts background worker, and handles Stash hooks.
"""

import os
import sys
import json
import time


from shared.log import create_logger, create_progress_logger
log_trace, log_debug, log_info, log_warn, log_error = create_logger()
log_progress = create_progress_logger()


log_trace("Script starting...")

# Add plugin directory to path for imports
PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
if PLUGIN_DIR not in sys.path:
    sys.path.insert(0, PLUGIN_DIR)

log_trace(f"PLUGIN_DIR: {PLUGIN_DIR}")

# --- Dependency installation (driven by requirements.txt) ---
# Override map for packages where names don't follow standard conventions.
# Standard convention: import name = pip name with hyphens replaced by underscores.
# Format: requirements.txt name → (import_name, pip_install_name)
_PKG_NAMES = {
    "persist-queue": ("persistqueue", "persist-queue"),
    "stashapp-tools": ("stashapi", "stashapp-tools"),
}


def _parse_requirements():
    """Parse requirements.txt → [(import_name, pip_spec), ...]"""
    path = os.path.join(PLUGIN_DIR, "requirements.txt")
    deps = []
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                # Split "package>=1.0.0" → base name + version specifier
                for i, ch in enumerate(line):
                    if ch in ">=<!~":
                        req_name, ver_spec = line[:i], line[i:]
                        break
                else:
                    req_name, ver_spec = line, ""
                import_name, pip_name = _PKG_NAMES.get(
                    req_name, (req_name.replace("-", "_"), req_name)
                )
                deps.append((import_name, pip_name + ver_spec))
    except FileNotFoundError:
        log_warn(f"requirements.txt not found at {path}")
    return deps


def _check_missing(deps):
    """Return deps where the module can't be imported."""
    missing = []
    for import_name, pip_spec in deps:
        try:
            __import__(import_name)
        except ImportError:
            missing.append((import_name, pip_spec))
    return missing


_required_deps = _parse_requirements()

# Step 1: Try PythonDepManager (Stash's built-in package manager)
try:
    from PythonDepManager import ensure_import
    log_trace("Installing dependencies via PythonDepManager...")
    # Build ensure_import args: "import_name:pip_spec" when names differ
    _ei_args = []
    for _imp, _pip in _required_deps:
        _pip_base = _pip
        for _ch in ">=<!~":
            _idx = _pip_base.find(_ch)
            if _idx >= 0:
                _pip_base = _pip_base[:_idx]
                break
        if _imp == _pip_base or _imp == _pip_base.replace("-", "_"):
            _ei_args.append(_pip)
        else:
            _ei_args.append(f"{_imp}:{_pip}")
    ensure_import(*_ei_args)
    log_trace("Dependencies installed via PythonDepManager")
except ImportError:
    log_trace("PythonDepManager not available")
except Exception as e:
    log_warn(f"PythonDepManager failed: {e}")

# Step 2: Verify deps and fallback to pip if any are missing
_missing = _check_missing(_required_deps)
if _missing:
    log_trace(f"Missing after PythonDepManager: {[m for m, _ in _missing]}")
    log_trace(f"Attempting pip install with: {sys.executable}")
    import subprocess
    for _mod, _pkg in _missing:
        try:
            _result = subprocess.run(
                [sys.executable, "-m", "pip", "install",
                 "--break-system-packages", _pkg],
                capture_output=True, text=True, timeout=120,
            )
            if _result.returncode == 0:
                log_trace(f"Installed {_pkg}")
            else:
                log_warn(f"pip install {_pkg} failed: {_result.stderr.strip()}")
        except Exception as e:
            log_warn(f"pip install {_pkg} failed: {e}")

# Step 3: Final verification — actionable error if still missing
_still_missing = _check_missing(_required_deps)
if _still_missing:
    _names = [m for m, _ in _still_missing]
    _pkgs = [p for _, p in _still_missing]
    _pip_cmd = f"{sys.executable} -m pip install --break-system-packages {' '.join(_pkgs)}"
    log_error(f"Missing required dependencies: {_names}")
    log_error(f"Stash is using Python: {sys.executable}")
    log_error(f"To fix, run: {_pip_cmd}")
    print(json.dumps({
        "error": f"Missing dependencies: {', '.join(_names)}. "
                 f"Install with: {_pip_cmd}"
    }))
    sys.exit(1)

try:
    from sync_queue.manager import QueueManager
    from sync_queue.dlq import DeadLetterQueue
    from sync_queue.operations import load_sync_timestamps
    from worker.processor import SyncWorker
    from hooks.handlers import on_scene_update
    from validation.config import validate_config, Stash2PlexConfig
    from plex.device_identity import configure_plex_device_identity
    log_trace("All imports successful")
except ImportError as e:
    log_error(f"Import error: {e}")
    import traceback
    traceback.print_exc()
    print(json.dumps({"error": str(e)}))
    sys.exit(1)

# Globals (initialized in main)
queue_manager = None
dlq = None
worker = None
config: Stash2PlexConfig = None
sync_timestamps: dict = None
stash_interface = None
_process_guard = None  # ProcessGuard slot — held for lifetime of this process


def get_plugin_data_dir():
    """
    Get or create plugin data directory.

    Returns:
        Path to plugin data directory
    """
    # Check for Stash-provided path first
    data_dir = os.getenv('STASH_PLUGIN_DATA')
    if not data_dir:
        # Default to plugin_dir/data
        data_dir = os.path.join(PLUGIN_DIR, 'data')

    os.makedirs(data_dir, exist_ok=True)
    if os.name == 'posix':
        try:
            os.chmod(data_dir, 0o700)
        except OSError:
            pass
    return data_dir


# Wildcard bind addresses are valid to listen on but not to connect to.
# Stash reports its own bind address in server_connection; when that is a
# wildcard (Stash started with --host 0.0.0.0), connecting back to it fails —
# on Windows with WinError 10049. Map wildcards to the matching loopback.
_WILDCARD_HOSTS = {
    '0.0.0.0': '127.0.0.1',
    '::': '::1',
    '[::]': '::1',
    '0:0:0:0:0:0:0:0': '::1',
}


def normalize_stash_host(host) -> str:
    """
    Return a host that is safe to connect to.

    Wildcard bind addresses (0.0.0.0, ::) and empty/missing hosts are mapped to
    the corresponding loopback address. Routable hosts pass through unchanged.
    """
    if not host:
        return '127.0.0.1'
    return _WILDCARD_HOSTS.get(str(host).strip(), str(host).strip())


def build_stash_base_url(server_conn: dict) -> str:
    """
    Build the base URL for calling back into the Stash API.

    Reads Scheme/Host/Port from a Stash `server_connection` payload (accepting
    either capitalised or lowercase keys), normalises wildcard bind addresses
    to loopback, and brackets bare IPv6 literals.
    """
    server_conn = server_conn or {}
    scheme = server_conn.get('Scheme', server_conn.get('scheme', 'http'))
    host = normalize_stash_host(server_conn.get('Host', server_conn.get('host')))
    port = server_conn.get('Port', server_conn.get('port', 9999))
    if ':' in host and not host.startswith('['):
        host = f"[{host}]"
    return f"{scheme}://{host}:{port}"


class DirectStashInterface:
    """
    Stdlib-only drop-in replacement for stashapi.StashInterface.

    Uses urllib to make GraphQL calls directly so the plugin works even
    when the stashapp-tools/stashapi pip package is broken or conflicted.
    Implements the subset of StashInterface methods used by this plugin.
    """

    def __init__(self, server_conn: dict):
        self._url = build_stash_base_url(server_conn) + "/graphql"
        self._headers = {'Content-Type': 'application/json'}
        session_cookie = server_conn.get('SessionCookie', {})
        if isinstance(session_cookie, dict) and session_cookie.get('Value'):
            name = session_cookie.get('Name', 'session')
            self._headers['Cookie'] = f"{name}={session_cookie['Value']}"
        api_key = server_conn.get('ApiKey') or server_conn.get('apiKey') or ''
        if api_key:
            self._headers['ApiKey'] = api_key

    def _gql(self, query: str, variables: dict = None, timeout: int = 10) -> dict:
        import urllib.request
        from shared.http_safety import safe_urlopen, read_limited, DEFAULT_MAX_JSON_BYTES
        payload = json.dumps({'query': query, 'variables': variables or {}}).encode()
        req = urllib.request.Request(self._url, data=payload, headers=self._headers)
        with safe_urlopen(req, timeout=timeout) as resp:
            data = json.loads(read_limited(resp, DEFAULT_MAX_JSON_BYTES))
        if 'errors' in data:
            raise RuntimeError(data['errors'])
        return data.get('data') or {}

    def call_GQL(self, query: str, variables: dict = None) -> dict:
        return self._gql(query, variables)

    def _callGraphQL(self, query: str, variables: dict = None) -> dict:
        return self._gql(query, variables)

    def get_configuration(self) -> dict:
        data = self._gql('{ configuration { plugins } }')
        return data.get('configuration', {})

    def find_scene(self, scene_id) -> dict:
        query = """
            query FindScene($id: ID!) {
                findScene(id: $id) {
                    id title details urls date director rating100
                    files { path }
                    paths { screenshot stream }
                    studio { id name image_path parent_studio { id name details } }
                    performers { name disambiguation image_path tags { id name } }
                    tags { id name }
                    stash_ids { stash_id endpoint }
                    organized
                    movies { movie { id name } }
                    galleries { id title url }
                }
            }
        """
        data = self._gql(query, {'id': scene_id})
        return data.get('findScene')

    def find_scenes(self, f: dict = None, fragment: str = None, filter: dict = None) -> list:
        """Paginate through all matching scenes and return them."""
        scene_fields = fragment or "id title updated_at files { path }"
        scene_filter_arg = ', $scene_filter: SceneFilterType' if f else ''
        scene_filter_use = ', scene_filter: $scene_filter' if f else ''
        query = f"""
            query FindScenes($filter: FindFilterType{scene_filter_arg}) {{
                findScenes(filter: $filter{scene_filter_use}) {{
                    count
                    scenes {{ {scene_fields} }}
                }}
            }}
        """
        per_page = (filter or {}).get('per_page', 1000)
        page = (filter or {}).get('page', 1)
        all_scenes = []
        while True:
            find_filter = dict(filter) if filter else {}
            find_filter['per_page'] = per_page
            find_filter['page'] = page
            variables = {'filter': find_filter}
            if f:
                variables['scene_filter'] = f
            data = self._gql(query, variables, timeout=30)
            result = data.get('findScenes', {})
            scenes = result.get('scenes', [])
            all_scenes.extend(scenes)
            if len(all_scenes) >= result.get('count', 0) or not scenes:
                break
            page += 1
        return all_scenes


def get_stash_interface(input_data: dict):
    """
    Create StashInterface from input data.

    Tries stashapi.StashInterface first; falls back to DirectStashInterface
    (stdlib-only) if the package is broken or missing.

    Returns:
        StashInterface or DirectStashInterface instance, never None
        (as long as server_connection is present in input_data).
    """
    conn = input_data.get('server_connection', {})
    if not conn:
        return None
    try:
        from stashapi.stashapp import StashInterface
        return StashInterface(conn)
    except Exception as e:
        log_debug(f" stashapi unavailable ({e}), using DirectStashInterface")
    return DirectStashInterface(conn)


def fetch_plugin_settings_direct(server_conn: dict) -> dict:
    """
    Fetch Stash2Plex plugin settings via a raw urllib GraphQL request.

    Uses only stdlib so it works even if stashapi/stashapp-tools is broken
    or not yet installed. Called as the primary config path; stash.get_configuration()
    is only used when this fails.

    Args:
        server_conn: server_connection dict from Stash plugin input

    Returns:
        Dictionary with plugin settings, or {} on failure
    """
    import urllib.request
    import urllib.error

    url = build_stash_base_url(server_conn) + "/graphql"

    query = '{"query":"{ configuration { plugins } }"}'
    req = urllib.request.Request(
        url,
        data=query.encode(),
        headers={'Content-Type': 'application/json'},
    )

    # Add auth if available
    session_cookie = server_conn.get('SessionCookie', {})
    if isinstance(session_cookie, dict) and session_cookie.get('Value'):
        name = session_cookie.get('Name', 'session')
        req.add_header('Cookie', f"{name}={session_cookie['Value']}")
    api_key = server_conn.get('ApiKey') or server_conn.get('apiKey') or ''
    if api_key:
        req.add_header('ApiKey', api_key)

    try:
        from shared.http_safety import safe_urlopen, read_limited, DEFAULT_MAX_JSON_BYTES
        with safe_urlopen(req, timeout=5) as resp:
            data = json.loads(read_limited(resp, DEFAULT_MAX_JSON_BYTES))
        plugins = (data.get('data') or {}).get('configuration', {}).get('plugins', {})
        return plugins.get('Stash2Plex', {})
    except Exception as e:
        log_warn(f" Direct config fetch failed for {url}: {e}")
        return {}


def fetch_plugin_settings(stash) -> dict:
    """
    Fetch Stash2Plex plugin settings from Stash configuration.

    Args:
        stash: StashInterface instance

    Returns:
        Dictionary with plugin settings
    """
    if not stash:
        return {}

    try:
        config = stash.get_configuration()
        plugins = config.get('plugins', {})
        return plugins.get('Stash2Plex', {})
    except Exception as e:
        log_warn(f" Could not fetch settings from Stash: {e}")
        return {}


def extract_config_from_input(input_data: dict, existing_stash=None) -> dict:
    """
    Extract Plex configuration from Stash input data.

    Fetches plugin settings from Stash GraphQL API using stashapi,
    then falls back to environment variables.

    Args:
        input_data: Input data from Stash plugin protocol
        existing_stash: Optional pre-existing StashInterface to reuse.
            When provided, avoids creating a duplicate connection to Stash
            (which would make an extra 2 GQL calls for version + apiKey checks).
            Pass the temp_stash created for scan detection in hook invocations.

    Returns:
        Dictionary with config values (may be empty if nothing found)
    """
    global stash_interface
    config_dict = {}

    # Extract Stash connection info for image fetching
    server_conn = input_data.get('server_connection', {})
    derived_stash_url = None
    derived_stash_api_key = None
    if server_conn:
        derived_stash_url = build_stash_base_url(server_conn)
        config_dict['stash_url'] = derived_stash_url

        # Get session cookie/API key for authentication
        session_cookie = server_conn.get('SessionCookie', {})
        if session_cookie:
            if isinstance(session_cookie, dict):
                cookie_name = session_cookie.get('Name', 'session')
                cookie_value = session_cookie.get('Value', '')
                config_dict['stash_session_cookie'] = f"{cookie_name}={cookie_value}"
            else:
                config_dict['stash_session_cookie'] = str(session_cookie)

        api_key = server_conn.get('ApiKey', server_conn.get('apiKey', ''))
        if api_key:
            derived_stash_api_key = api_key
            config_dict['stash_api_key'] = api_key

    # Primary path: direct urllib GraphQL call (stdlib only, immune to stashapi install issues).
    if server_conn:
        stash_settings = fetch_plugin_settings_direct(server_conn)
        if stash_settings:
            log_trace(f"Loaded settings from Stash (direct): {list(stash_settings.keys())}")
            config_dict.update(stash_settings)

    # Secondary path: StashInterface (provides richer API for hook handlers).
    # Reuse existing connection if provided to avoid duplicate GQL calls.
    if existing_stash is not None:
        stash = existing_stash
    else:
        stash = get_stash_interface(input_data)
    stash_interface = stash  # Store globally for hook handlers
    if stash and not config_dict.get('plex_url'):
        # Only call if direct fetch didn't already get settings
        stash_settings = fetch_plugin_settings(stash)
        if stash_settings:
            log_trace(f"Loaded settings from Stash (StashInterface): {list(stash_settings.keys())}")
            config_dict.update(stash_settings)

    # Fallback to environment variables
    if 'plex_url' not in config_dict:
        env_url = os.getenv('PLEX_URL')
        if env_url:
            config_dict['plex_url'] = env_url

    if 'plex_token' not in config_dict:
        env_token = os.getenv('PLEX_TOKEN')
        if env_token:
            config_dict['plex_token'] = env_token

    # Precedence for stash_url/stash_api_key: a user-set value from plugin
    # settings must WIN over the value auto-derived from server_connection
    # above (issue #8/#12) - server_connection reflects Stash's own address,
    # which may be unreachable, or an expiring session credential.
    #
    # We can't rely on dict.update() merge order alone: Stash returns every
    # declared setting, so an unset STRING setting can come back as an empty
    # string and would silently clobber a perfectly good derived value if we
    # didn't check for blank explicitly. So resolve precedence explicitly
    # here, after all merges (direct GQL, StashInterface, env) have happened.
    settings_stash_url = config_dict.get('stash_url', '')
    if isinstance(settings_stash_url, str) and settings_stash_url.strip():
        # User provided a non-blank value via plugin settings - it wins.
        config_dict['stash_url'] = settings_stash_url.strip().rstrip('/')
    elif derived_stash_url:
        # No usable user override - fall back to the server_connection value.
        config_dict['stash_url'] = derived_stash_url

    settings_stash_api_key = config_dict.get('stash_api_key', '')
    if isinstance(settings_stash_api_key, str) and settings_stash_api_key.strip():
        # User provided a non-blank value via plugin settings - it wins.
        # (Never logged - this is a credential.)
        config_dict['stash_api_key'] = settings_stash_api_key.strip()
    elif derived_stash_api_key:
        config_dict['stash_api_key'] = derived_stash_api_key

    return config_dict


# --- Optional dependencies: useful, never fatal ---
# Pillow builds 'fit' scene posters and studio logo or name posters for
# collections. Without it, screenshots go up as they are and collections keep
# Plex's own poster. It is installed only by task runs (never
# by hooks, which must stay quick) and only when a setting needs it. A failed
# install is retried once a day, not on every run, since each attempt can take
# a while.
_OPTIONAL_DEPS = [("PIL", "Pillow>=10.1.0")]
_OPTIONAL_MARKER = ".optional_deps_failed"
_OPTIONAL_RETRY_SECONDS = 24 * 3600


def _needs_optional_deps(cfg) -> bool:
    """True if the settings use something that needs the optional packages."""
    if not getattr(cfg, 'sync_master', True):
        return False
    fit_posters = getattr(cfg, 'sync_poster', True) and getattr(cfg, 'poster_style', 'fit') == 'fit'
    collection_art = getattr(cfg, 'sync_collection', True) and getattr(cfg, 'collection_details', True)
    return bool(fit_posters or collection_art)


def _install_optional_deps(data_dir: str) -> None:
    """Install missing optional packages, at most one attempt a day."""
    import importlib
    import time as _time
    missing = _check_missing(_OPTIONAL_DEPS)
    if not missing:
        return
    marker = os.path.join(data_dir, _OPTIONAL_MARKER)
    try:
        age = _time.time() - os.path.getmtime(marker)
        # A marker dated in the future (clock change) counts as expired.
        if 0 <= age < _OPTIONAL_RETRY_SECONDS:
            log_trace(f"Optional packages missing, install retried daily: {[p for _, p in missing]}")
            return
    except OSError:
        pass
    _pkgs = ' '.join(p for _, p in missing)
    # Written before trying, so an attempt that hangs or is killed also
    # waits a day before the next one.
    try:
        with open(marker, "w") as _f:
            _f.write(_pkgs)
    except OSError:
        pass
    log_info(f"Installing optional package(s) for posters: {_pkgs}")
    try:
        from PythonDepManager import ensure_import as _ensure_import
        _ensure_import(*[f"{imp}:{pip}" for imp, pip in missing])
    except (Exception, SystemExit) as e:
        log_trace(f"PythonDepManager could not install optional packages: {e}")
    importlib.invalidate_caches()
    missing = _check_missing(missing)
    if missing:
        import subprocess
        for _mod, _pkg in missing:
            try:
                subprocess.run(
                    [sys.executable, "-m", "pip", "install", "--break-system-packages", _pkg],
                    capture_output=True, text=True, timeout=120,
                )
            except Exception as e:
                log_trace(f"pip install {_pkg} failed: {e}")
        importlib.invalidate_caches()
        missing = _check_missing(missing)
    if missing:
        _pkgs = ' '.join(p for _, p in missing)
        log_warn(
            f"Optional package(s) {_pkgs} could not be installed, so posters are "
            f"uploaded without reshaping. Trying again in a day. To add them now, run: "
            f"{sys.executable} -m pip install --break-system-packages {_pkgs}"
        )
        return
    try:
        os.remove(marker)
    except OSError:
        pass
    from plex import collection_art
    collection_art.refresh()


def initialize(config_dict: dict = None, resume_orphaned: bool = True, start_worker: bool = True):
    """
    Initialize queue, DLQ, and worker with validated configuration.

    Args:
        config_dict: Optional configuration dictionary. If not provided,
                     will attempt to read from environment variables.
        resume_orphaned: If True (default), resume orphaned in-progress items
                         from prior crashed processes. Pass False for hook
                         invocations to prevent a stale orphaned item (e.g.,
                         a scene not yet scanned by Plex) from monopolizing the
                         10-second hook window and blocking all newer jobs.
                         Orphaned items accumulate safely (status=2 is skipped
                         by the queue) and are recovered on the next task run.

    Returns:
        False if configuration validation fails, True otherwise
    """
    log_trace("initialize() called")
    global queue_manager, dlq, worker, config, sync_timestamps

    # Validate configuration
    if config_dict is None:
        config_dict = {}

    # If no config provided, try environment variables as fallback
    if not config_dict:
        env_url = os.getenv('PLEX_URL')
        env_token = os.getenv('PLEX_TOKEN')
        if env_url:
            config_dict['plex_url'] = env_url
        if env_token:
            config_dict['plex_token'] = env_token

    log_trace(f"Validating config: {list(config_dict.keys())}")
    try:
        validated_config, error = validate_config(config_dict)
    except Exception as e:
        log_error(f"validate_config exception: {e}")
        import traceback
        traceback.print_exc()
        return False

    if error:
        log_error(f"Configuration error: {error}")
        return False

    config = validated_config

    # Configure path obfuscation (must be before any logging that includes paths)
    from validation.obfuscation import configure_obfuscation
    configure_obfuscation(getattr(config, 'obfuscate_paths', False))

    # Log configuration summary (includes debug_logging startup warning)
    config.log_config()

    # Check if plugin is disabled
    if not config.enabled:
        log_info("Plugin is disabled via configuration")
        return True

    data_dir = get_plugin_data_dir()

    # Configure persistent Plex device identity (must be before PlexClient creation)
    device_id = configure_plex_device_identity(data_dir)
    log_trace(f"Using Plex device ID: {device_id[:8]}...")

    # Load sync timestamps for late update detection
    sync_timestamps = load_sync_timestamps(data_dir)
    log_trace(f"Loaded {len(sync_timestamps)} sync timestamps")

    # Initialize queue infrastructure
    queue_manager = QueueManager(data_dir)
    dlq = DeadLetterQueue(data_dir)

    worker = SyncWorker(
        queue_manager,
        dlq,
        config,
        data_dir=data_dir,
        max_retries=config.max_retries
    )

    if start_worker:
        # Hooks never start the worker, so this never slows a hook down.
        if _needs_optional_deps(config):
            try:
                _install_optional_deps(data_dir)
            except Exception as e:
                log_debug(f"Optional package install skipped: {e}")
        if worker.try_start_exclusive(resume_orphaned=resume_orphaned):
            log_info("Initialization complete (worker started)")
        else:
            log_info("Initialization complete (worker deferred — another process is draining)")
    else:
        log_trace("Initialization complete (hook mode, worker not started)")

    return True


def shutdown():
    """Clean shutdown of worker and queue."""
    global worker, queue_manager

    if worker:
        worker.stop()  # stop() also releases the exclusion lock

    if queue_manager:
        queue_manager.shutdown()

    log_trace("Shutdown complete")


def trigger_plex_scan_for_scene(
    scene_id: int,
    stash,
    file_path: str | None = None,
    data_dir: str | None = None,
    cfg=None,
) -> bool:
    """
    Trigger a Plex library scan for a scene's file location.

    Args:
        scene_id: Stash scene ID
        stash: StashInterface for API calls. Only used to look up the scene's
            path when `file_path` isn't already known — pass None when the
            caller already has it (e.g. the worker, after a PlexNotFound).
        file_path: Already-resolved Stash-side file path. When provided,
            skips the Stash lookup entirely.
        data_dir: Plugin data dir for the scan throttle's persisted state.
            Defaults to get_plugin_data_dir() when not supplied.
        cfg: Config to use instead of the module-level `config` global.
            Lets callers (and tests) that don't run through main() supply
            their own config explicitly.

    Returns:
        True if at least one library scan was actually triggered (i.e. not
        skipped due to being disabled, throttled, or failing), False
        otherwise.
    """
    cfg = cfg if cfg is not None else config
    if not cfg or not cfg.trigger_plex_scan:
        return False

    libraries = cfg.plex_libraries
    if not libraries:
        log_warn("trigger_plex_scan enabled but plex_library not set")
        return False

    if file_path is None:
        if not stash:
            log_warn("No Stash connection available for scene lookup")
            return False

        try:
            scene = stash.find_scene(scene_id)
            if not scene:
                log_warn(f"Scene {scene_id} not found")
                return False

            files = scene.get('files', [])
            if not files:
                log_warn(f"Scene {scene_id} has no files")
                return False

            file_path = files[0].get('path')
            if not file_path:
                log_warn(f"Scene {scene_id} file has no path")
                return False
        except Exception as e:
            log_error(f"Failed to look up scene {scene_id} for Plex scan: {e}")
            return False

    try:
        # Get the parent directory for partial scan
        import os
        scan_path = os.path.dirname(file_path)

        # Translate Stash's view of the path to Plex's, when a mapping is
        # configured (split-path deployments). No mapping configured ->
        # path passed through unchanged.
        from shared_lib.prefix_path_map import parse_prefix_mappings, map_stash_to_plex
        mappings = parse_prefix_mappings(getattr(cfg, 'plex_unmatched_path_map', None))
        if mappings:
            scan_path = map_stash_to_plex(scan_path, mappings)

        if data_dir is None:
            data_dir = get_plugin_data_dir()

        from worker.scan_throttle import ScanThrottle
        throttle = ScanThrottle(data_dir)

        # Create Plex client and trigger scan
        from plex.client import PlexClient
        plex_client = PlexClient(
            url=cfg.plex_url,
            token=cfg.plex_token,
            connect_timeout=cfg.plex_connect_timeout,
            read_timeout=cfg.plex_read_timeout
        )

        # Scan all configured libraries, one scan per section per throttle
        # window (not one per job) — see worker.scan_throttle.
        triggered_any = False
        for lib_name in libraries:
            if not throttle.should_scan(lib_name):
                log_trace(f"Skipping Plex scan of '{lib_name}' — throttled")
                continue
            try:
                plex_client.scan_library(lib_name, path=scan_path)
                throttle.record_scan(lib_name)
                triggered_any = True
                log_info(f"Triggered Plex scan of '{lib_name}' for: {scan_path}")
            except Exception as e:
                log_warn(f"Failed to scan library '{lib_name}': {e}")
        return triggered_any

    except Exception as e:
        from plex.exceptions import PlexServerDown
        if isinstance(e, PlexServerDown):
            log_warn("Plex server is down — scene queued, will sync when Plex is back")
        else:
            log_error(f"Failed to trigger Plex scan: {e}")
        return False


def _trigger_async_queue_drain(server_connection: dict | None = None):
    """Fire-and-forget queue drain for deferred identify-hook jobs."""
    try:
        from sync_queue.drain_trigger import QueueDrainTrigger

        trigger = QueueDrainTrigger(
            plugin_dir=PLUGIN_DIR,
            data_dir=get_plugin_data_dir(),
            python_executable=sys.executable,
        )
        result = trigger.trigger(server_connection)
        if result.triggered:
            log_trace(f"Triggered async process_queue drain from identify hook (pid={result.pid})")
        else:
            log_trace(f"Async process_queue drain not started ({result.reason})")
        return result
    except Exception as e:
        log_debug(f'Async queue drain trigger failed: {e}')
        return None


def handle_hook(hook_context: dict, stash=None, server_connection=None):
    """
    Handle incoming Stash hook.

    Expected hook_context structure:
    {
        "type": "Scene.Update.Post",
        "input": {...scene update data...}
    }

    Args:
        hook_context: Hook context from Stash
        stash: StashInterface for API calls
    """
    global sync_timestamps

    hook_type = hook_context.get("type", "")
    # Scene ID is at top level of hookContext, not inside input
    scene_id = hook_context.get("id")
    input_data = hook_context.get("input") or {}

    log_trace(f"handle_hook: type={hook_type}, scene_id={scene_id}")

    # Strict mode: only act on identification-complete events.
    # This avoids any plugin overhead on generic save/edit/scan updates.
    if hook_type != "Scene.Update.Post" or 'stash_ids' not in input_data:
        log_trace(f"Skipping hook {hook_type} — only Scene.Update.Post with stash_ids is processed")
        return

    if not scene_id:
        log_warn(f"{hook_type} identification hook missing scene ID")
        return

    log_debug(f"Scene {scene_id} identified via stash-box")

    # Identification hook must stay non-blocking: no Plex scan and no scene fetch.
    # We enqueue a deferred job; hydration + sync run later in task/worker paths.
    data_dir = get_plugin_data_dir()
    try:
        enqueued = on_scene_update(
            scene_id,
            input_data,
            queue_manager,
            data_dir=data_dir,
            sync_timestamps=sync_timestamps,
            stash=stash,
            is_identification=True,
            scan_already_checked=True,
            defer_scene_fetch=True,
            config=config,
        )
        # Identification hooks are the signal that queue work may be waiting.
        # Trigger even when enqueue returned False, because False can mean
        # "already_pending"; that still needs a drainer if none is active.
        _trigger_async_queue_drain(server_connection)
        if enqueued:
            log_info(f"Identify hook deferred+enqueued for scene {scene_id}")
        else:
            log_info(f"Identify hook skipped enqueue for scene {scene_id}")
        log_trace(f"on_scene_update completed for scene {scene_id}")
    except Exception as e:
        log_error(f"on_scene_update exception: {e}")
        import traceback
        traceback.print_exc()


def handle_queue_status():
    """Display current queue and DLQ statistics."""
    try:
        data_dir = get_plugin_data_dir()
        queue_path = os.path.join(data_dir, 'queue')

        from sync_queue.operations import get_stats
        from sync_queue.dlq import DeadLetterQueue

        stats = get_stats(queue_path)
        dlq = DeadLetterQueue(data_dir)
        dlq_count = dlq.get_count()
        dlq_summary = dlq.get_error_summary()

        log_info("=== Queue Status ===")
        log_info(f"Pending: {stats['pending']}")
        log_info(f"In Progress: {stats['in_progress']}")
        log_info(f"Completed: {stats['completed']}")
        log_info(f"Failed (queue): {stats['failed']}")
        log_info(f"Dead Letter Queue: {dlq_count} items")

        if dlq_summary:
            log_info("DLQ Error Breakdown:")
            for error_type, count in dlq_summary.items():
                log_info(f"  {error_type}: {count}")

        # Reconciliation status (RPT-01)
        try:
            from reconciliation.scheduler import ReconciliationScheduler
            scheduler = ReconciliationScheduler(data_dir)
            state = scheduler.load_state()

            log_info("=== Reconciliation Status ===")
            if state.last_run_time > 0:
                import datetime
                last_run_dt = datetime.datetime.fromtimestamp(state.last_run_time)
                log_info(f"Last run: {last_run_dt.strftime('%Y-%m-%d %H:%M:%S')}")
                log_info(f"Scope: {state.last_run_scope}")
                log_info(f"Scenes checked: {state.last_scenes_checked}")
                log_info(f"Gaps found: {state.last_gaps_found}")
                if state.last_gaps_by_type:
                    log_info(f"  Empty metadata: {state.last_gaps_by_type.get('empty_metadata', 0)}")
                    log_info(f"  Stale sync: {state.last_gaps_by_type.get('stale_sync', 0)}")
                    log_info(f"  Missing from Plex: {state.last_gaps_by_type.get('missing', 0)}")
                log_info(f"Enqueued: {state.last_enqueued}")
                if state.is_startup_run:
                    log_info("(Triggered by startup)")
                log_info(f"Total reconciliation runs: {state.run_count}")
            else:
                log_info("No reconciliation runs yet")
        except Exception as e:
            log_debug(f"Failed to load reconciliation status: {e}")

        # Load circuit breaker status once — used by CB, Recovery, and Outage sections
        from worker.circuit_breaker import CircuitBreaker
        from worker.outage_history import format_duration, format_elapsed_since
        cb_file = os.path.join(data_dir, 'circuit_breaker.json')
        cb_status = CircuitBreaker.load_status(cb_file)

        # Circuit Breaker Status (VISB-01)
        try:
            log_info("=== Circuit Breaker Status ===")
            log_info(f"State: {cb_status['state'].upper()}")
            if cb_status['is_open'] and cb_status['opened_at']:
                log_info(f"Opened: {format_elapsed_since(cb_status['opened_at'])}")
                log_info(f"Duration: {format_duration(time.time() - cb_status['opened_at'])}")
            elif cb_status['state'] == 'half_open':
                log_info("Testing recovery...")
        except Exception as e:
            log_debug(f"Failed to load circuit breaker status: {e}")

        # Recovery Status (VISB-01)
        try:
            from worker.recovery import RecoveryScheduler
            recovery_scheduler = RecoveryScheduler(data_dir)
            recovery_state = recovery_scheduler.load_state()

            log_info("=== Recovery Status ===")
            if recovery_state.last_check_time > 0:
                log_info(f"Last health check: {format_elapsed_since(recovery_state.last_check_time)}")
                if cb_status['is_open']:
                    elapsed = time.time() - recovery_state.last_check_time
                    next_check_in = max(0, 5.0 - elapsed)
                    log_info(f"Next check: in {next_check_in:.0f}s")
            else:
                log_info("No health checks yet")

            if recovery_state.last_recovery_time > 0:
                log_info(f"Last recovery: {format_elapsed_since(recovery_state.last_recovery_time)}")

            log_info(f"Total recoveries: {recovery_state.recovery_count}")
        except Exception as e:
            log_debug(f"Failed to load recovery status: {e}")

        # Recent Outages (VISB-01)
        try:
            from worker.outage_history import OutageHistory
            log_info("=== Recent Outages ===")
            history = OutageHistory(data_dir)
            records = history.get_history()

            if records:
                for record in records[-3:]:
                    if record.ended_at is None:
                        elapsed = time.time() - record.started_at
                        if cb_status['is_closed']:
                            # Orphaned: circuit is CLOSED so outage resolved, record never closed
                            log_info(f"Duration: ~{format_duration(elapsed)} (resolved — circuit closed)")
                        else:
                            log_info(f"ONGOING ({format_duration(elapsed)})")
                    else:
                        log_info(f"Duration: {format_duration(record.duration)}")

                current = history.get_current_outage()
                if current and cb_status['is_open']:
                    elapsed = time.time() - current.started_at
                    log_info(f"Current outage: {format_duration(elapsed)}")
            else:
                log_info("No outages recorded")
        except Exception as e:
            log_debug(f"Failed to load outage history: {e}")

    except Exception as e:
        log_error(f"Failed to get queue status: {e}")
        import traceback
        traceback.print_exc()


def handle_clear_match_cache():
    """Clear the match cache to force fresh Plex lookups on next sync."""
    try:
        data_dir = get_plugin_data_dir()
        from plex.cache import MatchCache
        cache_dir = os.path.join(data_dir, 'cache')
        cache = MatchCache(cache_dir)
        stats = cache.get_stats()
        count = stats['count']
        if count == 0:
            log_info("Match cache is already empty")
        else:
            cache.clear()
            log_info(f"Cleared {count} entries from match cache — next sync will re-match all items from Plex")
        cache.close()
    except Exception as e:
        log_error(f"Failed to clear match cache: {e}")
        import traceback
        traceback.print_exc()


def handle_clear_queue():
    """Clear all pending queue items."""
    try:
        data_dir = get_plugin_data_dir()
        queue_path = os.path.join(data_dir, 'queue')

        from sync_queue.operations import get_stats, clear_pending_items

        before_stats = get_stats(queue_path)
        pending = before_stats['pending']

        if pending == 0:
            log_info("Queue is empty - nothing to clear")
            return

        log_warn(f"Clearing {pending} pending queue items...")
        deleted = clear_pending_items(queue_path)
        log_info(f"Successfully cleared {deleted} pending items from queue")

        after_stats = get_stats(queue_path)
        log_info(f"Remaining - Pending: {after_stats['pending']}, In Progress: {after_stats['in_progress']}")

    except Exception as e:
        log_error(f"Failed to clear queue: {e}")
        import traceback
        traceback.print_exc()


def handle_clear_dlq():
    """Clear all items from dead letter queue."""
    try:
        data_dir = get_plugin_data_dir()

        from sync_queue.dlq import DeadLetterQueue
        dlq = DeadLetterQueue(data_dir)

        count_before = dlq.get_count()

        if count_before == 0:
            log_info("Dead letter queue is empty - nothing to clear")
            return

        log_warn(f"Clearing {count_before} items from dead letter queue...")

        with dlq._get_connection() as conn:
            cursor = conn.execute("DELETE FROM dead_letters")
            deleted = cursor.rowcount
            conn.commit()

        log_info(f"Successfully cleared {deleted} items from DLQ")

    except Exception as e:
        log_error(f"Failed to clear DLQ: {e}")
        import traceback
        traceback.print_exc()


def handle_purge_dlq(days: int = 30):
    """Remove DLQ entries older than specified days."""
    try:
        data_dir = get_plugin_data_dir()

        from sync_queue.dlq import DeadLetterQueue
        dlq = DeadLetterQueue(data_dir)

        count_before = dlq.get_count()
        log_info(f"Purging DLQ entries older than {days} days...")

        dlq.delete_older_than(days)

        count_after = dlq.get_count()
        removed = count_before - count_after

        log_info(f"Removed {removed} old DLQ entries ({count_after} remain)")

    except Exception as e:
        log_error(f"Failed to purge old DLQ entries: {e}")
        import traceback
        traceback.print_exc()


def handle_process_queue():
    """
    Process all pending queue items synchronously until the queue is empty.

    Delegates entirely to SyncWorker.run_batch(), which shares all retry,
    DLQ, dedup, and backoff logic with the background worker loop.
    """
    global config, worker, queue_manager, dlq

    try:
        data_dir = get_plugin_data_dir()

        # Stop the background worker so it doesn't compete for queue items
        if worker:
            worker.stop()

        # Configure device identity before any Plex operations
        configure_plex_device_identity(data_dir)

        from worker.processor import SyncWorker
        worker_local = SyncWorker(queue_manager, dlq, config, data_dir=data_dir)

        # Acquire the worker exclusion lock before draining.
        # try_acquire_drain_lock() uses a platform file lock so exactly one
        # process at a time may run run_batch(). Concurrent callers (e.g. N
        # process_queue spawns from drain_trigger) exit cleanly without touching
        # the queue — the single winner drains everything.
        if not worker_local.try_acquire_drain_lock(resume_orphaned=True):
            log_info("Queue already being drained by another process — skipping")
            return

        # Pause between scenes: the job_delay_ms setting. The older
        # environment override still wins when set, e.g.
        # STASH2PLEX_BATCH_JOB_DELAY_SECS=0.03
        job_delay_secs = worker_local.job_delay_secs()
        try:
            env_delay = os.getenv('STASH2PLEX_BATCH_JOB_DELAY_SECS')
            if env_delay is not None and env_delay.strip() != '':
                job_delay_secs = max(0.0, float(env_delay))
        except Exception:
            log_warn(f"Invalid STASH2PLEX_BATCH_JOB_DELAY_SECS value, using {job_delay_secs:.3f}s")

        log_info(f"Process queue batch delay: {job_delay_secs:.3f}s")
        try:
            worker_local.run_batch(progress_callback=log_progress, job_delay_secs=job_delay_secs)
        finally:
            worker_local._release_lock()

    except Exception as e:
        log_error(f"Process queue error: {e}")
        import traceback
        traceback.print_exc()


def handle_db_maintenance(force: bool = True, scheduler=None):
    """Prune old queue/DLQ/cache data and compact the SQLite databases.

    Runs only from tasks (never hooks). Skips cleanly when another Stash2Plex
    process holds the worker lock or is alive.
    """
    try:
        data_dir = get_plugin_data_dir()

        # Release the exclusion lock the background worker took at startup;
        # otherwise maintenance would block on this process's own lock.
        if worker:
            worker.stop()

        from sync_queue.maintenance import run_db_maintenance
        retention = config.dlq_retention_days if config else 30
        result = run_db_maintenance(
            data_dir,
            dlq_retention_days=retention,
            queue_manager=queue_manager,
            process_guard=_process_guard,
        )
        if scheduler is not None:
            scheduler.record_result(result)
        if not result.ran:
            log_info(result.summary())
        return result
    except Exception as e:
        log_error(f"Database maintenance failed: {e}")
        import traceback
        traceback.print_exc()


def maybe_run_db_maintenance():
    """Run database maintenance if the configured interval has elapsed.

    Called only for tasks, after the Process Queue drain and
    maybe_auto_reconcile(). db_maintenance_interval_days == 0 disables it.
    """
    if not config or getattr(config, 'db_maintenance_interval_days', 0) <= 0:
        return
    try:
        data_dir = get_plugin_data_dir()
        from sync_queue.maintenance import MaintenanceScheduler
        scheduler = MaintenanceScheduler(data_dir)
        if scheduler.claim_if_due(config.db_maintenance_interval_days):
            log_info("Auto database maintenance: interval trigger")
            handle_db_maintenance(scheduler=scheduler)
    except Exception as e:
        log_warn(f"Auto database maintenance check failed: {e}")


def handle_reconcile(scope: str):
    """
    Run gap detection and enqueue discovered gaps for sync.

    Args:
        scope: "all" (all scenes), "recent" (last 24 hours), or "recent_7days" (last 7 days)
    """
    try:
        data_dir = get_plugin_data_dir()

        if not stash_interface:
            log_error("No Stash connection available for reconciliation")
            return
        if not config:
            log_error("No config available for reconciliation")
            return

        if queue_manager is None:
            log_warn("No queue available - running in detection-only mode")

        scope_labels = {
            "all": "all scenes",
            "recent": "scenes added in last 24 hours",
            "missing_metadata": "scenes with missing Plex metadata (all scenes)",
            "recent_7days": "scenes added in last 7 days",
        }
        log_info(f"Starting reconciliation: {scope_labels.get(scope, scope)}")

        from reconciliation.runner import ReconciliationRunner
        runner = ReconciliationRunner(stash_interface, config, data_dir, queue_manager)
        runner.run(scope=scope)

        # Automation: immediately drain whatever reconciliation enqueued.
        # This makes reconcile tasks self-contained (detect + fix) so users
        # don't have to manually run Process Queue afterwards.
        log_info("Reconciliation complete — auto-draining queue now")
        handle_process_queue()

    except Exception as e:
        log_error(f"Reconciliation failed: {e}")
        import traceback
        traceback.print_exc()


def maybe_check_recovery():
    """Check if recovery detection is due and run it if so.

    Called on every plugin invocation (hook or task) BEFORE maybe_auto_reconcile().
    If circuit breaker is OPEN/HALF_OPEN and check interval has elapsed, probes
    Plex health and transitions circuit breaker state based on result.

    This is a lightweight check when circuit is CLOSED (reads circuit state only).
    Only creates PlexClient and runs health check when recovery probe is actually due.
    """
    if not config or not worker:
        return

    try:
        # Quick check: if circuit is CLOSED, nothing to recover
        circuit_state = worker.circuit_breaker.state
        from worker.circuit_breaker import CircuitState
        if circuit_state == CircuitState.CLOSED:
            return

        data_dir = get_plugin_data_dir()
        from worker.recovery import RecoveryScheduler
        from worker.outage_history import OutageHistory

        outage_history = OutageHistory(data_dir)
        scheduler = RecoveryScheduler(data_dir, outage_history=outage_history)

        if not scheduler.should_check_recovery(circuit_state):
            return

        # Recovery probe is due - run health check
        from plex.client import PlexClient
        from plex.health import check_plex_health

        client = PlexClient(
            url=config.plex_url,
            token=config.plex_token,
            connect_timeout=5.0,
            read_timeout=5.0
        )

        is_healthy, latency_ms = check_plex_health(client, timeout=5.0)
        scheduler.record_health_check(is_healthy, latency_ms, worker.circuit_breaker)

        # Log queue drain info if recovery completed
        if is_healthy and worker.circuit_breaker.state == CircuitState.CLOSED:
            pending = queue_manager.get_queue().size if queue_manager else 0
            if pending > 0:
                log_info(f"Queue will drain automatically ({pending} jobs pending)")

    except Exception as e:
        log_debug(f"Recovery check failed: {e}")


def maybe_auto_reconcile():
    """Check if auto-reconciliation is due and run it if so.

    Called on every plugin invocation (hook or task). Checks:
    1. If this is the first invocation since Stash startup -> run recent scope
    2. If reconcile_interval has elapsed -> run configured scope

    This is a lightweight check (reads one JSON file) that only triggers
    the heavier gap detection when reconciliation is actually due.
    """
    if not config or config.reconcile_interval == 'never':
        return

    if not stash_interface or not queue_manager:
        return

    try:
        data_dir = get_plugin_data_dir()
        from reconciliation.scheduler import ReconciliationScheduler

        scheduler = ReconciliationScheduler(data_dir)

        from reconciliation.runner import ReconciliationRunner

        # Check interval trigger first (AUTO-01) when configured so the 1-hour
        # startup check never shadows configured interval/scope.
        if config.reconcile_interval != 'never':
            if scheduler.claim_if_due(config.reconcile_interval, is_startup=False):
                # Map config scope to engine scope (AUTO-03)
                scope_map = {'all': 'all', '24h': 'recent', '7days': 'recent_7days'}
                engine_scope = scope_map.get(config.reconcile_scope, 'recent')
                log_info(f"Auto-reconciliation: interval trigger ({config.reconcile_interval}, scope: {config.reconcile_scope})")
                ReconciliationRunner(stash_interface, config, data_dir, queue_manager).run(
                    scope=engine_scope, is_startup=False
                )
                return

        # Startup trigger fallback (AUTO-02): only when interval is 'never'
        # or on first boot when last_run_time == 0.0.
        if config.reconcile_interval == 'never' or scheduler.load_state().last_run_time == 0.0:
            if scheduler.claim_if_due('never', is_startup=True):
                log_info("Auto-reconciliation: startup trigger (recent scenes)")
                ReconciliationRunner(stash_interface, config, data_dir, queue_manager).run(
                    scope="recent", is_startup=True
                )
                return

    except Exception as e:
        log_warn(f"Auto-reconciliation check failed: {e}")


def handle_outage_summary():
    """Display outage history and metrics (MTTR, MTBF, availability)."""
    try:
        data_dir = get_plugin_data_dir()

        from worker.outage_history import (
            OutageHistory,
            calculate_outage_metrics,
            format_duration,
            format_elapsed_since
        )

        history = OutageHistory(data_dir)
        records = history.get_history()

        if not records:
            log_info("No outages recorded")
            return

        # Calculate metrics
        metrics = calculate_outage_metrics(records)

        log_info("=== Outage Summary Report ===")
        log_info(f"Total outages tracked: {len(records)}")
        log_info(f"Completed outages: {metrics['outage_count']}")
        log_info(f"Total downtime: {format_duration(metrics['total_downtime'])}")

        if metrics['outage_count'] > 0:
            log_info(f"MTTR (Mean Time To Repair): {format_duration(metrics['mttr'])}")

        if metrics['mtbf'] > 0:
            log_info(f"MTBF (Mean Time Between Failures): {format_duration(metrics['mtbf'])}")
            log_info(f"Availability: {metrics['availability']:.2f}%")

        # Check for ongoing outage
        current = history.get_current_outage()
        if current:
            log_info(f"ONGOING: started {format_elapsed_since(current.started_at)}")

        # Show last 10 outages
        log_info("=== Recent Outages ===")
        recent = records[-10:]
        recent.reverse()

        for idx, record in enumerate(recent, 1):
            import datetime
            start_dt = datetime.datetime.fromtimestamp(record.started_at)
            start_str = start_dt.strftime('%Y-%m-%d %H:%M:%S')

            if record.ended_at is None:
                duration_str = "ONGOING"
            else:
                duration_str = format_duration(record.duration)

            jobs_str = f", jobs_affected={record.jobs_affected}" if record.jobs_affected > 0 else ""
            log_info(f"{idx}. {start_str} - {duration_str}{jobs_str}")

        log_info("=== End Report ===")

    except Exception as e:
        log_error(f"Failed to generate outage summary: {e}")
        import traceback
        traceback.print_exc()


def handle_recover_outage_jobs():
    """Re-queue DLQ jobs that failed during last Plex outage (PlexServerDown only)."""
    try:
        data_dir = get_plugin_data_dir()

        from worker.outage_history import (
            OutageHistory,
            format_duration,
            format_elapsed_since
        )
        from sync_queue.dlq_recovery import (
            get_outage_dlq_entries,
            recover_outage_jobs,
            get_error_types_for_recovery
        )
        from sync_queue.dlq import DeadLetterQueue

        # Load outage history
        history = OutageHistory(data_dir)
        records = history.get_history()

        if not records:
            log_info("No outage history found - nothing to recover")
            return

        # Filter to completed outages only (ended_at is not None)
        completed = [r for r in records if r.ended_at is not None]

        if not completed:
            log_info("No completed outages found - recovery requires a resolved outage")
            return

        # Get last completed outage
        last_outage = completed[-1]

        log_info(f"Recovering DLQ jobs from outage: {format_duration(last_outage.duration)} (ended {format_elapsed_since(last_outage.ended_at)})")

        # Conservative default: PlexServerDown only
        error_types = get_error_types_for_recovery(include_optional=False)
        log_info(f"Recovery filter: {', '.join(error_types)}")

        # Query DLQ for entries in outage window
        dlq = DeadLetterQueue(data_dir)
        entries = get_outage_dlq_entries(
            dlq,
            last_outage.started_at,
            last_outage.ended_at,
            error_types
        )

        if not entries:
            log_info("No recoverable DLQ entries found for last outage window")
            return

        log_info(f"Found {len(entries)} DLQ entries to evaluate")

        # Get queue for re-enqueuing
        if not queue_manager:
            log_error("Queue manager not initialized")
            return

        queue = queue_manager.get_queue()
        if queue is None:
            log_error("Queue not available")
            return

        # Create PlexClient instance (same pattern as handle_health_check)
        if not config:
            log_error("No config available for Plex client")
            return

        from plex.client import PlexClient

        plex_client = PlexClient(
            url=config.plex_url,
            token=config.plex_token,
            connect_timeout=5.0,
            read_timeout=30.0
        )

        # Recover jobs
        result = recover_outage_jobs(
            entries,
            queue,
            stash_interface,
            plex_client,
            data_dir
        )

        # Log detailed results
        log_info(
            f"Recovery complete: {result.recovered} recovered, "
            f"{result.skipped_already_queued} already queued, "
            f"{result.skipped_plex_down} skipped (Plex down), "
            f"{result.skipped_scene_missing} skipped (scene missing), "
            f"{result.failed} failed"
        )

        if result.recovered > 0:
            log_info(f"Re-queued scene IDs: {result.recovered_scene_ids}")

    except Exception as e:
        log_error(f"Failed to recover outage jobs: {e}")
        import traceback
        traceback.print_exc()


def handle_retry_not_found_jobs():
    """Re-queue DLQ jobs that failed with PlexNotFound, regardless of outage history.

    Also re-queues PermanentError entries whose recorded failure was an
    auth/rate-limit/network/timeout condition during deferred hydration
    (see is_recoverable_hydration_failure()) — these were dead-lettered on
    their first attempt by the pre-fix hydration error classification and
    are otherwise stuck forever, since neither this task's PlexNotFound
    filter nor handle_recover_outage_jobs()'s PlexServerDown filter covers
    them.

    PlexNotFound isn't tied to a Plex-down outage the way PlexServerDown is —
    it means the scene simply wasn't in Plex's library yet when we looked.
    By the time a user runs this task, Plex has very likely indexed it on a
    subsequent scan. Unlike handle_recover_outage_jobs(), this skips the
    outage-window filter entirely (it would exclude nearly everything, since
    these entries usually have nothing to do with a recorded outage).
    """
    try:
        data_dir = get_plugin_data_dir()

        from sync_queue.dlq_recovery import (
            get_dlq_entries_by_error_types,
            is_recoverable_hydration_failure,
            recover_outage_jobs,
            RECOVERABLE_HYDRATION_ERROR_TYPE,
        )
        from sync_queue.dlq import DeadLetterQueue

        log_info(
            "Retry filter: PlexNotFound, "
            f"{RECOVERABLE_HYDRATION_ERROR_TYPE} (auth/hydration failures only)"
        )

        dlq = DeadLetterQueue(data_dir)
        not_found_entries = get_dlq_entries_by_error_types(dlq, ["PlexNotFound"])
        permanent_entries = get_dlq_entries_by_error_types(
            dlq, [RECOVERABLE_HYDRATION_ERROR_TYPE]
        )
        hydration_entries = [
            e for e in permanent_entries if is_recoverable_hydration_failure(e)
        ]

        entries = not_found_entries + hydration_entries

        if not entries:
            log_info(
                "No PlexNotFound DLQ entries found and no recoverable "
                "auth/hydration failures found"
            )
            return

        log_info(
            f"Found {len(not_found_entries)} PlexNotFound and "
            f"{len(hydration_entries)} recoverable auth/hydration failure "
            f"DLQ entries to evaluate"
        )

        if not queue_manager:
            log_error("Queue manager not initialized")
            return

        queue = queue_manager.get_queue()
        if queue is None:
            log_error("Queue not available")
            return

        if not config:
            log_error("No config available for Plex client")
            return

        from plex.client import PlexClient

        plex_client = PlexClient(
            url=config.plex_url,
            token=config.plex_token,
            connect_timeout=5.0,
            read_timeout=30.0
        )

        # Recover jobs — same three-gate validation (Plex health, dedup,
        # scene existence) as handle_recover_outage_jobs(), just without the
        # outage-window pre-filter on the DLQ query above.
        result = recover_outage_jobs(
            entries,
            queue,
            stash_interface,
            plex_client,
            data_dir
        )

        # Report the two categories separately so the operator can see what
        # kind of recovery happened. recovered_scene_ids doesn't retain which
        # source list an entry came from, so cross-reference by scene_id.
        not_found_scene_ids = {e['scene_id'] for e in not_found_entries}
        hydration_scene_ids = {e['scene_id'] for e in hydration_entries}
        recovered_not_found = sum(
            1 for sid in result.recovered_scene_ids if sid in not_found_scene_ids
        )
        recovered_hydration = sum(
            1 for sid in result.recovered_scene_ids if sid in hydration_scene_ids
        )

        log_info(
            f"Retry complete: {result.recovered} recovered "
            f"({recovered_not_found} not-found, {recovered_hydration} auth/hydration), "
            f"{result.skipped_already_queued} already queued, "
            f"{result.skipped_plex_down} skipped (Plex down), "
            f"{result.skipped_scene_missing} skipped (scene missing), "
            f"{result.failed} failed"
        )

        if result.recovered > 0:
            log_info(f"Re-queued scene IDs: {result.recovered_scene_ids}")

    except Exception as e:
        log_error(f"Failed to retry not-found jobs: {e}")
        import traceback
        traceback.print_exc()


def handle_health_check():
    """Check Plex server connectivity and circuit breaker status."""
    try:
        data_dir = get_plugin_data_dir()
        log_info("=== Plex Health Check ===")

        # Report circuit breaker state
        from worker.circuit_breaker import CircuitBreaker
        cb_file = os.path.join(data_dir, 'circuit_breaker.json')
        cb_status = CircuitBreaker.load_status(cb_file)
        log_info(f"Circuit Breaker State: {cb_status['state'].upper()}")
        if cb_status['is_open'] and cb_status['opened_at']:
            elapsed = time.time() - cb_status['opened_at']
            log_info(f"Circuit opened {int(elapsed / 60)}m {int(elapsed % 60)}s ago")

        # Test Plex connectivity with health probe
        if not config:
            log_error("No config available for health check")
            return

        from plex.client import PlexClient
        from plex.health import check_plex_health

        client = PlexClient(
            url=config.plex_url,
            token=config.plex_token,
            connect_timeout=5.0,
            read_timeout=5.0
        )

        is_healthy, latency_ms = check_plex_health(client, timeout=5.0)

        if is_healthy:
            log_info(f"Plex is HEALTHY (responded in {latency_ms:.0f}ms)")
        else:
            log_warn("Plex is UNREACHABLE")
            log_info("Verify Plex URL and network connectivity")

        # Report queue size
        if queue_manager:
            pending = queue_manager.get_queue().size
            if pending > 0:
                log_info(f"Queue: {pending} pending items")

                if cb_status['is_open']:
                    log_warn(f"{pending} jobs waiting for Plex to recover")
            else:
                log_info("Queue: empty")

        log_info("=== Health Check Complete ===")

    except Exception as e:
        log_error(f"Health check failed: {e}")
        import traceback
        traceback.print_exc()


# Task modes that drain the queue; scheduled db maintenance piggybacks on them.
_DB_MAINTENANCE_PIGGYBACK_MODES = {
    'process_queue', 'reconcile_all', 'reconcile_recent',
    'reconcile_missing_metadata', 'reconcile_7days',
}

# Dispatch table for management modes (no Stash connection needed)
_MANAGEMENT_HANDLERS = {
    'queue_status': lambda args: handle_queue_status(),
    'clear_queue': lambda args: handle_clear_queue(),
    'clear_match_cache': lambda args: handle_clear_match_cache(),
    'clear_dlq': lambda args: handle_clear_dlq(),
    'purge_dlq': lambda args: handle_purge_dlq(args.get('days', 30)),
    'process_queue': lambda args: handle_process_queue(),
    'db_maintenance': lambda args: handle_db_maintenance(),
    'reconcile_all': lambda args: handle_reconcile('all'),
    'reconcile_recent': lambda args: handle_reconcile('recent'),
    'reconcile_missing_metadata': lambda args: handle_reconcile('missing_metadata'),
    'reconcile_7days': lambda args: handle_reconcile('recent_7days'),
    'health_check': lambda args: handle_health_check(),
    'outage_summary': lambda args: handle_outage_summary(),
    'recover_outage_jobs': lambda args: handle_recover_outage_jobs(),
    'retry_not_found': lambda args: handle_retry_not_found_jobs(),
}


def handle_task(task_args: dict, stash=None):
    """Handle manual task trigger from Stash UI.

    Args:
        task_args: Task arguments (mode determines operation)
        stash: StashInterface for API calls (required for sync modes)
    """
    mode = task_args.get('mode', 'recent')
    log_info(f"Task starting with mode: {mode}")

    handler = _MANAGEMENT_HANDLERS.get(mode)
    if handler:
        handler(task_args)
        return

    if mode == 'sync_library':
        handle_library_sync(task_args.get('library'), stash)
        return

    if mode == 'sync_scenes':
        handle_scene_sync(task_args.get('scene_ids'), stash)
        return

    # Sync tasks require Stash connection
    handle_bulk_sync(mode, stash)


def _parse_library_names(raw) -> list:
    """The library argument as a list of names: a list, or one name, or
    several separated by commas (as plex_library takes them)."""
    if raw is None:
        return []
    items = raw if isinstance(raw, (list, tuple)) else str(raw).split(',')
    names = []
    for item in items:
        name = str(item).strip()
        if name and name not in names:
            names.append(name)
    return names


def handle_library_sync(raw_names, stash):
    """Sync All, for the named Plex libraries only (the settings window's
    "Sync now" button).

    The worker only searches the libraries in plex_library when it is set,
    so a library outside it is refused rather than queued to fail.
    """
    names = _parse_library_names(raw_names)
    if not names:
        log_warn("Sync library: no library name given")
        return
    configured = list(getattr(config, 'plex_libraries', None) or []) if config else []
    if configured:
        known = {c.strip().lower() for c in configured}
        outside = [n for n in names if n.strip().lower() not in known]
        if outside:
            log_error(
                f"Sync library: {', '.join(outside)} not in the plex_library setting, so "
                f"the plugin doesn't update it; add it there first"
            )
            names = [n for n in names if n.strip().lower() in known]
            if not names:
                return
    log_info(f"Syncing Plex library: {', '.join(names)}")
    handle_bulk_sync('all', stash, libraries=names)


# Most scene IDs one sync_scenes run accepts, and how many it fetches per query.
_MAX_SYNC_SCENE_IDS = 5000
_SCENE_ID_CHUNK = 100


def _parse_scene_ids(raw) -> list:
    """Turn the scene_ids argument into a list of unique positive ints.

    Accepts a list (what the UI sends), a single ID, or a comma-separated
    string, so the mode can also be driven by hand. Order is kept; anything
    that isn't a positive whole number is dropped.
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = raw.split(',')
    elif not isinstance(raw, (list, tuple)):
        raw = [raw]
    ids, seen = [], set()
    for value in raw:
        if isinstance(value, bool):
            continue
        try:
            scene_id = int(str(value).strip())
        except (TypeError, ValueError):
            continue
        if scene_id > 0 and scene_id not in seen:
            seen.add(scene_id)
            ids.append(scene_id)
    return ids


def _fetch_scenes_by_ids(scene_ids: list, stash) -> list:
    """Fetch the given scenes with _BATCH_FRAGMENT, a bounded chunk at a time.

    Stash fails a whole findScenes(ids:) query when any one ID doesn't exist
    (a scene deleted since it was selected), so a chunk that fails is fetched
    again one scene at a time; findScene returns null for a missing scene.
    A lone ID (the scene page's button) goes straight to findScene.
    """
    many = f"""
        query Stash2PlexScenesById($ids: [ID!], $filter: FindFilterType) {{
            findScenes(ids: $ids, filter: $filter) {{
                scenes {{ {_BATCH_FRAGMENT} }}
            }}
        }}
    """
    one = f"""
        query Stash2PlexSceneById($id: ID!) {{
            findScene(id: $id) {{ {_BATCH_FRAGMENT} }}
        }}
    """
    scenes = []
    for start in range(0, len(scene_ids), _SCENE_ID_CHUNK):
        chunk = [str(i) for i in scene_ids[start:start + _SCENE_ID_CHUNK]]
        if len(chunk) > 1:
            try:
                data = stash.call_GQL(many, {
                    'ids': chunk,
                    'filter': {'per_page': len(chunk), 'page': 1},
                }) or {}
                scenes.extend((data.get('findScenes') or {}).get('scenes') or [])
                continue
            except Exception as e:
                log_debug(f"Sync to Plex: batch fetch failed ({e}); fetching {len(chunk)} scenes one by one")
        for scene_id in chunk:
            scene = (stash.call_GQL(one, {'id': scene_id}) or {}).get('findScene')
            if scene:
                scenes.append(scene)
    return scenes


def handle_scene_sync(raw_ids, stash):
    """Queue specific scenes for a Plex sync, chosen in the Stash UI.

    This is the "Sync to Plex" button: unlike the bulk modes it skips the
    already-synced check, because the user asked for these scenes by hand.
    The caller's usual queue drain then processes the jobs.
    """
    from validation.scene_extractor import (
        extract_scene_metadata, get_scene_file_path, get_scene_file_paths,
    )

    if not stash:
        log_error("No Stash connection available")
        return

    scene_ids = _parse_scene_ids(raw_ids)
    if not scene_ids:
        log_warn("Sync to Plex: no valid scene IDs given")
        return
    if len(scene_ids) > _MAX_SYNC_SCENE_IDS:
        log_warn(
            f"Sync to Plex: {len(scene_ids)} scenes requested, syncing the first "
            f"{_MAX_SYNC_SCENE_IDS}; run it again for the rest"
        )
        scene_ids = scene_ids[:_MAX_SYNC_SCENE_IDS]

    try:
        scenes = _fetch_scenes_by_ids(scene_ids, stash)
    except Exception as e:
        log_error(f"Sync to Plex: could not fetch scenes from Stash: {e}")
        return

    found = {str(s.get('id')) for s in scenes if s.get('id')}
    not_found = [i for i in scene_ids if str(i) not in found]

    queued = already_queued = no_file = 0
    for scene in scenes:
        scene_id = scene.get('id')
        if not scene_id:
            continue
        file_path = get_scene_file_path(scene)
        if not file_path:
            no_file += 1
            continue
        job_data = extract_scene_metadata(
            scene,
            include_disambiguation=getattr(config, 'performer_disambiguation', False) is True,
        )
        job_data['path'] = file_path
        job_data['file_paths'] = get_scene_file_paths(scene)
        # Not deduplicated against recently completed syncs: the user asked
        # for these scenes again, so a sync in the last week doesn't count.
        result = queue_manager.try_enqueue(
            int(scene_id), "metadata", job_data, dedup_recently_completed=False)
        if result.enqueued:
            queued += 1
        else:
            already_queued += 1

    noun = "scene" if queued == 1 else "scenes"
    parts = []
    if already_queued:
        parts.append(f"{already_queued} already in queue")
    if no_file:
        parts.append(f"{no_file} without files")
    if not_found:
        shown = ", ".join(str(i) for i in not_found[:10])
        more = f" and {len(not_found) - 10} more" if len(not_found) > 10 else ""
        parts.append(f"{len(not_found)} not found in Stash ({shown}{more})")
    log_info(f"Sync to Plex: queued {queued} {noun}" + (f" ({'; '.join(parts)})" if parts else ""))


def handle_bulk_sync(mode: str, stash, libraries=None, force: bool = False):
    """Batch-query scenes from Stash and enqueue them for Plex sync.

    Args:
        mode: 'all' for every scene in Plex, 'force_all' to re-sync every scene
            in Plex ignoring sync timestamps and the 7-day completed dedup window,
            'recent' for last 24 hours.
        stash: StashInterface for GQL queries.
        libraries: With 'all'/'force_all', these Plex libraries instead of plex_library.
        force: Bypass sync timestamps and completed-job deduplication.
    """
    from validation.scene_extractor import (
        extract_scene_metadata, get_scene_file_path, get_scene_file_paths,
    )

    if not stash:
        log_error("No Stash connection available")
        return

    if mode == 'force_all':
        force = True
        mode = 'all'

    try:
        scenes = _fetch_scenes_for_sync(mode, stash, libraries=libraries)
        if not scenes:
            log_info("No scenes found to sync")
            return

        log_info(f"Found {len(scenes)} scenes to sync")
        if force:
            log_info("Force sync enabled: ignoring sync timestamps and 7-day completed deduplication")

        data_dir = get_plugin_data_dir()
        current_timestamps = {} if force else load_sync_timestamps(data_dir)
        queued = 0
        skipped = 0
        already_synced = 0
        already_queued = 0

        for scene in scenes:
            scene_id = scene.get('id')
            if not scene_id:
                continue

            file_path = get_scene_file_path(scene)
            if not file_path:
                skipped += 1
                continue

            if not force and _is_already_synced(scene, int(scene_id), current_timestamps):
                already_synced += 1
                continue

            job_data = extract_scene_metadata(
                scene,
                include_disambiguation=getattr(config, 'performer_disambiguation', False) is True,
            )
            job_data['path'] = file_path
            job_data['file_paths'] = get_scene_file_paths(scene)
            if scene.get('_plex_listing'):
                job_data['plex_listing'] = scene['_plex_listing']

            result = queue_manager.try_enqueue(
                int(scene_id),
                "metadata",
                job_data,
                dedup_recently_completed=not force,
            )
            if result.enqueued:
                queued += 1
            else:
                already_queued += 1

        parts = [f"Queued {queued} scenes for sync"]
        if already_synced:
            parts.append(f"{already_synced} already synced")
        if already_queued:
            parts.append(f"{already_queued} already in queue")
        if skipped:
            parts.append(f"{skipped} without files")
        log_info(parts[0] + (" (" + ", ".join(parts[1:]) + ")" if len(parts) > 1 else ""))

    except Exception as e:
        log_error(f"Task error: {e}")
        import traceback
        traceback.print_exc()


# Batch query fragment for bulk sync — all needed fields in one call
_BATCH_FRAGMENT = """
    id
    title
    details
    date
    director
    rating100
    updated_at
    files { path }
    studio { name }
    performers { name disambiguation }
    tags { name }
    paths { screenshot preview }
"""


def _fetch_scenes_for_sync(mode: str, stash, libraries=None) -> list:
    """Fetch scenes from Stash based on sync mode.

    'all' starts from the files in the configured Plex libraries and fetches
    only the Stash scenes for those (reconciliation.plex_first): only files
    Plex has can be synced, and asking Stash for every scene at once can
    exhaust its memory on a large library.
    """
    if mode == 'all':
        return _plex_first_scenes(stash, libraries=libraries)

    import datetime
    yesterday = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    log_info(f"Fetching scenes updated since {yesterday}...")
    return stash.find_scenes(
        f={"updated_at": {"value": yesterday, "modifier": "GREATER_THAN"}},
        fragment=_BATCH_FRAGMENT
    ) or []


def _plex_first_scenes(stash, libraries=None) -> list:
    """Stash scenes for the files in Plex, with the match cache primed."""
    from reconciliation.plex_first import collect

    if config is None:
        log_error("Plugin not configured; cannot list Plex libraries")
        return []
    log_info("Listing the files in Plex and finding them in Stash...")
    try:
        result = collect(config, stash, _BATCH_FRAGMENT, libraries=libraries)
    except Exception as e:
        log_error(f"Could not list Plex's files or find them in Stash: {e}")
        return []
    _prime_match_cache(result)
    _note_plex_listing(result)
    return result.scenes


def _note_plex_listing(result) -> None:
    """Note on each scene which of the listed libraries hold its file.

    The worker skips the listed libraries that don't, instead of searching
    each of them for a file the listing just showed isn't there. Libraries
    that weren't listed are still searched.
    """
    listed = list(result.libraries or [])
    if not listed:
        return
    for scene in result.scenes:
        from validation.scene_extractor import get_scene_file_paths
        paths = get_scene_file_paths(scene)
        if not paths:
            continue
        holding = sorted({
            entry.library
            for path in paths
            for entry in result.plex_files.get(path) or []
        })
        scene['_plex_listing'] = {'libraries': listed, 'holding': holding}


def _prime_match_cache(result) -> None:
    """Record which Plex item holds each scene's file, as found in the listing,
    so the worker fetches that item directly instead of searching for it.
    A wrong entry is dropped by the matcher the first time it fails."""
    try:
        from plex.cache import MatchCache
        cache = MatchCache(get_plugin_data_dir())
    except Exception as e:
        log_debug(f"Match cache unavailable, not priming it: {e}")
        return
    primed = 0
    try:
        for scene in result.scenes:
            from validation.scene_extractor import get_scene_file_paths
            for path in get_scene_file_paths(scene):
                for entry in result.plex_files.get(path) or []:
                    cache.set_match(entry.library, path, entry.key)
                    primed += 1
    except Exception as e:
        log_debug(f"Priming the match cache stopped early: {e}")
    finally:
        try:
            cache.close()
        except Exception:
            pass
    log_debug(f"Primed the match cache with {primed} Plex item(s)")


def _is_already_synced(scene: dict, scene_id: int, timestamps: dict) -> bool:
    """Check if a scene was already synced since its last update."""
    scene_updated_at = scene.get('updated_at')
    if not scene_updated_at or not timestamps:
        return False
    last_synced = timestamps.get(scene_id)
    if not last_synced:
        return False
    try:
        from datetime import datetime
        dt = datetime.fromisoformat(scene_updated_at.replace('Z', '+00:00'))
        return dt.timestamp() <= last_synced
    except (ValueError, AttributeError):
        return False


def is_scan_job_running(stash) -> bool:
    """Check if a scan/generate job is running in Stash.

    Delegates to hooks.handlers.is_scan_running to avoid duplication.
    """
    from hooks.handlers import is_scan_running
    return is_scan_running(stash)


def handle_settings_op(args: dict, input_data: dict) -> None:
    """Answer a request from the settings window (ui/stash2plex-settings.js).

    The window calls Stash's runPluginOperation; whatever is printed here is
    what it gets back, as {"output": ...} or {"error": "..."}.
    """
    from plex.settings_ops import SettingsOpError, run

    op = str(args.get("settings_op"))
    conn = input_data.get("server_connection") or {}
    stash_gql = None
    if conn:
        stash = DirectStashInterface(conn)
        stash_gql = lambda query, variables=None: stash._gql(query, variables, timeout=60)  # noqa: E731
    try:
        result = run(op, args, stash_gql=stash_gql)
        print(json.dumps({"output": result}))
    except SettingsOpError as e:
        print(json.dumps({"error": str(e)}))
    except Exception as e:
        log_error(f"Settings operation '{op}' failed: {e}")
        print(json.dumps({"error": f"{op} failed: {e}"}))


def main():
    """Main entry point for Stash plugin."""
    # Read input from stdin (Stash plugin protocol)
    try:
        raw_input = sys.stdin.read()
        input_data = json.loads(raw_input)
    except json.JSONDecodeError as e:
        log_error(f"JSON decode error: {e}")
        print(json.dumps({"error": f"Invalid JSON input: {e}"}))
        sys.exit(1)

    # Check args first - for hooks, check if scan is running before heavy init
    args = input_data.get("args", {})
    is_hook = "hookContext" in args

    # Settings window operations answer at once, without the queue or worker.
    if isinstance(args, dict) and args.get("settings_op"):
        handle_settings_op(args, input_data)
        return

    # temp_stash holds the pre-created StashInterface for hook invocations so it
    # can be reused by extract_config_from_input() rather than opening a second
    # connection to Stash. This avoids duplicate GQL calls (version + apiKey) that
    # add CPU/goroutine load on Stash while it may be handling concurrent outbound
    # HTTPS connections (e.g. stashdb.org scraping), which can cause TLS timeout.
    temp_stash = None

    # Hooks must be near-zero overhead unless this is the explicit
    # identification-complete event (Scene.Update.Post with stash_ids).
    # Any other hook exits immediately before init/network work.
    if is_hook:
        hook_context = args.get("hookContext", {})
        hook_type = hook_context.get("type", "")
        hook_input = hook_context.get("input") or {}
        is_identification = hook_type == "Scene.Update.Post" and 'stash_ids' in hook_input

        if not is_identification:
            print(json.dumps({"output": "ok"}))
            return

        # Identification event: create stash interface for downstream work.
        temp_stash = get_stash_interface(input_data)

    # Concurrency cap: acquire a process slot before any expensive init.
    # This bounds the number of concurrent Stash2Plex.py processes to
    # STASH2PLEX_MAX_CONCURRENT_PROCESSES (default 5). Hook processes that
    # arrive while all slots are taken exit immediately (<5 ms) without
    # loading Python modules, fetching config from Stash, or touching Plex.
    # Slots are backed by platform lockfiles and are automatically released on
    # process exit (including crash / OOM-kill), so no cleanup is needed.
    global _process_guard
    try:
        from sync_queue.process_guard import ProcessGuard
        _data_dir_for_guard = get_plugin_data_dir()
        _process_guard = ProcessGuard(_data_dir_for_guard)
        if not _process_guard.acquire():
            msg = (f"Process concurrency cap reached ({_process_guard.max_processes}) — "
                   "exiting; existing process(es) will drain the queue")
            if is_hook:
                log_trace(msg)
            else:
                # A task the user started (a button or Plugin Tasks) did
                # nothing: say so where they will look.
                mode = args.get('mode', '') if isinstance(args, dict) else ''
                log_warn(
                    f"Task '{mode}' not run: {_process_guard.max_processes} Stash2Plex "
                    "processes are already running (the limit); try again when they finish"
                )
            print(json.dumps({"output": "ok"}))
            return
        log_trace(f"Process slot {_process_guard._held_slot} acquired (pid={os.getpid()})")
    except Exception as _guard_err:
        # Guard failures are non-fatal: log and continue without the cap.
        log_debug(f"ProcessGuard init failed ({_guard_err}), proceeding without concurrency cap")
        _process_guard = None

    # Initialize on first call
    global queue_manager, config
    if queue_manager is None:
        # Pass temp_stash (if created above) to reuse the existing connection and
        # avoid creating a second StashInterface with its own 2 GQL calls to Stash.
        config_dict = extract_config_from_input(input_data, existing_stash=temp_stash)
        init_success = initialize(config_dict, resume_orphaned=not is_hook, start_worker=not is_hook)
        if not init_success:
            # Initialization failed (config validation error)
            # Lock was never acquired or was released, safe to exit
            print(json.dumps({"error": "Configuration validation failed"}))
            return

    # Check if plugin is disabled (config may have loaded but plugin disabled)
    if config and not config.enabled:
        print(json.dumps({"output": "disabled"}))
        return

    # Recovery detection and auto-reconciliation only run for tasks, not hooks.
    # Hooks must return fast (<100ms target) because Stash blocks the save until
    # the plugin process exits. Running these on every hook invocation added
    # unnecessary latency to every scene save.
    if not is_hook:
        maybe_check_recovery()
        maybe_auto_reconcile()

    # Handle hook or task
    if is_hook:
        try:
            handle_hook(args["hookContext"], stash=stash_interface, server_connection=input_data.get('server_connection', {}))
        except Exception as e:
            log_error(f"handle_hook exception: {e}")
            import traceback
            traceback.print_exc()
    elif "mode" in args:
        try:
            handle_task(args, stash=stash_interface)
        except Exception as e:
            log_error(f"handle_task exception: {e}")
            import traceback
            traceback.print_exc()

    # Scheduled database maintenance: tasks only (never hooks), and only after
    # a task that drained the queue and released the worker lock.
    if not is_hook and args.get("mode") in _DB_MAINTENANCE_PIGGYBACK_MODES:
        maybe_run_db_maintenance()

    # Give worker time to process pending jobs before exiting
    # Worker thread is daemon, so it dies when main process exits
    # Skip for hooks — Stash blocks the save until the plugin exits, so waiting
    # here adds latency to every scene save. The worker will drain on the next
    # task invocation or via 'Process Queue'.
    # Skip for management tasks that don't enqueue work
    # Skip if worker lock was not acquired (another process is draining)
    management_modes = {'clear_queue', 'clear_dlq', 'purge_dlq', 'queue_status', 'process_queue', 'db_maintenance', 'reconcile_all', 'reconcile_recent', 'reconcile_missing_metadata', 'reconcile_7days', 'health_check', 'outage_summary', 'recover_outage_jobs', 'retry_not_found'}
    task_mode = args.get("mode", "") if not is_hook else ""
    if is_hook:
        # Hooks: return immediately after enqueue. Worker drain happens on tasks.
        pass
    elif worker and queue_manager and task_mode not in management_modes and worker._lock_fd is not None:
        import time
        from worker.stats import SyncStats
        from sync_queue.operations import get_stats as get_queue_stats
        queue = queue_manager.get_queue()
        data_dir = get_plugin_data_dir()
        queue_path = os.path.join(data_dir, 'queue')

        # Load stats for dynamic timeout calculation
        stats_path = os.path.join(data_dir, 'stats.json')
        stats = SyncStats.load_from_file(stats_path)

        # Dynamic timeout based on measured processing time.
        # Use pending + in_progress as initial count so we don't exit early when
        # the worker has already dequeued (moved to in_progress) the only pending item.
        try:
            queue_counts = get_queue_stats(queue_path)
            initial_size = queue_counts['pending'] + queue_counts['in_progress']
        except Exception:
            initial_size = queue.size  # Fallback to pending-only count
        max_wait = stats.get_estimated_timeout(initial_size)
        wait_interval = 0.5
        waited = 0
        last_size = initial_size

        # Determine time_per_item for messaging
        time_per_item = stats.avg_processing_time if stats.jobs_processed >= 5 else stats.DEFAULT_TIME_PER_ITEM

        if initial_size > 0:
            if stats.jobs_processed >= 5:
                log_info(f"Processing {initial_size} queued item(s), timeout {max_wait:.0f}s (based on {stats.avg_processing_time:.2f}s/item avg)")
            else:
                log_info(f"Processing {initial_size} queued item(s), timeout {max_wait:.0f}s (using default estimate)")

        while waited < max_wait:
            try:
                # Check both pending AND in_progress: if a job was dequeued (in_progress)
                # but not yet acked, queue.size returns 0 but the job is still being processed.
                try:
                    counts = get_queue_stats(queue_path)
                    size = counts['pending'] + counts['in_progress']
                except Exception:
                    size = queue.size  # Fallback
                if size == 0:
                    break
                # Log progress every 10 items processed
                if last_size - size >= 10:
                    log_info(f"Progress: {initial_size - size}/{initial_size} processed, {size} remaining")
                    last_size = size
                time.sleep(wait_interval)
                waited += wait_interval
            except Exception as e:
                log_error(f"Error checking queue: {e}")
                break

        if waited >= max_wait:
            try:
                counts = get_queue_stats(queue_path)
                remaining = counts['pending'] + counts['in_progress']
            except Exception:
                remaining = queue.size
            if remaining > 0:
                estimated_remaining_time = remaining * time_per_item
                log_warn(
                    f"Timeout after {max_wait:.0f}s with {remaining} items remaining "
                    f"(est. {estimated_remaining_time:.0f}s more needed). "
                    f"Run 'Process Queue' task to continue without timeout limits."
                )

    # Graceful shutdown: stop worker so in-flight items are acked/nacked
    # (prevents auto_resume from re-processing them in next invocation)
    shutdown()
    if _process_guard is not None:
        _process_guard.release()

    # Return empty response (success)
    print(json.dumps({"output": "ok"}))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        shutdown()
        sys.exit(0)
    except Exception as e:
        import traceback
        print(json.dumps({"error": str(e)}))
        traceback.print_exc()
        shutdown()
        sys.exit(1)
