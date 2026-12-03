"""serialize_structure."""

from typing import Any

from custom_components.powerocean.const import DOMAIN
from custom_components.powerocean.models import (
    PowerOceanEndPoint,
    device_info_values,
)


def serialize_structure(endpoints: dict[str, Any]) -> dict:
    """
    Serialize PowerOcean structure for golden-master testing.

    - No values
    - No Home Assistant objects
    - Stable ordering
    """
    result: dict[str, dict] = {}

    for device_sn, endpoint in endpoints.items():
        result[device_sn] = {
            "device": _serialize_device(endpoint),
            "sensors": serialize_endpoint(endpoint),
        }

    return dict(sorted(result.items()))


def _serialize_device(endpoint: PowerOceanEndPoint) -> dict:
    device_info = getattr(endpoint, "device_info", None)

    if not device_info:
        return {}

    values = device_info_values(device_info)
    return {
        "sn": values.get("serial_number"),
        "model": values.get("model"),
        "manufacturer": values.get("manufacturer"),
        "via_device": (DOMAIN, endpoint.via_serial) if endpoint.via_serial else None,
    }


def serialize_endpoint(endpoint: PowerOceanEndPoint) -> dict:
    """Serialize PowerOceanEndPoint."""
    return {
        "internal_unique_id": endpoint.internal_unique_id,
        "serial": endpoint.serial,
        "name": endpoint.name,
        "friendly_name": endpoint.friendly_name,
        "unit": endpoint.cls,
        "description": endpoint.description,
        "icon": endpoint.icon,
    }
