"""The Shade Dashboard integration.

A frontend-only integration in the mold of hass-airzone-cloud-schedules: it owns
no entities of its own. On setup it serves the bundled Lovelace card and
registers it both as an extra-JS module (usable as a `shade-dashboard-card` on
any dashboard) and as a dedicated custom panel — the standalone "Shades"
sidebar dashboard. The card drives the existing PowerView `cover.*` entities via
core cover services; the window -> entity layout is passed to it from
``const.build_panel_config``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, Platform
from homeassistant.core import Context, HomeAssistant, ServiceCall
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    OVERRIDE_MANAGER_KEY,
    TRACKER_KEY,
    build_panel_config,
    group_entities,
    source_for_abstract,
)
from .gateway import GatewayTracker
from .overrides import OverrideManager

_LOGGER = logging.getLogger(__name__)

# Config-entry-only integration (set up from the UI, no YAML config).
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

SERVICE_MOVE_GROUP = "move_group"
MOVE_GROUP_SCHEMA = vol.Schema(
    vol.All(
        {
            # Target either explicit covers (dashboard) or a named group
            # (automations, e.g. group: west_glare) — at least one required.
            vol.Optional("entity_id"): vol.All(cv.ensure_list, [cv.entity_id]),
            vol.Optional("group"): cv.string,
            vol.Required("position"): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
            # Verification is the safe default even for stale dashboard clients
            # that predate the explicit flag. Callers may opt out when required.
            vol.Optional("verify", default=True): cv.boolean,
            # Automatic calls skip persistent per-shade manual overrides. The
            # dashboard leaves this false, so its group controls are manual.
            vol.Optional("respect_overrides", default=False): cv.boolean,
        },
        cv.has_at_least_one_key("entity_id", "group"),
    )
)


# A PowerView hub outage makes every shade unavailable for about a minute. A
# group move that arrives during one waits this long for its members to return
# instead of dropping them (2026-12-06: the 8:00 open ran inside an outage and
# moved nothing).
UNAVAILABLE_WAIT = 300.0
UNAVAILABLE_POLL = 5.0
# A shade unavailable for longer than this is offline, not in an outage: it is
# skipped without waiting or warning.
UNAVAILABLE_STALE = 3600.0
DEFERRED_KEY = f"{DOMAIN}_deferred_moves"
DEFERRED_TASKS_KEY = f"{DOMAIN}_deferred_move_tasks"


def _is_unavailable(hass: HomeAssistant, entity: str) -> bool:
    state = hass.states.get(entity)
    return state is not None and state.state == STATE_UNAVAILABLE


def _in_outage(hass: HomeAssistant, entity: str) -> bool:
    """Whether an entity is unavailable recently enough to be worth waiting for."""
    state = hass.states.get(entity)
    if state is None or state.state != STATE_UNAVAILABLE:
        return False
    try:
        return (dt_util.utcnow() - state.last_changed).total_seconds() <= UNAVAILABLE_STALE
    except TypeError:
        return True


async def _async_move_entities(
    hass: HomeAssistant,
    entities: list[str],
    position: int,
    verify: bool,
    respect_overrides: bool,
    context: Context | None,
) -> list[str]:
    """Move the commandable members now; return the ones lost to an outage.

    Gateway-tracked members go out in a single synchronized positions call
    (verified + self-healing unless ``verify`` is explicitly disabled); untracked
    members (the RYSE main bedroom) go via their own cover, which handles routing
    + the lock. The returned members were unavailable before the command or
    became unavailable while it ran, so the caller retries them when they return.
    """
    tracker = hass.data.get(TRACKER_KEY)
    deferred: list[str] = []
    commandable: list[str] = []
    for entity in entities:
        state = hass.states.get(entity)
        if state is None:
            continue
        if state.state == STATE_UNAVAILABLE:
            if _in_outage(hass, entity):
                deferred.append(entity)
            else:
                _LOGGER.debug("Group move skips %s: unavailable for over %d s", entity, UNAVAILABLE_STALE)
            continue
        source = source_for_abstract(entity)
        calibrating = bool(source and tracker is not None and tracker.is_calibrating(source) is True)
        if not calibrating:
            commandable.append(entity)
    entities = commandable
    overrides: OverrideManager | None = hass.data.get(OVERRIDE_MANAGER_KEY)
    if overrides is not None:
        if respect_overrides:
            entities = [entity for entity in entities if not overrides.is_overridden(entity)]
            overrides.mark_automation_context(context)
        else:
            for entity in entities:
                overrides.set_overridden(entity, True)
    tracked: dict[str, str] = {}  # source -> abstraction entity
    untracked: list[str] = []
    for entity in entities:
        source = source_for_abstract(entity)
        if source and tracker is not None and tracker.has_gateway_id(source):
            tracked[source] = entity
        else:
            untracked.append(entity)
    # Do not make untracked shades wait for a potentially long PowerView
    # verification/retry cycle before they receive their command.
    for entity in untracked:
        await hass.services.async_call(
            "cover",
            "set_cover_position",
            {"entity_id": entity, "position": position},
            blocking=False,
            context=context,
        )
    if tracked and tracker is not None:
        if verify:
            await tracker.async_move_group_verified(list(tracked), position / 100)
            # The verified move drops a member whose source went unavailable
            # mid-move (the hub outage reached HA after the command was sent).
            deferred += [entity for entity in tracked.values() if _in_outage(hass, entity)]
        else:
            await tracker.async_move_group(list(tracked), position / 100)
    return deferred


async def _async_retry_unavailable(
    hass: HomeAssistant,
    waiting: list[str],
    token: object,
    position: int,
    verify: bool,
    respect_overrides: bool,
    context: Context | None,
) -> None:
    """Move the members an outage kept out of a group move once they return."""
    registry: dict[str, object] = hass.data.setdefault(DEFERRED_KEY, {})
    deadline = time.monotonic() + UNAVAILABLE_WAIT
    owned = list(waiting)
    try:
        while waiting and time.monotonic() < deadline:
            await asyncio.sleep(UNAVAILABLE_POLL)
            # A newer group command for a shade replaces this one.
            waiting = [entity for entity in waiting if registry.get(entity) is token]
            back = [entity for entity in waiting if not _is_unavailable(hass, entity)]
            if not back:
                continue
            _LOGGER.info("Shades available again, moving to %d%%: %s", position, ", ".join(back))
            again = await _async_move_entities(hass, back, position, verify, respect_overrides, context)
            waiting = [entity for entity in waiting if entity not in back or entity in again]
    finally:
        waiting = [entity for entity in waiting if registry.get(entity) is token]
        for entity in owned:
            if registry.get(entity) is token:
                del registry[entity]
    if waiting:
        _LOGGER.warning(
            "Group move to %d%% skipped shades still unavailable after %d s: %s",
            position,
            UNAVAILABLE_WAIT,
            ", ".join(waiting),
        )


async def _async_move_group(hass: HomeAssistant, call: ServiceCall) -> None:
    """Move a group of shades to one position in sync (no PowerView scenes).

    Members that are unavailable because of a hub outage are not dropped: a
    background task moves them when they return, and warns if they do not.
    """
    entities = list(call.data.get("entity_id") or [])
    if "group" in call.data:
        resolved = group_entities(call.data["group"])
        if resolved is None:
            _LOGGER.warning("Unknown move_group group %r", call.data["group"])
            return
        entities += resolved
    entities = list(dict.fromkeys(entities))
    position = call.data["position"]
    verify = call.data.get("verify", True)
    respect_overrides = call.data.get("respect_overrides", False)
    registry: dict[str, object] = hass.data.setdefault(DEFERRED_KEY, {})
    token = object()
    # This command replaces any older one still waiting for the same shade,
    # from before it is sent until its own outcome is known.
    for entity in entities:
        registry[entity] = token
    deferred = await _async_move_entities(hass, entities, position, verify, respect_overrides, call.context)
    for entity in entities:
        if entity not in deferred and registry.get(entity) is token:
            del registry[entity]
    deferred = [entity for entity in deferred if registry.get(entity) is token]
    if not deferred:
        return
    _LOGGER.info(
        "Group move to %d%%: waiting up to %d s for unavailable shades: %s",
        position,
        UNAVAILABLE_WAIT,
        ", ".join(deferred),
    )
    tasks: set[asyncio.Task] = hass.data.setdefault(DEFERRED_TASKS_KEY, set())
    task = hass.async_create_background_task(
        _async_retry_unavailable(hass, deferred, token, position, verify, respect_overrides, call.context),
        name=f"{DOMAIN} deferred group move",
    )
    tasks.add(task)
    task.add_done_callback(tasks.discard)


# Unified per-shade covers that front the real devices (see cover.py). Their
# live current_position is fed by the gateway tracker's events.
PLATFORMS: list[Platform] = [Platform.COVER]

CARD_FILENAME = "shade-dashboard-card.js"
CARD_URL = f"/{DOMAIN}/{CARD_FILENAME}"
CARD_REGISTERED_KEY = f"{DOMAIN}_card_registered"
PANEL_URL_PATH = "shades"
WEBCOMPONENT_NAME = "shade-dashboard-card"


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Shade Dashboard from a config entry."""
    if CARD_REGISTERED_KEY not in hass.data:
        try:
            card_path = os.path.join(os.path.dirname(__file__), CARD_FILENAME)
            if os.path.isfile(card_path):
                from homeassistant.components.frontend import add_extra_js_url
                from homeassistant.components.http import StaticPathConfig
                from homeassistant.components.panel_custom import async_register_panel

                mtime = str(os.path.getmtime(card_path))
                card_url_with_version = f"{CARD_URL}?v={mtime}"

                await hass.http.async_register_static_paths([StaticPathConfig(CARD_URL, card_path, False)])
                add_extra_js_url(hass, card_url_with_version)

                await async_register_panel(
                    hass,
                    frontend_url_path=PANEL_URL_PATH,
                    webcomponent_name=WEBCOMPONENT_NAME,
                    sidebar_title="Shades",
                    sidebar_icon="mdi:blinds-horizontal",
                    module_url=card_url_with_version,
                    config={"config_entry": entry.entry_id, "layout": build_panel_config()},
                    require_admin=False,
                )

                _LOGGER.debug("Registered shade dashboard card + panel at %s", card_url_with_version)
            else:
                _LOGGER.warning("Shade dashboard card JS not found at %s", card_path)
            hass.data[CARD_REGISTERED_KEY] = True
        except Exception:  # noqa: BLE001 - registration must never break setup
            _LOGGER.exception("Failed to register shade dashboard card")

    # Live position tracking: poll the PowerView gateway and fire live-position
    # events the card follows during motion. Process-global (one poller).
    if TRACKER_KEY not in hass.data:
        overrides = OverrideManager(hass)
        await overrides.async_load()
        hass.data[OVERRIDE_MANAGER_KEY] = overrides
        tracker = GatewayTracker(hass)
        hass.data[TRACKER_KEY] = tracker
        await tracker.start()

    if not hass.services.has_service(DOMAIN, SERVICE_MOVE_GROUP):

        async def _handle_move_group(call: ServiceCall) -> None:
            # Must be a real coroutine FUNCTION so HA awaits it (a lambda that
            # merely returns the coroutine is never awaited -> silent no-op).
            await _async_move_group(hass, call)

        hass.services.async_register(DOMAIN, SERVICE_MOVE_GROUP, _handle_move_group, schema=MOVE_GROUP_SCHEMA)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry.

    The card/panel registration is process-global and cheap to leave in place;
    unload tears down the sensor platform and stops the poller.
    """
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    for task in list(hass.data.get(DEFERRED_TASKS_KEY, ())):
        task.cancel()
    tracker = hass.data.pop(TRACKER_KEY, None)
    if tracker is not None:
        await tracker.stop()
    overrides: OverrideManager | None = hass.data.get(OVERRIDE_MANAGER_KEY)
    if overrides is not None:
        await overrides.async_flush()
    return unloaded
