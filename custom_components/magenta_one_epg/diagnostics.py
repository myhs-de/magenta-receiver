"""Minimal diagnostics: no IP addresses, account details, keys or playback titles."""
from .const import DOMAIN
async def async_get_config_entry_diagnostics(hass,entry):
    data=hass.data.get(DOMAIN,{}).get(entry.entry_id,{})
    live=(data["live"].data or {}) if "live" in data else {}
    favorites=(data["favorites"].data or {}) if "favorites" in data else {}
    epg=(data["epg"].data or {}).get("current",{}) if "epg" in data else {}
    from .play_catalog import catalog_options
    catalog=(data["catalog"].data or {}) if "catalog" in data else {}
    apps=catalog_options(live.get("apps") or {},catalog)
    probe=data.get("watch_next_probe")
    watch_next=await probe() if probe else {"status":"Nicht verfügbar"}
    return {"version":"0.6.7","watch_next":watch_next,"direct_connection":bool(data.get("direct")),
            "connected":bool(live.get("connected")),"state":live.get("playback"),
            "adb_error":bool(live.get("fehler")),
            "epg_status":epg.get("status"),
            "favorites_count":len(favorites.get("channels",[])),
            "favorites_status":favorites.get("status"),
            "app_count":len(apps),"app_logo_count":sum(bool(v.get("logo")) for v in apps.values()),
            "artwork_status":(epg.get("aktuell") or {}).get("image_status")}
