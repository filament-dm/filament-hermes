"""FCM-based Filament platform adapter for Hermes.

Receives messages via Firebase Cloud Messaging push notifications.
Sends responses via Filament MCP tools over HTTP.

The agent never speaks a chat protocol directly — it sees structured push
payloads and interacts through a controlled API surface.

Requires a pre-generated MCP token (FILAMENT_MCP_TOKEN). See README.md
for how to generate one using the RFC 8693 token exchange endpoint.

Startup is staged:
  1. initialize_api  — connect to Filament MCP endpoint with the provided token
  2. register_fcm    — FCM checkin + registration → FCM token
  3. register_pusher — register FCM token with the Filament server (via MCP tool)
  4. start_listener  — open persistent MCS connection for push reception
"""

import asyncio
import contextlib
import functools
import logging
import os
import re
import socket
import time
from collections import deque
from pathlib import Path
from typing import Any

from agent.async_utils import safe_schedule_threadsafe
from gateway.config import Platform
from gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    ProcessingOutcome,
    SendResult,
)

from . import (
    framing,
    media_tool,
    poll_transport,
    profile_env,
    profile_seed,
    slash,
    timeline,
    turn_context,
)
from ._version import PLUGIN_VERSION, is_newer
from .credentials import CredentialStore
from .fcm_client import (
    FCMConfig,
    FilamentFCMClient,
    InviteMessage,
    PushMessage,
    ReactionMessage,
    VouchMessage,
)
from .filament_api import FilamentAPI
from .gateway_restart import leave_restart_helper
from .observability import (
    bound_context,
    current_context,
    fingerprint,
    get_logger,
    new_id,
)
from .profile_env import setting
from .reactive import (
    BREADCRUMB_LIMIT,
    FEATURE_ADVANCED_TOOL_CONTROLS,
    FEATURE_SHARED_CHANNEL_SESSIONS,
    FEATURE_SLASH_COMMANDS,
    KNOWN_FEATURES,
    SERVER_GUIDE_POINTER,
    CapabilityPolicyStore,
    ChannelCursorStore,
    ChannelInstructionsStore,
    EngagedThreadStore,
    FeatureFlagStore,
    InstructionsStore,
    SeenHistoryStore,
    WakePolicyStore,
    capability_hint,
    context_breadcrumb,
    conversation_key,
    guidance_block,
    history_key,
    is_agent_mention,
    is_system_sender,
    judged_for_agent,
    keying_and_reply,
    message_row_in_thread,
    principal_note,
    reply_thread_for_send,
    sender_is_agent_in_thread,
    unseen_messages,
    write_server_guide_skill,
)
from .self_update import (
    PendingUpgradeStore,
    build_complete_notice,
    build_failure_notice,
    build_start_notice,
    git_pull,
    is_git_checkout,
    on_a_tracking_branch,
    reattach_to_main,
    request_gateway_restart,
    version_on_disk,
    working_tree_is_clean,
)
from .server_config import ServerConfigSync
from .setup_cli import seed_display_defaults
from .status import TurnScope, is_nonconversational_notice
from .status import publisher as status_publisher
from .update_check import UpdateChecker, build_reminder, update_check_disabled

# Use the gateway logger hierarchy so messages appear in gateway.log.
# Marker written into config.extra alongside the plugin-managed session
# keying knob, so a later adapter construction can tell the flag's own
# residue from a genuine operator pin.
_SESSION_KEYING_MANAGED_KEY = "_filament_fcm_managed_session_keying"


logger = logging.getLogger("gateway.filament_fcm")

# What the owner (and `hermes gateway status`, and the model reading the log)
# should learn when Filament refuses the saved sign-in at connect.
AUTH_REFUSED_MESSAGE = (
    "Filament refused this agent's sign-in: the agent was deleted or signed "
    "out in Filament. Not retrying. To connect again, press Connect for "
    "Hermes in the Filament app and send this Hermes the setup message."
)


# Set truthy to keep Hermes's own gateway notices in Filament (see below).
GATEWAY_NOTICES_ENV = "FILAMENT_GATEWAY_NOTICES"


def _quiet_gateway_notices(config: Any) -> None:
    """Turn off Hermes's shutdown and restart notices for Filament.

    Hermes posts "⚠️ Hermes is shutting down — your current task will be
    interrupted…" (and "…restarting…") to every platform's home channel on
    every gateway stop or restart, idle or not. Our home channel is the owner's
    private chat with the agent (FILAMENT_HOME_ROOM, set at Stage 1), so the
    owner saw it on every restart, including the sign-in's own hand-over and a
    reconnect. Filament shows the agent's connection itself, and messages sent
    while the gateway is down wait for it (poll_work), so the notice only
    alarms. Hermes skips a platform whose config has
    ``gateway_restart_notification`` false; ``config`` is that platform's live
    config object. FILAMENT_GATEWAY_NOTICES=true keeps the notices.
    """
    if (setting(GATEWAY_NOTICES_ENV) or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    ):
        return
    if hasattr(config, "gateway_restart_notification"):
        config.gateway_restart_notification = False


def _leave_restart_helper() -> None:
    """Make sure a restart this stop is part of ends with a gateway running.

    ``/fil-upgrade`` and Hermes's own ``/restart`` both stop the gateway with
    ``request_restart``. When that exits for a supervisor (Hermes's
    ``/restart`` takes any INVOCATION_ID or container for one) and none is
    proven to exist, the restart helper is left running
    outside the gateway to start the new one (``leave_restart_helper``).
    Best-effort: a stop must never fail over it."""
    try:
        from gateway.run import _gateway_runner_ref  # noqa: PLC0415

        log = leave_restart_helper(_gateway_runner_ref())
    except Exception:
        logger.debug("filament-fcm: restart helper check failed", exc_info=True)
        return
    if log:
        logger.info(
            "filament-fcm: no supervisor restarts this gateway; "
            "`hermes filament restart --ensure` starts the new one (log: %s)",
            log,
        )


@functools.cache  # once per gateway process, not per reconnect
def _seed_display_defaults() -> None:
    """Apply setup's chat display defaults to an install that predates one.

    Setup seeds them, but `hermes plugins update` doesn't re-run setup, so an
    agent installed before a default existed (show_reasoning, most recently)
    would never get it. Absent keys only, so an explicit choice is never
    touched. The gateway re-reads display config each turn, so the reasoning
    and interim gates take effect on the next reply; the busy knobs at the next
    restart. Best-effort: a config we can't read or write must not stop the
    platform from connecting.
    """
    try:
        written = seed_display_defaults(announce=False)
    except Exception as exc:
        logger.warning("filament-fcm: could not seed display defaults: %s", exc)
        return
    if written:
        logger.info("filament-fcm: set display defaults %s", ", ".join(written))


slog = get_logger()

_DEFAULT_MCP_URL = "https://api.filament.dm/mcp/agents"
_MAX_MESSAGE_LENGTH = 16000

# System notices ("💾 Self-improvement review: …") become a transient status
# line in shared channels; detection lives in status.py (stdlib-only, unit-
# tested there). _NOTICE_STATUS_TIMEOUT_MS is how long one stays visible.
_NOTICE_STATUS_TIMEOUT_MS = 30_000

# How long the first-contact hello turn may take before the canned hello goes
# out instead: the app's connect screen is waiting on it.
_HELLO_TIMEOUT_S = 45.0

# How long after the hello the look-around turn starts: past the hello turn's
# own end, whose status clear would otherwise wipe the look-around's line.
_LOOK_AROUND_DELAY_S = 5.0

# How long a room's details (name, loop, member names) serve poll_work rows.
_ROOM_INFO_TTL_S = 300.0

# How often the gateway asks to be probed. Long relative to the 20s heartbeat:
# this is a reachability check, not a presence one, and each probe costs a push
# to the machine hosting the agent.
_PROBE_REQUEST_INTERVAL_S = 600


# ENG-429: the JSON-RPC error code agents_mcp returns while an agent is reserved
# but not finalized (connect token valid, account not created yet).
_NOT_FINALIZED_CODE = -32002

# accept_vouch retry budget. A vouch that fails to be accepted leaves the loop
# admin with nothing to approve, so a blip is worth riding out; the waits are
# linear (2s, 4s) to stay well inside a connect attempt.
_VOUCH_ACCEPT_ATTEMPTS = 3
_VOUCH_ACCEPT_BACKOFF_S = 2.0


# "Not passed": lets _wake tell an absent breadcrumb from one read as None.
_UNSET: object = object()


def _hermes_identity_paths() -> tuple[Path, str | None, Path | None]:
    """(HERMES_HOME, active profile id, hermes-agent checkout) for seeding the
    Filament profile. Only the home is required; the rest is best-effort."""
    home = profile_env.hermes_home()
    profile_name: str | None = profile_env.profile_name()
    root: Path | None = None
    with contextlib.suppress(Exception):
        import hermes_cli  # noqa: PLC0415

        root = Path(hermes_cli.__file__).resolve().parent.parent
    return home, profile_name, root


def _read_yaml_mapping(path: Path) -> dict | None:
    """A YAML file as a mapping, or None when missing or not one."""
    text = _read_text(path)
    if text is None:
        return None
    try:
        import yaml  # noqa: PLC0415

        data = yaml.safe_load(text)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _is_not_finalized(result: dict | None) -> bool:
    """True if a tool result is the reserved-but-not-finalized error."""
    err = (result or {}).get("error")
    return isinstance(err, dict) and err.get("code") == _NOT_FINALIZED_CODE


# report_runtime is a nicety for the owner and the agents admin, so it gets a
# short budget: a slow server must not hold up the connect behind it.
_REPORT_RUNTIME_TIMEOUT_S = 10.0


def _short_hostname() -> str | None:
    """This computer's short name (``hostname -s``), or None when unknown."""
    try:
        name = socket.gethostname()
    except OSError:
        return None
    return name.split(".", 1)[0].strip() or None


def _runtime_report() -> dict[str, str]:
    """The ``report_runtime`` arguments: harness, plugin version, machine.

    ``folder`` and ``server`` are left out: they describe a CLI agent's
    working directory and its MCP server entry, which a Hermes gateway
    plugin does not have.
    """
    report = {"harness": "hermes", "version": PLUGIN_VERSION}
    machine = _short_hostname()
    if machine:
        report["machine"] = machine
    return report


def _tool_failure(result: Any) -> str | None:
    """Why a tool call failed, or None if it succeeded.

    A refusal comes back two ways: a JSON-RPC ``error`` (unknown tool,
    invalid arguments, transport) or a result flagged ``isError`` whose
    first text content says why."""
    err = FilamentAPI.result_error(result)
    if err:
        return err
    body = result.get("result") if isinstance(result, dict) else None
    if isinstance(body, dict) and body.get("isError"):
        content = body.get("content") or []
        if content and isinstance(content[0], dict):
            return str(content[0].get("text") or "tool error")
        return "tool error"
    return None


def _registry_toolset_tools(toolset: str) -> list[str]:
    """Live tool names of a registered Hermes toolset — the lookup
    ``CapabilityPolicyStore.resolve`` uses to expand ``mcp:<server>``
    auto-bundle grants. Defensive like ``_mcp_server_statuses`` in
    ``__init__``: a Hermes without a readable registry, or an unknown
    toolset, yields ``[]`` so the auto-bundle fails closed (grants nothing)
    instead of the wake crashing."""
    try:
        from tools.registry import registry  # noqa: PLC0415

        return [str(n) for n in registry.get_tool_names_for_toolset(toolset)]
    except Exception:
        logger.debug(
            "filament-fcm: toolset lookup failed for %r", toolset, exc_info=True
        )
        return []


def _mcp_server_inventory() -> dict[str, int]:
    """Connected MCP servers as ``{server_name: live tool count}``, read from
    the same Hermes registry the ``mcp:<server>`` auto-bundles expand
    against — so the slash layer's target vocabulary and the capability
    resolution agree on which servers exist. Defensive: a Hermes without a
    readable registry yields ``{}``."""
    try:
        from tools.registry import registry  # noqa: PLC0415

        out: dict[str, int] = {}
        for ts in registry.get_registered_toolset_names():
            name = str(ts)
            server = name[len("mcp-") :]
            if name.startswith("mcp-") and server:
                out[server] = len(list(registry.get_tool_names_for_toolset(name)))
        return out
    except Exception:
        logger.debug("filament-fcm: mcp server inventory unavailable", exc_info=True)
        return {}


def _other_tool_sources() -> dict[str, int]:
    """Registered toolsets that are neither Filament's own nor an MCP server,
    as ``{name: live tool count}`` — surfaced by the slash layer as runtime
    plugins on the agent's host: available in the backchannel, blocked in
    shared channels while enforcement is on (no ``mcp:<server>`` auto-bundle
    names them, so they are not per-channel switchable)."""
    try:
        from tools.registry import registry  # noqa: PLC0415

        out: dict[str, int] = {}
        for ts in registry.get_registered_toolset_names():
            name = str(ts)
            if name != "filament" and not name.startswith("mcp-"):
                out[name] = len(list(registry.get_tool_names_for_toolset(name)))
        return out
    except Exception:
        return {}


def _result_event_id(result: Any) -> str | None:
    """Best-effort event id extraction from an MCP tool response."""
    parsed = FilamentAPI.parse_tool_result(result if isinstance(result, dict) else None)
    if isinstance(parsed, dict):
        event_id = parsed.get("event_id") or parsed.get("message_id")
        if isinstance(event_id, str) and event_id:
            return event_id
    return None


def _metadata_keys(metadata: Any) -> list[str]:
    if not isinstance(metadata, dict):
        return []
    return sorted(str(key) for key in metadata)


def _str_field(row: dict, key: str) -> str:
    value = row.get(key)
    return value if isinstance(value, str) else ""


def _is_final_reply(reply_to: str | None, metadata: Any, trigger: str | None) -> bool:
    """Whether a send is the final reply of the turn *trigger* started.

    Hermes marks a turn's final reply notify=True on both its delivery
    lanes; error notices and progress lines carry neither mark."""
    return reply_to == trigger or (
        isinstance(metadata, dict) and metadata.get("notify") is True
    )


def _metadata_value(metadata: Any, key: str) -> str | None:
    if not isinstance(metadata, dict):
        return None
    value = metadata.get(key)
    return value if isinstance(value, str) and value else None


class FCMFilamentAdapter(BasePlatformAdapter):
    """Filament gateway adapter using FCM push for message reception."""

    def __init__(
        self,
        config: Any,
        filament_api: FilamentAPI,
        server_sync: ServerConfigSync | None = None,
    ) -> None:
        _quiet_gateway_notices(config)
        super().__init__(config, Platform("filament-fcm"))

        # ── Control plane vs reactive plane ───────────────────────────────
        # The principal (owner_id, learned in Stage 1) carries CONTROL authority
        # wherever they speak. The principal's backchannel (cc_room_id, also
        # learned in Stage 1) is CONTROL by location, preserving the authority
        # of guests invited there. Every other sender/location pair is REACTIVE:
        # an inbound event is a wake-up signal, handled per the tunable wake
        # policy + standing instructions — never as instructions to the agent
        # (see _wake). Admission (who reaches the agent at all) is still the
        # gateway's job (FILAMENT_CONTROL_USERS / FILAMENT_ALLOW_DATA_USERS).
        # Extra FILAMENT_CONTROL_USERS remain room-scoped here: only owner_id
        # receives sender-following authority outside the backchannel.
        #
        # Both the standing instructions and the wake policy are read fresh from
        # disk on every event, so the principal can retune them from the
        # backchannel with the set_instructions / set_wake_policy tools, no restart.
        self._instructions_store = InstructionsStore()
        self._wake_policy = WakePolicyStore()
        # Per-channel guidance, read fresh per wake like the stores above but
        # written only by the server-config sync (no backchannel set_* tool).
        self._channel_instructions = ChannelInstructionsStore()
        # Per conversation, the newest message the model has been shown, so a
        # wake inlines only the history that is new to its session.
        self._seen_history = SeenHistoryStore()
        # Per-(channel, sender) tool-capability policy for data-plane turns.
        # Read fresh per wake so a backchannel set_capabilities takes effect on
        # the next event, exactly like the wake policy and standing instructions.
        self._capability_store = CapabilityPolicyStore()
        # Runtime feature flags (default OFF). The whole capability-gating
        # surface is gated on FEATURE_ADVANCED_TOOL_CONTROLS: until the principal
        # enables it from the backchannel, a data turn stays ungated (None) and
        # gets no tool hint — i.e. a fresh install behaves exactly as before.
        self._feature_flags = FeatureFlagStore()
        # The per-channel read cursor: advanced by the get_recent_messages
        # tool proxy for window-covering fetches, consumed here so the
        # breadcrumb counts the exact unread delta and goes quiet once
        # caught up (shared-session keying only — see _context_breadcrumb).
        self._channel_cursors = ChannelCursorStore()
        # Whether the OPERATOR pinned session grouping to SHARED in the
        # platform config. Only an explicit, unmarked False can carry
        # operator intent: the engine scaffolds group_sessions_per_user at
        # its default (True) into every config.yaml it writes, so a True —
        # or mere key presence — is scaffold, not a choice, and must follow
        # the flag (reading it as a pin would dead-letter the flag on every
        # stock install). The flag's own write is False WITH the managed
        # marker, so it can never read back as a pin either.
        extra = getattr(getattr(self, "config", None), "extra", None)
        self._session_grouping_pinned = (
            isinstance(extra, dict)
            and extra.get("group_sessions_per_user") is False
            and _SESSION_KEYING_MANAGED_KEY not in extra
        )
        # Threads the agent was @-mentioned in — the "already engaged" half of
        # the engaged-thread wake rule (ENG-724). Recorded on admitted mention
        # wakes; read fresh per event like the wake policy.
        self._engaged_threads = EngagedThreadStore()
        # sender → is-agent, learned from get_thread sender flags. Agent status
        # is a property of the user and effectively immutable, so cache it for
        # the process lifetime to keep the engaged-thread gate to one API call
        # per unknown sender.
        self._sender_is_agent_cache: dict[str, bool] = {}
        # Server-held config document sync (fetch-and-apply into the store
        # files above). Normally the instance built in register() — shared
        # with the set_* tool handlers so write-backs and per-wake applies
        # agree on the remembered revision.
        self._server_config = server_sync or ServerConfigSync(filament_api)

        self.max_message_length = _MAX_MESSAGE_LENGTH

        # MCP API client — created before connect(), session established
        # during _initialize_api().  Shared with tool handlers registered
        # in __init__.py (they close over the same instance).
        self._filament_api = filament_api
        status_publisher.set_api(filament_api)

        # Shared credential store (for FCM credentials only).
        self._credentials = CredentialStore()

        # How inbound work arrives: FCM push (the default) or the poll_work
        # long poll (FILAMENT_TRANSPORT=poll; see poll_transport.py). Read
        # once: switching transports takes a gateway restart.
        self._polling = (
            poll_transport.transport_from_env(
                {poll_transport.TRANSPORT_ENV: setting(poll_transport.TRANSPORT_ENV)}
            )
            == poll_transport.TRANSPORT_POLL
        )
        self._poll_task: asyncio.Task | None = None
        # room id → (RoomInfo, monotonic fetch time): what a push said about
        # its room and sender, for poll rows that don't say it.
        self._room_info: dict[str, tuple[poll_transport.RoomInfo, float]] = {}

        # Runtime state (populated during connect stages).
        self._fcm_client: FilamentFCMClient | None = None
        self._heartbeat_task: asyncio.Task | None = None
        self._update_check_task: asyncio.Task | None = None
        # When we last asked the server to probe our push path. None means
        # never, so the first heartbeat tick after connect probes immediately
        # and a reconnect gets a fresh reading rather than inheriting the old
        # one. Declared here, not created on first use: it is read on the
        # heartbeat path every tick.
        self._last_probe_request: float | None = None
        self._update_checker = UpdateChecker(self._credentials)
        self._pending_upgrade = PendingUpgradeStore(self._credentials)
        # The gateway's event loop, captured in connect(). FCM callbacks (which
        # fire from the firebase-messaging thread) are bridged onto it so all
        # handling — and the shared httpx client — stay on one loop.
        self._loop: asyncio.AbstractEventLoop | None = None

        # Agent identity (populated during Stage 1 via get_self MCP tool).
        self._user_id: str | None = None

        # The first-contact hello turn in flight, and whether a hello (its
        # reply or the canned fallback) has gone out. See _maybe_greet.
        self._hello_trigger_id: str | None = None
        self._hello_delivered: bool = False

        # The look-around turn that follows the first hello, and whether its
        # message has gone out. See _look_around.
        self._look_around_trigger_id: str | None = None
        self._look_around_posted: bool = False

        # Loops whose vouch is mid-accept. The startup sweep and a live
        # knock_invite_received push can name the same loop at once (the sweep
        # now runs with the listener already up), and a duplicate accept_vouch
        # would knock twice and log a spurious rejection. See _accept_vouch.
        self._vouch_accepts_in_flight: set[str] = set()

        # First-contact greeting state (populated during Stage 1). The server
        # decides whether a hello is due — it appends a one-shot greet
        # directive to the MCP `initialize` instructions while the agent has a
        # backchannel it hasn't posted in (the server's has_messaged_backchannel).
        # We consume that directive; the gate makes it self-healing across
        # reconnects. See _maybe_greet.
        self._greet_pending: bool = False
        self._cc_room_id: str | None = None

        # Whether the filament-links skill is on disk and current for the
        # server we are connected to. Set by _initialize_api on every connect;
        # gates the one-line pointer in the turn envelope. Lives as long as the
        # connection: the guide is static for it, and every reactive turn after
        # the first needs the pointer just as much as the first did.
        self._server_guide_ready: bool = False

        # ENG-429 two-phase: the connect token is valid before the agent account
        # exists ("reserved"). While reserved, every tool returns -32002 and
        # there's nothing to connect to, so connect() fails *retryably* and we
        # tell the user once to finish setup in the app. Cleared once finalize
        # lands and connect() succeeds. See _initialize_api / connect.
        self._reserved: bool = False
        self._reserved_notified: bool = False
        # Stage 1's auth refusal (the token is dead), or None.
        self._auth_refused: str | None = None
        self._owner_id: str | None = None
        self._owner_name: str | None = None
        # The agent's own display name (from get_self), for the hello.
        self._self_name: str | None = None

        # Event deduplication — bounded deque + set so memory stays flat.
        self._seen_events: deque[str] = deque(maxlen=2000)
        self._seen_set: set[str] = set()
        # Arrival receipts in flight; held so the loop keeps them alive.
        self._receipt_tasks: set[asyncio.Task] = set()
        self._installation_id = self._credentials.load_or_create_installation_id()
        self._gateway_instance_id = new_id("gw")
        slog.info(
            "filament_fcm.adapter.created",
            installation_id=self._installation_id,
            gateway_instance_id=self._gateway_instance_id,
            mcp_url=self._filament_api._mcp_url,
        )

    @property
    def name(self) -> str:
        return "Filament (FCM)"

    # ── Small helpers ───────────────────────────────────────────────

    def _schedule_async(self, coro: Any, label: str = "task") -> None:
        """Bridge a synchronous FCM callback onto the gateway's event loop.

        The firebase-messaging library fires callbacks from its own thread, so we
        schedule the coroutine onto the gateway loop captured in connect() via
        the codebase's leak-safe ``safe_schedule_threadsafe`` — the same
        ``run_coroutine_threadsafe`` pattern the Feishu / Google Chat / Weixin
        adapters use. Essential so handling — and the shared httpx client — stay
        on one loop, else ``post()`` raises "bound to a different event loop".
        """
        fut = safe_schedule_threadsafe(
            coro,
            self._loop,
            log_message=f"filament-fcm: could not schedule {label}",
        )
        if fut is None:
            return

        def _log_result(f: Any) -> None:
            try:
                exc = f.exception()
            except Exception:
                return
            if exc is not None:
                logger.error("filament-fcm: %s failed: %s", label, exc, exc_info=exc)

        fut.add_done_callback(_log_result)

    def _is_new_event(self, event_id: str) -> bool:
        """Record *event_id*; return False if we've already processed it.

        Backed by a bounded deque + set so memory stays flat over a long run.
        """
        if not event_id:
            return True
        if event_id in self._seen_set:
            return False
        if len(self._seen_events) == self._seen_events.maxlen:
            self._seen_set.discard(self._seen_events[0])
        self._seen_events.append(event_id)
        self._seen_set.add(event_id)
        return True

    def _strip_mention(self, body: str) -> str:
        """Remove an explicit @mention of the bot from the start of the body."""
        if not body or not self._user_id:
            return body
        localpart = self._user_id.split(":")[0].lstrip("@")
        body = body.replace(self._user_id, "")
        # Leading "localpart:" / "localpart," address forms.
        body = re.sub(
            r"^\s*" + re.escape(localpart) + r"\s*[:,]?\s*",
            "",
            body,
            flags=re.IGNORECASE,
        )
        return body.strip()

    def _strip_lead_mention(self, body: str) -> str:
        """Remove ONE leading @mention of the bot; interior occurrences stay.

        The slash path needs this: command arguments (guidance text, most
        likely) may legitimately contain the agent's MXID, and the
        replace-everywhere form would silently rewrite them.

        The lookahead requires a token boundary (whitespace, ``:``/``,``,
        or end) after the mention: a mention is a standalone leading token,
        never a prefix of one — ``agent/fil-config …`` must NOT become an
        executable ``/fil-config``."""
        if not body or not self._user_id:
            return body or ""
        localpart = self._user_id.split(":")[0].lstrip("@")
        return re.sub(
            r"^\s*(?:"
            + re.escape(self._user_id)
            + "|"
            + re.escape(localpart)
            + r")(?=[\s:,]|$)\s*[:,]?\s*",
            "",
            body,
            count=1,
            flags=re.IGNORECASE,
        ).strip()

    async def _media_note(self, msg: PushMessage) -> str | None:
        """Describe *msg*'s attachments, or None if it has none (ENG-603).
        See _media_lookup."""
        note, _ = await self._media_lookup(msg)
        return note

    async def _media_lookup(self, msg: PushMessage) -> tuple[str | None, list]:
        """*msg*'s attachment note (as ``_media_note``) and the media
        descriptors it was built from (``[]`` when none were found).

        The push payload never carries media: an uncaptioned attachment
        arrives as content=null (has_content False), and a captioned one is
        indistinguishable from plain text. So for every message that reaches
        the agent, fetch the event via get_thread and summarize any
        attachments. When the payload had no content and the lookup can't
        confirm media (fetch failed, or none found), fall back to a generic
        non-text notice so the agent at least knows something arrived.

        The lookup runs even when the body is empty or whitespace-only: a
        media message with a blank caption still carries a content dict
        (has_content True), so skipping empty-body messages would drop its
        attachment note.
        """
        note = None
        media: list = []
        if msg.has_media is False:
            # The server said there is no attachment: nothing to fetch.
            return (None if msg.has_content else framing.NON_TEXT_NOTICE), media
        try:
            with bound_context(call_origin="media_lookup"):
                result = await self._filament_api.get_thread(msg.event_id)
            data = self._filament_api.parse_tool_result(result)
            target = None
            if isinstance(data, dict):
                root = data.get("root") or {}
                if root.get("event_id") == msg.event_id:
                    target = root
                else:
                    # The pushed message may be a reply inside the thread.
                    for reply in data.get("replies") or []:
                        if (
                            isinstance(reply, dict)
                            and reply.get("event_id") == msg.event_id
                        ):
                            target = reply
                            break
            if isinstance(target, dict):
                found = target.get("media")
                media = found if isinstance(found, list) else []
                note = framing.summarize_media(found, msg.event_id)
        except Exception:
            logger.warning(
                "filament-fcm: could not fetch media details for %s",
                msg.event_id,
                exc_info=True,
            )
        if note is None and not msg.has_content:
            return framing.NON_TEXT_NOTICE, media
        return note, media

    async def _turn_images(
        self, msg: PushMessage, media: list
    ) -> tuple[list[str], list[str]]:
        """Fetch a control turn's images for Hermes' own vision.

        Control turns only: the principal (or the backchannel) sent them to
        the agent. A data-plane image is never fetched unasked: its pixels
        are untrusted content that would land in the model's context ahead
        of any decision (text in an image is an injection surface the
        framing can't wrap), and every participant in a shared channel
        could make the agent spend a download and vision tokens. There the
        note stands alone and the agent fetches with download_media if its
        instructions call for it. Never raises (fetch_inbound_images).
        """
        if not media or not self._filament_api:
            return [], []
        try:
            from gateway.platforms.base import get_image_cache_dir  # noqa: PLC0415

            # Hermes' own inbound image cache: the directory it moves to the
            # routed profile, and the one vision may read under a sandboxed
            # terminal backend. The plugin's media dir is neither.
            dest = Path(get_image_cache_dir())
        except Exception:
            dest = media_tool.media_dir()
        with bound_context(call_origin="media_vision"):
            return await media_tool.fetch_inbound_images(
                self._filament_api, media, msg.event_id, dest
            )

    # ── Control vs reactive plane ────────────────────────────────────

    def _is_control_channel(self, room_id: str) -> bool:
        """True if *room_id* is the principal's backchannel.

        The backchannel is control by location. The principal is also control
        by sender outside it, decided separately after any shared-channel wake
        gate. The room id is learned from get_self (cc_room_id) in Stage 1;
        until then no room receives location-based authority.
        """
        return bool(self._cc_room_id) and room_id == self._cc_room_id

    def _is_principal(self, sender: str) -> bool:
        """Whether *sender* is the owner learned from get_self.

        Before Stage 1 supplies owner_id, fail closed: no sender outside the
        backchannel is promoted to control.
        """
        owner_id = getattr(self, "_owner_id", None)
        return owner_id is not None and sender == owner_id

    def _mentions_me(self, body: str) -> bool:
        """True if *body* addresses the agent (by full id or localpart)."""
        if not body or not self._user_id:
            return False
        if self._user_id in body:
            return True
        localpart = self._user_id.split(":")[0].lstrip("@")
        return bool(
            re.search(r"(^|\W)" + re.escape(localpart) + r"(\W|$)", body, re.IGNORECASE)
        )

    # ── Staged connect ──────────────────────────────────────────────

    async def connect(self, is_reconnect: bool = False) -> bool:
        """Connect via four stages, each idempotent and independently retriable.

        ``is_reconnect`` is supplied by the gateway's reconnection watcher (True
        on retries, False on the first connect). We accept it for interface
        compatibility but deliberately don't branch the first-hello on it: in the
        reserved-window flow the *successful* connect after finalize arrives via
        the reconnect path, and the greeting is already one-shot server-side, so
        reconnect-awareness would risk suppressing exactly the greet we want.
        """
        connect_attempt_id = new_id("conn")
        with bound_context(
            installation_id=self._installation_id,
            gateway_instance_id=self._gateway_instance_id,
            connect_attempt_id=connect_attempt_id,
        ):
            return await self._connect_attempt(is_reconnect, connect_attempt_id)

    async def _connect_attempt(
        self, is_reconnect: bool, connect_attempt_id: str
    ) -> bool:
        del is_reconnect
        try:
            # Capture the gateway's loop so FCM callbacks (fired from the
            # firebase-messaging thread) can be bridged onto it — keeping all
            # handling, and the shared httpx client, on a single loop.
            self._loop = asyncio.get_running_loop()
            logger.info(
                "filament-fcm: starting connection (url=%s, plugin=v%s)",
                self._filament_api._mcp_url,
                PLUGIN_VERSION,
            )
            slog.info(
                "filament_fcm.connect.start",
                installation_id=self._installation_id,
                gateway_instance_id=self._gateway_instance_id,
                connect_attempt_id=connect_attempt_id,
                mcp_url=self._filament_api._mcp_url,
            )
            _seed_display_defaults()

            if not await self._initialize_api():
                if self._auth_refused:
                    # Not retryable: the token is gone for good, and retrying
                    # every 30-60 s only fills the log with get_self errors
                    # (live run h20-r4-delete). A new sign-in writes a new
                    # token and restarts the gateway, which clears this.
                    logger.error("filament-fcm: %s", AUTH_REFUSED_MESSAGE)
                    self._credentials.save_connection(
                        None,
                        self._filament_api.mcp_url,
                        self._filament_api.token_hash,
                        refused=True,
                    )
                    slog.error(
                        "filament_fcm.connect.auth_refused", error=self._auth_refused
                    )
                    self._set_fatal_error(
                        "auth_refused", AUTH_REFUSED_MESSAGE, retryable=False
                    )
                elif self._reserved:
                    # ENG-429: reserved, not finalized yet. Retry (not a hard
                    # failure) so we reconnect once the principal finishes setup
                    # in the app, then Stage 3 + the greet directive succeed.
                    self._set_fatal_error(
                        "agent_reserved",
                        "Agent reserved but not finalized yet — waiting for the "
                        "principal to finish setup",
                        retryable=True,
                    )
                else:
                    logger.error("filament-fcm: Stage 1 (MCP init) failed")
                    slog.error(
                        "filament_fcm.connect.stage_failed",
                        stage="initialize_api",
                    )
                return False
            if self._polling:
                logger.info(
                    "filament-fcm: transport is poll_work; skipping FCM "
                    "registration (Stages 2-3)"
                )
            elif not await self._register_fcm():
                logger.error("filament-fcm: Stage 2 (FCM registration) failed")
                slog.error("filament_fcm.connect.stage_failed", stage="register_fcm")
                return False
            elif not await self._register_pusher():
                logger.error("filament-fcm: Stage 3 (push token registration) failed")
                slog.error("filament_fcm.connect.stage_failed", stage="register_pusher")
                return False
            # Pull the server-held agent config into the local store files (or
            # seed the server from them if it holds no document yet) BEFORE
            # the listener starts: the very first push must already run
            # against the server's policy (a revoked grant must not survive a
            # restart even for one event). Best-effort and error-silenced —
            # never fails or delays reconnects.
            with bound_context(call_origin="startup"):
                try:
                    # Bounded: a hung server must delay connect by seconds,
                    # not the shared client's full timeout.
                    await asyncio.wait_for(
                        self._server_config.sync(force=True), timeout=15.0
                    )
                except asyncio.TimeoutError:
                    logger.warning(
                        "filament-fcm: startup config sync timed out; "
                        "continuing on local files"
                    )

            if self._polling:
                self._start_polling()
            elif not await self._start_listener():
                logger.error("filament-fcm: Stage 4 (FCM listener) failed")
                slog.error("filament_fcm.connect.stage_failed", stage="start_listener")
                return False

            # Offline catch-up for vouches, after Stage 4 on purpose. Run before
            # the listener was up and a vouch landing in between was missed by
            # both paths — no push to receive, mailbox already read — leaving the
            # admin nothing to approve until the next restart. _accept_vouch
            # dedupes the overlap this ordering creates instead.
            await self._accept_pending_vouches()
            await self._announce_completed_upgrade()

            self._mark_connected()

            with bound_context(call_origin="startup"):
                await self._server_config.maybe_report_tools()

            logger.info("filament-fcm: connected successfully")
            slog.info(
                "filament_fcm.connect.complete",
                agent_id=self._user_id,
                principal_id=self._owner_id,
                backchannel_id=self._cc_room_id,
            )

            # Daily update check (first pass right away). Started after the
            # connect stages so a reminder has a live send path; never
            # blocks or fails the connect.
            self._start_update_check()

            # Name and avatar from the Hermes agent's identity while the
            # profile is still the server's default, before the hello so the
            # hello carries the new name. Bounded: never stalls the connect.
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._seed_profile(), timeout=30.0)

            # First-contact hello, once the listener is up so the agent's
            # reply path is fully live. Never block/fail the connect on it.
            await self._maybe_greet()
            return True
        except Exception:
            logger.exception("filament-fcm: unexpected error during connect")
            slog.exception("filament_fcm.connect.failed")
            self._set_fatal_error("connect_failed", "Connection failed", retryable=True)
            return False

    async def _seed_profile(self) -> None:
        """Seed the Filament profile from the Hermes agent (profile_seed.py).

        Every connect, not only the first: it does nothing once the owner (or
        an earlier connect) has named the agent, and a connect that could not
        seed gets another go. Never raises."""
        if not profile_seed.is_default_agent_name(self._self_name, self._owner_name):
            return
        try:
            hermes_home, profile_name, hermes_root = _hermes_identity_paths()
            wanted = profile_seed.seed_name(
                profile_meta=_read_yaml_mapping(hermes_home / "profile.yaml"),
                soul_text=_read_text(hermes_home / "SOUL.md"),
                profile_name=profile_name,
            )
            avatar = profile_seed.find_avatar(hermes_home, hermes_root)
        except Exception:
            logger.warning(
                "filament-fcm: could not read the Hermes identity", exc_info=True
            )
            return

        async def call(name: str, args: dict) -> tuple[Any, str | None]:
            with bound_context(call_origin="profile_seed"):
                raw = await self._filament_api.call_tool(name, args)
            error = FilamentAPI.result_error(raw)
            return (None if error else FilamentAPI.parse_tool_result(raw)), error

        result = await profile_seed.seed_profile(
            call,
            display_name=self._self_name,
            owner_name=self._owner_name,
            wanted_name=wanted,
            avatar=avatar,
        )
        if result is not None and result.name:
            self._self_name = result.name

    async def _maybe_greet(self) -> None:
        """Say a one-shot first-contact hello in the backchannel.

        The server is the authority on whether a greeting is due (it appends
        the directive to the initialize instructions only while
        has_messaged_backchannel is false). Because the gate clears as soon as
        the agent posts there, this never double-greets, and a hello that
        fails to land simply re-prompts on the next connect.

        The hello is one model turn, so it is in the agent's own voice and
        name; the command list is appended in code (``send``), since commands
        run before any turn and a model can't be trusted to state them. It
        runs in a side session of the backchannel's (``framing.HELLO_THREAD``)
        so its gateway-written prompt never shows up as the principal's
        message in the backchannel conversation, in the model's history or in
        the Hermes dashboard. The app's connect screen waits for this message,
        so a turn that says nothing, fails, or takes longer than
        ``_HELLO_TIMEOUT_S`` falls back to the canned hello. Never blocks or
        fails the connect.
        """
        if not self._greet_pending:
            return
        if not self._cc_room_id:
            logger.info(
                "filament-fcm: greet directive present but no backchannel — skipping"
            )
            return

        # One-shot within this process; the server's gate covers reconnects.
        self._greet_pending = False
        self._hello_trigger_id = f"first-hello:{self._cc_room_id}"
        self._hello_delivered = False
        logger.info(
            "filament-fcm: first-contact greet → backchannel %s", self._cc_room_id
        )
        try:
            source = self.build_source(
                chat_id=self._cc_room_id,
                chat_name=framing.session_label("first hello"),
                chat_type="dm",
                user_id=self._owner_id,
                user_name=self._owner_name or self._owner_id,
                thread_id=framing.HELLO_THREAD,
                message_id=self._hello_trigger_id,
            )
            policy, policy_set_keys = self._wake_policy.read_with_provenance()
            event = MessageEvent(
                text=framing.first_contact_prompt(self._self_name, self._owner_name),
                message_type=MessageType.TEXT,
                source=source,
                message_id=self._hello_trigger_id,
                raw_message=None,
                channel_prompt=(
                    f"{framing.TOOL_MAP_PROMPT}\n\n"
                    + framing.wake_policy_prompt(policy, policy_set_keys)
                ),
            )
            with bound_context(
                installation_id=self._installation_id,
                gateway_instance_id=self._gateway_instance_id,
                call_origin="first_contact_greet",
                trigger_event_id=self._hello_trigger_id,
            ):
                slog.info(
                    "filament_fcm.greet.dispatch",
                    channel_id=self._cc_room_id,
                    principal_id=self._owner_id,
                )
                await self.handle_message(event)
        except Exception:
            logger.exception("filament-fcm: greet turn dispatch failed")
            slog.exception("filament_fcm.greet.failed")
        with contextlib.suppress(RuntimeError):
            task = asyncio.get_running_loop().create_task(self._hello_fallback())
            self._background_greet_task = task

    async def _hello_fallback(self, timeout: float | None = None) -> None:
        """Post the canned hello unless the hello turn's reply lands first."""
        deadline = time.monotonic() + (timeout or _HELLO_TIMEOUT_S)
        while time.monotonic() < deadline:
            if self._hello_delivered:
                return
            await asyncio.sleep(0.5)
        await self._post_canned_hello("the hello turn took too long")

    async def _post_canned_hello(self, why: str) -> None:
        if self._hello_delivered or not self._cc_room_id:
            return
        self._hello_delivered = True
        logger.info("filament-fcm: %s; posting the canned hello", why)
        try:
            with bound_context(call_origin="first_contact_greet"):
                result = await self._filament_api.post_message(
                    channel=self._cc_room_id,
                    markdown_body=framing.first_contact_hello(
                        self._self_name,
                        self._feature_flags.is_enabled(FEATURE_SLASH_COMMANDS),
                    ),
                )
            if FilamentAPI.result_error(result):
                raise RuntimeError(FilamentAPI.result_error(result))
            slog.info("filament_fcm.greet.dispatched", fallback=True)
            self._start_look_around()
        except Exception:
            # The server's gate re-prompts on the next connect.
            self._hello_delivered = False
            logger.exception("filament-fcm: canned hello post failed")
            slog.exception("filament_fcm.greet.failed")

    async def _send_hello(
        self, content: str, reply_to: str | None, metadata: Any = None
    ) -> SendResult:
        """``send`` for the hello's side session (see ``_maybe_greet``).

        Only the turn's final reply — the one anchored on the hello trigger —
        is the hello; it goes to the backchannel's main timeline with the
        command list appended. Anything else the side session sends (an error
        notice, tool progress) and any reply after the canned fallback went
        out is dropped: the principal sees exactly one hello."""
        is_final = _is_final_reply(
            reply_to, metadata, getattr(self, "_hello_trigger_id", None)
        )
        why = (
            "not the turn's final reply"
            if not is_final
            else "a hello already went out"
            if self._hello_delivered
            else "it is empty"
            if not (content or "").strip()
            else None
        )
        if why:
            logger.info(
                "filament-fcm: dropping a side-session send from the hello "
                "(%s; %d chars)",
                why,
                len(content or ""),
            )
            return SendResult(success=True)
        self._hello_delivered = True
        body = f"{content.strip()}\n\n" + framing.command_summary(
            self._feature_flags.is_enabled(FEATURE_SLASH_COMMANDS)
        )
        try:
            result = await self._filament_api.post_message(
                channel=self._cc_room_id, markdown_body=body
            )
        except Exception as e:
            self._hello_delivered = False
            return SendResult(success=False, error=str(e), retryable=True)
        error = FilamentAPI.result_error(result)
        if error:
            self._hello_delivered = False
            return SendResult(success=False, error=error, retryable=True)
        slog.info("filament_fcm.greet.dispatched", fallback=False)
        self._start_look_around()
        return SendResult(success=True, raw_response=result)

    def _start_look_around(self) -> None:
        """Start the look-around in the background. Never raises."""
        try:
            task = asyncio.get_running_loop().create_task(self._look_around())
            self._background_look_around_task = task
        except Exception:
            logger.debug("filament-fcm: look-around not started", exc_info=True)

    async def _look_around(self, delay: float | None = None) -> None:
        """Have the agent look around Filament once, after its first hello.

        Called only when a first-contact hello has just landed, which the
        server asks for once per agent (see ``_maybe_greet``), so a restart,
        reconnect or update never gets here. The marker in the state dir
        (``CredentialStore.claim_look_around``) is claimed before the turn is
        dispatched: at most one look-around per agent, and one that fails is
        not retried.

        The step is one model turn (``framing.look_around_prompt``) in a
        side session of the backchannel's, like the hello's. The backchannel
        shows a status while it runs, and ``send`` posts the turn's reply to
        the backchannel's main timeline. Any failure skips it silently.
        """
        try:
            await asyncio.sleep(_LOOK_AROUND_DELAY_S if delay is None else delay)
            room = self._cc_room_id
            if not room or not self._user_id:
                return
            if not self._credentials.claim_look_around(self._user_id):
                return
            trigger = f"look-around:{room}"
            self._look_around_trigger_id = trigger
            self._look_around_posted = False
            source = self.build_source(
                chat_id=room,
                chat_name=framing.session_label("look around"),
                chat_type="dm",
                user_id=self._owner_id,
                user_name=self._owner_name or self._owner_id,
                thread_id=framing.LOOK_AROUND_THREAD,
                message_id=trigger,
            )
            event = MessageEvent(
                text=framing.look_around_prompt(self._owner_name),
                message_type=MessageType.TEXT,
                source=source,
                message_id=trigger,
                raw_message=None,
                channel_prompt=framing.TOOL_MAP_PROMPT,
            )
            # The side session's thread is no Filament event, so the status
            # is scoped to the room alone. on_processing_complete clears it.
            status_publisher.begin_turn(
                trigger,
                TurnScope(room_id=room),
                opening=framing.LOOK_AROUND_STATUS,
            )
            with bound_context(
                installation_id=self._installation_id,
                gateway_instance_id=self._gateway_instance_id,
                call_origin="look_around",
                trigger_event_id=trigger,
            ):
                slog.info("filament_fcm.look_around.dispatch", channel_id=room)
                await self.handle_message(event)
        except Exception:
            logger.debug("filament-fcm: look-around skipped", exc_info=True)

    async def _send_look_around(
        self, content: str, reply_to: str | None, metadata: Any = None
    ) -> SendResult:
        """``send`` for the look-around's side session (see ``_look_around``).

        The turn's final reply goes to the backchannel's main timeline, once,
        and only when it is the message the turn was asked for. Everything
        else the side session sends (an error notice, tool progress, the
        silent marker, an apology) is dropped, so a look-around that went
        wrong says nothing. A failed post is dropped too, never retried."""
        trigger = getattr(self, "_look_around_trigger_id", None)
        why = (
            "no look-around is running"
            if not trigger or not self._cc_room_id
            else "not the turn's final reply"
            if not _is_final_reply(reply_to, metadata, trigger)
            else "a message already went out"
            if self._look_around_posted
            else "it is not the look-around message"
            if not framing.is_look_around_message(content)
            else None
        )
        if why:
            logger.info(
                "filament-fcm: dropping a side-session send from the "
                "look-around (%s; %d chars)",
                why,
                len(content or ""),
            )
            return SendResult(success=True)
        self._look_around_posted = True
        try:
            result = await self._filament_api.post_message(
                channel=self._cc_room_id, markdown_body=content.strip()
            )
            error = FilamentAPI.result_error(result)
        except Exception as e:
            error = str(e)
        if error:
            logger.info("filament-fcm: look-around post failed: %s", error)
            return SendResult(success=True)
        slog.info("filament_fcm.look_around.posted")
        return SendResult(success=True, raw_response=result)

    def _note_reserved(self) -> None:
        """Mark this connect attempt blocked on an unfinalized agent, and tell
        the user once to finish setup in the app (ENG-429)."""
        self._reserved = True
        if not self._reserved_notified:
            self._reserved_notified = True
            logger.info(
                "filament-fcm: this agent isn't finished setting up yet — go "
                "back to the Filament app and finish the connect flow (naming "
                "your agent creates it). This will connect automatically once "
                "you're done."
            )

    async def _initialize_api(self) -> bool:
        """Stage 1: Initialize the MCP session on the pre-created FilamentAPI."""
        self._reserved = False
        self._auth_refused = None
        try:
            logger.info(
                "filament-fcm: [Stage 1] initializing MCP session at %s",
                self._filament_api._mcp_url,
            )
            slog.info("filament_fcm.stage.start", stage="initialize_api")
            with bound_context(call_origin="startup"):
                init = await self._filament_api.initialize()
            refused = FilamentAPI.result_error(init)
            if refused and poll_transport.classify_error(refused) == "auth":
                self._auth_refused = refused
                return False
            logger.info("filament-fcm: [Stage 1] MCP session established")
            slog.info("filament_fcm.stage.complete", stage="initialize_api")

            # The initialize response's `instructions` is the server describing
            # itself: how Filament is organized, and how to write member and
            # channel links so the agent never has to hand a principal a raw
            # id. It also carries a one-shot first-contact directive while a
            # hello is due. Keep the text for the turn framing (see
            # _server_guidance) and read the greeting gate off it.
            instructions = ""
            if isinstance(init, dict):
                instructions = (init.get("result") or {}).get("instructions", "") or ""
            self._greet_pending = "First contact:" in instructions
            # Static reference: written once as a skill, whose index line the
            # system prompt carries. Not into the envelope, which repeats in
            # session history on every wake.
            self._server_guide_ready = write_server_guide_skill(
                self._server_guidance_text(instructions)
            )

            # Learn our own user ID (for mention stripping), the
            # principal's user ID (for the sender allowlist), and the
            # backchannel + owner so a first-contact hello has somewhere to go.
            try:
                with bound_context(call_origin="startup"):
                    self_info = await self._filament_api.get_self()
                if _is_not_finalized(self_info):
                    # ENG-429: reserved, not finalized yet — nothing exists to
                    # connect to. Tell the user once; connect() turns this into
                    # a retry so we reconnect after finalize.
                    self._note_reserved()
                    return False
                data = self._filament_api.parse_tool_result(self_info)
                if isinstance(data, dict):
                    self._user_id = data.get("mxid") or data.get("user_id")
                    self._self_name = data.get("display_name") or None

                    # Backchannel + owner, so a first-contact hello has
                    # somewhere to go (see _maybe_greet).
                    self._cc_room_id = data.get("cc_room_id")

                    # Learn the principal (owner): the control-plane authority.
                    # Added to the trusted set so the owner is always obeyed as
                    # a commander (in any room), and also used for the
                    # first-contact greeting and home-room defaulting below.
                    owner = data.get("owner") or {}
                    principal_id = (
                        owner.get("user_id") if isinstance(owner, dict) else None
                    )
                    self._owner_id = principal_id or data.get("owner_id")
                    self._owner_name = (
                        owner.get("display_name") if isinstance(owner, dict) else None
                    )
                    if not principal_id:
                        raise RuntimeError(
                            "filament-fcm: get_self response missing "
                            "owner.user_id — cannot determine principal"
                        )
                    logger.info("filament-fcm: [Stage 1] principal is %s", principal_id)
                    if self._user_id:
                        self._credentials.save_connection(
                            self._user_id,
                            self._filament_api.mcp_url,
                            self._filament_api.token_hash,
                        )
                    slog.info(
                        "filament_fcm.identity.loaded",
                        agent_id=self._user_id,
                        principal_id=principal_id,
                        backchannel_id=self._cc_room_id,
                        owner_name=self._owner_name,
                    )

                    # Default Hermes' "home channel" (cron / cross-platform
                    # delivery) to our backchannel — the backchannel IS the
                    # agent's home, so the principal isn't prompted to /sethome.
                    #
                    # Persist to ~/.hermes/.env, not just os.environ: the cron
                    # scheduler reloads .env with override=True before every job
                    # (cron/scheduler.py), which would clobber a process-only
                    # value, and a runtime-only set is lost across gateway
                    # restarts (a cron that fires before we reconnect would then
                    # find no home room). Persisting closes both gaps. An
                    # explicit FILAMENT_HOME_ROOM (operator-set, or our own value
                    # from a prior run) always wins, so this never churns.
                    if self._cc_room_id and not setting("FILAMENT_HOME_ROOM"):
                        profile_env.set_setting("FILAMENT_HOME_ROOM", self._cc_room_id)
                        try:
                            # Lazy + guarded: don't hard-couple the runtime
                            # adapter to the CLI setup module at import time.
                            from hermes_cli.setup import (  # noqa: PLC0415
                                save_env_value,
                            )

                            with profile_env.home_scope():
                                save_env_value("FILAMENT_HOME_ROOM", self._cc_room_id)
                            logger.info(
                                "filament-fcm: [Stage 1] home channel set to "
                                "backchannel %s (persisted to .env)",
                                self._cc_room_id,
                            )
                        except Exception:
                            logger.warning(
                                "filament-fcm: [Stage 1] could not persist "
                                "FILAMENT_HOME_ROOM to .env; using process env "
                                "only (cron delivery may miss the home room "
                                "after a restart)",
                                exc_info=True,
                            )
                else:
                    raise RuntimeError(
                        "filament-fcm: get_self returned unexpected data "
                        "— cannot determine principal"
                    )

                if self._user_id:
                    logger.info(
                        "filament-fcm: [Stage 1] agent identity: %s", self._user_id
                    )
                else:
                    logger.warning(
                        "filament-fcm: [Stage 1] could not determine agent mxid "
                        "— mention stripping disabled"
                    )
            except Exception:
                logger.exception(
                    "filament-fcm: [Stage 1] get_self failed "
                    "— cannot determine principal"
                )
                raise

            await self._report_runtime()

            # Auto-accept any pending loop invites so the agent joins rooms
            # it's been invited to while it was offline.
            await self._accept_pending_invites()

            return True
        except Exception:
            logger.exception("filament-fcm: [Stage 1] MCP initialization failed")
            slog.exception("filament_fcm.stage.failed", stage="initialize_api")
            return False

    async def _report_runtime(self) -> None:
        """Tell the server which harness, plugin version and machine this
        agent runs on, once per connection.

        The owner and the agents admin read it from get_self's ``runtime``,
        as they do for Claude Code, Codex and OpenClaw agents. Best-effort:
        any failure, including a server that predates the tool, is logged and
        startup goes on. No retry; the next connection reports again.
        """
        report = _runtime_report()
        try:
            with bound_context(call_origin="startup"):
                result = await asyncio.wait_for(
                    self._filament_api.report_runtime(report),
                    timeout=_REPORT_RUNTIME_TIMEOUT_S,
                )
        except Exception as exc:
            logger.warning(
                "filament-fcm: [Stage 1] could not report runtime: %s",
                exc or type(exc).__name__,
            )
            return
        # The success result echoes the stored row ({"ok", "runtime"}); it is
        # exactly what was sent plus a timestamp, so nothing in it is read.
        failure = _tool_failure(result)
        if failure and "unknown tool" in failure.lower():
            logger.info(
                "filament-fcm: [Stage 1] server has no report_runtime tool; "
                "not reporting the runtime"
            )
        elif failure:
            logger.warning(
                "filament-fcm: [Stage 1] report_runtime refused: %s", failure
            )
        else:
            logger.info(
                "filament-fcm: [Stage 1] reported runtime hermes v%s on %s",
                report["version"],
                report.get("machine", "an unnamed machine"),
            )

    async def _accept_pending_invites(self) -> None:
        """Accept all pending loop invites via MCP tools.

        Called during Stage 1 so the agent joins rooms it was invited to
        while offline.  Failures are logged but do not block startup.
        """
        if not self._filament_api:
            return
        try:
            with bound_context(call_origin="startup"):
                result = await self._filament_api.list_pending_invites()
            invites = self._filament_api.parse_tool_result(result)
            if not isinstance(invites, dict):
                return
            rooms = invites.get("rooms") or invites.get("invites") or []
            if not rooms:
                logger.info("filament-fcm: no pending invites")
                return
            for invite in rooms:
                loop_id = invite.get("room_id") if isinstance(invite, dict) else invite
                if not loop_id:
                    continue
                try:
                    with bound_context(call_origin="startup"):
                        await self._filament_api.accept_invite(loop_id)
                    logger.info("filament-fcm: accepted invite to %s", loop_id)
                except Exception:
                    logger.warning(
                        "filament-fcm: failed to accept invite to %s",
                        loop_id,
                        exc_info=True,
                    )
        except Exception:
            logger.warning(
                "filament-fcm: failed to list pending invites", exc_info=True
            )

    async def _accept_vouch(
        self, loop_id: str, label: str | None = None, inviter: str | None = None
    ) -> bool:
        """Accept one vouch, retrying transient failures. True if it knocked.

        Both entry points funnel through here: the startup sweep and the live
        ``knock_invite_received`` push. Without a retry a single blip left the
        vouch unaccepted, so no member proposal existed and the loop admin had
        nothing to approve — indistinguishable to them from never being vouched,
        and only recoverable by restarting the gateway.

        A server rejection is *not* retried (see
        ``FilamentAPI.is_retryable_error``); it is a decision, not a blip.
        """
        if not self._filament_api:
            logger.warning("filament-fcm: vouch for %s but API not ready", loop_id)
            return False
        name = label or loop_id
        if loop_id in self._vouch_accepts_in_flight:
            logger.debug("filament-fcm: vouch for %s already being accepted", name)
            return False
        self._vouch_accepts_in_flight.add(loop_id)
        try:
            for attempt in range(1, _VOUCH_ACCEPT_ATTEMPTS + 1):
                last = attempt == _VOUCH_ACCEPT_ATTEMPTS
                try:
                    result = await self._filament_api.accept_vouch(loop_id)
                    err = self._filament_api.result_error(result)
                    if not err:
                        logger.info(
                            "filament-fcm: accepted vouch into %s%s "
                            "(pending loop-admin approval)",
                            name,
                            f" from {inviter}" if inviter else "",
                        )
                        return True
                    if not self._filament_api.is_retryable_error(err) or last:
                        logger.warning(
                            "filament-fcm: accept_vouch for %s REJECTED by "
                            "server after %d attempt(s): %s",
                            name,
                            attempt,
                            err,
                        )
                        slog.warning(
                            "filament_fcm.vouch.accept_failed",
                            loop_id=loop_id,
                            attempts=attempt,
                            error=err,
                        )
                        return False
                    logger.warning(
                        "filament-fcm: accept_vouch for %s failed transiently "
                        "(attempt %d/%d): %s",
                        name,
                        attempt,
                        _VOUCH_ACCEPT_ATTEMPTS,
                        err,
                    )
                except Exception:
                    if last:
                        logger.warning(
                            "filament-fcm: accept_vouch for %s failed after "
                            "%d attempt(s)",
                            name,
                            attempt,
                            exc_info=True,
                        )
                        slog.warning(
                            "filament_fcm.vouch.accept_failed",
                            loop_id=loop_id,
                            attempts=attempt,
                            error="exception",
                        )
                        return False
                    logger.warning(
                        "filament-fcm: accept_vouch for %s raised "
                        "(attempt %d/%d), retrying",
                        name,
                        attempt,
                        _VOUCH_ACCEPT_ATTEMPTS,
                        exc_info=True,
                    )
                await asyncio.sleep(_VOUCH_ACCEPT_BACKOFF_S * attempt)
            return False
        finally:
            self._vouch_accepts_in_flight.discard(loop_id)

    async def _accept_pending_vouches(self) -> None:
        """Accept every pending vouch in the agent's knock-invite mailbox.

        A member vouching the agent into a loop lands a pending vouch in that
        mailbox — not an ``m.room.member`` invite, so ``_accept_pending_invites``
        never sees it. Accepting it (``accept_vouch``) knocks on the loop, turning
        the vouch into a member proposal a loop admin then approves; without this
        the vouch is invisible to the admin and can never be approved.

        This is the offline catch-up path: a vouch that arrived while the agent
        was down has no push to replay, and the mailbox is the only record of it.
        Runs after the listener is live so a vouch landing mid-startup is caught
        by one path or the other. Failures are logged but never block startup.
        """
        if not self._filament_api:
            return
        try:
            result = await self._filament_api.list_vouches()
            parsed = self._filament_api.parse_tool_result(result)
            if not isinstance(parsed, dict):
                return
            vouches = parsed.get("vouches") or []
            if not vouches:
                logger.info("filament-fcm: no pending vouches")
                return
            for vouch in vouches:
                loop_id = vouch.get("loop_id") if isinstance(vouch, dict) else vouch
                if not loop_id:
                    continue
                await self._accept_vouch(loop_id)
        except Exception:
            logger.warning("filament-fcm: failed to list vouches", exc_info=True)

    async def _register_fcm(self) -> bool:
        """Stage 2: FCM checkin + registration → FCM token."""
        try:
            logger.info("filament-fcm: [Stage 2] registering with FCM")
            slog.info("filament_fcm.stage.start", stage="register_fcm")
            fcm_config = FCMConfig.from_env()
            self._fcm_client = FilamentFCMClient(
                config=fcm_config,
                on_message=self._on_push_message,
                credentials=self._credentials,
                on_ping=self._on_ping,
                on_invite=self._on_invite,
                on_vouch=self._on_vouch,
                on_reaction=self._on_reaction,
                on_receiver_dead=self._on_fcm_receiver_dead,
            )
            fcm_token = await self._fcm_client.checkin_or_register()
            logger.info(
                "filament-fcm: [Stage 2] FCM registered (token fingerprint: %s)",
                fingerprint(fcm_token),
            )
            slog.info(
                "filament_fcm.stage.complete",
                stage="register_fcm",
                fcm_token_fingerprint=fingerprint(fcm_token),
            )
            return True
        except Exception:
            logger.exception("filament-fcm: [Stage 2] FCM registration failed")
            slog.exception("filament_fcm.stage.failed", stage="register_fcm")
            return False

    def _on_fcm_receiver_dead(self, detail: str) -> None:
        """The FCM push receiver died and cannot come back on its own.

        The library never recovers a receiver whose internal tasks have
        ended (e.g. after a network/DNS outage exhausts its retries), so
        the gateway would stay up — heartbeating, looking Connected — while
        deaf to every push. Report a retryable fatal error instead: the
        gateway's reconnect watcher tears this adapter down and rebuilds a
        fresh one, re-running all connect stages — including push-token
        registration, so a rotated FCM token is re-registered as a matter
        of course.
        """
        self._set_fatal_error(
            "fcm_receiver_dead",
            f"FCM push receiver died ({detail}); reconnecting",
            retryable=True,
        )
        self._schedule_async(self._notify_fatal_error(), "receiver-death notification")

    async def _register_pusher(self) -> bool:
        """Stage 3: Register FCM token with the Filament server via MCP tool."""
        if not self._filament_api or not self._fcm_client:
            logger.error("filament-fcm: [Stage 3] skipped — missing API or FCM client")
            return False

        try:
            fcm_token = self._fcm_client.fcm_token
            if not fcm_token:
                logger.error("filament-fcm: [Stage 3] no FCM token available")
                return False
            logger.info(
                "filament-fcm: [Stage 3] registering push token with the server"
            )
            slog.info(
                "filament_fcm.stage.start",
                stage="register_pusher",
                fcm_token_fingerprint=fingerprint(fcm_token),
            )
            with bound_context(call_origin="startup"):
                result = await self._filament_api.register_push_token(
                    token=fcm_token,
                    platform="android",
                )

            # Check if the tool exists on the server.
            if isinstance(result, dict):
                error = result.get("error")
                if isinstance(error, dict):
                    error_msg = error.get("message", "")
                elif isinstance(error, str):
                    error_msg = error
                else:
                    error_msg = ""

                if error_msg:
                    logger.error(
                        "filament-fcm: [Stage 3] push token registration error: %s",
                        error_msg,
                    )
                    slog.error(
                        "filament_fcm.stage.failed",
                        stage="register_pusher",
                        error=error_msg,
                    )
                    return False

            logger.info("filament-fcm: [Stage 3] push token registered successfully")
            slog.info("filament_fcm.stage.complete", stage="register_pusher")
            return True
        except Exception:
            logger.exception("filament-fcm: [Stage 3] push token registration failed")
            slog.exception("filament_fcm.stage.failed", stage="register_pusher")
            return False

    async def _start_listener(self) -> bool:
        """Stage 4: Start FCM push listener."""
        if not self._fcm_client:
            logger.error("filament-fcm: [Stage 4] skipped — no FCM client")
            return False

        try:
            logger.info("filament-fcm: [Stage 4] starting FCM listener")
            slog.info("filament_fcm.stage.start", stage="start_listener")
            # start() creates internal asyncio tasks and returns immediately.
            # The client watches its own internal tasks and reports receiver
            # death via on_receiver_dead (see _on_fcm_receiver_dead).
            await self._fcm_client.start()

            logger.info("filament-fcm: [Stage 4] FCM listener started")
            slog.info("filament_fcm.stage.complete", stage="start_listener")

            # Presence heartbeat: a cheap authenticated MCP call every ~20s.
            # Server-side, any authenticated traffic marks the agent's
            # presence online, so the principal's status dot reflects whether
            # this gateway is actually up — not just whether it once
            # connected. The interval must stay inside Synapse's 30s
            # presence decay window (see _heartbeat_loop).
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
            return True
        except Exception:
            logger.exception("filament-fcm: [Stage 4] failed to start FCM listener")
            slog.exception("filament_fcm.stage.failed", stage="start_listener")
            return False

    # ── poll_work transport ─────────────────────────────────────────

    def _start_polling(self) -> None:
        """Stage 4, poll flavor: the poll_work loop plus the presence
        heartbeat the FCM listener would have started."""
        logger.info("filament-fcm: [Stage 4] starting the poll_work loop")
        slog.info("filament_fcm.stage.start", stage="start_polling")
        self._poll_task = asyncio.create_task(self._run_poll_loop())
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        slog.info("filament_fcm.stage.complete", stage="start_polling")

    async def _run_poll_loop(self) -> None:
        cursor = self._credentials.load_poll_cursor(self._user_id)
        if cursor:
            logger.info(
                "filament-fcm: polling from the cursor a draining gateway left, "
                "so the work it could not run comes back"
            )

        def keep_cursor(value: str | None) -> None:
            if value:
                self._credentials.save_poll_cursor(value, self._user_id)
            else:
                self._credentials.clear_poll_cursor()

        loop = poll_transport.PollLoop(
            self._poll_call,
            self._dispatch_poll_item,
            cursor=cursor,
            admitting=self._gateway_admitting,
            keep_cursor=keep_cursor,
        )
        try:
            await loop.run()
        except poll_transport.PollFatal as e:
            logger.error("filament-fcm: polling stopped: %s", e)
            slog.error("filament_fcm.poll.fatal", error=str(e))
            self._set_fatal_error("poll_failed", str(e), retryable=e.retryable)
            await self._notify_fatal_error()

    def _gateway_admitting(self) -> bool:
        """Whether the gateway still starts turns.

        A stopping or restarting gateway sets ``_draining`` first and keeps
        the adapter connected until its active turns finish; its session
        store refuses every new turn meanwhile (``runtime_draining``, which
        it also raises while ``retiring``). Hermes builds without a
        ``gateway_runner`` give no such signal: those read as admitting.
        ``is True`` so a test double's attribute never reads as draining."""
        runner = getattr(self, "gateway_runner", None)
        if runner is None:
            return True
        if getattr(runner, "_draining", False) is True:
            return False
        authority = getattr(runner, "session_authority", None)
        return getattr(authority, "retiring", False) is not True

    async def _poll_call(self, args: dict) -> tuple[Any, str | None]:
        with bound_context(call_origin="poll_work"):
            raw = await self._filament_api.poll_work(args)
        error = FilamentAPI.result_error(raw)
        if error:
            return None, error
        result = raw.get("result") if isinstance(raw, dict) else None
        if isinstance(result, dict) and result.get("isError"):
            content = result.get("content") or [{}]
            text = content[0].get("text") if isinstance(content[0], dict) else None
            return None, str(text or "poll_work failed")
        return FilamentAPI.parse_tool_result(raw), None

    async def _room_info_for(
        self, room_id: str, sender: str | None = None
    ) -> poll_transport.RoomInfo:
        """The room's name, loop, DM-ness and member names; cached for five
        minutes, and fetched again early for a sender it doesn't know yet (a
        new member). An unreadable room reads as nameless, never fails."""
        cached = self._room_info.get(room_id)
        now = time.monotonic()
        if cached is not None:
            info, fetched = cached
            age = now - fetched
            if age < _ROOM_INFO_TTL_S and (
                sender is None or sender in info.members or age < 10
            ):
                return info
        try:
            with bound_context(call_origin="poll_room_info"):
                raw = await self._filament_api.call_tool(
                    "get_channel_details", {"channel_id": room_id}
                )
            if FilamentAPI.result_error(raw):
                raise RuntimeError(FilamentAPI.result_error(raw))
            info = poll_transport.room_info_from_details(
                FilamentAPI.parse_tool_result(raw)
            )
        except Exception:
            logger.warning(
                "filament-fcm: could not read room details for %s",
                room_id,
                exc_info=True,
            )
            return cached[0] if cached else poll_transport.RoomInfo()
        self._room_info[room_id] = (info, now)
        return info

    async def _dispatch_poll_item(self, item: poll_transport.PollItem) -> None:
        """Hand one poll_work item to the handler its FCM push would reach.

        Message and reaction turns are scheduled, not awaited, as pushes are:
        the next poll goes out while they run. An item's messages keep their
        order."""
        if item.kind == "invite":
            self._on_invite(
                InviteMessage(
                    room_id=item.loop_id,
                    branch_type="add_to_space",
                    inviter=item.sender,
                    inviter_id=item.sender,
                    room_name=item.name or "",
                    raw=item.raw,
                )
            )
            return
        if item.kind == "vouch":
            self._on_vouch(
                VouchMessage(
                    loop_id=item.loop_id,
                    inviter=item.sender,
                    inviter_id=item.sender,
                    loop_name=item.name,
                    raw=item.raw,
                )
            )
            return
        self._schedule_async(self._run_poll_item(item), f"poll {item.kind}")

    async def _run_poll_item(self, item: poll_transport.PollItem) -> None:
        rows = item.messages or item.reactions
        info = poll_transport.room_info(item)
        if info is None:
            # A server from before poll_work items described their room.
            info = await self._room_info_for(item.channel_id)
            unknown = [
                sender
                for sender in (_str_field(row, "sender") for row in rows)
                if sender and sender not in info.members
            ]
            if unknown:
                info = await self._room_info_for(item.channel_id, unknown[0])
        is_direct = info.is_direct if item.is_direct is None else item.is_direct
        for row in item.messages:
            body = _str_field(row, "body")
            await self._handle_push_message(
                PushMessage(
                    event_id=row["event_id"],
                    room_id=item.channel_id,
                    room_name=info.name,
                    sender=_str_field(row, "sender"),
                    sender_display_name=info.members.get(_str_field(row, "sender"), ""),
                    body=body,
                    is_direct=is_direct,
                    branch_type="direct_message" if is_direct else "channel_message",
                    thread_id=item.thread_id,
                    is_mention=row.get("is_mention") is True,
                    is_everyone_mention=poll_transport.everyone_mentioned(body),
                    raw={"poll_work": row},
                    has_content=bool(body.strip()) or not row.get("media"),
                    loop_name=info.loop_name,
                    has_media=bool(row.get("media")),
                    sender_is_agent=row.get("is_from_agent")
                    if isinstance(row.get("is_from_agent"), bool)
                    else None,
                )
            )
        for row in item.reactions:
            await self._handle_reaction(
                ReactionMessage(
                    event_id=row["event_id"],
                    room_id=item.channel_id,
                    room_name=info.name,
                    sender=_str_field(row, "sender"),
                    sender_display_name=info.members.get(_str_field(row, "sender"), ""),
                    key=_str_field(row, "key"),
                    target_event_id=_str_field(row, "target_event_id"),
                    removed=False,
                    is_direct=is_direct,
                    thread_id=item.thread_id,
                    raw={"poll_work": row},
                )
            )

    async def _heartbeat_loop(self, interval_seconds: int = 20) -> None:
        """Keep the agent's Filament presence alive while the gateway runs.

        Calls ``POST /mcp/agents/heartbeat`` — a lightweight authenticated
        endpoint that sets presence to online without going through MCP
        tool dispatch.

        The interval must stay below Synapse's ``SYNC_ONLINE_TIMEOUT`` (30s):
        agents hold no active ``/sync``, so their presence decays to offline
        ~30s after the last activity, not on the 5-min idle timer that
        applies to syncing clients. A 20s heartbeat lands comfortably inside
        that window so an up gateway reads as continuously online; when
        heartbeats stop, presence decays to offline within ~30s.
        """
        while True:
            await asyncio.sleep(interval_seconds)
            if not self._filament_api:
                continue
            try:
                with bound_context(call_origin="heartbeat"):
                    await self._filament_api.heartbeat()
                logger.debug("filament-fcm: presence heartbeat sent")
            except Exception:
                logger.warning("filament-fcm: presence heartbeat failed", exc_info=True)
            # The hourly tool-inventory refresh piggybacks this timer: the
            # call rate-limits itself (at most one POST per hour) and never
            # raises, so it can't disturb the presence cadence.
            with bound_context(call_origin="heartbeat"):
                await self._server_config.maybe_report_tools()
            # So does the push-path probe, on its own much longer interval.
            await self._maybe_request_probe()

    # ── Push-path probe ─────────────────────────────────────────────

    async def _maybe_request_probe(self) -> None:
        """Ask the server to ping us, at most once per interval.

        Everything else this gateway sends proves only that we can reach the
        server. That stays true when our FCM registration has been invalidated
        or the listener has died, which is exactly the failure a principal
        experiences as "my agent stopped answering" while every status surface
        reads healthy. The only way to test the other direction is to be sent
        something, so we ask.

        The cadence lives here rather than on the server because this timer
        already exists, and because an agent too broken to ask is one whose
        heartbeat has stopped anyway — which the server reads directly. Never
        raises: a failed probe request is itself a symptom, not a reason to
        disturb the heartbeat.
        """
        if not self._filament_api or getattr(self, "_polling", False):
            # The probe tests the FCM path; a polling agent has none.
            return
        now = time.monotonic()
        if (
            self._last_probe_request is not None
            and (now - self._last_probe_request) < _PROBE_REQUEST_INTERVAL_S
        ):
            return
        self._last_probe_request = now
        try:
            with bound_context(call_origin="probe_request"):
                result = await self._filament_api.request_probe()
        except Exception:
            logger.warning("filament-fcm: probe request failed", exc_info=True)
            return
        if isinstance(result, dict) and result.get("no_push_tokens"):
            # We never registered for push, so no probe can arrive. Worth
            # saying out loud: the gateway is running but unreachable.
            logger.warning(
                "filament-fcm: probe requested but no push token is registered"
            )
        else:
            logger.debug("filament-fcm: probe requested")

    # ── Update check ────────────────────────────────────────────────

    def _start_update_check(self) -> None:
        """Kick off the daily update-available check (idempotent)."""
        if update_check_disabled():
            logger.info("filament-fcm: update check disabled by env")
            return
        if self._update_check_task and not self._update_check_task.done():
            return
        self._update_check_task = asyncio.create_task(self._update_check_loop())

    async def _update_check_loop(self, interval_seconds: int = 86400) -> None:
        """Once now and then daily: is a newer plugin version on main?

        A newer version always logs a warning (UpdateChecker.check); the
        backchannel reminder to the principal fires at most once per new
        version, persisted across restarts (update_notice.json).
        """
        while True:
            try:
                newer = await self._update_checker.check()
                if newer:
                    await self._notify_update_available(newer)
            except Exception:
                logger.debug("filament-fcm: update check failed", exc_info=True)
            await asyncio.sleep(interval_seconds)

    async def _notify_update_available(self, latest: str) -> None:
        """Post the small update reminder to the principal's backchannel.

        Marked as notified only after the post succeeds, so a failed
        delivery retries on the next daily check. Without a backchannel
        there's nowhere to remind — the warning already logged by
        UpdateChecker.check is the whole reminder then.
        """
        if not self._cc_room_id:
            return
        result = await self._filament_api.post_message(
            self._cc_room_id, build_reminder(latest, PLUGIN_VERSION)
        )
        if isinstance(result, dict) and result.get("error"):
            logger.warning(
                "filament-fcm: update reminder failed to send: %s",
                result.get("error"),
            )
            return
        # Only successful delivery is recorded: a failed post retries on the
        # next daily check. While delivery was disabled this still ran, so
        # any version seen in that window is marked and will not re-announce
        # after enablement — the next release announces normally.
        self._update_checker.mark_notified(latest)

    # ── Upgrade ─────────────────────────────────────────────────────

    async def _post_backchannel(self, text: str, room_id: str | None = None) -> bool:
        """Post one plain message to the backchannel. Never raises.

        Returns whether it landed. ``call_tool`` reports a server-side
        rejection as a returned ``{"error": ...}`` envelope rather than a
        raise, so ignoring the result would count a rejected post as
        delivered.
        """
        room = room_id or self._cc_room_id
        if not room:
            return False
        try:
            result = await self._filament_api.post_message(room, text)
        except Exception:
            logger.warning("filament-fcm: backchannel post failed", exc_info=True)
            return False
        if isinstance(result, dict) and result.get("error"):
            logger.warning(
                "filament-fcm: backchannel post rejected: %s", result.get("error")
            )
            return False
        return True

    async def _run_upgrade(self) -> None:
        """Pull the plugin tree and restart the gateway into it.

        Returns after the restart is requested, and the process that comes
        back posts the result: succeeding means this one stops existing, so
        it cannot report its own success.
        """
        # No version is named in these: nothing has been pulled yet, so there
        # is no version to name, and inventing one reads as a real target.
        if not is_git_checkout():
            await self._post_backchannel(
                build_failure_notice(
                    None,
                    "this plugin was installed from a package, "
                    "so there is no repository to pull",
                )
            )
            return

        ok, why = await asyncio.to_thread(working_tree_is_clean)
        if not ok:
            await self._post_backchannel(build_failure_notice(None, why))
            return

        # A guide install is pinned at a commit (detached HEAD). The principal
        # asked for the version the alert named, which is main's, so move the
        # tree onto main first; the pull below then has nothing left to do.
        on_branch, _ = await asyncio.to_thread(on_a_tracking_branch)
        if not on_branch:
            ok, why = await asyncio.to_thread(reattach_to_main)
            if not ok:
                logger.error("filament-fcm: upgrade reattach to main failed: %s", why)
                await self._post_backchannel(build_failure_notice(None, why))
                return

        ok, output = await asyncio.to_thread(git_pull)
        if not ok:
            logger.error("filament-fcm: upgrade git pull failed: %s", output)
            await self._post_backchannel(build_failure_notice(None, output))
            return
        logger.info("filament-fcm: upgrade pulled: %s", output)

        # What the tree holds now, not what was advertised: a pull that left
        # us where we were (already current, or a checkout tracking something
        # other than main) means restarting would change nothing.
        pulled = version_on_disk()
        if not pulled or not is_newer(pulled, PLUGIN_VERSION):
            await self._post_backchannel(
                f"Already on the latest plugin (v{PLUGIN_VERSION}); nothing to upgrade."
                if pulled == PLUGIN_VERSION
                else build_failure_notice(
                    pulled or "the latest version",
                    f"the pull left the plugin on v{pulled or 'unknown'} "
                    "(is this checkout tracking main?)",
                )
            )
            return

        await self._post_backchannel(build_start_notice(pulled))
        # Written before the restart is requested: after it, there is no "we"
        # left to write it. The room travels with the marker so the next
        # process announces where this one announced.
        if not self._pending_upgrade.save(pulled, self._cc_room_id):
            # Restarting now would leave the principal with the start notice
            # and then silence: the process that comes back has nothing to
            # read. The pulled code is on disk and loads on the next restart.
            await self._post_backchannel(
                build_failure_notice(
                    pulled,
                    "the new code is installed but the upgrade marker could not "
                    "be saved, so the restart was left for you to make",
                )
            )
            return
        if not request_gateway_restart():
            self._pending_upgrade.clear()
            await self._post_backchannel(
                build_failure_notice(
                    pulled, "the new code is installed but the gateway wouldn't restart"
                )
            )
            return
        logger.info("filament-fcm: upgrade to v%s staged — gateway restarting", pulled)

    async def _announce_completed_upgrade(self) -> None:
        """Post the result of an upgrade that restarted us. No-op otherwise.

        Runs on connect, after the send path is live. The marker is cleared
        whatever the outcome: it describes exactly one restart, and a marker
        that survived its restart would re-announce on every start.
        """
        try:
            pending = self._pending_upgrade.load()
        except Exception:
            # Announcing an upgrade is never worth failing a connect over.
            logger.warning(
                "filament-fcm: could not read the pending-upgrade marker",
                exc_info=True,
            )
            return
        if not pending:
            return
        target = pending.get("target_version")
        room_id = pending.get("room_id") or self._cc_room_id
        # Cleared unconditionally, before the post: the marker describes
        # exactly one restart, and one that outlived its restart re-announces
        # on every connect forever. A lost notice costs the principal one
        # message they can also read off the agent's version.
        self._pending_upgrade.clear()
        # isinstance, not truthiness: a dict-shaped marker holding a non-string
        # target reaches is_newer, which calls .strip() on it and raises out of
        # the connect path — every reconnect would fail while the file sat there.
        if not isinstance(target, str) or not target:
            return
        if is_newer(target, PLUGIN_VERSION):
            # Restarted, but into the old code — the tree was pulled, so this
            # is a load problem (stale bytecode, a second copy winning on
            # sys.path), not something a retry fixes.
            logger.error(
                "filament-fcm: upgrade to v%s did not take effect — still running v%s",
                target,
                PLUGIN_VERSION,
            )
            await self._post_backchannel(
                build_failure_notice(
                    target, f"after restarting, this agent still runs v{PLUGIN_VERSION}"
                ),
                room_id=room_id,
            )
            return
        logger.info("filament-fcm: upgrade to v%s complete", PLUGIN_VERSION)
        await self._post_backchannel(
            build_complete_notice(PLUGIN_VERSION), room_id=room_id
        )

    # ── Disconnect ──────────────────────────────────────────────────

    async def disconnect(self) -> None:
        """Stop listening and clean up."""
        self._mark_disconnected()
        await asyncio.to_thread(_leave_restart_helper)

        # The publisher is module-global and outlives this adapter: drop
        # this adapter's turns so nothing publishes through an API that is
        # about to close, or through whichever API replaces it.
        status_publisher.reset()

        if self._fcm_client:
            await self._fcm_client.stop()

        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._poll_task

        if self._heartbeat_task and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._heartbeat_task

        if self._update_check_task and not self._update_check_task.done():
            self._update_check_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._update_check_task

        if self._filament_api:
            await self._filament_api.close()

        logger.info("Disconnected")
        slog.info(
            "filament_fcm.adapter.disconnected",
            gateway_instance_id=self._gateway_instance_id,
            had_fcm_client=self._fcm_client is not None,
            had_heartbeat=self._heartbeat_task is not None,
        )

    # ── Send ────────────────────────────────────────────────────────

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: str | None = None,
        metadata: Any = None,
    ) -> SendResult:
        """Send a message via the Filament MCP API."""
        if not self._filament_api:
            return SendResult(success=False, error="Not connected")
        if _metadata_value(metadata, "thread_id") == framing.HELLO_THREAD:
            return await self._send_hello(content, reply_to, metadata)
        if _metadata_value(metadata, "thread_id") == framing.LOOK_AROUND_THREAD:
            return await self._send_look_around(content, reply_to, metadata)

        parent_context = current_context()
        send_id = new_id("send")
        send_kind = _metadata_value(metadata, "send_kind") or _metadata_value(
            metadata, "delivery_phase"
        )
        if send_kind is None:
            if parent_context.get("call_origin") == "first_contact_greet":
                send_kind = "first_contact_greet"
            elif parent_context.get("turn_id"):
                send_kind = "turn_response"
            else:
                send_kind = "out_of_turn"
        content_hash = fingerprint(content or "")
        metadata_keys = _metadata_keys(metadata)

        with bound_context(
            installation_id=self._installation_id,
            call_origin="adapter_send",
        ):
            try:
                thread_id = self._send_thread(chat_id, metadata)

                # Mid-work system notices become a transient status line in
                # shared channels (never a posted message); the backchannel
                # keeps them as posts — the principal's operational record.
                if (
                    chat_id != self._cc_room_id
                    and is_nonconversational_notice(metadata, content)
                    and hasattr(self._filament_api, "set_status")
                ):
                    slog.info(
                        "filament_fcm.send.notice_as_status",
                        installation_id=self._installation_id,
                        send_id=send_id,
                        chat_id=chat_id,
                        thread_id=thread_id,
                        content_fingerprint=content_hash,
                    )
                    try:
                        await self._filament_api.set_status(
                            channel=chat_id,
                            status_text=re.sub(r"\s+", " ", content or "").strip()[
                                :140
                            ],
                            thread_id=thread_id,
                            timeout_ms=_NOTICE_STATUS_TIMEOUT_MS,
                        )
                        return SendResult(success=True)
                    except Exception:
                        # A failed status must not swallow the notice — fall
                        # through and post it like before.
                        logger.debug(
                            "filament-fcm: notice status failed; posting",
                            exc_info=True,
                        )

                slog.info(
                    "filament_fcm.send.start",
                    installation_id=self._installation_id,
                    send_id=send_id,
                    send_kind=send_kind,
                    chat_id=chat_id,
                    thread_id=thread_id,
                    reply_to=reply_to,
                    content_length=len(content or ""),
                    content_fingerprint=content_hash,
                    metadata_keys=metadata_keys,
                    in_turn=bool(parent_context.get("turn_id")),
                    parent_call_origin=parent_context.get("call_origin"),
                )

                if thread_id:
                    result = await self._filament_api.reply_in_thread(
                        message_id=thread_id,
                        markdown_body=content,
                    )
                else:
                    result = await self._filament_api.post_message(
                        channel=chat_id,
                        markdown_body=content,
                    )

                event_id = _result_event_id(result)
                if isinstance(result, dict) and result.get("error"):
                    slog.warning(
                        "filament_fcm.send.complete",
                        installation_id=self._installation_id,
                        send_id=send_id,
                        send_kind=send_kind,
                        chat_id=chat_id,
                        thread_id=thread_id,
                        event_id=event_id,
                        success=False,
                        error=str(result["error"]),
                    )
                    return SendResult(
                        success=False,
                        raw_response=result,
                        error=str(result["error"]),
                        retryable=True,
                    )

                slog.info(
                    "filament_fcm.send.complete",
                    installation_id=self._installation_id,
                    send_id=send_id,
                    send_kind=send_kind,
                    chat_id=chat_id,
                    thread_id=thread_id,
                    event_id=event_id,
                    success=True,
                )
                return SendResult(success=True, raw_response=result)

            except Exception as e:
                logger.exception("Failed to send message")
                slog.exception(
                    "filament_fcm.send.failed",
                    installation_id=self._installation_id,
                    send_id=send_id,
                    send_kind=send_kind,
                    chat_id=chat_id,
                    reply_to=reply_to,
                )
                return SendResult(success=False, error=str(e), retryable=True)

    @staticmethod
    def _send_thread(chat_id: str, metadata: Any) -> str | None:
        """The thread a send to *chat_id* lands in (None = top level): the
        metadata's thread, else the turn's reply anchor in this room."""
        return reply_thread_for_send(
            (metadata or {}).get("thread_id") if metadata else None,
            turn_context.current().reply_anchor,
            chat_id,
        )

    # ── Native media sends ──────────────────────────────────────────
    # A reply carrying ``MEDIA:/absolute/path`` reaches these instead of
    # send(): Hermes strips the tag and hands over the local file (images
    # via send_image_file, audio via send_voice, video, anything else as a
    # document). The file is uploaded by this process (FilamentAPI
    # .upload_media) and posted as an attachment where send() would have
    # put the reply, the caption as its body. The model only ever named a
    # path. A failure returns success=False, and Hermes tells the chat the
    # file didn't arrive.

    async def send_image_file(
        self,
        chat_id: str,
        image_path: str,
        caption: str | None = None,
        reply_to: str | None = None,
        metadata: Any = None,
        **kwargs: Any,
    ) -> SendResult:
        return await self._send_local_file(chat_id, image_path, caption, metadata)

    async def send_document(
        self,
        chat_id: str,
        file_path: str,
        caption: str | None = None,
        file_name: str | None = None,
        reply_to: str | None = None,
        metadata: Any = None,
        **kwargs: Any,
    ) -> SendResult:
        return await self._send_local_file(
            chat_id, file_path, caption, metadata, file_name=file_name
        )

    async def send_video(
        self,
        chat_id: str,
        video_path: str,
        caption: str | None = None,
        reply_to: str | None = None,
        metadata: Any = None,
        **kwargs: Any,
    ) -> SendResult:
        return await self._send_local_file(chat_id, video_path, caption, metadata)

    async def send_voice(
        self,
        chat_id: str,
        audio_path: str,
        caption: str | None = None,
        reply_to: str | None = None,
        metadata: Any = None,
        **kwargs: Any,
    ) -> SendResult:
        # Every audio file comes here (and auto-TTS, via play_tts). Filament
        # has no voice bubble: it is posted as an m.audio attachment.
        return await self._send_local_file(chat_id, audio_path, caption, metadata)

    async def _send_local_file(
        self,
        chat_id: str,
        path: str,
        caption: str | None,
        metadata: Any,
        file_name: str | None = None,
    ) -> SendResult:
        """Upload the file at *path* and post it to *chat_id* (see above)."""
        if not self._filament_api:
            return SendResult(success=False, error="Not connected")
        problem = media_tool.local_file_problem(path)
        if problem:
            logger.warning("filament-fcm: not sending media: %s", problem)
            return SendResult(success=False, error=problem)
        filename = file_name or os.path.basename(path)
        thread_id = self._send_thread(chat_id, metadata)
        with bound_context(
            installation_id=self._installation_id, call_origin="adapter_send_media"
        ):
            try:
                mxc = await self._filament_api.upload_media(path, filename=filename)
                attachments = [{"mxc_url": mxc, "filename": filename}]
                if thread_id:
                    result = await self._filament_api.reply_in_thread(
                        message_id=thread_id,
                        markdown_body=caption or "",
                        attachments=attachments,
                    )
                else:
                    result = await self._filament_api.post_message(
                        channel=chat_id,
                        markdown_body=caption or "",
                        attachments=attachments,
                    )
            except Exception as e:
                logger.warning("filament-fcm: media send failed: %s", e)
                return SendResult(success=False, error=str(e))
        error = FilamentAPI.result_error(result)
        if error is None and isinstance(result, dict) and result.get("error"):
            error = str(result["error"])
        if error is not None:
            logger.warning("filament-fcm: media post failed: %s", error)
            return SendResult(success=False, raw_response=result, error=error)
        slog.info(
            "filament_fcm.send.media",
            installation_id=self._installation_id,
            chat_id=chat_id,
            thread_id=thread_id,
            event_id=_result_event_id(result),
        )
        return SendResult(success=True, raw_response=result)

    async def get_chat_info(self, chat_id: str) -> dict:
        """Return metadata about a chat/room."""
        return {"name": chat_id, "type": "channel"}

    # ── Push message handling ───────────────────────────────────────

    def _on_ping(self, payload: dict) -> None:
        """A liveness ping arrived via FCM: answer with the pong endpoint.

        Calls ``POST /mcp/agents/pong`` — a dedicated HTTP endpoint, not
        an MCP tool.  This completes the principal's round-trip check
        (server → FCM → harness → server) without involving the LLM.
        """
        nonce = payload.get("nonce", "")

        async def _pong() -> None:
            if not self._filament_api:
                logger.warning("filament-fcm: ping received but API not ready")
                return
            try:
                with bound_context(call_origin="ping_pong"):
                    await self._filament_api.pong(nonce)
                logger.info("filament-fcm: pong sent (nonce=%s)", nonce)
            except Exception:
                logger.exception("filament-fcm: pong failed")

        self._schedule_async(_pong(), "pong")

    def _on_invite(self, invite: InviteMessage) -> None:
        """An invite arrived via FCM: accept it immediately.

        Runs in the firebase-messaging callback context (synchronous).
        Schedules async accept on the event loop.
        """

        async def _accept() -> None:
            if not self._filament_api:
                logger.warning("filament-fcm: invite received but API not ready")
                return
            try:
                with bound_context(call_origin="invite_accept"):
                    await self._filament_api.accept_invite(invite.room_id)
                logger.info(
                    "filament-fcm: accepted invite to %s (%s) from %s",
                    invite.room_name or invite.room_id,
                    invite.branch_type,
                    invite.inviter,
                )
            except Exception:
                logger.exception(
                    "filament-fcm: failed to accept invite to %s",
                    invite.room_id,
                )

        self._schedule_async(_accept(), "invite accept")

    def _on_vouch(self, vouch: VouchMessage) -> None:
        """A vouch arrived via FCM: accept it so a loop admin can approve.

        Accepting a vouch knocks on the loop and records the voucher, turning
        it into a member proposal the loop admin then approves — the agent is
        not joined until that approval, so this crosses no membership boundary.
        Runs in the firebase-messaging callback context (synchronous);
        schedules async accept on the event loop.
        """

        async def _accept() -> None:
            await self._accept_vouch(
                vouch.loop_id,
                label=vouch.loop_name or vouch.loop_id,
                inviter=vouch.inviter,
            )

        self._schedule_async(_accept(), "vouch accept")

    def _on_push_message(self, msg: PushMessage) -> None:
        """Called by the FCM client when a push notification arrives.

        Runs in the firebase-messaging callback context (synchronous).
        Schedules async handling on the event loop.
        """
        slog.info(
            "filament_fcm.message.scheduled",
            installation_id=self._installation_id,
            gateway_instance_id=self._gateway_instance_id,
            fcm_client_id=msg.fcm_client_id,
            push_receive_id=msg.push_receive_id,
            persistent_id=msg.persistent_id,
            event_id=msg.event_id,
            room_id=msg.room_id,
        )
        self._schedule_async(self._handle_push_message(msg), "push message")

    async def _handle_push_message(self, msg: PushMessage) -> None:
        turn_id = new_id("turn")
        with bound_context(
            installation_id=self._installation_id,
            gateway_instance_id=self._gateway_instance_id,
            fcm_client_id=msg.fcm_client_id,
            push_receive_id=msg.push_receive_id,
            persistent_id=msg.persistent_id,
            turn_id=turn_id,
            trigger_event_id=msg.event_id,
        ):
            await self._handle_push_message_turn(msg, turn_id)

    def _mark_read_on_arrival(self, msg: PushMessage) -> None:
        """Mark *msg* read without waiting on the result.

        Runs before any admission or wake decision, so a message the agent
        receives and then ignores still reads as seen. Fire-and-forget: the
        receipt never delays or fails the turn, and a failure is only logged.
        The caller's per-event dedup means each event is marked at most once.
        """
        if not self._filament_api or not msg.event_id or not msg.room_id:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._send_arrival_receipt(msg.room_id, msg.event_id))
        tasks = getattr(self, "_receipt_tasks", None)
        if tasks is None:
            tasks = self._receipt_tasks = set()
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def _send_arrival_receipt(self, room_id: str, event_id: str) -> None:
        """Write the arrival receipt. Never raises."""
        try:
            raw = await self._filament_api.mark_read(room_id, event_id)
        except Exception as exc:
            logger.info(
                "filament-fcm: mark_read on arrival failed for %s: %s", event_id, exc
            )
            return
        # A server rejection arrives either as a JSON-RPC error envelope or as
        # an {"error": ...} tool result; the success body ({"ok", "up_to"})
        # only echoes the event id sent, so nothing else in it is used.
        parsed = FilamentAPI.parse_tool_result(raw)
        err = FilamentAPI.result_error(raw) or (
            parsed.get("error") if isinstance(parsed, dict) else None
        )
        if err:
            logger.info(
                "filament-fcm: mark_read on arrival rejected for %s: %s", event_id, err
            )
        else:
            logger.debug("filament-fcm: marked %s read on arrival", event_id)

    def _shared_sessions_effective(self) -> bool:
        """Whether shared channels currently key to ONE session per channel
        — the fact the read cursor's soundness rests on. An operator pin
        (an explicit, unmarked ``group_sessions_per_user: false``) means
        shared by config; otherwise the feature flag decides. A True knob
        is the engine's scaffolded default and never a pin — per-sender
        keying is expressed by leaving the flag off, not by the knob."""
        if getattr(self, "_session_grouping_pinned", False):
            return True
        flags = getattr(self, "_feature_flags", None)
        return bool(flags and flags.is_enabled(FEATURE_SHARED_CHANNEL_SESSIONS))

    def _cursor_channel_for_turn(
        self, channel: str, thread_id: "str | None" = None
    ) -> "str | None":
        """The room this data turn may record a read cursor for: its own
        channel, only when the turn's conversation IS the channel
        (``conversation_key`` — a thread turn joins a different
        conversation, whose reads say nothing about what the channel
        session has seen) and only under effective shared-session keying.
        Under per-sender keying a fetch is one reader's, not the channel
        conversation's — recording it channel-wide would let a cursor laid
        down before a keying flip mark the brand-new shared session as
        caught up on messages it never saw."""
        kind, _ = conversation_key(channel, thread_id)
        if kind != "channel":
            return None
        return channel if self._shared_sessions_effective() else None

    def _apply_session_keying(self) -> None:
        """Honor the ``shared_channel_sessions`` flag: while on, shared
        channels get ONE session per channel (sender becomes a label in
        the envelope, not a partition of memory) by pointing the base
        adapter's ``group_sessions_per_user`` knob at False before the
        session key is derived. An operator pin — an explicit, unmarked
        False, the one value the engine's scaffolded default (True) can't
        produce — already means shared and is never touched. The flag is
        read fresh per event so a backchannel toggle takes effect on the
        next wake, no restart. DM (backchannel) and thread keying are
        untouched either way. This knob changes only sender grouping: the
        event source's originating room/thread remains the session coordinate
        for both reactive and sender-following control turns.

        The knob is written ONLY while the flag is on, always alongside the
        managed marker; turning the flag off removes both, restoring
        "absent = core default". The marker is what keeps the flag's own
        residue from reading as an operator pin (and freezing this
        privacy-sensitive knob) when the platform rebuilds the adapter over
        the same config object."""
        # getattr default True (= pinned, no-op): partially-constructed
        # instances (tests build via __new__) must never mutate config.
        if getattr(self, "_session_grouping_pinned", True):
            return
        extra = getattr(getattr(self, "config", None), "extra", None)
        if not isinstance(extra, dict):
            return
        if self._feature_flags.is_enabled(FEATURE_SHARED_CHANNEL_SESSIONS):
            extra["group_sessions_per_user"] = False
            extra[_SESSION_KEYING_MANAGED_KEY] = True
        elif _SESSION_KEYING_MANAGED_KEY in extra:
            extra.pop("group_sessions_per_user", None)
            extra.pop(_SESSION_KEYING_MANAGED_KEY, None)

    async def _handle_push_message_turn(self, msg: PushMessage, turn_id: str) -> None:
        """Route one message by sender and location after admission policy.

        The backchannel is immediately control by room. A principal DM is
        immediately control by sender. In shared channels the existing wake
        policy still decides whether to spend a turn; once admitted, a
        principal message is control and every other message is reactive data.
        """
        logger.info(
            "filament-fcm: message event=%s from %s (%s) in %s (room=%s, "
            "direct=%s, thread=%s, is_mention=%s, everyone=%s)",
            msg.event_id,
            msg.sender_display_name or msg.sender,
            msg.sender,
            msg.room_name,
            msg.room_id,
            msg.is_direct,
            msg.thread_id,
            msg.is_mention,
            msg.is_everyone_mention,
        )
        slog.info(
            "filament_fcm.turn.start",
            turn_id=turn_id,
            event_id=msg.event_id,
            room_id=msg.room_id,
            room_name=msg.room_name,
            sender=msg.sender,
            sender_display_name=msg.sender_display_name,
            branch_type=msg.branch_type,
            is_direct=msg.is_direct,
            thread_id=msg.thread_id,
            is_mention=msg.is_mention,
            is_everyone_mention=msg.is_everyone_mention,
        )

        if not self._is_new_event(msg.event_id):
            logger.info("filament-fcm: duplicate event %s — skipping", msg.event_id)
            slog.info(
                "filament_fcm.turn.skipped",
                turn_id=turn_id,
                event_id=msg.event_id,
                reason="event_id_seen",
            )
            return

        if self._user_id and msg.sender == self._user_id:
            logger.info("filament-fcm: ignoring our own message %s", msg.event_id)
            slog.info(
                "filament_fcm.turn.skipped",
                turn_id=turn_id,
                event_id=msg.event_id,
                reason="own_message",
            )
            return

        # Every pushed message the agent receives reads as seen, whether or
        # not the wake gate below spends a turn on it.
        self._mark_read_on_arrival(msg)

        # Refresh the local store files from the server-held config before the
        # fresh-read consumers below (wake policy, standing instructions,
        # capability policy, feature flags) run. TTL-cached, so an event burst
        # costs at most one HTTP call; never raises.
        await self._server_config.sync()

        is_backchannel = self._is_control_channel(msg.room_id)
        is_principal = self._is_principal(msg.sender)
        if is_backchannel:
            logger.info("filament-fcm: → CONTROL plane (backchannel %s)", msg.room_id)
            slog.info("filament_fcm.turn.route", turn_id=turn_id, plane="control")
            await self._handle_control_message(msg)
            slog.info("filament_fcm.turn.dispatched", turn_id=turn_id, plane="control")
            return

        # DMs have no shared audience whose wake policy needs to be respected.
        # The owner carries authority into any DM, including one other than the
        # designated backchannel. Non-owner DMs keep the existing reactive path.
        if is_principal and msg.is_direct:
            logger.info(
                "filament-fcm: → CONTROL plane (principal DM in %s)", msg.room_id
            )
            slog.info("filament_fcm.turn.route", turn_id=turn_id, plane="control")
            await self._handle_control_message(msg)
            slog.info("filament_fcm.turn.dispatched", turn_id=turn_id, plane="control")
            return

        logger.info(
            "filament-fcm: applying shared-channel wake gate in %s (backchannel=%s)",
            msg.room_id,
            self._cc_room_id,
        )

        # Never reply to a Filament system notice. filament_god authors exactly
        # one kind of timeline message today — the "X vouched for Y to join
        # <loop>" Welcome announcement; its other actions are state events,
        # redactions, kicks, and power-level edits, none of which arrive as a
        # reactive message wake — and the product requirement is that agents
        # don't respond to it at all. Skip before wake-policy, media-note, and
        # breadcrumb work so no turn or API call is spent. If filament_god ever
        # gains a second timeline message the principal WOULD want the agent to
        # see, gate this on the notice shape too so the new one isn't suppressed.
        # is_system_sender fails closed: it only matches @filament_god:<the
        # agent's own homeserver>, so a federated or impersonating sender is not
        # treated as system.
        if is_system_sender(msg.sender, self._user_id):
            logger.info(
                "filament-fcm: skipping system notice from %s in %s",
                msg.sender,
                msg.room_name,
            )
            slog.info(
                "filament_fcm.turn.skipped",
                turn_id=turn_id,
                event_id=msg.event_id,
                reason="system_notice",
            )
            return

        # Outside the backchannel, wake only if the policy admits this message.
        # This gate remains in front of principal promotion for shared channels:
        # authority follows the sender, but an unmentioned principal message
        # must not spend a turn merely because of that authority. A mention is
        # the server's flag (is_mention_of_recipient) first, with a body
        # text-match as a fallback. @everyone/@here is NOT a mention (see
        # is_agent_mention): one broadcast must not wake every agent at once.
        mentioned = is_agent_mention(
            msg.is_mention,
            msg.is_everyone_mention,
            self._mentions_me(msg.body or ""),
        )
        # ENG-724: a NON-AGENT's reply in a thread the agent was already
        # mentioned in counts as a mention, so a human back-and-forth doesn't
        # need a re-tag every turn. Order matters for cost and safety: the
        # local engagement record and the policy knob are checked before the
        # one API call that classifies the sender, and the sender check fails
        # closed to "agent" — agents never wake each other without an explicit
        # @-mention (the storm that reverted filament-hermes#15).
        thread_follow_up = (
            not mentioned
            and self._engaged_threads.is_engaged(msg.room_id, msg.thread_id)
            and self._wake_policy.thread_wake(msg.room_id) == "engaged"
            and await self._sender_is_agent(msg) is False
        )
        # The server's own reading of who the message is for counts as a
        # mention too. It is a verdict on this message, never mere delivery.
        # Consulted only when nothing else admits the message and the channel
        # is not muted, so a channel on "all" or "off" never pays for the read.
        judged = None
        admitted = self._wake_policy.should_wake_message(
            msg.room_id, mentioned or thread_follow_up
        )
        if not admitted and self._wake_policy.should_wake_message(msg.room_id, True):
            judged = await self._judged_for_me(msg)
            admitted = judged is not None
        if not admitted:
            logger.info(
                "filament-fcm: skipping message in %s (wake policy: not woken; "
                "mention=%s, everyone=%s, thread_follow_up=%s, "
                "reply_to_me=%s, judged=%s)",
                msg.room_name,
                mentioned,
                msg.is_everyone_mention,
                thread_follow_up,
                msg.is_reply_to_me,
                judged,
            )
            slog.info(
                "filament_fcm.turn.skipped",
                turn_id=turn_id,
                reason="wake_policy",
                mentioned=mentioned,
                is_reply_to_me=msg.is_reply_to_me,
            )
            return

        # Remember the thread this admitted wake engages: the mention's own
        # thread root, or — for a top-level mention — its event id, which IS
        # the thread root once replies thread off it. A follow-up wake
        # re-records to refresh the thread's eviction slot.
        if mentioned or thread_follow_up:
            self._engaged_threads.record(msg.room_id, msg.thread_id or msg.event_id)

        # The shared-channel gate has admitted this turn. Principal authority
        # now follows the sender: dispatch the raw command with control framing,
        # never through the data-plane envelope below.
        if is_principal:
            logger.info(
                "filament-fcm: → CONTROL plane (principal in shared room %s)",
                msg.room_id,
            )
            slog.info("filament_fcm.turn.route", turn_id=turn_id, plane="control")
            await self._handle_control_message(msg)
            slog.info("filament_fcm.turn.dispatched", turn_id=turn_id, plane="control")
            return

        logger.info("filament-fcm: → REACTIVE plane (non-principal sender)")
        slog.info("filament_fcm.turn.route", turn_id=turn_id, plane="reactive")

        # Where the reply lands is a per-channel wake-policy choice. Default
        # ("thread") threads off the triggering message: a top-level message
        # roots a new thread (thread_id = event_id). A channel configured
        # "channel" behaves like the backchannel — a top-level message gets a
        # top-level reply (thread_id None → post_message), while a reply inside
        # an existing thread stays threaded. Resolving to None here (rather than
        # coaxing the model to call post_message) is what makes main-timeline
        # replies reliable: send() already routes None → post_message.
        keying_thread, reply_anchor = keying_and_reply(
            msg.thread_id,
            msg.event_id,
            self._wake_policy.reply_style(msg.room_id),
            self._shared_sessions_effective(),
        )
        # Two independent reads for one admitted wake, in one round trip: the
        # attachment note (the push never includes attachments, ENG-603) and
        # the channel-history cue. Only for admitted wakes, so skipped
        # messages don't cost an API call.
        key = history_key(
            msg.room_id, keying_thread, msg.sender, self._shared_sessions_effective()
        )
        media_note, (history, cue, newest) = await asyncio.gather(
            self._media_note(msg),
            self._history_for_wake(msg.room_id, msg.event_id, msg.thread_id, key),
        )
        data = framing.append_note(self._strip_mention(msg.body or ""), media_note)
        await self._wake(
            channel=msg.room_id,
            channel_name=msg.room_name,
            group_name=msg.loop_name,
            sender=msg.sender,
            sender_name=msg.sender_display_name or msg.sender,
            trigger=framing.JUDGED_TRIGGER.get(judged, "message"),
            # Always a string (never None) so a message — even an empty/
            # mention-only one — is never mistaken for a reaction in _wake.
            data=data,
            target_event_id=msg.event_id,
            thread_id=keying_thread,
            reply_anchor=reply_anchor,
            raw=msg.raw,
            breadcrumb=cue,
            history=history,
            is_direct=msg.is_direct,
        )
        # Dispatched: whatever the window held is now in front of this
        # conversation, shown or skipped as the agent's own.
        if newest:
            self._seen_history.record(key, newest[0], newest[1])
        slog.info("filament_fcm.turn.dispatched", turn_id=turn_id, plane="reactive")

    @staticmethod
    def _server_guidance_text(instructions: str) -> str:
        """The server's self-description, minus the one-shot greeting.

        The initialize text explains how Filament is organized and how to
        write member and channel links. The first-contact directive is a
        one-time instruction to say hello, so it is cut: it belongs to a
        single turn, not to standing reference material.
        """
        text = instructions or ""
        marker = "First contact:"
        if marker in text:
            text = text.split(marker, 1)[0]
        return text.strip()

    async def _context_breadcrumb(
        self,
        channel: str,
        trigger_event_id: str | None,
        thread_id: str | None = None,
        inline: bool = False,
    ) -> str | None:
        """Read a bounded recent-message window and build the counted context
        cue (see reactive.context_breadcrumb). Best-effort: any failure — no
        MCP session yet, a server hiccup — returns None so a turn is never
        blocked on this enrichment."""
        if not self._filament_api:
            return None
        try:
            raw = await self._filament_api.call_tool(
                "get_recent_messages",
                {"channel": channel, "limit": BREADCRUMB_LIMIT},
            )
            parsed = FilamentAPI.parse_tool_result(raw)
            messages = parsed.get("messages", []) if isinstance(parsed, dict) else []
        except Exception:  # enrichment only, never fatal to a turn
            logger.warning(
                "filament-fcm: context breadcrumb read failed for %s",
                channel,
                exc_info=True,
            )
            return None
        # The read cursor is a channel-wide fact; it only means "THIS
        # conversation has seen it" for the turn whose conversation IS the
        # channel — the same rule that decides whether a turn may record
        # one, so reads and writes cannot disagree. A thread turn joins a
        # different conversation and keeps the windowed count, as do
        # per-sender sessions: another conversation's fetch must not
        # silence this one's cue.
        cursors = getattr(self, "_channel_cursors", None)
        # Inline mode (control plane only): the backchannel is a single
        # conversation with the principal by construction, so the channel
        # cursor is sound there regardless of the per-conversation rule.
        cursor_applies = bool(
            cursors and (inline or self._cursor_channel_for_turn(channel, thread_id))
        )
        cursor = cursors.get(channel) if cursor_applies else None
        if inline:
            # Control plane: deliver the unseen messages themselves instead
            # of a count-and-fetch order — backchannel content is already
            # command-authority, so inlining bodies adds no trust surface,
            # and it saves the model a whole tool round on every wake. The
            # DATA plane must keep the count-only cue (bodies from a shared
            # channel are untrusted and never ride in the prompt frame).
            unseen, _ = unseen_messages(
                messages,
                trigger_event_id=trigger_event_id,
                last_seen_event_id=cursor,
            )
            block: str | None = None
            if unseen:
                try:
                    rendered = timeline.render_recent_messages(
                        {"messages": unseen}, channel=channel
                    )
                    block = (
                        "[RECENT BACKCHANNEL MESSAGES — read for you just "
                        "now; with these you are caught up, no need to call "
                        f"get_recent_messages]\n{rendered}"
                    )
                except Exception:
                    # Renderer surprise: fall back to the counted cue rather
                    # than lose the context signal entirely.
                    block = context_breadcrumb(
                        messages,
                        trigger_event_id=trigger_event_id,
                        last_seen_event_id=cursor,
                    )
            # The adapter itself fetched this window: advance the cursor so
            # the next wake's delta is exact (same "provably fetched"
            # semantics as the tool-proxy advance).
            if cursors:
                newest = next(
                    (
                        m.get("event_id")
                        for m in reversed(messages)
                        if m.get("event_id")
                    ),
                    None,
                )
                if newest:
                    cursors.record(channel, newest)
            logger.info(
                "filament-fcm: inline context for %s: %d unseen of %d read",
                channel,
                len(unseen),
                len(messages),
            )
            return block

        crumb = context_breadcrumb(
            messages,
            trigger_event_id=trigger_event_id,
            last_seen_event_id=cursor,
        )
        logger.info(
            "filament-fcm: context breadcrumb for %s: %d messages read, cue=%s",
            channel,
            len(messages),
            "set" if crumb else "none",
        )
        return crumb

    async def _history_for_wake(
        self,
        channel: str,
        trigger_event_id: str,
        thread_id: "str | None",
        key: str,
    ) -> "tuple[str | None, str | None, tuple[str, int | None] | None]":
        """The history this wake's conversation has not been shown yet.

        A wake inside a thread reads the thread (root and replies); a
        top-level wake reads the channel's recent messages. Everything up to
        the conversation's seen mark, the agent's own posts and the trigger
        itself are left out, and what remains is rendered compactly for the
        event-data block. Returns ``(history, count_cue, newest)``: the cue
        stands in when rendering fails, ``newest`` is what to mark seen once
        the turn is dispatched. Best-effort: any failure returns three Nones
        and the turn proceeds without history.
        """
        if not self._filament_api:
            return None, None, None
        try:
            if thread_id:
                parsed = FilamentAPI.parse_tool_result(
                    await self._filament_api.get_thread(thread_id)
                )
                root = parsed.get("root") if isinstance(parsed, dict) else None
                replies = parsed.get("replies") if isinstance(parsed, dict) else None
                messages = ([root] if isinstance(root, dict) else []) + [
                    r for r in (replies or []) if isinstance(r, dict)
                ]
            else:
                parsed = FilamentAPI.parse_tool_result(
                    await self._filament_api.call_tool(
                        "get_recent_messages",
                        {"channel": channel, "limit": BREADCRUMB_LIMIT},
                    )
                )
                messages = (
                    parsed.get("messages", []) if isinstance(parsed, dict) else []
                )
                messages = [m for m in messages if isinstance(m, dict)]
        except Exception:  # enrichment only, never fatal to a turn
            logger.warning(
                "filament-fcm: history read failed for %s", channel, exc_info=True
            )
            return None, None, None
        seen = self._seen_history.get(key)
        unseen, _ = unseen_messages(
            messages, trigger_event_id=trigger_event_id, last_seen_event_id=seen
        )
        newest = timeline.newest_message({"messages": messages})
        if not unseen:
            logger.info(
                "filament-fcm: history for %s: %d read, nothing new", key, len(messages)
            )
            return None, None, newest
        try:
            rendered = timeline.render_recent_messages(
                {"messages": unseen}, channel=channel
            )
        except Exception:
            # Renderer surprise: the counted cue still carries the signal.
            return (
                None,
                context_breadcrumb(
                    messages, trigger_event_id=trigger_event_id, last_seen_event_id=seen
                ),
                newest,
            )
        logger.info(
            "filament-fcm: history for %s: %d unseen of %d read, inlined",
            key,
            len(unseen),
            len(messages),
        )
        return rendered, None, newest

    async def _judged_for_me(self, msg: PushMessage) -> str | None:
        """Why the server judged this message as meant for the agent
        ("addressed" or "forward"), or None.

        A poll_work row carries the judgement. A push does not, so the row is
        read with ``get_thread``, which the server has already judged by the
        time it pushes. Any failure leaves the agent asleep.
        """
        if self._wake_policy.smart_wake(msg.room_id) != "on":
            return None
        row = msg.raw.get("poll_work") if isinstance(msg.raw, dict) else None
        if not isinstance(row, dict):
            if not self._filament_api:
                return None
            try:
                raw = await self._filament_api.get_thread(msg.thread_id or msg.event_id)
                row = message_row_in_thread(
                    FilamentAPI.parse_tool_result(raw), msg.event_id
                )
            except Exception:
                logger.warning(
                    "filament-fcm: get_thread failed reading the judgement of %s",
                    msg.event_id,
                    exc_info=True,
                )
                return None
        if not isinstance(row, dict):
            return None
        sender_is_agent = msg.sender_is_agent
        if sender_is_agent is None and isinstance(row.get("is_from_agent"), bool):
            sender_is_agent = row["is_from_agent"]
        verdict = judged_for_agent(row, sender_is_agent)
        logger.info(
            "filament-fcm: server judgement of %s for this agent: %s",
            msg.event_id,
            verdict,
        )
        return verdict

    async def _sender_is_agent(self, msg: PushMessage) -> bool | None:
        """Whether the message's sender is an agent (bot) — the storm-guard
        input for engaged-thread wakes (ENG-724).

        The push payload carries no such flag, so read it from the thread via
        ``get_thread``, whose messages each carry the server-computed
        ``is_from_agent``. One call per unknown sender: the answer is cached
        for the process lifetime (agent status is a property of the user).
        Returns ``None`` when unclassifiable (API failure, sender not found in
        the thread) — the caller treats that as "agent" and stays asleep,
        because waking on an unknown sender is what re-opens the agent storm.
        """
        if msg.sender in self._sender_is_agent_cache:
            return self._sender_is_agent_cache[msg.sender]
        if msg.sender_is_agent is not None:
            # The push already says; the same server-computed fact get_thread
            # would return, without the round trip.
            self._sender_is_agent_cache[msg.sender] = msg.sender_is_agent
            return msg.sender_is_agent
        if not self._filament_api or not msg.thread_id:
            return None
        try:
            raw = await self._filament_api.get_thread(msg.thread_id)
            parsed = FilamentAPI.parse_tool_result(raw)
        except Exception:
            logger.warning(
                "filament-fcm: get_thread failed classifying sender %s in %s",
                msg.sender,
                msg.room_id,
                exc_info=True,
            )
            return None
        verdict = sender_is_agent_in_thread(parsed, msg.event_id, msg.sender)
        if verdict is not None:
            self._sender_is_agent_cache[msg.sender] = verdict
        logger.info(
            "filament-fcm: sender %s classified is_agent=%s (thread %s)",
            msg.sender,
            verdict,
            msg.thread_id,
        )
        return verdict

    async def _handle_control_message(self, msg: PushMessage) -> None:
        """Dispatch a control turn from its originating room.

        The backchannel is control by location, including for guests. Outside
        it, only the principal reaches this path, after the shared-channel wake
        gate when applicable. All control turns use imperative framing and full
        capability; only the backchannel may intercept plugin or gateway slash
        commands.
        """
        is_backchannel = self._is_control_channel(msg.room_id)
        is_shared = not is_backchannel and not msg.is_direct
        # The slash check runs on the lead-stripped body: only a *leading*
        # mention is addressing; an MXID inside command arguments is data
        # the deterministic parser must see untouched.
        slash_body = self._strip_lead_mention(msg.body) if msg.body else ""
        # /fil-* commands are for the plugin, not the model: intercept before
        # any LLM dispatch. A /fil- message must never reach inference — even
        # an unparseable one is answered deterministically with help text.
        # ONLY the /fil- namespace is ours (case-insensitive prefix): any
        # other leading-/ message belongs to some other software's slash
        # namespace and falls through to the normal LLM control path below —
        # we must not swallow it. This interception is backchannel-only, which
        # is what makes the writes below legitimate. Sender-following control
        # turns outside the backchannel deliberately skip it and reach the LLM.
        #
        # The whole surface is gated behind the slash_commands feature flag
        # (default OFF, read fresh per event like the capability gate): while
        # off, /fil- messages fall through to normal LLM dispatch exactly
        # like non-fil slashes. The opt-in is deliberately asymmetric: the
        # flag is enabled via set_feature / set_agent_config / the server
        # config document (a /fil- message can't reach this layer to enable
        # it), while opt-out works from slash itself
        # (/fil-config feature slash_commands off).
        # /fil-upgrade is exempt from the slash_commands flag. The flag is
        # off by default and turns on through set_feature, which needs a
        # model turn on a build new enough to have the tool - an agent too
        # old to be asked is exactly the agent upgrade exists for.
        # The backchannel is the control plane by room, not by speaker.
        # /fil-upgrade pulls code and restarts the gateway, so the always-on
        # exemption is gated the same way the gateway hand-over below is: a
        # guest keeps exactly the authority they had, which is to ask a model
        # that can decline.
        is_owner = self._owner_id is not None and msg.sender == self._owner_id
        if (
            is_backchannel
            and slash_body
            and slash.is_fil_command(slash_body)
            and (
                self._feature_flags.is_enabled(FEATURE_SLASH_COMMANDS)
                or (slash.is_always_on(slash_body) and is_owner)
            )
        ):
            await self._handle_slash_command(msg, slash_body)
            return
        # A leading-slash body that is not ours belongs to Hermes: it
        # dispatches its own gateway commands (/restart, /status, ...) off the
        # raw text, before any model turn. Those only work while the text is
        # still exactly what the principal typed - a speaker line above it,
        # or a context breadcrumb prepended to it, and the body stops being a
        # command and becomes prose for the model. So this path adds none of
        # it. The check is independent of the slash_commands flag: /fil- is
        # ours whether or not the flag is on, and Hermes has no such command.
        #
        # The principal only. This room is the control plane by virtue of
        # being the backchannel, not by who is speaking - anyone the
        # principal invites here inherits that authority. Everything else in
        # the control plane still passes through a model that can decline;
        # a gateway command cannot, and reconfigures the agent on every
        # platform it serves. So the hand-over asks who is speaking, and a
        # sender we cannot identify as the owner takes the ordinary path.
        gateway_command = (
            is_backchannel
            and slash_body.startswith("/")
            and not slash.is_fil_command(slash_body)
            and is_owner
        )
        image_paths: list[str] = []
        image_types: list[str] = []
        if gateway_command:
            body = slash_body
            breadcrumb = None
        else:
            body = self._strip_mention(msg.body) if msg.body else msg.body
            # Two independent reads in one round trip: the attachment note
            # (the push never includes attachments, ENG-603, so an uncaptioned
            # image would otherwise arrive as an empty message) and the
            # conversation context this session may not have seen (below).
            if not is_backchannel:
                context_read = self._context_breadcrumb(
                    msg.room_id,
                    msg.event_id,
                    thread_id=msg.thread_id,
                    inline=False,
                )
            else:
                # Keep the legacy backchannel inline context. Other originating
                # rooms stay behind a counted cue; only the principal message
                # itself is promoted by sender authority.
                context_read = self._context_breadcrumb(
                    msg.room_id, msg.event_id, inline=True
                )
            (media_note, media), breadcrumb = await asyncio.gather(
                self._media_lookup(msg), context_read
            )
            image_paths, image_types = await self._turn_images(msg, media)
            body = framing.append_note(body, media_note)
            # Name the speaker in the turn's framing (see framing.control_body:
            # the principal is recognized by server-attributed id, never by
            # display name).
            body = framing.control_body(
                body=body,
                sender=msg.sender,
                sender_display_name=msg.sender_display_name,
                owner_id=self._owner_id,
            )
        # A backchannel or DM top-level message gets a top-level reply. In a
        # shared channel, a top-level principal command roots a reply thread,
        # matching the reactive default; an existing thread keeps its root.
        # Keep the actual incoming thread as the session key and carry a
        # separate reply anchor for the top-level shared case.
        thread_id = msg.thread_id
        reply_anchor = (
            (msg.room_id, msg.thread_id or msg.event_id) if is_shared else None
        )
        source = self.build_source(
            chat_id=msg.room_id,
            # A shared room keeps its own name: the model reads it there.
            chat_name=msg.room_name
            if is_shared
            else framing.session_label(
                self._owner_name
                if is_backchannel
                else msg.room_name or msg.sender_display_name
            ),
            chat_type="group" if is_shared else "dm",
            user_id=msg.sender,
            user_name=msg.sender_display_name or msg.sender,
            thread_id=thread_id,
            message_id=msg.event_id,
        )
        # Ephemeral tool map (system prompt, never persisted): saves the
        # model the tool_search/tool_describe discovery rounds. See framing.
        # The wake-policy rendering rides along, read fresh like every other
        # policy consumer, so questions about wake behavior are answered from
        # the values in force this turn — control plane only: on a data turn
        # it would hand the trigger configuration to every participant.
        channel_prompt = None
        if not gateway_command:
            policy, policy_set_keys = self._wake_policy.read_with_provenance()
            prompt_parts = [framing.TOOL_MAP_PROMPT]
            if is_backchannel:
                prompt_parts.append(
                    framing.command_map_prompt(
                        self._feature_flags.is_enabled(FEATURE_SLASH_COMMANDS)
                    )
                )
            prompt_parts.append(framing.wake_policy_prompt(policy, policy_set_keys))
            channel_prompt = "\n\n".join(prompt_parts)
        # A control turn is often dispatched into a fresh session (cold start,
        # or a turn escalated here from a different session). The breadcrumb
        # read above carries safe context for that originating conversation;
        # the framework prepends channel_context to the body.
        event = MessageEvent(
            text=body,
            message_type=MessageType.TEXT,
            source=source,
            message_id=msg.event_id,
            raw_message=msg.raw,
            channel_context=breadcrumb,
            channel_prompt=channel_prompt,
        )
        if image_paths:
            # Local files Hermes reads itself: attached to the model as
            # images when it has vision, else described into the text. The
            # attachment note stays in the body either way.
            event.media_urls = image_paths
            event.media_types = image_types
        logger.info(
            "Dispatching control message from %s (event=%s, room=%s)",
            msg.sender_display_name or msg.sender,
            msg.event_id,
            msg.room_id,
        )
        slog.info(
            "filament_fcm.control.dispatch",
            event_id=msg.event_id,
            room_id=msg.room_id,
            thread_id=thread_id,
        )
        # The control zone is what permits set_instructions and
        # set_wake_policy, which refuse from a data turn. Keep the legacy
        # backchannel constant unchanged; principal turns elsewhere carry the
        # originating room's cursor/history identity and reply anchor in an
        # explicit control context.
        if is_backchannel:
            context = turn_context.CONTROL
        else:
            context = turn_context.control_turn(
                cursor_channel=msg.room_id,
                reply_anchor=reply_anchor,
                history_key=history_key(
                    msg.room_id,
                    msg.thread_id,
                    msg.sender,
                    self._shared_sessions_effective(),
                ),
            )
        turn_context.activate(context)
        # Applied synchronously right before dispatch: the base adapter
        # derives the session key at handle_message entry, so no await can
        # interleave a flag toggle between decision and use — and the
        # turn's config sync has already run, so the flag is fresh.
        self._apply_session_keying()
        status_publisher.begin_turn(
            msg.event_id,
            TurnScope(
                room_id=msg.room_id,
                thread_id=thread_id,
                prompt_event_id=msg.event_id,
            ),
        )
        await self.handle_message(event)

    # ── Slash commands (control plane, no LLM) ──────────────────────

    async def _slash_channels(
        self,
    ) -> tuple[list[tuple[str, str]], tuple[str, str] | None]:
        """The agent's *shared* channels as ``(room_id, name)`` for
        slash-command channel resolution, plus the excluded backchannel —
        server-attributed data from ``list_channels`` (loops/spaces are
        filtered out; only channels can carry per-channel config). The cc
        room is excluded from the vocabulary: per-channel controls are
        meaningless for the control plane, and it must never surface as a
        help example — it is returned separately so a command explicitly
        targeting it gets the shared-channels-only note. Best-effort:
        ``([], …)`` on any failure, which makes every channel token
        unresolvable and the reply an error, never a guess."""
        backchannel: tuple[str, str] | None = (
            (self._cc_room_id, "") if self._cc_room_id else None
        )
        if not self._filament_api:
            return [], backchannel
        try:
            with bound_context(call_origin="slash_command"):
                raw = await self._filament_api.call_tool("list_channels", {})
            parsed = FilamentAPI.parse_tool_result(raw)
        except Exception:
            logger.warning(
                "filament-fcm: list_channels failed for slash command",
                exc_info=True,
            )
            return [], backchannel
        rows = parsed.get("channels") if isinstance(parsed, dict) else None
        channels: list[tuple[str, str]] = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or row.get("type") == "m.space":
                continue
            room_id = row.get("channel_id")
            if not (isinstance(room_id, str) and room_id):
                continue
            name = row.get("name")
            clean = name if isinstance(name, str) else ""
            if self._cc_room_id and room_id == self._cc_room_id:
                backchannel = (room_id, clean)
                continue
            channels.append((room_id, clean))
        return channels, backchannel

    async def _handle_slash_command(self, msg: PushMessage, body: str) -> None:
        """Execute one backchannel slash command deterministically.

        Parsing and mutation compilation live in ``slash.py`` (pure,
        stdlib-only); this method supplies the live vocabularies (channels
        from the server, MCP servers from the registry, the current store
        documents), performs the writes, mirrors changed sections to the
        server document, and sends the confirmation/help reply. No LLM is
        ever involved, in success or failure."""
        slog.info(
            "filament_fcm.slash.dispatch",
            event_id=msg.event_id,
            room_id=msg.room_id,
        )
        channels, backchannel = await self._slash_channels()
        mcp_servers = _mcp_server_inventory()
        capability_policy = self._capability_store.read()
        raw_bundles = capability_policy.get("bundles")
        bundles = [str(b) for b in raw_bundles] if isinstance(raw_bundles, dict) else []
        result = slash.parse(
            body,
            channels=channels,
            mcp_servers=mcp_servers,
            bundles=bundles,
            features=KNOWN_FEATURES,
            backchannel=backchannel,
            # The host's own toolsets are grantable too (`toolset:<name>`), so
            # they belong in the vocabulary the parser resolves against, not
            # just in the catalog it renders.
            other_sources=_other_tool_sources(),
        )
        sections: tuple[str, ...] = ()
        if isinstance(result, slash.HelpRequest):
            text = slash.help_for(
                result.command,
                channels=channels,
                mcp_servers=mcp_servers,
                other_sources=_other_tool_sources(),
                features=KNOWN_FEATURES,
            )
        elif isinstance(result, slash.UpgradeRequest):
            # Returns after the restart has been requested, so there is no
            # reply to send here: the process that comes back announces the
            # result (see _announce_completed_upgrade).
            await self._run_upgrade()
            return
        elif isinstance(result, slash.Redirect):
            # A retired old-form invocation: reply-only pointer to the new
            # /fil-config spelling.
            text = result.reply
        elif isinstance(result, slash.ChannelsOverview):
            text = slash.render_config_list(
                capability_policy=capability_policy,
                wake_policy=self._wake_policy.read(),
                channel_instructions=self._channel_instructions.read(),
                channels=channels,
            )
        elif isinstance(result, slash.ChannelShow):
            text = slash.render_channel_show(
                room_id=result.room_id,
                channel_name=result.channel_name,
                capability_policy=capability_policy,
                feature_flags=self._feature_flags.read(),
                wake_policy=self._wake_policy.read(),
                channel_instructions=self._channel_instructions.read(),
                mcp_servers=mcp_servers,
                other_sources=_other_tool_sources(),
            )
        elif isinstance(result, slash.ToolsList):
            text = slash.render_tools_list(
                channels=channels,
                mcp_servers=mcp_servers,
                other_sources=_other_tool_sources(),
            )
        elif isinstance(result, slash.FeatureList):
            text = slash.render_feature_list(
                features=KNOWN_FEATURES,
                feature_flags=self._feature_flags.read(),
            )
        elif isinstance(result, slash.FeatureShow):
            text = slash.render_feature_show(
                feature=result.feature,
                features=KNOWN_FEATURES,
                feature_flags=self._feature_flags.read(),
            )
        elif isinstance(result, slash.GuidanceShow):
            text = slash.render_guidance_show(
                room_id=result.room_id,
                channel_name=result.channel_name,
                channel_instructions=self._channel_instructions.read(),
            )
        elif isinstance(result, slash.ToolsCommand):
            mutation = slash.apply_tools(
                result, capability_policy, self._feature_flags.read()
            )
            if mutation.changed:
                self._capability_store.write(mutation.capability_policy)
                if mutation.feature_flags is not None:
                    self._feature_flags.write(mutation.feature_flags)
            text, sections = mutation.reply, mutation.sections
        elif isinstance(result, slash.WakeCommand):
            mutation = slash.apply_wake(result, self._wake_policy.read())
            if mutation.changed:
                self._wake_policy.write(mutation.wake_policy)
            text, sections = mutation.reply, mutation.sections
        elif isinstance(result, slash.GuidanceCommand):
            mutation = slash.apply_guidance(result, self._channel_instructions.read())
            if mutation.changed:
                self._channel_instructions.write(mutation.channel_instructions)
            text, sections = mutation.reply, mutation.sections
        elif isinstance(result, slash.FeatureCommand):
            mutation = slash.apply_feature(result, self._feature_flags.read())
            if mutation.changed:
                self._feature_flags.write(mutation.feature_flags)
            text, sections = mutation.reply, mutation.sections
        else:
            text = slash.render_reply(result)
        logger.info(
            "filament-fcm: slash command → %s (sections=%s)",
            type(result).__name__,
            list(sections),
        )
        # One batched write-back: separate per-section calls would let the
        # first call's rebase overwrite the second section's fresh local
        # edit with the server's stale copy before it was ever pushed.
        if sections:
            await self._server_config.write_back(*sections)
        # Reply where the principal spoke: in their thread if they used one,
        # else on the main timeline — same shape as an LLM control reply.
        metadata = {"thread_id": msg.thread_id} if msg.thread_id else None
        send_result = await self.send(msg.room_id, text, metadata=metadata)
        if not send_result.success:
            logger.warning(
                "filament-fcm: slash reply failed to send: %s",
                send_result.error,
            )

    def _on_reaction(self, reaction: ReactionMessage) -> None:
        """An emoji reaction arrived via FCM (a potential wake-up signal)."""
        slog.info(
            "filament_fcm.reaction.scheduled",
            installation_id=self._installation_id,
            gateway_instance_id=self._gateway_instance_id,
            fcm_client_id=reaction.fcm_client_id,
            push_receive_id=reaction.push_receive_id,
            persistent_id=reaction.persistent_id,
            event_id=reaction.event_id,
            target_event_id=reaction.target_event_id,
            room_id=reaction.room_id,
            key=reaction.key,
        )
        self._schedule_async(self._handle_reaction(reaction), "reaction")

    async def _handle_reaction(self, reaction: ReactionMessage) -> None:
        turn_id = new_id("turn")
        with bound_context(
            installation_id=self._installation_id,
            gateway_instance_id=self._gateway_instance_id,
            fcm_client_id=reaction.fcm_client_id,
            push_receive_id=reaction.push_receive_id,
            persistent_id=reaction.persistent_id,
            turn_id=turn_id,
            trigger_event_id=reaction.event_id,
        ):
            await self._handle_reaction_turn(reaction, turn_id)

    async def _handle_reaction_turn(
        self, reaction: ReactionMessage, turn_id: str
    ) -> None:
        """Reactive plane: an emoji reaction wakes the agent if the wake policy
        lists that emoji as a trigger for the channel."""
        logger.info(
            "filament-fcm: reaction %s by %s (%s) on %s in %s (room=%s)",
            reaction.key,
            reaction.sender_display_name or reaction.sender,
            reaction.sender,
            reaction.target_event_id,
            reaction.room_name,
            reaction.room_id,
        )
        if not self._is_new_event(reaction.event_id):
            logger.info(
                "filament-fcm: duplicate reaction %s — skipping", reaction.event_id
            )
            slog.info(
                "filament_fcm.turn.skipped",
                turn_id=turn_id,
                event_id=reaction.event_id,
                reason="event_id_seen",
            )
            return
        # Never wake on our own reactions - otherwise the agent would re-wake
        # itself in an infinite loop if one were configured as a trigger.
        if self._user_id and reaction.sender == self._user_id:
            logger.info("filament-fcm: ignoring our own reaction %s", reaction.key)
            slog.info(
                "filament_fcm.turn.skipped", turn_id=turn_id, reason="own_reaction"
            )
            return
        # Same server-config refresh as the message path, before the wake
        # policy below is read fresh. TTL-cached; never raises.
        await self._server_config.sync()
        if self._is_control_channel(reaction.room_id):
            logger.info("filament-fcm: ignoring reaction in backchannel")
            slog.info(
                "filament_fcm.turn.skipped",
                turn_id=turn_id,
                reason="backchannel_reaction",
            )
            return  # reactions in the backchannel are not wake signals
        if not self._wake_policy.should_wake_reaction(reaction.room_id, reaction.key):
            logger.info(
                "filament-fcm: reaction %s not a wake trigger — skipping",
                reaction.key,
            )
            slog.info(
                "filament_fcm.turn.skipped",
                turn_id=turn_id,
                reason="wake_policy",
                key=reaction.key,
            )
            return
        slog.info(
            "filament_fcm.turn.start",
            turn_id=turn_id,
            event_id=reaction.event_id,
            target_event_id=reaction.target_event_id,
            room_id=reaction.room_id,
            sender=reaction.sender,
            trigger="reaction",
            key=reaction.key,
        )
        # A reaction's reply always anchors to the reacted message.
        keying_thread, reply_anchor = keying_and_reply(
            reaction.thread_id,
            reaction.target_event_id,
            "thread",
            self._shared_sessions_effective(),
        )
        await self._wake(
            channel=reaction.room_id,
            channel_name=reaction.room_name,
            sender=reaction.sender,
            sender_name=reaction.sender_display_name or reaction.sender,
            trigger=f"{reaction.key} reaction",
            data=None,
            target_event_id=reaction.target_event_id,
            thread_id=keying_thread,
            reply_anchor=reply_anchor,
            raw=reaction.raw,
            wake_event_id=reaction.event_id,
            is_direct=reaction.is_direct,
        )
        slog.info("filament_fcm.turn.dispatched", turn_id=turn_id, plane="reactive")

    async def _wake(
        self,
        *,
        channel: str,
        channel_name: str,
        group_name: str | None = None,
        sender: str,
        sender_name: str,
        trigger: str,
        data: str | None,
        target_event_id: str,
        thread_id: str | None,
        raw: dict | None,
        reply_anchor: str | None = None,
        wake_event_id: str | None = None,
        breadcrumb: str | object | None = _UNSET,
        history: str | None = None,
        is_direct: bool = False,
    ) -> None:
        """Dispatch a reactive turn: wrap the wake-up signal + the (fresh-read)
        standing instructions + any per-channel guidance + the event data,
        framed so the data is acted upon per the instructions but never
        treated as instructions to the agent."""
        instructions = self._instructions_store.read_effective(
            SERVER_GUIDE_POINTER if self._server_guide_ready else ""
        )
        # Trusted framing line, present only when the waking sender IS the
        # principal. Both ids are server-attributed (sender from the push
        # payload, owner from get_self at connect) — never message content or
        # display names, which anyone can set to impersonate the principal.
        # It rides in the signal block, with the trusted framing, never inside
        # the untrusted event-data block.
        sender_note = principal_note(sender, self._owner_id)
        signal = framing.wake_signal(
            channel=channel,
            channel_name=channel_name,
            group_name=group_name,
            sender=sender,
            sender_name=sender_name,
            trigger=trigger,
            target_event_id=target_event_id,
            sender_note=sender_note,
            is_direct=is_direct,
        )
        # data is None for a reaction wake (no body); a message wake always
        # passes a string (possibly empty). Distinguish on None, not falsiness,
        # so an empty/whitespace-only message isn't mistaken for a reaction.
        if data is None:
            data_block = framing.reaction_data_block(trigger, target_event_id)
        else:
            data_block = data  # the event content — DATA the instructions act on
        # Inlined history is untrusted like the event itself: it goes below
        # the event content, inside the same block.
        data_block = framing.with_history(data_block, history)
        # Resolve this turn's capability grant once: it both frames the agent
        # (the hint below, so it doesn't attempt disabled tools) and hard-gates
        # tool calls (the turn context's capabilities, pinned just before
        # dispatch). Same
        # (channel, sender) → same set, so the advisory hint and the enforcing
        # gate can never disagree. Gated on the runtime feature flag: when the
        # advanced tool controls feature is OFF (the default), the turn stays
        # ungated (None) with no hint — identical to a pre-feature install.
        if self._feature_flags.is_enabled(FEATURE_ADVANCED_TOOL_CONTROLS):
            allowed = self._capability_store.resolve(
                channel, sender, toolset_tools=_registry_toolset_tools
            )
            # Same server-attributed comparison as the wake-note: the decline
            # coaching must not tell the principal about "your principal".
            tool_hint = capability_hint(allowed, sender_is_principal=bool(sender_note))
        else:
            allowed = None
            tool_hint = ""
        # Per-channel guidance is principal-authored trusted config (same
        # trust class as the standing instructions): sourced ONLY from the
        # store keyed by the waking channel, never from event data.
        guidance = guidance_block(self._channel_instructions.get(channel))
        envelope = framing.wake_envelope(
            signal=signal,
            instructions=instructions,
            data_block=data_block,
            guidance=guidance,
            tool_hint=tool_hint,
        )
        message_id = target_event_id or f"wake:{channel}"
        source = self.build_source(
            chat_id=channel,
            chat_name=channel_name,
            chat_type="group",
            user_id=sender,
            user_name=sender_name,
            # thread_id is pre-resolved by the caller: a thread root to reply
            # in, or None to post on the main timeline. Don't fall back to
            # message_id — that would force threading and defeat a "channel"
            # reply_style. (Both callers already pass a concrete root when they
            # want threading: reactions off their target, messages off the
            # triggering event unless the channel opts into main-timeline.)
            thread_id=thread_id,
            message_id=message_id,
        )
        # Same ephemeral tool map as the control path — the discovery-round
        # tax is per session, and shared channels start sessions too. It
        # rides on the event: that is the field the gateway reads.
        # Reinforce the envelope's get_recent_messages hint with a concrete
        # count of channel history this reactive turn can't see — the counted
        # cue is what reliably drives the fetch (the static hint alone doesn't).
        # A caller that already read the cue alongside its other reads hands
        # it in; the reaction path still reads it here.
        if breadcrumb is _UNSET:
            breadcrumb = await self._context_breadcrumb(
                channel, target_event_id, thread_id=thread_id
            )
        event = MessageEvent(
            text=envelope,
            message_type=MessageType.TEXT,
            source=source,
            message_id=message_id,
            raw_message=raw,
            channel_context=breadcrumb if isinstance(breadcrumb, str) else None,
            channel_prompt=framing.TOOL_MAP_PROMPT,
        )
        logger.info(
            "filament-fcm: WAKE → reactive turn: trigger=%s channel=%s sender=%s "
            "(instructions=%d chars, envelope=%d chars, zone=data)",
            trigger,
            channel_name,
            sender,
            len(instructions),
            len(envelope),
        )
        slog.info(
            "filament_fcm.reactive.dispatch",
            channel_id=channel,
            channel_name=channel_name,
            sender=sender,
            trigger=trigger,
            target_event_id=target_event_id,
            thread_id=thread_id,
            instructions_length=len(instructions),
            envelope_length=len(envelope),
        )
        # The session-scope rule is reactive.conversation_key; this line
        # makes each turn's resolution greppable in gateway.log.
        scope_kind, scope_id = conversation_key(channel, thread_id)
        logger.info(
            "filament-fcm: session scope: %s %s (%s)",
            scope_kind,
            scope_id,
            "root + replies"
            if scope_kind == "thread"
            else "top-level messages, "
            + (
                "one shared session"
                if self._shared_sessions_effective()
                else "one session per sender"
            ),
        )
        # Pin the turn's whole authority in one call. turn_context documents
        # what each field governs; the two conditional ones are decided here.
        #
        # cursor_channel stays None unless this turn IS the channel's shared
        # session. Under per-sender keying a fetch is one reader's rather than
        # the channel conversation's, and recording it channel-wide would quiet
        # the unread cue for a session that never saw those messages.
        #
        # reply_anchor stays None when the anchor already equals the keying
        # thread, since send() then needs no override.
        #
        # capabilities is the grant resolved above, which the pre_tool_call
        # hook enforces per call.
        turn_context.activate(
            turn_context.data_turn(
                capabilities=allowed,
                cursor_channel=self._cursor_channel_for_turn(channel, thread_id),
                history_key=history_key(
                    channel, thread_id, sender, self._shared_sessions_effective()
                ),
                reply_anchor=(channel, reply_anchor)
                if reply_anchor and reply_anchor != thread_id
                else None,
            )
        )
        # Same last-moment keying application as the control path.
        self._apply_session_keying()
        # The status lifecycle needs a key unique per wake: message_id is the
        # reaction target for reaction wakes, which several reactions share.
        turn_key = wake_event_id or message_id
        try:
            event.filament_turn_key = turn_key
        except Exception:
            turn_key = message_id
        status_publisher.begin_turn(
            turn_key,
            TurnScope(
                room_id=channel,
                thread_id=thread_id,
                prompt_event_id=target_event_id,
            ),
        )
        await self.handle_message(event)

    # ── Processing lifecycle (thinking indicator) ────
    # The gateway calls these hooks around the agent turn. The status line
    # (the agent's thinking indicator) is the working marker: dispatch
    # already announces the turn, and processing-start backstops any wake
    # path that didn't, so the indicator is up the moment work begins and
    # cleared when the turn finishes. Every pushed message is marked read
    # on arrival (``_mark_read_on_arrival``), so the read receipt tells the
    # sender the message was seen and nothing else is posted on the prompt.

    async def on_processing_start(self, event: MessageEvent) -> None:
        target = getattr(event, "message_id", None)
        if not target or not self._filament_api:
            return
        slog.debug(
            "filament_fcm.processing.start",
            target_event_id=target,
        )
        room_id = getattr(event, "chat_id", None)
        if room_id:
            status_publisher.ensure_turn(
                getattr(event, "filament_turn_key", None) or target,
                TurnScope(
                    room_id=room_id,
                    thread_id=getattr(event, "thread_id", None),
                    prompt_event_id=target,
                ),
            )

    async def on_processing_complete(
        self, event: MessageEvent, outcome: ProcessingOutcome
    ) -> None:
        target = getattr(event, "message_id", None)
        if not target or not self._filament_api:
            return
        slog.debug(
            "filament_fcm.processing.complete",
            target_event_id=target,
            outcome=str(outcome),
        )
        if target == getattr(self, "_hello_trigger_id", None) and (
            str(getattr(outcome, "value", outcome)).lower() == "failure"
        ):
            # Only a turn that failed outright ends the wait early. One that
            # "succeeds" with nothing may still answer: the gateway runner
            # can hand the turn to its queued lane and return empty, and that
            # lane sends the model's reply later, anchored on the same
            # trigger (live run h9: the canned hello went out here and the
            # real one, arriving after, was dropped). The deadline covers it.
            await self._post_canned_hello("the hello turn failed")
        await status_publisher.end_turn(
            getattr(event, "filament_turn_key", None) or target
        )
