"""Independent MagentaTV 2.0 EPG client and local ADB metadata parser."""
from datetime import datetime, timedelta, timezone, time
from zoneinfo import ZoneInfo
from urllib.request import urlopen, Request
from urllib.parse import urlencode, urlparse
from uuid import uuid4
from .const import reachable_image
import gzip
import json
import re
import unicodedata

BERLIN = ZoneInfo("Europe/Berlin")
UTC = timezone.utc
MANIFEST = "https://prod.dcm.telekom-dienste.de/v1/settings/web-mtv/manifest"
HOST = "feed.entertainment.tv.theplatform.eu"
BASE = "https://" + HOST + "/f/{MpxAccountPid}/{MpxAccountPid}-"
FALLBACK = {"accountPid": "mdeprod", "locationIdUri":
    "http://data.entertainment.tv.theplatform.eu/entertainment/data/Location/245991976396",
    "feeds": {"allChannelSchedulesFeed": BASE+"all-channel-schedules",
              "allChannelStationsFeed": BASE+"channel-stations-main"}}
# Names and IDs from the MagentaTV 2.0 channel directory (not remote button numbers).
SLOTS = {1:"389263912237",2:"389265960192",3:"389265448068",4:"389264424240",5:"389265448062"}
PACKAGE = "de.telekom.magentatv.androidtv"

def parse_adb(text):
    """Require the live-TV session to be the active media-button session."""
    result = {"sender": None, "titel": None, "playback": "idle"}
    if not isinstance(text,str) or "MEDIA SESSION SERVICE" not in text:
        return {**result,"playback":"unknown","fehler":"Keine gültige ADB-Antwort"}
    if not re.search(r"Media button session is "+re.escape(PACKAGE)+r"/PlayerLtvService\b",text):
        return result
    block = re.search(r"(?m)^\s*PlayerLtvService "+re.escape(PACKAGE)+r"/PlayerLtvService[^\n]*\n",text)
    if not block:
        return result
    # A session ends before the next ownerPid/session or the queue.
    chunk = text[block.end():].split("queueTitle=",1)[0]
    if not re.search(r"(?m)^\s*active=true\s*$",chunk):
        return result
    state = re.search(r"state=PlaybackState \{state=(\d+)",chunk)
    if not state or state.group(1) not in ("2","3","6"):
        return result
    match = re.search(r"(?m)^\s*metadata: .*?description=(.*)$",chunk)
    if match:
        parts = match.group(1).strip().rsplit(", ",2)
        if len(parts)==3 and parts[0] not in ("","null") and parts[1] not in ("","null"):
            result.update(titel=parts[0],sender=parts[1])
    result["playback"]={"2":"paused","3":"playing","6":"buffering"}[state.group(1)]
    return result

def norm(text):
    text = unicodedata.normalize("NFKD",str(text or "").lower())
    text = re.sub(r"\b(?:hd|uhd|sd)\b","",text)
    return "".join(c for c in text if c.isascii() and c.isalnum())

def programme_title_matches(left,right,sender=None):
    def variant(value):
        text=re.sub(r"(?i)^live(?:\s*:\s*|\s+)","",str(value or "").strip())
        prefix,sep,tail=text.partition(":")
        if sep and sender and norm(re.sub(r"^live\s+","",prefix,flags=re.I))==norm(sender):
            text=tail.strip()
        return norm(text)
    a,b=norm(left),norm(right)
    if not a or not b:return False
    return a==b or bool(variant(left) and variant(left)==variant(right))

def numeric_id(uri):
    match = re.search(r"(\d+)(?!.*\d)",str(uri or ""))
    return match.group(1) if match else ""

def iso(value):
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00","Z")

def image_info(*sources):
    """Recognize advertised image fields (maps, arrays, direct URLs).
    Never construct a guessed programme URL.
    """
    candidates=[]
    fields=set()
    def dim(v):
        try:return max(0,int(v or 0))
        except (ValueError,TypeError):return 0
    def walk(value,path=(),active=False,width=0,height=0):
        if isinstance(value,dict):
            width=dim(value.get("width") or value.get("imageWidth")) or width
            height=dim(value.get("height") or value.get("imageHeight")) or height
            for k,v in value.items():
                key=str(k).lower()
                # Exclude logos and playback assets from programme image selection.
                if any(x in key for x in ("logo","trailer","playback","stream","video")):continue
                img=any(x in key for x in ("thumbnail","image","artwork","poster","picture","still"))
                if img:fields.add(str(k)[:70])
                if active or img or isinstance(v,(dict,list)):walk(v,path+(key,),active or img,width,height)
        elif isinstance(value,list):
            for v in value:walk(v,path,active,width,height)
        elif active and isinstance(value,str):
            value=value.strip()
            if value.startswith("//"):value="https:"+value
            parsed=urlparse(value)
            if parsed.scheme not in ("https","http") or not parsed.hostname or parsed.username or parsed.password:return
            if len(value)>2500:return
            key=path[-1] if path else ""
            if key in ("id","imageid","type","title","description","name"):return
            if key not in ("url","uri","href","src","path","imageurl","imageuri","thumbnailurl","defaultthumbnailurl") and not (
                any(x in key for x in ("thumbnail","image","poster","picture","artwork","still")) or
                re.search(r"\.(?:jpg|jpeg|png|webp)(?:[?#]|$)",value,re.I)):return
            landscape=bool(width and height and width/height>=1.25) or any("16x9" in k or "landscape" in k or "widescreen" in k for k in path)
            candidates.append((int(landscape),int(parsed.scheme=="https"),width*height,value))
    for src in sources:
        if isinstance(src,dict):walk(src)
    return (max(candidates)[-1] if candidates else None,sorted(fields))

LOGO_HOSTS=(".broadpeak-vcdn.com",".telekom.net",".telekom-dienste.de",".theplatform.eu")

def station_logo(station):
    images=station.get("thumbnails")
    if not isinstance(images,dict):return None
    for key in ("stationLogoColored","stationLogo"):
        url=images[key].get("url") if isinstance(images.get(key),dict) else None
        parsed=urlparse(str(url or ""))
        if parsed.scheme=="https" and (parsed.hostname or "").endswith(LOGO_HOSTS):return reachable_image(url,240,96)
    return None

def directory_channels(channels):
    """Channel list in the provider's own numbering, one row per number."""
    rows={}
    for channel in channels:
        number=channel.get("number")
        if type(number) is not int or not 1<=number<=9999 or channel.get("adult"):continue
        quality=channel.get("quality") if channel.get("quality") in ("SD","HD","UHD","4K") else None
        row=rows.get(number)
        if row is None:rows[number]={"number":number,"name":channel["name"].strip()[:150],"quality":quality}
        elif norm(row["name"])==norm(channel["name"]) and row["quality"]!=quality:
            # SD and HD share a number: the received variant depends on the contract.
            row["quality"]=None
    return [rows[number] for number in sorted(rows)]

def parse_epg(data, ids):
    rows = {}
    for entry in data.get("entries",[]):
        sid=numeric_id(entry.get("id"))
        if sid not in ids or not isinstance(entry.get("listings"),list):
            continue
        bucket=rows.setdefault(sid,[])
        for listing in entry["listings"]:
            p=listing.get("program") or {}
            if not p.get("title"): continue
            try:
                start=datetime.fromtimestamp(float(listing["startTime"])/1000,UTC)
                end=datetime.fromtimestamp(float(listing["endTime"])/1000,UTC)
                if start>=end:continue
            except (KeyError,ValueError,TypeError,OverflowError,OSError):
                continue
            image,fields=image_info(p,{k:v for k,v in listing.items() if k!="program"})
            item={"title":str(p["title"]),"sub_title":str(p.get("secondaryTitle") or listing.get("dt$seriesTitle") or ""),
                "description":str(p.get("description") or "")[:1500],"image":image,"image_fields":fields,"start":iso(start),"end":iso(end)}
            if item not in bucket:bucket.append(item)
    return {k:sorted(v,key=lambda x:x["start"]) for k,v in rows.items()}

class EPGClient:
    def __init__(self, get=None):
        self.session=str(uuid4());self.device=str(uuid4())
        self.get=get or self._http; self.mpx=None;self.channels=[];self.channel_time=None

    @staticmethod
    def _http(url,params,headers=None):
        req=Request(url+"?"+urlencode(params),headers={"Accept":"application/json","Accept-Encoding":"gzip","User-Agent":"Mozilla/5.0",**(headers or {})})
        with urlopen(req,timeout=7) as reply:
            raw=reply.read()
        return json.loads(gzip.decompress(raw) if raw.startswith(b"\x1f\x8b") else raw)

    def config(self):
        if self.mpx is not None:return self.mpx
        try:
            manifest=self.get(MANIFEST,{"deviceId":self.device,"deviceModel":"WEB2_FTV","portal":"release","subscriberType":"FTV_FREEMIUM_DT","$redirect":"false","sid":self.session},
                {"X-DT-Call-ID":str(uuid4()),"X-DT-Session-ID":self.session})
            mpx=manifest.get("mpx") or {}
        except Exception:
            mpx={}
        out={**FALLBACK,**mpx,"feeds":{**FALLBACK["feeds"],**(mpx.get("feeds") or {})}}
        # Restrict feed host to the observed official EPG host.
        for key,val in out["feeds"].items():
            if key in FALLBACK["feeds"] and (urlparse(str(val)).scheme!="https" or urlparse(str(val)).hostname!=HOST):
                out["feeds"][key]=FALLBACK["feeds"][key]
        self.mpx=out
        return out

    def feed(self,key,params):
        mpx=self.config()
        url=mpx["feeds"][key].replace("{MpxAccountPid}",mpx["accountPid"])
        data=self.get(url,{**params,"cid":self.session+"::"+str(uuid4())})
        if not isinstance(data,dict) or not isinstance(data.get("entries"),list):
            raise ValueError("Keine EPG-Einträge in der API-Antwort")
        return data

    def refresh_directory(self,now):
        """Renew the channel directory in the background; keep the old one on errors."""
        if self.channel_time and now-self.channel_time<timedelta(hours=12):return
        try:self.directory(now,renew=True)
        except Exception:
            if not self.channels:raise

    def directory(self, now, renew=False):
        if self.channels and not renew:return self.channels
        channels=[]
        for start in range(1,1001,100):
            entries=self.feed("allChannelStationsFeed",{"lang":"short-de","sort":"dt$displayChannelNumber","range":f"{start}-{start+99}"})["entries"]
            for e in entries:
                if e.get("dt$isRadio"):continue
                stations=e.get("stations") or {}
                station=next(iter(stations.values()),{}) if isinstance(stations,dict) else {}
                name=station.get("title") or e.get("title")
                sid=numeric_id(e.get("id"))
                if name and sid:
                    channels.append({"name":str(name),"id":sid,"station":numeric_id(next(iter(stations),None)) if isinstance(stations,dict) else "","number":e.get("dt$displayChannelNumber"),
                                     "quality":station.get("dt$quality"),"logo":station_logo(station),
                                     "adult":bool(e.get("dt$isAdult"))})
            if len(entries)<100:break
        if not channels:raise ValueError("Senderliste leer")
        self.channels=channels;self.channel_time=now
        return channels

    def schedule(self,ids,start,end):
        params={"byId":"|".join(ids),"byListingTime":iso(start)+"~"+iso(end),"byLocationId":self.config()["locationIdUri"]}
        return parse_epg(self.feed("allChannelSchedulesFeed",params),set(ids))

    def current(self,sender,now=None):
        now=now or datetime.now(UTC)
        if not sender:return {"sender":None,"status":"kein_live_tv"}
        result={"sender":sender,"status":"fehler","aktuell":None,"danach":None}
        try:
            channels=self.directory(now)
            exact=[c for c in channels if c["name"].casefold()==sender.casefold()]
            candidates=exact or [c for c in channels if norm(c["name"])==norm(sender)]
            ids=list(dict.fromkeys(c["id"] for c in candidates))
            if not ids:raise ValueError("Sender nicht in MagentaTV-Senderliste")
            if len(ids)>5:raise ValueError("Sendername nicht eindeutig")
            rows=self.schedule(ids,now-timedelta(hours=6),now+timedelta(hours=24))
            t=iso(now)
            options=[]
            for sid,items in rows.items():
                live=[p for p in items if p["start"]<=t<p["end"]]
                if len(live)!=1:continue
                nxt=next((p for p in items if p["start"]>=live[0]["end"]),None)
                options.append((live[0],nxt))
            if not options:raise ValueError("Keine eindeutige aktuelle Sendung")
            first=options[0]
            if any((norm(x[0]["title"]),x[0]["start"],x[0]["end"])!=(norm(first[0]["title"]),first[0]["start"],first[0]["end"]) for x in options):
                raise ValueError("Mehrere unterschiedliche EPG-Belegungen")
            # Equivalent station variants may provide different artwork.
            current_image=next((x[0] for x in options if x[0].get("image")),first[0])
            result.update(status="verfügbar",aktuell=current_image,danach=first[1])
        except Exception as exc:
            result["fehler"]=str(exc)[:220]
        return result

    def guide(self,sender,now=None,hours=6):
        """Return unambiguous current/upcoming programmes for a single station."""
        now=now or datetime.now(UTC)
        channels=self.directory(now)
        exact=[c for c in channels if c["name"].casefold()==sender.casefold()]
        matches=exact or [c for c in channels if norm(c["name"])==norm(sender)]
        ids=list(dict.fromkeys(c["id"] for c in matches))
        if not ids or len(ids)>5:return []
        rows=self.schedule(ids,now-timedelta(hours=4),now+timedelta(hours=hours))
        if any(i not in rows for i in ids):return []
        options=[[p for p in rows[i] if p["end"]>iso(now) and p["start"]<iso(now+timedelta(hours=hours))] for i in ids]
        signatures=[[(norm(p["title"]),p["start"],p["end"]) for p in option] for option in options]
        if not options or any(x!=signatures[0] for x in signatures):return []
        return options[0][:30]

    def bundesliga(self,now=None):
        now=now or datetime.now(BERLIN)
        local=now.astimezone(BERLIN)
        sat=local.date()+timedelta(days=(5-local.weekday())%7)
        kickoff=datetime.combine(sat,time(15,30),BERLIN)
        result={"status":"fehler","datum":sat.isoformat(),"geprueft":local.isoformat(),"programme":[],"kanale":[],"fehler":[]}
        try:
            start=datetime.combine(sat,time(0),BERLIN)
            rows=self.schedule(list(SLOTS.values()),start,start+timedelta(days=1))
            # A complete response must include every requested channel ID.
            # If the multi-ID feed doesn't return all, retry missing slots separately.
            for slot,sid in SLOTS.items():
                if sid not in rows:
                    try:rows.update(self.schedule([sid],start,start+timedelta(days=1)))
                    except Exception as exc:result["fehler"].append(f"Kanal {slot}: {str(exc)[:130]}")
                if sid not in rows:continue
                result["kanale"].append(slot)
                for p in rows[sid]:
                    if p["start"]<=iso(kickoff)<p["end"]:
                        result["programme"].append({"kanal":slot,"magenta_id":sid,**p})
            if len(result["kanale"])==5:
                result["status"]="verfügbar" if result["programme"] else "keine_daten"
            else:result["fehler"].append("Nicht alle fünf Sender beantwortet")
        except Exception as exc:
            result["fehler"].append(str(exc)[:220])
        return result
