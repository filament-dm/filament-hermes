"""Keep Filament switched on where Hermes reaches messaging through a relay.

When ``GATEWAY_RELAY_URL`` is stamped into the environment, Hermes's
relay-exclusive rule (``gateway.config_env._relay``) switches off every
directly connected messaging platform at each gateway start, ``filament-fcm``
included, although the relay does not carry Filament. The sign-in succeeds and
the agent is never woken. ``GATEWAY_RELAY_ALLOW_DIRECT_PLATFORMS=true`` is
Hermes's opt-out; it applies to every direct platform, so it is written only
when Filament is the one platform it would turn back on.

Stdlib-only: the Hermes reads and writes are passed in, so it is unit-tested
standalone (``tests/test_relay.py``).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

RELAY_URL = "GATEWAY_RELAY_URL"
OPT_OUT = "GATEWAY_RELAY_ALLOW_DIRECT_PLATFORMS"
PLATFORM = "filament-fcm"

# Hermes's shared truthy set (utils.env.TRUTHY_STRINGS).
_TRUTHY = frozenset({"1", "true", "yes", "on"})

WROTE = "wrote"
NOT_RELAY = "not-relay"
ALREADY = "already"
OTHERS = "others"
UNKNOWN = "unknown"
SERVED = "served"


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in _TRUTHY


def keep_filament_beside_relay(
    environ: Mapping[str, str],
    saved: Callable[[str], str | None],
    save: Callable[[str, str], None],
    other_direct_platforms: Callable[[], Sequence[str] | None],
    info: Callable[[str], None],
    warn: Callable[[str], None],
    served_by_multiplexer: bool = False,
) -> str:
    """Write the opt-out to this profile's ``.env`` when the relay would switch
    Filament off and nothing else. Returns what it did, one of the constants
    above.

    *saved* reads a value from the profile's ``.env``; *save* writes one.
    *other_direct_platforms* names the platforms besides Filament that the
    relay switched off, which the opt-out would turn back on, or returns None
    when Hermes cannot say."""
    if not (environ.get(RELAY_URL) or "").strip():
        return NOT_RELAY
    if _truthy(environ.get(OPT_OUT)) or _truthy(saved(OPT_OUT)):
        return ALREADY

    if served_by_multiplexer:
        # The opt-out is process-global: a served profile's .env never reaches
        # the gateway's environment.
        warn(
            f"This Hermes reaches messaging through a relay ({RELAY_URL}), which "
            f"switches Filament off. Set {OPT_OUT}=true in the gateway's own "
            "environment so Filament stays on."
        )
        return SERVED

    others = other_direct_platforms()
    if others is None:
        warn(
            f"This Hermes reaches messaging through a relay ({RELAY_URL}), which "
            f"switches Filament off. {OPT_OUT}=true keeps it on, but this Hermes "
            "could not say which other platforms it would turn back on, so it "
            "was not set. Set it in .env when Filament is the only directly "
            "connected platform."
        )
        return UNKNOWN
    others = sorted(p for p in others if p and p != PLATFORM)
    if others:
        warn(
            f"This Hermes reaches messaging through a relay ({RELAY_URL}), which "
            f"switches Filament off. {OPT_OUT}=true keeps it on, but would also "
            f"turn back on {', '.join(others)}, which could then deliver each "
            "message twice, so it was not set. Set it in .env if that is fine."
        )
        return OTHERS

    save(OPT_OUT, "true")
    info(
        f"This Hermes reaches messaging through a relay ({RELAY_URL}), which "
        f"switches directly connected platforms off. Set {OPT_OUT}=true so "
        "Filament stays on; the relay keeps its own platforms."
    )
    return WROTE
