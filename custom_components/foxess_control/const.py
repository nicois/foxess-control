"""Constants for the FoxESS Control integration.

Brand-agnostic constants are re-exported from ``smart_battery.const``
so existing imports within foxess_control continue to work unchanged.
"""

# Re-export shared constants — these are used by __init__.py, config_flow.py,
# coordinator.py, sensor.py, and tests via ``from .const import ...``.
from .smart_battery.const import (
    CONF_API_MIN_SOC as CONF_API_MIN_SOC,
)
from .smart_battery.const import (
    CONF_BAT_CHARGE_POWER_ENTITY as CONF_BAT_CHARGE_POWER_ENTITY,
)
from .smart_battery.const import (
    CONF_BAT_DISCHARGE_POWER_ENTITY as CONF_BAT_DISCHARGE_POWER_ENTITY,
)
from .smart_battery.const import (
    CONF_BATTERY_CAPACITY_KWH as CONF_BATTERY_CAPACITY_KWH,
)
from .smart_battery.const import (
    CONF_BMS_POLLING_INTERVAL as CONF_BMS_POLLING_INTERVAL,
)
from .smart_battery.const import (
    CONF_CHARGE_POWER_ENTITY as CONF_CHARGE_POWER_ENTITY,
)
from .smart_battery.const import (
    CONF_DISCHARGE_POWER_ENTITY as CONF_DISCHARGE_POWER_ENTITY,
)
from .smart_battery.const import (
    CONF_EXPORT_LIMIT_ENTITY as CONF_EXPORT_LIMIT_ENTITY,
)
from .smart_battery.const import (
    CONF_FEEDIN_ENERGY_ENTITY as CONF_FEEDIN_ENERGY_ENTITY,
)
from .smart_battery.const import (
    CONF_FEEDIN_POWER_ENTITY as CONF_FEEDIN_POWER_ENTITY,
)
from .smart_battery.const import (
    CONF_GRID_CONSUMPTION_POWER_ENTITY as CONF_GRID_CONSUMPTION_POWER_ENTITY,
)
from .smart_battery.const import (
    CONF_GRID_EXPORT_LIMIT as CONF_GRID_EXPORT_LIMIT,
)
from .smart_battery.const import (
    CONF_INVERTER_POWER as CONF_INVERTER_POWER,
)
from .smart_battery.const import (
    CONF_LOADS_POWER_ENTITY as CONF_LOADS_POWER_ENTITY,
)
from .smart_battery.const import (
    CONF_MIN_POWER_CHANGE as CONF_MIN_POWER_CHANGE,
)
from .smart_battery.const import (
    CONF_MIN_SOC_ENTITY as CONF_MIN_SOC_ENTITY,
)
from .smart_battery.const import (
    CONF_MIN_SOC_ON_GRID as CONF_MIN_SOC_ON_GRID,
)
from .smart_battery.const import (
    CONF_POLLING_INTERVAL as CONF_POLLING_INTERVAL,
)
from .smart_battery.const import (
    CONF_PV_POWER_ENTITY as CONF_PV_POWER_ENTITY,
)
from .smart_battery.const import (
    CONF_SMART_HEADROOM as CONF_SMART_HEADROOM,
)
from .smart_battery.const import (
    CONF_SOC_ENTITY as CONF_SOC_ENTITY,
)
from .smart_battery.const import (
    CONF_WORK_MODE_ENTITY as CONF_WORK_MODE_ENTITY,
)
from .smart_battery.const import (
    DEFAULT_API_MIN_SOC as DEFAULT_API_MIN_SOC,
)
from .smart_battery.const import (
    DEFAULT_BMS_POLLING_INTERVAL as DEFAULT_BMS_POLLING_INTERVAL,
)
from .smart_battery.const import (
    DEFAULT_ENTITY_POLLING_INTERVAL as DEFAULT_ENTITY_POLLING_INTERVAL,
)
from .smart_battery.const import (
    DEFAULT_EXPORT_LIMIT_MIN_CHANGE as DEFAULT_EXPORT_LIMIT_MIN_CHANGE,
)
from .smart_battery.const import (
    DEFAULT_GRID_EXPORT_LIMIT as DEFAULT_GRID_EXPORT_LIMIT,
)
from .smart_battery.const import (
    DEFAULT_INVERTER_POWER as DEFAULT_INVERTER_POWER,
)
from .smart_battery.const import (
    DEFAULT_MIN_POWER_CHANGE as DEFAULT_MIN_POWER_CHANGE,
)
from .smart_battery.const import (
    DEFAULT_MIN_SOC_ON_GRID as DEFAULT_MIN_SOC_ON_GRID,
)
from .smart_battery.const import (
    DEFAULT_POLLING_INTERVAL as DEFAULT_POLLING_INTERVAL,
)
from .smart_battery.const import (
    DEFAULT_SMART_HEADROOM as DEFAULT_SMART_HEADROOM,
)
from .smart_battery.const import (
    MAX_OVERRIDE_HOURS as MAX_OVERRIDE_HOURS,
)
from .smart_battery.const import (
    PLATFORMS as PLATFORMS,
)

# --- FoxESS-specific constants ---
DOMAIN = "foxess_control"
CONF_API_KEY = "api_key"
CONF_DEVICE_SERIAL = "device_serial"

# Web portal credentials (optional, for WebSocket real-time data)
# Backend selection (entry.data). Absent on entries created before the local
# backend existed: those are cloud (api_key) or entity mode (options).
CONF_BACKEND = "backend"
BACKEND_CLOUD = "cloud"
BACKEND_LOCAL = "local"
# foxess-local gateway connection (entry.data, local backend only).
CONF_LOCAL_URL = "local_url"
CONF_LOCAL_TOKEN = "local_token"
DEFAULT_LOCAL_URL = "http://foxess.local:18080"
# /state refresh for the local backend. Live power/SoC arrive on the event
# stream every ~5 s; the poll refreshes temperatures, work mode and the
# schedule, and backs the stream when it is down. A LAN request, so cheap.
DEFAULT_LOCAL_POLLING_INTERVAL = 60
# Which FoxESS portal the account was made on (issue #46).  Each refuses the
# other's API keys.  An entry without a region predates the choice: global.
CONF_CLOUD_REGION = "cloud_region"
DEFAULT_CLOUD_REGION = "global"
CLOUD_REGIONS = {
    "global": "https://www.foxesscloud.com",
    "north_america": "https://portal.foxesscloud.us",
}
CONF_WEB_USERNAME = "web_username"
CONF_WEB_PASSWORD = "web_password"
# Which web portal login the account uses.  "auto" tries the v1 login first
# and the v2 login only when v1 does not know the account; "v1" / "v2" pin
# one.  Values match foxess.web_session.WEB_LOGIN_VERSIONS.
CONF_WEB_LOGIN_VERSION = "web_login_version"
WEB_LOGIN_VERSION_AUTO = "auto"
WEB_LOGIN_VERSION_OPTIONS = ("auto", "v1", "v2")
DEFAULT_WEB_LOGIN_VERSION = WEB_LOGIN_VERSION_AUTO
CONF_WS_ALL_SESSIONS = "ws_all_sessions"  # legacy boolean; kept for migration

CONF_WS_MODE = "ws_mode"
CONF_ADDITIONAL_PV_POWER_VARIABLE = "additional_pv_power_variable"

# Scheduler handback (issues #16, #4): when no smart session is running,
# turn the inverter's Mode Scheduler master switch OFF, set the work mode
# through the device's own settings, and put the user's own Min SoC back.
#
# Opt-in and default OFF, and that default is load-bearing rather than
# cautious housekeeping: it is the only thing guaranteeing that hundreds of
# existing installs behave exactly as they did before the upgrade.  With it
# off, this feature must not write to the inverter at all — see
# _min_soc_capture and handback.plan_handback, both of which gate on it.
CONF_SCHEDULER_HANDBACK = "scheduler_handback"
DEFAULT_SCHEDULER_HANDBACK = False
# Which Open API version schedule writes use (issue #28, D-068).  "auto"
# writes via v0 and retries once via v1 when v0 refuses with errno 40257;
# "v0" / "v1" pin one.  Values match foxess.inverter.SCHEDULE_API_VERSIONS.
CONF_SCHEDULE_API_VERSION = "schedule_api_version"
SCHEDULE_API_VERSION_AUTO = "auto"
SCHEDULE_API_VERSION_OPTIONS = ("auto", "v0", "v1")
DEFAULT_SCHEDULE_API_VERSION = SCHEDULE_API_VERSION_AUTO
WS_MODE_AUTO = "auto"
WS_MODE_SMART_SESSIONS = "smart_sessions"
WS_MODE_ALWAYS = "always"

POLLED_VARIABLES = [
    "SoC",
    "batChargePower",
    "batDischargePower",
    "loadsPower",
    "pvPower",
    "batTemperature",
    "gridConsumptionPower",
    "feedinPower",
    "generationPower",
    "batVolt",
    "batCurrent",
    "pv1Power",
    "pv2Power",
    # Third and fourth MPPT strings (issue #15). Present on multi-MPPT
    # models; a 2-string inverter simply omits them from the response.
    "pv3Power",
    "pv4Power",
    "ambientTemperation",
    "invTemperation",
    # Cumulative energy counters (lifetime kWh)
    "feedin",
    "gridConsumption",
    # Inverter cumulative AC *output* energy — includes battery discharge,
    # NOT photovoltaic yield.  Use PVEnergyTotal for solar.
    "generation",
    # Photovoltaic-only lifetime yield.  Not every FoxESS model reports it;
    # an unsupported variable is silently omitted from the real/query
    # ``datas`` array (errno stays 0), so requesting it for everyone is
    # safe — the sensor simply reads unavailable where it is absent.
    "PVEnergyTotal",
    "chargeEnergyToTal",
    "dischargeEnergyToTal",
    # The battery totals on FoxESS's energy page.  The two above are the
    # inverter's counters, which can differ a lot (issue #19, D-082).
    "batChargeEnergyToTal",
    "totalDischargeKW",
    "loads",
    "energyThroughput",
    # Grid connection
    "meterPower",
    "RVolt",
    "RCurrent",
    "RFreq",
    # EPS / backup
    "epsPower",
]
