# custom_components/braiins_os_plus/sensor.py
"""Braiins OS+ integration sensor entities."""

import logging
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfPower, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

TERAHASH_PER_SECOND = "TH/s"
JOULE_PER_TERAHASH = "J/TH"

TUNER_STATES = {
    0: "unspecified",
    1: "disabled",
    2: "stable",
    3: "tuning",
    4: "error",
    5: "continuous",
    6: "preheat",
}


def _efficiency_profile_points(coordinator) -> list[dict[str, Any]]:
    """Return efficiency profile points from the coordinator data."""
    return coordinator.data.get("efficiency_profile", {}).get("points", [])


def _number_from_path(data: dict[str, Any], *path: str) -> float | None:
    """Return a numeric value from a nested dictionary path."""
    value: Any = data
    for key in path:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    if value is None:
        return None
    return float(value)


def _profile_range(coordinator, *path: str) -> tuple[float | None, float | None]:
    """Return min and max numeric values for an efficiency profile point path."""
    values = [
        value
        for point in _efficiency_profile_points(coordinator)
        if (value := _number_from_path(point, *path)) is not None
    ]
    if not values:
        return None, None
    return min(values), max(values)


def _pool_groups(coordinator) -> list[dict[str, Any]]:
    """Return configured pool groups."""
    pools = coordinator.data.get("pools", [])
    return pools if isinstance(pools, list) else []


def _all_pools(coordinator) -> list[dict[str, Any]]:
    """Return all pools from all configured pool groups."""
    return [
        pool
        for group in _pool_groups(coordinator)
        for pool in group.get("pools", [])
        if isinstance(pool, dict)
    ]


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Braiins OS+ sensors from a config entry."""
    coordinator = hass.data[DOMAIN][config_entry.entry_id]["coordinator"]

    sensors = []

    hashboards = (coordinator.data.get("hashboards") or []) if coordinator.data else []
    has_water_inlet = any(
        _board_temp(board, "lowest_water_inlet_temp") is not None
        for board in hashboards
    )
    has_water_outlet = any(
        _board_temp(board, "highest_water_outlet_temp") is not None
        for board in hashboards
    )

    # Create sensors for each hashboard if data is available on first load
    for board in hashboards:
        board_id = board.get("id") if isinstance(board, dict) else None
        if board_id is not None:
            sensors.extend(
                [
                    HashboardChipTempSensor(coordinator, board_id),
                    HashboardBoardTempSensor(coordinator, board_id),
                    HashboardInletTempSensor(coordinator, board_id),
                    HashboardOutletTempSensor(coordinator, board_id),
                    HashboardHashrateSensor(coordinator, board_id),
                ]
            )
            if has_water_inlet:
                sensors.append(HashboardWaterInletTempSensor(coordinator, board_id))
            if has_water_outlet:
                sensors.append(HashboardWaterOutletTempSensor(coordinator, board_id))

    # --- Per-Fan Sensors ---
    if coordinator.data and (cooling := coordinator.data.get("cooling")):
        for fan in cooling.get("fans", []):
            fan_pos = fan.get("position")
            if fan_pos is not None:
                sensors.append(MinerFanSensor(coordinator, fan_pos))
                sensors.append(MinerFanPercentSensor(coordinator, fan_pos))

    # Create aggregate and stats sensors
    sensors.extend(
        [
            TotalHashrateSensor(coordinator),
            HighestChipTempSensor(coordinator),
            HighestBoardTempSensor(coordinator),
            LowestInletTempSensor(coordinator),
            HighestOutletTempSensor(coordinator),
            MinerConsumptionSensor(coordinator),
            MinerEfficiencySensor(coordinator),
            ApiVersionSensor(coordinator),
            MinerErrorCountSensor(coordinator),
            TunerStateSensor(coordinator),
            EfficiencyProfilePointCountSensor(coordinator),
            EfficiencyProfileMinPowerTargetSensor(coordinator),
            EfficiencyProfileMaxPowerTargetSensor(coordinator),
            EfficiencyProfileMinHashrateSensor(coordinator),
            EfficiencyProfileMaxHashrateSensor(coordinator),
            PoolGroupCountSensor(coordinator),
            PoolCountSensor(coordinator),
            ActivePoolSensor(coordinator),
        ]
    )

    if has_water_inlet:
        sensors.append(LowestWaterInletTempSensor(coordinator))
    if has_water_outlet:
        sensors.append(HighestWaterOutletTempSensor(coordinator))

    async_add_entities(sensors)


class BraiinsSensor(CoordinatorEntity, SensorEntity):
    """Base class for a Braiins OS+ sensor."""

    def __init__(self, coordinator, entity_suffix: str) -> None:
        """Initialize the Braiins OS+ sensor."""
        super().__init__(coordinator)
        self._config_entry = coordinator.config_entry
        self._attr_has_entity_name = True
        self._attr_unique_id = f"{self._config_entry.entry_id}_{entity_suffix}"

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information for this miner."""

        data = self.coordinator.data.get("details", {})
        ident = data.get("miner_identity", {})

        return DeviceInfo(
            identifiers={(DOMAIN, self._config_entry.entry_id)},
            name=data.get("hostname")
            or f"Braiins OS+ Miner ({self._config_entry.data['miner_ip']})",
            manufacturer="Braiins",
            model=ident.get("miner_model") or "Miner with Braiins OS+",
            sw_version=(data.get("bos_version") or {}).get("current"),
            hw_version=(data.get("psu_info") or {}).get("model_name"),
            configuration_url=f"http://{self._config_entry.data['miner_ip']}",
            connections={("mac", data.get("mac_address"))}
            if data.get("mac_address")
            else None,
        )

    @property
    def available(self) -> bool:
        """Return True if the coordinator has data."""
        return super().available and self.coordinator.data is not None


# --- Aggregate and Stats Sensors ---


class MinerConsumptionSensor(BraiinsSensor):
    """Sensor for the miner's power consumption."""

    def __init__(self, coordinator) -> None:
        """Initialize the miner consumption sensor."""
        super().__init__(coordinator, "miner_consumption")
        self._attr_name = "Miner Consumption"
        self._attr_device_class = SensorDeviceClass.POWER
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_native_unit_of_measurement = UnitOfPower.WATT

    @property
    def native_value(self) -> int | None:
        """Return the power consumption in Watts."""
        stats = self.coordinator.data.get("stats", {})
        power_stats = stats.get("power_stats", {})
        if consumption := power_stats.get("approximated_consumption"):
            return consumption.get("watt", 0)
        return 0


class MinerEfficiencySensor(BraiinsSensor):
    """Sensor for the miner's efficiency."""

    def __init__(self, coordinator) -> None:
        """Initialize the miner efficiency sensor."""
        super().__init__(coordinator, "miner_efficiency")
        self._attr_name = "Miner Efficiency"
        self._attr_native_unit_of_measurement = JOULE_PER_TERAHASH
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_icon = "mdi:flash"

    @property
    def native_value(self) -> float | None:
        """Return the efficiency in J/TH."""
        stats = self.coordinator.data.get("stats", {})
        power_stats = stats.get("power_stats", {})

        efficiency_data = power_stats.get("efficiency")
        if efficiency_data:
            val = efficiency_data.get("joule_per_terahash")
            if val is not None:
                return round(float(val), 2)

        return 0.0


class ApiVersionSensor(BraiinsSensor):
    """Diagnostic sensor for the Braiins OS Public API version."""

    def __init__(self, coordinator) -> None:
        """Initialize the API version sensor."""
        super().__init__(coordinator, "api_version")
        self._attr_name = "API Version"
        self._attr_icon = "mdi:api"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> str | None:
        """Return the Public API version as major.minor.patch."""
        version = self.coordinator.data.get("version", {})
        major = version.get("major")
        minor = version.get("minor")
        patch = version.get("patch")
        if major is None or minor is None or patch is None:
            return None
        return f"{major}.{minor}.{patch}"


class MinerErrorCountSensor(BraiinsSensor):
    """Diagnostic sensor for the number of current miner errors."""

    def __init__(self, coordinator) -> None:
        """Initialize the miner error count sensor."""
        super().__init__(coordinator, "miner_error_count")
        self._attr_name = "Miner Error Count"
        self._attr_icon = "mdi:alert-circle-outline"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> int:
        """Return the number of current miner errors."""
        return len(self.coordinator.data.get("errors", {}).get("errors", []))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return error details for diagnostics."""
        errors = self.coordinator.data.get("errors", {}).get("errors", [])
        return {"errors": errors}


class TunerStateSensor(BraiinsSensor):
    """Diagnostic sensor for the Braiins tuner state."""

    def __init__(self, coordinator) -> None:
        """Initialize the tuner state sensor."""
        super().__init__(coordinator, "tuner_state")
        self._attr_name = "Tuner State"
        self._attr_icon = "mdi:tune-variant"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> str | None:
        """Return the overall tuner state as a readable enum label."""
        raw_state = self.coordinator.data.get("tuner_state", {}).get(
            "overall_tuner_state"
        )
        if raw_state is None:
            return None
        return TUNER_STATES.get(raw_state, f"unknown_{raw_state}")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return detailed tuner mode state for diagnostics."""
        tuner_state = self.coordinator.data.get("tuner_state", {})
        raw_state = tuner_state.get("overall_tuner_state")
        return {
            "raw_state": raw_state,
            "mode_state": tuner_state.get("mode_state"),
        }


class EfficiencyProfilePointCountSensor(BraiinsSensor):
    """Diagnostic sensor for the number of efficiency profile points."""

    def __init__(self, coordinator) -> None:
        """Initialize the efficiency profile point count sensor."""
        super().__init__(coordinator, "efficiency_profile_points")
        self._attr_name = "Efficiency Profile Points"
        self._attr_icon = "mdi:chart-line"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> int:
        """Return the number of available efficiency profile points."""
        return len(self.coordinator.data.get("efficiency_profile", {}).get("points", []))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return efficiency profile points for diagnostics and advanced automations."""
        points = _efficiency_profile_points(self.coordinator)
        return {"points": points}


class EfficiencyProfileMinPowerTargetSensor(BraiinsSensor):
    """Diagnostic sensor for the minimum profile power target."""

    def __init__(self, coordinator) -> None:
        """Initialize the minimum profile power target sensor."""
        super().__init__(coordinator, "efficiency_profile_min_power_target")
        self._attr_name = "Efficiency Profile Min Power Target"
        self._attr_device_class = SensorDeviceClass.POWER
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_native_unit_of_measurement = UnitOfPower.WATT
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> int | None:
        """Return the lowest power target in the efficiency profile."""
        min_value, _ = _profile_range(self.coordinator, "power_target", "watt")
        return int(min_value) if min_value is not None else None


class EfficiencyProfileMaxPowerTargetSensor(BraiinsSensor):
    """Diagnostic sensor for the maximum profile power target."""

    def __init__(self, coordinator) -> None:
        """Initialize the maximum profile power target sensor."""
        super().__init__(coordinator, "efficiency_profile_max_power_target")
        self._attr_name = "Efficiency Profile Max Power Target"
        self._attr_device_class = SensorDeviceClass.POWER
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_native_unit_of_measurement = UnitOfPower.WATT
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> int | None:
        """Return the highest power target in the efficiency profile."""
        _, max_value = _profile_range(self.coordinator, "power_target", "watt")
        return int(max_value) if max_value is not None else None


class EfficiencyProfileMinHashrateSensor(BraiinsSensor):
    """Diagnostic sensor for the minimum profile hashrate."""

    def __init__(self, coordinator) -> None:
        """Initialize the minimum profile hashrate sensor."""
        super().__init__(coordinator, "efficiency_profile_min_hashrate")
        self._attr_name = "Efficiency Profile Min Hashrate"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_icon = "mdi:speedometer-slow"
        self._attr_native_unit_of_measurement = TERAHASH_PER_SECOND
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> float | None:
        """Return the lowest hashrate in the efficiency profile."""
        min_value, _ = _profile_range(
            self.coordinator, "hashrate", "terahash_per_second"
        )
        return round(min_value, 2) if min_value is not None else None


class EfficiencyProfileMaxHashrateSensor(BraiinsSensor):
    """Diagnostic sensor for the maximum profile hashrate."""

    def __init__(self, coordinator) -> None:
        """Initialize the maximum profile hashrate sensor."""
        super().__init__(coordinator, "efficiency_profile_max_hashrate")
        self._attr_name = "Efficiency Profile Max Hashrate"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_icon = "mdi:speedometer"
        self._attr_native_unit_of_measurement = TERAHASH_PER_SECOND
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> float | None:
        """Return the highest hashrate in the efficiency profile."""
        _, max_value = _profile_range(
            self.coordinator, "hashrate", "terahash_per_second"
        )
        return round(max_value, 2) if max_value is not None else None


class PoolGroupCountSensor(BraiinsSensor):
    """Diagnostic sensor for the number of configured pool groups."""

    def __init__(self, coordinator) -> None:
        """Initialize the pool group count sensor."""
        super().__init__(coordinator, "pool_group_count")
        self._attr_name = "Pool Groups"
        self._attr_icon = "mdi:server-network"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> int:
        """Return the number of configured pool groups."""
        return len(_pool_groups(self.coordinator))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return pool groups for diagnostics."""
        return {"pool_groups": _pool_groups(self.coordinator)}


class PoolCountSensor(BraiinsSensor):
    """Diagnostic sensor for the number of configured pools."""

    def __init__(self, coordinator) -> None:
        """Initialize the pool count sensor."""
        super().__init__(coordinator, "pool_count")
        self._attr_name = "Pool Count"
        self._attr_icon = "mdi:server"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> int:
        """Return the number of configured pools."""
        return len(_all_pools(self.coordinator))


class ActivePoolSensor(BraiinsSensor):
    """Diagnostic sensor for the active pool."""

    def __init__(self, coordinator) -> None:
        """Initialize the active pool sensor."""
        super().__init__(coordinator, "active_pool")
        self._attr_name = "Pool Active"
        self._attr_icon = "mdi:server-network"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> str | None:
        """Return the active pool URL."""
        for pool in _all_pools(self.coordinator):
            if pool.get("active"):
                return pool.get("url")
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return active pool details."""
        for group in _pool_groups(self.coordinator):
            for pool in group.get("pools", []):
                if isinstance(pool, dict) and pool.get("active"):
                    return {
                        "group_uid": group.get("uid"),
                        "group_name": group.get("name"),
                        "pool": pool,
                    }
        return {}


class TotalHashrateSensor(BraiinsSensor):
    """Sensor for the total real hashrate of all boards."""

    def __init__(self, coordinator) -> None:
        """Initialize the total hashrate sensor."""
        super().__init__(coordinator, "total_hashrate")
        self._attr_name = "Total Hashrate"
        self._attr_native_unit_of_measurement = TERAHASH_PER_SECOND
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_icon = "mdi:speedometer"

    @property
    def native_value(self) -> float | None:
        """Return the total hashrate in TH/s."""
        if self.coordinator.data and (
            hashboards := self.coordinator.data.get("hashboards")
        ):
            total_ghs = sum(
                board.get("stats", {})
                .get("real_hashrate", {})
                .get("last_5s", {})
                .get("gigahash_per_second", 0)
                for board in hashboards
            )
            return round(total_ghs / 1000, 2)
        return None


class HighestChipTempSensor(BraiinsSensor):
    """Sensor for the highest chip temperature across all boards."""

    def __init__(self, coordinator) -> None:
        """Initialize the highest chip temperature sensor."""
        super().__init__(coordinator, "highest_chip_temp")
        self._attr_name = "Chip Temperature"
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> float | None:
        """Return the highest chip temperature across all boards."""
        cooling = self.coordinator.data.get("cooling", {})
        return (
            cooling.get("highest_temperature", {})
            .get("temperature", {})
            .get("degree_c")
        )


class HighestBoardTempSensor(BraiinsSensor):
    """Sensor for the highest board temperature across all boards."""

    def __init__(self, coordinator) -> None:
        """Initialize the highest board temperature sensor."""
        super().__init__(coordinator, "highest_board_temp")
        self._attr_name = "Board Temperature"
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> float | None:
        """Return the highest board temperature across all boards."""
        if not self.coordinator.data:
            return None

        hashboards = self.coordinator.data.get("hashboards")
        if not hashboards:
            return None

        temps = []
        for board in hashboards:
            # Defensive check: ensure board is not None and board_temp is not None
            if board and (bt := board.get("board_temp")):
                val = bt.get("degree_c")
                if val is not None:
                    temps.append(float(val))

        return max(temps) if temps else None


def _board_temp(board: dict[str, Any] | None, key: str) -> float | None:
    """Return a temperature in degrees C from a hashboard for the given key."""
    if not isinstance(board, dict):
        return None
    temp = board.get(key)
    if isinstance(temp, dict) and (val := temp.get("degree_c")) is not None:
        return float(val)
    return None


def _board_temps(coordinator, key: str) -> list[float]:
    """Return a per-board temperature field in degrees C across all boards."""
    if not coordinator.data:
        return []
    return [
        val
        for board in coordinator.data.get("hashboards") or []
        if (val := _board_temp(board, key)) is not None
    ]


class LowestInletTempSensor(BraiinsSensor):
    """Sensor for the lowest air/board inlet temperature across all boards."""

    def __init__(self, coordinator) -> None:
        """Initialize the lowest inlet temperature sensor."""
        super().__init__(coordinator, "lowest_inlet_temp")
        self._attr_name = "Inlet Temperature"
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> float | None:
        """Return the lowest inlet temperature across all boards."""
        temps = _board_temps(self.coordinator, "lowest_inlet_temp")
        return min(temps) if temps else None


class HighestOutletTempSensor(BraiinsSensor):
    """Sensor for the highest air/board outlet temperature across all boards."""

    def __init__(self, coordinator) -> None:
        """Initialize the highest outlet temperature sensor."""
        super().__init__(coordinator, "highest_outlet_temp")
        self._attr_name = "Outlet Temperature"
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> float | None:
        """Return the highest outlet temperature across all boards."""
        temps = _board_temps(self.coordinator, "highest_outlet_temp")
        return max(temps) if temps else None


class LowestWaterInletTempSensor(BraiinsSensor):
    """Sensor for the lowest water inlet temperature across all boards (hydro miners)."""

    def __init__(self, coordinator) -> None:
        """Initialize the lowest water inlet temperature sensor."""
        super().__init__(coordinator, "lowest_water_inlet_temp")
        self._attr_name = "Water Inlet Temperature"
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> float | None:
        """Return the lowest water inlet temperature across all boards."""
        temps = _board_temps(self.coordinator, "lowest_water_inlet_temp")
        return min(temps) if temps else None


class HighestWaterOutletTempSensor(BraiinsSensor):
    """Sensor for the highest water outlet temperature across all boards (hydro miners)."""

    def __init__(self, coordinator) -> None:
        """Initialize the highest water outlet temperature sensor."""
        super().__init__(coordinator, "highest_water_outlet_temp")
        self._attr_name = "Water Outlet Temperature"
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> float | None:
        """Return the highest water outlet temperature across all boards."""
        temps = _board_temps(self.coordinator, "highest_water_outlet_temp")
        return max(temps) if temps else None


# --- Per-Hashboard Sensors ---


class HashboardSensor(BraiinsSensor):
    """Base class for a sensor tied to a specific hashboard."""

    def __init__(self, coordinator, board_id: str, entity_suffix: str) -> None:
        """Initialize a hashboard-level sensor."""
        super().__init__(coordinator, f"board_{board_id}_{entity_suffix}")
        self.board_id = board_id

    @property
    def board_data(self) -> dict[str, Any] | None:
        """Return the data for this specific hashboard."""
        if self.coordinator.data and (
            hashboards := self.coordinator.data.get("hashboards")
        ):
            for board in hashboards:
                if board.get("id") == self.board_id:
                    return board
        return None

    @property
    def available(self) -> bool:
        """Return True if the board data is available."""
        return super().available and self.board_data is not None


class HashboardChipTempSensor(HashboardSensor):
    """Sensor for a single hashboard's highest chip temperature."""

    def __init__(self, coordinator, board_id: str) -> None:
        """Initialize the hashboard chip temperature sensor."""
        super().__init__(coordinator, board_id, "chip_temp")
        self._attr_name = f"Hashboard {board_id} Chip Temp"
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> float | None:
        """Return the highest chip temperature for this hashboard."""
        if self.board_data and (chip_temp := self.board_data.get("highest_chip_temp")):
            if temp := chip_temp.get("temperature"):
                return temp.get("degree_c")
        return None


class HashboardBoardTempSensor(HashboardSensor):
    """Sensor for a single hashboard's board temperature."""

    def __init__(self, coordinator, board_id: str) -> None:
        """Initialize the hashboard board temperature sensor."""
        super().__init__(coordinator, board_id, "board_temp")
        self._attr_name = f"Hashboard {board_id} Board Temp"
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> float | None:
        """Return the board temperature for this hashboard."""
        if self.board_data and (board_temp := self.board_data.get("board_temp")):
            return board_temp.get("degree_c")
        return None


class HashboardInletTempSensor(HashboardSensor):
    """Sensor for a single hashboard's lowest air/board inlet temperature."""

    def __init__(self, coordinator, board_id: str) -> None:
        """Initialize the hashboard inlet temperature sensor."""
        super().__init__(coordinator, board_id, "inlet_temp")
        self._attr_name = f"Hashboard {board_id} Inlet Temp"
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> float | None:
        """Return the lowest inlet temperature for this hashboard."""
        return _board_temp(self.board_data, "lowest_inlet_temp")


class HashboardOutletTempSensor(HashboardSensor):
    """Sensor for a single hashboard's highest air/board outlet temperature."""

    def __init__(self, coordinator, board_id: str) -> None:
        """Initialize the hashboard outlet temperature sensor."""
        super().__init__(coordinator, board_id, "outlet_temp")
        self._attr_name = f"Hashboard {board_id} Outlet Temp"
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> float | None:
        """Return the highest outlet temperature for this hashboard."""
        return _board_temp(self.board_data, "highest_outlet_temp")


class HashboardWaterInletTempSensor(HashboardSensor):
    """Sensor for a single hashboard's lowest water inlet temperature (hydro miners)."""

    def __init__(self, coordinator, board_id: str) -> None:
        """Initialize the hashboard water inlet temperature sensor."""
        super().__init__(coordinator, board_id, "water_inlet_temp")
        self._attr_name = f"Hashboard {board_id} Water Inlet Temp"
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> float | None:
        """Return the lowest water inlet temperature for this hashboard."""
        return _board_temp(self.board_data, "lowest_water_inlet_temp")


class HashboardWaterOutletTempSensor(HashboardSensor):
    """Sensor for a single hashboard's highest water outlet temperature (hydro miners)."""

    def __init__(self, coordinator, board_id: str) -> None:
        """Initialize the hashboard water outlet temperature sensor."""
        super().__init__(coordinator, board_id, "water_outlet_temp")
        self._attr_name = f"Hashboard {board_id} Water Outlet Temp"
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> float | None:
        """Return the highest water outlet temperature for this hashboard."""
        return _board_temp(self.board_data, "highest_water_outlet_temp")


class HashboardHashrateSensor(HashboardSensor):
    """Sensor for a single hashboard's hashrate."""

    def __init__(self, coordinator, board_id: str) -> None:
        """Initialize the hashboard hashrate sensor."""
        super().__init__(coordinator, board_id, "hashrate")
        self._attr_name = f"Hashboard {board_id} Hashrate"
        self._attr_native_unit_of_measurement = TERAHASH_PER_SECOND
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_icon = "mdi:speedometer"

    @property
    def native_value(self) -> float | None:
        """Return the hashrate in TH/s."""
        if self.board_data and (stats := self.board_data.get("stats")):
            if real_hash := stats.get("real_hashrate"):
                if last_5s := real_hash.get("last_5s"):
                    if (hashrate_ghs := last_5s.get("gigahash_per_second")) is not None:
                        return round(hashrate_ghs / 1000, 2)
        return None


class MinerFanSensor(BraiinsSensor):
    """Sensor for an individual miner fan speed."""

    def __init__(self, coordinator, fan_id: int) -> None:
        """Initialize the fan sensor."""
        super().__init__(coordinator, f"fan_{fan_id}")
        self.fan_id = fan_id
        self._attr_name = f"Fan {fan_id} Speed"
        self._attr_native_unit_of_measurement = "RPM"
        self._attr_icon = "mdi:fan"
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> int | None:
        """Return the RPM of the fan."""
        fans = self.coordinator.data.get("cooling", {}).get("fans", [])
        for fan in fans:
            if fan.get("position") == self.fan_id:
                return fan.get("rpm")
        return None


class MinerFanPercentSensor(BraiinsSensor):
    """Sensor for an individual miner fan speed percentage."""

    def __init__(self, coordinator, fan_id: int) -> None:
        """Initialize the fan percentage sensor."""
        super().__init__(coordinator, f"fan_{fan_id}_percent")
        self.fan_id = fan_id
        self._attr_name = f"Fan {fan_id} Target Speed"
        self._attr_native_unit_of_measurement = "%"
        self._attr_icon = "mdi:fan-speed-1"
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> float | None:
        """Return the speed percentage of the fan."""
        fans = self.coordinator.data.get("cooling", {}).get("fans", [])
        for fan in fans:
            if fan.get("position") == self.fan_id:
                ratio = fan.get("target_speed_ratio")
                if ratio is not None:
                    return round(float(ratio) * 100, 1)
        return None
