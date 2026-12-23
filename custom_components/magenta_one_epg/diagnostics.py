"""Minimal diagnostics: no IP addresses, account details, keys or playback titles."""
from homeassistant.loader import async_get_integration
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
    integration=await async_get_integration(hass,DOMAIN)
    return {"version":str(integration.version),"watch_next":watch_next,"direct_connection":bool(data.get("direct")),
            "connected":bool(live.get("connected")),"state":live.get("playback"),
            "adb_error":bool(live.get("fehler")),
            "epg_status":epg.get("status"),
            "favorites_count":len(favorites.get("channels",[])),
            "favorites_status":favorites.get("status"),
            "favorites_source":favorites.get("quelle"),
            "account_connected":bool(hass.data.get(DOMAIN+"_account") and hass.data[DOMAIN+"_account"].connected),
            "account_structure":account.shape if (account:=hass.data.get(DOMAIN+"_account")) else None,
            "wake_on_lan_known":bool(entry.data.get("macs")),
            "serial_known":bool(entry.data.get("serial")),
            "compact_status":bool(data.get("direct") and data["direct"].compact),
            "app_metadata_status":live.get("app_metadaten_status"),
            "apps_without_logo":[label for label,row in apps.items() if not row.get("logo")],
            "apps_without_name":[label for label,row in apps.items() if label==row.get("package")],
            "app_logo_sources":{label:(catalog.get(row["package"],{}).get("logo_source")) for label,row in apps.items()},
            "app_count":len(apps),"app_logo_count":sum(bool(v.get("logo")) for v in apps.values()),
            "tvmovie_status":epg.get("tvmovie_status"),
            "epg_image_fields":(epg.get("aktuell") or {}).get("image_fields",[]),
            "artwork_status":(epg.get("aktuell") or {}).get("image_status")}
