"""relay: on a relay-exclusive Hermes, the sign-in keeps Filament switched on
when Filament is the only platform the opt-out would turn back on.

Loaded standalone (stdlib-only module, no Hermes)."""

import ast
import dataclasses
import enum
import importlib.util
import sys
import types
from pathlib import Path

_PATH = Path(__file__).resolve().parent.parent / "hermes_filament_fcm" / "relay.py"
_spec = importlib.util.spec_from_file_location("relay_standalone", _PATH)
relay = importlib.util.module_from_spec(_spec)
sys.modules["relay_standalone"] = relay
_spec.loader.exec_module(relay)

RELAY_ENV = {"GATEWAY_RELAY_URL": "wss://relay.example/connect"}


def _run(environ, *, saved=None, others=(), served=False):
    env_file = dict(saved or {})
    infos, warnings, asked = [], [], []

    def other_direct_platforms():
        asked.append(True)
        return others

    result = relay.keep_filament_beside_relay(
        environ,
        env_file.get,
        env_file.__setitem__,
        other_direct_platforms,
        infos.append,
        warnings.append,
        served_by_multiplexer=served,
    )
    return result, env_file, infos, warnings, asked


def test_no_relay_leaves_everything_alone():
    result, env_file, infos, warnings, asked = _run({})
    assert result == relay.NOT_RELAY
    assert env_file == {}
    assert infos == warnings == asked == []


def test_blank_relay_url_is_no_relay():
    result, env_file, *_ = _run({"GATEWAY_RELAY_URL": "  "})
    assert result == relay.NOT_RELAY
    assert env_file == {}


def test_relay_with_only_filament_switched_off_writes_the_opt_out():
    result, env_file, infos, warnings, _ = _run(RELAY_ENV, others=["filament-fcm"])
    assert result == relay.WROTE
    assert env_file == {"GATEWAY_RELAY_ALLOW_DIRECT_PLATFORMS": "true"}
    assert len(infos) == 1 and "GATEWAY_RELAY_ALLOW_DIRECT_PLATFORMS=true" in infos[0]
    assert warnings == []


def test_relay_with_nothing_switched_off_yet_writes_the_opt_out():
    # A first sign-in: Filament is not enabled until its token is saved.
    result, env_file, *_ = _run(RELAY_ENV, others=[])
    assert result == relay.WROTE
    assert env_file["GATEWAY_RELAY_ALLOW_DIRECT_PLATFORMS"] == "true"


def test_opt_out_already_in_the_environment():
    environ = {**RELAY_ENV, "GATEWAY_RELAY_ALLOW_DIRECT_PLATFORMS": "TRUE"}
    result, env_file, infos, warnings, asked = _run(environ)
    assert result == relay.ALREADY
    assert env_file == {}
    assert infos == warnings == asked == []


def test_opt_out_already_in_the_profile_env_file():
    saved = {"GATEWAY_RELAY_ALLOW_DIRECT_PLATFORMS": "1"}
    result, env_file, *_ = _run(RELAY_ENV, saved=saved)
    assert result == relay.ALREADY
    assert env_file == saved


def test_a_false_opt_out_is_not_already_set():
    saved = {"GATEWAY_RELAY_ALLOW_DIRECT_PLATFORMS": "false"}
    result, env_file, *_ = _run(RELAY_ENV, saved=saved)
    assert result == relay.WROTE
    assert env_file["GATEWAY_RELAY_ALLOW_DIRECT_PLATFORMS"] == "true"


def test_other_relay_platforms_block_the_opt_out_and_are_named():
    result, env_file, infos, warnings, _ = _run(
        RELAY_ENV, others=["filament-fcm", "telegram", "discord"]
    )
    assert result == relay.OTHERS
    assert env_file == {}
    assert infos == []
    assert "discord, telegram" in warnings[0]
    assert "filament-fcm" not in warnings[0]


def test_unknown_platforms_block_the_opt_out():
    result, env_file, infos, warnings, _ = _run(RELAY_ENV, others=None)
    assert result == relay.UNKNOWN
    assert env_file == {}
    assert infos == [] and len(warnings) == 1


def test_served_profile_is_told_to_set_it_in_the_gateway_environment():
    result, env_file, _infos, warnings, asked = _run(RELAY_ENV, served=True)
    assert result == relay.SERVED
    assert env_file == {}
    assert asked == []
    assert "gateway's own environment" in warnings[0]


# ── setup_cli's read of the gateway config ──────────────────────────

_SETUP_CLI = _PATH.parent / "setup_cli.py"


def _relay_disabled_platforms():
    tree = ast.parse(_SETUP_CLI.read_text())
    node = next(
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "_relay_disabled_platforms"
    )
    ns: dict = {}
    exec(compile(ast.Module([node], []), str(_SETUP_CLI), "exec"), ns)
    return ns["_relay_disabled_platforms"]


def _fake_gateway(monkeypatch, *, with_field=True, platforms=None, fails=False):
    class Platform(enum.Enum):
        FILAMENT = "filament-fcm"
        TELEGRAM = "telegram"

    if with_field:

        @dataclasses.dataclass
        class PlatformConfig:
            disabled_by_relay: bool = False
    else:

        @dataclasses.dataclass
        class PlatformConfig:
            enabled: bool = True

    def load_gateway_config():
        if fails:
            raise RuntimeError("bad config.yaml")

        def made(off):
            if with_field:
                return PlatformConfig(disabled_by_relay=off)
            return PlatformConfig()

        items = (platforms or {}).items()
        return types.SimpleNamespace(
            platforms={Platform(name): made(off) for name, off in items}
        )

    gateway = types.ModuleType("gateway")
    config = types.ModuleType("gateway.config")
    config.PlatformConfig = PlatformConfig
    config.load_gateway_config = load_gateway_config
    gateway.config = config
    monkeypatch.setitem(sys.modules, "gateway", gateway)
    monkeypatch.setitem(sys.modules, "gateway.config", config)


def test_without_hermes_the_platforms_are_unknown(monkeypatch):
    monkeypatch.setitem(sys.modules, "gateway", None)
    assert _relay_disabled_platforms()() is None


def test_reads_the_platforms_the_relay_switched_off(monkeypatch):
    _fake_gateway(monkeypatch, platforms={"filament-fcm": True, "telegram": False})
    assert _relay_disabled_platforms()() == ["filament-fcm"]


def test_an_older_hermes_without_the_flag_is_unknown(monkeypatch):
    _fake_gateway(monkeypatch, with_field=False, platforms={"telegram": True})
    assert _relay_disabled_platforms()() is None


def test_a_config_that_fails_to_load_is_unknown(monkeypatch):
    _fake_gateway(monkeypatch, fails=True)
    assert _relay_disabled_platforms()() is None
