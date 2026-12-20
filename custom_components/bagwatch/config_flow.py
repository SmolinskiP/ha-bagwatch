"""Config flow for Bagwatch."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    DateSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
)

from .const import (
    CONF_API_KEY,
    CONF_ASSET_TYPE,
    CONF_BASE_CURRENCY,
    CONF_COINGECKO_API_KEY,
    CONF_CRYPTO_PRICE_PROVIDER,
    CONF_CURRENCY,
    CONF_FEES_TOTAL,
    CONF_FX_RATE,
    CONF_NAME,
    CONF_PORTFOLIO_NAME,
    CONF_PROVIDER,
    CONF_PROVIDER_SYMBOL,
    CONF_QUANTITY,
    CONF_SCAN_INTERVAL,
    CONF_SETTLEMENT_BASE_AMOUNT,
    CONF_SYMBOL,
    CONF_T212_API_KEY,
    CONF_T212_API_SECRET,
    CONF_T212_ENVIRONMENT,
    CONF_TRADE_DATE,
    CONF_TRANSACTION_TYPE,
    CONF_UNIT_PRICE,
    CRYPTO_PROVIDER_COINGECKO_THEN_PRIMARY,
    DEFAULT_ASSET_TYPE,
    DEFAULT_BASE_CURRENCY,
    DEFAULT_CRYPTO_PRICE_PROVIDER,
    DEFAULT_PORTFOLIO_NAME,
    DEFAULT_PROVIDER,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_T212_ENVIRONMENT,
    DEFAULT_TRANSACTION_TYPE,
    DOMAIN,
    LEGACY_CRYPTO_PROVIDER_COINGECKO_THEN_TWELVE,
    LEGACY_CRYPTO_PROVIDER_TWELVE_ONLY,
    LEGACY_SUBENTRY_TYPE_POSITION,
    PROVIDER_TRADING212,
    PROVIDER_TWELVE_DATA,
    SUBENTRY_TYPE_TRANSACTION,
    SUPPORTED_ASSET_TYPES,
    SUPPORTED_CRYPTO_PRICE_PROVIDERS,
    SUPPORTED_PROVIDERS,
    SUPPORTED_T212_ENVIRONMENTS,
    SUPPORTED_TRANSACTION_TYPES,
)
from .models import (
    PortfolioValidationError,
    TransactionConfig,
    group_transactions,
    parse_transactions_data,
)
from .provider import (
    MarketDataError,
    Trading212AuthError,
    Trading212Client,
    bankier_fund_symbol,
    has_bankier_prefix,
)


def _subentry_sort_key(subentry: Any) -> tuple[str, str]:
    """Return a version-safe sorting key for config subentries."""
    created_at = getattr(subentry, "created_at", None)
    modified_at = getattr(subentry, "modified_at", None)
    timestamp = created_at or modified_at
    if isinstance(timestamp, datetime):
        return (timestamp.isoformat(), getattr(subentry, "subentry_id", ""))
    return ("", getattr(subentry, "subentry_id", ""))


def _normalize_crypto_price_provider_value(value: Any) -> str:
    """Normalize legacy crypto provider values to the current strategy names."""
    normalized = str(value or DEFAULT_CRYPTO_PRICE_PROVIDER).strip().lower()
    if normalized == LEGACY_CRYPTO_PROVIDER_COINGECKO_THEN_TWELVE:
        return CRYPTO_PROVIDER_COINGECKO_THEN_PRIMARY
    if normalized == LEGACY_CRYPTO_PROVIDER_TWELVE_ONLY:
        return "primary_only"
    return normalized or DEFAULT_CRYPTO_PRICE_PROVIDER


def _basic_schema(defaults: dict[str, Any]) -> vol.Schema:
    """Build the main integration config schema."""
    schema: dict[Any, Any] = {
        vol.Required(
            CONF_PORTFOLIO_NAME,
            default=defaults.get(CONF_PORTFOLIO_NAME, DEFAULT_PORTFOLIO_NAME),
        ): str,
        vol.Required(
            CONF_PROVIDER,
            default=defaults.get(CONF_PROVIDER, DEFAULT_PROVIDER),
        ): SelectSelector(
            SelectSelectorConfig(
                options=SUPPORTED_PROVIDERS,
                mode=SelectSelectorMode.DROPDOWN,
            )
        ),
        vol.Optional(
            CONF_API_KEY,
            default=defaults.get(CONF_API_KEY, ""),
        ): str,
        vol.Optional(
            CONF_T212_API_KEY,
            default=defaults.get(CONF_T212_API_KEY, ""),
        ): str,
        vol.Optional(
            CONF_T212_API_SECRET,
            default="",
        ): TextSelector(TextSelectorConfig(type="password")),
        vol.Required(
            CONF_T212_ENVIRONMENT,
            default=defaults.get(CONF_T212_ENVIRONMENT, DEFAULT_T212_ENVIRONMENT),
        ): SelectSelector(
            SelectSelectorConfig(
                options=SUPPORTED_T212_ENVIRONMENTS,
                mode=SelectSelectorMode.DROPDOWN,
            )
        ),
        vol.Required(
            CONF_CRYPTO_PRICE_PROVIDER,
            default=_normalize_crypto_price_provider_value(
                defaults.get(
                    CONF_CRYPTO_PRICE_PROVIDER,
                    DEFAULT_CRYPTO_PRICE_PROVIDER,
                )
            ),
        ): SelectSelector(
            SelectSelectorConfig(
                options=SUPPORTED_CRYPTO_PRICE_PROVIDERS,
                mode=SelectSelectorMode.DROPDOWN,
            )
        ),
        vol.Optional(
            CONF_COINGECKO_API_KEY,
            default=defaults.get(CONF_COINGECKO_API_KEY, ""),
        ): str,
        vol.Required(
            CONF_BASE_CURRENCY,
            default=defaults.get(CONF_BASE_CURRENCY, DEFAULT_BASE_CURRENCY),
        ): str,
        vol.Required(
            CONF_SCAN_INTERVAL,
            default=defaults.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
        ): NumberSelector(
            NumberSelectorConfig(
                min=60,
                max=86400,
                step=60,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement="s",
            )
        ),
    }
    return vol.Schema(schema)


def _transaction_schema(defaults: dict[str, Any] | None = None) -> vol.Schema:
    """Build the transaction subentry schema."""
    defaults = defaults or {}
    text_selector = TextSelector(TextSelectorConfig())
    return vol.Schema(
        {
            vol.Required(CONF_SYMBOL, default=defaults.get(CONF_SYMBOL, "")): str,
            vol.Optional(CONF_NAME, default=defaults.get(CONF_NAME, "")): str,
            vol.Required(
                CONF_ASSET_TYPE,
                default=defaults.get(CONF_ASSET_TYPE, DEFAULT_ASSET_TYPE),
            ): SelectSelector(
                SelectSelectorConfig(
                    options=SUPPORTED_ASSET_TYPES,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required(
                CONF_TRANSACTION_TYPE,
                default=defaults.get(CONF_TRANSACTION_TYPE, DEFAULT_TRANSACTION_TYPE),
            ): SelectSelector(
                SelectSelectorConfig(
                    options=SUPPORTED_TRANSACTION_TYPES,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required(CONF_QUANTITY, default=defaults.get(CONF_QUANTITY, "")): text_selector,
            vol.Required(CONF_UNIT_PRICE, default=defaults.get(CONF_UNIT_PRICE, "")): text_selector,
            vol.Required(CONF_CURRENCY, default=defaults.get(CONF_CURRENCY, "")): str,
            vol.Required(CONF_TRADE_DATE, default=defaults.get(CONF_TRADE_DATE, "")): DateSelector(),
            vol.Optional(
                CONF_FEES_TOTAL,
                default=defaults.get(CONF_FEES_TOTAL, ""),
            ): text_selector,
            vol.Optional(
                CONF_FX_RATE,
                default=defaults.get(CONF_FX_RATE, ""),
            ): text_selector,
            vol.Optional(
                CONF_SETTLEMENT_BASE_AMOUNT,
                default=defaults.get(CONF_SETTLEMENT_BASE_AMOUNT, ""),
            ): text_selector,
            vol.Optional(
                CONF_PROVIDER_SYMBOL,
                default=defaults.get(CONF_PROVIDER_SYMBOL, ""),
            ): str,
        }
    )


def _clean_optional_text(value: Any) -> str | None:
    """Normalize optional text values."""
    if value is None:
        return None
    cleaned = str(value).strip()
    return cleaned or None


def _clean_required_number(value: Any, field_name: str) -> str:
    """Normalize a required numeric field to a canonical string."""
    cleaned = _clean_optional_number(value)
    if cleaned is None:
        raise PortfolioValidationError(f"'{field_name}' is required")
    return cleaned


def _clean_optional_number(value: Any) -> str | None:
    """Normalize an optional numeric field to a canonical string."""
    if value in (None, ""):
        return None

    text = str(value).strip()
    if not text:
        return None

    try:
        return format(Decimal(text), "f")
    except (InvalidOperation, TypeError) as err:
        raise PortfolioValidationError(f"Invalid numeric value: {value!r}") from err


def _normalize_basic_input(
    user_input: dict[str, Any],
    existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize and validate the main integration settings."""
    provider = str(user_input[CONF_PROVIDER]).strip()
    if provider not in SUPPORTED_PROVIDERS:
        raise PortfolioValidationError(f"Unsupported provider: {provider}")

    api_key = str(user_input.get(CONF_API_KEY, "")).strip()
    if provider == PROVIDER_TWELVE_DATA and not api_key:
        raise PortfolioValidationError("Twelve Data API key is required")

    existing = existing or {}
    t212_api_key = str(user_input.get(CONF_T212_API_KEY, "")).strip()
    t212_api_secret = str(user_input.get(CONF_T212_API_SECRET, "")).strip()
    if not t212_api_secret:
        t212_api_secret = str(existing.get(CONF_T212_API_SECRET, "")).strip()
    t212_environment = str(
        user_input.get(CONF_T212_ENVIRONMENT, DEFAULT_T212_ENVIRONMENT)
    ).strip().lower() or DEFAULT_T212_ENVIRONMENT
    if t212_environment not in SUPPORTED_T212_ENVIRONMENTS:
        raise PortfolioValidationError(
            f"Unsupported Trading 212 environment: {t212_environment}"
        )
    if provider == PROVIDER_TRADING212 and (not t212_api_key or not t212_api_secret):
        raise PortfolioValidationError("Trading 212 API key and secret are required")

    crypto_price_provider = _normalize_crypto_price_provider_value(
        user_input.get(CONF_CRYPTO_PRICE_PROVIDER)
    )
    if crypto_price_provider not in SUPPORTED_CRYPTO_PRICE_PROVIDERS:
        raise PortfolioValidationError(
            f"Unsupported crypto provider strategy: {crypto_price_provider}"
        )

    portfolio_name = str(user_input[CONF_PORTFOLIO_NAME]).strip()
    if not portfolio_name:
        raise PortfolioValidationError("Portfolio name is required")

    return {
        CONF_PORTFOLIO_NAME: portfolio_name,
        CONF_PROVIDER: provider,
        CONF_API_KEY: api_key,
        CONF_T212_API_KEY: t212_api_key,
        CONF_T212_API_SECRET: t212_api_secret,
        CONF_T212_ENVIRONMENT: t212_environment,
        CONF_CRYPTO_PRICE_PROVIDER: crypto_price_provider,
        CONF_COINGECKO_API_KEY: str(
            user_input.get(CONF_COINGECKO_API_KEY, "")
        ).strip(),
        CONF_BASE_CURRENCY: str(user_input[CONF_BASE_CURRENCY]).strip().upper(),
        CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL]),
    }


_T212_CONNECTION_KEYS = (
    CONF_PROVIDER,
    CONF_T212_API_KEY,
    CONF_T212_API_SECRET,
    CONF_T212_ENVIRONMENT,
)


def _trading212_settings_changed(
    settings: dict[str, Any],
    existing: dict[str, Any],
) -> bool:
    """True when a setting that decides how Trading 212 is reached changed.

    Editing the refresh interval or the portfolio name must not depend on
    Trading 212 being reachable at that moment.
    """
    return any(
        str(settings.get(key) or "") != str(existing.get(key) or "")
        for key in _T212_CONNECTION_KEYS
    )


async def _async_trading212_error(
    hass: HomeAssistant,
    settings: dict[str, Any],
) -> str | None:
    """Check the Trading 212 key pair; return a form error key when it fails."""
    if settings[CONF_PROVIDER] != PROVIDER_TRADING212:
        return None
    client = Trading212Client(
        session=async_get_clientsession(hass),
        api_key=settings[CONF_T212_API_KEY],
        api_secret=settings[CONF_T212_API_SECRET],
        environment=settings[CONF_T212_ENVIRONMENT],
    )
    try:
        await client.async_validate()
    except Trading212AuthError:
        return "t212_invalid_auth"
    except MarketDataError:
        return "t212_cannot_connect"
    return None


def _resolve_transaction_fx_rate(
    user_input: dict[str, Any],
    *,
    currency: str,
    base_currency: str,
    quantity: str,
    unit_price: str,
) -> str | None:
    """Resolve an optional pinned FX rate for a foreign-currency trade.

    The user may pin the historical settlement rate either directly (a rate) or
    indirectly (the total base-currency amount of the consideration). Both are
    normalized to the canonical "base currency per one unit of the trade
    currency" rate, matching how the cost-basis math applies it. Returns None
    when the trade needs no pinned rate.
    """
    raw_rate = _clean_optional_number(user_input.get(CONF_FX_RATE))
    raw_amount = _clean_optional_number(user_input.get(CONF_SETTLEMENT_BASE_AMOUNT))

    if raw_rate is None and raw_amount is None:
        return None

    if raw_rate is not None and raw_amount is not None:
        raise PortfolioValidationError(
            "Provide either an FX rate or a settlement amount, not both"
        )

    if currency == base_currency.strip().upper():
        raise PortfolioValidationError(
            "An FX rate only applies when the trade currency differs from the base currency"
        )

    if raw_rate is not None:
        rate = Decimal(raw_rate)
        if rate <= 0:
            raise PortfolioValidationError("FX rate must be greater than zero")
        return format(rate, "f")

    # Derive the rate from the base-currency amount of the consideration
    # (quantity x unit_price). Fees convert at this same implied rate.
    gross = Decimal(quantity) * Decimal(unit_price)
    if gross <= 0:
        raise PortfolioValidationError(
            "Cannot derive an FX rate from the settlement amount "
            "when quantity x price is zero"
        )
    amount = Decimal(raw_amount)
    if amount <= 0:
        raise PortfolioValidationError("Settlement amount must be greater than zero")
    return format(amount / gross, "f")


def _normalize_transaction_input(
    user_input: dict[str, Any], base_currency: str
) -> dict[str, Any]:
    """Normalize and validate a single transaction."""
    currency = str(user_input.get(CONF_CURRENCY, "")).strip().upper()
    quantity = _clean_required_number(user_input.get(CONF_QUANTITY), CONF_QUANTITY)
    unit_price = _clean_required_number(user_input.get(CONF_UNIT_PRICE), CONF_UNIT_PRICE)
    fx_rate = _resolve_transaction_fx_rate(
        user_input,
        currency=currency,
        base_currency=base_currency,
        quantity=quantity,
        unit_price=unit_price,
    )

    transaction = {
        CONF_SYMBOL: str(user_input.get(CONF_SYMBOL, "")).strip(),
        CONF_NAME: _clean_optional_text(user_input.get(CONF_NAME)),
        CONF_ASSET_TYPE: str(user_input.get(CONF_ASSET_TYPE, DEFAULT_ASSET_TYPE)).strip(),
        CONF_TRANSACTION_TYPE: str(
            user_input.get(CONF_TRANSACTION_TYPE, DEFAULT_TRANSACTION_TYPE)
        ).strip(),
        CONF_QUANTITY: quantity,
        CONF_UNIT_PRICE: unit_price,
        CONF_CURRENCY: currency,
        CONF_TRADE_DATE: str(user_input.get(CONF_TRADE_DATE, "")).strip(),
        CONF_FEES_TOTAL: _clean_optional_number(user_input.get(CONF_FEES_TOTAL)),
        CONF_FX_RATE: fx_rate,
        CONF_PROVIDER_SYMBOL: _clean_optional_text(user_input.get(CONF_PROVIDER_SYMBOL)),
    }

    provider_symbol = transaction[CONF_PROVIDER_SYMBOL]
    if has_bankier_prefix(provider_symbol) and bankier_fund_symbol(provider_symbol) is None:
        raise PortfolioValidationError("bankier: needs a fund symbol, e.g. bankier:PIO52")

    transaction = {key: value for key, value in transaction.items() if value is not None}
    normalized_transaction = TransactionConfig.from_dict(transaction)
    return transaction | {
        CONF_ASSET_TYPE: normalized_transaction.asset_type or DEFAULT_ASSET_TYPE,
        CONF_TRANSACTION_TYPE: normalized_transaction.transaction_type,
        CONF_TRADE_DATE: normalized_transaction.trade_date.isoformat(),
        CONF_CURRENCY: normalized_transaction.currency,
    }


def _build_transaction_title(transaction: dict[str, Any]) -> str:
    """Return a compact subentry title."""
    tx_type = str(transaction[CONF_TRANSACTION_TYPE]).capitalize()
    return f"{tx_type} {transaction[CONF_SYMBOL]} {transaction[CONF_TRADE_DATE]}"


class BagwatchConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Bagwatch."""

    VERSION = 1

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Return supported subentry types."""
        return {SUBENTRY_TYPE_TRANSACTION: BagwatchTransactionSubentryFlow}

    async def async_step_user(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                normalized = _normalize_basic_input(user_input)
            except PortfolioValidationError:
                errors["base"] = "invalid_configuration"
            else:
                await self.async_set_unique_id(normalized[CONF_PORTFOLIO_NAME].lower())
                self._abort_if_unique_id_configured()
                t212_error = await _async_trading212_error(self.hass, normalized)
                if t212_error is not None:
                    errors["base"] = t212_error
                else:
                    return self.async_create_entry(
                        title=normalized[CONF_PORTFOLIO_NAME],
                        data=normalized,
                    )

        return self.async_show_form(
            step_id="user",
            data_schema=_basic_schema(user_input or {}),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry):
        """Return the options flow handler."""
        # The OptionsFlow base class provides self.config_entry since
        # HA 2024.11; assigning it manually raises on HA 2025.12+ and
        # breaks loading the options dialog with a 500 error.
        return BagwatchOptionsFlow()


class BagwatchOptionsFlow(OptionsFlow):
    """Handle Bagwatch options."""

    async def async_step_init(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Manage the options."""
        errors: dict[str, str] = {}

        defaults = {**self.config_entry.data, **self.config_entry.options}
        if user_input is not None:
            # The secret field comes back empty after any error, so the last
            # secret typed in this form is kept for the next attempt.
            typed = str(user_input.get(CONF_T212_API_SECRET, "")).strip()
            if typed:
                self._typed_t212_secret = typed
            typed_secret = getattr(self, "_typed_t212_secret", None)
            existing = (
                {**defaults, CONF_T212_API_SECRET: typed_secret} if typed_secret else defaults
            )
            try:
                normalized = _normalize_basic_input(user_input, existing=existing)
            except PortfolioValidationError:
                errors["base"] = "invalid_configuration"
            else:
                t212_error = (
                    await _async_trading212_error(self.hass, normalized)
                    if _trading212_settings_changed(normalized, defaults)
                    else None
                )
                if t212_error is not None:
                    errors["base"] = t212_error
                else:
                    return self.async_create_entry(title="", data=normalized)

        return self.async_show_form(
            step_id="init",
            # Keep what was typed when the form comes back with an error. The
            # secret field always starts empty and keeps the stored secret.
            data_schema=_basic_schema({**defaults, **(user_input or {})}),
            errors=errors,
        )


class BagwatchTransactionSubentryFlow(ConfigSubentryFlow):
    """Handle Bagwatch transaction subentries."""

    async def async_step_init(
        self,
        user_input: dict[str, Any] | None = None,
    ):
        """Create a new transaction."""
        return await self._async_handle_transaction_step("init", user_input)

    async def async_step_user(
        self,
        user_input: dict[str, Any] | None = None,
    ):
        """Backward-compatible alias for creating a new transaction."""
        return await self.async_step_init(user_input)

    async def async_step_reconfigure(
        self,
        user_input: dict[str, Any] | None = None,
    ):
        """Reconfigure an existing transaction."""
        return await self._async_handle_transaction_step("reconfigure", user_input)

    async def _async_handle_transaction_step(
        self,
        step_id: str,
        user_input: dict[str, Any] | None,
    ):
        """Handle create and reconfigure steps for transactions."""
        errors: dict[str, str] = {}
        defaults = user_input or self._transaction_defaults(step_id)

        if user_input is not None:
            try:
                base_currency = self._base_currency()
                transaction = _normalize_transaction_input(user_input, base_currency)
                self._validate_transaction_ledger(transaction, step_id)
            except PortfolioValidationError as err:
                if "legacy positions" in str(err).lower():
                    errors["base"] = "legacy_positions_present"
                else:
                    errors["base"] = "invalid_transaction"
            else:
                title = _build_transaction_title(transaction)
                if step_id == "reconfigure":
                    return self.async_update_and_abort(
                        self._get_entry(),
                        self._get_reconfigure_subentry(),
                        data=transaction,
                        title=title,
                    )
                return self.async_create_entry(
                    title=title,
                    data=transaction,
                )

        return self.async_show_form(
            step_id=step_id,
            data_schema=_transaction_schema(defaults),
            errors=errors,
        )

    def _transaction_defaults(self, step_id: str) -> dict[str, Any]:
        """Return defaults for the transaction form."""
        if step_id != "reconfigure":
            return {}
        return dict(self._get_reconfigure_subentry().data)

    def _base_currency(self) -> str:
        """Return the parent portfolio's base currency."""
        entry = self._get_entry()
        return str(
            entry.options.get(
                CONF_BASE_CURRENCY,
                entry.data.get(CONF_BASE_CURRENCY, DEFAULT_BASE_CURRENCY),
            )
        ).strip().upper()

    def _validate_transaction_ledger(
        self,
        candidate_transaction: dict[str, Any],
        step_id: str,
    ) -> None:
        """Ensure the full transaction ledger remains valid."""
        entry = self._get_entry()
        if any(
            subentry.subentry_type == LEGACY_SUBENTRY_TYPE_POSITION
            for subentry in entry.subentries.values()
        ):
            raise PortfolioValidationError(
                "Delete existing legacy positions before adding transactions"
            )

        current_subentry_id = (
            self._get_reconfigure_subentry().subentry_id
            if step_id == "reconfigure"
            else None
        )
        records: list[dict[str, Any]] = []
        order_index = 0
        appended_candidate = False

        sorted_subentries = sorted(
            entry.subentries.values(),
            key=_subentry_sort_key,
        )
        for subentry in sorted_subentries:
            if subentry.subentry_type != SUBENTRY_TYPE_TRANSACTION:
                continue

            data = dict(subentry.data)
            if subentry.subentry_id == current_subentry_id:
                data = candidate_transaction
                appended_candidate = True

            records.append(data | {"_order_index": order_index})
            order_index += 1

        if not appended_candidate:
            records.append(candidate_transaction | {"_order_index": order_index})

        transactions = parse_transactions_data(records)
        group_transactions(transactions)
