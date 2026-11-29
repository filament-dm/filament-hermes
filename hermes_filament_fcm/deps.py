"""Runtime dependency check (stdlib-only, unit-testable).

This plugin is installed as a *directory plugin* (git-cloned into
``~/.hermes/plugins/``) and carries its Python dependencies in its own
``vendor/`` tree, which the root ``__init__.py`` puts on ``sys.path``. So
``hermes plugins update`` — a git pull of the plugin tree — refreshes code and
dependencies together, and there is no separate dependency step to forget.

The root ``__init__.py`` prepends that tree, so the vendored copy wins over
anything already installed. What can still go wrong is the tree being missing
outright, from a partial clone or a hand-assembled plugin directory.

Winning is deliberate: these packages are ours alone, and a stale copy left in
site-packages by an older install used to shadow them. ``vendor_shadow_warnings()``
reports the one case where winning is the wrong call — the environment holding a
*different* version, which is what it would look like if Hermes started shipping
one of them.

Every vendored dependency is a soft one (structlog, for structured logs): the
plugin runs without it, so ``optional_dep_warnings()`` nudges rather than
keeping the platform down.

Keep this stdlib-only (no ``packaging``) so it works on the same interpreters
as ``_version`` and never adds a dependency of its own.
"""

from __future__ import annotations

import re
import sys
from importlib.metadata import Distribution, DistributionFinder, PackageNotFoundError
from importlib.metadata import version as _dist_version
from pathlib import Path

# SOFT dependencies — the plugin runs without these but in a degraded mode, so a
# missing one produces a warning nudge rather than taking the platform down.
# structlog powers structured logging (see observability.py, which falls back to
# plain stdlib logging when it's absent).
OPTIONAL = {"structlog": ">=25.5.0,<26"}

# How the operator gets back to a good state. `plugins update` re-pulls the
# plugin tree, vendor/ included, which is the fix when the tree is incomplete —
# and since vendor/ is prepended, that is enough. Nothing has to be uninstalled.
#
# The plugin id is spelled out rather than imported: this module is deliberately
# stdlib-only (see the docstring) and setup_cli, which owns PLUGIN_ID, pulls in
# Hermes and PyYAML. Keep it in step with `name` in plugin.yaml — a
# no-stale-command test guards the pair.
REFRESH_HINT = (
    "run `hermes plugins update filament` (this pulls the plugin's "
    "vendored dependencies too) and restart the gateway"
)


def _version_tuple(version: str) -> tuple[int, ...] | None:
    """Parse "0.4.5" → (0, 4, 5); None when nothing numeric leads.

    Mirrors ``_version._version_tuple`` — only leading numeric dot-components
    count, so a suffix like "rc1" compares equal to its release.
    """
    parts: list[int] = []
    for piece in version.strip().split("."):
        m = re.match(r"\d+", piece)
        if not m:
            break
        parts.append(int(m.group()))
    return tuple(parts) if parts else None


def _cmp(a: tuple[int, ...], b: tuple[int, ...]) -> int:
    """Compare two version tuples, zero-padding to equal width."""
    width = max(len(a), len(b))
    a = a + (0,) * (width - len(a))
    b = b + (0,) * (width - len(b))
    return (a > b) - (a < b)


_OP_RE = re.compile(r"(>=|<=|==|>|<)\s*([0-9][0-9.]*)")


def satisfies(installed: str, spec: str) -> bool:
    """True when *installed* meets every comma-separated constraint in *spec*.

    Supports ``>=``, ``>``, ``<=``, ``<``, ``==`` (e.g. ">=0.4.5,<1"). An
    unparseable installed version fails closed (returns False) so a weird
    version string surfaces as a dep problem rather than silently passing.
    """
    iv = _version_tuple(installed)
    if iv is None:
        return False
    for op, rhs in _OP_RE.findall(spec):
        bv = _version_tuple(rhs)
        if bv is None:
            continue
        c = _cmp(iv, bv)
        if op == ">=" and not (c >= 0):
            return False
        if op == ">" and not (c > 0):
            return False
        if op == "<=" and not (c <= 0):
            return False
        if op == "<" and not (c < 0):
            return False
        if op == "==" and c != 0:
            return False
    return True


def _vendor_dir() -> Path:
    """The plugin's ``vendor/`` tree, which the root ``__init__.py`` prepends."""
    return Path(__file__).resolve().parent.parent / "vendor"


def _normalize(name: str) -> str:
    return name.replace("_", "-").strip().lower()


def vendored_distributions() -> dict[str, str]:
    """``{distribution: version}`` from ``vendor/``'s .dist-info directories.

    Read off the tree rather than listed here, so adding or dropping a vendored
    package needs no second edit.
    """
    out: dict[str, str] = {}
    vendor = _vendor_dir()
    if not vendor.is_dir():
        return out
    for entry in vendor.glob("*.dist-info"):
        stem = entry.name[: -len(".dist-info")]
        name, _, version = stem.rpartition("-")
        if name and version:
            out[_normalize(name)] = version
    return out


def vendor_shadow_warnings() -> list[str]:
    """Warn when vendor/ is shadowing a *different* build of what it carries.

    vendor/ is prepended, so ours wins. That is right while these packages are
    ours alone, and wrong the day Hermes ships one, because we would then be
    forcing our pin on the rest of the process. Path order cannot express that
    difference and would never tell us reality had changed; this does.

    Only a version mismatch is reported. Our own install.sh pip-installs these
    same distributions into the engine venv, so "present outside vendor/" is the
    normal case and warning on it would be constant noise — which is how a real
    signal gets ignored. A different version is the case worth a human look.
    """
    ours = vendored_distributions()
    if not ours:
        return []

    vendor = str(_vendor_dir())
    elsewhere = [p for p in sys.path if p and p != vendor]
    try:
        context = DistributionFinder.Context(path=elsewhere)
        found = Distribution.discover(context=context)
        outside = {}
        for dist in found:
            name = _normalize((dist.metadata or {}).get("Name") or "")
            if name and name not in outside:
                outside[name] = dist.version
    except Exception:
        return []

    warnings: list[str] = []
    for name, mine in sorted(ours.items()):
        theirs = outside.get(name)
        if theirs and theirs != mine:
            warnings.append(
                f"vendor/ ships {name} {mine} and the environment has {theirs}, "
                f"which the vendored copy is shadowing for the whole process. If "
                f"{theirs} now comes from Hermes, stop vendoring {name} and widen "
                f"its range in pyproject.toml rather than overriding it."
            )
    return warnings


def optional_dep_warnings() -> list[str]:
    """Return nudges for missing/out-of-range SOFT dependencies.

    These never take the platform down — the plugin runs in a degraded mode
    without them (e.g. plain instead of structured
    logging). Typically triggered after a code-only ``hermes plugins update``
    that pulled code needing a newly-added optional dep.
    """
    warnings: list[str] = []
    for name, spec in OPTIONAL.items():
        module = name.replace("-", "_")
        try:
            __import__(module)
        except Exception:
            warnings.append(
                f"{name} is not installed — running in a degraded mode "
                f"(observability logs will be plain text). To restore: {REFRESH_HINT}."
            )
            continue
        try:
            installed = _dist_version(name)
        except PackageNotFoundError:
            continue
        if not satisfies(installed, spec):
            warnings.append(
                f"{name} {installed} does not satisfy {spec} — some features may "
                f"be degraded. To fix: {REFRESH_HINT}."
            )
    return warnings
