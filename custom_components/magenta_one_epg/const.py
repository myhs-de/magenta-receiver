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
