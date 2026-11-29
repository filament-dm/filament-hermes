"""Every text-mode file and subprocess call names its encoding.

Windows Python defaults to the ANSI code page (cp1252), not UTF-8, and Hermes
runs its Python with -I, so PYTHONUTF8 can't change that. Hermes's own
config.yaml has a "⏳" in a comment: `filament connect` read it as cp1252 and
failed with UnicodeDecodeError before saving the token.
"""

import ast
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_PACKAGE = _ROOT / "hermes_filament_fcm"
_SOURCES = [*sorted(_PACKAGE.glob("*.py")), _ROOT / "__init__.py"]

_BINARY = {"rb", "wb", "ab", "r+b", "w+b"}


def _kw(call: ast.Call, name: str) -> ast.keyword | None:
    return next((k for k in call.keywords if k.arg == name), None)


def _mode(call: ast.Call) -> str:
    arg = (
        call.args[1]
        if len(call.args) > 1
        else getattr(_kw(call, "mode"), "value", None)
    )
    return arg.value if isinstance(arg, ast.Constant) else "r"


def _offenders() -> list[str]:
    found = []
    for path in _SOURCES:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = (
                func.attr
                if isinstance(func, ast.Attribute)
                else getattr(func, "id", "")
            )
            needs = False
            if name == "open" and not isinstance(func, ast.Attribute):
                needs = _mode(node) not in _BINARY
            elif name in ("read_text", "write_text"):
                needs = True
            elif name in ("run", "Popen", "popen", "check_output"):
                text = _kw(node, "text")
                needs = (
                    isinstance(getattr(text, "value", None), ast.Constant)
                    and text.value.value is True
                )
            if needs and _kw(node, "encoding") is None:
                found.append(f"{path.relative_to(_ROOT)}:{node.lineno} {name}")
    return found


def test_text_io_names_its_encoding():
    assert _offenders() == []
