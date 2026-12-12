"""Platform for binary sensor integration."""

from __future__ import annotations

import logging

from homeassistant.components.binary_sensor import ENTITY_ID_FORMAT, BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import HikvisionConfigEntry
from .const import EVENTS
from .hikvision_device import HikvisionDevice
from .isapi import EventInfo
from .isapi.const import EVENT_IO

_LOGGER = logging.getLogger(__name__)
SMART_RULE_EVENTS = {"linedetection", "fielddetection"}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HikvisionConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add binary sensors for hikvision events states."""

    device = entry.runtime_data

    entities = []

    # Video Events
    for camera in device.cameras:
        for event in camera.events_info:
            if event.id in SMART_RULE_EVENTS:
                try:
                    rule_details = await device.get_smart_event_rule_details(event)
                except Exception as ex:  # pylint: disable=broad-except
                    device.handle_exception(ex, f"Cannot fetch smart rules for {event.id} channel {camera.id}")
                    rule_details = {}

                if rule_details:
                    for rule_id, rule_direction in rule_details.items():
                        entities.append(
                            EventBinarySensor(
                                device,
                                camera.id,
                                event,
                                rule_id=rule_id,
                                rule_direction=rule_direction,
                            )
                        )
                else:
                    _LOGGER.debug("No configured rules found for %s on channel %s", event.id, camera.id)
            else:
                entities.append(EventBinarySensor(device, camera.id, event))

    # General Events
    for event in device.events_info:
        entities.append(EventBinarySensor(device, 0, event))

    async_add_entities(entities)


class EventBinarySensor(BinarySensorEntity):
    """Event detection sensor."""

    _attr_has_entity_name = True
    _attr_is_on = False
    _attr_should_poll = False

    def __init__(
        self,
        device: HikvisionDevice,
        device_id: int,
        event: EventInfo,
        rule_id: int = 0,
        rule_direction: str | None = None,
    ) -> None:
        """Initialize."""
        unique_id = event.unique_id
        if rule_id:
            unique_id = f"{unique_id}_{rule_id}"

        self.entity_id = ENTITY_ID_FORMAT.format(unique_id)
        self._attr_unique_id = self.entity_id
        self._attr_translation_key = event.id
        if event.id == EVENT_IO:
            self._attr_translation_placeholders = {"io_port_id": event.io_port_id}
        elif rule_id:
            self._attr_name = f"{EVENTS[event.id]['label']} {rule_id}"
        if event.id == "linedetection" and rule_id and rule_direction:
            self._attr_extra_state_attributes = {"cross_direction": rule_direction}
        self._attr_device_class = EVENTS[event.id]["device_class"]
        self._attr_device_info = device.hass_device_info(device_id)
        self._attr_entity_registry_enabled_default = not event.disabled
