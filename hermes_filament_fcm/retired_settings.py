"""Settings that earlier versions read and this one ignores.

Earlier versions received work through Firebase push unless
``FILAMENT_TRANSPORT=poll`` said otherwise, and read the Firebase project
from ``FILAMENT_FIREBASE_*``. The plugin now always polls (``poll_transport``),
so those settings change nothing. An install updated in place still has them
in its ``.env``; they are tolerated, never read, and named once in the
gateway log so the owner knows they can go. ``hermes filament connect`` and
``login`` drop them from ``.env`` when they rewrite it.

Stdlib-only, standalone-tested in ``tests/test_retired_settings.py``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

logger = logging.getLogger("gateway.filament_fcm")

TRANSPORT = "FILAMENT_TRANSPORT"

RETIRED_SETTINGS = (
    TRANSPORT,
    "FILAMENT_FIREBASE_PROJECT_ID",
    "FILAMENT_FIREBASE_API_KEY",
    "FILAMENT_FIREBASE_APP_ID",
    "FILAMENT_FIREBASE_SENDER_ID",
)

# Holds True once the log line has been considered: once per process.
_logged: list[bool] = []


def retired_in_use(get: Callable[[str], str | None]) -> list[str]:
    """The retired settings that are set, by name.

    ``FILAMENT_TRANSPORT=poll`` is left out: it asks for what the plugin does
    anyway, so there is nothing to tell anyone about it."""
    names = []
    for name in RETIRED_SETTINGS:
        value = (get(name) or "").strip()
        if not value:
            continue
        if name == TRANSPORT and value.lower() == "poll":
            continue
        names.append(name)
    return names


def log_retired_once(get: Callable[[str], str | None]) -> None:
    """Name the retired settings in use, once per process. Never raises."""
    if _logged:
        return
    _logged.append(True)
    try:
        names = retired_in_use(get)
    except Exception:
        return
    if names:
        logger.info(
            "filament-fcm: %s %s no longer read and %s ignored: the plugin "
            "always receives messages by polling Filament. %s can be removed "
            "from .env.",
            ", ".join(names),
            "is" if len(names) == 1 else "are",
            "is" if len(names) == 1 else "are",
            "It" if len(names) == 1 else "They",
        )
