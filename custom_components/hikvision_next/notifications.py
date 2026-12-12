"""Events listener."""

from __future__ import annotations

from http import HTTPStatus
import ipaddress
import logging
import socket
from typing import Any
from urllib.parse import urlparse

from aiohttp import web
from requests_toolbelt.multipart import MultipartDecoder

from homeassistant.components.http import HomeAssistantView
from homeassistant.const import CONTENT_TYPE_TEXT_PLAIN, STATE_ON, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.entity_registry import async_get
from homeassistant.util import slugify

from .const import ALARM_SERVER_PATH, DOMAIN, HIKVISION_EVENT, SMART_RULE_EVENTS
from .hikvision_device import HikvisionDevice
from .isapi import AlertInfo, IPCamera, ISAPIClient
from .isapi.const import EVENT_IO

_LOGGER = logging.getLogger(__name__)

CONTENT_TYPE = "Content-Type"
CONTENT_TYPE_XML = (
    "application/xml",
    'application/xml; charset="UTF-8"',
    "text/xml",
)
CONTENT_TYPE_TEXT_HTML = "text/html"
CONTENT_TYPE_IMAGE = "image/jpeg"
EVENT_AUTO_CLEAR_SECONDS = 10

SMART_REGION_EVENTS = {
    "linedetection",
    "fielddetection",
    "regionentrance",
    "regionexiting",
}

DYNAMIC_ALERT_ATTRIBUTE_KEYS = {
    "event_state",
    "detection_target",
    "region_id",
    "region_ids",
    "line_id",
    "line_ids",
    "field_id",
    "field_ids",
    "rule_id",
    "rule_ids",
    "target_id",
    "target_ids",
    "recognition",
    "recognitions",
}


class EventNotificationsView(HomeAssistantView):
    """Event notifications listener."""

    def __init__(self, hass: HomeAssistant):
        """Initialize."""
        self.requires_auth = False
        self.url = ALARM_SERVER_PATH
        self.name = DOMAIN
        self.device: HikvisionDevice
        self.hass = hass
        self._pending_auto_clear: dict[str, Any] = {}

    async def post(self, request: web.Request):
        """Accept the POST request from NVR or IP Camera."""

        try:
            _LOGGER.debug("--- Incoming event notification ---")
            _LOGGER.debug("Source: %s", request.remote)
            xml = await self.parse_event_request(request)
            _LOGGER.debug("alert info: %s", xml)
            alert = ISAPIClient.parse_event_notification(xml)
            self.device = self.get_isapi_device(request.remote, alert)
            self.update_alert_channel(alert)
            self.trigger_sensor(alert)
        except Exception as ex:  # pylint: disable=broad-except
            _LOGGER.warning("Cannot process incoming event %s", ex)

        response = web.Response(status=HTTPStatus.OK, content_type=CONTENT_TYPE_TEXT_PLAIN)
        return response

    def get_isapi_device(self, device_ip, alert: AlertInfo) -> HikvisionDevice:
        """Get integration instance for device sending alert."""
        integration_entries = self.hass.config_entries.async_entries(DOMAIN)
        instance_identifiers = []
        entry = None
        if len(integration_entries) == 1:
            entry = integration_entries[0]
        else:
            # Search device by mac_address
            for item in integration_entries:
                if item.disabled_by:
                    continue

                item_mac_address = item.runtime_data.device_info.mac_address
                instance_identifiers.append(item_mac_address)

                if item_mac_address == alert.mac:
                    entry = item
                    break

            # Search device by ip_address
            if not entry:
                for item in integration_entries:
                    if item.disabled_by:
                        continue

                    url = item.runtime_data.host
                    instance_identifiers.append(url)

                    if self.get_ip(urlparse(url).hostname) == device_ip:
                        entry = item
                        break

        if not entry:
            raise ValueError(f"Cannot find ISAPI instance for device {device_ip} in {instance_identifiers}")

        return entry.runtime_data

    def get_ip(self, ip_string: str) -> str:
        """Return an IP if either hostname or IP is provided."""

        try:
            ipaddress.ip_address(ip_string)
            return ip_string
        except ValueError:
            resolved_hostname = socket.gethostbyname(ip_string)
            _LOGGER.debug("Resolve host %s resolves to IP %s", ip_string, resolved_hostname)

            return resolved_hostname

    async def parse_event_request(self, request: web.Request) -> str:
        """Extract XML content from multipart request or from simple request."""

        data = await request.read()

        content_type_header = request.headers.get(CONTENT_TYPE).strip()

        _LOGGER.debug("request headers: %s", request.headers)
        xml = None
        if content_type_header in CONTENT_TYPE_XML:
            xml = data.decode("utf-8")
        else:
            # "multipart/form-data; boundary=boundary"
            decoder = MultipartDecoder(data, content_type_header)
            for part in decoder.parts:
                headers = {}
                for key, value in part.headers.items():
                    assert isinstance(key, bytes)
                    headers[key.decode("ascii")] = value.decode("ascii")
                _LOGGER.debug("part headers: %s", headers)
                if headers.get(CONTENT_TYPE) in CONTENT_TYPE_XML:
                    xml = part.text
                if headers.get(CONTENT_TYPE) == CONTENT_TYPE_IMAGE:
                    _LOGGER.debug("image found")
                    # Use camera.snapshot service instead
                    # from datetime import datetime
                    # import aiofiles
                    # now = datetime.now()
                    # filename = f"/media/{DOMAIN}/snapshots/{now.strftime('%Y-%m-%d_%H-%M-%S_%f')}.jpg"
                    # async with aiofiles.open(filename, "wb") as image_file:
                    #     await image_file.write(part.content)
                    #     await image_file.flush()

        if not xml:
            raise ValueError(f"Unexpected event Content-Type {content_type_header}")
        return xml

    def update_alert_channel(self, alert: AlertInfo) -> AlertInfo:
        """Fix channel id for NVR/DVR alert."""

        if alert.channel_id > 32:
            # On hybrid NVRs IP cameras get ids right after the analog inputs,
            # so IP channel D<n> is reported as 32 + n and has id analog_inputs + n.
            # camera.input_port is the port on the camera side (1 for most IP cameras),
            # so it cannot be used to match the NVR digital channel number.
            expected_id = self.device.capabilities.analog_cameras_inputs + (alert.channel_id - 32)
            if any(isinstance(camera, IPCamera) and camera.id == expected_id for camera in self.device.cameras):
                alert.channel_id = expected_id
                return alert

            # channel id above 32 is an IP camera
            # On DVRs that support analog cameras 33 may not be
            # camera 1 but camera 5 for example
            try:
                alert.channel_id = [
                    camera.id
                    for camera in self.device.cameras
                    if isinstance(camera, IPCamera) and camera.input_port == alert.channel_id - 32
                ][0]
            except IndexError:
                alert.channel_id = alert.channel_id - 32

    def trigger_sensor(self, alert: AlertInfo) -> None:
        """Determine entity and set binary sensor state."""

        _LOGGER.debug("Alert: %s", alert)

        serial_no = self.device.device_info.serial_no.lower()

        device_id_param = f"_{alert.channel_id}" if alert.channel_id != 0 and alert.event_id != EVENT_IO else ""
        io_port_id_param = f"_{alert.io_port_id}" if alert.io_port_id != 0 else ""
        rule_id = self.get_alert_rule_id(alert)
        unique_id = f"binary_sensor.{slugify(serial_no)}{device_id_param}{io_port_id_param}_{alert.event_id}"
        # The per-camera sensor always fires; a smart event also fires its line/region sensor
        unique_ids = [unique_id]
        if rule_id and alert.event_id in SMART_RULE_EVENTS:
            unique_ids.append(f"{unique_id}_{rule_id}")

        _LOGGER.debug("UNIQUE_IDS: %s", unique_ids)

        entity_registry = async_get(self.hass)
        new_state = STATE_ON if alert.event_state == "active" else "off"
        alert_attributes = self.get_alert_attributes(alert)
        updated = False

        for uid in unique_ids:
            entity_id = entity_registry.async_get_entity_id(Platform.BINARY_SENSOR, DOMAIN, uid)
            if not entity_id or not (entity := self.hass.states.get(entity_id)):
                continue

            attributes = dict(entity.attributes)
            for key in DYNAMIC_ALERT_ATTRIBUTE_KEYS:
                attributes.pop(key, None)
            attributes.update(alert_attributes)

            self.hass.states.async_set(entity_id, new_state, attributes)
            if alert.event_state == "active":
                self.schedule_auto_clear(entity_id, attributes)
            else:
                self.cancel_auto_clear(entity_id)
            updated = True

        if not updated:
            _LOGGER.debug("Entity not found for alert event_id=%s rule_id=%s", alert.event_id, rule_id)
            return

        # Only fire event when motion starts (active), not when it ends
        if alert.event_state == "active":
            self.fire_hass_event(alert)

    def get_alert_rule_id(self, alert: AlertInfo) -> int:
        """Resolve rule id for smart events from best available payload field."""
        if alert.rule_id:
            return alert.rule_id
        if alert.rule_ids:
            return alert.rule_ids[0]
        if alert.region_id:
            return alert.region_id
        if alert.region_ids:
            return alert.region_ids[0]
        return 0

    def cancel_auto_clear(self, entity_id: str) -> None:
        """Cancel pending auto clear timer for an entity."""
        if cancel := self._pending_auto_clear.pop(entity_id, None):
            cancel()

    def schedule_auto_clear(self, entity_id: str, attributes: dict[str, Any]) -> None:
        """Schedule entity state reset to OFF if no inactive event is received."""
        self.cancel_auto_clear(entity_id)
        _LOGGER.debug("Scheduling auto-clear for %s in %ss", entity_id, EVENT_AUTO_CLEAR_SECONDS)

        @callback
        def clear_state(_now):
            self._pending_auto_clear.pop(entity_id, None)
            current = self.hass.states.get(entity_id)
            if current and current.state == STATE_ON:
                clear_attributes = dict(attributes)
                clear_attributes["event_state"] = "inactive"
                _LOGGER.debug("Auto-clear fired for %s", entity_id)
                self.hass.states.async_set(entity_id, "off", clear_attributes)

        self._pending_auto_clear[entity_id] = async_call_later(self.hass, EVENT_AUTO_CLEAR_SECONDS, clear_state)

    def get_alert_attributes(self, alert: AlertInfo) -> dict[str, Any]:
        """Build entity attributes from alert payload."""
        attributes: dict[str, Any] = {"event_state": alert.event_state}

        if alert.event_id in SMART_REGION_EVENTS:
            detection_target = alert.detection_target
            if not detection_target and alert.detection_targets:
                detection_target = alert.detection_targets[0]
            if not detection_target and alert.recognition:
                detection_target = alert.recognition
            if not detection_target and alert.recognitions:
                detection_target = alert.recognitions[0]

            if detection_target:
                attributes["detection_target"] = detection_target

            if alert.event_id == "linedetection":
                line_id = self.get_alert_rule_id(alert)
                if line_id:
                    attributes["line_id"] = line_id
            elif alert.event_id == "fielddetection":
                field_id = self.get_alert_rule_id(alert)
                if field_id:
                    attributes["field_id"] = field_id

        return attributes

    def fire_hass_event(self, alert: AlertInfo):
        """Fire HASS event."""
        camera_name = ""
        if camera := self.device.get_camera_by_id(alert.channel_id):
            camera_name = camera.name

        message = {
            "channel_id": alert.channel_id,
            "io_port_id": alert.io_port_id,
            "camera_name": camera_name,
            "event_id": alert.event_id,
            "event_state": alert.event_state,
        }

        if alert.detection_target:
            message["detection_target"] = alert.detection_target
            message["region_id"] = alert.region_id
        if alert.detection_targets:
            message["detection_targets"] = alert.detection_targets
        if alert.region_ids:
            message["region_ids"] = alert.region_ids
        if alert.rule_id:
            message["rule_id"] = alert.rule_id
        if alert.rule_ids:
            message["rule_ids"] = alert.rule_ids
        if alert.target_id:
            message["target_id"] = alert.target_id
        if alert.target_ids:
            message["target_ids"] = alert.target_ids
        if alert.recognition:
            message["recognition"] = alert.recognition
        if alert.recognitions:
            message["recognitions"] = alert.recognitions
        if alert.cross_direction:
            message["cross_direction"] = alert.cross_direction

        if alert.event_id == "linedetection":
            line_id = self.get_alert_rule_id(alert)
            if line_id:
                message["line_id"] = line_id
        elif alert.event_id == "fielddetection":
            field_id = self.get_alert_rule_id(alert)
            if field_id:
                message["field_id"] = field_id

        self.hass.bus.fire(
            HIKVISION_EVENT,
            message,
        )
