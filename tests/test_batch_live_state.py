"""Tests: type 17 history batches must not overwrite live (type 12) readings."""
from __future__ import annotations

import json
import struct
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.qingping_cgs1 import sensor
from custom_components.qingping_cgs1.const import DOMAIN
from custom_components.qingping_cgs1.tlv_encoder import tlv_encode
from custom_components.qingping_cgs1.sensor import (
    REALTIME_LIVE_WINDOW,
    _json_point_timestamp,
    _select_live_point_from_batch,
    async_setup_entry,
)

NOW = 1_800_000_000


def _point(ts, co2):
    return {"timestamp": {"value": ts}, "co2": {"value": co2}}


# --- helper unit tests ------------------------------------------------------


def test_point_timestamp_formats():
    assert _json_point_timestamp({"timestamp": {"value": 1700000000}}) == 1700000000
    assert _json_point_timestamp({"timestamp": 1700000000}) == 1700000000
    assert _json_point_timestamp({"timestamp": "1700000000"}) == 1700000000
    assert _json_point_timestamp({}) == 0
    assert _json_point_timestamp({"timestamp": "bad"}) == 0


def test_batch_ignored_while_realtime_data_is_flowing():
    batch = [_point(NOW - 60, 630)]
    assert _select_live_point_from_batch(batch, NOW, NOW - 10) is None


def test_batch_used_once_realtime_data_has_stopped():
    batch = [_point(NOW - 60, 630)]
    last_rt = NOW - REALTIME_LIVE_WINDOW - 1
    assert _select_live_point_from_batch(batch, NOW, last_rt)["co2"]["value"] == 630


def test_live_window_covers_slow_update_interval():
    # Default 300 s interval: a batch can arrive ~299 s after the last
    # type 12 message (seen on a real CGS2). A 600 s window must still block it.
    batch = [_point(NOW - 60, 630)]
    assert _select_live_point_from_batch(batch, NOW, NOW - 299, 600) is None
    assert _select_live_point_from_batch(batch, NOW, NOW - 601, 600) is not None
    # Between the base and the widened window: only the widened one blocks.
    assert _select_live_point_from_batch(batch, NOW, NOW - 450, 600) is None
    assert _select_live_point_from_batch(batch, NOW, NOW - 450) is not None


def test_batch_used_when_no_realtime_data_ever_seen():
    batch = [_point(NOW - 60, 630)]
    assert _select_live_point_from_batch(batch, NOW, 0)["co2"]["value"] == 630


def test_picks_newest_by_timestamp_not_list_position():
    batch = [_point(NOW - 10, 870), _point(NOW - 600, 700), _point(NOW - 900, 630)]
    assert _select_live_point_from_batch(batch, NOW, 0)["co2"]["value"] == 870


def test_ignores_timestamps_far_in_the_future():
    batch = [_point(NOW - 60, 870), _point(NOW + 86_400, 1)]
    assert _select_live_point_from_batch(batch, NOW, 0)["co2"]["value"] == 870


def test_falls_back_to_last_item_without_timestamps():
    batch = [{"co2": {"value": 1}}, {"co2": {"value": 2}}]
    assert _select_live_point_from_batch(batch, NOW, 0)["co2"]["value"] == 2


def test_empty_or_invalid_batch():
    assert _select_live_point_from_batch([], NOW, 0) is None
    assert _select_live_point_from_batch(["x"], NOW, 0) is None


# --- end-to-end through the MQTT handler -------------------------------------


@pytest.fixture
async def cgs2(hass):
    """Set up a CGS2 sensor platform and return (send_message, sensors)."""
    entry = MagicMock()
    entry.entry_id = "cgs2_entry"
    entry.data = {"mac": "582D34705CDD", "name": "Air Monitor", "model": "CGS2"}
    entry.options = {}
    async with _mqtt_device(hass, entry) as device:
        yield device


@asynccontextmanager
async def _mqtt_device(hass, entry):
    """Set up the MQTT handler and capture sensor updates for a JSON or TLV device."""
    coordinator = MagicMock()
    coordinator.data = {}
    hass.data[DOMAIN] = {entry.entry_id: {"coordinator": coordinator, "sensors": []}}

    captured = {}

    async def fake_subscribe(_hass, _topic, callback, *args, **kwargs):
        captured["cb"] = callback

    added = []
    with patch(
        "custom_components.qingping_cgs1.sensor.mqtt.async_subscribe", fake_subscribe
    ), patch(
        "custom_components.qingping_cgs1.sensor.mqtt.async_publish", AsyncMock()
    ), patch(
        "custom_components.qingping_cgs1.sensor.async_track_time_interval",
        MagicMock(),
    ), patch(
        "custom_components.qingping_cgs1.sensor.ensure_mqtt_connected",
        AsyncMock(return_value=False),
    ), patch(
        "custom_components.qingping_cgs1.sensor._import_batch_statistics",
        AsyncMock(),
    ), patch(
        "custom_components.qingping_cgs1.sensor._write_batch_to_influxdb",
        AsyncMock(),
    ):
        await async_setup_entry(hass, entry, added.extend)
        for entity in added:
            entity.hass = hass
            entity.async_write_ha_state = MagicMock()

        def send(payload):
            if not isinstance(payload, bytes):
                payload = json.dumps(payload).encode()
            captured["cb"](SimpleNamespace(payload=payload))

        yield send, {getattr(e, "_sensor_type", None): e for e in added}
        await hass.async_block_till_done()


@pytest.mark.parametrize("expected_lingering_tasks", [True])
@pytest.mark.parametrize("kind", ["12", "17"])
async def test_invalid_measurements_are_unavailable_then_recover(cgs2, kind):
    """Validate each reading independently, including the batch live fallback."""
    send, sensors, *_ = cgs2
    good = {
        "temperature": -3.5, "humidity": 70, "co2": 700, "pm25": 0,
        "pm10": 15, "noise": 46, "tvoc_index": 50,
    }

    def report(values):
        send({"type": kind, "sensorData": [{"timestamp": int(time.time()), **values}]})

    report(good)
    assert all(sensors[key].available for key in good)
    report({
        "temperature": {"status": 0, "value": 99999},
        "humidity": "99999.0",
        "co2": {"value": 99999},
        "pm25": 99999,
        "pm10": {"value": 99999},
        "noise": 99999.0,
        "tvoc_index": {"value": "99999"},
        "battery": {"status": 1, "value": 100},
    })
    for key in good:
        assert not sensors[key].available
        assert sensors[key].native_value is None
    assert sensors["battery"].available
    assert sensors["battery"].native_value == 100

    report(good)
    for key, value in good.items():
        assert sensors[key].available
        assert sensors[key].native_value == value


@pytest.mark.parametrize("expected_lingering_tasks", [True])
@pytest.mark.parametrize("status", [1, 2, 3, 4])
async def test_sensor_status_is_not_battery_status(cgs2, status):
    send, sensors, *_ = cgs2
    send({"type": 12, "sensorData": [{
        "humidity": {"value": 62, "status": status},
        "battery": {"value": 98, "status": 2},
        "pm25": {"value": 0, "status": 0},
        "co2": 800,
    }]})
    assert not sensors["humidity"].available
    assert sensors["battery"].native_value == 98
    assert sensors["pm25"].native_value == 0
    assert sensors["co2"].native_value == 800


@pytest.mark.parametrize("expected_lingering_tasks", [True])
async def test_mixed_history_filters_per_reading(hass, cgs2):
    send, sensors, *_ = cgs2
    for key in ("temperature", "humidity", "pm25", "co2"):
        sensors[key].entity_id = f"sensor.test_{key}"
    now = int(time.time())
    send({"type": "17", "sensorData": [
        {"timestamp": now - 60, "co2": 399, "temperature": -1, "pm10": 1000,
         "pm25": {"status": 3, "value": 12}, "humidity": {"value": "NaN"}},
        {"timestamp": now - 30, "co2": None, "temperature": "bad", "humidity": float("inf")},
        {"timestamp": now, "co2": "725", "temperature": 99999, "pm25": 0, "humidity": 65},
    ]})
    await hass.async_block_till_done()
    expected = [
        {"timestamp": now - 60, "temperature": -1.0},
        {"timestamp": now, "co2": 725.0, "pm25": 0.0, "humidity": 65.0},
    ]
    sensor._import_batch_statistics.assert_awaited_once()
    sensor._write_batch_to_influxdb.assert_awaited_once()
    assert sensor._import_batch_statistics.await_args.args[3] == expected
    assert sensor._write_batch_to_influxdb.await_args.args[1] == expected
    assert set(sensor._import_batch_statistics.await_args.args[4]) == {
        "co2", "temperature", "pm25", "humidity",
    }
    assert sensors["co2"].native_value == 725
    assert not sensors["temperature"].available


@pytest.mark.parametrize("expected_lingering_tasks", [True])
async def test_invalid_history_skips_export_and_preserves_live_reading(hass, cgs2):
    send, sensors, *_ = cgs2
    send({"type": 12, "sensorData": [{"co2": 712}]})
    send({"type": 17, "sensorData": [
        {"timestamp": int(time.time()) - 10, "temperature": True,
         "humidity": 100, "co2": 10000, "pm10": -1, "pm25": "inf"},
    ]})
    await hass.async_block_till_done()
    sensor._import_batch_statistics.assert_not_called()
    sensor._write_batch_to_influxdb.assert_not_called()
    assert sensors["co2"].available and sensors["co2"].native_value == 712


@pytest.mark.parametrize("model,key,low,high", [
    ("CGS2", "temperature", -10, 60),
    ("CGS2", "humidity", 0, 99),
    ("CGS2", "co2", 400, 9999),
    ("CGS2", "pm25", 0, 999),
    ("CGS2", "pm10", 0, 999),
    ("CGS2", "tvoc_index", 0, 500),
    ("CGS2", "noise", 36, 95),
    ("CGDN1", "temperature", 0, 40),
    ("CGDN1", "humidity", 0, 95),
    ("CGDN1", "co2", 400, 9999),
    ("CGDN1", "pm25", 0, 500),
    ("CGDN1", "pm10", 0, 500),
])
def test_model_ranges_are_inclusive_before_rounding(model, key, low, high):
    for value in (low, high):
        assert sensor._reading_value(key, {"value": value, "status": 0}, model) == value
    for value in (low - 0.01, high + 0.01):
        assert sensor._reading_value(key, str(value), model) is None


@pytest.mark.parametrize("expected_lingering_tasks", [True])
async def test_cgs1_uses_default_limits(hass, mock_config_entry):
    mock_config_entry.data = {**mock_config_entry.data, "model": "CGS1"}
    async with _mqtt_device(hass, mock_config_entry) as device:
        send, sensors, *_ = device
        values = {"temperature": -11, "humidity": 100, "co2": 399, "pm25": 1000}
        send({"type": 12, "sensorData": [values]})
        for key, value in values.items():
            assert sensors[key].native_value == value
        send({"type": 12, "sensorData": [{"pm25": {"value": 99999}}]})
        assert not sensors["pm25"].available


@pytest.mark.parametrize("expected_lingering_tasks", [True])
async def test_lite_live_and_history_ranges(hass, mock_config_entry):
    mock_config_entry.data = {**mock_config_entry.data, "model": "CGDN1"}
    async with _mqtt_device(hass, mock_config_entry) as (send, sensors, *_):
        sensors["humidity"].entity_id = "sensor.lite_humidity"
        invalid = {"temperature": -1, "humidity": 96, "co2": 399, "pm25": 501, "pm10": 501}
        send({"type": 12, "sensorData": [invalid]})
        assert all(not sensors[key].available for key in invalid)
        valid = {"temperature": 40, "humidity": 95, "co2": 400, "pm25": 500, "pm10": 0}
        send({"type": 12, "sensorData": [{k: {"value": v} for k, v in valid.items()}]})
        assert all(sensors[k].available and sensors[k].native_value == v for k, v in valid.items())
        now = int(time.time())
        send({"type": 17, "sensorData": [{**invalid, "timestamp": now, "humidity": 92}]})
        await hass.async_block_till_done()
        expected = [{"timestamp": now, "humidity": 92}]
        assert sensor._import_batch_statistics.await_args.args[3] == expected
        assert sensor._write_batch_to_influxdb.await_args.args[1] == expected
        assert sensors["humidity"].native_value == 95


@pytest.mark.parametrize("expected_lingering_tasks", [True])
async def test_cgs2_etvoc_checks_converted_concentration(cgs2):
    send, sensors, *_ = cgs2
    voc = sensors["tvoc_index"]
    voc.coordinator.data["etvoc_unit"] = "mg/m³"
    send({"type": 12, "sensorData": [{"tvoc_index": 500}]})
    assert not voc.available and voc.native_value is None
    send({"type": 12, "sensorData": [{"tvoc_index": 50}]})
    assert voc.available and 0.005 <= voc.native_value <= 9.999
    voc.coordinator.data["etvoc_unit"] = "index"
    send({"type": 12, "sensorData": [{"tvoc_index": 500}]})
    assert voc.available and voc.native_value == 500


@pytest.mark.parametrize("key,low,high", [
    ("temperature", -50, 100),
    ("humidity", 0, 100),
    ("co2", 0, 50000),
    ("pm25", 0, 5000),
    ("pm10", 0, 5000),
    ("tvoc_index", 0, 500),
    ("noise", 0, 150),
    ("battery", 0, 100),
])
def test_default_ranges_apply_to_unlisted_models(key, low, high):
    for value in (low, high):
        assert sensor._reading_value(key, str(value), "unlisted") == value
    for value in (low - 0.01, high + 0.01):
        assert sensor._reading_value(key, value, "unlisted") is None


@pytest.mark.parametrize("bad", [None, True, False, {}, [], "bad", "NaN", "inf",
                                 "-inf", 10**400, "99999", -99999])
def test_invalid_values_without_an_explicit_range(bad):
    assert sensor._reading_value("tvoc", bad, "CGS1") is None


@pytest.mark.parametrize("expected_lingering_tasks", [True])
async def test_default_json_ranges_and_ppb_history(hass, mock_config_entry):
    mock_config_entry.data = {**mock_config_entry.data, "model": "CGS1"}
    async with _mqtt_device(hass, mock_config_entry) as (send, sensors, *_):
        sensors["tvoc"].entity_id = "sensor.test_tvoc"
        send({"type": 12, "sensorData": [{
            "co2": "99999", "pm25": 99999, "humidity": {"status": 2, "value": 42},
            "temperature": float("nan"), "tvoc": 750, "battery": 101,
        }]})
        assert sensors["tvoc"].native_value == 750
        for key in ("co2", "pm25", "humidity", "temperature", "battery"):
            assert not sensors[key].available
        send({"type": 12, "sensorData": [{"battery": {"status": 1, "value": 100}, "co2": 712}]})
        assert sensors["battery"].available and sensors["co2"].available
        now = int(time.time())
        send({"type": 17, "sensorData": [
            {"timestamp": now - 60, "pm10": 5001, "co2": 50001, "tvoc": 99999},
            {"timestamp": now, "tvoc": 750, "humidity": 101, "temperature": "-25"},
        ]})
        await hass.async_block_till_done()
        expected = [{"timestamp": now, "temperature": -25.0, "tvoc": 750.0}]
        assert sensor._import_batch_statistics.await_args.args[3] == expected
        assert sensor._write_batch_to_influxdb.await_args.args[1] == expected
        assert sensors["co2"].native_value == 712


@pytest.mark.parametrize("expected_lingering_tasks", [True])
@pytest.mark.parametrize("cmd", [0x31, 0x42])
async def test_tlv_history_filters_before_export_and_recovers(hass, mock_config_entry, cmd):
    mock_config_entry.data = {**mock_config_entry.data, "model": "CGP22C", "report_mode": "historic"}
    async with _mqtt_device(hass, mock_config_entry) as (send, sensors, *_):
        sensors["co2"].entity_id = "sensor.test_co2"

        def packed(temp, humidity, co2, battery):
            th = ((temp + 500) << 12) | humidity
            return th.to_bytes(3, "little") + struct.pack("<HB", co2, battery)

        batch = struct.pack("<IH", NOW, 60) + b"".join([
            packed(-100, 1010, 0xF001, 99),
            packed(1200, 2000, 65535, 99),
            packed(230, 420, 701, 99),
            packed(220, 530, 0xF0FF, 255),
        ])
        send(tlv_encode(cmd, {0x38: bytes([51]), 0x03: batch}))
        await hass.async_block_till_done()
        expected = [
            {"timestamp": NOW, "temperature": -10},
            {"timestamp": NOW + 120, "temperature": 23, "humidity": 42, "co2": 701},
            {"timestamp": NOW + 180, "temperature": 22, "humidity": 53},
        ]
        assert sensor._import_batch_statistics.await_args.args[3] == expected
        assert sensor._write_batch_to_influxdb.await_args.args[1] == expected
        assert not sensors["co2"].available and not sensors["battery"].available
        assert sensors["temperature"].native_value == 22
        live = struct.pack("<IBhHH", NOW + 240, 4, -125, 550, 711)
        send(tlv_encode(0x43, {0x85: live, 0x64: bytes([100]), 0x65: bytes([201])}))
        assert sensors["co2"].available and sensors["co2"].native_value == 711
        assert sensors["temperature"].native_value == -12.5
        assert sensors["battery"].available and sensors["battery"].native_value == 100
        assert sensors["signal_strength"].native_value == -55


@pytest.mark.parametrize("expected_lingering_tasks", [True])
@pytest.mark.parametrize("model", ["CGR1W", "CGR1PW"])
async def test_tlv_voc_is_index_not_ppb(hass, mock_config_entry, model):
    mock_config_entry.data = {**mock_config_entry.data, "model": model, "report_mode": "realtime"}
    async with _mqtt_device(hass, mock_config_entry) as (send, sensors, *_):
        def report(index):
            data = struct.pack("<IBh6HI", NOW, 10, -55, 600, 700, 5001, 20, index, 151, 65000)
            send(tlv_encode(0x41, {0x85: data}))

        report(750)
        assert sensors["temperature"].native_value == -5.5
        assert sensors["light"].native_value == 65000
        assert sensors["pm10"].native_value == 20
        for key in ("tvoc", "pm25", "noise"):
            assert not sensors[key].available
        report(500)
        assert sensors["tvoc"].available and sensors["tvoc"].native_value == 500


@pytest.mark.parametrize("expected_lingering_tasks", [True])
@pytest.mark.parametrize("model,fmt", [("CGP22W", 1), ("CGP22W", 2), ("CGP23W", 3)])
async def test_tlv_temperature_limits_after_signed_decoding(hass, mock_config_entry, model, fmt):
    mock_config_entry.data = {**mock_config_entry.data, "model": model, "report_mode": "realtime"}
    async with _mqtt_device(hass, mock_config_entry) as (send, sensors, *_):
        def report(temp):
            data = struct.pack("<IBh", NOW, fmt, temp)
            if fmt != 2:
                data += struct.pack("<H", 450)
            if fmt == 3:
                data += struct.pack("<H", 10130)
            send(tlv_encode(0x43, {0x85: data}))

        report(-501)
        assert not sensors["temperature"].available
        if fmt != 2:
            assert sensors["humidity"].native_value == 45
        report(-220)
        assert sensors["temperature"].available
        assert sensors["temperature"].native_value == -22


@pytest.mark.parametrize("expected_lingering_tasks", [True])
async def test_cgs2_inherits_default_battery_limits(cgs2):
    send, sensors, *_ = cgs2
    send({"type": 12, "sensorData": [{"battery": {"status": 1, "value": 101}, "co2": 399}]})
    assert not sensors["battery"].available and not sensors["co2"].available
    send({"type": 12, "sensorData": [{"battery": {"status": 2, "value": 100}, "co2": 400}]})
    assert sensors["battery"].available and sensors["battery"].native_value == 100
    assert sensors["co2"].available and sensors["co2"].native_value == 400


def _co2(value, ts):
    return {"timestamp": {"value": ts}, "co2": {"value": value}}


# Setup schedules a delayed config publish (asyncio.sleep(2)) that outlives the test.
@pytest.mark.parametrize("expected_lingering_tasks", [True])
async def test_type17_batch_does_not_overwrite_live_reading(cgs2):
    send, sensors = cgs2
    co2 = sensors["co2"]
    now = int(time.time())

    send({"type": "12", "sensorData": [_co2(870, now)]})
    assert co2.native_value == 870

    # History upload whose last item is an old reading (as seen on a CGS2).
    send({"type": "17", "sensorData": [_co2(869, now - 60), _co2(630, now - 3600)]})
    assert co2.native_value == 870


@pytest.mark.parametrize("expected_lingering_tasks", [True])
async def test_type17_batch_sets_value_when_no_realtime_data(cgs2):
    send, sensors = cgs2
    now = int(time.time())

    send({"type": "17", "sensorData": [_co2(700, now - 120), _co2(650, now - 60)]})
    assert sensors["co2"].native_value == 650
