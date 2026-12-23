"""MagentaTV One: combine live receiver metadata with the MagentaTV web EPG."""
import asyncio
from datetime import datetime, timedelta, timezone
import logging
from homeassistant.const import Platform
from homeassistant.core import SupportsResponse
import voluptuous as vol
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from .api import EPGClient, parse_adb, norm, programme_title_matches
from .channels import channel_options, match_channel, channel_confirmation
from .artwork import XMLTVArtwork
from .series_artwork import SeriesArtwork
from .tvmovie_artwork import TVMovieArtwork
from .programme_cache import ProgrammeImageCache, SharedEPG, active_programme
from .favorite_sync import read_favorites
from .favorites import initial_favorites
from .web_favorites import HAS_LOGOS, LOGO_DIR
from homeassistant.helpers.storage import Store
from homeassistant.helpers import entity_registry as er
from .const import (DOMAIN, CONF_ADB, CONF_CONTROL, CONF_HOST, CONF_PORT, instance_name, option,
    CONF_POLL, CONF_EPG_POLL, CONF_APP_POLL, CONF_ARTWORK, CONF_FAVORITES_FILE,
    DEFAULT_POLL, DEFAULT_EPG_POLL, DEFAULT_APP_POLL, CONF_STANDBY_POLL, DEFAULT_STANDBY_POLL, CONF_FAVORITES_PATH)
from .direct_adb import DirectADB, control_command, STATUS_COMMAND, parse_status
from .apps import APP_QUERY, MAGENTA_PACKAGE, KNOWN, SYSTEM_PREFIXES, parse_apps, launch_command
from .play_catalog import PlayCatalog, catalog_options, fallback_logo
from .icon_cache import IconCache, ASSET_BASE, apk_icon
from .health import HealthTracker
from pathlib import Path
from .apps import PACKAGE_RE
import re

_LOGGER=logging.getLogger(__name__)
PLATFORMS=[Platform.MEDIA_PLAYER,Platform.SENSOR,Platform.REMOTE]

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
    direct=DirectADB(option(entry,CONF_HOST,entry.data.get(CONF_HOST)),option(entry,CONF_PORT,5555),
                      hass.config.path(".storage",DOMAIN,"keys")) if CONF_HOST in entry.data else None
    # Preserve the per-entry import and fall back to the supplied account web snapshot.
    seed_id=adb_id
    shared=hass.data.get(DOMAIN+"_shared_epg")
    if shared is None:
        shared=hass.data[DOMAIN+"_shared_epg"]=SharedEPG(EPGClient())
    image_cache=hass.data.setdefault(DOMAIN+"_programme_images",ProgrammeImageCache())
    artwork=hass.data.setdefault(DOMAIN+"_artwork",XMLTVArtwork())
    series=hass.data.setdefault(DOMAIN+"_series_artwork",SeriesArtwork())
    tvmovie=hass.data.setdefault(DOMAIN+"_tvmovie_artwork",TVMovieArtwork())
    play_catalog=hass.data.setdefault(DOMAIN+"_play_catalog",PlayCatalog())
    lock=shared.resolve_lock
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
    favorites=DataUpdateCoordinator(hass,_LOGGER,name="MagentaTV One Favoriten")
    base_favorites=initial_favorites(saved,seed_id)
    favorites.async_set_updated_data(base_favorites)
    sync_checked=None
    sync_store=Store(hass,1,f"{DOMAIN}.{entry.entry_id}.file_favorites")
    if option(entry,CONF_FAVORITES_FILE,False):
        last_valid=await sync_store.async_load()
        if isinstance(last_valid,dict) and last_valid.get("channels"):
            favorites.async_set_updated_data(last_valid)
    async def refresh_favorites():
        nonlocal sync_checked
        if not option(entry,CONF_FAVORITES_FILE,False):return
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
        from .channels import digit_command
        results=[]
        async with adb_lock:
            for label,row in rows[start-1:start-1+count]:
                try:
                    response=await adb(digit_command(row["number"]))
                    if isinstance(response,str) and ("Error:" in response or "Exception" in response):
                        raise ValueError("ADB-Befehl abgelehnt")
                    await asyncio.sleep(2.5)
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
        await asyncio.sleep(0.3)
        await live.async_request_refresh()

    async def remote_command(command,expected_sender=None):
        async with adb_lock:
            if not direct:
                state=hass.states.get(control_id)
                if not state or state.state in ("off","unknown","unavailable"):
                    raise HomeAssistantError("MagentaTV One ist nicht eingeschaltet oder erreichbar")
            elif not (live.data or {}).get("connected"):
                raise HomeAssistantError("ADB-Verbindung zur Box nicht verfügbar")
            if not (live.data or {}).get("sender") or (live.data or {}).get("playback") not in ("playing","paused","buffering"):
                raise HomeAssistantError("Bitte zuerst Live-TV auf der MagentaTV One öffnen")
            await adb(command)
        # Do not announce success based on key injection alone. Verify actual
        # receiver metadata for the selected sender before returning success.
        if expected_sender:
            confirmation="mismatch"
            for _ in range(4):
                await asyncio.sleep(2)
                await live.async_refresh()
                current=(live.data or {}).get("sender")
                confirmation=channel_confirmation(
                    channel_options((favorites.data or {}).get("channels",[])),
                    current,expected_sender)
                if confirmation=="verified":
                    return
            if confirmation=="ambiguous":
                # The requested station family is active, but the receiver does
                # not expose the channel number/quality (e.g. RTL HD vs UHD).
                # Do not falsely report a failed action; this is NOT a verified
                # quality-specific selection.
                return
            raise HomeAssistantError("Senderwechsel nicht bestätigt. Bitte den TV und die Kanalnummer prüfen.")
        await asyncio.sleep(0.5)
        await live.async_refresh()
    async def device_command(action,**kwargs):
        nonlocal failures,retry_after
        if not direct:
            await hass.services.async_call("media_player",action,{"entity_id":control_id,**kwargs},blocking=True)
            return
        async with adb_lock:
            try:
                command=control_command(action,live.data or {},**kwargs)
                if command:
                    await adb(command)
                failures=0;retry_after=None
            except Exception as exc:
                raise HomeAssistantError(f"MagentaTV-Befehl fehlgeschlagen: {type(exc).__name__}") from exc
        await asyncio.sleep(0.5)
        await live.async_refresh()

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

    async def app_command(app):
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
        async def check(is_live=False,tries=3):
            for _ in range(tries):
                await asyncio.sleep(1.5)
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
            if await check(True,2):return
            await send(launch_command(row))
            if await check(True,2):return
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
        nonlocal failures,retry_after
        # Repairs still age while the coordinator suppresses identical updates.
        health_tick()
        await refresh_favorites()
        if direct:
            now=datetime.now(timezone.utc)
            if retry_after and now<retry_after:
                return {"sender":None,"titel":None,"playback":"unknown","connected":False,
                        "apps":applications,"fehler":"ADB-Verbindung: Wiederverbindung wartet"}
            try:
                async with adb_lock:
                    result=await hass.async_add_executor_job(direct.status)
                    failures=0;retry_after=None
                    polling(result.get("playback"))
                    return await refresh_apps(result)
            except Exception as exc:
                failures+=1
                polling("unknown")
                retry_after=datetime.now(timezone.utc)+timedelta(seconds=min(60,5*2**min(failures-1,4)))
                return {"sender":None,"titel":None,"playback":"unknown","connected":False,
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
    live=DataUpdateCoordinator(hass,_LOGGER,name="MagentaTV One Live",update_method=adb_update,always_update=False,update_interval=timedelta(seconds=option(entry,CONF_POLL,DEFAULT_POLL)))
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
    catalog=DataUpdateCoordinator(hass,_LOGGER,name="MagentaTV Google Play Apps",
        update_method=catalog_update,always_update=False,update_interval=timedelta(hours=6))
    catalog.async_set_updated_data(catalog_saved)

    async def epg_update():
        sender=(live.data or {}).get("sender")
        live_title=(live.data or {}).get("titel")
        now=datetime.now(timezone.utc)
        async with lock:
            # One API client, one network operation at a time; cache each channel.
            key=(sender,live_title,bool(option(entry,CONF_ARTWORK,True)))
            cached=current_cache.get(key)
            cached_current=cached[1] if cached else {}
            cached_programme=cached_current.get("aktuell") or {}
            cached_image=cached_programme.get("image") or (cached_current.get("tv_image") or {}).get("image")
            # Lower retry rate for missing images; never reuse an expired programme.
            valid=active_programme(cached_programme,now)
            if not cached_programme and cached_current.get("tv_image"):
                try:valid=now<datetime.fromisoformat(cached_current["tv_image"]["end"].replace("Z","+00:00"))
                except (KeyError,ValueError,TypeError):valid=False
            age=now-cached[0] if cached else timedelta.max
            cache_ttl=timedelta(minutes=5) if cached_image else timedelta(minutes=3)
            if sender and cached and ((valid and age<cache_ttl) or (not cached_programme and not cached_image and age<timedelta(seconds=30))):
                current=cached_current
                current_cache.move_to_end(key)
            else:
                current=await shared.current(hass,sender,now,live_title)
                p=current.get("aktuell")
                # Keep the original MagentaTV EPG image whenever it is valid.
                # TV Movie is only queried as a fallback.
                matching=bool(p and programme_title_matches(p.get("title"),live_title,sender))
                preferred=None
                if matching and p.get("image") and not await image_ok(p["image"]):
                    p["image"]=None
                    p["image_error"]="MagentaTV-Bild nicht abrufbar"
                if sender and live_title:
                    if matching and p.get("image"):
                        current["tvmovie_status"]="Nicht benötigt (MagentaTV-Bild verfügbar)"
                    else:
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
                if sender:
                    shared._put(current_cache,key,(now,current),32)
            bundesliga=await shared.bundesliga(hass,now)
            app_id=(live.data or {}).get("app_id")
            app_title=(live.data or {}).get("app_title")
            app_image=None
            if not sender and app_title and option(entry,CONF_ARTWORK,True):
                found=await hass.async_add_executor_job(series.resolve,app_title)
                if found and await image_ok(found.get("image")):app_image={**found,"app_id":app_id,"title":app_title}
            return {"current":current,"bundesliga":bundesliga,"app_image":app_image}
    epg=DataUpdateCoordinator(hass,_LOGGER,name="MagentaTV One Programm",update_method=epg_update,always_update=False,update_interval=timedelta(minutes=option(entry,CONF_EPG_POLL,DEFAULT_EPG_POLL)))
    await live.async_config_entry_first_refresh()
    # Initial EPG values set immediately; real network refresh after platforms loaded.
    epg.async_set_updated_data({"current":{},"bundesliga":{}})
    data={"image_cache":image_cache,"icons":icons,"guide":guide,"live":live,"epg":epg,"catalog":catalog,"adb":adb_id,"control":control_id,"favorites":favorites,"remote_command":remote_command,"key_command":key_command,"device_command":device_command,"app_command":app_command,"direct":direct,"watch_next_probe":watch_next_probe,"inspect_intents":inspect_intents,"test_channels":test_channels}
    hass.data.setdefault(DOMAIN,{})[entry.entry_id]=data
    # Remove only this entry's obsolete import button from the registry.
    registry=er.async_get(hass)
    old_button=registry.async_get_entity_id("button",DOMAIN,entry.entry_id+"_import_favorites")
    if old_button:
        registry.async_remove(old_button)
    await hass.config_entries.async_forward_entry_setups(entry,PLATFORMS)
    previous=tuple((live.data or {}).get(k) for k in ("sender","titel","app_id","app_title"))
    previous_packages=catalog_packages()
    def changed():
        nonlocal previous,previous_packages
        packages=catalog_packages()
        if packages!=previous_packages:
            previous_packages=packages
            entry.async_create_background_task(hass,catalog.async_request_refresh(),"MagentaTV app catalog change")
        current=tuple((live.data or {}).get(k) for k in ("sender","titel","app_id","app_title"))
        if current!=previous:
            previous=current
            entry.async_create_background_task(hass,epg.async_request_refresh(),"MagentaTV One sender change")
    entry.async_on_unload(live.async_add_listener(changed))
    from homeassistant.helpers import issue_registry as ir
    health=HealthTracker()
    issued={}
    def check_health():
        state=live.data or {};current=(epg.data or {}).get("current") or {}
        faults={
            "connection":bool(state.get("fehler")) and state.get("playback")!="off",
            "epg":bool(state.get("sender") and current.get("sender")==state.get("sender") and current.get("status")=="fehler"),
            "favorites":bool((favorites.data or {}).get("status")=="Dateisynchronisierung fehlgeschlagen"),
        }
        for key,fault in faults.items():
            result=health.update(key,fault)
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
    return True

async def async_unload_entry(hass,entry):
    ok=await hass.config_entries.async_unload_platforms(entry,PLATFORMS)
    if ok:
        data=hass.data[DOMAIN].pop(entry.entry_id,None)
        if data and data.get("direct"):
            await hass.async_add_executor_job(data["direct"].close)
    return ok
