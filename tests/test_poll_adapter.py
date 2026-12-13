"""The adapter side of the poll_work transport: each poll item reaches its
handler carrying its room and sender details; an item the agent may not
answer gets no turn; system rows are skipped; invites and vouches are
accepted; connect starts the poll loop and nothing else; and a poll loop that
dies reports a retryable fatal error instead of leaving a deaf gateway.

Loaded standalone with Hermes stubbed, like ``test_first_hello``.
"""

import asyncio
import contextlib
import importlib.util
import json
import sys
import types
from pathlib import Path

_PKG_DIR = Path(__file__).resolve().parent.parent / "hermes_filament_fcm"


class _SendResult:
    def __init__(self, success=False, error=None, raw_response=None, retryable=False):
        self.success = success
        self.error = error
        self.raw_response = raw_response
        self.retryable = retryable


class _MessageEvent:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


def _install_stubs() -> None:
    agent_pkg = types.ModuleType("agent")
    async_utils = types.ModuleType("agent.async_utils")
    async_utils.safe_schedule_threadsafe = lambda coro, loop, log_message="": None
    agent_pkg.async_utils = async_utils
    sys.modules["agent"] = agent_pkg
    sys.modules["agent.async_utils"] = async_utils

    gateway_pkg = types.ModuleType("gateway")
    config_mod = types.ModuleType("gateway.config")
    config_mod.Platform = lambda name: name
    platforms_pkg = types.ModuleType("gateway.platforms")
    base_mod = types.ModuleType("gateway.platforms.base")

    class _BaseAdapter:
        def __init__(self, config, platform):
            self.config = config
            self.platform = platform

        def build_source(self, **kwargs):
            return types.SimpleNamespace(**kwargs)

        async def handle_message(self, event):
            pass

    base_mod.BasePlatformAdapter = _BaseAdapter
    base_mod.MessageEvent = _MessageEvent
    base_mod.MessageType = types.SimpleNamespace(TEXT="text")
    base_mod.ProcessingOutcome = type("ProcessingOutcome", (), {})
    base_mod.SendResult = _SendResult

    gateway_pkg.config = config_mod
    gateway_pkg.platforms = platforms_pkg
    platforms_pkg.base = base_mod
    sys.modules["gateway"] = gateway_pkg
    sys.modules["gateway.config"] = config_mod
    sys.modules["gateway.platforms"] = platforms_pkg
    sys.modules["gateway.platforms.base"] = base_mod

    if "hermes_cli.setup" not in sys.modules:
        hermes_cli_pkg = types.ModuleType("hermes_cli")
        setup_mod = types.ModuleType("hermes_cli.setup")
        for fn in (
            "get_env_value",
            "print_header",
            "print_info",
            "print_success",
            "print_warning",
            "prompt",
            "prompt_yes_no",
            "remove_env_value",
            "save_env_value",
        ):
            setattr(setup_mod, fn, lambda *a, **k: None)
        hermes_cli_pkg.setup = setup_mod
        sys.modules["hermes_cli"] = hermes_cli_pkg
        sys.modules["hermes_cli.setup"] = setup_mod


def _load():
    _install_stubs()
    pkg = types.ModuleType("hermes_filament_fcm")
    pkg.__path__ = [str(_PKG_DIR)]
    sys.modules["hermes_filament_fcm"] = pkg
    for name in (
        "credentials",
        "poll_transport",
        "filament_api",
        "reactive",
        "adapter",
    ):
        spec = importlib.util.spec_from_file_location(
            f"hermes_filament_fcm.{name}", _PKG_DIR / f"{name}.py"
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[f"hermes_filament_fcm.{name}"] = module
        spec.loader.exec_module(module)
    return sys.modules["hermes_filament_fcm.adapter"]


adapter = _load()
framing = sys.modules["hermes_filament_fcm.framing"]
poll_transport = sys.modules["hermes_filament_fcm.poll_transport"]

_ROOM = "!room:s"


class _Api:
    def __init__(self, details=None):
        self.details = details if details is not None else _details()
        self.calls = []

    async def call_tool(self, name, args):
        self.calls.append((name, dict(args)))
        if name == "get_channel_details":
            text = json.dumps(self.details)
            return {"result": {"content": [{"type": "text", "text": text}]}}
        raise AssertionError(f"unexpected tool {name}")


def _details(**overrides):
    data = {
        "channel_id": _ROOM,
        "name": "general",
        "loop_id": "!loop:s",
        "loop_name": "Acme",
        "member_count": 2,
        "members": [
            {"mxid": "@bob:s", "display_name": "Bob"},
            {"mxid": "@agent:s", "display_name": "Hermes"},
        ],
    }
    data.update(overrides)
    return data


def _make(api=None):
    a = adapter.FilamentAdapter.__new__(adapter.FilamentAdapter)
    a._filament_api = api or _Api()
    a._room_info = {}
    a.pushed, a.reacted, a.invited, a.vouched, a.scheduled = [], [], [], [], []

    async def handle_push(msg):
        a.pushed.append(msg)

    async def handle_reaction(reaction):
        a.reacted.append(reaction)

    async def accept_invite(loop_id, label=None, inviter=None):
        a.invited.append((loop_id, label, inviter))

    async def accept_vouch(loop_id, label=None, inviter=None):
        a.vouched.append((loop_id, label, inviter))

    a._handle_push_message = handle_push
    a._handle_reaction = handle_reaction
    a._accept_invite = accept_invite
    a._accept_vouch = accept_vouch

    def schedule(coro, label="task"):
        a.scheduled.append(label)
        a.pending.append(coro)

    a.pending = []

    a._schedule_async = schedule
    return a


def _item(raw):
    return poll_transport.parse_item(raw)


def _drain(a):
    """Run what dispatch scheduled, as the gateway loop would."""
    while a.pending:
        asyncio.run(a.pending.pop(0))


def _message(**row):
    base = {
        "event_id": "$1",
        "sender": "@bob:s",
        "body": "hello @agent",
        "is_mention": True,
        "is_from_agent": False,
    }
    base.update(row)
    return base


def test_message_rows_become_push_messages():
    a = _make()
    item = _item(
        {
            "kind": "message",
            "channel_id": _ROOM,
            "thread_id": "$root",
            "messages": [
                _message(),
                _message(event_id="$2", body="", media=[{"mxc_url": "mxc://s/a"}]),
            ],
        }
    )
    asyncio.run(a._run_poll_item(item))
    first, second = a.pushed
    assert isinstance(first, poll_transport.PushMessage)
    assert (first.event_id, first.room_id, first.thread_id) == ("$1", _ROOM, "$root")
    assert first.room_name == "general"
    assert first.loop_name == "Acme"
    assert first.sender_display_name == "Bob"
    assert first.is_mention is True
    assert first.sender_is_agent is False
    assert first.is_direct is False
    assert first.has_content is True and first.has_media is False
    assert first.media == []
    # An uncaptioned attachment, with the descriptors the note is built from.
    assert second.has_content is False and second.has_media is True
    assert second.media == [{"mxc_url": "mxc://s/a"}]
    # One details call serves the whole item.
    assert [name for name, _ in a._filament_api.calls] == ["get_channel_details"]


def test_room_details_are_cached():
    a = _make()
    item = _item({"kind": "message", "channel_id": _ROOM, "messages": [_message()]})
    asyncio.run(a._run_poll_item(item))
    asyncio.run(a._run_poll_item(item))
    assert len(a._filament_api.calls) == 1


def test_a_dm_guess_routes_like_a_direct_push():
    dm = _details(name=None, loop_id=None, loop_name=None)
    a = _make(_Api(dm))
    item = _item({"kind": "message", "channel_id": _ROOM, "messages": [_message()]})
    asyncio.run(a._run_poll_item(item))
    (msg,) = a.pushed
    assert msg.is_direct is True
    assert msg.room_name == ""


def test_the_server_flag_beats_the_guess():
    a = _make()
    item = _item(
        {
            "kind": "message",
            "channel_id": _ROOM,
            "is_direct": True,
            "messages": [_message()],
        }
    )
    asyncio.run(a._run_poll_item(item))
    assert a.pushed[0].is_direct is True


def test_an_unreadable_room_still_delivers():
    class _Broken(_Api):
        async def call_tool(self, name, args):
            raise ConnectionError("down")

    a = _make(_Broken())
    item = _item({"kind": "message", "channel_id": _ROOM, "messages": [_message()]})
    asyncio.run(a._run_poll_item(item))
    (msg,) = a.pushed
    assert msg.room_name == "" and msg.sender_display_name == ""


def test_reaction_rows_become_reactions():
    a = _make()
    item = _item(
        {
            "kind": "reaction",
            "channel_id": _ROOM,
            "reactions": [
                {
                    "event_id": "$r",
                    "sender": "@bob:s",
                    "key": "👍",
                    "target_event_id": "$1",
                }
            ],
        }
    )
    asyncio.run(a._run_poll_item(item))
    (reaction,) = a.reacted
    assert isinstance(reaction, poll_transport.ReactionMessage)
    assert (reaction.key, reaction.target_event_id) == ("👍", "$1")
    assert reaction.sender_display_name == "Bob"


def test_dispatch_schedules_turns_and_accepts_invites_and_vouches():
    a = _make()
    msg = _item({"kind": "message", "channel_id": _ROOM, "messages": [_message()]})
    invite = _item(
        {"kind": "invite", "loop_id": "!l:s", "name": "Acme", "invited_by": "@al:s"}
    )
    vouch = _item({"kind": "vouch", "loop_id": "!v:s", "vouched_by": "@cy:s"})
    for item in (msg, invite, vouch):
        asyncio.run(a._dispatch_poll_item(item))
    assert a.scheduled == ["poll message", "invite accept", "vouch accept"]
    _drain(a)
    assert a.invited == [("!l:s", "Acme", "@al:s")]
    assert a.vouched == [("!v:s", "!v:s", "@cy:s")]


def test_an_item_the_agent_may_not_answer_gets_no_turn():
    a = _make()
    for kind, rows in (("message", "messages"), ("reaction", "reactions")):
        row = (
            _message()
            if kind == "message"
            else {
                "event_id": "$r",
                "sender": "@bob:s",
                "key": "👍",
                "target_event_id": "$1",
            }
        )
        item = _item(
            {"kind": kind, "channel_id": _ROOM, rows: [row], "reply_with": None}
        )
        asyncio.run(a._dispatch_poll_item(item))
    assert a.scheduled == []
    assert a.pushed == [] and a.reacted == []


def test_an_item_from_a_server_without_reply_with_still_runs():
    a = _make()
    item = _item({"kind": "message", "channel_id": _ROOM, "messages": [_message()]})
    asyncio.run(a._dispatch_poll_item(item))
    assert a.scheduled == ["poll message"]
    _drain(a)
    assert [m.event_id for m in a.pushed] == ["$1"]


def test_system_rows_are_skipped():
    a = _make()
    item = _item(
        {
            "kind": "message",
            "channel_id": _ROOM,
            "messages": [
                _message(event_id="$sys", body="", is_system=True),
                _message(event_id="$2"),
            ],
        }
    )
    asyncio.run(a._run_poll_item(item))
    assert [m.event_id for m in a.pushed] == ["$2"]


def test_connect_starts_the_poll_loop():
    a = _make()
    a._installation_id = "inst"
    a._gateway_instance_id = "gw"
    a._user_id = a._owner_id = a._cc_room_id = None
    a._filament_api._mcp_url = "http://x/mcp/agents"
    steps = []

    async def ok(*_a, **_k):
        return True

    async def nothing(*_a, **_k):
        return None

    async def vouches(*_a, **_k):
        steps.append("vouches")

    a._initialize_api = ok
    a._start_polling = lambda: steps.append("poll")
    a._accept_pending_vouches = vouches
    a._announce_completed_upgrade = nothing
    a._mark_connected = lambda: steps.append("connected")
    a._start_update_check = lambda: None
    a._seed_profile = nothing
    a._maybe_greet = nothing
    a._server_config = types.SimpleNamespace(sync=nothing, maybe_report_tools=nothing)
    adapter._seed_display_defaults = lambda: None
    assert asyncio.run(a._connect_attempt(False, "conn")) is True
    assert steps == ["poll", "vouches", "connected"]
    # The sweep just ran, so the heartbeat's first one waits its interval.
    assert a._last_pending_sweep is not None


def _loop_that(monkeypatch, fails_with):
    class _Loop:
        def __init__(self, call, dispatch, **kwargs):
            pass

        async def run(self):
            raise fails_with

    monkeypatch.setattr(poll_transport, "PollLoop", _Loop)


def _fatal_recorder(a, tmp_path):
    credentials = sys.modules["hermes_filament_fcm.credentials"]
    a._credentials = credentials.CredentialStore(str(tmp_path))
    a._user_id = "@agent:s"
    a.fatal, a.notified = [], []

    def set_fatal(code, message, *, retryable):
        a.fatal.append((code, retryable))

    async def notify():
        a.notified.append(True)

    a._set_fatal_error = set_fatal
    a._notify_fatal_error = notify


def test_a_poll_loop_that_dies_reports_a_retryable_fatal_error(tmp_path, monkeypatch):
    a = _make()
    _fatal_recorder(a, tmp_path)
    _loop_that(monkeypatch, RuntimeError("boom"))
    asyncio.run(a._run_poll_loop())
    assert a.fatal == [("poll_loop_died", True)]
    assert a.notified == [True]


def test_poll_fatal_keeps_its_own_retryability(tmp_path, monkeypatch):
    a = _make()
    _fatal_recorder(a, tmp_path)
    _loop_that(monkeypatch, poll_transport.PollFatal("no poll_work", retryable=False))
    asyncio.run(a._run_poll_loop())
    assert a.fatal == [("poll_failed", False)]


def test_a_cancelled_poll_loop_reports_nothing(tmp_path, monkeypatch):
    a = _make()
    _fatal_recorder(a, tmp_path)
    _loop_that(monkeypatch, asyncio.CancelledError())
    with contextlib.suppress(asyncio.CancelledError):
        asyncio.run(a._run_poll_loop())
    assert a.fatal == []


# ── pending invites and vouches ─────────────────────────────────────


class _SweepApi:
    """list_pending_invites / list_vouches answers, counted."""

    def __init__(self, invites, vouches):
        self.answers = {"list_pending_invites": invites, "list_vouches": vouches}
        self.calls = []

    async def _answer(self, name):
        self.calls.append(name)
        return self.answers[name]

    async def list_pending_invites(self):
        return await self._answer("list_pending_invites")

    async def list_vouches(self):
        return await self._answer("list_vouches")

    @staticmethod
    def parse_tool_result(result):
        return adapter.FilamentAPI.parse_tool_result(result)


def _tool_text(data):
    return {"result": {"content": [{"type": "text", "text": json.dumps(data)}]}}


_UNKNOWN = {"error": {"code": -32601, "message": "Unknown tool: list_vouches"}}


def _sweeper(api):
    a = _make()
    a._filament_api = api
    a._invite_tools_gone = a._vouch_tools_gone = False
    a._last_pending_sweep = None
    return a


def test_the_sweep_accepts_what_is_pending():
    api = _SweepApi(
        _tool_text({"rooms": [{"room_id": "!l:s"}]}),
        _tool_text({"vouches": [{"loop_id": "!v:s"}]}),
    )
    a = _sweeper(api)
    asyncio.run(a._maybe_sweep_pending())
    assert [loop for loop, _, _ in a.invited] == ["!l:s"]
    assert [loop for loop, _, _ in a.vouched] == ["!v:s"]


def test_the_sweep_waits_its_interval():
    api = _SweepApi(_tool_text({"rooms": []}), _tool_text({"vouches": []}))
    a = _sweeper(api)
    asyncio.run(a._maybe_sweep_pending())
    asyncio.run(a._maybe_sweep_pending())
    assert api.calls == ["list_pending_invites", "list_vouches"]


def test_a_server_without_the_tools_is_not_asked_again():
    api = _SweepApi(_UNKNOWN, _UNKNOWN)
    a = _sweeper(api)
    asyncio.run(a._accept_pending_invites())
    asyncio.run(a._accept_pending_vouches())
    asyncio.run(a._accept_pending_invites())
    asyncio.run(a._accept_pending_vouches())
    assert api.calls == ["list_pending_invites", "list_vouches"]
    assert a._invite_tools_gone and a._vouch_tools_gone


def test_an_accepted_invite_checks_the_servers_answer():
    class _InviteApi:
        def __init__(self, answer):
            self.answer = answer

        async def accept_invite(self, loop_id):
            return self.answer

    a = adapter.FilamentAdapter.__new__(adapter.FilamentAdapter)
    a._filament_api = _InviteApi({"error": {"code": -32602, "message": "nope"}})
    assert asyncio.run(a._accept_invite("!l:s")) is False
    a._filament_api = _InviteApi(_tool_text({"ok": True}))
    assert asyncio.run(a._accept_invite("!l:s")) is True


def test_server_described_items_skip_the_room_lookup():
    a = _make()
    item = _item(
        {
            "kind": "message",
            "channel_id": _ROOM,
            "is_direct": True,
            "channel_name": None,
            "loop_name": None,
            "sender_names": {"@bob:s": "Bobby"},
            "messages": [_message()],
        }
    )
    asyncio.run(a._run_poll_item(item))
    (msg,) = a.pushed
    assert msg.is_direct is True
    assert msg.sender_display_name == "Bobby"
    assert a._filament_api.calls == []


# ── a draining gateway ──────────────────────────────────────────────


def test_disconnect_rechecks_restart_intent_after_an_ordinary_stop(monkeypatch):
    runner = types.SimpleNamespace(_restart_requested=False)
    gateway_run = types.ModuleType("gateway.run")
    gateway_run._gateway_runner_ref = lambda: runner
    monkeypatch.setitem(sys.modules, "gateway.run", gateway_run)
    scheduled = []

    def leave_helper(runner):
        if runner._restart_requested:
            scheduled.append(runner)

    monkeypatch.setattr(adapter, "leave_restart_helper", leave_helper)
    stub = types.SimpleNamespace(
        _mark_disconnected=lambda: None,
        _fcm_client=None,
        _poll_task=None,
        _heartbeat_task=None,
        _update_check_task=None,
        _filament_api=None,
        _gateway_instance_id="gw",
    )
    disconnect = adapter.FCMFilamentAdapter.disconnect

    asyncio.run(disconnect(stub))
    assert scheduled == []

    runner._restart_requested = True
    asyncio.run(disconnect(stub))
    assert scheduled == [runner]


def test_admitting_follows_the_gateway_drain():
    a = _make()
    assert a._gateway_admitting() is True, "no runner: an older Hermes"
    a.gateway_runner = types.SimpleNamespace()
    assert a._gateway_admitting() is True
    a.gateway_runner = types.SimpleNamespace(
        _draining=False, session_authority=types.SimpleNamespace(retiring=False)
    )
    assert a._gateway_admitting() is True
    a.gateway_runner._draining = True
    assert a._gateway_admitting() is False
    a.gateway_runner._draining = False
    a.gateway_runner.session_authority.retiring = True
    assert a._gateway_admitting() is False


def test_the_poll_loop_starts_from_the_cursor_a_draining_gateway_left(
    tmp_path, monkeypatch
):
    credentials = sys.modules["hermes_filament_fcm.credentials"]
    a = _make()
    a._credentials = credentials.CredentialStore(str(tmp_path))
    a._user_id = "@agent:s"
    a._credentials.save_poll_cursor("c:abc", "@agent:s")
    made = {}

    class _Loop:
        def __init__(self, call, dispatch, **kwargs):
            made.update(kwargs)

        async def run(self):
            return None

    monkeypatch.setattr(poll_transport, "PollLoop", _Loop)
    asyncio.run(a._run_poll_loop())
    assert made["cursor"] == "c:abc"
    assert made["admitting"] == a._gateway_admitting
    made["keep_cursor"](None)
    assert not (tmp_path / "poll_cursor.json").exists()
    made["keep_cursor"]("c:def")
    assert a._credentials.load_poll_cursor("@agent:s") == "c:def"


def test_a_cursor_left_for_another_agent_is_dropped(tmp_path):
    credentials = sys.modules["hermes_filament_fcm.credentials"]
    store = credentials.CredentialStore(str(tmp_path))
    assert store.load_poll_cursor("@agent:s") is None
    store.save_poll_cursor("c:abc", "@old-agent:s")
    assert store.load_poll_cursor("@agent:s") is None
    assert not (tmp_path / "poll_cursor.json").exists()
    store.clear_poll_cursor()  # missing is fine


def test_the_model_never_sees_the_transport_tools():
    """A poll_work call by the model would take work the loop never sees and
    finish it on the server; __init__ needs Hermes, so read its table by AST."""
    import ast  # noqa: PLC0415

    tree = ast.parse((_PKG_DIR / "__init__.py").read_text())
    (table,) = [
        node.value
        for node in tree.body
        if isinstance(node, ast.AnnAssign)
        and getattr(node.target, "id", None) == "BLOCKED_TOOLS"
    ]
    blocked = {key.value for key in table.keys}
    assert {"poll_work", "get_wake_url", "register_push_token"} <= blocked
