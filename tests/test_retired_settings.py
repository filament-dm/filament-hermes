"""Settings earlier versions read for Firebase push are tolerated and ignored.

An install updated in place keeps its .env: FILAMENT_TRANSPORT=fcm and the
FILAMENT_FIREBASE_* project must not stop it starting, are named once in the
gateway log, and are dropped from .env when the connect flow rewrites it.
FILAMENT_TRANSPORT=poll asks for what the plugin does anyway and goes unsaid.

``retired_settings.py`` is stdlib-only and loads directly; setup_cli's
``_drop_retired_settings`` is loaded via AST, as in ``test_multiplex_connect``
(setup_cli's imports need Hermes).
"""

import ast
import importlib.util
import logging
import sys
import types
from pathlib import Path

_PKG = Path(__file__).resolve().parent.parent / "hermes_filament_fcm"


def _load_retired():
    spec = importlib.util.spec_from_file_location(
        "retired_settings_standalone", _PKG / "retired_settings.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_FIREBASE = {
    "FILAMENT_FIREBASE_PROJECT_ID": "filament-dev",
    "FILAMENT_FIREBASE_API_KEY": "key",
    "FILAMENT_FIREBASE_APP_ID": "app",
    "FILAMENT_FIREBASE_SENDER_ID": "123",
}


def test_an_fcm_install_names_every_retired_setting():
    rs = _load_retired()
    env = {"FILAMENT_TRANSPORT": "fcm", **_FIREBASE}
    assert rs.retired_in_use(env.get) == [
        "FILAMENT_TRANSPORT",
        *_FIREBASE,
    ]


def test_transport_poll_is_not_mentioned():
    rs = _load_retired()
    assert rs.retired_in_use({"FILAMENT_TRANSPORT": " Poll "}.get) == []
    assert rs.retired_in_use({"FILAMENT_TRANSPORT": ""}.get) == []
    assert rs.retired_in_use({}.get) == []


def test_the_log_names_them_once_and_never_their_values(caplog):
    rs = _load_retired()
    env = {"FILAMENT_TRANSPORT": "fcm", "FILAMENT_FIREBASE_API_KEY": "secret-ish"}
    with caplog.at_level(logging.INFO, logger="gateway.filament_fcm"):
        rs.log_retired_once(env.get)
        rs.log_retired_once(env.get)
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 1
    assert "FILAMENT_TRANSPORT" in lines[0]
    assert "FILAMENT_FIREBASE_API_KEY" in lines[0]
    assert "ignored" in lines[0]
    assert "secret-ish" not in lines[0] and "fcm," not in lines[0]


def test_nothing_is_logged_for_a_clean_or_poll_install(caplog):
    for env in ({}, {"FILAMENT_TRANSPORT": "poll"}):
        rs = _load_retired()
        with caplog.at_level(logging.INFO, logger="gateway.filament_fcm"):
            rs.log_retired_once(env.get)
    assert caplog.records == []


def test_a_failing_reader_never_raises():
    rs = _load_retired()

    def broken(_name):
        raise RuntimeError("no scope")

    rs.log_retired_once(broken)


def _drop(saved, monkeypatch):
    rs = _load_retired()
    config = types.ModuleType("hermes_cli.config")
    config.load_env = lambda: dict(saved)
    monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.config", config)
    source = (_PKG / "setup_cli.py").read_text()
    tree = ast.parse(source)
    nodes = [
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "_drop_retired_settings"
    ]
    removed, said = [], []
    ns = {
        "RETIRED_SETTINGS": rs.RETIRED_SETTINGS,
        "remove_env_value": removed.append,
        "print_info": said.append,
    }
    exec(compile(ast.Module(nodes, []), "setup_cli.py", "exec"), ns)
    ns["_drop_retired_settings"]()
    return removed, said


def test_connect_drops_retired_settings_from_env(monkeypatch):
    saved = {
        "FILAMENT_MCP_TOKEN": "fmcp_x",
        "FILAMENT_TRANSPORT": "fcm",
        "FILAMENT_FIREBASE_PROJECT_ID": "filament-dev",
        "FILAMENT_FIREBASE_APP_ID": "",
    }
    removed, said = _drop(saved, monkeypatch)
    assert removed == ["FILAMENT_TRANSPORT", "FILAMENT_FIREBASE_PROJECT_ID"]
    assert len(said) == 1 and "FILAMENT_TRANSPORT" in said[0]


def test_connect_leaves_a_clean_env_alone(monkeypatch):
    removed, said = _drop({"FILAMENT_MCP_TOKEN": "fmcp_x"}, monkeypatch)
    assert removed == [] and said == []
