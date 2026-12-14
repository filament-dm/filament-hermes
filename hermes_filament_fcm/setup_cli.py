#!/usr/bin/env python3
"""Setup CLI for hermes-filament-fcm.

Handles the chicken-and-egg problem where `hermes gateway setup` can't
see the plugin until it's in `plugins.enabled`, but the setup wizard is
supposed to handle enabling it.

This script:
  1. Adds 'filament-fcm' to plugins.enabled in config.yaml
  2. Runs the interactive setup (prompts for token, senders, URL)
  3. Restarts the gateway

Usage:
    filament-fcm-setup
"""

import asyncio
import os
import shutil
import sys
import time
from pathlib import Path

from hermes_cli.setup import (
    get_env_value,
    print_header,
    print_info,
    print_success,
    print_warning,
    prompt,
    prompt_yes_no,
    remove_env_value,
    save_env_value,
)

from .filament_api import FilamentAPI
from .relay import keep_filament_beside_relay

# PyYAML on the venv-layout Hermes every existing host runs. Hermes on its newer
# pm-managed layout no longer ships PyYAML and routes all YAML through its own
# ruamel-backed hermes_yaml, which offers the same safe_load/safe_dump. Without
# this fallback the plugin can't even load there: the package __init__ imports
# this module.
try:
    import yaml
except ImportError:
    import hermes_yaml as yaml

PRODUCTION_MCP_URL = "https://api.filament.dm/mcp/agents"

# The Firebase project the gateway registers with. It must be the same project
# the homeserver pushes from, or FCM rejects every token as cross-project and
# the agent is never woken — it connects, looks healthy, and silently answers
# nothing. The plugin defaults to production (see fcm_client), so only other
# homeservers export these; persist them like FILAMENT_MCP_URL below, because
# the gateway starts from .env and never sees the installer's environment.
_FIREBASE_ENV_KEYS = (
    "FILAMENT_FIREBASE_PROJECT_ID",
    "FILAMENT_FIREBASE_API_KEY",
    "FILAMENT_FIREBASE_APP_ID",
    "FILAMENT_FIREBASE_SENDER_ID",
)

# Carried through to .env the same way, so `FILAMENT_TRANSPORT=poll hermes
# filament login ...` leaves a gateway that polls (see poll_transport.py).
_CARRIED_ENV_KEYS = (*_FIREBASE_ENV_KEYS, "FILAMENT_TRANSPORT")


def _find_hermes_home() -> Path:
    """Resolve the Hermes home directory."""
    home = os.environ.get("HERMES_HOME")
    if home:
        return Path(home)
    return Path.home() / ".hermes"


# The plugin id: the install directory under $HERMES_HOME/plugins, the entry in
# plugins.enabled, and the argument to `hermes plugins update`.
# LEGACY_PLUGIN_ID is what it was called before, which an older install
# still has enabled.
#
# Neither the platform name nor the state directory ~/.hermes/filament-fcm/
# follows this id — both keep the old spelling, so renaming moves no state.
PLUGIN_ID = "filament"
LEGACY_PLUGIN_ID = "filament-fcm"


def migrate_enabled(enabled: list) -> list:
    """Return *enabled* with the legacy id replaced by the current one.

    Order is preserved so an unrelated plugin's position never moves, and the id
    is not duplicated if both are somehow listed.
    """
    out = []
    for item in enabled:
        replaced = PLUGIN_ID if item == LEGACY_PLUGIN_ID else item
        if replaced not in out:
            out.append(replaced)
    if PLUGIN_ID not in out:
        out.append(PLUGIN_ID)
    return out


def legacy_dir_is_ours(path: Path) -> bool:
    """True if *path* is a directory holding a copy of this plugin.

    The gate on deleting anything. It must be a real directory (not a symlink,
    which rmtree refuses anyway) containing our package, so a directory that
    merely happens to sit at the legacy path is left alone.
    """
    if path.is_symlink() or not path.is_dir():
        return False
    return (path / "hermes_filament_fcm").is_dir()


def running_from(path: Path) -> bool:
    """True if this module is being executed out of *path*."""
    try:
        Path(__file__).resolve().relative_to(path.resolve())
    except (ValueError, OSError):
        return False
    return True


def retire_legacy_plugin_dir() -> bool:
    """Move an install off the legacy plugin id. True if anything changed.

    No current install: the legacy tree IS the install (what `hermes plugins
    update` on the old id leaves behind), so rename it. That keeps the git remote,
    and on POSIX is safe even when this code is running out of it — the rename
    keeps the inode.

    Current install present: the legacy tree is a leftover, so remove it. Left in
    place it re-arms whenever anything enables that id, and being loaded second it
    overwrites the new plugin's platform entry.

    Never the state directory ~/.hermes/filament-fcm/ — that is a separate path.
    """
    plugins = _find_hermes_home() / "plugins"
    legacy, current = plugins / LEGACY_PLUGIN_ID, plugins / PLUGIN_ID
    if not legacy_dir_is_ours(legacy):
        return False

    if not current.exists():
        try:
            shutil.move(str(legacy), str(current))
        except OSError as exc:
            print_warning(
                f"Could not move {legacy} to {current} ({exc}). Re-run the "
                f"connect command from the Filament app to reinstall."
            )
            return False
        print_info(f"Moved the plugin from {LEGACY_PLUGIN_ID} to {PLUGIN_ID}")
        return True

    if running_from(legacy):
        print_info(
            f"Leaving the old {LEGACY_PLUGIN_ID} directory in place for now — "
            f"this command is running out of it. It is disabled, and the next "
            f"run removes it."
        )
        return False

    try:
        shutil.rmtree(legacy)
    except OSError as exc:
        print_warning(
            f"Could not remove the old plugin directory {legacy} ({exc}). "
            f"Remove it by hand, or it may shadow this install."
        )
        return False
    print_info(f"Retired the old {LEGACY_PLUGIN_ID} plugin directory")
    return True


def migrate_legacy_install() -> None:
    """Enable the current plugin id, then move the tree off the legacy one.

    Config first: if the second step never runs, a leftover tree is disabled and
    inert, whereas a removed tree leaves nothing loadable.
    """
    _enable_plugin()
    retire_legacy_plugin_dir()


def _enable_plugin() -> None:
    """Enable the plugin in config.yaml, migrating off the legacy id."""
    config_path = _find_hermes_home() / "config.yaml"

    if not config_path.exists():
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(
            f"plugins:\n  enabled:\n  - {PLUGIN_ID}\n", encoding="utf-8"
        )
        print_info(f"Created {config_path} with {PLUGIN_ID} enabled")
        return

    with open(config_path, encoding="utf-8") as f:
        config = yaml.safe_load(f) or {}

    plugins = config.setdefault("plugins", {})
    enabled = plugins.get("enabled")
    if not isinstance(enabled, list):
        enabled = []

    migrated = migrate_enabled(enabled)
    if migrated == enabled:
        print_info(f"Plugin {PLUGIN_ID} is already enabled")
        return

    plugins["enabled"] = migrated
    with open(config_path, "w", encoding="utf-8") as f:
        yaml.safe_dump(config, f, default_flow_style=False)

    if LEGACY_PLUGIN_ID in enabled:
        print_info(f"Renamed {LEGACY_PLUGIN_ID} to {PLUGIN_ID} in {config_path}")
    else:
        print_info(f"Enabled {PLUGIN_ID} in {config_path}")


# Hermes ships CLI-shaped display defaults: a message sent mid-run interrupts
# the task and posts an "Interrupting current task" ack, mid-turn assistant
# text ("I'll check the recent messages first.") is relayed as messages, and
# where display.show_reasoning is on (Hermes's CLI defaults it on, and some
# hosted images, e.g. Nous cloud, set it globally) the model's reasoning is
# prepended to every reply. In a chat room all of it reads as noise, so an
# install gets quieter values. Only absent keys are written, so an explicit
# choice survives (including one made with Hermes's /reasoning command, which
# writes the same per-platform key). The interim and reasoning gates are scoped
# to our platform, and a per-platform value beats the global one; the busy
# knobs have no per-platform form in Hermes, and the gateway reads them at start.
PLATFORM_NAME = "filament-fcm"
_BUSY_DEFAULTS = {"busy_input_mode": "queue", "busy_ack_enabled": False}
_PLATFORM_DISPLAY_DEFAULTS = {
    "interim_assistant_messages": False,
    "show_reasoning": False,
}


def _subdict(parent: dict, key: str) -> dict:
    child = parent.get(key)
    if not isinstance(child, dict):
        child = parent[key] = {}
    return child


def seed_display_defaults(*, announce: bool = True) -> list[str]:
    """Fill in the chat-friendly display settings config.yaml doesn't set yet.

    Runs from setup and again when the gateway connects, so an agent installed
    before a default was added picks it up without re-running setup. Returns the
    dotted keys written (empty when nothing was missing); ``announce=False``
    skips the setup-console line for callers that log instead.
    """
    config_path = _find_hermes_home() / "config.yaml"
    config: dict = {}
    if config_path.exists():
        with open(config_path, encoding="utf-8") as f:
            config = yaml.safe_load(f) or {}

    display = _subdict(config, "display")
    ours = _subdict(_subdict(display, "platforms"), PLATFORM_NAME)
    missing = {k: v for k, v in _BUSY_DEFAULTS.items() if k not in display}
    missing_ours = {
        k: v for k, v in _PLATFORM_DISPLAY_DEFAULTS.items() if k not in ours
    }
    if not missing and not missing_ours:
        return []

    display.update(missing)
    ours.update(missing_ours)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with open(config_path, "w", encoding="utf-8") as f:
        yaml.safe_dump(config, f, default_flow_style=False)
    if announce:
        print_info(f"Set chat display defaults in {config_path}")
    return [f"display.{k}" for k in missing] + [
        f"display.platforms.{PLATFORM_NAME}.{k}" for k in missing_ours
    ]


# JSON-RPC codes from the agents MCP. -32002: token valid but the account
# doesn't exist yet ("reserved" — the principal hasn't finished the connect
# flow). Anything else (e.g. -32001) means the token isn't usable.
_RESERVED_CODE = -32002

# How long to keep trying an endpoint that never answers before giving up.
# Generous, because a laptop waking from sleep or a VPN reconnecting can take
# tens of seconds and neither means the URL is wrong.
UNREACHABLE_BUDGET_S = 60.0


def _wait_for_finalization(token: str, url: str) -> tuple[bool, str | None]:
    """Block until the agent is finalized in the Filament app.

    Returns ``(ready, principal_id)``:

    - ``(True, "<@owner:server>")`` when the agent is finalized — the
      principal (owner) is extracted from the same ``get_self`` payload so
      the caller can seed the sender allowlist without prompting for a user
      ID. ``principal_id`` may be ``None`` if the payload lacked an owner.
    - ``(False, None)`` when the token is definitively rejected (auth
      error) or the user pressed Ctrl+C.

    While the agent is reserved, ``get_self`` returns -32002; we nudge once and
    keep polling, unbounded, because that wait is paced by a human naming the
    agent in the app. Being unreachable is bounded at ``UNREACHABLE_BUDGET_S``
    instead — a bad URL never resolves itself. Any reply resets that budget. An
    endpoint that answers but errs is retried forever; only -32001 aborts.
    """
    # Only this specific error code means the token itself is bad and
    # retrying won't help. Everything else is transient or reserved.
    _AUTH_REQUIRED_CODE = -32001

    async def _poll() -> tuple[bool, str | None]:
        api = FilamentAPI(url, token)
        nudged = False
        # When the endpoint cannot be reached AT ALL, give up after this long.
        # Waiting out the reserved window is unbounded on purpose (see the
        # docstring); waiting on an endpoint that never answers is not, because a
        # typo, a dead host or a TLS failure will not fix itself and an indefinite
        # hang tells the user nothing. Reset on any reply, so a blip partway
        # through a legitimate long wait cannot eat the budget and abort it.
        unreachable_since: float | None = None
        try:
            while True:
                try:
                    resp = await api.get_self()
                except Exception as exc:
                    now = time.monotonic()
                    if unreachable_since is None:
                        unreachable_since = now
                    elif now - unreachable_since >= UNREACHABLE_BUDGET_S:
                        detail = str(exc).strip()
                        print_warning(
                            f"Could not reach {url} for "
                            f"{UNREACHABLE_BUDGET_S:.0f}s "
                            f"({type(exc).__name__}"
                            f"{': ' + detail if detail else ''}). Check the "
                            f"endpoint, then re-run with --url."
                        )
                        return False, None
                    await asyncio.sleep(3)
                    continue
                # It answered, so the endpoint is real — whatever it said.
                unreachable_since = None
                err = (resp or {}).get("error")
                if err is None:
                    # Finalized. Pull the principal (owner) out of the
                    # get_self payload so setup can seed the sender allowlist
                    # without prompting for a user ID (mirrors the runtime
                    # extraction in adapter._initialize_api).
                    principal = None
                    data = api.parse_tool_result(resp)
                    if isinstance(data, dict):
                        owner = data.get("owner")
                        if isinstance(owner, dict) and owner.get("user_id"):
                            principal = owner["user_id"]
                        else:
                            principal = data.get("owner_id")
                    return True, principal

                # Only dict errors carry a JSON-RPC code. String errors
                # come from FilamentAPI._post() for HTTP-level failures
                # (e.g. "HTTP 401", "HTTP 500"). 401/403 are definitive
                # token rejections; everything else is transient.
                if not isinstance(err, dict):
                    if isinstance(err, str) and ("401" in err or "403" in err):
                        print_warning(
                            "The server rejected this token. Reconnect in "
                            "the Filament app to get a fresh one, then "
                            "re-run setup."
                        )
                        return False, None
                    await asyncio.sleep(3)
                    continue

                code = err.get("code")
                if code == _RESERVED_CODE:
                    if not nudged:
                        print_info(
                            "This agent isn't finished setting up yet — please "
                            "go back to the Filament app and finish the connect "
                            "flow (naming your agent creates it). This will "
                            "connect automatically once you're done."
                        )
                        nudged = True
                    await asyncio.sleep(3)
                    continue
                if code == _AUTH_REQUIRED_CODE:
                    print_warning(
                        "The server rejected this token. Reconnect in the "
                        "Filament app to get a fresh one, then re-run setup."
                    )
                    return False, None
                # Unknown JSON-RPC error — likely transient, retry.
                await asyncio.sleep(3)
        finally:
            await api.close()

    try:
        ready, principal = asyncio.run(_poll())
        if ready:
            print_success("Agent is finalized — ready to connect.")
            return True, principal
        return False, None
    except KeyboardInterrupt:
        print_info("Stopped waiting. Re-run setup once the agent is created.")
        return False, None


def _run_interactive_setup() -> bool | None:
    """Run the interactive setup prompts.

    Returns ``True`` when setup completed successfully (the agent is
    finalized and the gateway should be restarted), ``None`` when the user
    declined to touch an already-working configuration (a no-op, not a
    failure), and ``False`` when setup was aborted or finalization failed.
    """
    print_header("Filament (FCM)")

    # The app's one-line connect command exports the agent token as
    # CONNECT_TOKEN, so the whole flow is a single paste with no token prompt.
    connect_token = os.environ.get("CONNECT_TOKEN", "").strip()

    existing_token = get_env_value("FILAMENT_MCP_TOKEN")
    if existing_token and not connect_token:
        print_info(
            f"Filament FCM: already configured (token: {existing_token[:12]}...)"
        )
        if not prompt_yes_no("Reconfigure?", False):
            return None

    print_info("Connect Hermes to Filament via FCM push notifications.")
    if not connect_token:
        print_info("You'll need an MCP agent token — see the README for how to")
        print_info("generate one using the token exchange endpoint.")
    print()

    # MCP token (required, secret). Prefer CONNECT_TOKEN from the environment
    # (set by the app's copy-paste command) so no interactive prompt is needed.
    if connect_token:
        token = connect_token
        print_info(f"Using MCP agent token from CONNECT_TOKEN ({token[:12]}...).")
    else:
        token = prompt("MCP agent token (fmcp_...)", password=True)
    if not token:
        print_warning("Token is required — skipping setup")
        return False
    token = token.strip()

    # MCP endpoint URL — never prompted. Use FILAMENT_MCP_URL when set (the
    # connect command exports it; local-dev users can export it or edit
    # ~/.hermes/.env), otherwise default to production.
    url = _resolve_mcp_url(None)

    # Validate the token before persisting any configuration. If the token
    # is rejected or the user aborts, the previous working config in
    # ~/.hermes/.env is preserved rather than being overwritten with bad
    # credentials. _wait_for_finalization also handles the reserved window
    # (polls until the agent is finalized in the app) and returns the
    # principal (owner) it learned from get_self.
    ready, principal_id = _wait_for_finalization(token, url)
    if not ready:
        return False

    # Token validated — persist all configuration.
    save_env_value("FILAMENT_MCP_TOKEN", token)
    save_env_value("FILAMENT_MCP_URL", url)
    # A token names an identity; a FILAMENT_HOME_ROOM carried over from a
    # previous one (a reconnect with a different token, or a profile whose
    # .env was cloned from another agent's) would misroute cron/home-channel
    # delivery to the old agent's backchannel. Clear it — the adapter
    # re-derives and persists the right backchannel at the next connect.
    save_env_value("FILAMENT_HOME_ROOM", "")
    _default_data_users()

    # Carry the Firebase project through to the gateway (see _FIREBASE_ENV_KEYS),
    # and the transport choice with it.
    for key in _CARRIED_ENV_KEYS:
        value = (get_env_value(key) or "").strip()
        if value:
            save_env_value(key, value)

    # Seed FILAMENT_CONTROL_USERS with the principal we learned from get_self.
    # It is the platform's allowed_users_env, so the gateway admits these senders
    # (the owner reaches the agent with no manual `hermes pairing approve`), and
    # the adapter also reads it as its control-plane trusted set for trust-zone
    # framing. The adapter re-adds the principal at runtime too, but seeding here
    # trusts the owner from the very first message. We derive the ID from the
    # token, so the user is never prompted for it.
    senders: list[str] = []
    if principal_id:
        senders.append(principal_id)
    else:
        print_warning(
            "Could not determine the principal (owner) from the token — "
            "you may have to run `hermes pairing approve` once, or set "
            "FILAMENT_CONTROL_USERS manually."
        )

    if not connect_token:
        # Manual-token path: let operators add extra control-plane users beyond
        # the principal (e.g. teammates who should command the agent).
        print_info(
            "Your principal (owner) is added to the control-plane users "
            "automatically. You can grant additional commanders here."
        )
        # Default to the existing extra users (the previously-saved control set
        # minus the current principal) so pressing Enter on reconfigure
        # preserves teammates without re-pinning a stale principal: when
        # reconfiguring with a *different* owner's token, the old principal is
        # not silently carried over. The current principal is prepended fresh
        # below and the list de-duped.
        prior = get_env_value("FILAMENT_CONTROL_USERS") or ""
        prior_extras = ",".join(
            u for u in (s.strip() for s in prior.split(",")) if u and u != principal_id
        )
        extra = prompt(
            "Additional control-plane user IDs (optional, comma-separated)",
            default=prior_extras,
        )
        if extra:
            senders.extend(s for s in extra.replace(" ", "").split(",") if s)

    if senders:
        # De-dupe, preserving order (principal first).
        seen: set[str] = set()
        ordered = [s for s in senders if not (s in seen or seen.add(s))]
        save_env_value("FILAMENT_CONTROL_USERS", ",".join(ordered))
    else:
        # Nothing to allow — clear any stale value so it doesn't persist.
        remove_env_value("FILAMENT_CONTROL_USERS")

    _keep_filament_beside_relay()

    print()
    print_success(f"Configuration saved to {_find_hermes_home() / '.env'}")

    return True


def _default_data_users() -> None:
    """Write the gateway's admit-everyone default into this profile's .env,
    unless it already holds a choice. ``register()`` defaults it in the
    environment, but a multiplexed gateway reads a non-launch profile's own
    .env instead."""
    try:
        from hermes_cli.config import load_env  # noqa: PLC0415
    except ImportError:
        return
    if not (load_env().get("FILAMENT_ALLOW_DATA_USERS") or "").strip():
        save_env_value("FILAMENT_ALLOW_DATA_USERS", "true")


def _persist(token: str, url: str, principal_id: str | None) -> None:
    """Write the validated connection to the engine's .env.

    Seeds FILAMENT_CONTROL_USERS with the principal, which is the platform's
    allowed_users_env. The owner then reaches the agent from the first message,
    with no `hermes pairing approve` step.
    """
    save_env_value("FILAMENT_MCP_TOKEN", token)
    save_env_value("FILAMENT_MCP_URL", url)
    # Same stale-identity guard as the interactive path: a cloned or
    # reconnected .env must not keep the previous agent's home room.
    save_env_value("FILAMENT_HOME_ROOM", "")
    _default_data_users()

    # Carry the Firebase project through, as the interactive path does (see
    # _FIREBASE_ENV_KEYS). Against a non-production homeserver these come from
    # the invoking environment, and a gateway that starts without them registers
    # with the wrong project: it connects, looks healthy, and is never woken.
    # FILAMENT_TRANSPORT rides along the same way.
    for key in _CARRIED_ENV_KEYS:
        value = (get_env_value(key) or "").strip()
        if value:
            save_env_value(key, value)

    # The principal alone, matching what the interactive path writes on this
    # same (CONNECT_TOKEN) branch. That path also prompts for extra commanders,
    # and re-writing this key drops any that were granted — but that is main's
    # behaviour and predates this command, so it is fixed separately.
    if principal_id:
        save_env_value("FILAMENT_CONTROL_USERS", principal_id)
    else:
        remove_env_value("FILAMENT_CONTROL_USERS")
        print_warning(
            "Could not determine the principal (owner) from the token. Run "
            "`hermes pairing approve` once, or set FILAMENT_CONTROL_USERS."
        )

    _keep_filament_beside_relay()


def _keep_filament_beside_relay() -> None:
    """Opt this profile out of the relay-exclusive rule when it would switch
    Filament off and nothing else (see relay.py)."""
    keep_filament_beside_relay(
        os.environ,
        get_env_value,
        save_env_value,
        _relay_disabled_platforms,
        print_info,
        print_warning,
        served_by_multiplexer=_served_by_multiplexer(),
    )


def _relay_disabled_platforms() -> list[str] | None:
    """The platforms Hermes's relay-exclusive rule switches off in this
    profile's gateway config, or None when this Hermes cannot say."""
    try:
        from gateway.config import PlatformConfig, load_gateway_config  # noqa: PLC0415
    except ImportError:
        return None
    # A Hermes that does not record which platforms the relay switched off
    # cannot tell Filament from the rest.
    if "disabled_by_relay" not in getattr(PlatformConfig, "__dataclass_fields__", {}):
        return None
    try:
        config = load_gateway_config()
    except Exception:
        return None
    return [
        str(getattr(platform, "value", platform))
        for platform, platform_config in config.platforms.items()
        if getattr(platform_config, "disabled_by_relay", False)
    ]


def token_source(token: str, from_stdin: bool) -> str:
    """Where to read the token: "argv", "stdin", or "conflict".

    Both together is a conflict rather than a preference: the one on the command
    line is already in the shell's history whichever we honour.
    """
    if from_stdin and token:
        return "conflict"
    if from_stdin or not token:
        return "stdin"
    return "argv"


def _read_token_without_argv() -> str:
    """The token from stdin when it is piped or redirected, else from a prompt."""
    if not sys.stdin.isatty():
        return (sys.stdin.readline() or "").strip()
    return (prompt("Agent token (fmcp_...)", password=True) or "").strip()


def connect(
    token: str,
    url: str | None = None,
    restart: bool = True,
    from_stdin: bool = False,
) -> int:
    """Connect this agent to Filament with *token*. Returns an exit code.

    Blocks while the agent is reserved, so it may be run before the agent is
    named in the app. Overwrites an existing token, so it is the reconnect path
    too. With *from_stdin*, the token is read from stdin instead of *token*.
    """
    token = (token or "").strip()
    source = token_source(token, from_stdin)
    if source == "conflict":
        print_warning(
            "-p reads the token from stdin, so do not also pass it as an "
            "argument. Drop one of the two."
        )
        return 2
    if source == "stdin":
        token = _read_token_without_argv()
    if not token:
        print_warning("A token is required. Copy it from Filament's connect flow.")
        return 2

    resolved = _resolve_mcp_url(url)

    print_header("Filament (FCM)")

    # Validate before touching anything. A rejected or abandoned token must
    # leave the existing configuration working — and the migration below
    # relocates a directory, which is not something to do on a guess.
    ready, principal_id = _wait_for_finalization(token, resolved)
    if not ready:
        return 1

    migrate_legacy_install()
    _persist(token, resolved, principal_id)
    print_success("Connected. Configuration saved.")

    if restart:
        _restart_gateway()
    else:
        print_info("Restart the gateway to load it: hermes filament restart")
    return 0


def _resolve_mcp_url(url: str | None) -> str:
    """The given URL, else the saved FILAMENT_MCP_URL, else production."""
    chosen = url or get_env_value("FILAMENT_MCP_URL") or PRODUCTION_MCP_URL
    return chosen.strip().rstrip("/")


# The OAuth client this profile registered; see oauth_login.ClientStore.
OAUTH_CLIENT_FILE = "oauth_client.json"


def login(
    url: str | None = None,
    flow: str = "auto",
    open_browser: bool = True,
    restart: bool = True,
) -> int:
    """Sign in to Filament, then ``connect`` with the issued token. Returns an
    exit code."""
    from .credentials import default_state_dir  # noqa: PLC0415
    from .oauth_login import LoginError  # noqa: PLC0415
    from .oauth_login import login as oauth_login  # noqa: PLC0415

    resolved = _resolve_mcp_url(url)
    try:
        token = oauth_login(
            resolved,
            flow=flow,
            out=print_info,
            open_browser=open_browser,
            # Per profile, beside the FCM identity: it outlives a lost token.
            client_file=default_state_dir() / OAUTH_CLIENT_FILE,
        )
    except LoginError as exc:
        print_warning(str(exc))
        return 1
    except KeyboardInterrupt:
        print_warning("Sign-in cancelled.")
        return 1
    return connect(token, url=resolved, restart=restart)


def _repair_cloned_profile_config(root: Path) -> bool:
    """Restore root keys and managed plugins dropped by setup's config writes."""
    path = _find_hermes_home() / "config.yaml"
    try:
        root_config = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8"))
    except OSError:
        return False
    try:
        config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except OSError:
        config = {}

    root_config = root_config or {}
    missing = {
        key: value
        for key, value in root_config.items()
        if key not in config and key not in ("plugins", "onboarding")
    }
    root_enabled = (root_config.get("plugins") or {}).get("enabled") or []
    enabled = config.setdefault("plugins", {}).setdefault("enabled", [])
    merged = enabled[:]
    for name in root_enabled:
        if name not in merged:
            merged.append(name)
    if not missing and merged == enabled:
        return False
    config.update(missing)
    config["plugins"]["enabled"] = merged
    with path.open("w", encoding="utf-8") as f:
        yaml.safe_dump(config, f, sort_keys=False)
    print_info("Merged root config keys and plugins into the cloned profile.")
    return True


def _restart_gateway(*, reload_profile: bool = False) -> None:
    """Make sure the gateway runs with the configuration just saved.

    ``hermes filament restart`` (``gateway_restart.run``) does the work,
    starting the gateway as a service when there is none: a fresh Hermes has
    no gateway at all, and the agent that ran the sign-in in the background
    has ended its turn by the time it completes, so nothing else would start
    one.

    When this process runs inside that gateway (Hermes's chat runs in the
    gateway since its unified runtime, so an agent's terminal tool is a child
    of it), a restart from here would kill this process and the restart with
    it (live run h20-baseline: login killed, no gateway came back). ``run``
    then restarts from outside the gateway's process tree: after this login
    exits, ``_HANDOFF_SETTLE_S`` more for the turn Hermes starts to report
    it, and then until every running turn has ended."""
    if not reload_profile and _served_by_multiplexer():
        print_success(
            "The running Hermes gateway serves this profile, so it starts the "
            "profile's Filament connection now, with no restart."
        )
        return
    from .gateway_restart import RealHost, Say, run  # noqa: PLC0415

    run(
        service=True,
        handoff_settle=_HANDOFF_SETTLE_S,
        handoff_notice=(
            "This chat runs inside the Hermes gateway, which has to restart to "
            "load Filament: once this turn ends, the chat pauses briefly and "
            "reconnects by itself."
        ),
        say=Say(info=print_info, success=print_success, warning=print_warning),
        host=RealHost(_find_hermes_home()),
    )


def _served_by_multiplexer() -> bool:
    """Whether a running multiplexed gateway serves this named profile. It
    starts the profile's adapters again when the profile's .env changes, so a
    restart would only interrupt every other profile it serves."""
    try:
        from hermes_cli.gateway import (  # noqa: PLC0415
            named_profile_served_by_running_multiplexer,
        )
    except ImportError:
        return False
    try:
        return bool(named_profile_served_by_running_multiplexer())
    except Exception:
        return False


# Hermes tells the model the background sign-in finished, which starts one
# short turn. A restart before that turn begins would refuse it, so the
# hand-off gives it this long to start; then it waits for it to end.
_HANDOFF_SETTLE_S = 20


def main(*, profile_root: str = "") -> None:
    """Entry point for the filament-fcm-setup command."""
    print()
    print_header("filament-fcm-setup")

    migrate_legacy_install()
    seed_display_defaults()
    print()
    ready = _run_interactive_setup()
    print()

    repaired = False
    if profile_root and ready is not False:
        try:
            repaired = _repair_cloned_profile_config(Path(profile_root))
        except Exception:
            print_warning(
                "Could not merge the default profile's config into this profile. "
                "Compare its config.yaml against the root profile's."
            )

    if ready and not os.environ.get("FILAMENT_SETUP_SKIP_RESTART"):
        _restart_gateway(reload_profile=repaired)

    print()
    if ready:
        print_info("Setup complete.")
    elif ready is None:
        print_info("Existing configuration left in place.")
    else:
        print_info("Setup incomplete.")
    print_info("Check status: hermes gateway status")
    # Print the resolved home, not the ~/.hermes default: on Docker/cloud
    # images HERMES_HOME is /opt/data and ~/.hermes does not exist.
    print_info(f"View logs:    tail -f {_find_hermes_home() / 'logs' / 'gateway.log'}")
    print()
    if ready is False:
        # Exit nonzero so a scripted install (the hosted-attach exec pipes
        # this through `set -e`) fails loudly instead of reporting an
        # installed agent with no credentials. Observed live: a setup that
        # couldn't reach the MCP URL returned 0, the server recorded
        # hosting_status=installed, and the agent sat connected-looking
        # and tokenless. Declining "Reconfigure?" on a working install is
        # a no-op (None), not a failure — that still exits 0.
        sys.exit(1)


if __name__ == "__main__":
    main()
