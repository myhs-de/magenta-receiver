"""Discover and launch Android TV activities without another HA integration."""
import re
import shlex
import math
from datetime import datetime,timedelta,timezone

MAGENTA_PACKAGE="de.telekom.magentatv.androidtv"
APP_QUERY=("cmd package query-activities --brief --components --user 0 "
           "-a android.intent.action.MAIN -c android.intent.category.LEANBACK_LAUNCHER; "
           "echo __MAGENTA_PACKAGES__; pm list packages")
FOREGROUND_QUERY=("dumpsys activity activities | grep -m 4 -E 'topResumedActivity|mResumedActivity|ResumedActivity' || "
                  "dumpsys window windows | grep -m 4 -E 'mCurrentFocus|mFocusedApp'")
PACKAGE_RE=r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+"
COMPONENT_RE=PACKAGE_RE+r"/[A-Za-z0-9_.$]+"
KNOWN={
 MAGENTA_PACKAGE:"Live TV",
 "com.google.android.youtube.tv":"YouTube",
 "com.google.android.youtube.tvkids":"YouTube Kids",
 "com.google.android.youtube.tvmusic":"YouTube Music",
 "com.google.android.apps.youtube.music":"YouTube Music",
 "com.google.android.apps.youtube.kids":"YouTube Kids",
 "com.netflix.ninja":"Netflix",
 "com.dazn":"DAZN",
 "com.mekmedia.dmax.prod":"DMAX",
 "it.rainet":"RaiPlay",
 "it.rainet.androidtv":"RaiPlay",
 "ch.srf.mobile.srfplayer":"Play SRF",
 "com.wbd.stream":"HBO Max",
 "com.wbd.hbomax":"HBO Max",
 "de.exaring.waipu":"waipu.tv",
 "com.discovery.dplay":"discovery+",
 "com.telekom.androidtv.sport":"MagentaSport",
 "de.telekom.basketball":"MagentaSport",
 "tv.wuaki":"Rakuten TV",
 "tv.pluto.android":"Pluto TV",
 "com.mautilus.servus":"ServusTV On",
 "com.cbs.ott":"Paramount+",
 "com.cbs.ca":"Paramount+",
 "com.nousguide.android.orftvthek":"ORF ON",
 "com.tcl.browser":"BrowseHere",
 "de.swr.avp.ard.tv":"ARD Mediathek",
 "de.telekom.magentatv.eroticlounge":"Erotic Lounge",
 "tv.arte.plus7":"ARTE",
 "de.sky.online":"WOW",
 "de.swr.avp.ard":"ARD Mediathek",
 "tv.twitch.android.app":"Twitch",
 "com.amazon.amazonvideo.livingroom":"Prime Video",
 "com.disney.disneyplus":"Disney+",
 "com.apple.atve.androidtv.appletv":"Apple TV",
 "com.apple.atve.sony.appletv":"Apple TV",
 "com.zattoo.player":"Zattoo",
 "de.joyn.android":"Joyn",
 "de.prosiebensat1digital.seventv":"Joyn",
 "de.rtli.tvnow":"RTL+",
 "de.rtli.tvnow.tv":"RTL+",
 "de.ard.mediathek":"ARD Mediathek",
 "com.zdf.android.mediathek":"ZDF Mediathek",
 "com.zdf.android.mediathek.tv":"ZDF Mediathek",
 "com.plexapp.android":"Plex",
 "org.xbmc.kodi":"Kodi",
 "org.videolan.vlc":"VLC",
 "com.spotify.tv.android":"Spotify",
 "com.android.vending":"Google Play Store",
 "com.google.android.apps.mediashell":"Google Cast",
}
SYSTEM_PREFIXES=("com.android.","com.google.android.tvlauncher","com.google.android.apps.tv.launcher",
                 "com.google.android.gms","com.google.android.googlequicksearchbox","com.google.android.tvrecommendations",
                 "com.google.android.tungsten","com.google.android.tv.settings")

def app_name(package):
    if not package:return None
    if package in KNOWN:return KNOWN[package]
    if package.startswith(SYSTEM_PREFIXES):return "Startseite" if "launcher" in package else package
    # Unknown Android apps are never guessed as a different named service.
    # Show their package identifier so they remain uniquely identifiable.
    return package

def foreground(text):
    if not isinstance(text,str):return None
    for key in ("topResumedActivity","mResumedActivity","ResumedActivity","mCurrentFocus","mFocusedApp"):
        for line in text.splitlines():
            if key not in line:continue
            match=re.search(r"("+PACKAGE_RE+r")/[A-Za-z0-9_.$]+",line)
            if match:return match.group(1)
    return None

def parse_apps(reply):
    if not isinstance(reply,str):return {}
    activities,_,packages=reply.partition("__MAGENTA_PACKAGES__")
    found={}
    for line in activities.splitlines():
        m=re.fullmatch(COMPONENT_RE,line.strip())
        if not m:continue
        comp=m.group(); pkg=comp.split("/",1)[0]
        if pkg not in KNOWN and pkg.startswith(SYSTEM_PREFIXES):continue
        found.setdefault(pkg,comp)
    # If an Android build does not expose query-activities, installed known
    # TV packages still provide an intent target; no invented installed apps.
    for line in packages.splitlines():
        m=re.fullmatch(r"package:("+PACKAGE_RE+r")",line.strip())
        if m and m.group(1) in KNOWN:found.setdefault(m.group(1),None)
    # The local integration probes this specific app, so it is always the
    # Live TV entry even on systems without launcher query support.
    found.setdefault(MAGENTA_PACKAGE,None)
    names={}
    for pkg,component in found.items():
        label=app_name(pkg)
        if label in names:label=f"{label} ({pkg})"
        names[label]={"package":pkg,"component":component}
    return dict(sorted(names.items(),key=lambda x:(x[1]["package"]!=MAGENTA_PACKAGE,x[0].casefold())))

def launch_command(row):
    pkg=row.get("package")
    component=row.get("component")
    if not isinstance(pkg,str) or not re.fullmatch(PACKAGE_RE,pkg):raise ValueError("Ungültige App")
    if component and re.fullmatch(COMPONENT_RE,component) and component.split("/",1)[0]==pkg:
        return "am start -n "+shlex.quote(component)
    return "am start -a android.intent.action.MAIN -c android.intent.category.LEANBACK_LAUNCHER -p "+shlex.quote(pkg)

# Android's PlaybackState positions are milliseconds, relative to the
# content, with an elapsedRealtime timestamp for the last reported position.
# Absolute epoch/live broadcast timestamps are not valid VOD progress.
_MAX_MEDIA_MS=7*24*60*60*1000
_EPISODE_MARKERS=(
    re.compile(r"(?i)(?<!\w)S(\d{1,3})\s*E(\d{1,4})(?!\w)"),
    re.compile(r"(?i)(?<!\w)(?:staffel|season)\s+(\d{1,3})\s*[,.:;–—-]?\s*(?:folge|episode)\s+(\d{1,4})(?!\w)"),
)
_FIELDS={
    "title":"app_title","display_title":"app_title","artist":"app_artist","album":"app_album",
    "display_subtitle":"app_subtitle","display_description":"app_description",
    "series_title":"app_series_title","show_title":"app_series_title","series":"app_series_title",
    "season_number":"app_season","season":"app_season",
    "episode_number":"app_episode","episode":"app_episode","episode_title":"app_episode_title",
    "duration":"app_duration","media_type":"app_content_type","content_type":"app_content_type",
}

def _metadata_fields(chunk):
    # Standard dumpsys often exposes ONLY a description. Some app/Android
    # builds print explicit metadata fields. Never search another session
    # or interpret an arbitrary media description as a structured Bundle.
    start=re.search(r"(?m)^\s*metadata\s*[:=]",chunk)
    if not start:return {}
    metadata=chunk[start.start():]
    result={}
    rows=metadata.splitlines()
    for line in rows:
        if re.match(r"^\s*metadata\s*[:=]",line):
            if "description=" in line:continue
            bundle=re.search(r"Bundle\[\{(.*)\}\]",line)
            if not bundle:continue
            fields=re.split(r",\s*(?=(?:android\.media\.metadata\.)?[A-Za-z_]+\s*[:=])",bundle.group(1))
        else:fields=[line]
        for field in fields:
            match=re.fullmatch(r"\s*(?:android\.media\.metadata\.)?([A-Za-z_]+)\s*[:=]\s*(.{1,500})\s*",field,re.I)
            if not match:continue
            key=_FIELDS.get(re.sub(r"(?<=[a-z0-9])(?=[A-Z])","_",match[1]).casefold())
            value=match[2].strip().strip('"')
            if not key or value.casefold() in ("","null","none","unknown"):continue
            if key=="app_duration":
                if value.isdigit() and len(value)<=10 and 0<int(value)<=_MAX_MEDIA_MS:
                    result[key]=int(value)/1000
            elif key in ("app_season","app_episode"):
                if re.fullmatch(r"\d{1,4}",value):result[key]=str(int(value))
            elif key=="app_content_type":
                if value.casefold() in ("movie","film"):result[key]="movie"
                elif value.casefold() in ("series","episode","tvshow","tv_show"):result[key]="tvshow"
            else:
                result[key]=value[:500]
    return result

def _stream_episode(result):
    # Parse explicit markers only; do not infer season/episode from arbitrary
    # numerals (e.g. "James Bond 007", "Episode VII").
    for key in ("app_title","app_subtitle"):
        text=result.get(key)
        if not isinstance(text,str):continue
        for pattern in _EPISODE_MARKERS:
            match=pattern.search(text)
            if not match:continue
            season,episode=str(int(match[1])),str(int(match[2]))
            # Do not overwrite conflicting explicit structured values.
            if result.get("app_season",season)!=season or result.get("app_episode",episode)!=episode:continue
            result.setdefault("app_season",season);result.setdefault("app_episode",episode)
            prefix=text[:match.start()].strip(" :-–—,([")
            suffix=text[match.end():].strip(" :-–—,)]")
            if prefix:result.setdefault("app_series_title",prefix[:500])
            elif key=="app_subtitle" and result.get("app_title"):
                result.setdefault("app_series_title",result["app_title"])
            if suffix and result.get("app_series_title"):
                result.setdefault("app_episode_title",suffix[:500])
            return

def _stream_progress(state_line,result,uptime_ms,observed_at):
    raw=re.search(r"(?:^|[,{]\s*)position=(-?\d+)\b",state_line)
    if not raw or len(raw[1])>12:return
    pos=int(raw[1])
    if not 0<=pos<=_MAX_MEDIA_MS:return
    duration=result.get("app_duration")
    if duration is not None:
        # Treat a large mismatch as a different timeline, rather than a
        # movie that has supposedly just finished.
        if pos>duration*1000+30000:return
        pos=min(pos,int(duration*1000))
    raw_speed=re.search(r"\bspeed=(-?\d+(?:\.\d+)?)\b",state_line)
    speed=float(raw_speed[1]) if raw_speed else None
    if speed is not None and (not math.isfinite(speed) or abs(speed)>16):speed=None
    updated=re.search(r"\bupdated=(\d+)\b",state_line)
    stamp=None
    elapsed=None
    if updated and len(updated[1])<=15 and uptime_ms is not None:
        anchor=int(updated[1])
        if 0<anchor<=uptime_ms and uptime_ms-anchor<=_MAX_MEDIA_MS:
            elapsed=(uptime_ms-anchor)/1000
    if result["playback"]=="playing" and speed==1 and elapsed is not None:
        # Anchor at Android's last update, not at every HA poll. HA then
        # advances the progress locally without a new synthetic timestamp.
        stamp=observed_at-timedelta(seconds=elapsed)
        if duration is not None and pos/1000+elapsed>duration:
            pos=int(duration*1000);stamp=observed_at
    elif result["playback"]=="playing" and speed is not None and elapsed is not None:
        pos=min(_MAX_MEDIA_MS,max(0,int(pos+speed*elapsed*1000)))
        if duration is not None:pos=min(pos,int(duration*1000))
        # Nonstandard playback speeds cannot be represented by HA's normal
        # 1x extrapolator; keep a snapshot rather than pretending it is 1x.
    elif result["playback"] in ("paused","buffering") and elapsed is not None:
        stamp=observed_at-timedelta(seconds=elapsed)
    result["app_position"]=pos/1000
    if stamp is not None:result["app_position_updated_at"]=stamp
    if speed is not None:result["app_playback_speed"]=speed

# Android may expose an active foreground session even when no media-button
# receiver is registered. Never collect metadata across session boundaries.
_SESSION_HEADER=re.compile(
    r"(?m)^[ \t]*(?P<label>[^\n]+?)[ \t]+(?P<pkg>"+PACKAGE_RE+
    r")/(?P<component>[^\n]+?)[ \t]+\(userId=(?P<uid>\d+)\)[ \t]*$")
_BUTTON_SESSION=re.compile(
    r"(?m)^[ \t]*Media button session is[ \t]+("+PACKAGE_RE+
    r")/(.+?)[ \t]+\(userId=(\d+)\)[ \t]*$")
_PLAYING_STATES={"2","3","6"}

def _foreground_session(text,package):
    headers=[m for m in _SESSION_HEADER.finditer(text)
             if not m["label"].strip().startswith("Media button session is")]
    records=[]
    for i,header in enumerate(headers):
        end=headers[i+1].start() if i+1<len(headers) else len(text)
        chunk=text[header.end():end].split("queueTitle=",1)[0]
        chunk=re.split(r"(?m)^[ \t]*(?:Audio playback|Media session config|Global priority session)[^\n]*$",chunk,maxsplit=1)[0]
        declared=re.search(r"(?m)^[ \t]*package=("+PACKAGE_RE+r")[ \t]*$",chunk)
        if declared and declared[1]!=header["pkg"]:continue
        state=re.search(r"PlaybackState \{state=(\d+)[^\n]*",chunk)
        if not state:continue
        active=bool(re.search(r"(?m)^[ \t]*active=true[ \t]*$",chunk))
        records.append(((header["pkg"],header["component"],header["uid"]),chunk,state,active))
    pointer=_BUTTON_SESSION.search(text)
    if pointer:
        identity=pointer.groups()
        pointed=[r for r in records if r[0]==identity]
        if len(pointed)>1:return None
        if pointed:
            record=pointed[0]
            if identity[0]==package:
                if record[3]:return record[1:3]
                return None
            if record[3] and record[2][1] in _PLAYING_STATES:return None
        elif identity[0]!=package:return None
    candidates=[r for r in records if r[0][0]==package and r[3] and r[2][1] in _PLAYING_STATES]
    if len(candidates)==1:return candidates[0][1:3]
    return None

def app_media(text,package,uptime_ms=None,observed_at=None):
    """Use only a uniquely identified active session of the foreground app."""
    if not package or package==MAGENTA_PACKAGE or not isinstance(text,str):return {}
    session=_foreground_session(text,package)
    if not session:return {}
    chunk,state=session
    playback={"2":"paused","3":"playing","6":"buffering"}.get(state.group(1),"idle")
    result={"playback":playback}
    metadata=re.search(r"(?m)^\s*metadata: .*?description=(.*)$",chunk)
    if metadata and playback!="idle":
        parts=metadata.group(1).strip().rsplit(", ",2)
        if len(parts)==3:
            for key,value in zip(("app_title","app_artist","app_album"),parts):
                if value not in ("","null"):result[key]=value[:500]
            if parts[1] not in ("","null"):result["app_subtitle"]=parts[1][:500]
            if parts[2] not in ("","null"):result["app_description"]=parts[2][:500]
        elif len(parts)==1 and parts[0] not in ("","null"):
            result["app_title"]=parts[0][:500]
    if playback!="idle":
        result.update(_metadata_fields(chunk))
        _stream_episode(result)
        if result.get("app_series_title") or result.get("app_season") is not None or result.get("app_episode") is not None:
            result["app_content_type"]="tvshow"
        _stream_progress(state[0],result,uptime_ms,observed_at or datetime.now(timezone.utc))
    return result
