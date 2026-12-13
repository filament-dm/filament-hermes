"""The plugin's per-profile state directory.

Holds what the plugin keeps between gateway runs: which Filament agent this
profile connected as (``connection.json``, read by the Filament desktop app),
the poll cursor a draining gateway leaves for the next one, the update and
upgrade markers, the look-around record and the installation id.

The directory is $HERMES_HOME/filament-fcm (or the one FILAMENT_FCM_CREDENTIALS_DIR
names; both names predate the poll transport and are kept so installs find
their state). Keying the default off HERMES_HOME rather than $HOME matters for
Hermes profiles: each profile is its own HERMES_HOME, and each profile
connected to Filament is a distinct agent with its own state. Earlier versions
used ~/.hermes/filament-fcm unconditionally; default_state_dir() migrates that
directory forward for the root profile so an upgraded agent keeps its
standing instructions and other state. Files earlier versions wrote there and
nothing reads any more are left alone.

Note: The MCP token is NOT persisted here — it is provided by the user
via the FILAMENT_MCP_TOKEN environment variable and can be rotated
independently. See README.md for how to generate one.
"""

import json
import logging
import os
from pathlib import Path
from secrets import token_hex
from typing import Any

try:
    from .profile_env import setting
except ImportError:  # loaded standalone by the tests
    setting = os.environ.get

logger = logging.getLogger("gateway.filament_fcm")

# Read by the Filament desktop app; see save_connection.
CONNECTION_FILE = "connection.json"

_STATE_DIR_NAME = "filament-fcm"


def default_state_dir() -> Path:
    """Resolve (and, once, migrate) the plugin's state directory.

    ``FILAMENT_FCM_CREDENTIALS_DIR`` wins when set. Otherwise the directory is
    ``$HERMES_HOME/filament-fcm`` — per Hermes profile, since every profile is
    its own HERMES_HOME — falling back to ``~/.hermes/filament-fcm`` when
    HERMES_HOME is unset (hermes's own default home, so the path is unchanged
    for plain installs).

    Migration: earlier versions always used ``~/.hermes/filament-fcm``. When
    the resolved directory doesn't exist yet but that legacy one does, it is
    renamed into place so the agent keeps its state across the upgrade —
    but only for the *root* profile. A named profile (a HERMES_HOME under
    ``profiles/``) is a different agent: it must start fresh, never adopt
    the root profile's state. If the rename fails (permissions, cross-
    device), stay on the legacy path rather than orphan working state.

    ``reactive._default_dir`` mirrors the resolution rules, including the
    prefer-legacy-when-unmigrated fallback (but not the migration itself,
    which this module owns and runs first at gateway start via the adapter's
    CredentialStore) — keep them in sync.
    """
    override = setting("FILAMENT_FCM_CREDENTIALS_DIR")
    if override:
        return Path(override)
    home = setting("HERMES_HOME")
    hermes_home = Path(home) if home else Path.home() / ".hermes"
    state_dir = hermes_home / _STATE_DIR_NAME
    legacy = Path.home() / ".hermes" / _STATE_DIR_NAME
    if state_dir == legacy or state_dir.exists() or not legacy.exists():
        return state_dir
    if hermes_home.parent.name == "profiles":
        return state_dir
    marker = legacy.with_name(_STATE_DIR_NAME + ".moved")
    try:
        state_dir.parent.mkdir(parents=True, exist_ok=True)
        os.replace(legacy, state_dir)
        # A one-way door: warn (not info), and leave a breadcrumb next to
        # where the directory was for anyone later debugging the old agent.
        logger.warning("Migrated filament-fcm state from %s to %s", legacy, state_dir)
        try:
            marker.write_text(
                f"filament-fcm state moved to: {state_dir}\n", encoding="utf-8"
            )
        except OSError:
            logger.debug("Could not write migration marker %s", marker, exc_info=True)
    except OSError:
        logger.warning(
            "Could not migrate filament-fcm state from %s to %s; "
            "continuing on the legacy path",
            legacy,
            state_dir,
            exc_info=True,
        )
        return legacy
    return state_dir


class CredentialStore:
    """Reads and writes the files in the plugin's state directory."""

    def __init__(self, base_dir: str | None = None) -> None:
        self._dir = Path(base_dir) if base_dir else default_state_dir()

    def _ensure_dir(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)

    def _read_json(self, filename: str) -> dict[str, Any] | None:
        path = self._dir / filename
        if not path.exists():
            return None
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            logger.warning("Failed to read %s", path, exc_info=True)
            return None

    def _write_json(self, filename: str, data: dict[str, Any]) -> None:
        self._ensure_dir()
        path = self._dir / filename
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            logger.debug("Wrote %s", path)
        except Exception:
            logger.warning("Failed to write %s", path, exc_info=True)

    def save_connection(
        self,
        agent_user_id: str | None,
        mcp_url: str,
        token_hash: str,
        refused: bool = False,
    ) -> None:
        """Record which Filament agent this profile is, or that Filament refused
        its token, for the Filament desktop app's list of Hermes profiles.
        *token_hash* tells that app whether the token in .env now is the one
        this record is about."""
        self._write_json(
            CONNECTION_FILE,
            {
                "agent_id": agent_user_id,
                "mcp_url": mcp_url,
                "token_sha256": token_hash,
                "refused": refused,
            },
        )

    def load_update_notice(self) -> dict[str, Any] | None:
        """Load the update-reminder state (last version the principal was
        told about) — see update_check.py."""
        return self._read_json("update_notice.json")

    def save_update_notice(self, data: dict[str, Any]) -> None:
        """Persist the update-reminder state."""
        self._write_json("update_notice.json", data)

    def load_pending_upgrade(self) -> dict[str, Any] | None:
        """Load the in-flight upgrade marker — see self_update.py."""
        return self._read_json("pending_upgrade.json")

    def save_pending_upgrade(self, data: dict[str, Any]) -> None:
        """Persist the in-flight upgrade marker.

        Written before the gateway restarts and read by the process that
        comes back, which is the only way the "upgrade complete" message can
        be sent by a process that knows the upgrade happened.
        """
        self._write_json("pending_upgrade.json", data)

    def clear_pending_upgrade(self) -> None:
        """Drop the marker once the upgrade result has been announced.

        Missing file is success: the marker must never outlive the one
        restart it describes, or the agent re-announces on every start.
        """
        path = self._dir / "pending_upgrade.json"
        try:
            path.unlink(missing_ok=True)
        except Exception:
            logger.warning("Failed to remove %s", path, exc_info=True)

    def load_poll_cursor(self, agent_user_id: str | None) -> str | None:
        """The poll_work cursor a draining gateway left for this agent.

        A cursor saved for another agent (the plugin was signed in again as a
        new one) is not this agent's position and is dropped."""
        data = self._read_json("poll_cursor.json")
        if not isinstance(data, dict):
            return None
        cursor = data.get("cursor")
        saved_for = data.get("agent_user_id")
        if not isinstance(cursor, str) or not cursor:
            return None
        if saved_for and agent_user_id and saved_for != agent_user_id:
            self.clear_poll_cursor()
            return None
        return cursor

    def save_poll_cursor(self, cursor: str, agent_user_id: str | None) -> None:
        """Persist the cursor from before work a draining gateway could not
        run — see poll_transport.PollLoop. The next gateway polls from it."""
        self._write_json(
            "poll_cursor.json", {"cursor": cursor, "agent_user_id": agent_user_id}
        )

    def clear_poll_cursor(self) -> None:
        """Drop the saved cursor once a poll has used it. Missing file is
        success: an old cursor would hand back work long since run."""
        path = self._dir / "poll_cursor.json"
        try:
            path.unlink(missing_ok=True)
        except Exception:
            logger.warning("Failed to remove %s", path, exc_info=True)

    def claim_look_around(self, agent_user_id: str | None) -> bool:
        """Claim this agent's one look-around - see adapter._look_around.

        True for an agent's first claim only, and only once the marker is on
        disk: a marker that cannot be read or written means no look-around,
        never a second one. Kept per agent because the plugin can be signed
        in again as a new one. Never raises."""
        if not agent_user_id:
            return False
        path = self._dir / "look_around.json"
        try:
            agents: list[str] = []
            if path.exists():
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
                agents = [a for a in data["agents"] if isinstance(a, str)]
            if agent_user_id in agents:
                return False
            self._ensure_dir()
            tmp = path.with_name(path.name + ".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"agents": [*agents, agent_user_id]}, f, indent=2)
            os.replace(tmp, path)
            return True
        except Exception:
            logger.warning("Failed to claim %s", path, exc_info=True)
            return False

    def load_or_create_installation_id(self) -> str:
        """Return a stable, report-safe id for this Hermes plugin install."""
        data = self._read_json("installation.json")
        if isinstance(data, dict):
            installation_id = data.get("installation_id")
            if isinstance(installation_id, str) and installation_id:
                return installation_id
        installation_id = f"inst_{token_hex(5)}"
        self._write_json("installation.json", {"installation_id": installation_id})
        return installation_id
