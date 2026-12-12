"""Tests for per-rule line crossing / intrusion binary sensors."""

from unittest.mock import patch

import pytest
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hikvision_next.notifications import EventNotificationsView
from tests.conftest import fire_auto_clear
from tests.test_notifications import mock_event_notification

NVR = "binary_sensor.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_2"
IPC = "binary_sensor.ds_2cd2146g2_isu00000000aawrg00000000_1"


@pytest.mark.parametrize("init_integration", ["DS-7608NXI-I2"], indirect=True)
async def test_rule_sensors_created_alongside_camera_sensor(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Enabled lines and drawn regions get their own sensor next to the per-camera one."""

    # Line 1 is enabled, lines 2-4 are disabled
    assert hass.states.get(f"{NVR}_linedetection")
    assert (line_1 := hass.states.get(f"{NVR}_linedetection_1"))
    assert line_1.attributes["cross_direction"] == "any"
    assert line_1.name.endswith("Line Crossing 1")
    assert hass.states.get(f"{NVR}_linedetection_2") is None

    # Only region 1 has coordinates
    assert hass.states.get(f"{NVR}_fielddetection")
    assert hass.states.get(f"{NVR}_fielddetection_1")
    assert hass.states.get(f"{NVR}_fielddetection_2") is None


@pytest.mark.parametrize("init_integration", [("DS-7608NXI-I2", True)], indirect=True)
async def test_rule_fetch_failure_keeps_camera_sensor(hass: HomeAssistant, init_integration: MockConfigEntry) -> None:
    """If rules cannot be read, the per-camera sensor is still created."""

    with patch(
        "custom_components.hikvision_next.hikvision_device.HikvisionDevice.get_smart_event_rule_details",
        side_effect=Exception("boom"),
    ):
        await hass.config_entries.async_setup(init_integration.entry_id)
        await hass.async_block_till_done()

    assert hass.states.get(f"{NVR}_linedetection")
    assert hass.states.get(f"{NVR}_fielddetection")
    assert hass.states.get(f"{NVR}_linedetection_1") is None


@pytest.mark.parametrize("init_integration", ["DS-2CD2146G2-ISU"], indirect=True)
async def test_region_alert_turns_on_rule_and_camera_sensor(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """An alert for region 2 turns on region 2's sensor and the per-camera sensor, then auto-clears."""

    view = EventNotificationsView(hass)
    await view.post(mock_event_notification("fielddetection_vehicle"))

    camera_sensor = hass.states.get(f"{IPC}_fielddetection")
    region_2 = hass.states.get(f"{IPC}_fielddetection_2")
    assert camera_sensor.state == STATE_ON
    assert region_2.state == STATE_ON
    assert region_2.attributes["field_id"] == 2
    assert region_2.attributes["detection_target"] == "vehicle"
    assert hass.states.get(f"{IPC}_fielddetection_1").state == STATE_OFF

    await fire_auto_clear(hass)

    assert hass.states.get(f"{IPC}_fielddetection").state == STATE_OFF
    assert hass.states.get(f"{IPC}_fielddetection_2").state == STATE_OFF


@pytest.mark.parametrize("init_integration", ["DS-7608NXI-I2"], indirect=True)
@pytest.mark.usefixtures("flush_auto_clear")
async def test_alert_without_region_turns_on_camera_sensor(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """An alert with no region id still reaches the per-camera sensor."""

    view = EventNotificationsView(hass)
    await view.post(mock_event_notification("nvr_2_fielddetection"))

    assert hass.states.get(f"{NVR}_fielddetection").state == STATE_ON
    assert hass.states.get(f"{NVR}_fielddetection_1").state == STATE_OFF


@pytest.mark.parametrize("init_integration", ["DS-7608NXI-I2"], indirect=True)
async def test_metadata_line_crossing(hass: HomeAssistant, init_integration: MockConfigEntry) -> None:
    """A Metadata line crossing alert turns line 1 on, and its inactive alert turns it off."""

    events = []
    hass.bus.async_listen("hikvision_next_event", events.append)
    view = EventNotificationsView(hass)

    await view.post(mock_event_notification("metadata_linedetection_active"))
    await hass.async_block_till_done()

    line_1 = hass.states.get(f"{NVR}_linedetection_1")
    assert line_1.state == STATE_ON
    assert line_1.attributes["line_id"] == 1
    assert line_1.attributes["detection_target"] == "human"
    assert hass.states.get(f"{NVR}_linedetection").state == STATE_ON
    assert len(events) == 1
    assert events[0].data["cross_direction"] == "lefttoright"
    assert events[0].data["line_id"] == 1

    await view.post(mock_event_notification("metadata_linedetection_inactive"))
    await hass.async_block_till_done()

    assert hass.states.get(f"{NVR}_linedetection_1").state == STATE_OFF
    assert hass.states.get(f"{NVR}_linedetection").state == STATE_OFF
    assert len(events) == 1
