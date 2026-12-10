"""Sensor platform for Bagwatch."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    ATTR_AS_OF,
    ATTR_AVERAGE_COST_BASE,
    ATTR_BASE_CURRENCY,
    ATTR_DATA_SOURCE,
    ATTR_DIVIDEND_YIELD,
    ATTR_IS_CLOSED,
    ATTR_IS_FX_ESTIMATE,
    ATTR_LAST_TRADE_DATE,
    ATTR_MARKET_CAP,
    ATTR_NATIVE_PRICE,
    ATTR_POSITION_COUNT,
    ATTR_PREVIOUS_CLOSE,
    ATTR_PRICE_TO_BASE_RATE,
    ATTR_QUOTE_CURRENCY,
    ATTR_TRANSACTION_COUNT,
    ATTR_VOLUME,
    DOMAIN,
    MARKET_STATE_OPTIONS,
    PROVIDER_YAHOO_FINANCE,
)
from .coordinator import BagwatchCoordinator
from .models import PositionSnapshot


@dataclass(slots=True, frozen=True)
class PortfolioMetric:
    """Definition of a portfolio-wide metric sensor."""

    key: str
    name: str
    icon: str
    device_class: SensorDeviceClass | None = None
    state_class: SensorStateClass | None = None
    unit: str | None = None


@dataclass(slots=True, frozen=True)
class PositionMetric:
    """Definition of a per-position metric sensor."""

    key: str
    name: str
    icon: str
    device_class: SensorDeviceClass | None = None
    state_class: SensorStateClass | None = None
    unit: str | None = None
    monetary_unit: str | None = None


# Home Assistant warns about MONETARY combined with MEASUREMENT. This is accepted:
# MONETARY is needed for currency formatting, MEASUREMENT for mean/min/max statistics.
PORTFOLIO_METRICS: tuple[PortfolioMetric, ...] = (
    PortfolioMetric(
        key="market_value",
        name="Current Value",
        icon="mdi:wallet",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    PortfolioMetric(
        key="cost_basis",
        name="Open Cost Basis",
        icon="mdi:cash-multiple",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    PortfolioMetric(
        key="unrealized_gain",
        name="Unrealized Gain",
        icon="mdi:finance",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    PortfolioMetric(
        key="unrealized_gain_pct",
        name="Unrealized Gain Percentage",
        icon="mdi:percent",
        state_class=SensorStateClass.MEASUREMENT,
        unit=PERCENTAGE,
    ),
    PortfolioMetric(
        key="realized_gain",
        name="Realized Gain",
        icon="mdi:cash-check",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    PortfolioMetric(
        key="realized_gain_pct",
        name="Realized Gain Percentage",
        icon="mdi:percent-circle",
        state_class=SensorStateClass.MEASUREMENT,
        unit=PERCENTAGE,
    ),
    PortfolioMetric(
        key="positions_count",
        name="Open Positions Count",
        icon="mdi:format-list-bulleted",
    ),
    PortfolioMetric(
        key="transactions_count",
        name="Transactions Count",
        icon="mdi:swap-horizontal",
    ),
)

POSITION_METRICS: tuple[PositionMetric, ...] = (
    PositionMetric(
        key="price",
        name="Current Price",
        icon="mdi:currency-usd",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.MEASUREMENT,
        monetary_unit="base",
    ),
    PositionMetric(
        key="quantity",
        name="Quantity",
        icon="mdi:numeric",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    PositionMetric(
        key="average_cost",
        name="Average Cost",
        icon="mdi:scale-balance",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.MEASUREMENT,
        monetary_unit="base",
    ),
    PositionMetric(
        key="market_value",
        name="Current Value",
        icon="mdi:chart-line",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.MEASUREMENT,
        monetary_unit="base",
    ),
    PositionMetric(
        key="cost_basis",
        name="Open Cost Basis",
        icon="mdi:cash",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.MEASUREMENT,
        monetary_unit="base",
    ),
    PositionMetric(
        key="unrealized_gain",
        name="Unrealized Gain",
        icon="mdi:trending-up",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.MEASUREMENT,
        monetary_unit="base",
    ),
    PositionMetric(
        key="unrealized_gain_pct",
        name="Unrealized Gain Percentage",
        icon="mdi:percent",
        state_class=SensorStateClass.MEASUREMENT,
        unit=PERCENTAGE,
    ),
    PositionMetric(
        key="realized_gain",
        name="Realized Gain",
        icon="mdi:cash-plus",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.MEASUREMENT,
        monetary_unit="base",
    ),
    PositionMetric(
        key="realized_gain_pct",
        name="Realized Gain Percentage",
        icon="mdi:percent-box",
        state_class=SensorStateClass.MEASUREMENT,
        unit=PERCENTAGE,
    ),
    PositionMetric(
        key="transaction_count",
        name="Transactions Count",
        icon="mdi:timeline-outline",
    ),
    PositionMetric(
        key="daily_change",
        name="Daily Change",
        icon="mdi:chart-line-variant",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.MEASUREMENT,
        monetary_unit="base",
    ),
    PositionMetric(
        key="daily_change_pct",
        name="Daily Change Percentage",
        icon="mdi:percent-circle-outline",
        state_class=SensorStateClass.MEASUREMENT,
        unit=PERCENTAGE,
    ),
    PositionMetric(
        key="volume",
        name="Volume",
        icon="mdi:chart-histogram",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    PositionMetric(
        key="market_cap",
        name="Market Cap",
        icon="mdi:office-building",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.MEASUREMENT,
        monetary_unit="base",
    ),
    PositionMetric(
        key="dividend_yield",
        name="Dividend Yield",
        icon="mdi:percent",
        state_class=SensorStateClass.MEASUREMENT,
        unit=PERCENTAGE,
    ),
    PositionMetric(
        key="market_state",
        name="Market State",
        icon="mdi:clock-outline",
        device_class=SensorDeviceClass.ENUM,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up sensors for a config entry."""
    coordinator: BagwatchCoordinator = entry.runtime_data
    entities: list[SensorEntity] = [
        PortfolioSensor(coordinator, entry, metric) for metric in PORTFOLIO_METRICS
    ]

    # Position devices link to the portfolio device, so it has to exist before them.
    portfolio_device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, **entities[0].device_info
    )

    for asset in coordinator.get_configured_assets():
        for metric in POSITION_METRICS:
            # Market sessions only exist for exchange-traded assets priced by Yahoo.
            if metric.key == "market_state" and (
                coordinator.provider != PROVIDER_YAHOO_FINANCE or asset.asset_type == "crypto"
            ):
                continue
            entities.append(
                PositionSensor(
                    coordinator,
                    entry,
                    asset.key,
                    metric,
                    portfolio_device.id,
                )
            )

    async_add_entities(entities)


class PortfolioBaseEntity(CoordinatorEntity[BagwatchCoordinator], SensorEntity):
    """Base entity for bagwatch sensors."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BagwatchCoordinator,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._entry = entry

    @property
    def device_info(self) -> DeviceInfo:
        """Return device metadata for the portfolio."""
        name = self.coordinator.data.name if self.coordinator.data else self._entry.title
        return DeviceInfo(
            identifiers={(DOMAIN, self._entry.entry_id)},
            name=name,
            manufacturer="Bagwatch",
            model="Portfolio",
        )

    @staticmethod
    def _round(value: Decimal | None, digits: int = 4) -> float | None:
        """Round Decimal values for Home Assistant state output."""
        if value is None:
            return None
        return round(float(value), digits)


class PortfolioSensor(PortfolioBaseEntity):
    """A portfolio-wide sensor."""

    def __init__(
        self,
        coordinator: BagwatchCoordinator,
        entry: ConfigEntry,
        metric: PortfolioMetric,
    ) -> None:
        """Initialize the portfolio sensor."""
        super().__init__(coordinator, entry)
        self._metric = metric
        self._attr_unique_id = f"{entry.entry_id}_portfolio_{metric.key}"
        self._attr_name = metric.name
        self._attr_icon = metric.icon

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return the unit for the sensor."""
        if self._metric.device_class == SensorDeviceClass.MONETARY:
            return self.coordinator.data.base_currency if self.coordinator.data else None
        return self._metric.unit

    @property
    def device_class(self) -> SensorDeviceClass | None:
        """Return the device class."""
        return self._metric.device_class

    @property
    def state_class(self) -> SensorStateClass | None:
        """Return the state class."""
        return self._metric.state_class

    @property
    def native_value(self) -> float | int | None:
        """Return the current sensor state."""
        snapshot = self.coordinator.data
        if snapshot is None:
            return None

        if self._metric.key == "market_value":
            return self._round(snapshot.market_value_base)
        if self._metric.key == "cost_basis":
            return self._round(snapshot.cost_basis_base)
        if self._metric.key == "unrealized_gain":
            return self._round(snapshot.unrealized_gain_base)
        if self._metric.key == "unrealized_gain_pct":
            return self._round(snapshot.unrealized_gain_pct, 2)
        if self._metric.key == "realized_gain":
            return self._round(snapshot.realized_gain_base)
        if self._metric.key == "realized_gain_pct":
            return self._round(snapshot.realized_gain_pct, 2)
        if self._metric.key == "positions_count":
            return snapshot.open_positions_count
        if self._metric.key == "transactions_count":
            return snapshot.transaction_count
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional attributes."""
        snapshot = self.coordinator.data
        if snapshot is None:
            return {}

        return {
            ATTR_BASE_CURRENCY: snapshot.base_currency,
            ATTR_POSITION_COUNT: snapshot.open_positions_count,
            ATTR_TRANSACTION_COUNT: snapshot.transaction_count,
            ATTR_AS_OF: snapshot.updated_at.isoformat(),
        }


class PositionSensor(PortfolioBaseEntity):
    """A sensor for a single tracked asset."""

    def __init__(
        self,
        coordinator: BagwatchCoordinator,
        entry: ConfigEntry,
        asset_key: str,
        metric: PositionMetric,
        portfolio_device_id: str,
    ) -> None:
        """Initialize the position sensor."""
        super().__init__(coordinator, entry)
        self._asset_key = asset_key
        self._portfolio_device_id = portfolio_device_id
        self._metric = metric
        self._attr_unique_id = f"{entry.entry_id}_{asset_key}_{metric.key}"
        self._attr_icon = metric.icon

    @property
    def _position(self) -> PositionSnapshot | None:
        """Return the current position snapshot."""
        if self.coordinator.data is None:
            return None

        for position in self.coordinator.data.positions:
            if position.asset.key == self._asset_key:
                return position
        return None

    @property
    def available(self) -> bool:
        """Return availability."""
        return super().available and self._position is not None

    @property
    def name(self) -> str | None:
        """Return the entity name."""
        return self._metric.name

    @property
    def device_info(self) -> DeviceInfo:
        """Return device metadata for the position."""
        position = self._position
        display_name = position.asset.display_name if position else self._asset_key
        model = position.asset.asset_type if position else "Position"
        info = DeviceInfo(
            identifiers={(DOMAIN, f"{self._entry.entry_id}_{self._asset_key}")},
            name=display_name,
            manufacturer="Bagwatch",
            model=model,
        )
        # Older Home Assistant versions only know via_device, which newer ones deprecate.
        if "via_device_id" in DeviceInfo.__optional_keys__:
            info["via_device_id"] = self._portfolio_device_id
        else:
            info["via_device"] = (DOMAIN, self._entry.entry_id)
        return info

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return the unit for the sensor."""
        position = self._position
        if position is None:
            return self._metric.unit

        if self._metric.monetary_unit == "base":
            return self.coordinator.data.base_currency if self.coordinator.data else None
        if self._metric.monetary_unit == "quote":
            return position.quote.currency
        return self._metric.unit

    @property
    def device_class(self) -> SensorDeviceClass | None:
        """Return the device class."""
        return self._metric.device_class

    @property
    def state_class(self) -> SensorStateClass | None:
        """Return the state class."""
        return self._metric.state_class

    @property
    def options(self) -> list[str] | None:
        """Return ENUM options for the market state sensor."""
        if self._metric.key == "market_state":
            return list(MARKET_STATE_OPTIONS)
        return None

    @property
    def native_value(self) -> float | int | str | None:
        """Return the current sensor state."""
        position = self._position
        if position is None:
            return None

        if self._metric.key == "price":
            return self._round(position.current_price_base, 6)
        if self._metric.key == "quantity":
            return self._round(position.quantity, 8)
        if self._metric.key == "average_cost":
            return self._round(position.average_cost_base)
        if self._metric.key == "market_value":
            return self._round(position.market_value_base)
        if self._metric.key == "cost_basis":
            return self._round(position.cost_basis_base)
        if self._metric.key == "unrealized_gain":
            return self._round(position.unrealized_gain_base)
        if self._metric.key == "unrealized_gain_pct":
            return self._round(position.unrealized_gain_pct, 2)
        if self._metric.key == "realized_gain":
            return self._round(position.realized_gain_base)
        if self._metric.key == "realized_gain_pct":
            return self._round(position.realized_gain_pct, 2)
        if self._metric.key == "transaction_count":
            return position.transaction_count
        if self._metric.key == "daily_change":
            if position.quote.previous_close is None:
                return None
            return self._round(
                (position.quote.price - position.quote.previous_close)
                * position.price_to_base_rate,
                6,
            )
        if self._metric.key == "daily_change_pct":
            if position.quote.previous_close in (None, Decimal("0")):
                return None
            return self._round(
                ((position.quote.price - position.quote.previous_close) / position.quote.previous_close)
                * Decimal("100"),
                2,
            )
        if self._metric.key == "volume":
            return position.quote.volume
        if self._metric.key == "market_cap":
            if position.quote.market_cap is None:
                return None
            return self._round(position.quote.market_cap * position.price_to_base_rate, 2)
        if self._metric.key == "dividend_yield":
            return self._round(position.quote.dividend_yield, 2)
        if self._metric.key == "market_state":
            # ENUM sensors reject states outside their options list.
            if position.quote.market_state in MARKET_STATE_OPTIONS:
                return position.quote.market_state
            return None
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional attributes."""
        position = self._position
        if position is None:
            return {}

        return {
            ATTR_DATA_SOURCE: position.quote.exchange or "unknown",
            ATTR_BASE_CURRENCY: self.coordinator.data.base_currency if self.coordinator.data else None,
            ATTR_QUOTE_CURRENCY: position.quote.currency,
            ATTR_NATIVE_PRICE: self._round(position.quote.price, 6),
            ATTR_PRICE_TO_BASE_RATE: self._round(position.price_to_base_rate, 8),
            ATTR_IS_FX_ESTIMATE: position.is_fx_estimate,
            ATTR_AS_OF: position.quote.as_of,
            ATTR_PREVIOUS_CLOSE: self._round(position.quote.previous_close, 6),
            ATTR_VOLUME: position.quote.volume,
            ATTR_MARKET_CAP: self._round(position.quote.market_cap, 2),
            ATTR_DIVIDEND_YIELD: self._round(position.quote.dividend_yield, 2),
            ATTR_TRANSACTION_COUNT: position.transaction_count,
            ATTR_AVERAGE_COST_BASE: self._round(position.average_cost_base, 8),
            ATTR_LAST_TRADE_DATE: position.last_trade_date.isoformat(),
            ATTR_IS_CLOSED: position.is_closed,
            "symbol": position.asset.symbol,
            "provider_symbol": position.quote.symbol,
            "asset_type": position.asset.asset_type,
        }

