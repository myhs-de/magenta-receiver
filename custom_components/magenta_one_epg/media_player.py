"""A combined media player, based on live ADB metadata and EPG."""
from datetime import datetime, timezone
import hashlib
import time
from pathlib import Path
from .web_favorites import WEB_FAVORITES, HAS_LOGOS, LOGO_DIR
from .apps import parse_apps, MAGENTA_PACKAGE
from .play_catalog import catalog_name, catalog_options, fallback_logo
from homeassistant.components.media_player import MediaPlayerEntity, MediaPlayerEntityFeature, MediaPlayerDeviceClass, MediaPlayerState, MediaType
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.components.media_player import BrowseMedia
from .const import DOMAIN, instance_name, reachable
from .api import programme_title_matches, BERLIN
from .icon_cache import ASSET_BASE
from .channels import (channel_options, resolve_channel, transport_command,
                       display_channel_name, match_channel, channel_identity, clean_channel_name)
from homeassistant.exceptions import HomeAssistantError

async def async_setup_entry(hass,entry,async_add_entities):
    async_add_entities([MagentaOnePlayer(entry,hass.data[DOMAIN][entry.entry_id])])

class MagentaOnePlayer(CoordinatorEntity,MediaPlayerEntity):
    # Keep these live attributes available for dashboards/templates; avoid
    # recording repeated diagnostic/catalogue payloads in the HA database.
    _unrecorded_attributes=frozenset({
        "installierte_apps","app_pakete","epg_bild_url","app_logo_url",
        "epg_bild_fehler","bild_attribution",
        "beschreibung","app_beschreibung","app_position","app_fortschritt_prozent",
    })
    _attr_name="Magenta TV"
    _attr_icon="mdi:television"
    _attr_media_image_remotely_accessible=False
    _attr_device_class=MediaPlayerDeviceClass.TV
    _attr_supported_features=(MediaPlayerEntityFeature.TURN_ON|MediaPlayerEntityFeature.TURN_OFF|
        MediaPlayerEntityFeature.VOLUME_SET|MediaPlayerEntityFeature.VOLUME_MUTE|
        MediaPlayerEntityFeature.VOLUME_STEP|MediaPlayerEntityFeature.BROWSE_MEDIA|
        MediaPlayerEntityFeature.SELECT_SOURCE|MediaPlayerEntityFeature.PLAY_MEDIA|
        MediaPlayerEntityFeature.PLAY|MediaPlayerEntityFeature.PAUSE|
        MediaPlayerEntityFeature.NEXT_TRACK|MediaPlayerEntityFeature.PREVIOUS_TRACK)
    def __init__(self,entry,data):
        super().__init__(data["live"])
        self._attr_unique_id=entry.entry_id+"_player"
        self._attr_name=instance_name(entry)
        self.epg=data["epg"];self.control=data["control"];self.favorites=data["favorites"]; self.tune=data["tune"];self.zap=data["zap"];self.station_logo=data["station_logo"]
        self.pending_station=data["pending_station"]
        self._memo={};self._previews={};self._replaced={};self._icon=None
        self.direct=bool(data.get("direct")); self.device_command=data["device_command"]; self.app_command=data["app_command"]
        self.key_command=data["key_command"]
        self.catalog=data.get("catalog")
        self.icons=data.get("icons")
        self.image_cache=data.get("image_cache")
        self._live_progress_anchor=None
        self.guide=data.get("guide")
        self._attr_device_info={"identifiers":{(DOMAIN,entry.entry_id)},"name":instance_name(entry),"manufacturer":"Telekom","model":"MagentaTV One"}
    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(self.epg.async_add_listener(self.async_write_ha_state))
        self.async_on_remove(self.favorites.async_add_listener(self.async_write_ha_state))
        if self.catalog is not None:
            self.async_on_remove(self.catalog.async_add_listener(self.async_write_ha_state))
    @property
    def live(self):return self.coordinator.data or {}
    @property
    def current(self):
        data=(self.epg.data or {}).get("current",{})
        return data if self.live.get("sender") and data.get("sender")==self.live.get("sender") else {}
    @property
    def now_programme(self):
        p=self.current.get("aktuell")
        if not p or not programme_title_matches(p.get("title"),self.live.get("titel"),self.live.get("sender")):
            return {}
        try:
            end=datetime.fromisoformat(p["end"].replace("Z","+00:00"))
            start=datetime.fromisoformat(p["start"].replace("Z","+00:00"))
            return p if start<=datetime.now(timezone.utc)<end else {}
        except (KeyError,ValueError):return {}
    @property
    def available(self):
        return super().available and reachable({"direct":self.direct},self.live)
    @property
    def state(self):
        return {"playing":MediaPlayerState.PLAYING,"paused":MediaPlayerState.PAUSED,"buffering":MediaPlayerState.BUFFERING,"off":MediaPlayerState.OFF,"idle":MediaPlayerState.IDLE}.get(self.live.get("playback"))
    @property
    def media_title(self):return self.media_channel or self.live.get("titel") or self.live.get("app_episode_title") or self.live.get("app_title") or self.live.get("app_series_title") or self.app_name
    @property
    def media_series_title(self):return self.live.get("titel") or self.live.get("app_series_title")
    @property
    def media_season(self):return self.live.get("app_season") if not self.media_channel else None
    @property
    def media_episode(self):return self.live.get("app_episode") if not self.media_channel else None
    @property
    def media_artist(self):return self.live.get("app_artist")
    @property
    def media_album_name(self):return self.live.get("app_album")
    @property
    def media_content_type(self):
        if self.media_channel or self.live.get("app_content_type")=="tvshow":return MediaType.TVSHOW
        if self.live.get("app_content_type")=="movie":return MediaType.MOVIE
        return MediaType.VIDEO if self.live.get("app_title") else None
    @property
    def media_channel(self):
        raw=self.live.get("sender")
        if not raw:return None
        row=self.options.get(self.source)
        return display_channel_name(row) if row else clean_channel_name(raw)
    @property
    def app_id(self):return self.live.get("app_id")
    @property
    def app_name(self):
        for label,row in self.app_options.items():
            if self.app_id and row.get("package")==self.app_id:return label
        return catalog_name(self.app_id,self.catalog_data.get(self.app_id))
    @property
    def catalog_data(self):
        return (self.catalog.data or {}) if self.catalog is not None else {}
    @property
    def app_options(self):
        return self._memoized("apps",(self.live.get("apps"),self.catalog.data if self.catalog is not None else None),
            lambda:catalog_options(self.live.get("apps") or parse_apps(""),self.catalog_data))
    def _memoized(self,name,sources,build):
        # These lists are read dozens of times per update but rarely change.
        known=self._memo.get(name)
        if not known or any(a is not b for a,b in zip(known[0],sources,strict=True)):
            known=self._memo[name]=(sources,build())
        return known[1]
    @property
    def current_app_logo(self):
        return fallback_logo(self.app_id,self.catalog_data.get(self.app_id))
    @property
    def source(self):
        options=self.options
        known=self._memo.get("source")
        if not known or known[0] is not options or known[1]!=self.live.get("sender"):
            known=self._memo["source"]=(options,self.live.get("sender"),match_channel(options,self.live.get("sender")))
        return known[2]
    @property
    def options(self):
        return self._memoized("channels",(self.favorites.data,),
            lambda:channel_options((self.favorites.data or {}).get("channels",[])))
    @property
    def source_list(self):
        return list(self.options)
    @property
    def channel_number(self):
        return self.options.get(self.source,{}).get("number")
    @property
    def can_control_live(self):
        return bool(self.media_channel) and self.live.get("playback") in ("playing","paused","buffering") and (self.favorites.data or {}).get("status")!="Import läuft"
    @property
    def can_choose(self):
        return self.available and self.live.get("playback") not in ("off","unknown",None) and (self.favorites.data or {}).get("status")!="Import läuft"
    @property
    def supported_features(self):
        features=self._attr_supported_features
        if not self.can_control_live and not (self.live.get("app_title") and self.live.get("playback") in ("playing","paused","buffering")):
            features &= ~(MediaPlayerEntityFeature.PLAY|MediaPlayerEntityFeature.PAUSE|
                MediaPlayerEntityFeature.NEXT_TRACK|MediaPlayerEntityFeature.PREVIOUS_TRACK)
        if not self.can_choose:
            # Keep SELECT_SOURCE visible while the receiver is off; actual tuning remains guarded.
            features &= ~MediaPlayerEntityFeature.PLAY_MEDIA
        if not self.options:
            features &= ~MediaPlayerEntityFeature.SELECT_SOURCE
        if self.direct and self.live.get("volume_max") is None:
            features &= ~MediaPlayerEntityFeature.VOLUME_SET
        if self.direct and self.live.get("is_volume_muted") is None:
            features &= ~MediaPlayerEntityFeature.VOLUME_MUTE
        return features
    def station_logo_number(self,sender,number=None):
        if not sender or not HAS_LOGOS:return None
        matches=[i for i,n in enumerate(WEB_FAVORITES,1) if channel_identity(n)==channel_identity(sender)]
        if not matches:return None
        # Duplicate names are kept as separate channel choices, but use the
        # first matching generic station artwork if the active number is unknown.
        return number if number in matches else matches[0]
    @property
    def logo_number(self):
        return self.station_logo_number(self.media_channel,self.channel_number)
    def station_thumbnail(self,row):
        if number:=self.station_logo_number(display_channel_name(row),row.get("number")):
            return ASSET_BASE+f"/stations/{number}.png"
        return self.station_logo(row.get("name"))
    @property
    def app_artwork(self):
        data=(self.epg.data or {}).get("app_image") or {}
        return data if not self.media_channel and data.get("title") and data.get("title")==self.live.get("app_title") and data.get("app_id")==self.app_id else {}
    @property
    def tv_image(self):
        # TV Movie may have an image even when Magenta's programme feed
        # is missing. Never expose it for another channel, title or time.
        image=self.current.get("tv_image") or {}
        if image.get("sender")!=self.live.get("sender") or image.get("title")!=self.live.get("titel"):return {}
        try:
            end=datetime.fromisoformat(image["end"].replace("Z","+00:00"))
            return image if datetime.now(timezone.utc)<end else {}
        except (KeyError,ValueError,TypeError):return {}
    @property
    def media_image_url(self):
        if pending:=self.pending_station():
            name,number=pending
            if number:=self.station_logo_number(name,number):return ASSET_BASE+f"/stations/{number}.png"
            if logo:=self.station_logo(name):return logo
        if image:=self.now_programme.get("image") or self.tv_image.get("image") or self.app_artwork.get("image"):return image
        if number:=self.logo_number:return ASSET_BASE+f"/stations/{number}.png"
        if not self.media_channel:return self.current_app_logo
        # The favourites sometimes spell a station differently than the receiver.
        return self.station_logo(self.live.get("sender")) or self.station_logo(self.media_channel)
    async def async_get_media_image(self):
        """Never answer an announced image with an error: browsers show a "?"."""
        data,mime=await self._find_media_image()
        if data:return data,mime
        # Browsers keep a picture for an hour per address. A replacement must
        # not block the real one, so the address changes for the next attempt.
        url,stamp=self.media_image_url,time.monotonic()
        count,last=self._replaced.get(url,(0,None))
        if last is None or stamp-last>180:
            self._replaced[url]=(count+1,stamp)
            while len(self._replaced)>100:self._replaced.pop(next(iter(self._replaced)))
            self.async_write_ha_state()
        return await self._placeholder()
    @property
    def media_image_hash(self):
        value=super().media_image_hash
        count=self._replaced.get(self.media_image_url,(0,None))[0] if value else 0
        return f"{value}-{count}" if count else value
    async def _placeholder(self):
        if self._icon is None:
            try:self._icon=await self.hass.async_add_executor_job((Path(__file__).parent/"images"/"tv.png").read_bytes)
            except OSError:return None,None
        return self._icon,"image/png"
    async def _cached_image(self,url):
        if not url or not self.image_cache:return None,None
        return await self.hass.async_add_executor_job(self.image_cache.get,url)
    async def _station_image(self,sender,number=None):
        """Own logo file first, then the logo from the channel directory."""
        if number is not None:
            try:return await self.hass.async_add_executor_job((LOGO_DIR/f"{number}.png").read_bytes),"image/png"
            except OSError:pass
        return await self._cached_image(self.station_logo(sender))
    def _browse_thumbnail(self,label,url,row):
        """Programme previews come through Home Assistant, with the logo as fallback."""
        if not url or not self.image_cache:return self.station_thumbnail(row)
        key=hashlib.sha256(url.encode()).hexdigest()[:24]
        self._previews[key]=url
        while len(self._previews)>200:self._previews.pop(next(iter(self._previews)))
        return self.get_browse_image_url("channel",label,key)
    async def async_get_browse_image(self,media_content_type,media_content_id,media_image_id=None):
        # Only addresses offered by the guide itself, never one from the request.
        data,mime=await self._cached_image(self._previews.get(media_image_id))
        if data:return data,mime
        row=self.options.get(media_content_id)
        if row:
            name=display_channel_name(row)
            data,mime=await self._station_image(row.get("name"),self.station_logo_number(name,row.get("number")))
        return (data,mime) if data else await self._placeholder()
    async def _find_media_image(self):
        if pending:=self.pending_station():
            data,mime=await self._station_image(pending[0],self.station_logo_number(*pending))
            if data:return data,mime
        # HA's external image downloader cannot fetch a relative path:
        # read local app artwork directly, without an HTTP loopback request.
        logo=self.current_app_logo if not self.media_channel else None
        cached=(self.catalog_data.get(self.app_id) or {}).get("cached_icon")
        if self.icons and cached and logo==ASSET_BASE+"/apps/"+cached and not self.app_artwork.get("image"):
            data,mime=await self.hass.async_add_executor_job(self.icons.read,cached)
            if data:return data,mime
        # Serve already validated programme/series images from the shared
        # RAM cache; no second download and no SD-card artwork writes.
        programme_image=self.now_programme.get("image") or self.tv_image.get("image") or self.app_artwork.get("image")
        if programme_image and self.image_cache:
            data,mime=await self.hass.async_add_executor_job(self.image_cache.get,programme_image)
            if data:return data,mime
        # App icons retain their existing path. A rejected programme URL
        # must not be retried via the unrestricted generic downloader.
        if (programme_image and not self.image_cache) or (not programme_image and not self.media_channel and self.current_app_logo):
            try:
                data,content_type=await super().async_get_media_image()
                if data:return data,content_type
            except Exception:
                pass
        number=self.logo_number
        if self.media_channel:
            sender=self.live.get("sender")
            return await self._station_image(sender if self.station_logo(sender) else self.media_channel,number)
        if number is None:
            # If a series poster failed, still try the fixed official app icon.
            logo=self.current_app_logo if not self.media_channel else None
            if self.icons and cached and logo==ASSET_BASE+"/apps/"+cached:
                data,mime=await self.hass.async_add_executor_job(self.icons.read,cached)
                if data:return data,mime
                from .app_logos import app_logo
                logo=(self.catalog_data.get(self.app_id) or {}).get("logo") or app_logo(self.app_id)
            if logo and (self.app_artwork.get("image") or cached):
                try:
                    from homeassistant.helpers.aiohttp_client import async_get_clientsession
                    async with async_get_clientsession(self.hass).get(logo,allow_redirects=False,timeout=5) as response:
                        if response.status==200 and response.content_type.startswith("image/"):
                            data=await response.content.read(1024*1024+1)
                            if 0<len(data)<=1024*1024:return data,response.content_type
                except Exception:pass
            return None,None
        return None,None
    @property
    def media_duration(self):
        p=self.now_programme
        if p:return int((datetime.fromisoformat(p["end"])-datetime.fromisoformat(p["start"])).total_seconds())
        duration=self.live.get("app_duration")
        return int(duration) if not self.media_channel and duration is not None else None
    def _live_progress(self,p):
        # Freeze the reported position/timestamp until the programme or
        # playback state changes. HA interpolates while playing; the Recorder
        # no longer stores a new synthetic position every poll.
        key=(self.media_channel,p["start"],p["end"],self.live.get("playback"))
        anchor=self._live_progress_anchor
        if not anchor or anchor[0]!=key:
            now=datetime.now(timezone.utc)
            start=datetime.fromisoformat(p["start"].replace("Z","+00:00"))
            position=max(0,min(self.media_duration,int((now-start).total_seconds())))
            anchor=self._live_progress_anchor=(key,position,now)
        return anchor[1:]
    @property
    def media_position(self):
        p=self.now_programme
        if p and self.media_duration:return self._live_progress(p)[0]
        self._live_progress_anchor=None
        position=self.live.get("app_position")
        return int(position) if not self.media_channel and position is not None else None
    @property
    def media_position_updated_at(self):
        p=self.now_programme
        if p and self.media_duration:return self._live_progress(p)[1]
        self._live_progress_anchor=None
        return self.live.get("app_position_updated_at") if not self.media_channel else None
    @property
    def app_progress(self):
        if self.media_channel:return None
        duration=self.live.get("app_duration");position=self.live.get("app_position")
        if duration is None or duration<=0 or position is None:return None
        return round(max(0,min(100,position/duration*100)),1)
    @property
    def volume_level(self):
        if self.direct:return self.live.get("volume_level")
        state=self.hass.states.get(self.control)
        return state.attributes.get("volume_level") if state else None
    @property
    def is_volume_muted(self):
        if self.direct:return self.live.get("is_volume_muted")
        state=self.hass.states.get(self.control)
        return state.attributes.get("is_volume_muted") if state else None
    @property
    def extra_state_attributes(self):
        p=self.now_programme; epg=self.current; picture=p if p.get("image") else self.tv_image or p
        return {"sender":self.media_channel,"sender_roh":self.live.get("sender"),"sendung":self.live.get("titel"),"magenta_channelno":self.channel_number,
                "magenta_media_type":"live" if self.media_channel else "app" if self.app_id else None,
                "magenta_transport_status":self.live.get("playback"),
                "app_id":self.app_id,"app_name":self.app_name,
                "installierte_apps":list(self.app_options),"apps_fehler":self.live.get("apps_fehler"),
                "app_pakete":{label:row["package"] for label,row in self.app_options.items()},
                "favoriten_anzahl":len(self.options),"favoriten_quelle":(self.favorites.data or {}).get("quelle"),"favoriten_status":(self.favorites.data or {}).get("status"),
                "favoriten_vollstaendig":(self.favorites.data or {}).get("vollstaendig",False),
                "favoriten_fehler":(self.favorites.data or {}).get("fehler"),
                "epg_bild_url":picture.get("image"),
                "epg_bild_status":("Serienbild als Ersatz" if picture.get("image_kind")=="series" and picture.get("image") else "Episodenbild verfügbar" if picture.get("image_kind")=="episode" and picture.get("image") else "Programmbild verfügbar" if picture.get("image") else
                    picture.get("image_status") or ("Kein Bild in Programmdaten" if p else "Keine passende aktuelle Sendung")),
                "epg_bild_quelle":picture.get("image_source"),
                "epg_bild_fehler":picture.get("image_error"),
                "media_bild_typ":("Serienbild (Ersatzbild)" if (p.get("image_kind")=="series" and p.get("image")) or self.app_artwork.get("image") else "Episodenbild" if picture.get("image_kind")=="episode" and picture.get("image") else "Sendungsbild" if picture.get("image") else "Senderlogo (Ersatzbild)" if self.logo_number else "App-Logo" if not self.media_channel and self.current_app_logo else "Kein Bild"),
                "bild_attribution":picture.get("image_attribution") or self.app_artwork.get("attribution"),
                "app_medientitel":self.live.get("app_title"),"app_künstler":self.live.get("app_artist"),
                "app_filmtitel":self.live.get("app_title") if self.live.get("app_content_type")=="movie" else None,
                "app_serientitel":self.live.get("app_series_title"),
                "app_staffel":self.media_season,"app_folge":self.media_episode,
                "app_folgentitel":self.live.get("app_episode_title"),
                "app_untertitel":self.live.get("app_subtitle"),"app_beschreibung":self.live.get("app_description"),
                "app_dauer":self.live.get("app_duration"),"app_position":self.live.get("app_position"),
                "app_fortschritt_prozent":self.app_progress,"app_wiedergabegeschwindigkeit":self.live.get("app_playback_speed"),
                "app_logo_url":self.current_app_logo,
                "epg_status":epg.get("status","wartet"),
                "epg_start":p.get("start"),"epg_ende":p.get("end"),"beschreibung":p.get("description"),
                "naechste_sendung":(epg.get("danach") or {}).get("title"),"epg_aktuell":(epg.get("aktuell") or {}).get("title"),
                "epg_fehler":epg.get("fehler"),"adb_fehler":self.live.get("fehler")}
    async def async_browse_media(self, media_content_type=None, media_content_id=None):
        # Top level remains exclusively Live TV + apps. Live TV can be
        # expanded into a guide; no extra root menu or source-list changes.
        if media_content_id==MAGENTA_PACKAGE:
            children=[]
            for label,row in self.options.items():
                children.append(BrowseMedia(title=label,media_class="channel",media_content_type="channel",
                    media_content_id=label,can_play=self.can_choose,can_expand=True,thumbnail=self.station_thumbnail(row)))
            return BrowseMedia(title="Live TV – Programm",media_class="directory",media_content_type="app",
                media_content_id=MAGENTA_PACKAGE,can_play=self.can_choose,can_expand=True,
                children=children,children_media_class="channel")
        if media_content_type=="channel" and media_content_id in self.options:
            row=self.options[media_content_id]
            sender=display_channel_name(row)
            programmes=await self.guide(sender) if self.guide else []
            now=datetime.now(timezone.utc);children=[]
            for p in programmes:
                try:
                    start=datetime.fromisoformat(p["start"].replace("Z","+00:00"))
                    end=datetime.fromisoformat(p["end"].replace("Z","+00:00"))
                except (ValueError,KeyError,TypeError):continue
                current=start<=now<end
                label=f"{start.astimezone(BERLIN):%H:%M} – {p['title']}"
                if current:label="Jetzt: "+label
                children.append(BrowseMedia(title=label,media_class="video",media_content_type="channel",
                    media_content_id=media_content_id,can_play=self.can_choose and current,can_expand=False,
                    thumbnail=self._browse_thumbnail(media_content_id,p.get("image"),row)))
            if not children:
                children=[BrowseMedia(title="Keine eindeutigen Programmdaten verfügbar",media_class="video",
                    media_content_type="channel",media_content_id=media_content_id,can_play=False,can_expand=False,
                    thumbnail=self.station_thumbnail(row))]
            return BrowseMedia(title=media_content_id,media_class="channel",media_content_type="channel",
                media_content_id=media_content_id,can_play=self.can_choose,can_expand=True,
                thumbnail=self.station_thumbnail(row),children=children,children_media_class="video")
        children=[BrowseMedia(title=label,media_class="app",media_content_type="app",
            media_content_id=row["package"],can_play=self.can_choose,can_expand=row["package"]==MAGENTA_PACKAGE,thumbnail=row.get("logo"))
            for label,row in self.app_options.items()]
        return BrowseMedia(title="MagentaTV – Live TV & Apps",media_class="directory",
          media_content_type="directory",media_content_id="magenta_apps",can_play=False,can_expand=True,
          children=children,children_media_class="app")
    async def async_select_source(self,source):
        row=resolve_channel(self.options,source)
        if row is None:
            raise HomeAssistantError("Sender nicht eindeutig in der persönlichen Favoritenliste")
        await self.tune(row,next(label for label,item in self.options.items() if item==row))
    async def async_play_media(self,media_type,media_id,**kwargs):
        kind=str(media_type).lower()
        if kind=="app":
            await self.app_command(media_id)
        elif kind=="channel":
            # Keep existing automation actions working; no second channel menu.
            await self.async_select_source(media_id)
        else:
            raise HomeAssistantError("Magenta TV unterstützt hier nur TV-Sender und Apps")
    async def _transport(self,action):
        await self.key_command(transport_command(action))
    async def async_media_play(self):await self._transport("play")
    async def async_media_pause(self):await self._transport("pause")
    async def async_media_next_track(self):
        # Live TV: next channel. Streaming apps: fast forward as before.
        if self.can_control_live:await self.zap("channel_up")
        else:await self._transport("fastforward")
    async def async_media_previous_track(self):
        if self.can_control_live:await self.zap("channel_down")
        else:await self._transport("rewind")
    async def _command(self,name,**kwargs):
        await self.device_command(name,**kwargs)
    async def async_turn_on(self):await self._command("turn_on")
    async def async_turn_off(self):await self._command("turn_off")
    async def async_set_volume_level(self,volume):await self._command("volume_set",volume_level=volume)
    async def async_volume_up(self):await self._command("volume_up")
    async def async_volume_down(self):await self._command("volume_down")
    async def async_mute_volume(self,mute):await self._command("volume_mute",is_volume_muted=mute)
