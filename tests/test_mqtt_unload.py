"""The MQTT subscription of the sensor platform is removed when the entry unloads."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.qingping_cgs1.const import DOMAIN
from custom_components.qingping_cgs1.sensor import async_setup_entry


async def test_mqtt_subscription_is_released_on_unload(hass, mock_coordinator):
    """The unsubscribe callback goes to async_on_unload, so a reload does not double up."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"mac": "582D348611F9", "name": "Test Device", "model": "CGP22W"},
    )
    entry.add_to_hass(hass)
    hass.data[DOMAIN] = {entry.entry_id: {"coordinator": mock_coordinator}}
    unsubscribe = MagicMock()

    with (
        patch("custom_components.qingping_cgs1.sensor.mqtt") as mock_mqtt,
        patch.object(entry, "async_on_unload") as on_unload,
        # The delayed first publish is not under test; do not leave it running
        patch(
            "custom_components.qingping_cgs1.sensor.asyncio.create_task",
            side_effect=lambda coro: coro.close(),
        ),
    ):
        mock_mqtt.async_subscribe = AsyncMock(return_value=unsubscribe)
        mock_mqtt.async_publish = AsyncMock()
        await async_setup_entry(hass, entry, MagicMock())
        # The periodic config publish timer is not under test either
        hass.data[DOMAIN][entry.entry_id]["remove_timer"]()

    mock_mqtt.async_subscribe.assert_awaited_once()
    on_unload.assert_any_call(unsubscribe)
