"""Config flow for FoxESS Control integration."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import requests
import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .cloud_region import cloud_base_url, cloud_ws_url
from .const import (
    BACKEND_CLOUD,
    BACKEND_LOCAL,
    CLOUD_REGIONS,
    CONF_ADDITIONAL_PV_POWER_VARIABLE,
    CONF_API_KEY,
    CONF_BACKEND,
    CONF_BAT_CHARGE_POWER_ENTITY,
    CONF_BAT_DISCHARGE_POWER_ENTITY,
    CONF_BATTERY_CAPACITY_KWH,
    CONF_CHARGE_POWER_ENTITY,
    CONF_CLOUD_REGION,
    CONF_DEVICE_SERIAL,
    CONF_DISCHARGE_POWER_ENTITY,
    CONF_EXPORT_LIMIT_ENTITY,
    CONF_FEEDIN_ENERGY_ENTITY,
    CONF_FEEDIN_POWER_ENTITY,
    CONF_GRID_CONSUMPTION_POWER_ENTITY,
    CONF_INVERTER_POWER,
    CONF_LOADS_POWER_ENTITY,
    CONF_LOCAL_TOKEN,
    CONF_LOCAL_URL,
    CONF_MIN_SOC_ENTITY,
    CONF_PV_POWER_ENTITY,
    CONF_SCHEDULE_API_VERSION,
    CONF_SCHEDULER_HANDBACK,
    CONF_SOC_ENTITY,
    CONF_WEB_LOGIN_VERSION,
    CONF_WEB_PASSWORD,
    CONF_WEB_USERNAME,
    CONF_WORK_MODE_ENTITY,
    CONF_WS_ALL_SESSIONS,
    CONF_WS_MODE,
    DEFAULT_CLOUD_REGION,
    DEFAULT_LOCAL_URL,
    DEFAULT_SCHEDULE_API_VERSION,
    DEFAULT_SCHEDULER_HANDBACK,
    DEFAULT_WEB_LOGIN_VERSION,
    DOMAIN,
    SCHEDULE_API_VERSION_OPTIONS,
    WEB_LOGIN_VERSION_OPTIONS,
    WS_MODE_ALWAYS,
    WS_MODE_AUTO,
    WS_MODE_SMART_SESSIONS,
)
from .foxess import FoxESSClient, FoxESSRealtimeWS, FoxESSWebSession, Inverter
from .foxess.client import FoxESSApiError
from .foxess.local_client import FoxESSLocalClient, LocalGatewayError
from .foxess.web_session import FoxESSWebAuthError, ensure_password_hash
from .smart_battery.config_flow_base import (
    ENTITY_KEYS,
    battery_options_schema,
    detect_entities,
    entity_mapping_schema,
)

# Map foxess_modbus original_name → our CONF_* key.
_MODBUS_NAME_MAP: dict[str, str] = {
    "Work Mode": CONF_WORK_MODE_ENTITY,
    "Force Charge Power": CONF_CHARGE_POWER_ENTITY,
    "Force Discharge Power": CONF_DISCHARGE_POWER_ENTITY,
    "Min SoC": CONF_MIN_SOC_ENTITY,
    "Battery SoC": CONF_SOC_ENTITY,
    "Load Power": CONF_LOADS_POWER_ENTITY,
    "PV Power": CONF_PV_POWER_ENTITY,
    "Feed-in Total": CONF_FEEDIN_ENERGY_ENTITY,
    "Battery Charge Power": CONF_BAT_CHARGE_POWER_ENTITY,
    "Battery Discharge Power": CONF_BAT_DISCHARGE_POWER_ENTITY,
    "Grid Consumption Power": CONF_GRID_CONSUMPTION_POWER_ENTITY,
    "Feed-in Power": CONF_FEEDIN_POWER_ENTITY,
    "Max Grid Export Limit": CONF_EXPORT_LIMIT_ENTITY,
}


def _configured_serial(entry: ConfigEntry) -> str | None:
    """Return the inverter serial stored on a config entry, if any.

    ``ConfigEntry.data`` is a ``MappingProxyType``, not a ``dict``.
    Treating only a plain dict as readable made the serial look missing,
    so any foxess_modbus entry (including another site's) was treated as
    this inverter.
    """
    data = entry.data
    raw = data.get(CONF_DEVICE_SERIAL) if isinstance(data, Mapping) else None
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _entity_belongs_to_serial(hass: HomeAssistant, entity: Any, serial: str) -> bool:
    """True when a foxess_modbus entity belongs to *serial*.

    A device ``serial_number`` is authoritative. Otherwise the serial has
    to appear in the entity or device identity. Entities that cannot be
    tied to this serial are excluded, so another site's inverter is not
    pre-filled into the mapping form.
    """
    wanted = serial.strip().upper()
    device = None
    device_id = getattr(entity, "device_id", None)
    if isinstance(device_id, str) and device_id:
        device = dr.async_get(hass).async_get(device_id)
    if device is not None:
        recorded = getattr(device, "serial_number", None)
        if isinstance(recorded, str) and recorded.strip():
            return recorded.strip().upper() == wanted
    parts: list[str] = []
    for value in (
        getattr(entity, "unique_id", None),
        getattr(entity, "entity_id", None),
        getattr(entity, "original_name", None),
        getattr(device, "name", None) if device is not None else None,
        getattr(device, "name_by_user", None) if device is not None else None,
    ):
        if isinstance(value, str) and value:
            parts.append(value)
    if device is not None:
        for ident in getattr(device, "identifiers", ()) or ():
            if not isinstance(ident, tuple | list):
                continue
            for part in ident:
                if isinstance(part, str) and part:
                    parts.append(part)
    return wanted in " ".join(parts).upper()


def _suggest_foxess_modbus_entities(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, str]:
    """Suggest foxess_modbus entities for an existing config entry.

    Entities matching the serial take priority. If none match, suggest the
    only inverter when there is one; with several, leave the choice to the user.
    """
    serial = _configured_serial(entry)
    if serial:
        matched = detect_entities(
            hass,
            "foxess_modbus",
            _MODBUS_NAME_MAP,
            lambda entity: _entity_belongs_to_serial(hass, entity, serial),
        )
        if matched:
            return matched

    # One foxess_modbus config entry can contain several inverters, each
    # registered as its own device.
    registry = er.async_get(hass)
    inverters: set[tuple[str, str]] = set()
    for modbus_entry in hass.config_entries.async_entries("foxess_modbus"):
        for entity in er.async_entries_for_config_entry(
            registry, modbus_entry.entry_id
        ):
            device_id = getattr(entity, "device_id", None)
            if isinstance(device_id, str) and device_id:
                inverters.add(("device", device_id))
            else:
                inverters.add(("entry", modbus_entry.entry_id))

    if len(inverters) <= 1:
        return detect_entities(hass, "foxess_modbus", _MODBUS_NAME_MAP)
    return {}


def _detect_foxess_modbus_entities(
    hass: HomeAssistant,
) -> dict[str, str]:
    """Auto-detect foxess_modbus entities from the entity registry."""
    return detect_entities(hass, "foxess_modbus", _MODBUS_NAME_MAP)


def _drop_blank_entities(data: dict[str, Any]) -> dict[str, Any]:
    """Remove entity mappings that were cleared in the form."""
    cleaned = dict(data)
    for key in ENTITY_KEYS:
        if key == CONF_INVERTER_POWER:
            continue
        value = cleaned.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            cleaned.pop(key, None)
    return cleaned


_LOGGER = logging.getLogger(__name__)


def _additional_pv_schema_dict(opts: Mapping[str, Any]) -> dict[Any, Any]:
    """Schema fragment for the optional AC-coupled additional PV variable.

    Cloud-only, brand-specific — kept out of the brand-agnostic
    ``battery_options_schema`` (C-021). Blank default preserves current
    behaviour.
    """
    return {
        vol.Optional(
            CONF_ADDITIONAL_PV_POWER_VARIABLE,
            default=opts.get(CONF_ADDITIONAL_PV_POWER_VARIABLE, ""),
        ): str,
    }


def _scheduler_handback_schema_dict(opts: Mapping[str, Any]) -> dict[Any, Any]:
    """Schema fragment for the opt-in scheduler handback (issues #16, #4).

    Brand-specific: the Mode Scheduler master switch and the 10 %
    ``minsocongrid`` floor it enforces are FoxESS concepts, so this stays
    out of ``battery_options_schema`` (C-021).

    The default is load-bearing rather than tidy.  HA replaces the whole
    options dict with whatever this flow returns, and what it returns for
    a field the user did not touch is precisely this default — so
    defaulting to anything but the currently-saved value (falling back to
    ``DEFAULT_SCHEDULER_HANDBACK``, i.e. off) would enable handback, and
    with it writes to the user's own Min SoC register, for anyone who
    merely opens the dialog and presses Submit.

    Declared as a bare ``bool``, which voluptuous enforces as an
    isinstance check: a stringly-typed ``"false"`` is rejected outright
    rather than quietly read as truthy.
    """
    return {
        vol.Optional(
            CONF_SCHEDULER_HANDBACK,
            default=opts.get(CONF_SCHEDULER_HANDBACK, DEFAULT_SCHEDULER_HANDBACK),
        ): bool,
    }


def _schedule_api_version_schema_dict(opts: Mapping[str, Any]) -> dict[Any, Any]:
    """The schedule-write API version option (issue #28, D-068).

    ``auto`` (default) writes via v0 and retries once via v1 when v0 refuses
    with errno 40257; ``v0`` / ``v1`` pin one.  Defaults to the saved value
    so pressing Submit never changes it.
    """
    current = opts.get(CONF_SCHEDULE_API_VERSION, DEFAULT_SCHEDULE_API_VERSION)
    if current not in SCHEDULE_API_VERSION_OPTIONS:
        current = DEFAULT_SCHEDULE_API_VERSION
    return {
        vol.Optional(CONF_SCHEDULE_API_VERSION, default=current): SelectSelector(
            SelectSelectorConfig(
                options=list(SCHEDULE_API_VERSION_OPTIONS),
                mode=SelectSelectorMode.DROPDOWN,
                translation_key=CONF_SCHEDULE_API_VERSION,
            )
        ),
    }


# Shown in place of a percentage when nothing has been captured.  Not a
# number, deliberately: a number here would be a claim about the user's
# inverter that this integration has not actually read.  The surrounding
# translated text explains what the dash means, so the whole of what the
# user reads stays localised.
_MIN_SOC_NOT_CAPTURED = "—"


def _captured_min_soc_text(hass: HomeAssistant) -> str:
    """The captured Min SoC, formatted for the options dialog (C-020).

    ``_min_soc_capture`` reads the user's own floor at most once and never
    re-reads it, which is what stops a session value from becoming "the
    user's value" permanently — but it also means a handback user who
    changes their floor in the FoxESS app has it reverted.  The remedy is
    to toggle the option off and on, which re-captures; a remedy for a
    value the user cannot see is not a remedy, hence this.

    Read-only, and rendered by HA as the toggle's own helper text rather
    than as a disabled field: a field the user can see but not change
    invites them to try.

    Never raises.  The options dialog must open even when setup failed,
    and "we do not know" is a perfectly good thing to say.
    """
    if DOMAIN not in getattr(hass, "data", {}):
        return _MIN_SOC_NOT_CAPTURED
    try:
        from ._helpers import _dd

        captured = _dd(hass).captured_min_soc_on_grid
    except (AttributeError, KeyError, TypeError):
        _LOGGER.debug("Could not read the captured Min SoC for the options form")
        return _MIN_SOC_NOT_CAPTURED
    # 0 is a real captured value — issue #4 is exactly about a 0 % floor —
    # so this must test for None, not for truthiness.
    if captured is None:
        return _MIN_SOC_NOT_CAPTURED
    return f"{captured}%"


def _validate_credentials(api_key: str, device_serial: str, base_url: str) -> None:
    """Validate API credentials by fetching device detail (blocking)."""
    client = FoxESSClient(api_key, base_url=base_url)
    inverter = Inverter(client, device_serial)
    inverter.get_detail()


async def _check_cloud(
    hass: HomeAssistant, api_key: str, serial: str, data: Mapping[str, Any]
) -> dict[str, str]:
    """Try the key on the portal of *data*'s region; returns form errors."""
    try:
        await hass.async_add_executor_job(
            _validate_credentials, api_key, serial, cloud_base_url(data)
        )
    except FoxESSApiError as err:
        _LOGGER.warning("FoxESS API rejected credentials: %s", err)
        return {"base": "invalid_auth"}
    except requests.RequestException as err:
        # A key from another region is refused with HTTP 401, not an errno.
        if err.response is not None and err.response.status_code in (401, 403):
            _LOGGER.warning("FoxESS API refused the API key: %s", err)
            return {"base": "invalid_auth"}
        _LOGGER.warning("Could not reach FoxESS Cloud API: %s", err)
        return {"base": "cannot_connect"}
    return {}


def _region_field(data: Mapping[str, Any]) -> dict[vol.Marker, Any]:
    """The region choice, showing *data*'s."""
    region = data.get(CONF_CLOUD_REGION, DEFAULT_CLOUD_REGION)
    return {
        vol.Required(CONF_CLOUD_REGION, default=region): SelectSelector(
            SelectSelectorConfig(
                options=list(CLOUD_REGIONS),
                mode=SelectSelectorMode.DROPDOWN,
                translation_key=CONF_CLOUD_REGION,
            )
        )
    }


def _gateway_input(user_input: dict[str, Any]) -> tuple[str, str]:
    """``(url, token)`` from the form, tolerating a trailing ``/`` and the
    ``Bearer `` prefix a secrets.yaml value carries."""
    url = str(user_input.get(CONF_LOCAL_URL, "")).strip().rstrip("/")
    token = str(user_input.get(CONF_LOCAL_TOKEN, "") or "").strip()
    return url, token.removeprefix("Bearer ").strip()


def _gateway_serial(state: dict[str, Any]) -> str:
    return str((state.get("identity") or {}).get("sn") or "")


def _local_title(state: dict[str, Any], serial: str) -> str:
    model = (state.get("identity") or {}).get("model") or "FoxESS"
    return f"{model} {serial} (local)"


def _entry_serial(entry: ConfigEntry) -> str:
    return str(entry.unique_id or entry.data.get(CONF_DEVICE_SERIAL) or "")


def _has_generated_title(entry: ConfigEntry) -> bool:
    """True if the title is one this flow generated (cloud or local form),
    so a switch may rewrite it; a title the user chose is left alone."""
    serial = _entry_serial(entry)
    title = entry.title or ""
    if title == f"FoxESS {serial}":
        return True
    model, sep, rest = title.partition(" ")
    return bool(model) and bool(sep) and rest == f"{serial} (local)"


def _with_gateway_capacity(
    options: dict[str, Any], state: dict[str, Any]
) -> dict[str, Any]:
    """Pre-fill the usable battery capacity from the gateway, unless the
    entry already has one (the user's value wins)."""
    capacity_wh = (state.get("battery") or {}).get("capacity_wh")
    if (
        CONF_BATTERY_CAPACITY_KWH not in options
        and isinstance(capacity_wh, int | float)
        and capacity_wh > 0
    ):
        options[CONF_BATTERY_CAPACITY_KWH] = capacity_wh / 1000.0
    return options


class FoxessControlConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for FoxESS Control."""

    VERSION = 2

    def __init__(self) -> None:
        super().__init__()
        self._api_data: dict[str, Any] = {}
        self._entity_data: dict[str, Any] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Entry point: choose how the inverter is reached.

        Cloud (API key) and a foxess-local gateway are always offered;
        entity mode only when a ``foxess_modbus`` config entry exists. HA
        routes a menu selection to ``async_step_<option>`` by convention.
        """
        options = ["cloud", "local"]
        if self.hass.config_entries.async_entries("foxess_modbus"):
            options.append("entity")
        return self.async_show_menu(step_id="user", menu_options=options)

    async def async_step_local(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Local backend: a foxess-local gateway URL and bearer token.

        Validated by reading ``GET /state``. The inverter's serial (from the
        gateway's identity) is the unique id, as in cloud mode, so the same
        inverter cannot be added twice through different backends. The
        gateway's usable battery capacity pre-fills the option discharge
        pacing needs.
        """
        errors: dict[str, str] = {}
        url = DEFAULT_LOCAL_URL
        if user_input is not None:
            url, token = _gateway_input(user_input)
            state, errors = await self._check_gateway(url, token)
            if not errors:
                serial = _gateway_serial(state)
                await self.async_set_unique_id(serial)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=_local_title(state, serial),
                    data={
                        CONF_BACKEND: BACKEND_LOCAL,
                        CONF_LOCAL_URL: url,
                        CONF_LOCAL_TOKEN: token,
                        CONF_DEVICE_SERIAL: serial,
                    },
                    options=_with_gateway_capacity({}, state),
                )

        return self.async_show_form(
            step_id="local",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_LOCAL_URL, default=url): str,
                    vol.Required(CONF_LOCAL_TOKEN): str,
                }
            ),
            errors=errors,
        )

    async def _check_gateway(
        self, url: str, token: str
    ) -> tuple[dict[str, Any], dict[str, str]]:
        """Read ``GET /state`` from the gateway: ``(state, errors)``.

        A token is always needed: without one a gateway may refuse reads, and
        it withholds the serial the entry is identified by.
        """
        if not token:
            return {}, {CONF_LOCAL_TOKEN: "local_token_required"}
        client = FoxESSLocalClient(async_get_clientsession(self.hass), url, token)
        try:
            state = await client.get_state()
        except LocalGatewayError as err:
            _LOGGER.warning("foxess-local gateway check failed: %s", err)
            if err.code in ("unauthorized", "insufficient_role"):
                return {}, {"base": "local_invalid_auth"}
            return {}, {"base": "local_cannot_connect"}
        if not _gateway_serial(state):
            return state, {"base": "inverter_not_identified"}
        return state, {}

    async def async_step_cloud(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Cloud setup: API key + serial (validated against the cloud API)."""
        errors: dict[str, str] = {}

        if user_input is not None:
            errors = await _check_cloud(
                self.hass,
                user_input[CONF_API_KEY],
                user_input[CONF_DEVICE_SERIAL],
                user_input,
            )
            if not errors:
                await self.async_set_unique_id(user_input[CONF_DEVICE_SERIAL])
                self._abort_if_unique_id_configured()
                self._api_data = user_input
                return await self.async_step_web_credentials()

        return self.async_show_form(
            step_id="cloud",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_API_KEY): str,
                    vol.Required(CONF_DEVICE_SERIAL): str,
                    **_region_field(user_input or {}),
                }
            ),
            errors=errors,
        )

    async def async_step_entity(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Entity mode: map foxess_modbus entities (no API key)."""
        if user_input is not None:
            self._entity_data = dict(user_input)
            return await self.async_step_entity_battery()

        detected = _detect_foxess_modbus_entities(self.hass)
        return self.async_show_form(
            step_id="entity",
            data_schema=entity_mapping_schema(None, detected),
        )

    async def async_step_entity_battery(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Entity mode: battery options, then create the entry.

        The runtime reads entity mode and all entity/battery config from
        ``entry.options`` (``domain_data.py`` builds ``entity_mode`` from
        ``CONF_WORK_MODE_ENTITY`` in options; ``IntegrationConfig`` is built
        from ``dict(entry.options)``). The mappings AND the battery settings
        therefore both go into ``options``; ``data`` is empty (no API key).
        """
        if user_input is not None:
            # Stable unique_id for the API-key-less entity entry: derive from
            # the first foxess_modbus config entry id (falls back to a fixed
            # sentinel) so duplicate entity setups abort cleanly.
            modbus_entries = self.hass.config_entries.async_entries("foxess_modbus")
            uid = (
                f"entity-{modbus_entries[0].entry_id}"
                if modbus_entries
                else "entity-foxess-control"
            )
            await self.async_set_unique_id(uid)
            self._abort_if_unique_id_configured()
            return self.async_create_entry(
                title="FoxESS Control (entity mode)",
                data={},
                options={**self._entity_data, **user_input},
            )

        return self.async_show_form(
            step_id="entity_battery",
            data_schema=battery_options_schema(None),
        )

    async def _validate_web_credentials(
        self,
        username: str,
        password_hash: str,
        login_version: str = DEFAULT_WEB_LOGIN_VERSION,
    ) -> dict[str, str]:
        """Validate web login, plantId discovery, and WebSocket.

        Returns a dict of errors (empty on success).
        """
        errors: dict[str, str] = {}
        base_url = cloud_base_url(self._api_data)
        session = FoxESSWebSession(
            username, password_hash, base_url=base_url, login_version=login_version
        )
        try:
            await session.async_login()
        except FoxESSWebAuthError as err:
            _LOGGER.warning("FoxESS web login failed: %s", err)
            errors["base"] = "web_auth_failed"
        except (OSError, requests.RequestException) as err:
            _LOGGER.warning("FoxESS web login error: %s", err)
            errors["base"] = "web_auth_failed"

        plant_id: str | None = None
        if not errors:
            try:
                client = FoxESSClient(self._api_data[CONF_API_KEY], base_url=base_url)
                inverter = Inverter(client, self._api_data[CONF_DEVICE_SERIAL])
                plant_id = await self.hass.async_add_executor_job(inverter.get_plant_id)
            except (
                FoxESSApiError,
                requests.RequestException,
                OSError,
                RuntimeError,
            ) as err:
                _LOGGER.warning("Could not discover plantId: %s", err)
                errors["base"] = "ws_connect_failed"

        if not errors and plant_id is not None:
            ws = FoxESSRealtimeWS(
                plant_id,
                session,
                on_data=lambda _: None,  # type: ignore[arg-type,return-value]
                on_disconnect=lambda: None,
                ws_url=cloud_ws_url(self._api_data),
            )
            try:
                await ws.async_connect()
            except (OSError, requests.RequestException) as err:
                _LOGGER.warning("WebSocket test connection failed: %s", err)
                errors["base"] = "ws_connect_failed"
            finally:
                await ws.async_disconnect()

        await session.async_close()
        return errors

    async def async_step_web_credentials(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Optional step: web portal credentials for real-time data.

        The password is hashed (MD5) before storage.  If the user pastes
        an MD5 hex string directly, it is stored as-is.

        The login version is stored with them: ``auto`` (default) finds
        the login that knows the account, ``v1`` / ``v2`` pin one.
        """
        errors: dict[str, str] = {}
        is_reconfigure = self.source == "reconfigure"

        if user_input is not None:
            username = user_input.get(CONF_WEB_USERNAME, "").strip()
            raw_password = user_input.get(CONF_WEB_PASSWORD, "").strip()
            password_hash = ""
            login_version = user_input.get(
                CONF_WEB_LOGIN_VERSION, DEFAULT_WEB_LOGIN_VERSION
            )

            if username and raw_password:
                password_hash = ensure_password_hash(raw_password)
                _LOGGER.debug(
                    "Web credentials: user=%s, input_len=%d, hash=%s...%s, source=%s",
                    username,
                    len(raw_password),
                    password_hash[:6],
                    password_hash[-4:],
                    self.source,
                )
                errors = await self._validate_web_credentials(
                    username, password_hash, login_version
                )

            if not errors:
                full_data = {**self._api_data}
                if username and raw_password:
                    full_data[CONF_WEB_USERNAME] = username
                    full_data[CONF_WEB_PASSWORD] = password_hash
                    full_data[CONF_WEB_LOGIN_VERSION] = login_version
                else:
                    # Blank fields clear web credentials
                    full_data.pop(CONF_WEB_USERNAME, None)
                    full_data.pop(CONF_WEB_PASSWORD, None)
                    full_data.pop(CONF_WEB_LOGIN_VERSION, None)

                if is_reconfigure:
                    return self.async_update_reload_and_abort(
                        self._get_reconfigure_entry(),
                        data=full_data,
                    )
                return self.async_create_entry(
                    title=f"FoxESS {self._api_data[CONF_DEVICE_SERIAL]}",
                    data=full_data,
                )

        # After a failed attempt, show what was just entered.
        shown = {**self._api_data, **(user_input or {})}
        current_username = shown.get(CONF_WEB_USERNAME, "")
        current_version = shown.get(CONF_WEB_LOGIN_VERSION, DEFAULT_WEB_LOGIN_VERSION)
        if current_version not in WEB_LOGIN_VERSION_OPTIONS:
            current_version = DEFAULT_WEB_LOGIN_VERSION
        return self.async_show_form(
            step_id="web_credentials",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_WEB_USERNAME, default=current_username): str,
                    vol.Optional(CONF_WEB_PASSWORD, default=""): str,
                    vol.Optional(
                        CONF_WEB_LOGIN_VERSION, default=current_version
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=list(WEB_LOGIN_VERSION_OPTIONS),
                            mode=SelectSelectorMode.DROPDOWN,
                            translation_key=CONF_WEB_LOGIN_VERSION,
                        )
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Handle re-authentication when API key becomes invalid."""
        self._api_data = dict(entry_data)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Prompt the user for a new API key."""
        errors: dict[str, str] = {}

        if user_input is not None:
            new_key = user_input[CONF_API_KEY]
            serial = self._api_data[CONF_DEVICE_SERIAL]
            errors = await _check_cloud(self.hass, new_key, serial, self._api_data)
            if not errors:
                entry = self.hass.config_entries.async_get_entry(
                    self.context["entry_id"]
                )
                if entry is None:
                    raise RuntimeError("Config entry not found during reauth")
                updated_data = {**entry.data, CONF_API_KEY: new_key}
                return self.async_update_reload_and_abort(entry, data=updated_data)

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_API_KEY): str}),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change how an existing entry reaches the inverter, in place.

        Switching the backend updates *this* config entry rather than
        replacing it. Entity unique ids are ``{entry_id}_{suffix}``, so every
        entity keeps its id, history, dashboards, helpers and options. The
        other backend's settings stay in the entry data, so switching back
        needs nothing re-typed. Entity mode (foxess_modbus) only offers its
        web credentials, as before.
        """
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        if entry is None:
            raise RuntimeError("Config entry not found during reconfigure")
        self._api_data = dict(entry.data)
        if entry.options.get(CONF_WORK_MODE_ENTITY):
            return await self.async_step_web_credentials(user_input)
        if entry.data.get(CONF_BACKEND) == BACKEND_LOCAL:
            menu = ["reconfigure_local", "reconfigure_cloud"]
        else:
            menu = ["web_credentials", "reconfigure_local"]
        return self.async_show_menu(step_id="reconfigure", menu_options=menu)

    def _session_active(self) -> bool:
        """A reload keeps a running session's schedule group on the inverter
        for recovery, which the other backend cannot recover or remove
        (C-025): switch only between sessions."""
        dd = self.hass.data.get(DOMAIN)
        return dd is not None and (
            dd.smart_charge_state is not None or dd.smart_discharge_state is not None
        )

    async def async_step_reconfigure_local(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Use a foxess-local gateway (or change its URL or token)."""
        entry = self._get_reconfigure_entry()
        if self._session_active():
            return self.async_abort(reason="session_active")
        errors: dict[str, str] = {}
        url = str(entry.data.get(CONF_LOCAL_URL) or DEFAULT_LOCAL_URL)
        token = str(entry.data.get(CONF_LOCAL_TOKEN) or "")
        if user_input is not None:
            url, token = _gateway_input(user_input)
            state, errors = await self._check_gateway(url, token)
            if not errors:
                serial = _gateway_serial(state)
                if serial != _entry_serial(entry):
                    _LOGGER.warning(
                        "Gateway reports a different inverter than this entry"
                    )
                    return self.async_abort(reason="wrong_inverter")
                extra: dict[str, Any] = {}
                if _has_generated_title(entry):
                    extra["title"] = _local_title(state, serial)
                return self.async_update_reload_and_abort(
                    entry,
                    data={
                        **entry.data,
                        CONF_BACKEND: BACKEND_LOCAL,
                        CONF_LOCAL_URL: url,
                        CONF_LOCAL_TOKEN: token,
                    },
                    options=_with_gateway_capacity(dict(entry.options), state),
                    reason="backend_switched",
                    **extra,
                )

        return self.async_show_form(
            step_id="reconfigure_local",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_LOCAL_URL, default=url): str,
                    # suggested_value, not default: a default is re-applied
                    # when the field is cleared, so clearing it would silently
                    # keep the old token.
                    vol.Required(
                        CONF_LOCAL_TOKEN, description={"suggested_value": token}
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                }
            ),
            errors=errors,
        )

    async def async_step_reconfigure_cloud(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Use the FoxESS Cloud API (validated for this entry's inverter)."""
        entry = self._get_reconfigure_entry()
        if self._session_active():
            return self.async_abort(reason="session_active")
        errors: dict[str, str] = {}
        serial = _entry_serial(entry)
        if user_input is not None:
            api_key = str(user_input[CONF_API_KEY]).strip()
            region = {
                CONF_CLOUD_REGION: user_input.get(
                    CONF_CLOUD_REGION, DEFAULT_CLOUD_REGION
                )
            }
            errors = await _check_cloud(self.hass, api_key, serial, region)
            if not errors:
                extra: dict[str, Any] = {}
                if _has_generated_title(entry):
                    extra["title"] = f"FoxESS {serial}"
                return self.async_update_reload_and_abort(
                    entry,
                    data={
                        **entry.data,
                        CONF_BACKEND: BACKEND_CLOUD,
                        CONF_API_KEY: api_key,
                        **region,
                    },
                    reason="backend_switched",
                    **extra,
                )

        current_key = entry.data.get(CONF_API_KEY)
        key_field = (
            vol.Required(CONF_API_KEY, default=current_key)
            if current_key
            else vol.Required(CONF_API_KEY)
        )
        return self.async_show_form(
            step_id="reconfigure_cloud",
            data_schema=vol.Schema(
                {key_field: str, **_region_field(user_input or entry.data)}
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Get the options flow handler."""
        return FoxessControlOptionsFlow(config_entry)


class FoxessControlOptionsFlow(OptionsFlow):
    """Handle options for FoxESS Control."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        self._config_entry = config_entry
        self._init_data: dict[str, Any] = {}

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the core options."""
        if user_input is not None:
            # Check if foxess_modbus is installed — if so, continue to entity step.
            if self.hass.config_entries.async_entries("foxess_modbus"):
                self._init_data = user_input
                return await self.async_step_modbus()
            # No foxess_modbus — clear any stale entity options and save.
            for key in ENTITY_KEYS:
                user_input.pop(key, None)
            return self.async_create_entry(data=user_input)

        schema = battery_options_schema(self._config_entry)
        schema = schema.extend(_additional_pv_schema_dict(self._config_entry.options))
        schema = schema.extend(
            _scheduler_handback_schema_dict(self._config_entry.options)
        )
        # Only cloud entries write schedules through the Open API.
        if self._config_entry.data.get(CONF_API_KEY) and (
            self._config_entry.data.get(CONF_BACKEND) != BACKEND_LOCAL
        ):
            schema = schema.extend(
                _schedule_api_version_schema_dict(self._config_entry.options)
            )
        # Show WebSocket option only when web credentials are configured
        if self._config_entry.data.get(CONF_WEB_USERNAME):
            opts = self._config_entry.options
            if CONF_WS_MODE in opts:
                current_ws = str(opts[CONF_WS_MODE])
            elif opts.get(CONF_WS_ALL_SESSIONS):
                current_ws = WS_MODE_SMART_SESSIONS
            else:
                current_ws = WS_MODE_AUTO
            schema = schema.extend(
                {
                    vol.Optional(
                        CONF_WS_MODE,
                        default=current_ws,
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value=WS_MODE_AUTO,
                                    label="Auto (paced discharge only)",
                                ),
                                SelectOptionDict(
                                    value=WS_MODE_SMART_SESSIONS,
                                    label="All smart sessions",
                                ),
                                SelectOptionDict(
                                    value=WS_MODE_ALWAYS,
                                    label="Always connected",
                                ),
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            )
        return self.async_show_form(
            step_id="init",
            data_schema=schema,
            description_placeholders={
                "captured_min_soc": _captured_min_soc_text(self.hass),
            },
        )

    async def async_step_modbus(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure foxess_modbus entity mappings."""
        if user_input is not None:
            return self.async_create_entry(
                data={**self._init_data, **_drop_blank_entities(user_input)}
            )

        detected = _suggest_foxess_modbus_entities(self.hass, self._config_entry)
        schema = entity_mapping_schema(self._config_entry, detected)

        return self.async_show_form(
            step_id="modbus",
            data_schema=schema,
        )
