"""test_device_info: device info as dict (HA < 2026.12) and dataclass (since)."""

from dataclasses import dataclass, field
from typing import Any

from custom_components.powerocean.const import DOMAIN, PORTAL_URL
from custom_components.powerocean.devices import Device
from custom_components.powerocean.models import device_info, device_info_values

DEVICE = Device(sn="SN_INVERTERBOX01", name="PowerOcean SN_INVERTERBOX01", model="M")


def test_device_info_fields() -> None:
    info = device_info(DEVICE)

    assert device_info_values(info) == {
        "identifiers": {(DOMAIN, "SN_INVERTERBOX01")},
        "serial_number": "SN_INVERTERBOX01",
        "name": "PowerOcean SN_INVERTERBOX01",
        "manufacturer": "EcoFlow",
        "model": "M",
        "configuration_url": PORTAL_URL,
    }


def test_device_info_with_model_id_and_firmware() -> None:
    device = Device(sn="SN_METER01", name="Smart Meter", model="M", model_id="13")

    values = device_info_values(device_info(device, "1.0.2.3"))

    assert values["model_id"] == "13"
    assert values["sw_version"] == "1.0.2.3"


@dataclass
class _DataclassDeviceInfo:
    """
    Stands in for DeviceInfo since Home Assistant 2026.12.

    Without dict access: dict(info) fails, only as_dict() works.
    """

    values: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return dict(self.values)


def test_device_info_values_of_dataclass() -> None:
    info = _DataclassDeviceInfo({"name": "PowerOcean", "model": "M"})

    assert device_info_values(info) == {"name": "PowerOcean", "model": "M"}  # type: ignore[arg-type]
