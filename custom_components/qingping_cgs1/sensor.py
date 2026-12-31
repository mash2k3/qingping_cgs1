"""Support for Qingping Device sensors."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
import time, math
import asyncio

from homeassistant.components import mqtt
from homeassistant.components.sensor import SensorEntity, SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_NAME, CONF_MAC, CONF_MODEL, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.entity import EntityCategory
from homeassistant.exceptions import HomeAssistantError
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    STATISTIC_UNIT_TO_UNIT_CONVERTER,
    async_add_external_statistics,
)

from .const import (
    DOMAIN, MQTT_TOPIC_PREFIX,
    SENSOR_BATTERY, SENSOR_CO2, SENSOR_HUMIDITY, SENSOR_PM10, SENSOR_PM25, SENSOR_TEMPERATURE, SENSOR_TVOC, SENSOR_ETVOC,
    SENSOR_NOISE, SENSOR_PRESSURE, SENSOR_LIGHT, SENSOR_SIGNAL_STRENGTH, SENSOR_TLV_ETVOC,
    PERCENTAGE, PPM, PPB, CONCENTRATION, CONF_TVOC_UNIT, CONF_ETVOC_UNIT, DB,
    CONF_TEMPERATURE_OFFSET, CONF_HUMIDITY_OFFSET, CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    CONF_REPORT_INTERVAL, CONF_SAMPLE_INTERVAL,
    ATTR_TYPE, ATTR_UP_ITVL, ATTR_DURATION,
    DEFAULT_TYPE, DEFAULT_DURATION, TLV_MODELS, JSON_MODELS,
    CONF_REPORT_MODE, REPORT_MODE_HISTORIC, REPORT_MODE_REALTIME,
    CONF_AUTO_SWITCH_REPORT_MODE, DEFAULT_AUTO_SWITCH_REPORT_MODE,
    CONF_OFFLINE_TIMEOUT_MINUTES, DEFAULT_OFFLINE_TIMEOUT_MINUTES,
)
from .tlv_decoder import tlv_decode, is_tlv_format
from .tlv_encoder import tlv_encode, int_to_bytes_little_endian

_LOGGER = logging.getLogger(__name__)

INFLUXDB_DOMAIN = "influxdb"


def _get_influxdb_write(hass: HomeAssistant):
    """Get InfluxDB write callable if the integration is active.

    Returns the write function from HA's built-in InfluxDB integration,
    or None if InfluxDB is not configured.
    """
    influx_instance = hass.data.get(INFLUXDB_DOMAIN)
    if influx_instance and hasattr(influx_instance, "influx"):
        return influx_instance.influx.write
    return None


async def _write_batch_to_influxdb(
    hass: HomeAssistant,
    batch_data: list[dict],
    entity_id_map: dict[str, tuple[str, str]],
) -> None:
    """Write batch historical data to InfluxDB with original timestamps.

    Reuses HA's InfluxDB integration connection. Does nothing if InfluxDB
    is not configured. Points are written with their original device
    timestamps so Grafana shows a continuous timeline.

    entity_id_map: {sensor_key: (entity_id, unit)} where unit is used as
    the InfluxDB measurement name to match HA's default behavior.
    """
    write_fn = _get_influxdb_write(hass)
    if not write_fn:
        return

    points = []
    for point in batch_data:
        ts = point.get("timestamp", 0)
        if ts == 0:
            continue
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)

        for sensor_key, (entity_id, unit) in entity_id_map.items():
            if sensor_key not in point:
                continue
            value = float(point[sensor_key])
            domain, object_id = entity_id.split(".", 1)
            points.append({
                "measurement": unit,
                "tags": {
                    "domain": domain,
                    "entity_id": object_id,
                    "source": "ha",
                },
                "time": dt,
                "fields": {
                    "value": value,
                    "state": str(value),
                },
            })

    if not points:
        return

    try:
        await hass.async_add_executor_job(write_fn, points)
        _LOGGER.debug(
            "Wrote %d historical points to InfluxDB for %d sensors",
            len(points), len(entity_id_map),
        )
    except Exception as err:
        _LOGGER.warning("Failed to write batch to InfluxDB: %s", err)


OFFLINE_TIMEOUT_REALTIME = 300  # 5 minutes for real-time mode
OFFLINE_TIMEOUT_HISTORIC = 900  # 15 minutes for historic mode
MQTT_PUBLISH_RETRY_LIMIT = 3
MQTT_PUBLISH_RETRY_DELAY = 5  # seconds
SETTING_CHANGE_DELAY = 5  # seconds delay before publishing setting changes

# Broad sanity checks for decoded values, before rounding or unit conversion.
# These are fallback limits, not the rated ranges of every supported device.
_DEFAULT_RANGES = {
    SENSOR_TEMPERATURE: (-50, 100),
    SENSOR_HUMIDITY: (0, 100),
    SENSOR_CO2: (0, 50000),
    SENSOR_PM25: (0, 5000),
    SENSOR_PM10: (0, 5000),
    SENSOR_ETVOC: (0, 500),
    SENSOR_NOISE: (0, 150),
    SENSOR_BATTERY: (0, 100),
}
_MODEL_RANGES = {
    # https://www.qingping.co/air-monitor-lite/specifications/
    "CGDN1": {
        SENSOR_TEMPERATURE: (0, 40),
        SENSOR_HUMIDITY: (0, 95),
        SENSOR_CO2: (400, 9999),
        SENSOR_PM25: (0, 500),
        SENSOR_PM10: (0, 500),
    },
    # https://www.qingping.co/air-monitor-2/specifications/
    "CGS2": {
        SENSOR_TEMPERATURE: (-10, 60),
        SENSOR_HUMIDITY: (0, 99),
        SENSOR_CO2: (400, 9999),
        SENSOR_PM25: (0, 999),
        SENSOR_PM10: (0, 999),
        SENSOR_NOISE: (36, 95),
    },
}
_CGS2_ETVOC_MG_M3 = (0.005, 9.999)


def _reading_value(key: str, reading: object, model: str) -> float | None:
    """Check one JSON or decoded TLV measurement independently of its neighbours."""
    if isinstance(reading, dict):
        # Battery status describes charging. Some devices omit sensor status.
        if key != SENSOR_BATTERY and reading.get("status", 0) not in (0, "0"):
            return None
        reading = reading.get("value")
    if isinstance(reading, bool) or not isinstance(reading, (int, float, str)):
        return None
    try:
        value = float(reading)
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(value) or abs(value) == 99999:
        return None
    # TLV "tvoc" is an index, whereas CGS1 JSON "tvoc" is in ppb.
    if key == SENSOR_TLV_ETVOC and model in TLV_MODELS:
        key = SENSOR_ETVOC
    limits = _MODEL_RANGES.get(model, {}).get(key, _DEFAULT_RANGES.get(key))
    if limits is not None and not limits[0] <= value <= limits[1]:
        return None
    if key in (SENSOR_TVOC, SENSOR_PRESSURE, SENSOR_LIGHT) and value < 0:
        return None
    return value


# Limit CO2 error handling to the reported model for now.
# Add other supported models after confirming the same error behavior.
CO2_ERROR_MODELS = frozenset({"CGP22C"})

# Store pending setting publishes to debounce rapid changes
_pending_setting_publishes = {}


def _is_co2_error(model: str, data: dict) -> bool:
    """Return whether a supported model's CO2 reading is an error value."""
    if model not in CO2_ERROR_MODELS:
        return False

    value = data.get("co2")
    # CO2 is an unscaled integer; match only the 16-bit 0xF0xx range.
    return isinstance(value, int) and 0xF000 <= value <= 0xF0FF


async def ensure_mqtt_connected(hass):
    """Ensure MQTT is connected before publishing."""
    for _ in range(5):  # Try up to 5 times
        if mqtt.is_connected(hass):
            return True
        await asyncio.sleep(1)
    return False

async def _auto_switch_report_mode_on_battery_state(hass, config_entry, mac, is_charging, model):
    """Automatically switch report mode based on battery charging state."""
    if model not in ["CGP22C", "CGP23W", "CGP22W"]:
        return

    # Check if auto-switch is enabled in options
    auto_switch = config_entry.options.get(
        CONF_AUTO_SWITCH_REPORT_MODE, DEFAULT_AUTO_SWITCH_REPORT_MODE
    )
    if not auto_switch:
        _LOGGER.debug(f"[{mac}] Auto-switch report mode disabled, skipping")
        return

    from .tlv_encoder import tlv_encode, int_to_bytes_little_endian

    # Get coordinator
    coordinator = hass.data[DOMAIN][config_entry.entry_id]["coordinator"]

    # Determine mode based on charging state
    if is_charging:
        # Real-time mode when charging
        packets = {
            0x42: int_to_bytes_little_endian(21600, 2),   # Real-time for 6 hours
        }
        mode_name = "REAL-TIME (charging)"
        new_mode = REPORT_MODE_REALTIME
    else:
        # Historic mode when on battery
        packets = {
            0x42: int_to_bytes_little_endian(0, 2),   # Disable real-time
        }
        mode_name = "HISTORIC (on battery)"
        new_mode = REPORT_MODE_HISTORIC

    payload = tlv_encode(0x32, packets)
    topic = f"qingping/{mac}/down"

    await mqtt.async_publish(hass, topic, payload)

    # Update coordinator data
    coordinator.data[CONF_REPORT_MODE] = new_mode

    _LOGGER.info(f"[{mac}] Auto-switched to {mode_name} based on battery state (timeout: {'5min' if is_charging else '15min'})")
    
async def publish_setting_change(hass: HomeAssistant, mac: str, setting_key: str, value: any) -> None:
    """Publish a single setting change to the device with debounce."""
    # Cancel any pending publish for this setting
    publish_key = f"{mac}_{setting_key}"
    if publish_key in _pending_setting_publishes:
        _pending_setting_publishes[publish_key].cancel()
    
    async def _delayed_publish():
        """Publish after delay."""
        try:
            await asyncio.sleep(SETTING_CHANGE_DELAY)
            
            if not await ensure_mqtt_connected(hass):
                _LOGGER.error("MQTT is not connected, cannot publish setting change")
                return
            
            payload = {
                "type": "17",
                "setting": {
                    setting_key: value
                }
            }
            
            topic = f"{MQTT_TOPIC_PREFIX}/{mac}/down"
            await mqtt.async_publish(hass, topic, json.dumps(payload))
            _LOGGER.info("Published setting change to %s: %s = %s", mac, setting_key, value)
            
        except Exception as err:
            _LOGGER.error("Failed to publish setting change: %s", err)
        finally:
            # Clean up the pending publish
            if publish_key in _pending_setting_publishes:
                del _pending_setting_publishes[publish_key]
    
    # Schedule the delayed publish
    task = asyncio.create_task(_delayed_publish())
    _pending_setting_publishes[publish_key] = task

async def _update_settings_from_device(hass: HomeAssistant, config_entry: ConfigEntry, settings: dict, model: str) -> None:
    """Update Home Assistant entities when settings are changed on the device."""
    _LOGGER.info("Starting _update_settings_from_device with settings: %s", settings)
    
    from .const import (
        CONF_TEMPERATURE_OFFSET, CONF_HUMIDITY_OFFSET,
        CONF_CO2_OFFSET, CONF_PM25_OFFSET, CONF_PM10_OFFSET,
        CONF_NOISE_OFFSET, CONF_TVOC_OFFSET, CONF_TVOC_INDEX_OFFSET,
        CONF_POWER_OFF_TIME, CONF_DISPLAY_OFF_TIME, CONF_NIGHT_MODE_START_TIME,
        CONF_NIGHT_MODE_END_TIME, CONF_AUTO_SLIDING_TIME, CONF_SCREENSAVER_TYPE,
        CONF_CO2_ASC
    )
    
    coordinator = hass.data[DOMAIN][config_entry.entry_id]["coordinator"]
    native_temp_unit = hass.config.units.temperature_unit
    if native_temp_unit == UnitOfTemperature.FAHRENHEIT:
            unit_based_calc = (CONF_TEMPERATURE_OFFSET, lambda x: round((x / 100) * 9/5, 1))
    else:
            unit_based_calc = (CONF_TEMPERATURE_OFFSET, lambda x: round(x / 100, 1))
    updated = False
    
    # Map device settings to HA entity keys and conversion functions
    setting_mappings = {
        # Temperature offset: device sends value * 100, we need to divide by 100
        "temperature_offset": unit_based_calc,
        # Humidity offset: device sends value * 10, we need to divide by 10
        "humidity_offset": (CONF_HUMIDITY_OFFSET, lambda x: round(x / 10, 1)),
        # Other offsets: direct integer values
        "co2_offset": (CONF_CO2_OFFSET, int),
        "pm25_offset": (CONF_PM25_OFFSET, int),
        "pm10_offset": (CONF_PM10_OFFSET, int),
        "noise_offset": (CONF_NOISE_OFFSET, int),
        "tvoc_zoom": (CONF_TVOC_OFFSET, lambda x: round(x / 10, 1)),
        "tvoc_index_zoom": (CONF_TVOC_INDEX_OFFSET, lambda x: round(x / 10, 1)),
        # CGDN1 specific settings
        "power_off_time": (CONF_POWER_OFF_TIME, int),
        "display_off_time": (CONF_DISPLAY_OFF_TIME, int),
        "night_mode_start_time": (CONF_NIGHT_MODE_START_TIME, int),
        "night_mode_end_time": (CONF_NIGHT_MODE_END_TIME, int),
        "auto_slideing_time": (CONF_AUTO_SLIDING_TIME, int),
        "screensaver_type": (CONF_SCREENSAVER_TYPE, int),
        "co2_asc": (CONF_CO2_ASC, int),
    }
    
    for device_key, value in settings.items():
        _LOGGER.info("Processing setting: %s = %s", device_key, value)
        if device_key in setting_mappings:
            ha_key, converter = setting_mappings[device_key]
            try:
                converted_value = converter(value)
                _LOGGER.info("Converted %s: %s -> %s", device_key, value, converted_value)
                
                # Update coordinator data
                if coordinator.data.get(ha_key) != converted_value:
                    coordinator.data[ha_key] = converted_value
                    updated = True
                    _LOGGER.info("Updated %s from device: %s", ha_key, converted_value)
                    
                    # Update config entry
                    new_data = dict(config_entry.data)
                    new_data[ha_key] = converted_value
                    hass.config_entries.async_update_entry(config_entry, data=new_data)
                else:
                    _LOGGER.info("Setting %s already has value %s, no update needed", ha_key, converted_value)
                    
            except (ValueError, TypeError) as err:
                _LOGGER.error("Failed to convert setting %s with value %s: %s", device_key, value, err)
        else:
            _LOGGER.debug("Unknown setting key from device: %s", device_key)
    
    # Refresh coordinator to update all entities
    if updated:
        _LOGGER.info("Settings updated, refreshing coordinator")
        await coordinator.async_request_refresh()
    else:
        _LOGGER.info("No settings were updated")


async def _send_initial_tlv_config(hass, config_entry, mac, model):
    """Send initial default configuration to TLV device on first setup."""
    from .tlv_encoder import tlv_encode, int_to_bytes_little_endian
    from .const import (
        CONF_REPORT_MODE, REPORT_MODE_REALTIME, CONF_REPORT_INTERVAL, 
        CONF_SAMPLE_INTERVAL, CONF_TEMPERATURE_UNIT
    )
    
    # Check if this is first time setup (no report mode set yet)
    if CONF_REPORT_MODE in config_entry.data:
        _LOGGER.info(f"[{mac}] Device already configured, skipping initial config")
        return
    
    _LOGGER.info(f"[{mac}] Sending initial default configuration to new TLV device")
    
    # Get Home Assistant's native temperature unit
    native_temp_unit = hass.config.units.temperature_unit
    temp_unit = "fahrenheit" if native_temp_unit == UnitOfTemperature.FAHRENHEIT else "celsius"
    
    # Set default values in config entry
    new_data = dict(config_entry.data)
    new_data[CONF_REPORT_MODE] = REPORT_MODE_HISTORIC  # Historic by default (fork change)
    new_data[CONF_REPORT_INTERVAL] = 10  # 10 minutes (minimum)
    new_data[CONF_SAMPLE_INTERVAL] = 60  # 60 seconds
    new_data[CONF_TEMPERATURE_UNIT] = temp_unit
    
    # Add CO2 work interval for CGP22C
    if model == "CGP22C":
        new_data["co2_work_interval"] = 10  # 10 minutes
    
    hass.config_entries.async_update_entry(config_entry, data=new_data)
    
    # Send default configuration commands
    packets = {
        0x42: int_to_bytes_little_endian(0, 2),  # Historic mode (fork change)
        0x19: bytes([1 if temp_unit == "fahrenheit" else 0])  # Temperature unit
    }
    
    # Add CO2 work interval for CGP22C
    if model == "CGP22C":
        packets[0x3C] = int_to_bytes_little_endian(10, 2)
    
    payload = tlv_encode(0x32, packets)
    topic = f"qingping/{mac}/down"
    
    await mqtt.async_publish(hass, topic, payload)
    _LOGGER.info(f"[{mac}] Initial config sent: Historic mode, temp unit: {temp_unit}")


# Minimum time after a real-time (type 12) message during which the device
# counts as "live" (the 5-minute real-time offline window). The window is
# widened to twice the update interval so the default 300 s interval is
# covered. While live, type 17 batches only feed statistics.
REALTIME_LIVE_WINDOW = OFFLINE_TIMEOUT_REALTIME
# Ignore batch timestamps this far ahead of the HA clock (bad device clock).
MAX_FUTURE_SKEW = 300


def _json_point_timestamp(point: dict) -> int:
    """Return the device timestamp of a JSON sensorData point, or 0 if absent."""
    ts_data = point.get("timestamp")
    if isinstance(ts_data, dict):
        ts_data = ts_data.get("value")
    try:
        return int(ts_data) if ts_data else 0
    except (TypeError, ValueError, OverflowError):
        return 0


def _select_live_point_from_batch(
    batch: list[dict],
    now: float,
    last_realtime_rx: float,
    live_window: float = REALTIME_LIVE_WINDOW,
) -> dict | None:
    """Pick the point from a type 17 batch that may update entity state.

    Returns None while the device is sending real-time (type 12) data:
    those messages already carry the current reading, and a history batch
    must not overwrite them with older values.

    Otherwise returns the newest point by timestamp, because a batch is
    not guaranteed to be ordered newest-last. Timestamps implausibly far
    in the future are ignored. Falls back to the last item when no point
    has a usable timestamp (the previous behaviour).
    """
    if last_realtime_rx and now - last_realtime_rx < live_window:
        return None
    points = [p for p in batch if isinstance(p, dict)]
    if not points:
        return None
    timestamped = [
        (ts, p)
        for p in points
        if 0 < (ts := _json_point_timestamp(p)) <= now + MAX_FUTURE_SKEW
    ]
    if not timestamped:
        return points[-1]
    return max(timestamped, key=lambda item: item[0])[1]


async def _import_batch_statistics(
    hass: HomeAssistant,
    mac: str,
    device_name: str,
    batch_data: list[dict],
    sensor_mappings: dict[str, tuple[str, str]],
) -> None:
    """Import batch sensor data into HA long-term statistics.

    HA requires timestamps aligned to the top of the hour.
    Multiple data points within the same hour are averaged.
    """
    for sensor_key, (display_name, unit) in sensor_mappings.items():
        # Group values by hour
        hourly_buckets: dict[int, list[float]] = {}
        for point in batch_data:
            if sensor_key not in point:
                continue
            ts = point.get("timestamp", 0)
            if ts == 0:
                continue
            value = float(point[sensor_key])
            hour_ts = ts - (ts % 3600)  # Floor to hour boundary
            hourly_buckets.setdefault(hour_ts, []).append(value)

        if not hourly_buckets:
            continue

        # Build one StatisticData per hour with averaged values
        statistics = []
        for hour_ts in sorted(hourly_buckets):
            values = hourly_buckets[hour_ts]
            mean_val = sum(values) / len(values)
            statistics.append(StatisticData(
                start=datetime.fromtimestamp(hour_ts, tz=timezone.utc),
                mean=mean_val,
                state=mean_val,
            ))

        converter = STATISTIC_UNIT_TO_UNIT_CONVERTER.get(unit)
        metadata = StatisticMetaData(
            mean_type=StatisticMeanType.ARITHMETIC,
            has_sum=False,
            name=f"{device_name} {display_name}",
            source="qingping_cgs1",
            statistic_id=f"qingping_cgs1:{mac.lower()}_{sensor_key}",
            unit_class=converter.UNIT_CLASS if converter else None,
            unit_of_measurement=unit,
        )
        try:
            async_add_external_statistics(hass, metadata, statistics)
            _LOGGER.info(
                "[%s] Imported %d statistics points for %s",
                mac, len(statistics), sensor_key,
            )
        except Exception as err:
            _LOGGER.error(
                "[%s] Failed to import statistics for %s: %s",
                mac, sensor_key, err,
            )


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Qingping Device sensor based on a config entry."""
    mac = config_entry.data[CONF_MAC]
    name = config_entry.data[CONF_NAME]
    model = config_entry.data[CONF_MODEL]
    coordinator = hass.data[DOMAIN][config_entry.entry_id]["coordinator"]
    native_temp_unit = hass.config.units.temperature_unit
    
    # Initialize coordinator data with default values to prevent "None" warnings
    if model == "CGS1" and CONF_TVOC_UNIT not in coordinator.data:
        coordinator.data[CONF_TVOC_UNIT] = config_entry.data.get(CONF_TVOC_UNIT, "ppb")
    elif model == "CGS2" and CONF_ETVOC_UNIT not in coordinator.data:
        coordinator.data[CONF_ETVOC_UNIT] = config_entry.data.get(CONF_ETVOC_UNIT, "index")

    async def async_update_data():
        """Fetch data from API endpoint."""
        # This is a placeholder. In a real scenario, you might
        # fetch data from an API or process local data here.
        return {}

    device_info = {
        "identifiers": {(DOMAIN, mac)},
        "name": name,
        "manufacturer": "Qingping",
        "model": model,
    }

    status_sensor = QingpingDeviceStatusSensor(coordinator, config_entry, mac, name, device_info)
    firmware_sensor = QingpingDeviceFirmwareSensor(coordinator, config_entry, mac, name, device_info)
    mac_sensor = QingpingDeviceMACSensor(coordinator, config_entry, mac, name, device_info)
    battery_state = QingpingDeviceBatteryStateSensor(coordinator, config_entry, mac, name, device_info)

    # Only create type_sensor for JSON devices (not TLV)
    if model in JSON_MODELS:
        type_sensor = QingpingDeviceTypeSensor(coordinator, config_entry, mac, name, device_info)
        sensors = [
            status_sensor,
            firmware_sensor,
            type_sensor,
            mac_sensor,
        ]
    else:
        # TLV devices - no type sensor
        sensors = [
            status_sensor,
            firmware_sensor,
            mac_sensor,
        ]

    #sensors.append(QingpingDeviceSensor(coordinator, config_entry, mac, name, SENSOR_BATTERY, "Battery", PERCENTAGE, SensorDeviceClass.BATTERY, SensorStateClass.MEASUREMENT, device_info))
    if model in ["CGS1", "CGS2", "CGDN1", "CGP22C", "CGP22W", "CGP23W"]:
        sensors.append(battery_state)
        battery_sensor = QingpingDeviceSensor(coordinator, config_entry, mac, name, SENSOR_BATTERY, "Battery", PERCENTAGE, SensorDeviceClass.BATTERY, SensorStateClass.MEASUREMENT, device_info)
        battery_sensor._attr_entity_category = EntityCategory.DIAGNOSTIC
        sensors.append(battery_sensor)
    sensors.append(QingpingDeviceSensor(coordinator, config_entry, mac, name, SENSOR_TEMPERATURE, "Temperature", native_temp_unit, SensorDeviceClass.TEMPERATURE, SensorStateClass.MEASUREMENT, device_info))
    sensors.append(QingpingDeviceSensor(coordinator, config_entry, mac, name, SENSOR_HUMIDITY, "Humidity", PERCENTAGE, SensorDeviceClass.HUMIDITY, SensorStateClass.MEASUREMENT, device_info))

    
    # Add CO2 for models that have it
    if model in ["CGS1", "CGS2", "CGDN1", "CGP22C", "CGR1W", "CGR1PW"]:
        sensors.append(QingpingDeviceSensor(coordinator, config_entry, mac, name, SENSOR_CO2, "CO2", PPM, SensorDeviceClass.CO2, SensorStateClass.MEASUREMENT, device_info))
    
    # Add PM sensors only for models that have them
    if model in ["CGS1", "CGS2", "CGDN1", "CGR1W", "CGR1PW"]:
        sensors.append(QingpingDeviceSensor(coordinator, config_entry, mac, name, SENSOR_PM10, "PM10", CONCENTRATION, SensorDeviceClass.PM10, SensorStateClass.MEASUREMENT, device_info))
        sensors.append(QingpingDeviceSensor(coordinator, config_entry, mac, name, SENSOR_PM25, "PM25", CONCENTRATION, SensorDeviceClass.PM25, SensorStateClass.MEASUREMENT, device_info))
        



    if model == "CGS1":
        sensors.append(QingpingDeviceSensor(coordinator, config_entry, mac, name, SENSOR_TVOC, "TVOC", PPB, SensorDeviceClass.VOLATILE_ORGANIC_COMPOUNDS_PARTS, SensorStateClass.MEASUREMENT, device_info))
    elif model == "CGS2":
        sensors.append(QingpingDeviceSensor(coordinator, config_entry, mac, name, SENSOR_ETVOC, "eTVOC", None, SensorDeviceClass.VOLATILE_ORGANIC_COMPOUNDS_PARTS, SensorStateClass.MEASUREMENT, device_info))
        sensors.append(QingpingDeviceSensor(coordinator, config_entry, mac, name, SENSOR_NOISE, "Noise", DB, SensorDeviceClass.SOUND_PRESSURE, SensorStateClass.MEASUREMENT, device_info))
    elif model == "CGP23W":  # NEW
        sensors.append(QingpingDeviceSensor(coordinator, config_entry, mac, name, SENSOR_PRESSURE, "Pressure", "kPa", SensorDeviceClass.PRESSURE, SensorStateClass.MEASUREMENT, device_info))
    elif model in ["CGR1W", "CGR1PW"]:  # NEW
        sensors.append(QingpingDeviceSensor(coordinator, config_entry, mac, name, SENSOR_LIGHT, "Light", "lx", SensorDeviceClass.ILLUMINANCE, SensorStateClass.MEASUREMENT, device_info))
        sensors.append(QingpingDeviceSensor(coordinator, config_entry, mac, name, SENSOR_TLV_ETVOC, "eTVOC", None, SensorDeviceClass.VOLATILE_ORGANIC_COMPOUNDS_PARTS, SensorStateClass.MEASUREMENT, device_info))
        sensors.append(QingpingDeviceSensor(coordinator, config_entry, mac, name, SENSOR_NOISE, "Noise", DB, SensorDeviceClass.SOUND_PRESSURE, SensorStateClass.MEASUREMENT, device_info))
    
    # Add signal strength for TLV devices
    if model in TLV_MODELS:
        signal_sensor = QingpingDeviceSensor(coordinator, config_entry, mac, name, SENSOR_SIGNAL_STRENGTH, "Signal Strength", "dBm", SensorDeviceClass.SIGNAL_STRENGTH, SensorStateClass.MEASUREMENT, device_info)
        signal_sensor._attr_entity_category = EntityCategory.DIAGNOSTIC
        sensors.append(signal_sensor)

    async_add_entities(sensors)

    # Store sensors in hass.data
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN].setdefault(config_entry.entry_id, {})
    hass.data[DOMAIN][config_entry.entry_id]["sensors"] = sensors
    
    # Send initial configuration for new TLV devices
    if model in TLV_MODELS:
        await _send_initial_tlv_config(hass, config_entry, mac, model)

    # HA time of the last real-time (type 12) sensor message for this device.
    live_state = {"last_realtime_rx": 0.0}

    @callback
    def message_received(message):
        """Handle new MQTT messages."""
        try:
            # Check if TLV binary format
            if is_tlv_format(message.payload):
                _handle_tlv_message(message)
                return
            
            # Otherwise handle as JSON
            payload = json.loads(message.payload)
            
            if not isinstance(payload, dict):
                _LOGGER.error("Payload is not a dictionary")
                return

            # Check message type first - type 28 (settings) messages don't include MAC
            message_type = payload.get("type")
            
            # For messages with MAC, verify it matches
            received_mac = payload.get("mac", "").replace(":", "").upper()
            expected_mac = mac.replace(":", "").upper()
            
            # Skip MAC check for messages without MAC (type 28, 13, 10, 17, etc.)
            # We're subscribed to this device's specific topic, so we know it's for us
            if received_mac and received_mac != expected_mac:
                _LOGGER.debug("Received message for a different device. Expected: %s, Got: %s", expected_mac, received_mac)
                return
            
            _LOGGER.debug("Processing MQTT message type %s for device %s", message_type, mac)
            
            # Update timestamp first - any message from device means it's online
            # Always use current system time, not device's timestamp which may be unreliable
            current_timestamp = int(time.time())
            if status_sensor.hass:
                status_sensor.update_timestamp(current_timestamp)

            firmware_version = payload.get("version")
            if firmware_version is not None:
                if firmware_sensor.hass:
                    firmware_sensor.update_version(firmware_version)

            device_type = payload.get("type")
            if device_type is not None:
                if type_sensor.hass:
                    type_sensor.update_type(device_type)

            mac_address = payload.get("mac")
            if mac_address is not None:
                if mac_sensor.hass:
                    mac_sensor.update_mac(mac_address)

            # Handle type 28 messages (device settings update) - Check BEFORE sensorData
            if message_type == 28 or message_type == "28":
                _LOGGER.info("Type 28 settings update received for device %s", mac)
                settings = payload.get("setting", {})
                if settings:
                    hass.async_create_task(_update_settings_from_device(hass, config_entry, settings, model))
                else:
                    _LOGGER.warning("Type 28 message has no settings dict")
                return  # Don't process as sensor data

            if message_type == 40 or message_type == "40":
                alarm_manager = hass.data[DOMAIN][config_entry.entry_id].get("alarm_manager")
                if alarm_manager:
                    alarm_manager.handle_message(payload)
                return

            sensor_data = payload.get("sensorData")
            if not isinstance(sensor_data, list) or not sensor_data:
                _LOGGER.debug("No valid sensorData in payload, possibly a config response or device just powered on")
                # Device is online, just waiting for sensor data
                return
            if message_type in [13, "13"]:
                _LOGGER.debug("Type 13 message ignored for device %s", mac)
                return

            if message_type in [17, "17"]:
                _LOGGER.info(
                    "Type 17 batch data received for %s: %d points",
                    mac, len(sensor_data),
                )
                update_interval = coordinator.data.get(
                    CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL
                )
                latest = _select_live_point_from_batch(
                    sensor_data,
                    current_timestamp,
                    live_state["last_realtime_rx"],
                    max(REALTIME_LIVE_WINDOW, 2 * int(update_interval or 0)),
                )
                if latest is None:
                    _LOGGER.debug(
                        "Type 17 batch for %s imported to statistics only; "
                        "live values come from real-time data",
                        mac,
                    )
                    latest = {}  # nothing below updates entity state
                battery_charging = None
                battery_status = None
                if SENSOR_BATTERY in latest:
                    battery_data = latest[SENSOR_BATTERY]
                    if isinstance(battery_data, dict):
                        battery_status = battery_data.get("status")
                        if battery_status is not None:
                            battery_charging = (battery_status == 1)

                if battery_status is not None and battery_state.hass:
                    battery_state.update_battery_state(battery_status)

                for sensor in sensors[5:]:
                    if not sensor.hass:
                        continue
                    if sensor._sensor_type in latest:
                        sensor.update_from_latest_data(latest[sensor._sensor_type])
                        if sensor._sensor_type == SENSOR_BATTERY and battery_charging is not None:
                            sensor.update_battery_charging(battery_charging)

                batch_points = []
                for item in sensor_data:
                    if not isinstance(item, dict):
                        continue
                    point = {}
                    ts = _json_point_timestamp(item)
                    if ts <= 0:
                        continue
                    for key in ["temperature", "humidity", "co2", "pm25", "pm10", "tvoc"]:
                        if key in item:
                            value = _reading_value(key, item[key], model)
                            if value is not None:
                                point[key] = value
                    if point:
                        point["timestamp"] = ts
                        batch_points.append(point)

                if batch_points:
                    sensor_map = {}
                    # The first point may be missing a filtered field.
                    sample = {key for point in batch_points for key in point}
                    if "temperature" in sample:
                        sensor_map["temperature"] = ("Temperature", "°C")
                    if "humidity" in sample:
                        sensor_map["humidity"] = ("Humidity", "%")
                    if "co2" in sample:
                        sensor_map["co2"] = ("CO2", "ppm")
                    if "pm25" in sample:
                        sensor_map["pm25"] = ("PM2.5", "µg/m³")
                    if "pm10" in sample:
                        sensor_map["pm10"] = ("PM10", "µg/m³")
                    if "tvoc" in sample:
                        sensor_map["tvoc"] = ("TVOC", "ppb")
                    if sensor_map:
                        hass.async_create_task(
                            _import_batch_statistics(
                                hass, mac, name, batch_points, sensor_map,
                            )
                        )
                        # Also write to InfluxDB with original timestamps
                        # Use sensor's actual unit as measurement name to match HA's InfluxDB format
                        entity_id_map = {
                            s._sensor_type: (s.entity_id, s._attr_native_unit_of_measurement or sensor_map[s._sensor_type][1])
                            for s in sensors[4:]
                            if hasattr(s, '_sensor_type') and s.entity_id and s._sensor_type in sensor_map
                        }
                        if entity_id_map:
                            hass.async_create_task(
                                _write_batch_to_influxdb(hass, batch_points, entity_id_map)
                            )

                if payload.get("need_ack") == 1:
                    ack_payload = json.dumps({"type": "17", "ack": 1})
                    ack_topic = f"{MQTT_TOPIC_PREFIX}/{mac}/down"
                    hass.async_create_task(
                        mqtt.async_publish(hass, ack_topic, ack_payload)
                    )
                    _LOGGER.info("Sent ACK for type 17 batch data to %s", mac)

                return

            # Type 12 and other standard sensor data
            live_state["last_realtime_rx"] = current_timestamp
            for data in sensor_data:
                if not isinstance(data, dict):
                    continue
                battery_charging = None
                battery_status = None
                if SENSOR_BATTERY in data:
                    battery_data = data[SENSOR_BATTERY]
                    if isinstance(battery_data, dict):
                        battery_status = battery_data.get("status")
                        if battery_status is not None:
                            battery_charging = (battery_status == 1)

                if battery_status is not None and battery_state.hass:
                    battery_state.update_battery_state(battery_status)

                for sensor in sensors[5:]:
                    if not sensor.hass:
                        continue
                    if sensor._sensor_type in data:
                        sensor.update_from_latest_data(data[sensor._sensor_type])
                        if sensor._sensor_type == SENSOR_BATTERY and battery_charging is not None:
                            sensor.update_battery_charging(battery_charging)

        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON in MQTT message: %s", message.payload)
        except Exception as e:
            _LOGGER.error("Error processing MQTT message: %s", str(e))

    def _handle_tlv_message(message):
        """Handle TLV binary format messages."""
        try:
            cmd = message.payload[2] if len(message.payload) > 2 else 0
            # Map CMD codes to descriptions for logging
            cmd_names = {
                0x31: "Historical Data (fw 2.x)",
                0x32: "Configuration",
                0x34: "Event Reporting",
                0x35: "Button Press",
                0x39: "Configuration Query",
                0x41: "Current Reading",
                0x42: "Historical Data",
                0x43: "Regular Data",
                0x47: "Server Config Push",
            }
            cmd_name = cmd_names.get(cmd, "Unknown")
            _LOGGER.debug(f"[TLV] Received CMD: 0x{cmd:02x} ({cmd_name})")

            decoded = tlv_decode(message.payload)
            if not decoded:
                return
            
            # Update status
            current_timestamp = int(time.time())
            if status_sensor.hass:
                status_sensor.update_timestamp(current_timestamp)
            
            # Update firmware
            if "version" in decoded and firmware_sensor.hass:
                firmware_sensor.update_version(decoded["version"])
            
            # Update MAC
            if mac_sensor.hass:
                mac_sensor.update_mac(mac)
            
            # Update battery state and auto-switch report mode
            if "batteryCharging" in decoded and battery_state.hass:
                new_charging_state = decoded["batteryCharging"]
                old_charging_state = battery_state._attr_native_value == "Charging"
                
                battery_state.update_battery_state(1 if new_charging_state else 0)
                
                # Auto-switch report mode if charging state changed
                if new_charging_state != old_charging_state:
                    _LOGGER.info(f"[{mac}] Battery charging state changed: {old_charging_state} -> {new_charging_state}")
                    asyncio.create_task(
                        _auto_switch_report_mode_on_battery_state(
                            hass, config_entry, mac, new_charging_state, model
                        )
                    )
            
            # Process sensor data
            sensor_data = decoded.get("sensorData", [])
            if not sensor_data:
                return
            
            # IMPORTANT: Prioritize current data based on CMD type
            # CMD 0x41 = current reading (use first/only entry)
            # CMD 0x42 = historical data (fw <=1.x, use LAST entry which is most recent)
            # CMD 0x31 = historical data (fw >=2.x, same format as 0x42)
            # CMD 0x43 = real-time data (use first/only entry)
            if cmd in (0x42, 0x31) and isinstance(sensor_data, list) and len(sensor_data) > 1:
                data = sensor_data[-1]
                _LOGGER.info(
                    f"[TLV] CMD 0x{cmd:02x}: {len(sensor_data)} history points, "
                    f"importing to statistics, using latest for entity state"
                )
                sensor_map = {}
                batch_points = []
                for item in sensor_data:
                    point = {}
                    for key in ("temperature", "humidity", "co2", "pressure"):
                        if key in item:
                            value = _reading_value(key, item[key], model)
                            if value is not None:
                                point[key] = value
                    if point and item.get("timestamp", 0) > 0:
                        point["timestamp"] = item["timestamp"]
                        batch_points.append(point)
                sample = {key for point in batch_points for key in point}
                if "temperature" in sample:
                    sensor_map["temperature"] = ("Temperature", "°C")
                if "humidity" in sample:
                    sensor_map["humidity"] = ("Humidity", "%")
                if "co2" in sample:
                    sensor_map["co2"] = ("CO2", "ppm")
                if "pressure" in sample:
                    sensor_map["pressure"] = ("Pressure", "kPa")
                if sensor_map:
                    hass.async_create_task(
                        _import_batch_statistics(
                            hass, mac, name, batch_points, sensor_map
                        )
                    )
                    # Also write to InfluxDB with original timestamps
                    # Use sensor's actual unit as measurement name to match HA's InfluxDB format
                    _tlv_sensors = sensors[3:] if model in ["CGR1W", "CGR1PW"] else sensors[4:]
                    entity_id_map = {
                        s._sensor_type: (s.entity_id, s._attr_native_unit_of_measurement or sensor_map[s._sensor_type][1])
                        for s in _tlv_sensors
                        if hasattr(s, '_sensor_type') and s.entity_id and s._sensor_type in sensor_map
                    }
                    if entity_id_map:
                        hass.async_create_task(
                            _write_batch_to_influxdb(hass, batch_points, entity_id_map)
                        )
            else:
                data = sensor_data[0] if isinstance(sensor_data, list) else sensor_data
            if model in ["CGR1W", "CGR1PW"]:
                all_sensors = sensors[3:]
            else:
                all_sensors = sensors[4:]
            # Update sensors
            for sensor in all_sensors:
                if not sensor.hass:
                    continue
                
                value = None
                if sensor._sensor_type == SENSOR_TEMPERATURE and "temperature" in data:
                    value = data["temperature"]
                elif sensor._sensor_type == SENSOR_HUMIDITY and "humidity" in data:
                    value = data["humidity"]
                elif sensor._sensor_type == SENSOR_CO2 and "co2" in data:
                    value = data["co2"]
                elif sensor._sensor_type == SENSOR_PM25 and "pm25" in data:
                    value = data["pm25"]
                elif sensor._sensor_type == SENSOR_PM10 and "pm10" in data:
                    value = data["pm10"]
                elif sensor._sensor_type == SENSOR_TVOC and "tvoc" in data:
                    value = data["tvoc"]
                elif sensor._sensor_type == SENSOR_TLV_ETVOC and "tvoc" in data:
                    value = data["tvoc"]
                elif sensor._sensor_type == SENSOR_NOISE and "noise" in data:
                    value = data["noise"]
                elif sensor._sensor_type == SENSOR_LIGHT and "light" in data:
                    value = data["light"]
                elif sensor._sensor_type == SENSOR_PRESSURE and "pressure" in data:
                    value = data["pressure"]
                elif sensor._sensor_type == SENSOR_BATTERY:
                    # Battery can be in decoded (top level) or data (sensorData)
                    if "battery" in decoded:
                        value = decoded["battery"]
                    elif "battery" in data:
                        value = data["battery"]
                    if decoded.get("batteryCharging") or data.get("batteryCharging"):
                        sensor.update_battery_charging(True)
                elif sensor._sensor_type == SENSOR_SIGNAL_STRENGTH:
                    # Signal can be signalStrength (top) or rssi (sensorData)
                    if "signalStrength" in decoded:
                        value = decoded["signalStrength"]
                        if value >= 128:
                            value -= 256
                    elif "rssi" in data:
                        value = data["rssi"]
                
                # Reuse existing unavailable/recovery handling for CO2 errors.
                if (
                    sensor._sensor_type == SENSOR_CO2
                    and _is_co2_error(model, data)
                ):
                    sensor.set_unavailable()
                elif value is not None:
                    sensor.update_from_latest_data(value)
        
        except Exception as e:
            _LOGGER.error("Error processing TLV message: %s", str(e))

    await mqtt.async_subscribe(
        hass, f"{MQTT_TOPIC_PREFIX}/{mac}/up", message_received, 1, encoding=None
    )
    _LOGGER.info("Subscribed to MQTT topic: %s/%s/up", MQTT_TOPIC_PREFIX, mac)

    alarm_manager = hass.data[DOMAIN][config_entry.entry_id].get("alarm_manager")
    if alarm_manager:
        await alarm_manager.async_request()

    # Set up timer for periodic publishing
    async def publish_config_wrapper(*args):
        if await ensure_mqtt_connected(hass):
            # Find first sensor with publish_config method
            for sensor in sensors:
                if isinstance(sensor, QingpingDeviceSensor) and hasattr(sensor, 'publish_config'):
                    await sensor.publish_config()
                    break
        else:
            _LOGGER.error("Failed to connect to MQTT for periodic config publish")

    hass.data[DOMAIN][config_entry.entry_id]["remove_timer"] = async_track_time_interval(
        hass, publish_config_wrapper, timedelta(seconds=int(DEFAULT_DURATION))
    )

    # Publish config immediately upon setup with a delay to ensure entities are ready
    async def delayed_publish():
        await asyncio.sleep(2)  # Wait 2 seconds for entities to be fully added
        if await ensure_mqtt_connected(hass):
            await publish_config_wrapper()
        else:
            _LOGGER.error("Failed to connect to MQTT for initial config publish")
    
    asyncio.create_task(delayed_publish())

class QingpingDeviceStatusSensor(CoordinatorEntity, SensorEntity):
    """Representation of a Qingping Device status sensor."""

    def __init__(self, coordinator, config_entry, mac, name, device_info):
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._mac = mac
        self._attr_name = f"{name} Status"
        self._attr_unique_id = f"{mac}_status"
        self._attr_device_info = device_info
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_native_value = "offline"
        self._last_timestamp = 0
        self._last_status = "online"

    @callback
    def update_timestamp(self, timestamp):
        """Update the last received timestamp."""
        old_timestamp = self._last_timestamp
        self._last_timestamp = int(timestamp)
        old_status = self._attr_native_value
        if old_timestamp == 0 or old_status == "offline":
            _LOGGER.info("Device %s came online (timestamp: %s)", self._mac, timestamp)
        self._update_status()
        # Log if status changed unexpectedly
        if old_status == "online" and self._attr_native_value == "offline":
            _LOGGER.error("Device %s immediately went offline after timestamp update! old_ts=%s, new_ts=%s, current_time=%s", 
                         self._mac, old_timestamp, self._last_timestamp, int(time.time()))

    @callback
    def _update_status(self):
        """Update the status based on the last timestamp."""
        if not self.hass:
            return
        
        # Get model and report mode to determine timeout
        model = self._config_entry.data.get(CONF_MODEL, "CGS1")
        
        # Determine timeout based on device type and mode
        if model in TLV_MODELS:
            report_mode = self.coordinator.data.get(CONF_REPORT_MODE, REPORT_MODE_HISTORIC)
            if report_mode == REPORT_MODE_REALTIME:
                timeout = OFFLINE_TIMEOUT_REALTIME
            else:
                timeout = self._config_entry.options.get(
                    CONF_OFFLINE_TIMEOUT_MINUTES, DEFAULT_OFFLINE_TIMEOUT_MINUTES
                ) * 60
        else:
            # JSON devices: use configurable timeout
            timeout = self._config_entry.options.get(
                CONF_OFFLINE_TIMEOUT_MINUTES, DEFAULT_OFFLINE_TIMEOUT_MINUTES
            ) * 60
        
        current_time = int(time.time())
        time_since_last_msg = current_time - self._last_timestamp
        new_status = "online" if time_since_last_msg <= timeout else "offline"
        
        if self._attr_native_value != new_status:
            old_status = self._attr_native_value
            self._attr_native_value = new_status
            if self.entity_id:
                self.async_write_ha_state()
            _LOGGER.info(
                "Device %s status: %s -> %s | time_since=%ds timeout=%ds | "
                "model=%s report_mode=%s options=%s last_ts=%s",
                self._mac, old_status, new_status, time_since_last_msg, timeout,
                model, report_mode if model in TLV_MODELS else "N/A",
                dict(self._config_entry.options), self._last_timestamp,
            )

            # Update other sensors' availability
            if DOMAIN in self.hass.data and self._config_entry.entry_id in self.hass.data[DOMAIN]:
                sensors = self.hass.data[DOMAIN][self._config_entry.entry_id].get("sensors", [])
                for sensor in sensors:
                    if isinstance(sensor, QingpingDeviceSensor) and sensor.hass and sensor.entity_id:
                        sensor.async_write_ha_state()

            # Call publish_config when status changes from offline to online
            if self._last_status == "offline" and new_status == "online":
                _LOGGER.info("Device %s recovered from offline, publishing config", self._mac)
                asyncio.create_task(self._publish_config_on_status_change())

            self._last_status = new_status

    async def _publish_config_on_status_change(self):
        """Publish config when status changes from offline to online."""
        if not self.hass:
            return
        # Add a small delay to let the device fully come online
        await asyncio.sleep(2)
        sensors = self.hass.data[DOMAIN][self._config_entry.entry_id].get("sensors", [])
        for sensor in sensors:
            if isinstance(sensor, QingpingDeviceSensor):
                await sensor.publish_config()
                break  # We only need to call it once                

    async def async_added_to_hass(self):
        """Set up a timer to regularly update the status."""
        await super().async_added_to_hass()
        self._check_count = 0

        # Immediately check if we should be online based on recent activity
        self._update_status()

        async def update_status(*_):
            self._check_count += 1
            # Log every 5th check (every 5 minutes) for debugging
            if self._check_count % 5 == 0:
                model = self._config_entry.data.get(CONF_MODEL, "CGS1")
                _LOGGER.info(
                    "[periodic] %s: status=%s last_ts=%s age=%ds options=%s model=%s",
                    self._mac, self._attr_native_value, self._last_timestamp,
                    int(time.time()) - self._last_timestamp,
                    dict(self._config_entry.options), model,
                )
            self._update_status()

        self.async_on_remove(async_track_time_interval(
            self.hass, update_status, timedelta(seconds=60)
        ))

class QingpingDeviceFirmwareSensor(CoordinatorEntity, SensorEntity):
    """Representation of a Qingping Device firmware sensor."""

    def __init__(self, coordinator, config_entry, mac, name, device_info):
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._mac = mac
        self._attr_name = f"{name} Firmware"
        self._attr_unique_id = f"{mac}_firmware"
        self._attr_device_info = device_info
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_native_value = None

    @callback
    def update_version(self, version):
        """Update the firmware version."""
        self._attr_native_value = version
        self.async_write_ha_state()

class QingpingDeviceMACSensor(CoordinatorEntity, SensorEntity):
    """Representation of a Qingping Device mac sensor."""

    def __init__(self, coordinator, config_entry, mac, name, device_info):
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._mac = mac
        self._attr_name = f"{name} MAC Address"
        self._attr_unique_id = f"{mac}_mac"
        self._attr_device_info = device_info
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_native_value = None

    @callback
    def update_mac(self, mac):
        """Update the mac address."""
        self._attr_native_value = mac
        self.async_write_ha_state()

class QingpingDeviceBatteryStateSensor(CoordinatorEntity, SensorEntity):
    """Representation of a Qingping Device battery state sensor."""

    def __init__(self, coordinator, config_entry, mac, name, device_info):
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._mac = mac
        self._attr_name = f"{name} Battery State"
        self._attr_unique_id = f"{mac}_battery_state"
        self._attr_device_info = device_info
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_native_value = "Discharging"

    @callback
    def update_battery_state(self, status):
        """Update the battery state."""
        self._previous_charging_state = (self._attr_native_value == "Charging")
        
        if status == 1:
            self._attr_native_value = "Charging"
        elif status == 2:
            self._attr_native_value = "Fully Charged"
        elif status == 0:
            self._attr_native_value = "Discharging"
        else:
            self._attr_native_value = "Unknown"
        self.async_write_ha_state()

class QingpingDeviceTypeSensor(CoordinatorEntity, SensorEntity):
    """Representation of a Qingping Device type sensor."""

    def __init__(self, coordinator, config_entry, mac, name, device_info):
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._mac = mac
        self._attr_name = f"{name} Report Type"
        self._attr_unique_id = f"{mac}_report_type"
        self._attr_device_info = device_info
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_native_value = None
        self._attr_force_update = False
        self._attr_entity_registry_enabled_default = False

    @callback
    def update_type(self, device_type):
        """Update the device type."""
        self._attr_native_value = device_type
        self.async_write_ha_state()


def _get_voc_device_class(unit: str) -> SensorDeviceClass:
    """Get appropriate device class for VOC sensor based on unit."""
    if unit == "index":
        return SensorDeviceClass.AQI  # Air Quality Index
    elif unit in ["ppb", "ppm"]:
        return SensorDeviceClass.VOLATILE_ORGANIC_COMPOUNDS_PARTS
    elif unit == "mg/m³":
        return SensorDeviceClass.VOLATILE_ORGANIC_COMPOUNDS
    else:
        return SensorDeviceClass.VOLATILE_ORGANIC_COMPOUNDS_PARTS  # default


class QingpingDeviceSensor(CoordinatorEntity, SensorEntity):
    """Representation of a Qingping Device sensor."""

    def __init__(self, coordinator, config_entry, mac, name, sensor_type, cln_name, unit, device_class, state_class, device_info):
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._mac = mac
        self._sensor_type = sensor_type
        self._attr_name = f"{name} {cln_name}"
        self._attr_unique_id = f"{mac}_{sensor_type}"
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        self._attr_state_class = state_class
        self._attr_device_info = device_info
        self._battery_charging = False
        self._is_unavailable = False

    @callback
    def update_from_latest_data(self, value):
        """Update the sensor with the latest data."""
        model = self._config_entry.data[CONF_MODEL]
        value = _reading_value(self._sensor_type, value, model)
        if value is None:
            self.set_unavailable()
            return
        try:
            if self._sensor_type == SENSOR_TEMPERATURE:
                temp_celsius = float(value)
                if self._attr_native_unit_of_measurement == UnitOfTemperature.FAHRENHEIT:
                    # Convert to Fahrenheit
                    temp_fahrenheit = (temp_celsius * 9/5) + 32
                    self._attr_native_value = round(float(temp_fahrenheit), 1)
                else:
                    self._attr_native_value = round(float(temp_celsius), 1)
            elif self._sensor_type == SENSOR_HUMIDITY:
                self._attr_native_value = round(float(value), 1)
            elif self._sensor_type == SENSOR_PRESSURE:
                self._attr_native_value = round(float(value), 2)
            elif self._sensor_type == SENSOR_TLV_ETVOC or self._sensor_type == SENSOR_TVOC:
                if model == "CGS1":
                    # CGS1 JSON device - uses TVOC with ppb/ppm/mg/m³
                    tvoc_unit = self.coordinator.data.get(CONF_TVOC_UNIT, "ppb")
                    if tvoc_unit and tvoc_unit != self._attr_native_unit_of_measurement:
                        old_unit = self._attr_native_unit_of_measurement
                        current_value = self._attr_native_value 
                    if tvoc_unit is None or tvoc_unit == "":
                        tvoc_unit = "ppb"
                    tvoc_value = int(value)
                    if tvoc_unit == "ppm":
                        tvoc_value /= 1000
                    elif tvoc_unit == "mg/m³":
                        tvoc_value /= 218.77
                    self._attr_native_value = round(tvoc_value, 3)
                    self._attr_native_unit_of_measurement = tvoc_unit
                    self._attr_device_class = _get_voc_device_class(tvoc_unit)
                else:
                    # TLV devices ("CGR1W", "CGR1PW") - uses eTVOC with index/ppb/mg/m³
                    etvoc_unit = self.coordinator.data.get(CONF_ETVOC_UNIT, "index")
                    if etvoc_unit and etvoc_unit != self._attr_native_unit_of_measurement:
                        old_unit = self._attr_native_unit_of_measurement
                        current_value = self._attr_native_value                         
                    etvoc_value = int(value)
                    if etvoc_unit == "ppb":
                        # Convert VOC index to ppb
                        etvoc_value = (math.log(501-etvoc_value) - 6.24) * -2215.4
                        etvoc_value = int(round(float(etvoc_value), 0))
                    elif etvoc_unit == "mg/m³":
                        # Convert VOC index to mg/m³
                        etvoc_value = (math.log(501-etvoc_value) - 6.24) * -2215.4
                        etvoc_value = (etvoc_value*4.5*10 + 5) / 10 / 1000
                        etvoc_value = round(etvoc_value, 3)
                    self._attr_native_value = etvoc_value
                    # Set unit to None if "index" is selected (no unit), otherwise use the unit
                    self._attr_native_unit_of_measurement = None if etvoc_unit == "index" else etvoc_unit
                    self._attr_device_class = _get_voc_device_class(etvoc_unit)
            elif self._sensor_type == SENSOR_ETVOC:
                etvoc_unit = self.coordinator.data.get(CONF_ETVOC_UNIT, "index")
                if etvoc_unit and etvoc_unit != self._attr_native_unit_of_measurement:
                    old_unit = self._attr_native_unit_of_measurement
                    current_value = self._attr_native_value
                etvoc_value = int(value)
                if etvoc_unit == "ppb":
                    # Convert VOC index to ppb (this is an approximate conversion)
                    #etvoc_value = (etvoc_value * 5) + 35
                    etvoc_value = (math.log(501-etvoc_value) - 6.24) * -2215.4
                    etvoc_value = int(round(float(etvoc_value), 0))
                elif etvoc_unit == "mg/m³":
                    # Convert VOC index to mg/m³ (this is an approximate conversion)
                    etvoc_value = (math.log(501-etvoc_value) - 6.24) * -2215.4
                    etvoc_value = (etvoc_value*4.5*10 + 5) / 10 / 1000
                    if model == "CGS2":
                        lower, upper = _CGS2_ETVOC_MG_M3
                        if not lower <= etvoc_value <= upper:
                            self.set_unavailable()
                            return
                    etvoc_value = round(etvoc_value, 3)
                self._attr_native_value = etvoc_value
                # Set unit to None if "index" is selected (no unit), otherwise use the unit
                self._attr_native_unit_of_measurement = None if etvoc_unit == "index" else etvoc_unit
                self._attr_device_class = _get_voc_device_class(etvoc_unit)
            else:
                self._attr_native_value = int(value)
            self._is_unavailable = False
            self.async_write_ha_state()
        except ValueError:
            _LOGGER.error("Invalid value received for %s: %s", self._sensor_type, value)

    @callback
    def update_battery_charging(self, is_charging):
        """Update the battery charging state."""
        if self._sensor_type == SENSOR_BATTERY:
            self._battery_charging = is_charging
            self.async_write_ha_state()

    @callback
    def set_unavailable(self):
        """Set sensor as unavailable."""
        self._is_unavailable = True
        self._attr_native_value = None
        self.async_write_ha_state()

    @property
    def icon(self):
        """Return the icon of the sensor."""
        if self._sensor_type == SENSOR_BATTERY:
            if self._battery_charging:
                return "mdi:battery-charging"
            elif self._attr_native_value is not None:
                battery_level = int(self._attr_native_value)
                if battery_level <= 10:
                    return "mdi:battery-10"
                elif battery_level <= 20:
                    return "mdi:battery-20"
                elif battery_level <= 30:
                    return "mdi:battery-30"
                elif battery_level <= 40:
                    return "mdi:battery-40"
                elif battery_level <= 50:
                    return "mdi:battery-50"
                elif battery_level <= 60:
                    return "mdi:battery-60"
                elif battery_level <= 70:
                    return "mdi:battery-70"
                elif battery_level <= 80:
                    return "mdi:battery-80"
                elif battery_level <= 90:
                    return "mdi:battery-90"
                else:
                    return "mdi:battery"
        return super().icon

    async def publish_config(self):
        """Publish configuration message to MQTT."""
        # Check if entity has been added to hass yet
        if not self.hass:
            _LOGGER.debug(f"[{self._mac}] Sensor not yet added to hass, skipping config publish")
            return
            
        update_interval = self.coordinator.data.get(CONF_UPDATE_INTERVAL, 15)
        topic = f"{MQTT_TOPIC_PREFIX}/{self._mac}/down"
        
        # Check if TLV device
        model = self._config_entry.data.get(CONF_MODEL, "CGS1")
        if model in TLV_MODELS:
            # Use TLV binary format (CMD 0x32)
            # TLV devices use report mode instead of numeric interval
            report_mode = self._config_entry.data.get(CONF_REPORT_MODE, REPORT_MODE_HISTORIC)
            
            packets = {}
            
            if report_mode == REPORT_MODE_REALTIME:
                # Real-time mode: Enable real-time for 6 hours
                packets[0x42] = int_to_bytes_little_endian(21600, 2)
                _LOGGER.info(f"[{self._mac}] TLV config: REAL-TIME mode (fast updates, drains battery)")
            else:
                # Historic mode: Disable real-time
                packets[0x42] = int_to_bytes_little_endian(0, 2)
                _LOGGER.info(f"[{self._mac}] TLV config: HISTORIC mode (slow updates, saves battery)")
            
            payload = tlv_encode(0x32, packets)
        else:
            # Use JSON format for old devices (CGS1, CGS2, CGDN1)
            payload = json.dumps({
                ATTR_TYPE: DEFAULT_TYPE,
                ATTR_UP_ITVL: f"{int(update_interval)}",
                ATTR_DURATION: DEFAULT_DURATION
            })

        for attempt in range(MQTT_PUBLISH_RETRY_LIMIT):
            if not await ensure_mqtt_connected(self.hass):
                _LOGGER.error("MQTT is not connected")
                return
            try:
                await mqtt.async_publish(self.hass, topic, payload)
                _LOGGER.info(f"Published config to {topic}")
                return
            except HomeAssistantError as err:
                _LOGGER.warning(f"Failed to publish config (attempt {attempt + 1}): {err}")
                if attempt < MQTT_PUBLISH_RETRY_LIMIT - 1:
                    await asyncio.sleep(MQTT_PUBLISH_RETRY_DELAY)
                else:
                    _LOGGER.error(f"Failed to publish config after {MQTT_PUBLISH_RETRY_LIMIT} attempts")

    @property
    def available(self) -> bool:
        """Return True if entity is available."""
        if not self.hass:
            return False
        sensors = self.hass.data.get(DOMAIN, {}).get(self._config_entry.entry_id, {}).get("sensors", [])
        status_sensor = next((sensor for sensor in sensors if isinstance(sensor, QingpingDeviceStatusSensor)), None)
        is_online = status_sensor.native_value == "online" if status_sensor else False
        
        return is_online and not self._is_unavailable

    async def async_added_to_hass(self) -> None:
        """Run when entity about to be added to hass."""
        await super().async_added_to_hass()

    async def async_will_remove_from_hass(self) -> None:
        """Clean up the timer when entity is removed."""
        if self.hass and self._config_entry.entry_id in self.hass.data.get(DOMAIN, {}):
            remove_timer = self.hass.data[DOMAIN][self._config_entry.entry_id].get("remove_timer")
            if remove_timer:
                remove_timer()
        await super().async_will_remove_from_hass()
