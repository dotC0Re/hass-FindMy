"""Integration constants."""

DOMAIN = "findmy"

# Version of the data stored in config entries; async_migrate_entry lists what changed when.
CONFIG_FLOW_VERSION_MAJOR = 2
CONFIG_FLOW_VERSION_MINOR = 1

CONF_AWAY_TIMEOUT = "away_timeout"
# Bluetooth scanners (adapters and proxies) whose advertisements count for local presence; an
# empty list means all of them.
CONF_SOURCES = "sources"
DEFAULT_AWAY_TIMEOUT_MINUTES = 10


def signal_local_observation(unique_id: str) -> str:
    """Dispatcher signal fired when a rolling accessory is matched locally."""
    return f"{DOMAIN}_local_observation_{unique_id}"


def signal_local_rssi(unique_id: str) -> str:
    """Dispatcher signal fired when the signal strength of a local accessory changes."""
    return f"{DOMAIN}_local_rssi_{unique_id}"


def signal_account_fetch(account_name: str) -> str:
    """Dispatcher signal fired when an Apple account fetch starts or ends."""
    return f"{DOMAIN}_account_fetch_{account_name}"
