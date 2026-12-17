"""test_mqtt: optional MQTT connection for the firmware of the modules."""

import copy
import json
from collections.abc import Generator
from datetime import timedelta
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import AsyncMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.powerocean.api import EcoflowConnectionError
from custom_components.powerocean.const import DOMAIN
from custom_components.powerocean.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.powerocean.ecoflow import MOCK_RESPONSE_ENV
from custom_components.powerocean.mqtt import (
    ChargeTask,
    MessageRecorder,
    MqttCallbacks,
    PreheatTask,
    _field_bytes,
    _field_varint,
    module_versions,
)
from custom_components.powerocean.tests.utils import get_device

FIXTURES_DIR = Path(__file__).parent.parent / "fixtures"
RESPONSE = json.loads((FIXTURES_DIR / "response_modified.json").read_text("utf-8"))
# get_reply with the module info, see unit/test_mqtt.py
MODULES = module_versions(
    bytes.fromhex((FIXTURES_DIR / "mqtt_module_info.hex").read_text())
)

SN = "SN_INVERTERBOX01"
METER = f"{SN}_meter106"


def _task(
    index: int,
    power: int,
    time_table: tuple[int, ...],
    *,
    enabled: bool,
    mode: tuple[int, int] = (65, 0),
) -> ChargeTask:
    """Return a charging window; mode: timeMode and timeParam."""
    return ChargeTask(index, enabled, power, 1, mode[0], mode[1], time_table)


USER_ID = "1234567890"
CREDENTIALS = {
    "url": "mqtt.example.com",
    "port": "8883",
    "certificateAccount": "app-account",
    "certificatePassword": "app-password",
}


class FakeMqtt:
    """Stands in for PowerOceanMqtt: no network, records the calls."""

    instances: ClassVar[list["FakeMqtt"]] = []

    # Acknowledge commands like the system (False: no answer)
    acknowledge = True

    def __init__(
        self,
        credentials: dict[str, Any],
        serial: str,
        user_id: str,
        callbacks: MqttCallbacks,
    ) -> None:
        """Record the arguments, as PowerOceanMqtt gets them."""
        self.credentials = credentials
        self.serial = serial
        self.user_id = user_id
        self.callbacks = callbacks
        self.on_modules = callbacks.on_modules
        self.recorder = MessageRecorder()
        self.private = [str(credentials["certificateAccount"])]
        self.started = self.stopped = False
        self.requests = 0
        self.energy_stream_requests = 0
        self.led_commands: list[int] = []
        self.soc_limit_commands: list[tuple[int, int, int]] = []
        self.battery_save_commands: list[tuple[int, int]] = []
        self.preheat_commands: list[PreheatTask] = []
        self.charge_task_commands: list[tuple[int, int] | ChargeTask] = []
        FakeMqtt.instances.append(self)

    def start(self) -> None:
        """Connect, without network."""
        self.started = True

    def stop(self) -> None:
        """Disconnect."""
        self.stopped = True

    def request_full_state(self) -> None:
        """Count the requests."""
        self.requests += 1

    def request_energy_stream(self) -> None:
        """Count the requests."""
        self.energy_stream_requests += 1

    def set_led_brightness(self, percent: int, seq: int) -> None:
        """Record the command; the system acknowledges it (paho's thread)."""
        self.led_commands.append(percent)
        if FakeMqtt.acknowledge:
            self.callbacks.on_ack(seq)

    def set_soc_limits(
        self, charge_limit: int, backup_reserve: int, dev_soc: int, seq: int
    ) -> None:
        """Record the command; the system acknowledges it (paho's thread)."""
        self.soc_limit_commands.append((charge_limit, backup_reserve, dev_soc))
        if FakeMqtt.acknowledge:
            self.callbacks.on_ack(seq)

    def set_battery_save_mode(self, enabled: int, zone: int, seq: int) -> None:
        """Record the command; the system acknowledges it (paho's thread)."""
        self.battery_save_commands.append((enabled, zone))
        if FakeMqtt.acknowledge:
            self.callbacks.on_ack(seq)

    def set_preheat(self, task: PreheatTask, seq: int) -> None:
        """Record the command; the system acknowledges it (paho's thread)."""
        self.preheat_commands.append(task)
        if FakeMqtt.acknowledge:
            self.callbacks.on_ack(seq)

    def set_charge_task_enabled(self, task_index: int, enabled: int, seq: int) -> None:
        """Record the command; the system acknowledges it (paho's thread)."""
        self.charge_task_commands.append((task_index, enabled))
        if FakeMqtt.acknowledge:
            self.callbacks.on_ack(seq)

    def set_charge_task(self, task: ChargeTask, seq: int) -> None:
        """Record the command; the system acknowledges it (paho's thread)."""
        self.charge_task_commands.append(task)
        if FakeMqtt.acknowledge:
            self.callbacks.on_ack(seq)


@pytest.fixture(autouse=True)
def enable_custom_integrations_fixture(enable_custom_integrations):
    """Enable custom integrations in HA tests."""
    return


@pytest.fixture
def cloud() -> Generator[AsyncMock]:
    """Login with user ID, HTTP response and MQTT credentials; fake client."""

    async def login(api: Any) -> None:
        api.user_id = USER_ID

    FakeMqtt.instances.clear()
    FakeMqtt.acknowledge = True
    with (
        patch(
            "custom_components.powerocean.ecoflow.HAEcoflowApi.async_authorize",
            autospec=True,
            side_effect=login,
        ),
        patch(
            "custom_components.powerocean.ecoflow.HAEcoflowApi.fetch_raw",
            return_value=RESPONSE,
        ),
        patch(
            "custom_components.powerocean.ecoflow.HAEcoflowApi.async_mqtt_credentials",
            return_value=CREDENTIALS,
        ) as credentials,
        patch("custom_components.powerocean.coordinator.PowerOceanMqtt", FakeMqtt),
    ):
        yield credentials


async def _setup(
    hass: HomeAssistant,
    *,
    mqtt: bool | None,
    live_power: bool | None = None,
    model_id: str = "83",
) -> MockConfigEntry:
    options: dict[str, Any] = {"friendly_name": "PowerOcean", "scan_interval": 10}
    if mqtt is not None:
        options["mqtt"] = mqtt
    if live_power is not None:
        options["live_power"] = live_power
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=5,
        unique_id=f"PowerOcean {SN}",
        title="PowerOcean",
        data={
            "device_id": SN,
            "email": "test@example.com",
            "password": "password123",
            "model_id": model_id,
        },
        options=options,
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _sw_version(hass: HomeAssistant, sn: str) -> str | None:
    device = get_device(hass, sn)
    assert device
    return device.sw_version


@pytest.mark.parametrize("mqtt", [None, False])
async def test_off_by_default(
    hass: HomeAssistant,
    cloud: AsyncMock,
    mqtt: bool | None,  # noqa: FBT001 (pytest parameter)
) -> None:
    entry = await _setup(hass, mqtt=mqtt)

    assert entry.state is ConfigEntryState.LOADED
    cloud.assert_not_called()
    assert not FakeMqtt.instances
    assert entry.runtime_data.mqtt is None


async def test_module_firmware_on_the_devices(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    entry = await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances
    assert client.started
    assert (client.credentials, client.serial, client.user_id) == (
        CREDENTIALS,
        SN,
        USER_ID,
    )

    # paho calls back from its own thread
    await hass.async_add_executor_job(client.on_modules, MODULES)
    await hass.async_block_till_done()

    # EMS firmware on the inverter, meter firmware on the smart meter
    assert _sw_version(hass, SN) == "5.1.38.5"
    assert _sw_version(hass, METER) == "1.0.0.0"

    # The next HTTP poll does not overwrite them
    await entry.runtime_data.async_refresh()
    assert _sw_version(hass, SN) == "5.1.38.5"
    assert _sw_version(hass, METER) == "1.0.0.0"

    # All modules in the diagnostics, without serial numbers
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["coordinator"]["mqtt"] is True
    assert diagnostics["modules"][4] == {
        "type": 2,
        "firmware": "5.1.23.17",
        "loader": "2.2.0.1",
    }

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert client.stopped


# A command of the app with the serial in the header and a made-up module
# serial and Wi-Fi name in its content (issue #198)
APP_COMMAND = _field_bytes(
    1,
    _field_bytes(1, _field_bytes(3, b"HJ37ZZTESTSN0002") + _field_bytes(7, b"MyWifi"))
    + _field_varint(8, 96)
    + _field_varint(9, 112)
    + _field_bytes(25, SN.encode()),
)


async def test_diagnostics_with_the_recorded_messages(
    hass: HomeAssistant, cloud: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    entry = await _setup(hass, mqtt=True)
    client = FakeMqtt.instances[-1]
    topic = f"/app/{USER_ID}/{SN}/thing/property/set"

    # Recorded only while debug logging is on
    caplog.set_level("INFO", logger="custom_components.powerocean")
    client.recorder.add(topic, APP_COMMAND)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["mqtt_messages"] == {"debug_logging": False, "messages": []}

    caplog.set_level("DEBUG", logger="custom_components.powerocean")
    client.recorder.add(topic, APP_COMMAND)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    recorded = diagnostics["mqtt_messages"]
    assert recorded["debug_logging"] is True
    [message] = recorded["messages"]
    assert message["topic"] == "/app/USER/SN/thing/property/set"
    assert message["cmds"] == ["96/112 -->-"]
    assert len(message["hex"]) == 2 * len(APP_COMMAND)
    dumped = json.dumps(recorded)
    for secret in (SN, USER_ID, "HJ37ZZTESTSN0002", "MyWifi", "app-account"):
        assert secret not in dumped
        assert secret.encode().hex() not in dumped


async def test_diagnostics_mask_the_vehicle_id(
    hass: HomeAssistant, cloud: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    entry = await _setup(hass, mqtt=True)
    client = FakeMqtt.instances[-1]
    # Short text, kept by the masking of other text (issue #199)
    vehicle_id = "Ab3Z"
    entry.runtime_data.last_response = {
        "data": {"quota": {"JTS1_EDEV_PARAM_REPORT": {"chargeVehicleId": vehicle_id}}}
    }
    report = _field_bytes(
        1,
        _field_bytes(1, _field_bytes(13, vehicle_id.encode()))
        + _field_varint(8, 209)
        + _field_varint(9, 8),
    )

    caplog.set_level("DEBUG", logger="custom_components.powerocean")
    client.recorder.add(f"/app/device/property/{SN}", report)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    [message] = diagnostics["mqtt_messages"]["messages"]
    assert message["cmds"] == ["209/8 -->-"]
    assert vehicle_id.encode().hex() not in message["hex"]
    assert b"XXXX".hex() in message["hex"]


async def test_switched_off_removes_the_firmware(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    entry = await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances
    await hass.async_add_executor_job(client.on_modules, MODULES)
    await hass.async_block_till_done()
    battery_firmware = dict(entry.runtime_data.firmware)
    del battery_firmware[SN], battery_firmware[METER]

    # As the options flow does: save, then reload
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "mqtt": False}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert client.stopped
    assert len(FakeMqtt.instances) == 1
    assert _sw_version(hass, SN) is None
    assert _sw_version(hass, METER) is None
    # The battery firmware comes from HTTP and stays
    assert battery_firmware
    for sn, version in battery_firmware.items():
        assert _sw_version(hass, sn) == version


async def test_full_state_requested_again(
    hass: HomeAssistant, cloud: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances

    freezer.tick(timedelta(hours=6))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert client.requests == 1


async def test_late_message_after_unload_is_ignored(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    entry = await _setup(hass, mqtt=True)
    coordinator = entry.runtime_data
    (client,) = FakeMqtt.instances
    assert await hass.config_entries.async_unload(entry.entry_id)

    await hass.async_add_executor_job(client.on_modules, MODULES)
    await hass.async_block_till_done()

    assert coordinator.modules == {}


@pytest.mark.parametrize(
    "error", [EcoflowConnectionError("offline"), OSError("certificates")]
)
async def test_start_failure_keeps_the_integration_running(
    hass: HomeAssistant,
    cloud: AsyncMock,
    error: Exception,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with patch.object(FakeMqtt, "start", side_effect=error):
        if isinstance(error, EcoflowConnectionError):
            cloud.side_effect = error
        entry = await _setup(hass, mqtt=True)

    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.mqtt is None
    assert "MQTT not started" in caplog.text


async def _after_retry_delay(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    freezer.tick(timedelta(minutes=5, seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_start_retried_after_failure(
    hass: HomeAssistant,
    cloud: AsyncMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Cloud not reachable right after a restart: MQTT starts later."""
    cloud.side_effect = EcoflowConnectionError("EcoFlow cloud not reachable")
    entry = await _setup(hass, mqtt=True)
    assert entry.runtime_data.mqtt is None

    # Still not reachable: tried again, warned only once
    await _after_retry_delay(hass, freezer)
    assert cloud.await_count == 2
    assert entry.runtime_data.mqtt is None
    assert caplog.text.count("MQTT not started") == 1

    cloud.side_effect = None
    await _after_retry_delay(hass, freezer)

    assert cloud.await_count == 3
    (client,) = FakeMqtt.instances
    assert client.started
    assert entry.runtime_data.mqtt is client
    assert "MQTT connected after a failed start" in caplog.text
    # No more attempts once connected
    await _after_retry_delay(hass, freezer)
    assert cloud.await_count == 3


async def test_no_retry_after_unload(
    hass: HomeAssistant, cloud: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    cloud.side_effect = EcoflowConnectionError("EcoFlow cloud not reachable")
    entry = await _setup(hass, mqtt=True)
    assert await hass.config_entries.async_unload(entry.entry_id)

    cloud.side_effect = None
    await _after_retry_delay(hass, freezer)

    assert cloud.await_count == 1
    assert FakeMqtt.instances == []


async def test_no_mqtt_without_user_id(hass: HomeAssistant, cloud: AsyncMock) -> None:
    with patch(
        "custom_components.powerocean.ecoflow.HAEcoflowApi.async_authorize",
        return_value=None,
    ):
        entry = await _setup(hass, mqtt=True)

    assert entry.state is ConfigEntryState.LOADED
    cloud.assert_not_called()
    assert not FakeMqtt.instances


async def test_no_mqtt_with_mock_response(
    hass: HomeAssistant, cloud: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(MOCK_RESPONSE_ENV, "response_modified.json")

    entry = await _setup(hass, mqtt=True)

    assert entry.state is ConfigEntryState.LOADED
    cloud.assert_not_called()
    assert not FakeMqtt.instances


# -----------------------------
# LED brightness
# -----------------------------

LED_NUMBER_UNIQUE_ID = f"{SN}_led_brightness"
LED_SENSOR_UNIQUE_ID = f"{SN}_JTS1_EMS_CHANGE_REPORT_emsCtrlLedBright"


def _led_entity_id(hass: HomeAssistant) -> str | None:
    return er.async_get(hass).async_get_entity_id(
        "number", DOMAIN, LED_NUMBER_UNIQUE_ID
    )


def _led_state(hass: HomeAssistant) -> str:
    entity_id = _led_entity_id(hass)
    assert entity_id
    return hass.states.get(entity_id).state


async def _set_led(hass: HomeAssistant, value: float) -> None:
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": _led_entity_id(hass), "value": value},
        blocking=True,
    )


async def test_led_brightness_only_with_mqtt(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    await _setup(hass, mqtt=False)

    assert _led_entity_id(hass) is None


async def test_led_brightness_removed_when_switched_off(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    entry = await _setup(hass, mqtt=True)
    assert _led_entity_id(hass)

    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "mqtt": False}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert _led_entity_id(hass) is None


async def test_led_brightness_entity(hass: HomeAssistant, cloud: AsyncMock) -> None:
    await _setup(hass, mqtt=True)

    entity = er.async_get(hass).async_get(_led_entity_id(hass))
    assert entity.entity_category is EntityCategory.CONFIG
    assert entity.translation_key == "led_brightness"
    assert entity.device_id == (get_device(hass, SN).id)
    state = hass.states.get(entity.entity_id)
    # Current value from the HTTP response
    assert state.state == "10"
    assert state.attributes["min"] == 0
    assert state.attributes["max"] == 100
    assert state.attributes["step"] == 10
    assert state.attributes["unit_of_measurement"] == "%"


async def test_set_led_brightness(hass: HomeAssistant, cloud: AsyncMock) -> None:
    entry = await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances

    await _set_led(hass, 40)

    assert client.led_commands == [40]
    # Shown right after the acknowledgement, also in the sensor's value
    assert _led_state(hass) == "40"
    assert entry.runtime_data.data[LED_SENSOR_UNIQUE_ID] == 40


async def test_led_brightness_reported_by_the_system(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances

    # Changed in the app: the system reports it (EMS change report)
    await hass.async_add_executor_job(
        client.callbacks.on_settings, {"emsCtrlLedBright": 60}
    )
    await hass.async_block_till_done()

    assert _led_state(hass) == "60"


async def test_led_brightness_after_unload_is_ignored(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    entry = await _setup(hass, mqtt=True)
    coordinator = entry.runtime_data
    (client,) = FakeMqtt.instances
    assert await hass.config_entries.async_unload(entry.entry_id)

    await hass.async_add_executor_job(
        client.callbacks.on_settings, {"emsCtrlLedBright": 60}
    )
    await hass.async_block_till_done()

    assert coordinator.data[LED_SENSOR_UNIQUE_ID] == 10


async def test_set_led_brightness_without_acknowledgement(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    await _setup(hass, mqtt=True)
    FakeMqtt.acknowledge = False

    with (
        patch("custom_components.powerocean.coordinator.COMMAND_TIMEOUT", 0.01),
        pytest.raises(HomeAssistantError) as error,
    ):
        await _set_led(hass, 40)

    assert error.value.translation_key == "not_acknowledged"
    assert _led_state(hass) == "10"


async def test_led_brightness_unavailable_without_connection(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    cloud.side_effect = EcoflowConnectionError("offline")

    await _setup(hass, mqtt=True)

    assert _led_state(hass) == STATE_UNAVAILABLE


# -----------------------------
# Backup reserve
# -----------------------------

BACKUP_NUMBER_UNIQUE_ID = f"{SN}_backup_reserve"
# Sensor "Discharge limit": the backup reserve of the app
DISCHARGE_LIMIT_UNIQUE_ID = f"{SN}_sysBatDsgDownLimit"


def _backup_entity_id(hass: HomeAssistant) -> str | None:
    return er.async_get(hass).async_get_entity_id(
        "number", DOMAIN, BACKUP_NUMBER_UNIQUE_ID
    )


def _backup_state(hass: HomeAssistant) -> str:
    entity_id = _backup_entity_id(hass)
    assert entity_id
    return hass.states.get(entity_id).state


async def _set_backup(hass: HomeAssistant, value: float) -> None:
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": _backup_entity_id(hass), "value": value},
        blocking=True,
    )


async def test_backup_reserve_only_with_mqtt(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    entry = await _setup(hass, mqtt=True)
    assert _backup_entity_id(hass)

    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "mqtt": False}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert _backup_entity_id(hass) is None


async def test_backup_reserve_entity(hass: HomeAssistant, cloud: AsyncMock) -> None:
    await _setup(hass, mqtt=True)

    entity = er.async_get(hass).async_get(_backup_entity_id(hass))
    assert entity.entity_category is EntityCategory.CONFIG
    assert entity.translation_key == "backup_reserve"
    state = hass.states.get(entity.entity_id)
    # From the EMS change report, not from the 0 directly under "data"
    assert state.state == "5"
    assert state.attributes["min"] == 0
    assert state.attributes["max"] == 100
    assert state.attributes["step"] == 1
    assert state.attributes["unit_of_measurement"] == "%"


async def test_set_backup_reserve(hass: HomeAssistant, cloud: AsyncMock) -> None:
    entry = await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances

    await _set_backup(hass, 16)

    # Charge limit and devSoc are sent unchanged, as the app does
    assert client.soc_limit_commands == [(100, 16, 100)]
    assert _backup_state(hass) == "16"
    assert entry.runtime_data.data[DISCHARGE_LIMIT_UNIQUE_ID] == 16


async def test_backup_reserve_sends_the_reported_charge_limit(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances

    # Changed in the app: the system reports both values
    await hass.async_add_executor_job(
        client.callbacks.on_settings,
        {"sysBatChgUpLimit": 90, "sysBatDsgDownLimit": 20},
    )
    await hass.async_block_till_done()
    assert _backup_state(hass) == "20"

    await _set_backup(hass, 10)

    assert client.soc_limit_commands == [(90, 10, 100)]


async def test_backup_reserve_not_sent_without_dev_soc(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    response = copy.deepcopy(RESPONSE)
    del response["data"]["quota"]["JTS1_EMS_PARAM_CHANGE_REPORT"]["devSoc"]
    with patch(
        "custom_components.powerocean.ecoflow.HAEcoflowApi.fetch_raw",
        return_value=response,
    ):
        entry = await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances

    assert _backup_state(hass) == STATE_UNAVAILABLE
    with pytest.raises(HomeAssistantError) as error:
        await entry.runtime_data.async_set_backup_reserve(16)

    assert error.value.translation_key == "soc_limits_unknown"
    assert client.soc_limit_commands == []


async def test_backup_reserve_without_reported_charge_limit(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    # Some PowerOcean report no charge limit, neither via HTTP nor MQTT
    # (issue #227)
    response = copy.deepcopy(RESPONSE)
    del response["data"]["quota"]["JTS1_EMS_CHANGE_REPORT"]["sysBatChgUpLimit"]
    with patch(
        "custom_components.powerocean.ecoflow.HAEcoflowApi.fetch_raw",
        return_value=response,
    ):
        await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances
    assert _backup_state(hass) == "5"
    assert _solar_state(hass) == "100"

    await _set_backup(hass, 16)

    # Charge limit 100, as the app sends it
    assert client.soc_limit_commands == [(100, 16, 100)]


async def test_set_backup_reserve_without_acknowledgement(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    await _setup(hass, mqtt=True)
    FakeMqtt.acknowledge = False

    with (
        patch("custom_components.powerocean.coordinator.COMMAND_TIMEOUT", 0.01),
        pytest.raises(HomeAssistantError) as error,
    ):
        await _set_backup(hass, 16)

    assert error.value.translation_key == "not_acknowledged"
    assert _backup_state(hass) == "5"


# -----------------------------
# Surplus solar energy delivery
# -----------------------------

SOLAR_NUMBER_UNIQUE_ID = f"{SN}_solar_surplus"


def _solar_entity_id(hass: HomeAssistant) -> str | None:
    return er.async_get(hass).async_get_entity_id(
        "number", DOMAIN, SOLAR_NUMBER_UNIQUE_ID
    )


def _solar_state(hass: HomeAssistant) -> str:
    entity_id = _solar_entity_id(hass)
    assert entity_id
    return hass.states.get(entity_id).state


async def _set_solar(hass: HomeAssistant, value: float) -> None:
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": _solar_entity_id(hass), "value": value},
        blocking=True,
    )


async def test_solar_surplus_only_with_mqtt(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    await _setup(hass, mqtt=False)

    assert _solar_entity_id(hass) is None


async def test_solar_surplus_entity(hass: HomeAssistant, cloud: AsyncMock) -> None:
    await _setup(hass, mqtt=True)

    entity = er.async_get(hass).async_get(_solar_entity_id(hass))
    assert entity.entity_category is EntityCategory.CONFIG
    assert entity.translation_key == "solar_surplus"
    state = hass.states.get(entity.entity_id)
    # devSoc from the EMS parameter change report
    assert state.state == "100"
    assert state.attributes["step"] == 1
    assert state.attributes["unit_of_measurement"] == "%"


async def test_set_solar_surplus(hass: HomeAssistant, cloud: AsyncMock) -> None:
    await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances

    await _set_solar(hass, 77)

    # Charge limit and backup reserve are sent unchanged, as the app does
    assert client.soc_limit_commands == [(100, 5, 77)]
    assert _solar_state(hass) == "77"
    # The backup reserve now sends the new value along
    await _set_backup(hass, 16)
    assert client.soc_limit_commands[-1] == (100, 16, 77)


async def test_solar_surplus_reported_by_the_system(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances

    # Changed in the app: the system reports it (EMS parameter change report)
    await hass.async_add_executor_job(client.callbacks.on_settings, {"devSoc": 77})
    await hass.async_block_till_done()

    assert _solar_state(hass) == "77"


# -----------------------------
# Battery save mode
# -----------------------------

SAVE_SWITCH_UNIQUE_ID = f"{SN}_battery_save_mode"


def _save_entity_id(hass: HomeAssistant) -> str | None:
    return er.async_get(hass).async_get_entity_id(
        "switch", DOMAIN, SAVE_SWITCH_UNIQUE_ID
    )


def _save_state(hass: HomeAssistant) -> str:
    entity_id = _save_entity_id(hass)
    assert entity_id
    return hass.states.get(entity_id).state


async def _switch_save(hass: HomeAssistant, service: str) -> None:
    await hass.services.async_call(
        "switch", service, {"entity_id": _save_entity_id(hass)}, blocking=True
    )


async def _report(
    hass: HomeAssistant, client: FakeMqtt, values: dict[str, int]
) -> None:
    await hass.async_add_executor_job(client.callbacks.on_settings, values)
    await hass.async_block_till_done()


async def test_battery_save_mode_removed_when_switched_off(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    entry = await _setup(hass, mqtt=True)
    assert _save_entity_id(hass)

    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "mqtt": False}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert _save_entity_id(hass) is None


async def test_battery_save_mode_unavailable_until_reported(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    entry = await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances

    entity = er.async_get(hass).async_get(_save_entity_id(hass))
    assert entity.entity_category is EntityCategory.CONFIG
    assert entity.translation_key == "battery_save_mode"
    # Not in the HTTP response: only known from the MQTT report
    assert _save_state(hass) == STATE_UNAVAILABLE
    with pytest.raises(HomeAssistantError) as error:
        await entry.runtime_data.async_set_battery_save_mode(enabled=True)
    assert error.value.translation_key == "sys_zone_unknown"

    # Full state after connecting: parameter change report
    await _report(hass, client, {"batterySaveMode": 1, "sysZone": 4})
    assert _save_state(hass) == "on"

    # Switched off in the app
    await _report(hass, client, {"batterySaveMode": 0})
    assert _save_state(hass) == "off"


async def test_switch_battery_save_mode(hass: HomeAssistant, cloud: AsyncMock) -> None:
    await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances
    await _report(hass, client, {"batterySaveMode": 1, "sysZone": 4})

    await _switch_save(hass, "turn_off")
    assert _save_state(hass) == "off"
    await _switch_save(hass, "turn_on")
    assert _save_state(hass) == "on"

    # sysZone is sent unchanged, as the app does
    assert client.battery_save_commands == [(0, 4), (1, 4)]


async def test_switch_battery_save_mode_without_acknowledgement(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances
    await _report(hass, client, {"batterySaveMode": 1, "sysZone": 4})
    FakeMqtt.acknowledge = False

    with (
        patch("custom_components.powerocean.coordinator.COMMAND_TIMEOUT", 0.01),
        pytest.raises(HomeAssistantError) as error,
    ):
        await _switch_save(hass, "turn_off")

    assert error.value.translation_key == "not_acknowledged"
    assert _save_state(hass) == "on"


# -----------------------------
# Battery preheating
# -----------------------------

# The task as the PowerOcean reported it on 2026-11-18: 13:30-15:00, on
PREHEAT_TASK = {
    "taskIndex": 1,
    "role": 0,
    "timeParam": 0,
    "isCfg": 2,
    "isEffect": False,
    "timeMode": 65,
    "timeTable": [58983210],
    "type": 3,
    "sysChgDsgPwr": 0,
    "isEnable": True,
}
REPORTED = PreheatTask(1, 2, 65, enabled=True, start=810, end=900)


def _with_preheat(**changes: Any) -> dict[str, Any]:
    response = copy.deepcopy(RESPONSE)
    report = response["data"]["quota"]["JTS1_ALL_HEATING_TASK_REPORT"]
    report["timeTaskCfg"] = [{**PREHEAT_TASK, **changes}]
    return response


@pytest.fixture
def preheat_cloud(cloud: AsyncMock) -> Generator[AsyncMock]:
    """Answer with the preheating set up in the app."""
    with patch(
        "custom_components.powerocean.ecoflow.HAEcoflowApi.fetch_raw",
        return_value=_with_preheat(),
    ):
        yield cloud


def _preheat_entity_id(hass: HomeAssistant, platform: str, key: str) -> str | None:
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{SN}_{key}")


def _preheat_states(hass: HomeAssistant) -> tuple[str, str, str]:
    entity_ids = (
        _preheat_entity_id(hass, "switch", "battery_preheat"),
        _preheat_entity_id(hass, "select", "battery_preheat_start"),
        _preheat_entity_id(hass, "select", "battery_preheat_end"),
    )
    assert all(entity_ids)
    switch, start, end = (hass.states.get(e).state for e in entity_ids)
    return switch, start, end


async def _switch_preheat(hass: HomeAssistant, service: str) -> None:
    await hass.services.async_call(
        "switch",
        service,
        {"entity_id": _preheat_entity_id(hass, "switch", "battery_preheat")},
        blocking=True,
    )


async def _select_preheat(hass: HomeAssistant, key: str, option: str) -> None:
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": _preheat_entity_id(hass, "select", key), "option": option},
        blocking=True,
    )


async def test_preheat_only_with_mqtt(
    hass: HomeAssistant, preheat_cloud: AsyncMock
) -> None:
    entry = await _setup(hass, mqtt=True)
    for platform, key in (
        ("switch", "battery_preheat"),
        ("select", "battery_preheat_start"),
        ("select", "battery_preheat_end"),
    ):
        entity_id = _preheat_entity_id(hass, platform, key)
        assert entity_id
        entity = er.async_get(hass).async_get(entity_id)
        assert entity.entity_category is EntityCategory.CONFIG
        assert entity.translation_key == key

    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "mqtt": False}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert _preheat_entity_id(hass, "switch", "battery_preheat") is None
    assert _preheat_entity_id(hass, "select", "battery_preheat_start") is None
    assert _preheat_entity_id(hass, "select", "battery_preheat_end") is None


async def test_preheat_entities(hass: HomeAssistant, preheat_cloud: AsyncMock) -> None:
    await _setup(hass, mqtt=True)

    assert _preheat_states(hass) == ("on", "13:30", "15:00")
    start = hass.states.get(_preheat_entity_id(hass, "select", "battery_preheat_start"))
    end = hass.states.get(_preheat_entity_id(hass, "select", "battery_preheat_end"))
    # Steps of 30 minutes as in the app; the end may be 24:00
    assert start.attributes["options"][:2] == ["00:00", "00:30"]
    assert start.attributes["options"][-1] == "23:30"
    assert end.attributes["options"][0] == "00:30"
    assert end.attributes["options"][-1] == "24:00"


async def test_preheat_unavailable_without_a_task(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    # Never set up in the app: the report holds no task
    entry = await _setup(hass, mqtt=True)

    assert _preheat_states(hass) == (STATE_UNAVAILABLE,) * 3
    with pytest.raises(HomeAssistantError) as error:
        await entry.runtime_data.async_set_preheat(enabled=True)
    assert error.value.translation_key == "preheat_unknown"
    assert FakeMqtt.instances[0].preheat_commands == []


async def test_switch_preheat(hass: HomeAssistant, preheat_cloud: AsyncMock) -> None:
    await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances

    await _switch_preheat(hass, "turn_off")
    assert _preheat_states(hass) == ("off", "13:30", "15:00")
    await _switch_preheat(hass, "turn_on")
    assert _preheat_states(hass) == ("on", "13:30", "15:00")

    # The window and the other values are sent unchanged
    assert client.preheat_commands == [
        PreheatTask(1, 2, 65, enabled=False, start=810, end=900),
        REPORTED,
    ]


async def test_select_preheat_times(
    hass: HomeAssistant, preheat_cloud: AsyncMock
) -> None:
    await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances

    await _select_preheat(hass, "battery_preheat_end", "24:00")
    await _select_preheat(hass, "battery_preheat_start", "06:30")

    assert _preheat_states(hass) == ("on", "06:30", "24:00")
    assert client.preheat_commands == [
        PreheatTask(1, 2, 65, enabled=True, start=810, end=1440),
        PreheatTask(1, 2, 65, enabled=True, start=390, end=1440),
    ]


@pytest.mark.parametrize(
    ("key", "option"),
    [("battery_preheat_start", "15:00"), ("battery_preheat_end", "13:00")],
)
async def test_preheat_start_must_be_before_the_end(
    hass: HomeAssistant, preheat_cloud: AsyncMock, key: str, option: str
) -> None:
    await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances

    # The app refuses this too
    with pytest.raises(ServiceValidationError) as error:
        await _select_preheat(hass, key, option)

    assert error.value.translation_key == "preheat_start_not_before_end"
    assert client.preheat_commands == []
    assert _preheat_states(hass) == ("on", "13:30", "15:00")


async def test_preheat_without_acknowledgement(
    hass: HomeAssistant, preheat_cloud: AsyncMock
) -> None:
    await _setup(hass, mqtt=True)
    FakeMqtt.acknowledge = False

    with (
        patch("custom_components.powerocean.coordinator.COMMAND_TIMEOUT", 0.01),
        pytest.raises(HomeAssistantError) as error,
    ):
        await _switch_preheat(hass, "turn_off")

    assert error.value.translation_key == "not_acknowledged"
    assert _preheat_states(hass) == ("on", "13:30", "15:00")


async def test_preheat_kept_while_the_cloud_is_behind(
    hass: HomeAssistant, preheat_cloud: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances
    await _select_preheat(hass, "battery_preheat_start", "06:30")

    # The cloud still shows 13:30
    await _poll(hass, freezer)
    assert _preheat_states(hass) == ("on", "06:30", "15:00")
    # The next command builds on the new start, not on the cloud's
    await _switch_preheat(hass, "turn_off")
    assert client.preheat_commands[-1] == PreheatTask(
        1, 2, 65, enabled=False, start=390, end=900
    )


async def test_preheat_hold_ends_when_the_cloud_shows_it(
    hass: HomeAssistant, preheat_cloud: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    await _setup(hass, mqtt=True)
    await _switch_preheat(hass, "turn_off")

    with patch(
        "custom_components.powerocean.ecoflow.HAEcoflowApi.fetch_raw",
        return_value=_with_preheat(isEnable=False),
    ):
        await _poll(hass, freezer)
    # Later switched on in the app, only the cloud shows it
    await _poll(hass, freezer)

    assert _preheat_states(hass) == ("on", "13:30", "15:00")


async def test_preheat_hold_ends_after_two_minutes(
    hass: HomeAssistant, preheat_cloud: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    await _setup(hass, mqtt=True)
    await _switch_preheat(hass, "turn_off")

    freezer.tick(timedelta(minutes=2))
    await _poll(hass, freezer)

    # The cloud never showed it: its value counts again
    assert _preheat_states(hass) == ("on", "13:30", "15:00")


async def test_preheat_changed_in_the_app(
    hass: HomeAssistant, preheat_cloud: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances

    # Answer to the query after the app's change: off, 19:00-19:30
    await hass.async_add_executor_job(
        client.callbacks.on_preheat,
        PreheatTask(1, 2, 65, enabled=False, start=1140, end=1170),
    )
    await hass.async_block_till_done()
    assert _preheat_states(hass) == ("off", "19:00", "19:30")

    # The cloud still shows the old setting: the reported one stays
    await _poll(hass, freezer)
    assert _preheat_states(hass) == ("off", "19:00", "19:30")


# -----------------------------
# Charging windows (issue #213)
# -----------------------------

# Two windows as a PowerOcean Plus reported them on 2026-11-28: 02:00-06:00
# with 3000 W, 14:30-16:00 with 1200 W
CHARGE_TASKS = [
    {
        "taskIndex": 1,
        "role": 0,
        "timeParam": 0,
        "isCfg": 2,
        "isEffect": False,
        "timeMode": 65,
        "timeTable": [23593080],
        "type": 1,
        "sysChgDsgPwr": 3000,
        "isEnable": True,
    },
    {
        "taskIndex": 2,
        "role": 0,
        "timeParam": 0,
        "isCfg": 2,
        "isEffect": False,
        "timeMode": 65,
        "timeTable": [62915430],
        "type": 1,
        "sysChgDsgPwr": 1200,
        "isEnable": False,
    },
]
WINDOW_1 = _task(1, 3000, (23593080,), enabled=True)


def _with_charge_tasks(*tasks: dict[str, Any]) -> dict[str, Any]:
    response = copy.deepcopy(RESPONSE)
    report = response["data"]["quota"]["JTS1_EMS_ALL_TIMER_TASK_REPORT"]
    report["timeTaskCfg"] = list(tasks)
    return response


def _changed(index: int, **changes: Any) -> list[dict[str, Any]]:
    return [
        {**task, **changes} if task["taskIndex"] == index else task
        for task in CHARGE_TASKS
    ]


@pytest.fixture
def charge_cloud(cloud: AsyncMock) -> Generator[AsyncMock]:
    """Answer with two charging windows set up in the app."""
    with patch(
        "custom_components.powerocean.ecoflow.HAEcoflowApi.fetch_raw",
        return_value=_with_charge_tasks(*CHARGE_TASKS),
    ):
        yield cloud


def _window_entity_id(hass: HomeAssistant, platform: str, index: int) -> str | None:
    suffix = "_power" if platform == "number" else ""
    return er.async_get(hass).async_get_entity_id(
        platform, DOMAIN, f"{SN}_charge_window_{index}{suffix}"
    )


def _window_states(hass: HomeAssistant, index: int) -> tuple[str, str]:
    switch = _window_entity_id(hass, "switch", index)
    number = _window_entity_id(hass, "number", index)
    assert switch
    assert number
    return hass.states.get(switch).state, hass.states.get(number).state


async def _switch_window(hass: HomeAssistant, index: int, service: str) -> None:
    await hass.services.async_call(
        "switch",
        service,
        {"entity_id": _window_entity_id(hass, "switch", index)},
        blocking=True,
    )


async def _set_window_power(hass: HomeAssistant, index: int, value: float) -> None:
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": _window_entity_id(hass, "number", index), "value": value},
        blocking=True,
    )


async def test_charge_windows_only_with_mqtt(
    hass: HomeAssistant, charge_cloud: AsyncMock
) -> None:
    entry = await _setup(hass, mqtt=True)
    registry = er.async_get(hass)
    for index in (1, 2):
        switch = registry.async_get(_window_entity_id(hass, "switch", index))
        number = registry.async_get(_window_entity_id(hass, "number", index))
        assert switch.translation_key == "charge_window"
        assert number.translation_key == "charge_window_power"
        assert number.entity_category is EntityCategory.CONFIG
        assert switch.entity_category is None

    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "mqtt": False}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    for index in (1, 2):
        assert _window_entity_id(hass, "switch", index) is None
        assert _window_entity_id(hass, "number", index) is None


async def test_no_charge_windows_without_mqtt(
    hass: HomeAssistant, charge_cloud: AsyncMock
) -> None:
    await _setup(hass, mqtt=False)

    assert _window_entity_id(hass, "switch", 1) is None
    assert _window_entity_id(hass, "number", 1) is None


async def test_charge_window_entities(
    hass: HomeAssistant, charge_cloud: AsyncMock
) -> None:
    await _setup(hass, mqtt=True)

    assert _window_states(hass, 1) == ("on", "3000")
    assert _window_states(hass, 2) == ("off", "1200")
    switch = hass.states.get(_window_entity_id(hass, "switch", 1))
    assert switch.attributes["window"] == "02:00-06:00"
    assert switch.attributes["friendly_name"] == "PowerOcean Charging window 1"
    number = hass.states.get(_window_entity_id(hass, "number", 2))
    assert number.attributes["friendly_name"] == "PowerOcean Charging window 2 power"
    assert number.attributes["unit_of_measurement"] == "W"
    # As the app offers it: 100 W per battery pack (two in the fixture), up
    # to the maximum input power the system reports
    assert (number.attributes["min"], number.attributes["step"]) == (200, 100)
    assert number.attributes["max"] == 10000


async def test_charge_window_power_range_kept_without_values(
    hass: HomeAssistant, charge_cloud: AsyncMock
) -> None:
    """A response without the limits (issue #210) keeps the range."""
    response = _with_charge_tasks(*CHARGE_TASKS)
    response["data"]["quota"]["JTS1_EMS_CHANGE_REPORT"]["poAiSchedule"][
        "pcsMaxInPwr"
    ] = 8000.0
    response["data"]["quota"]["JTS1_EMS_CHANGE_REPORT"]["bpOnlineSum"] = 3
    incomplete = copy.deepcopy(response)
    del incomplete["data"]["quota"]["JTS1_EMS_CHANGE_REPORT"]
    with patch(
        "custom_components.powerocean.ecoflow.HAEcoflowApi.fetch_raw",
        side_effect=[response, incomplete],
    ):
        entry = await _setup(hass, mqtt=True)
        number = _window_entity_id(hass, "number", 1)
        assert number
        state = hass.states.get(number)
        assert (state.attributes["min"], state.attributes["max"]) == (300, 8000)

        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        assert entry.runtime_data.last_update_success

    state = hass.states.get(number)
    assert (state.attributes["min"], state.attributes["max"]) == (300, 8000)


async def test_no_charge_windows_without_a_window(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    await _setup(hass, mqtt=True)

    assert _window_entity_id(hass, "switch", 1) is None


async def test_switch_charge_window(
    hass: HomeAssistant, charge_cloud: AsyncMock
) -> None:
    await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances

    await _switch_window(hass, 1, "turn_off")
    assert _window_states(hass, 1) == ("off", "3000")
    await _switch_window(hass, 2, "turn_on")
    assert _window_states(hass, 2) == ("on", "1200")

    # Only the state is sent, as the app does
    assert client.charge_task_commands == [(1, 0), (2, 1)]


async def test_set_charge_window_power(
    hass: HomeAssistant, charge_cloud: AsyncMock
) -> None:
    await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances

    await _set_window_power(hass, 1, 4500)
    await _set_window_power(hass, 2, 800)

    assert _window_states(hass, 1) == ("on", "4500")
    assert _window_states(hass, 2) == ("off", "800")
    # The whole window with its state, the rest as reported
    assert client.charge_task_commands == [
        _task(1, 4500, (23593080,), enabled=True),
        _task(2, 800, (62915430,), enabled=False),
    ]


async def test_charge_window_without_acknowledgement(
    hass: HomeAssistant, charge_cloud: AsyncMock
) -> None:
    await _setup(hass, mqtt=True)
    FakeMqtt.acknowledge = False

    with (
        patch("custom_components.powerocean.coordinator.COMMAND_TIMEOUT", 0.01),
        pytest.raises(HomeAssistantError) as error,
    ):
        await _switch_window(hass, 1, "turn_off")

    assert error.value.translation_key == "not_acknowledged"
    assert _window_states(hass, 1) == ("on", "3000")


async def test_unknown_charge_window(
    hass: HomeAssistant, charge_cloud: AsyncMock
) -> None:
    entry = await _setup(hass, mqtt=True)

    with pytest.raises(HomeAssistantError) as error:
        await entry.runtime_data.async_set_charge_task(3, enabled=True)

    assert error.value.translation_key == "charge_task_unknown"
    assert FakeMqtt.instances[0].charge_task_commands == []


async def test_charge_window_kept_while_the_cloud_is_behind(
    hass: HomeAssistant, charge_cloud: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances
    await _set_window_power(hass, 1, 4500)

    # The cloud still shows 3000 W
    await _poll(hass, freezer)
    assert _window_states(hass, 1) == ("on", "4500")
    # The next command builds on the new power
    await _switch_window(hass, 1, "turn_off")
    await _set_window_power(hass, 1, 5000)
    assert client.charge_task_commands[-1] == _task(1, 5000, (23593080,), enabled=False)


async def test_charge_window_hold_ends_when_the_cloud_shows_it(
    hass: HomeAssistant, charge_cloud: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    await _setup(hass, mqtt=True)
    await _switch_window(hass, 1, "turn_off")

    with patch(
        "custom_components.powerocean.ecoflow.HAEcoflowApi.fetch_raw",
        return_value=_with_charge_tasks(*_changed(1, isEnable=False)),
    ):
        await _poll(hass, freezer)
    # Later switched on in the app, only the cloud shows it
    await _poll(hass, freezer)

    assert _window_states(hass, 1) == ("on", "3000")


async def test_charge_window_hold_ends_after_two_minutes(
    hass: HomeAssistant, charge_cloud: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    await _setup(hass, mqtt=True)
    await _switch_window(hass, 1, "turn_off")

    freezer.tick(timedelta(minutes=2))
    await _poll(hass, freezer)

    # The cloud never showed it: its value counts again
    assert _window_states(hass, 1) == ("on", "3000")


async def test_charge_window_changed_in_the_app(
    hass: HomeAssistant, charge_cloud: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances

    # Answer to the app's query after its change: off, 2500 W
    await hass.async_add_executor_job(
        client.callbacks.on_charge_task,
        _task(1, 2500, (23593080,), enabled=False),
    )
    await hass.async_block_till_done()
    assert _window_states(hass, 1) == ("off", "2500")

    # The cloud still shows the old setting: the reported one stays
    await _poll(hass, freezer)
    assert _window_states(hass, 1) == ("off", "2500")


async def test_charge_window_unknown_to_the_cloud_is_not_added_via_mqtt(
    hass: HomeAssistant, charge_cloud: AsyncMock
) -> None:
    await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances

    await hass.async_add_executor_job(
        client.callbacks.on_charge_task,
        _task(3, 2500, (23593080,), enabled=True),
    )
    await hass.async_block_till_done()

    assert _window_entity_id(hass, "switch", 3) is None


async def test_charge_window_added_and_deleted_in_the_app(
    hass: HomeAssistant, cloud: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    await _setup(hass, mqtt=True)
    assert _window_entity_id(hass, "switch", 1) is None

    # Set up in the app
    with patch(
        "custom_components.powerocean.ecoflow.HAEcoflowApi.fetch_raw",
        return_value=_with_charge_tasks(CHARGE_TASKS[0]),
    ):
        await _poll(hass, freezer)
    assert _window_states(hass, 1) == ("on", "3000")
    assert _window_entity_id(hass, "switch", 2) is None

    # Deleted in the app
    await _poll(hass, freezer)
    assert _window_states(hass, 1) == (STATE_UNAVAILABLE, STATE_UNAVAILABLE)


# -----------------------------
# Confirmed settings and the HTTP response
# -----------------------------


async def _poll(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Let the next HTTP request run (scan interval 10 s)."""
    freezer.tick(timedelta(seconds=10))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


def _with_led(value: int) -> dict[str, Any]:
    response = copy.deepcopy(RESPONSE)
    response["data"]["quota"]["JTS1_EMS_CHANGE_REPORT"]["emsCtrlLedBright"] = value
    return response


async def test_set_led_brightness_kept_while_the_cloud_is_behind(
    hass: HomeAssistant, cloud: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    await _setup(hass, mqtt=True)

    await _set_led(hass, 40)
    # The cloud still shows the old value
    await _poll(hass, freezer)

    assert _led_state(hass) == "40"


async def test_set_led_brightness_hold_ends_when_the_cloud_shows_it(
    hass: HomeAssistant, cloud: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    await _setup(hass, mqtt=True)
    await _set_led(hass, 40)

    with patch(
        "custom_components.powerocean.ecoflow.HAEcoflowApi.fetch_raw",
        return_value=_with_led(40),
    ):
        await _poll(hass, freezer)
    # Later changed in the app, only the cloud shows it
    with patch(
        "custom_components.powerocean.ecoflow.HAEcoflowApi.fetch_raw",
        return_value=_with_led(70),
    ):
        await _poll(hass, freezer)

    assert _led_state(hass) == "70"


async def test_set_led_brightness_hold_ends_after_two_minutes(
    hass: HomeAssistant, cloud: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    await _setup(hass, mqtt=True)
    await _set_led(hass, 40)

    freezer.tick(timedelta(minutes=2))
    await _poll(hass, freezer)

    # The cloud never showed it: its value counts again
    assert _led_state(hass) == "10"


async def test_backup_reserve_kept_for_the_next_command(
    hass: HomeAssistant, cloud: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances

    await _set_backup(hass, 16)
    # The cloud still shows the old backup reserve 5
    await _poll(hass, freezer)
    await _set_solar(hass, 80)

    # Not (100, 5, 80): that would undo the backup reserve on the system
    assert client.soc_limit_commands == [(100, 16, 100), (100, 16, 80)]
    assert _backup_state(hass) == "16"


async def test_reported_setting_kept_while_the_cloud_is_behind(
    hass: HomeAssistant, cloud: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    await _setup(hass, mqtt=True)
    (client,) = FakeMqtt.instances

    # Changed in the app: the system reports it before the cloud shows it
    await _report(hass, client, {"devSoc": 77})
    await _poll(hass, freezer)

    assert _solar_state(hass) == "77"


# -----------------------------
# Live power values (energy stream)
# -----------------------------

# Energy stream report as captured at noon (see unit/test_mqtt.py)
STREAM = {
    "sysLoadPwr": 1760.0,
    "sysGridPwr": 10.0,
    "mpptPwr": 1110.0,
    "bpPwr": -640.0,
    "pv1Pwr": 760.0,
    "pv2Pwr": 340.0,
    "bpSoc": 40,
}
HEARTBEAT = f"{SN}_JTS1_EMS_HEARTBEAT_mpptHeartBeat"
# What the report changes: values under "data", PV strings, calculated flows
STREAM_DATAPOINTS = {
    f"{SN}_sysLoadPwr": 1760.0,
    f"{SN}_sysGridPwr": 10.0,
    f"{SN}_mpptPwr": 1110.0,
    f"{SN}_bpPwr": -640.0,
    f"{SN}_JTS1_ENERGY_STREAM_REPORT_pv1Pwr": 760.0,
    f"{SN}_JTS1_ENERGY_STREAM_REPORT_pv2Pwr": 340.0,
    f"{HEARTBEAT}_mpptPv_pwrTotal": 1110.0,
    f"{HEARTBEAT}_housePower": 1760.0,
    f"{HEARTBEAT}_gridPower": 10.0,
    f"{HEARTBEAT}_solarToHouse": 1110.0,
    f"{HEARTBEAT}_batteryToHouse": 640.0,
    f"{HEARTBEAT}_gridToHouse": 10.0,
    f"{HEARTBEAT}_solarToBattery": 0.0,
    f"{HEARTBEAT}_solarToGrid": 0.0,
}


async def _stream(hass: HomeAssistant, client: FakeMqtt) -> None:
    await hass.async_add_executor_job(client.callbacks.on_energy_stream, STREAM)
    await hass.async_block_till_done()


def _stream_values(entry: MockConfigEntry) -> dict[str, Any]:
    data = entry.runtime_data.data
    return {unique_id: data.get(unique_id) for unique_id in STREAM_DATAPOINTS}


@pytest.mark.parametrize("live_power", [None, False])
async def test_live_power_off_by_default(
    hass: HomeAssistant,
    cloud: AsyncMock,
    freezer: FrozenDateTimeFactory,
    live_power: bool | None,  # noqa: FBT001 (pytest parameter)
) -> None:
    await _setup(hass, mqtt=True, live_power=live_power)
    (client,) = FakeMqtt.instances

    freezer.tick(timedelta(seconds=60))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert client.energy_stream_requests == 0


async def test_live_power_needs_mqtt(hass: HomeAssistant, cloud: AsyncMock) -> None:
    await _setup(hass, mqtt=False, live_power=True)

    assert FakeMqtt.instances == []


async def test_live_power_requests_the_stream_every_20_seconds(
    hass: HomeAssistant, cloud: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _setup(hass, mqtt=True, live_power=True)
    (client,) = FakeMqtt.instances
    # Right after connecting
    assert client.energy_stream_requests == 1

    freezer.tick(timedelta(seconds=20))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert client.energy_stream_requests == 2

    # Unloaded: no more requests
    assert await hass.config_entries.async_unload(entry.entry_id)
    freezer.tick(timedelta(seconds=20))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert client.energy_stream_requests == 2


async def test_energy_stream_updates_the_existing_sensors(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    entry = await _setup(hass, mqtt=True, live_power=True)
    (client,) = FakeMqtt.instances
    entities = len(er.async_get(hass).entities)
    datapoints = set(entry.runtime_data.data)

    await _stream(hass, client)

    assert _stream_values(entry) == STREAM_DATAPOINTS
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{SN}_sysLoadPwr"
    )
    assert hass.states.get(entity_id).state == "1760.0"
    # No new entities, no datapoints the HTTP response does not have
    assert len(er.async_get(hass).entities) == entities
    assert set(entry.runtime_data.data) == datapoints
    assert f"{SN}_bpSoc" not in entry.runtime_data.data


async def test_energy_stream_kept_while_the_cloud_is_behind(
    hass: HomeAssistant, cloud: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _setup(hass, mqtt=True, live_power=True)
    (client,) = FakeMqtt.instances

    await _stream(hass, client)
    # The next HTTP request shows the older values of the cloud
    await _poll(hass, freezer)

    assert _stream_values(entry) == STREAM_DATAPOINTS


async def test_energy_stream_hold_ends_after_30_seconds(
    hass: HomeAssistant, cloud: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _setup(hass, mqtt=True, live_power=True)
    (client,) = FakeMqtt.instances

    await _stream(hass, client)
    # No more reports (e.g. connection lost): the cloud's values count again
    freezer.tick(timedelta(seconds=30))
    await _poll(hass, freezer)

    assert entry.runtime_data.data[f"{SN}_sysLoadPwr"] == 692.0


async def test_energy_stream_ignored_in_dual_installations(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    response = json.loads(
        (FIXTURES_DIR / "response_modified_po_dual.json").read_text("utf-8")
    )
    with patch(
        "custom_components.powerocean.ecoflow.HAEcoflowApi.fetch_raw",
        return_value=response,
    ):
        entry = await _setup(hass, mqtt=True, live_power=True)
    (client,) = FakeMqtt.instances
    before = dict(entry.runtime_data.data)

    await _stream(hass, client)

    assert entry.runtime_data.data == before


# -----------------------------
# PowerOcean Plus (issue #196)
# -----------------------------

PLUS_RESPONSE = json.loads(
    (FIXTURES_DIR / "response_modified_po_plus_feature.json").read_text("utf-8")
)


async def _setup_plus(hass: HomeAssistant) -> MockConfigEntry:
    with patch(
        "custom_components.powerocean.ecoflow.HAEcoflowApi.fetch_raw",
        return_value=PLUS_RESPONSE,
    ):
        return await _setup(hass, mqtt=True, model_id="87")


async def test_plus_has_all_settings(hass: HomeAssistant, cloud: AsyncMock) -> None:
    await _setup_plus(hass)

    assert _led_entity_id(hass)
    assert _backup_entity_id(hass)
    assert _solar_entity_id(hass)
    assert _save_entity_id(hass)
    assert er.async_get(hass).async_get_entity_id(
        "switch", DOMAIN, f"{SN}_battery_preheat"
    )


async def test_plus_sends_the_charge_limit_of_the_app(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    await _setup_plus(hass)
    (client,) = FakeMqtt.instances
    # From the EMS change report of the HTTP response, no charge limit
    assert _backup_state(hass) == "10"
    assert _solar_state(hass) == "100"

    await _set_backup(hass, 55)
    await _set_solar(hass, 90)

    # Charge limit 100, as the app sends it to a PowerOcean Plus
    assert client.soc_limit_commands == [(100, 55, 100), (100, 55, 90)]


async def test_plus_battery_save_mode_with_the_zone_of_the_time_zone(
    hass: HomeAssistant, cloud: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    # In France, when the app sent sysZone 4 (issue #196)
    freezer.move_to("2026-11-22T15:57:19+00:00")
    await hass.config.async_update(time_zone="Europe/Paris")
    entry = await _setup_plus(hass)
    (client,) = FakeMqtt.instances
    assert _save_state(hass) == STATE_UNAVAILABLE

    # As the Plus reports it: field 300 of the EMS change report, field 301
    # (1, not the sysZone of the app) is not used
    await _report(hass, client, {"batterySaveMode": 0})
    assert _save_state(hass) == "off"
    await _switch_save(hass, "turn_on")

    # UTC+1 in quarter hours, as the app sent it
    assert client.battery_save_commands == [(1, 4)]
    assert _save_state(hass) == "on"
    assert entry.runtime_data.setting("sysZone") == 4


async def test_plus_battery_save_mode_unavailable_west_of_utc(
    hass: HomeAssistant, cloud: AsyncMock
) -> None:
    await hass.config.async_update(time_zone="America/New_York")
    entry = await _setup_plus(hass)
    (client,) = FakeMqtt.instances
    await _report(hass, client, {"batterySaveMode": 0})

    # How the app sends a negative offset is not known
    assert _save_state(hass) == STATE_UNAVAILABLE
    with pytest.raises(HomeAssistantError) as error:
        await entry.runtime_data.async_set_battery_save_mode(enabled=True)
    assert error.value.translation_key == "sys_zone_unknown"
    assert client.battery_save_commands == []
