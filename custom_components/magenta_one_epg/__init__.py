"""MagentaTV One: combine live receiver metadata with the MagentaTV web EPG."""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import logging
import time
from homeassistant.const import Platform
from homeassistant.core import SupportsResponse
import voluptuous as vol
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from .api import directory_channels, programme_title_matches
from .channels import channel_options, channel_confirmation, channel_identity, digit_command, transport_command
from .artwork import XMLTVArtwork
from .series_artwork import SeriesArtwork
from .tvmovie_artwork import TVMovieArtwork
from .programme_cache import ProgrammeImageCache, active_programme, get_shared
from .favorite_sync import read_favorites
from .favorites import account_favorites, automatic_favorites, copied_favorites, initial_favorites
from .web_favorites import HAS_LOGOS, LOGO_DIR, WEB_FAVORITES
from homeassistant.helpers.storage import Store
from homeassistant.helpers import entity_registry as er
from .const import (DOMAIN, CONF_ADB, CONF_CONTROL, CONF_HOST, CONF_PORT, instance_name, option,
    CONF_POLL, CONF_EPG_POLL, CONF_APP_POLL, CONF_ARTWORK, CONF_FAVORITES_FILE,
    DEFAULT_POLL, DEFAULT_EPG_POLL, DEFAULT_APP_POLL, CONF_STANDBY_POLL, DEFAULT_STANDBY_POLL, CONF_FAVORITES_PATH,
    IMAGE_STORAGE, CONF_KEY_ID, CONF_SERIAL, CONF_MACS, CONF_AUTO_CHANNELS)
from .direct_adb import (DirectADB, control_command, STATUS_COMMAND, parse_status, is_unreachable, default_key_id)
from .apps import APP_QUERY, MAGENTA_PACKAGE, KNOWN, SYSTEM_PREFIXES, parse_apps, launch_command
from .play_catalog import PlayCatalog, catalog_options, fallback_logo
from .account import SIGNAL_FAVORITES, get_account
from .icon_cache import IconCache, ASSET_BASE, apk_icon
from .health import HealthTracker
from .apps import PACKAGE_RE
import re

_LOGGER=logging.getLogger(__name__)
PLATFORMS=[Platform.MEDIA_PLAYER,Platform.SENSOR,Platform.REMOTE,Platform.BUTTON]
CONFIG_SCHEMA=cv.config_entry_only_config_schema(DOMAIN)
# The receiver collects digits for a moment before tuning. A second number
# sent too early would be appended to the first one.
DIGIT_PAUSE=2.5
TUNE_TIMEOUT=8
# Short network hiccups keep the last state instead of flickering.
TOLERATED_FAILURES=2
# While tuning, the receiver reports no channel for a moment. Until then the
# station logo stays instead of the logo of the MagentaTV app.
STATION_GAP=12

async def async_setup(hass,config):
    from homeassistant.components.http import StaticPathConfig
    cache=IconCache(hass.config.path(".storage",DOMAIN,"app_icons"))
    await hass.async_add_executor_job(cache.prepare)
    # Only public artwork bytes are exposed, never settings or credentials.
    await hass.http.async_register_static_paths([
        StaticPathConfig(ASSET_BASE+"/apps",str(cache.root),False),
        *([StaticPathConfig(ASSET_BASE+"/stations",str(LOGO_DIR),True)] if HAS_LOGOS else []),
    ])
    hass.data[DOMAIN+"_icons"]=cache

    async def inspect_intents(call):
        # Explicit, read-only on-demand inspection of exactly one media player.
        entity_id=call.data["entity_id"]
        registry=er.async_get(hass)
        entity=registry.async_get(entity_id)
        if not entity or entity.platform!=DOMAIN or not entity.unique_id.endswith("_player"):
            raise HomeAssistantError("Bitte einen MagentaTV-Mediaplayer auswählen")
        entry_id=entity.unique_id[:-len("_player")]
        data=hass.data.get(DOMAIN,{}).get(entry_id)
        if not data:
            raise HomeAssistantError("MagentaTV-Receiver nicht verfügbar")
        return await data["inspect_intents"]()

    hass.services.async_register(DOMAIN,"inspect_intents",inspect_intents,
        schema=vol.Schema({vol.Required("entity_id"):vol.Match(r"^media_player\.[a-z0-9_]+$")}),
        supports_response=SupportsResponse.ONLY)
    async def test_channels(call):
        # Bounded manual batches: Home Assistant service calls should not run
        # for the many minutes required to scan the entire favourites list.
        entity_id=call.data["entity_id"]
        registry=er.async_get(hass)
        entity=registry.async_get(entity_id)
        if not entity or entity.platform!=DOMAIN or not entity.unique_id.endswith("_player"):
            raise HomeAssistantError("Bitte einen MagentaTV-Mediaplayer auswählen")
        entry_id=entity.unique_id[:-len("_player")]
        data=hass.data.get(DOMAIN,{}).get(entry_id)
        if not data:
            raise HomeAssistantError("MagentaTV-Receiver nicht verfügbar")
        return await data["test_channels"](call.data["start"],call.data["count"])

    hass.services.async_register(DOMAIN,"test_channels",test_channels,
        schema=vol.Schema({
            vol.Required("entity_id"):vol.Match(r"^media_player\.[a-z0-9_]+$"),
            vol.Optional("start",default=1):vol.All(vol.Coerce(int),vol.Range(min=1,max=999)),
            vol.Optional("count",default=5):vol.All(vol.Coerce(int),vol.Range(min=1,max=10)),
        }),supports_response=SupportsResponse.ONLY)
    return True

async def async_setup_entry(hass,entry):
    if entry.title in ("MagentaTV One EPG","MagentaTV Integration"):
        hass.config_entries.async_update_entry(entry,title="MagentaTV")
    adb_id=entry.data.get(CONF_ADB)
    control_id=entry.data.get(CONF_CONTROL)
    direct=None
    if CONF_HOST in entry.data:
        host,port=option(entry,CONF_HOST,entry.data[CONF_HOST]),option(entry,CONF_PORT,5555)
        if not entry.data.get(CONF_KEY_ID):
            # Pin the key already confirmed on the TV before any address change.
            hass.config_entries.async_update_entry(entry,data={**entry.data,CONF_KEY_ID:default_key_id(host,port)})
        direct=DirectADB(host,port,hass.config.path(".storage",DOMAIN,"keys"),key_id=entry.data[CONF_KEY_ID])
    # Preserve the per-entry import and fall back to the supplied account web snapshot.
    seed_id=adb_id
    shared=get_shared(hass)
    image_cache=hass.data.setdefault(DOMAIN+"_programme_images",ProgrammeImageCache())
    artwork=hass.data.setdefault(DOMAIN+"_artwork",XMLTVArtwork())
    series=hass.data.setdefault(DOMAIN+"_series_artwork",SeriesArtwork())
    tvmovie=hass.data.setdefault(DOMAIN+"_tvmovie_artwork",TVMovieArtwork())
    play_catalog=hass.data.setdefault(DOMAIN+"_play_catalog",PlayCatalog())
    current_cache=shared.resolved_cache
    icons=hass.data[DOMAIN+"_icons"]
    catalog_store=Store(hass,1,f"{DOMAIN}.{entry.entry_id}.app_catalog")
    catalog_saved=await catalog_store.async_load() or {}
    if not isinstance(catalog_saved,dict):catalog_saved={}
    # One shared public logo cache, separate per receiver app metadata.
    def restore_catalog():
        result={}
        from .play_catalog import valid_icon,clean_title
        for package,info in list(catalog_saved.items())[:250]:
            if not isinstance(package,str) or not re.fullmatch(PACKAGE_RE,package) or not isinstance(info,dict):continue
            row={}
            if name:=clean_title(info.get("name")):row["name"]=name
            if logo:=valid_icon(info.get("logo")):row["logo"]=logo
            filename=info.get("cached_icon")
            if isinstance(filename,str) and filename.startswith(icons.prefix(package)) and icons.read(filename)[0]:
                row["cached_icon"]=filename
                row["logo_source"]=info.get("logo_source")
            result[package]=row
        return result
    catalog_saved=await hass.async_add_executor_job(restore_catalog)
    async def guide(sender):
        return await shared.guide(hass,sender,datetime.now(timezone.utc))
    async def image_ok(url):
        return bool(url) and await hass.async_add_executor_job(image_cache.valid,url)
    adb_lock=asyncio.Lock()
    store=Store(hass,1,f"{DOMAIN}.{entry.entry_id}.favorites")
    saved=await store.async_load() or {}
    favorites=DataUpdateCoordinator(hass,_LOGGER,config_entry=entry,name="MagentaTV One Favoriten")
    base_favorites=initial_favorites(saved,seed_id)
    favorites.async_set_updated_data(base_favorites)
    directory_store=Store(hass,1,f"{DOMAIN}.channel_directory")
    # The numbers typed on the receiver follow the personal favourites. The
    # provider's standard order would tune wrong channels, so it is opt-in.
    use_directory=option(entry,CONF_AUTO_CHANNELS,False)
    copy_store=Store(hass,1,f"{DOMAIN}.private_channels")
    copy=await copy_store.async_load() or {}
    if WEB_FAVORITES:
        rows=initial_favorites(None,None)["channels"]
        if rows!=copy.get("channels"):await copy_store.async_save({"channels":rows})
    elif not base_favorites["channels"] and not use_directory and copy.get("channels"):
        base_favorites=copied_favorites(copy["channels"])
        favorites.async_set_updated_data(base_favorites)
    if use_directory and not base_favorites["channels"]:
        known=await directory_store.async_load()
        if isinstance(known,dict) and known.get("channels"):
            base_favorites=automatic_favorites(known["channels"])
            favorites.async_set_updated_data(base_favorites)
    logo_store=Store(hass,1,f"{DOMAIN}.station_logos")
    if not shared.saved_logos:
        known=await logo_store.async_load()
        if isinstance(known,dict):
            shared.saved_logos={k:v for k,v in known.items() if isinstance(v,str) and v.startswith("https://") and IMAGE_STORAGE not in v.split("?")[0]}
    account=await get_account(hass)
    @callback
    def apply_account():
        """The account list replaces every other source while connected."""
        nonlocal base_favorites
        if not account.rows:return
        base_favorites=account_favorites(account.rows,account.updated)
        favorites.async_set_updated_data(base_favorites)
    apply_account()
    entry.async_on_unload(async_dispatcher_connect(hass,SIGNAL_FAVORITES,apply_account))
    async def preload_logos():
        """Fetch the logos of the favourites once, so that tuning shows them at once."""
        if HAS_LOGOS:return
        urls={shared.logo(channel_identity(row["name"]),channel_identity) for row in (favorites.data or {}).get("channels",[])}
        limit=asyncio.Semaphore(3)
        async def load(url):
            async with limit:await hass.async_add_executor_job(image_cache.get,url)
        await asyncio.gather(*(load(url) for url in urls if url))
    async def refresh_account(manual=False):
        await account.refresh(lambda:shared.directory(hass,datetime.now(timezone.utc)),manual)
    @callback
    def check_account(_now=None):
        if account.connected:
            entry.async_create_background_task(hass,refresh_account(),"MagentaTV account favourites")
    entry.async_on_unload(async_track_time_interval(hass,check_account,timedelta(minutes=30)))
    async def load_directory():
        """Load logos and, only if chosen, the standard channel list."""
        nonlocal base_favorites
        try:rows=directory_channels(await shared.directory(hass,datetime.now(timezone.utc)))
        except Exception as exc:
            _LOGGER.debug("MagentaTV-Senderverzeichnis nicht verfügbar: %s",type(exc).__name__)
            return
        logos=shared.all_logos(channel_identity)
        if logos and logos!=shared.saved_logos:
            shared.saved_logos=dict(logos)
            await logo_store.async_save(shared.saved_logos)
            live.async_update_listeners()
        automatic=base_favorites["quelle"] in (None,"MagentaTV-Senderverzeichnis")
        if not use_directory or not rows or not automatic or rows==base_favorites["channels"]:return
        replace=favorites.data is base_favorites or not (favorites.data or {}).get("channels")
        base_favorites=automatic_favorites(rows)
        if replace:favorites.async_set_updated_data(base_favorites)
        await directory_store.async_save({"channels":rows})
    sync_checked=None
    sync_store=Store(hass,1,f"{DOMAIN}.{entry.entry_id}.file_favorites")
    if option(entry,CONF_FAVORITES_FILE,False) and not account.rows:
        last_valid=await sync_store.async_load()
        if isinstance(last_valid,dict) and last_valid.get("channels"):
            favorites.async_set_updated_data(last_valid)
    async def refresh_favorites():
        nonlocal sync_checked
        if account.rows or not option(entry,CONF_FAVORITES_FILE,False):return
        now=datetime.now(timezone.utc)
        if sync_checked and now-sync_checked<timedelta(seconds=60):return
        sync_checked=now
        previous=favorites.data or base_favorites
        try:
            filename=option(entry,CONF_FAVORITES_PATH,"magenta_one_favorites.json")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}\.json",filename):raise ValueError("Ungültiger Dateiname")
            rows=await hass.async_add_executor_job(read_favorites,hass.config.path(filename))
            state={**base_favorites,"channels":rows,"status":"verfügbar (Datei)","quelle":"Lokale Favoritendatei",
                   "vollstaendig":True,"erfasst":len(rows),"erwartet":len(rows),"fehler":None}
        except (OSError,ValueError,TypeError) as exc:
            state={**previous,"status":"Dateisynchronisierung fehlgeschlagen","fehler":type(exc).__name__}
        if state!=previous:
            if state.get("status")=="verfügbar (Datei)":
                try:await sync_store.async_save(state)
                except OSError:_LOGGER.warning("MagentaTV Favoritendatei: Cache konnte nicht gespeichert werden")
            favorites.async_set_updated_data(state)
    async def adb(command):
        if direct:
            return await hass.async_add_executor_job(direct.shell,command)
        reply=await hass.services.async_call("androidtv","adb_command",
            {"entity_id":adb_id,"command":command},blocking=True,return_response=True)
        result=reply.get(adb_id,reply) if isinstance(reply,dict) else {}
        return result.get("adb_response")
    async def inspect_intents():
        # Read-only; no key presses, no activities launched, no persistent output.
        # Keep the response small: full dumpsys can contain sensitive device data.
        package=MAGENTA_PACKAGE
        async with adb_lock:
            try:
                package_path=await adb("pm path "+package)
                if not isinstance(package_path,str) or "package:" not in package_path:
                    return {"status":"MagentaTV-Paket nicht gefunden", "package":package}
                result=await adb("dumpsys package "+package)
                if not isinstance(result,str) or not result.strip():
                    return {"status":"Keine Paketinformationen erhalten", "package":package}
                lines=[]
                for line in result.splitlines():
                    stripped=line.strip()
                    # Only manifest resolver/intent clues, never user data or permissions.
                    if (len(stripped)<=240 and re.search(
                        r"(?i)(android.intent.action.VIEW|android.intent.category.BROWSABLE|"
                        r"scheme:|host:|path:|dat=|deeplink|deep.link|channel|tune|"
                        r"activity resolver table|intent filter|magentatv)",stripped)):
                        if len(lines)<65:
                            lines.append(stripped)
                return {"status":"Paketinformationen gelesen", "package":package,
                        "hinweis":"Gefundene Zeilen beweisen keine funktionierende Senderumschaltung.",
                        "treffer":lines, "ausgabe_gekuerzt":len(lines)>=65}
            except Exception as exc:
                raise HomeAssistantError(f"MagentaTV-Diagnose fehlgeschlagen: {type(exc).__name__}") from exc

    async def test_channels(start,count):
        nonlocal last_digits
        # Run on one selected receiver only. No disk writes, no polling task.
        rows=list(channel_options((favorites.data or {}).get("channels",[])).items())
        total=len(rows)
        if not rows:
            raise HomeAssistantError("Keine Favoritensender verfügbar")
        if start>total:
            raise HomeAssistantError(f"Startposition außerhalb der Senderliste (1–{total})")
        if not (live.data or {}).get("connected") and direct:
            raise HomeAssistantError("ADB-Verbindung zur Box nicht verfügbar")
        if not (live.data or {}).get("sender") or (live.data or {}).get("playback") not in ("playing","paused","buffering"):
            raise HomeAssistantError("Bitte zuerst Live-TV auf dem gewählten Receiver öffnen")
        results=[]
        # The status refresh needs the ADB lock itself: never hold it meanwhile.
        for label,row in rows[start-1:start-1+count]:
            action=next_action()
            try:
                async with adb_lock:
                    await send_keys(digit_command(row["number"]))
                    last_digits=time.monotonic()
                await asyncio.sleep(DIGIT_PAUSE)
                if action!=generation:
                    results.append({"nummer":row["number"],"erwartet":label,"fehler":"Durch andere Bedienung abgebrochen"})
                    break
                await live.async_refresh()
                actual=(live.data or {}).get("sender")
                result=channel_confirmation(channel_options((favorites.data or {}).get("channels",[])),actual,label)
                results.append({"nummer":row["number"],"erwartet":label,
                                "gemeldet":actual,"pruefung":result})
            except Exception as exc:
                results.append({"nummer":row["number"],"erwartet":label,
                                "fehler":type(exc).__name__})
                break  # Never continue blindly after an ADB/refresh failure.
        return {"receiver":entry.title,"gesamt":total,"start":start,
                "getestet":len(results),"naechster_start":start+len(results)
                    if start+len(results)<=total else None,
                "hinweis":"Eine Namensübereinstimmung ohne Kanal-ID beweist keine HD/UHD-Qualität. "
                          "Test schaltet echte Sender um. Keine Daten werden gespeichert.",
                "sender":results}

    async def watch_next_probe():
        # Runs only when the user explicitly downloads integration diagnostics.
        # No foreground UI changes, history storage, extra polling or login.
        from .watch_next import probe_command, probe_result
        async with adb_lock:
            try:
                status=await hass.async_add_executor_job(direct.status) if direct else parse_status(await adb(STATUS_COMMAND))
                package=status.get("app_id")
                if not package or package==MAGENTA_PACKAGE or status.get("playback") not in ("playing","paused","buffering"):
                    return {"status":"Keine aktive Streaming-Wiedergabe"}
                if status.get("app_title"):
                    return {"app":package,"status":"Titel bereits über Android verfügbar"}
                result=probe_result(await adb(probe_command(package)),package,status.get("app_position"))
                return {"app":package,**result}
            except Exception as exc:
                return {"status":"Abfrage fehlgeschlagen","error":type(exc).__name__}
    async def key_command(command):
        # Commands have already been validated as Android key events.
        async with adb_lock:
            try:
                reply=await adb(command)
                if isinstance(reply,str) and ("Error:" in reply or "Exception" in reply):
                    raise ValueError("Android-Tastenbefehl abgelehnt")
            except Exception as exc:
                raise HomeAssistantError(f"Fernbedienungsbefehl fehlgeschlagen: {type(exc).__name__}") from exc
        refresh_soon(0.4)

    # Every tuning or app action gets a number; only the latest one counts.
    generation=0
    last_digits=0.0
    def next_action():
        nonlocal generation
        generation+=1
        return generation
    refresh_timer=None
    def cancel_refresh():
        nonlocal refresh_timer
        if refresh_timer:refresh_timer();refresh_timer=None
    def refresh_soon(delay):
        """Confirm a command in the background instead of blocking the caller."""
        nonlocal refresh_timer
        cancel_refresh()
        @callback
        def run(_now):
            nonlocal refresh_timer
            refresh_timer=None
            entry.async_create_background_task(hass,live.async_refresh(),"MagentaTV command refresh")
        refresh_timer=async_call_later(hass,delay,run)
    entry.async_on_unload(cancel_refresh)

    def require_live_tv():
        if not direct:
            state=hass.states.get(control_id)
            if not state or state.state in ("off","unknown","unavailable"):
                raise HomeAssistantError("MagentaTV One ist nicht eingeschaltet oder erreichbar")
        elif not (live.data or {}).get("connected"):
            raise HomeAssistantError("ADB-Verbindung zur Box nicht verfügbar")
        if not is_live_tv():
            raise HomeAssistantError("Bitte zuerst Live-TV auf der MagentaTV One öffnen")
    def is_live_tv():
        state=live.data or {}
        return bool(state.get("sender")) and state.get("playback") in ("playing","paused","buffering")
    async def send_keys(command):
        reply=await adb(command)
        if isinstance(reply,str) and ("Error:" in reply or "Exception" in reply):
            raise HomeAssistantError("Android hat den Tastenbefehl abgelehnt")

    tuning=None
    last_station=(None,0.0)
    def pending_station():
        """(name, number) to show while the receiver itself reports nothing."""
        if tuning:return tuning[1]
        state=live.data or {}
        if (not state.get("sender") and state.get("app_id")==MAGENTA_PACKAGE and state.get("playback")!="off"
                and last_station[0] and time.monotonic()-last_station[1]<STATION_GAP):
            return last_station[0],None
        return None

    async def tune(row,label):
        """Select a channel. A newer selection silently replaces this one."""
        nonlocal tuning
        action=next_action()
        tuning=(action,(row["name"],row["number"]))
        live.async_update_listeners()
        try:await select_channel(action,row,label)
        finally:
            if tuning and tuning[0]==action:
                tuning=None
                live.async_update_listeners()

    async def select_channel(action,row,label):
        nonlocal last_digits
        if direct and (live.data or {}).get("playback")=="off":
            await device_command("turn_on")
            await live.async_refresh()
            if action!=generation:return
        if not is_live_tv():
            await app_command("Live TV",action)
            if action!=generation:return
        pause=last_digits+DIGIT_PAUSE-time.monotonic()
        if pause>0:await asyncio.sleep(pause)
        if action!=generation:return
        async with adb_lock:
            if action!=generation:return
            require_live_tv()
            # Another call may have sent digits while this one waited.
            pause=last_digits+DIGIT_PAUSE-time.monotonic()
            if pause>0:await asyncio.sleep(pause)
            if action!=generation:return
            try:await send_keys(digit_command(row["number"]))
            except HomeAssistantError:raise
            except Exception as exc:
                raise HomeAssistantError(f"Senderwechsel fehlgeschlagen: {type(exc).__name__}") from exc
            finally:last_digits=time.monotonic()
        # Do not announce success based on key injection alone. Verify actual
        # receiver metadata for the selected sender before returning success.
        started=time.monotonic()
        while True:
            await asyncio.sleep(0.6)
            if action!=generation:return
            await live.async_refresh()
            if action!=generation:return
            confirmation=channel_confirmation(
                channel_options((favorites.data or {}).get("channels",[])),
                (live.data or {}).get("sender"),label)
            elapsed=time.monotonic()-started
            # Ambiguous: the station is right, but the receiver does not say
            # whether it is e.g. RTL HD or RTL UHD. Not a failed action.
            if confirmation=="verified" or (confirmation=="ambiguous" and elapsed>=DIGIT_PAUSE):return
            if elapsed>=TUNE_TIMEOUT:
                shown=(live.data or {}).get("sender") or "keinen Sender"
                raise HomeAssistantError(
                    f"Senderwechsel nicht bestätigt: Nummer {row['number']} sollte „{row['name']}“ sein, "
                    f"die Box meldet „{shown}“. Stimmt die Reihenfolge der Senderliste mit der Box überein?")

    async def zap(direction):
        next_action()
        async with adb_lock:
            require_live_tv()
            try:await send_keys(transport_command(direction))
            except HomeAssistantError:raise
            except Exception as exc:
                raise HomeAssistantError(f"Senderwechsel fehlgeschlagen: {type(exc).__name__}") from exc
        refresh_soon(1)

    async def device_command(action,**kwargs):
        nonlocal failures,retry_after
        if not direct:
            await hass.services.async_call("media_player",action,{"entity_id":control_id,**kwargs},blocking=True)
            return
        async with adb_lock:
            state=live.data or {}
            try:
                if action=="turn_on":
                    await hass.async_add_executor_job(direct.wake,entry.data.get(CONF_MACS) or ())
                    failures=0;retry_after=None
                elif not state.get("connected"):
                    raise HomeAssistantError("MagentaTV One ist nicht erreichbar")
                else:
                    command=control_command(action,state,**kwargs)
                    if command:
                        # Absolute commands are safe to repeat, single key steps are not.
                        await hass.async_add_executor_job(direct.shell,command,action in ("turn_off","volume_set"))
            except HomeAssistantError:raise
            except Exception as exc:
                if action=="turn_on" and is_unreachable(exc):
                    raise HomeAssistantError("MagentaTV One lässt sich nicht aufwecken: im Standby ist sie nicht über das Netzwerk erreichbar") from exc
                raise HomeAssistantError(f"MagentaTV-Befehl fehlgeschlagen: {type(exc).__name__}") from exc
            # Show the expected result at once; the next status corrects it if needed.
            expected={}
            low,high=state.get("volume_min"),state.get("volume_max")
            if action=="volume_set":expected={"volume_level":round((high-low)*float(kwargs["volume_level"]))/(high-low)}
            elif action in ("volume_up","volume_down") and state.get("volume_level") is not None and high:
                step=(1 if action=="volume_up" else -1)/(high-low)
                expected={"volume_level":min(1,max(0,state["volume_level"]+step))}
            elif action=="volume_mute":expected={"is_volume_muted":bool(kwargs["is_volume_muted"])}
            elif action=="turn_off":
                expected={"sender":None,"titel":None,"playback":"off","app_id":None}
                state={k:v for k,v in state.items() if not k.startswith("app_")}
            if expected:live.async_set_updated_data({**state,**expected})
        refresh_soon({"turn_on":0.5,"turn_off":2}.get(action,0.8))

    # App discovery is cached per box. Failure never prevents normal TV status.
    applications=parse_apps("")
    apps_checked=None
    apps_error=None

    async def refresh_apps(result):
        nonlocal applications,apps_checked,apps_error
        now=datetime.now(timezone.utc)
        if result.get("playback")!="off" and (apps_checked is None or now-apps_checked>=timedelta(minutes=option(entry,CONF_APP_POLL,DEFAULT_APP_POLL) if not apps_error else 5)):
            apps_checked=now
            try:
                reply=await adb(APP_QUERY)
                if not isinstance(reply,str) or "__MAGENTA_PACKAGES__" not in reply:
                    raise ValueError("Keine App-Liste")
                applications=parse_apps(reply)
                apps_error=None
            except Exception as exc:
                apps_error=type(exc).__name__
        # ADB uptime-to-wall-clock conversion can differ by milliseconds on
        # identical playback reports. Retain an unchanged anchor to avoid
        # synthetic Recorder writes.
        previous=live.data or {}
        new_stamp=result.get("app_position_updated_at")
        old_stamp=previous.get("app_position_updated_at")
        if new_stamp is not None and old_stamp is not None and all(
            result.get(k)==previous.get(k) for k in ("app_id","app_title","app_position","app_playback_speed","playback")
        ) and abs((new_stamp-old_stamp).total_seconds())<2:
            result["app_position_updated_at"]=old_stamp
        return {**result,"apps":applications,"apps_fehler":apps_error}

    async def app_command(app,action=None):
        if action is None:action=next_action()
        raw=(live.data or {}).get("apps",applications)
        apps_now=catalog_options(raw,catalog.data or {})
        row=apps_now.get(app) or raw.get(app)
        if not row:
            aliases={"Chromecast":"com.google.android.apps.mediashell"}
            package_or_label=aliases.get(app,app)
            matches=[v for v in apps_now.values() if v["package"]==package_or_label]
            row=matches[0] if len(matches)==1 else None
        if not row:
            raise HomeAssistantError("App ist nicht in der installierten App-Liste")
        package=row["package"]
        async def send(command):
            async with adb_lock:
                if direct and not (live.data or {}).get("connected"):
                    raise HomeAssistantError("ADB-Verbindung nicht verfügbar")
                reply=await adb(command)
                if isinstance(reply,str) and ("Error:" in reply or "Exception" in reply):
                    raise HomeAssistantError("Android konnte die App nicht öffnen")
        async def check(is_live=False,seconds=4.5):
            started=time.monotonic()
            while time.monotonic()-started<seconds:
                await asyncio.sleep(0.6)
                if action!=generation:return True  # Replaced by a newer action.
                await live.async_refresh()
                state=live.data or {}
                if is_live:
                    if state.get("sender") and state.get("playback") in ("playing","paused","buffering"):
                        return True
                elif state.get("app_id")==package:
                    return True
            return False
        if package==MAGENTA_PACKAGE:
            if (live.data or {}).get("sender"):return
            await send("input keyevent KEYCODE_TV")
            if await check(True,3):return
            await send(launch_command(row))
            if await check(True,4):return
            await send("input keyevent KEYCODE_TV")
            if await check(True):return
            raise HomeAssistantError("Live-TV konnte nicht bestätigt werden. Bitte an der Box öffnen.")
        await send(launch_command(row))
        if not await check():
            raise HomeAssistantError("App-Start konnte nicht bestätigt werden")

    failures=0
    retry_after=None
    health_tick=lambda:None
    def polling(state):
        seconds=option(entry,CONF_POLL,DEFAULT_POLL)
        if state=="off":seconds=max(seconds,option(entry,CONF_STANDBY_POLL,DEFAULT_STANDBY_POLL))
        elif state=="unknown":seconds=max(seconds,15)
        live.update_interval=timedelta(seconds=seconds)
    async def adb_update():
        nonlocal last_station
        result=await read_status()
        if result and result.get("sender"):last_station=(result["sender"],time.monotonic())
        return result
    async def read_status():
        nonlocal failures,retry_after
        # Repairs still age while the coordinator suppresses identical updates.
        health_tick()
        await refresh_favorites()
        if direct:
            now=datetime.now(timezone.utc)
            if retry_after and now<retry_after:
                return live.data
            try:
                async with adb_lock:
                    result=await hass.async_add_executor_job(direct.status)
                    failures=0;retry_after=None
                    polling(result.get("playback"))
                    return await refresh_apps(result)
            except Exception as exc:
                failures+=1
                previous=live.data or {}
                if failures<=TOLERATED_FAILURES and previous.get("connected"):
                    live.update_interval=timedelta(seconds=2)
                    return previous
                retry_after=datetime.now(timezone.utc)+timedelta(seconds=min(60,5*2**min(max(0,failures-1-TOLERATED_FAILURES),4)))
                # A closed port or silent host is what standby looks like, so
                # the player stays available as "off" and can be turned on.
                unreachable=is_unreachable(exc)
                state="off" if unreachable else "unknown"
                polling("unknown")
                return {"sender":None,"titel":None,"playback":state,"connected":False,"fault":not unreachable,
                        "apps":applications,"fehler":f"ADB-Verbindung: {type(exc).__name__}"}
        control=hass.states.get(control_id)
        if control and control.state=="off":
            polling("off")
            return {"sender":None,"titel":None,"playback":"off","apps":applications}
        target=hass.states.get(adb_id)
        if not target or target.state in ("unknown","unavailable"):
            polling("unknown")
            return {"sender":None,"titel":None,"playback":"unknown","apps":applications,"fehler":"ADB nicht verfügbar"}
        try:
            async with adb_lock:
                result=parse_status(await adb(STATUS_COMMAND))
                polling(result.get("playback"))
                return await refresh_apps(result)
        except Exception as exc:
            polling("unknown")
            return {"sender":None,"titel":None,"playback":"unknown","apps":applications,"fehler":str(exc)[:180]}
    live=DataUpdateCoordinator(hass,_LOGGER,config_entry=entry,name="MagentaTV One Live",update_method=adb_update,always_update=False,update_interval=timedelta(seconds=option(entry,CONF_POLL,DEFAULT_POLL)))
    def catalog_packages():
        current=live.data or {}
        packages={row["package"] for row in (current.get("apps") or applications).values()}
        active=current.get("app_id")
        if active and (active in KNOWN or not active.startswith(SYSTEM_PREFIXES)):
            packages.add(active)
        return tuple(sorted(packages))
    async def catalog_update():
        packages=catalog_packages()
        limit=asyncio.Semaphore(3)
        async def lookup(package):
            async with limit:
                metadata=await hass.async_add_executor_job(play_catalog.lookup,package)
                old=(catalog.data or {}).get(package,{})
                row={**old,**metadata}
                row.pop("cached_icon",None);row.pop("logo_source",None)
                url=fallback_logo(package,row)
                filename,source=await hass.async_add_executor_job(icons.resolve,package,url)
                # Only try the box for apps not listed on Google Play, only
                # while awake and on a direct authorized connection.
                if not filename and not url and direct and (live.data or {}).get("connected") and (live.data or {}).get("playback")!="off":
                    async with adb_lock:
                        filename,source=await hass.async_add_executor_job(icons.resolve,package,None,lambda p:apk_icon(direct.shell,p))
                if filename:row.update(cached_icon=filename,logo_source=source)
                elif url:row["logo_source"]="Google Play (online)"
                return package,row
        # Independent from ADB polling and EPG: slow/blocked Google requests
        # must never prevent receiver control or loading the integration.
        result=dict(await asyncio.gather(*(lookup(package) for package in packages)))
        if result!=(catalog.data or {}):
            try:await catalog_store.async_save(result)
            except OSError:_LOGGER.warning("MagentaTV: App-Katalog konnte nicht gespeichert werden")
        return result
    catalog=DataUpdateCoordinator(hass,_LOGGER,config_entry=entry,name="MagentaTV Google Play Apps",
        update_method=catalog_update,always_update=False,update_interval=timedelta(hours=6))
    catalog.async_set_updated_data(catalog_saved)

    async def find_artwork(current,sender,live_title,now):
        """Complete the current programme with a verified image."""
        p=current.get("aktuell")
        # Keep the original MagentaTV EPG image whenever it is valid.
        # TV Movie is only queried as a fallback.
        matching=bool(p and programme_title_matches(p.get("title"),live_title,sender))
        preferred=None
        if matching and p.get("image") and not await image_ok(p["image"]):
            p["image"]=None
            p["image_error"]="MagentaTV-Bild nicht abrufbar"
        if matching and p.get("image"):
            current["tvmovie_status"]="Nicht benötigt (MagentaTV-Bild verfügbar)"
        elif live_title:
            try:
                preferred=await hass.async_add_executor_job(tvmovie.resolve,sender,live_title,p if matching else None,now,image_cache.valid)
            except Exception:
                preferred=None
            current["tvmovie_status"]="Programmbild gefunden" if preferred else "Kein eindeutiges Programmbild"
        if preferred and await image_ok(preferred.get("image")):
            if matching:
                p.update({k:v for k,v in preferred.items() if k!="end"})
            else:
                current["tv_image"]={**preferred,"sender":sender,"title":live_title}
        elif matching:
            if p.get("image"):
                p["image_source"]="MagentaTV"
                p["image_status"]="Programmbild gefunden"
            else:
                fallback=await hass.async_add_executor_job(artwork.resolve,sender,p,now,image_cache.valid)
                p["image"]=fallback.get("image")
                p["image_source"]=fallback.get("source")
                p["image_status"]=fallback.get("status")
                p["image_error"]=fallback.get("error")
                if not p.get("image") and option(entry,CONF_ARTWORK,True):
                    alternative=await hass.async_add_executor_job(series.resolve_programme,p.get("title"),p.get("sub_title"))
                    if alternative and await image_ok(alternative.get("image")):
                        p.update(image=alternative["image"],image_source=alternative["source"],
                                 image_status=alternative["status"],image_attribution=alternative["attribution"],image_kind=alternative.get("image_kind","series"))
        return current

    artwork_task=None
    def watched():
        state=live.data or {}
        return state.get("sender"),state.get("titel"),state.get("app_id"),state.get("app_title")
    def cancel_artwork():
        nonlocal artwork_task
        if artwork_task and not artwork_task.done():artwork_task.cancel()
        artwork_task=None
    entry.async_on_unload(cancel_artwork)
    async def complete_artwork(target,key,current,now):
        """Runs after the programme is already visible; zapping cancels it."""
        sender,live_title,app_id,app_title=target
        try:
            app_image=None
            if sender:
                current=await find_artwork(current,sender,live_title,now)
                shared._put(current_cache,key,(now,current),32)
            else:
                found=await hass.async_add_executor_job(series.resolve,app_title)
                if found and await image_ok(found.get("image")):app_image={**found,"app_id":app_id,"title":app_title}
        except Exception as exc:
            _LOGGER.debug("MagentaTV-Bildsuche fehlgeschlagen: %s",type(exc).__name__)
            return
        if watched()==target:epg.async_set_updated_data({"current":current,"app_image":app_image})

    async def epg_update():
        """Publish programme data at once and look for images separately."""
        nonlocal artwork_task
        cancel_artwork()
        target=watched()
        sender,live_title,app_id,app_title=target
        now=datetime.now(timezone.utc)
        if not sender:
            shown=(epg.data or {}).get("app_image") or {}
            if not (shown.get("app_id")==app_id and shown.get("title")==app_title):shown=None
            if app_title and not shown and option(entry,CONF_ARTWORK,True):
                artwork_task=entry.async_create_background_task(hass,complete_artwork(target,None,{},now),"MagentaTV app artwork",eager_start=False)
            return {"current":await shared.current(hass,None,now),"app_image":shown}
        key=(sender,live_title,bool(option(entry,CONF_ARTWORK,True)))
        cached=current_cache.get(key)
        if cached:
            known=cached[1];programme=known.get("aktuell") or {}
            image=programme.get("image") or (known.get("tv_image") or {}).get("image")
            # Lower retry rate for missing images; never reuse an expired programme.
            valid=active_programme(programme,now)
            if not programme and known.get("tv_image"):
                try:valid=now<datetime.fromisoformat(known["tv_image"]["end"].replace("Z","+00:00"))
                except (KeyError,ValueError,TypeError):valid=False
            age=now-cached[0]
            if (valid and age<timedelta(minutes=5 if image else 3)) or (not programme and not image and age<timedelta(seconds=30)):
                current_cache.move_to_end(key)
                return {"current":known,"app_image":None}
        current=await shared.current(hass,sender,now,live_title)
        search=deepcopy(current)
        p=current.get("aktuell")
        previous=(epg.data or {}).get("current") or {}
        old=previous.get("aktuell") or {}
        if p and previous.get("sender")==sender and old.get("image") and all(old.get(k)==p.get(k) for k in ("title","start")):
            # Same programme: keep the verified image while it is renewed.
            p.update({k:v for k,v in old.items() if k.startswith("image")})
        elif p:p.update(image=None,image_status="Bild wird gesucht")
        elif previous.get("sender")==sender and (previous.get("tv_image") or {}).get("title")==live_title:
            current["tv_image"]=previous["tv_image"]
        artwork_task=entry.async_create_background_task(hass,complete_artwork(target,key,search,now),"MagentaTV artwork",eager_start=False)
        return {"current":current,"app_image":None}
    epg=DataUpdateCoordinator(hass,_LOGGER,config_entry=entry,name="MagentaTV One Programm",update_method=epg_update,always_update=False,
        update_interval=timedelta(minutes=option(entry,CONF_EPG_POLL,DEFAULT_EPG_POLL)),
        # Home Assistant's default would delay the second channel change by 10 seconds.
        request_refresh_debouncer=Debouncer(hass,_LOGGER,cooldown=0.5,immediate=True))
    async def bundesliga_update():
        await load_directory()
        entry.async_create_background_task(hass,preload_logos(),"MagentaTV station logos")
        return await shared.bundesliga(hass,datetime.now(timezone.utc))
    bundesliga=DataUpdateCoordinator(hass,_LOGGER,config_entry=entry,name="MagentaTV Bundesliga",
        update_method=bundesliga_update,always_update=False,update_interval=timedelta(minutes=15))
    bundesliga.async_set_updated_data({})
    def station_logo(sender):
        return shared.logo(channel_identity(sender) if sender else None,channel_identity)
    await live.async_config_entry_first_refresh()
    # Initial EPG values set immediately; real network refresh after platforms loaded.
    epg.async_set_updated_data({"current":{}})
    data={"pending_station":pending_station,"refresh_account":refresh_account,"tune":tune,"zap":zap,"bundesliga":bundesliga,"station_logo":station_logo,"image_cache":image_cache,"icons":icons,"guide":guide,"live":live,"epg":epg,"catalog":catalog,"adb":adb_id,"control":control_id,"favorites":favorites,"key_command":key_command,"device_command":device_command,"app_command":app_command,"direct":direct,"watch_next_probe":watch_next_probe,"inspect_intents":inspect_intents,"test_channels":test_channels}
    hass.data.setdefault(DOMAIN,{})[entry.entry_id]=data
    # Remove only this entry's obsolete import button from the registry.
    registry=er.async_get(hass)
    old_button=registry.async_get_entity_id("button",DOMAIN,entry.entry_id+"_import_favorites")
    if old_button:
        registry.async_remove(old_button)
    refresh_button=registry.async_get_entity_id("button",DOMAIN,entry.entry_id+"_refresh_favorites")
    if refresh_button and not account.connected:
        registry.async_remove(refresh_button)
    await hass.config_entries.async_forward_entry_setups(entry,PLATFORMS)
    previous=watched()
    previous_packages=catalog_packages()
    gap_timer=None
    def cancel_gap():
        nonlocal gap_timer
        if gap_timer:gap_timer();gap_timer=None
    entry.async_on_unload(cancel_gap)
    @callback
    def end_gap(_now):
        nonlocal gap_timer
        gap_timer=None
        live.async_update_listeners()
    def changed():
        nonlocal previous,previous_packages,gap_timer
        packages=catalog_packages()
        if packages!=previous_packages:
            previous_packages=packages
            entry.async_create_background_task(hass,catalog.async_request_refresh(),"MagentaTV app catalog change")
        current=watched()
        if previous[0] and not current[0]:
            cancel_gap()
            gap_timer=async_call_later(hass,STATION_GAP+0.5,end_gap)
        if current!=previous:
            previous=current
            entry.async_create_background_task(hass,epg.async_request_refresh(),"MagentaTV One sender change")
    entry.async_on_unload(live.async_add_listener(changed))
    identified=False
    async def identify():
        """Remember serial and MAC once: for rediscovery and Wake-on-LAN."""
        nonlocal identified
        try:
            async with adb_lock:found=await hass.async_add_executor_job(direct.identity)
        except Exception:
            identified=False
            return
        data={**entry.data}
        if found["macs"]:data[CONF_MACS]=found["macs"]
        if found["serial"]:data[CONF_SERIAL]=found["serial"]
        if data!=dict(entry.data):hass.config_entries.async_update_entry(entry,data=data)
    def check_identity():
        nonlocal identified
        if direct and not identified and (live.data or {}).get("connected"):
            identified=True
            entry.async_create_background_task(hass,identify(),"MagentaTV identity")
    entry.async_on_unload(live.async_add_listener(check_identity))
    check_identity()
    from homeassistant.helpers import issue_registry as ir
    health=HealthTracker()
    issued={}
    def check_health():
        state=live.data or {};current=(epg.data or {}).get("current") or {}
        faults={
            "connection":bool(state.get("fault")) if direct else bool(state.get("fehler")) and state.get("playback")!="off",
            "unreachable":bool(direct and not state.get("connected") and not state.get("fault")),
            "epg":bool(state.get("sender") and current.get("sender")==state.get("sender") and current.get("status")=="fehler"),
            "no_channels":not (favorites.data or {}).get("channels"),
            "channels_copy":(favorites.data or {}).get("quelle")=="Gespeicherte Favoriten",
            "favorites":bool((favorites.data or {}).get("status")=="Dateisynchronisierung fehlgeschlagen"),
        }
        for key,fault in faults.items():
            result=health.update(key,fault,delay={"unreachable":timedelta(hours=24),"no_channels":timedelta(seconds=20),"channels_copy":timedelta(seconds=20)}.get(key))
            if result is None or issued.get(key)==result:continue
            issued[key]=result
            issue_id=entry.entry_id+"_"+key
            if result:
                ir.async_create_issue(hass,DOMAIN,issue_id,is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,translation_key=key,
                    translation_placeholders={"name":instance_name(entry)})
            else:ir.async_delete_issue(hass,DOMAIN,issue_id)
    for coordinator in (live,epg,favorites):
        entry.async_on_unload(coordinator.async_add_listener(check_health))
    health_tick=check_health
    check_health()
    entry.async_create_background_task(hass,epg.async_request_refresh(),"MagentaTV One initial EPG")
    entry.async_create_background_task(hass,catalog.async_request_refresh(),"MagentaTV initial Play catalog")
    entry.async_create_background_task(hass,bundesliga.async_request_refresh(),"MagentaTV initial Bundesliga")
    check_account()
    return True

async def async_unload_entry(hass,entry):
    ok=await hass.config_entries.async_unload_platforms(entry,PLATFORMS)
    if ok:
        data=hass.data[DOMAIN].pop(entry.entry_id,None)
        if data and data.get("direct"):
            await hass.async_add_executor_job(data["direct"].close)
    return ok

async def async_remove_entry(hass,entry):
    """Delete this receiver's cached lists; the ADB key stays reusable."""
    for name in ("app_catalog","favorites","file_favorites"):
        await Store(hass,1,f"{DOMAIN}.{entry.entry_id}.{name}").async_remove()
