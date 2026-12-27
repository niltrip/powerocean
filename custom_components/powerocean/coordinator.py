"""
coordinator.py: Home Assistant DataUpdateCoordinator for PowerOcean.

This module defines `PowerOceanCoordinator`, a subclass of
`DataUpdateCoordinator` that periodically fetches live data from
EcoFlow devices using `HAEcoflowApi` and parses them with `parse()`.

It handles:
- Login during the first refresh (`_async_setup`)
- Automatic periodic updates
- A new login when the EcoFlow cloud rejects the current token
- Mapping API errors to `UpdateFailed` / `ConfigEntryAuthFailed`
- Building the endpoints, extended by datapoints that appear later
- Optional MQTT connection: firmware, settings and live power values

Usage:
  coordinator = PowerOceanCoordinator(hass, entry, api)
  await coordinator.async_config_entry_first_refresh()
"""

import asyncio
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_FRIENDLY_NAME, CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import AuthenticationError, EcoflowApiError, EcoflowConnectionError
from .const import (
    CONF_LIVE_POWER,
    DEFAULT_NAME,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    LOGGER,
)
from .devices import PowerOceanModel
from .ecoflow import HAEcoflowApi
from .flows import energy_flows
from .models import PowerOceanEndPoint
from .mqtt import (
    CHARGE_TASK_TYPE,
    ENERGY_STREAM_STRINGS,
    MINUTES_PER_DAY,
    MODULE_EMS,
    MODULE_METER,
    PREHEAT_TYPE,
    ChargeTask,
    ModuleVersion,
    MqttCallbacks,
    PowerOceanMqtt,
    PreheatTask,
    new_seq,
    valid_time_table,
)
from .parse import parse

if TYPE_CHECKING:
    from .errors import ActiveError

type PowerOceanConfigEntry = ConfigEntry[PowerOceanCoordinator]

# How often the module firmware is asked for again (it also comes after
# every reconnect, e.g. after a firmware update)
MQTT_REFRESH_INTERVAL = timedelta(hours=6)
# How long to wait before connecting again after the MQTT start failed, e.g.
# because the cloud was not reachable right after a restart
MQTT_RETRY_DELAY = timedelta(minutes=5)
# How often the energy stream is asked for (option live power); the system
# sends it for ~25 s after each request
ENERGY_STREAM_INTERVAL = timedelta(seconds=20)
# How long the power values of the energy stream win over the HTTP response,
# which shows older values
ENERGY_STREAM_HOLD = timedelta(seconds=30)
# How long the MPPT values (PV strings, solar power, flows) of the heartbeat
# are kept while it comes without them: since firmware 3.0.21 the PowerOcean
# Plus sends it with and without them in turn (issue #210)
MPPT_HOLD = timedelta(minutes=5)
# How long the last values are kept while the cloud cannot be reached, on
# top of one scan interval: a single failed request (about 30 s, issue #232)
# must not make every entity unavailable, a real outage still shows
CONNECTION_HOLD = timedelta(seconds=60)
# Part of the unique_id of all values read from mpptHeartBeat
MPPT_REPORT = "_mpptHeartBeat_"
# How long a command may wait for the acknowledgement of the system
COMMAND_TIMEOUT = 10
# Sent together with the backup reserve: datapoint -> reports it is read from.
# Not from the values directly under "data": those can be 0 while the
# report holds the setting.
SOC_LIMITS = {
    "sysBatChgUpLimit": ("_EMS_CHANGE_REPORT",),
    "sysBatDsgDownLimit": ("_EMS_CHANGE_REPORT",),
    # The PowerOcean Plus has no parameter change report; it holds devSoc in
    # the EMS change report (issue #196)
    "devSoc": ("_EMS_PARAM_CHANGE_REPORT", "_EMS_CHANGE_REPORT"),
}
# Charge limit 96/112 sends along when the system reports none: the PowerOcean
# Plus (issue #196) and some PowerOcean (issue #227) report none, the app sent
# 100 to the Plus; every system that reports one reports 100
DEFAULT_CHARGE_LIMIT = 100
# The PowerOcean Plus reports no sysZone that 96/138 sends along: the app sent
# 4, the UTC offset of the phone (UTC+1) in quarter hours (issue #196). For
# these models it is taken from the time zone of Home Assistant.
ZONE_FROM_TIME_ZONE = frozenset({PowerOceanModel.POWEROCEAN_PLUS})
# Length of a step of sysZone
ZONE_STEP = timedelta(minutes=15)
# Settings only known from the MQTT reports (EMS parameter change report)
MQTT_SETTINGS = ("batterySaveMode", "sysZone")
# How long a setting the system confirmed via MQTT wins over the HTTP
# response: the cloud shows a change only 20-60 s later
SETTING_HOLD = timedelta(minutes=2)
# Power of a charging window, as the app offers it: in steps of 100 W, from
# 100 W per battery pack up to the maximum input power the system reports
# (issue #213: PowerOcean Plus with 15 kW, app 200-15000 W with two packs).
# Until the system reports it, the maximum by model from the first characters
# of the serial number, which is also the upper bound.
CHARGE_POWER_STEP = 100
CHARGE_POWER_MAX = {
    "HJ31": 10000,
    "HJ35": 6000,
    "HJ36": 8000,
    "HJ37": 12000,
    "HJ3": 10000,
    "J32": 6000,
    "R37": 29900,
}
CHARGE_POWER_MAX_DEFAULT = 10000

# Parser errors caused by unexpected API payloads
PARSE_ERRORS = (KeyError, IndexError, TypeError, ValueError, AttributeError)


class PowerOceanCoordinator(DataUpdateCoordinator[dict[str, float | int | str]]):
    """Coordinate periodic fetching and parsing of PowerOcean sensor values."""

    config_entry: PowerOceanConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: PowerOceanConfigEntry,
        api: HAEcoflowApi,
    ) -> None:
        """Initialize the PowerOcean data update coordinator."""
        super().__init__(
            hass,
            LOGGER,
            config_entry=config_entry,
            name="PowerOcean",
            update_interval=timedelta(
                seconds=config_entry.options.get(
                    CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
                )
            ),
        )
        self.api = api
        # Grows with every new datapoint, read by the platforms
        self.endpoints: dict[str, PowerOceanEndPoint] = {}
        # Last raw API response, for diagnostics
        self.last_response: dict[str, Any] | None = None
        # Active errors, by unique_id of the error count sensor
        self.active_errors: dict[str, list[ActiveError]] = {}
        # Firmware version, by serial number of the device
        self.firmware: dict[str, str] = {}
        self._http_firmware: dict[str, str] = {}
        # Optional MQTT connection (option "mqtt"): firmware of the modules
        self.mqtt: PowerOceanMqtt | None = None
        self.modules: dict[int, ModuleVersion] = {}
        self._mqtt_firmware: dict[str, str] = {}
        self._mqtt_refresh_unsub: Callable[[], None] | None = None
        # Next attempt to start MQTT after a failed start
        self._mqtt_retry_unsub: Callable[[], None] | None = None
        self._mqtt_retrying = False
        # Charge limit, backup reserve and devSoc (see SOC_LIMITS)
        self.soc_limits: dict[str, int] = {}
        # Battery save mode and sysZone (see MQTT_SETTINGS)
        self.mqtt_settings: dict[str, int] = {}
        # Settings confirmed via MQTT the HTTP response may not show yet:
        # name -> (value, time of the confirmation)
        self._recent_settings: dict[str, tuple[int, datetime]] = {}
        # Battery preheating from the HTTP response, and the one set via MQTT
        # while the cloud does not show it yet (as _recent_settings)
        self.preheat: PreheatTask | None = None
        self._recent_preheat: tuple[PreheatTask, datetime] | None = None
        # Charging windows of the app by taskIndex, and those set via MQTT
        # while the cloud does not show them yet (issue #213)
        self.charge_tasks: dict[int, ChargeTask] = {}
        # Reported maximum input power in W and number of battery packs
        self._max_input_power: float | None = None
        self._battery_packs: int | None = None
        self._recent_charge_tasks: dict[int, tuple[ChargeTask, datetime]] = {}
        # Option live power: values of the last energy stream report, by
        # unique_id, and when it came
        self._energy_stream_unsub: Callable[[], None] | None = None
        self._stream_values: dict[str, float | int] = {}
        self._stream_time: datetime | None = None
        # Last MPPT values of the heartbeat and when they came, by unique_id
        self._mppt_values: dict[str, tuple[float | int | str, datetime]] = {}
        # Commands waiting for their acknowledgement, by seq
        self._pending_acks: dict[int, asyncio.Future[None]] = {}
        # Time of the last successful update, for CONNECTION_HOLD
        self._last_success: datetime | None = None

    async def _async_setup(self) -> None:
        """Log in once before the first refresh."""
        try:
            await self._async_authorize()
        except EcoflowApiError as err:
            # Setup is tried again later
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
                translation_placeholders={"error": str(err)},
            ) from err

    async def _async_update_data(self) -> dict[str, float | int | str]:
        """Fetch and parse the live data, adding endpoints for new datapoints."""
        response = await self._async_fetch()
        if response is None:
            # Cloud briefly not reachable: keep the last values (issue #232)
            return self.data
        self.last_response = response

        try:
            result = parse(response, self.api.sn, self.api.variant)
            # A device that was offline at startup brings its datapoints later
            for unique_id, datapoint in result.first().items():
                if unique_id not in self.endpoints:
                    self.endpoints[unique_id] = PowerOceanEndPoint.from_datapoint(
                        datapoint, result.firmware.get(datapoint.device.sn)
                    )
        except PARSE_ERRORS as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="unexpected_response",
                translation_placeholders={"error": repr(err)},
            ) from err

        self.active_errors = result.active_errors
        self.soc_limits = soc_limits_of(response)
        self.soc_limits.setdefault("sysBatChgUpLimit", DEFAULT_CHARGE_LIMIT)
        self.preheat = self._held_preheat(preheat_of(response))
        self.charge_tasks = self._held_charge_tasks(charge_tasks_of(response))
        # Kept while a response lacks them (e.g. incomplete, issue #210)
        max_input, packs = charge_power_inputs_of(response)
        self._max_input_power = max_input or self._max_input_power
        self._battery_packs = packs or self._battery_packs
        self._update_firmware(result.firmware)
        values = result.values()
        self._hold_recent_settings(values)
        self._hold_mppt(values)
        self._hold_energy_stream(values)
        self._last_success = dt_util.utcnow()
        return values

    def _hold_mppt(self, values: dict[str, float | int | str]) -> None:
        """Keep recent MPPT values the response lacks (issue #210)."""
        now = dt_util.utcnow()
        for unique_id, value in values.items():
            if MPPT_REPORT in unique_id:
                self._mppt_values[unique_id] = (value, now)
        for unique_id, (value, since) in list(self._mppt_values.items()):
            if now - since > MPPT_HOLD:
                del self._mppt_values[unique_id]
            elif unique_id not in values:
                values[unique_id] = value

    def _hold_recent_settings(self, values: dict[str, float | int | str]) -> None:
        """
        Keep settings confirmed via MQTT the HTTP response does not show yet.

        Otherwise a slider jumps back after a change, and the next command
        for the SOC_LIMITS would send the old values along again.
        """
        now = dt_util.utcnow()
        for name, (value, since) in list(self._recent_settings.items()):
            keys = self.setting_keys(name, values)
            if name in SOC_LIMITS:
                reported = self.soc_limits.get(name)
            else:
                reported = values.get(keys[0]) if keys else None
            if reported == value or now - since > SETTING_HOLD:
                del self._recent_settings[name]
                continue
            if name in SOC_LIMITS:
                self.soc_limits[name] = value
            for key in keys:
                values[key] = value

    def _held_preheat(self, reported: PreheatTask | None) -> PreheatTask | None:
        """Return the preheating set via MQTT until the cloud shows it."""
        if self._recent_preheat is None:
            return reported
        task, since = self._recent_preheat
        if reported == task or dt_util.utcnow() - since > SETTING_HOLD:
            self._recent_preheat = None
            return reported
        return task

    @property
    def charge_power_range(self) -> tuple[int, int]:
        """Return the lowest and highest power of a charging window in W."""
        return charge_power_range(
            self.api.sn, self._max_input_power, self._battery_packs
        )

    def _held_charge_tasks(
        self, reported: dict[int, ChargeTask]
    ) -> dict[int, ChargeTask]:
        """Return the charging windows; those set via MQTT until the cloud has them."""
        now = dt_util.utcnow()
        for index, (task, since) in list(self._recent_charge_tasks.items()):
            if reported.get(index) == task or now - since > SETTING_HOLD:
                del self._recent_charge_tasks[index]
            elif index in reported:
                reported[index] = task
        return reported

    def _update_firmware(self, firmware: dict[str, str]) -> None:
        """Show a changed firmware version on the device page."""
        self._http_firmware = firmware
        self.firmware = {**firmware, **self._mqtt_firmware}
        # Devices not registered yet get the version from their entities
        device_registry = dr.async_get(self.hass)
        devices = self.devices(device_registry)
        for sn, version in self.firmware.items():
            device = devices.get(sn)
            if device and device.sw_version != version:
                device_registry.async_update_device(device.id, sw_version=version)

    @callback
    def async_restore_device_name(self) -> None:
        """
        Give the main device the friendly name from the options again.

        A sensor added after the setup registers the main device again with
        its default name "PowerOcean <serial number>", which overwrites the
        friendly name. The entity ID of the sensor is derived from the default
        name, as for all other sensors, so the name is restored only afterwards.
        """
        device_registry = dr.async_get(self.hass)
        device = self.devices(device_registry).get(self.api.sn)
        name = self.config_entry.options.get(CONF_FRIENDLY_NAME, DEFAULT_NAME)
        if device and device.name != name:
            device_registry.async_update_device(device.id, name=name)

    def devices(self, device_registry: dr.DeviceRegistry) -> dict[str, dr.DeviceEntry]:
        """Return the devices of this config entry, by serial number."""
        # Not async_get_device: deprecated since Home Assistant 2026.10, and its
        # replacement async_get_device_by_identifier is missing before 2026.10
        return {
            sn: device
            for device in dr.async_entries_for_config_entry(
                device_registry, self.config_entry.entry_id
            )
            for domain, sn in device.identifiers
            if domain == DOMAIN
        }

    async def _async_fetch(self) -> dict[str, Any] | None:
        """
        Fetch data, logging in again once if the request was rejected.

        Returns None if the cloud cannot be reached, in any of the steps, but
        the last values are recent enough to keep (CONNECTION_HOLD).
        """
        try:
            return await self.api.fetch_raw()
        except EcoflowConnectionError as err:
            return self._keep_last_values(err)
        except EcoflowApiError as err:
            # Typically an expired token, reported as HTTP 401/403 or as an
            # error code in an HTTP 200 response.
            LOGGER.debug("Request rejected (%s), logging in again", err)

        try:
            await self._async_authorize()
            return await self.api.fetch_raw()
        except EcoflowConnectionError as err:
            return self._keep_last_values(err)
        except EcoflowApiError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
                translation_placeholders={"error": str(err)},
            ) from err

    def _keep_last_values(self, err: EcoflowConnectionError) -> None:
        """Keep the last values if they are recent, else fail the update."""
        if not self._connection_hold_active():
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
                translation_placeholders={"error": str(err)},
            ) from err
        LOGGER.debug("%s, keeping the last values", err)

    def _connection_hold_active(self) -> bool:
        """Return True while the last successful update is recent (issue #232)."""
        if self.data is None or self._last_success is None:
            return False
        hold = CONNECTION_HOLD + (self.update_interval or timedelta())
        return dt_util.utcnow() - self._last_success <= hold

    async def _async_authorize(self) -> None:
        """Log in; wrong credentials start the reauth flow."""
        try:
            await self.api.async_authorize()
        except AuthenticationError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            ) from err

    # -----------------------------
    # Optional MQTT connection
    # -----------------------------

    async def async_start_mqtt(self) -> None:
        """
        Connect via MQTT for settings, firmware and live power values.

        A failure does not stop the integration: the values from the HTTP
        polling stay, and the start is tried again every few minutes.
        """
        if getattr(self.api, "mock_response", None) is not None:
            LOGGER.debug("Mocked response: no MQTT connection")
            return
        if not self.api.user_id:
            LOGGER.warning("MQTT: no user ID from the login, not connecting")
            return
        try:
            credentials = await self.api.async_mqtt_credentials()
            callbacks = MqttCallbacks(
                on_modules=self._from_mqtt_thread(self._apply_modules),
                on_settings=self._from_mqtt_thread(self._apply_settings),
                on_ack=self._from_mqtt_thread(self._apply_ack),
                on_energy_stream=self._from_mqtt_thread(self._apply_energy_stream),
                on_preheat=self._from_mqtt_thread(self._apply_preheat),
                on_charge_task=self._from_mqtt_thread(self._apply_charge_task),
            )
            client = PowerOceanMqtt(
                credentials, self.api.sn, self.api.user_id, callbacks
            )
            await self.hass.async_add_executor_job(client.start)
        except (EcoflowApiError, OSError, ValueError, KeyError) as err:
            if self._mqtt_retrying:
                LOGGER.debug("MQTT still not started: %s", err)
            else:
                LOGGER.warning(
                    "MQTT not started, trying again every %d minutes: %s",
                    MQTT_RETRY_DELAY.total_seconds() // 60,
                    err,
                )
            self._mqtt_retrying = True
            self._mqtt_retry_unsub = async_call_later(
                self.hass, MQTT_RETRY_DELAY, self._async_retry_mqtt
            )
            return
        if self._mqtt_retrying:
            LOGGER.info("MQTT connected after a failed start")
            self._mqtt_retrying = False
        self.mqtt = client
        self._mqtt_refresh_unsub = async_track_time_interval(
            self.hass, self._async_request_full_state, MQTT_REFRESH_INTERVAL
        )
        if self.config_entry.options.get(CONF_LIVE_POWER, False):
            self._energy_stream_unsub = async_track_time_interval(
                self.hass, self._async_request_energy_stream, ENERGY_STREAM_INTERVAL
            )
            await self._async_request_energy_stream(dt_util.utcnow())
        # Settings (LED brightness, backup reserve) become available
        self.async_update_listeners()

    async def _async_retry_mqtt(self, _now: datetime) -> None:
        """Try to start MQTT again after a failed start."""
        self._mqtt_retry_unsub = None
        if self.mqtt is None:
            await self.async_start_mqtt()

    async def async_stop_mqtt(self) -> None:
        """Close the MQTT connection, if any, and stop trying to start it."""
        if self._mqtt_retry_unsub:
            self._mqtt_retry_unsub()
            self._mqtt_retry_unsub = None
        if self._mqtt_refresh_unsub:
            self._mqtt_refresh_unsub()
            self._mqtt_refresh_unsub = None
        if self._energy_stream_unsub:
            self._energy_stream_unsub()
            self._energy_stream_unsub = None
        if self.mqtt:
            client, self.mqtt = self.mqtt, None
            await self.hass.async_add_executor_job(client.stop)

    async def _async_request_full_state(self, _now: datetime) -> None:
        """Ask the system for its full state again (module firmware)."""
        if self.mqtt:
            await self.hass.async_add_executor_job(self.mqtt.request_full_state)

    async def _async_request_energy_stream(self, _now: datetime) -> None:
        """Ask the system for the energy stream again (option live power)."""
        if self.mqtt:
            await self.hass.async_add_executor_job(self.mqtt.request_energy_stream)

    def _from_mqtt_thread[T](self, apply: Callable[[T], None]) -> Callable[[T], None]:
        """Return a callback that hands a value over from paho's thread."""
        return lambda value: self.hass.loop.call_soon_threadsafe(apply, value)

    @callback
    def _apply_modules(self, modules: dict[int, ModuleVersion]) -> None:
        """Show the firmware of the EMS and the smart meter on their devices."""
        if not self.mqtt:
            # Message arrived while the connection was being closed
            return
        self.modules = modules
        inverter, meter_device = self._mqtt_firmware_devices
        firmware: dict[str, str] = {}
        if ems := modules.get(MODULE_EMS):
            firmware[inverter] = ems.firmware
        if meter := modules.get(MODULE_METER):
            firmware[meter_device] = meter.firmware
        self._mqtt_firmware = firmware
        self._update_firmware(self._http_firmware)

    @property
    def _mqtt_firmware_devices(self) -> tuple[str, str]:
        """Devices whose firmware only comes from MQTT: inverter, smart meter."""
        # Device of the smart meter, see parse._read_meters
        return self.api.sn, f"{self.api.sn}_meter{MODULE_METER}"

    @callback
    def clear_mqtt_firmware(self) -> None:
        """Remove the firmware a former MQTT connection showed (option off)."""
        device_registry = dr.async_get(self.hass)
        devices = self.devices(device_registry)
        for sn in self._mqtt_firmware_devices:
            if sn in self.firmware:
                continue
            device = devices.get(sn)
            if device and device.sw_version:
                device_registry.async_update_device(device.id, sw_version=None)

    # -----------------------------
    # Settings: LED brightness, backup reserve, solar surplus, battery save mode
    # -----------------------------

    def setting_keys(
        self, name: str, values: dict[str, float | int | str] | None = None
    ) -> list[str]:
        """Return the datapoints of the inverter with a setting (emsCtrlLedBright)."""
        prefix = f"{self.api.sn}_"
        return [
            unique_id
            for unique_id in (self.data if values is None else values) or {}
            if unique_id.startswith(prefix) and unique_id.endswith(f"_{name}")
        ]

    def setting(self, name: str) -> int | None:
        """Return the current value of a setting of the inverter."""
        if name in SOC_LIMITS:
            return self.soc_limits.get(name)
        if name == "sysZone" and self.api.variant in ZONE_FROM_TIME_ZONE:
            return zone_of_time_zone()
        if name in MQTT_SETTINGS:
            return self.mqtt_settings.get(name)
        keys = self.setting_keys(name)
        value = self.data.get(keys[0]) if keys else None
        return value if isinstance(value, int) else None

    async def async_set_led_brightness(self, percent: int) -> None:
        """
        Set the LED brightness via MQTT and wait for the acknowledgement.

        Raises:
            HomeAssistantError: Without MQTT connection, or if the system does
                not acknowledge the command in time.

        """
        mqtt = self._connected_mqtt()
        await self._async_command(mqtt.set_led_brightness, percent)
        # Acknowledged: show the value before the system reports it
        self._apply_settings({"emsCtrlLedBright": percent})

    async def async_set_backup_reserve(self, percent: int) -> None:
        """Set the backup reserve (sysBatDsgDownLimit), see _async_set_soc_limits."""
        await self._async_set_soc_limits({"sysBatDsgDownLimit": percent})

    async def async_set_solar_surplus(self, percent: int) -> None:
        """Set the surplus solar energy delivery (devSoc), see _async_set_soc_limits."""
        await self._async_set_soc_limits({"devSoc": percent})

    async def _async_set_soc_limits(self, changes: dict[str, int]) -> None:
        """
        Change one of the SOC_LIMITS via MQTT and wait for the acknowledgement.

        One command carries charge limit, backup reserve and devSoc; the
        others are sent unchanged, so all must be known.

        Raises:
            HomeAssistantError: Without MQTT connection, without the current
                values, or if the system does not acknowledge the command in
                time.

        """
        mqtt = self._connected_mqtt()
        limits = {**self.soc_limits, **changes}
        if any(name not in limits for name in SOC_LIMITS):
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="soc_limits_unknown"
            )
        await self._async_command(
            mqtt.set_soc_limits,
            limits["sysBatChgUpLimit"],
            limits["sysBatDsgDownLimit"],
            limits["devSoc"],
        )
        self._apply_settings(changes)

    async def async_set_battery_save_mode(self, *, enabled: bool) -> None:
        """
        Switch the battery save mode via MQTT and wait for the acknowledgement.

        The command carries sysZone too; it is sent unchanged, so it must be
        known (on some models: from the time zone, see ZONE_FROM_TIME_ZONE).

        Raises:
            HomeAssistantError: Without MQTT connection, without sysZone, or if
                the system does not acknowledge the command in time.

        """
        mqtt = self._connected_mqtt()
        zone = self.setting("sysZone")
        if zone is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="sys_zone_unknown"
            )
        await self._async_command(mqtt.set_battery_save_mode, int(enabled), zone)
        self._apply_settings({"batterySaveMode": int(enabled)})

    async def async_set_preheat(
        self,
        *,
        enabled: bool | None = None,
        start: int | None = None,
        end: int | None = None,
    ) -> None:
        """
        Change the battery preheating via MQTT and wait for the acknowledgement.

        The command carries the whole task; what is not changed is sent as
        the system reported it, so the task must be known.

        Raises:
            HomeAssistantError: Without MQTT connection, without the task, or
                if the system does not acknowledge the command in time.
            ServiceValidationError: If the start is not before the end (the
                app refuses that too).

        """
        mqtt = self._connected_mqtt()
        if self.preheat is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="preheat_unknown"
            )
        task = replace(
            self.preheat,
            enabled=self.preheat.enabled if enabled is None else enabled,
            start=self.preheat.start if start is None else start,
            end=self.preheat.end if end is None else end,
        )
        if task.start >= task.end:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="preheat_start_not_before_end",
                translation_placeholders={
                    "start": format_minutes(task.start),
                    "end": format_minutes(task.end),
                },
            )
        await self._async_command(mqtt.set_preheat, task)
        if not self.mqtt:
            return
        self._recent_preheat = (task, dt_util.utcnow())
        self.preheat = task
        self.async_update_listeners()

    @callback
    def _apply_preheat(self, task: PreheatTask) -> None:
        """
        Show the battery preheating the system reported via MQTT.

        It answers a query after every change, also one in the app; the
        cloud shows it only 20-60 s later, so it is held like a setting.
        """
        if not self.mqtt:
            return
        self._recent_preheat = (task, dt_util.utcnow())
        if task == self.preheat:
            return
        self.preheat = task
        self.async_update_listeners()

    async def async_set_charge_task(
        self, task_index: int, *, enabled: bool | None = None, power: int | None = None
    ) -> None:
        """
        Change a charging window via MQTT and wait for the acknowledgement.

        Switching sends only the state, as the app. A new power is sent with
        the whole window as the system reported it, so the window must be
        known; it keeps its state.

        Raises:
            HomeAssistantError: Without MQTT connection, without the window,
                or if the system does not acknowledge the command in time.

        """
        mqtt = self._connected_mqtt()
        if (current := self.charge_tasks.get(task_index)) is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="charge_task_unknown",
                translation_placeholders={"index": str(task_index)},
            )
        task = replace(
            current,
            enabled=current.enabled if enabled is None else enabled,
            power=current.power if power is None else power,
        )
        if power is None:
            await self._async_command(
                mqtt.set_charge_task_enabled, task_index, int(task.enabled)
            )
        else:
            await self._async_command(mqtt.set_charge_task, task)
        self._apply_charge_task(task)

    @callback
    def _apply_charge_task(self, task: ChargeTask) -> None:
        """
        Show a charging window confirmed or reported via MQTT.

        The cloud shows it only 20-60 s later, so it is held like a setting.
        Only windows the cloud reported are shown: they are set up in the app.
        """
        if not self.mqtt or task.task_index not in self.charge_tasks:
            return
        self._recent_charge_tasks[task.task_index] = (task, dt_util.utcnow())
        if self.charge_tasks[task.task_index] == task:
            return
        self.charge_tasks[task.task_index] = task
        self.async_update_listeners()

    def _connected_mqtt(self) -> PowerOceanMqtt:
        if not self.mqtt:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="mqtt_not_connected"
            )
        return self.mqtt

    async def _async_command(self, send: Callable[..., None], *values: Any) -> None:
        """Send a command (blocking, with the seq last) and wait for the ack."""
        seq = new_seq()
        acknowledged = self.hass.loop.create_future()
        self._pending_acks[seq] = acknowledged
        try:
            await self.hass.async_add_executor_job(send, *values, seq)
            async with asyncio.timeout(COMMAND_TIMEOUT):
                await acknowledged
        except TimeoutError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="not_acknowledged"
            ) from err
        finally:
            self._pending_acks.pop(seq, None)

    @callback
    def _apply_ack(self, seq: int) -> None:
        """Complete the command the system acknowledged."""
        acknowledged = self._pending_acks.get(seq)
        if acknowledged and not acknowledged.done():
            acknowledged.set_result(None)

    @callback
    def _apply_settings(self, values: dict[str, int]) -> None:
        """Show changed settings (sensors and numbers) without polling."""
        if not self.mqtt:
            return
        now = dt_util.utcnow()
        for name, value in values.items():
            self._recent_settings[name] = (value, now)
        soc_limits = {**self.soc_limits}
        mqtt_settings = {**self.mqtt_settings}
        data = {**self.data}
        for name, value in values.items():
            if name in SOC_LIMITS:
                soc_limits[name] = value
            if name in MQTT_SETTINGS:
                mqtt_settings[name] = value
            for key in self.setting_keys(name):
                data[key] = value
        if (soc_limits, mqtt_settings, data) == (
            self.soc_limits,
            self.mqtt_settings,
            self.data,
        ):
            return
        self.soc_limits = soc_limits
        self.mqtt_settings = mqtt_settings
        self.data = data
        self.async_update_listeners()

    # -----------------------------
    # Live power values (option live power)
    # -----------------------------

    @callback
    def _apply_energy_stream(self, values: dict[str, float | int]) -> None:
        """Show the power values of an energy stream report right away."""
        if not self.mqtt or not self.data or self._is_dual():
            return
        self._stream_values = self._stream_datapoints(values)
        self._stream_time = dt_util.utcnow()
        data = {**self.data, **self._stream_values}
        if data == self.data:
            return
        self.data = data
        self.async_update_listeners()

    def _is_dual(self) -> bool:
        """Return True for a dual installation: its stream is not mapped yet."""
        response = self.last_response or {}
        data = response.get("data")
        return isinstance(data, dict) and bool(data.get("parallel"))

    def _stream_datapoints(
        self, values: dict[str, float | int]
    ) -> dict[str, float | int]:
        """
        Return the existing datapoints the energy stream updates, by unique_id.

        The values directly under "data" (sysLoadPwr, ...), the PV strings of
        the energy stream report and the flows calculated from the heartbeat,
        now calculated from the stream. Never adds a datapoint.
        """
        prefix = f"{self.api.sn}_"
        solar = float(values["mpptPwr"])
        by_suffix: dict[str, float | int] = {
            f"_mpptHeartBeat_{key}": value
            for key, value in energy_flows(solar, values["sysGridPwr"], values["bpPwr"])
        }
        by_suffix["_mpptHeartBeat_mpptPv_pwrTotal"] = solar
        for name in ENERGY_STREAM_STRINGS.values():
            if name in values:
                by_suffix[f"_ENERGY_STREAM_REPORT_{name}"] = values[name]

        found: dict[str, float | int] = {}
        for name, value in values.items():
            if f"{prefix}{name}" in self.data:
                found[f"{prefix}{name}"] = value
        for unique_id in self.data:
            if not unique_id.startswith(prefix):
                continue
            for suffix, value in by_suffix.items():
                if unique_id.endswith(suffix):
                    found[unique_id] = value
        return found

    def _hold_energy_stream(self, values: dict[str, float | int | str]) -> None:
        """Keep the values of a recent energy stream over the older HTTP ones."""
        if self._stream_time is None:
            return
        if dt_util.utcnow() - self._stream_time > ENERGY_STREAM_HOLD:
            self._stream_values = {}
            self._stream_time = None
            return
        for unique_id, value in self._stream_values.items():
            if unique_id in values:
                values[unique_id] = value


def soc_limits_of(response: dict[str, Any]) -> dict[str, int]:
    """Return charge limit, backup reserve and devSoc from the reports."""
    data = response.get("data")
    quota = data.get("quota") if isinstance(data, dict) else None
    if not isinstance(quota, dict):
        return {}
    found: dict[str, int] = {}
    for report, values in quota.items():
        if not isinstance(values, dict):
            continue
        for name, suffixes in SOC_LIMITS.items():
            value = values.get(name)
            if report.endswith(suffixes) and type(value) is int:
                found[name] = value
    return found


def zone_of_time_zone() -> int | None:
    """
    Return the UTC offset of Home Assistant's time zone in quarter hours.

    As the app sends sysZone (UTC+1 = 4). None west of UTC: how the app
    sends a negative offset is not known.
    """
    offset = dt_util.now().utcoffset()
    if offset is None or offset < timedelta(0):
        return None
    return offset // ZONE_STEP


def format_minutes(minutes: int) -> str:
    """Return minutes after midnight as HH:MM (1440 = 24:00)."""
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def preheat_of(response: dict[str, Any]) -> PreheatTask | None:
    """
    Return the battery preheating from the heating task report, None without.

    The report holds a list of tasks; the preheating is the one of type 3.
    Its time table holds one window: end << 16 | start, in minutes.
    """
    data = response.get("data")
    quota = data.get("quota") if isinstance(data, dict) else None
    if not isinstance(quota, dict):
        return None
    for report, values in quota.items():
        if not report.endswith("_ALL_HEATING_TASK_REPORT"):
            continue
        tasks = values.get("timeTaskCfg") if isinstance(values, dict) else None
        for task in tasks if isinstance(tasks, list) else []:
            if parsed := _preheat_task(task):
                return parsed
    return None


def _preheat_task(task: Any) -> PreheatTask | None:
    if not isinstance(task, dict) or task.get("type") != PREHEAT_TYPE:
        return None
    numbers = [task.get(key) for key in ("taskIndex", "isCfg", "timeMode")]
    table = task.get("timeTable")
    enabled = task.get("isEnable")
    if (
        any(type(number) is not int for number in numbers)
        or not isinstance(table, list)
        or not table
        or type(table[0]) is not int
        or not isinstance(enabled, bool)
    ):
        return None
    start, end = table[0] & 0xFFFF, table[0] >> 16
    if not 0 <= start < end <= MINUTES_PER_DAY:
        return None
    task_index, is_cfg, time_mode = numbers
    return PreheatTask(task_index, is_cfg, time_mode, enabled, start, end)


def charge_power_max(sn: str) -> int:
    """Return the highest power of a charging window the app offers, in W."""
    sn = sn.upper()
    for prefix in sorted(CHARGE_POWER_MAX, key=len, reverse=True):
        if sn.startswith(prefix):
            return CHARGE_POWER_MAX[prefix]
    return CHARGE_POWER_MAX_DEFAULT


def charge_power_inputs_of(
    response: dict[str, Any],
) -> tuple[float | None, int | None]:
    """
    Return the maximum input power in W and the number of battery packs.

    The maximum input power is `poAiSchedule.pcsMaxInPwr` of the EMS change
    report, the packs are `bpOnlineSum`. None for a value the response lacks.
    """
    data = response.get("data")
    quota = data.get("quota") if isinstance(data, dict) else None
    max_input: float | None = None
    packs: int | None = None
    if not isinstance(quota, dict):
        return max_input, packs
    for report, values in quota.items():
        if not isinstance(values, dict):
            continue
        schedule = values.get("poAiSchedule")
        power = schedule.get("pcsMaxInPwr") if isinstance(schedule, dict) else None
        if (
            report.endswith("_EMS_CHANGE_REPORT")
            and type(power) in (int, float)
            and power > 0
        ):
            max_input = power
        count = values.get("bpOnlineSum")
        if type(count) is int and count > 0:
            packs = count
    return max_input, packs


def charge_power_range(
    sn: str, max_input: float | None, packs: int | None
) -> tuple[int, int]:
    """
    Return the lowest and highest power of a charging window the app offers.

    The highest is the maximum input power, rounded down to 100 W and at most
    the maximum of the model; the lowest is 100 W per battery pack.
    """
    maximum = charge_power_max(sn)
    if max_input is not None:
        rounded = int(max_input) // CHARGE_POWER_STEP * CHARGE_POWER_STEP
        maximum = min(maximum, max(rounded, CHARGE_POWER_STEP))
    minimum = CHARGE_POWER_STEP * (packs or 1)
    return min(minimum, maximum), maximum


def charge_tasks_of(response: dict[str, Any]) -> dict[int, ChargeTask]:
    """
    Return the charging windows of the app by taskIndex (issue #213).

    They are the tasks of type 1 in the EMS timer task report. A task with
    values that cannot be sent back unchanged is left out.
    """
    data = response.get("data")
    quota = data.get("quota") if isinstance(data, dict) else None
    tasks: dict[int, ChargeTask] = {}
    if not isinstance(quota, dict):
        return tasks
    for report, values in quota.items():
        if not report.endswith("_EMS_ALL_TIMER_TASK_REPORT"):
            continue
        entries = values.get("timeTaskCfg") if isinstance(values, dict) else None
        for entry in entries if isinstance(entries, list) else []:
            if parsed := _charge_task(entry):
                tasks[parsed.task_index] = parsed
    return tasks


def _flag(value: Any) -> bool | None:
    """Return a flag of the response: true/false, older ones "TRUE"/"FALSE"."""
    if isinstance(value, bool):
        return value
    return {"TRUE": True, "FALSE": False}.get(value) if isinstance(value, str) else None


def _charge_task(entry: Any) -> ChargeTask | None:
    if not isinstance(entry, dict) or entry.get("type") != CHARGE_TASK_TYPE:
        return None
    keys = ("taskIndex", "sysChgDsgPwr", "timeMode", "timeParam", "isCfg")
    numbers = [entry.get(key) for key in keys]
    table = entry.get("timeTable")
    enabled = _flag(entry.get("isEnable"))
    if (
        any(type(number) is not int for number in numbers)
        or not isinstance(table, list)
        or any(type(value) is not int for value in table)
        or not valid_time_table(tuple(table))
        or enabled is None
    ):
        return None
    task_index, power, time_mode, time_param, is_cfg = numbers
    # isCfg 0: not set up (seen on the wallbox's charging timer)
    if task_index < 1 or is_cfg == 0:
        return None
    return ChargeTask(
        task_index=task_index,
        enabled=enabled,
        power=power,
        task_type=CHARGE_TASK_TYPE,
        time_mode=time_mode,
        time_param=time_param,
        time_table=tuple(table),
    )
