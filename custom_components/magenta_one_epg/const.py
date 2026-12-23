from urllib.parse import urlencode, urlsplit

DOMAIN = "magenta_one_epg"
CONF_ADB = "adb_entity"
CONF_CONTROL = "control_entity"

CONF_NAME = "name"
CONF_PRIMARY = "primary"

def instance_name(entry):
    return entry.data.get(CONF_NAME) or "Magenta TV"

def instance_label(entry, legacy, suffix):
    return legacy if entry.data.get(CONF_PRIMARY, True) else f"{instance_name(entry)} {suffix}"

CONF_HOST = "host"
CONF_KEY_ID = "adb_key"
CONF_SERIAL = "serial"
CONF_MACS = "macs"
# Telekom's image storage only answers through its public image service.
IMAGE_STORAGE = "dt-image-storage.broadpeak-vcdn.com"
IMAGE_SERVICE = "https://ngiss.t-online.de/iss?"
USER_AGENT = "MagentaTV-HomeAssistant"
CONF_PORT = "port"

CONF_POLL = "poll_seconds"
CONF_EPG_POLL = "epg_minutes"
CONF_APP_POLL = "app_minutes"
CONF_ARTWORK = "extra_artwork"
CONF_FAVORITES_FILE = "favorites_file"
DEFAULT_POLL = 5
DEFAULT_EPG_POLL = 3
DEFAULT_APP_POLL = 30

def option(entry,key,default):
    return entry.options.get(key,entry.data.get(key,default))

CONF_STANDBY_POLL = "standby_seconds"
DEFAULT_STANDBY_POLL = 30
CONF_FAVORITES_PATH = "favorites_path"
CONF_AUTO_CHANNELS = "auto_channels"

def reachable(data,live):
    """Off counts as available, so that the receiver can be turned on."""
    live=live or {}
    return not data.get("direct") or bool(live.get("connected")) or live.get("playback")=="off"


def reachable_image(url, width, height):
    """Translate an address of the closed image storage; leave others alone."""
    parts = urlsplit(url)
    if parts.hostname != IMAGE_STORAGE:
        return url
    return IMAGE_SERVICE + urlencode({"client": "ftp22", "ar": "keep", "out": "png",
                                      "x": width, "y": height, "src": url})
