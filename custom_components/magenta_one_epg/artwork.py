"""Conservative programme-artwork fallback from published XMLTV guides."""
from datetime import datetime, timedelta, timezone
from urllib.request import Request, urlopen
from .const import USER_AGENT
from urllib.parse import urlsplit
import gzip
import io
import ipaddress
import re
import threading
import xml.etree.ElementTree as ET
from .programme_matching import sport_sender,sport_event_matches,title_matches

UTC=timezone.utc
SOURCES=(
    ("DE-Magenta","https://kaimandura.github.io/epg-de/DE-MAGENTA.xml.gz"),
    ("EPGShare Deutschland","https://epgshare01.online/epgshare01/epg_ripper_DE1.xml.gz"),
)
MAX_COMPRESSED=24*1024*1024
MAX_XML=120*1024*1024


def _norm(text):
    value=re.sub(r"(?i)\s*\(sky\)\s*"," ",str(text or "")).casefold()
    value=re.sub(r"\b(?:hd|uhd|sd)\b","",value)
    return "".join(c for c in value if c.isalnum())


def _channel_names(channel):
    values=[n.text for n in channel.findall("display-name") if n.text]
    identifier=channel.get("id","")
    # XMLTV IDs commonly end .de or .at. Retain the actual display-name
    # and derive only this specific, well-defined suffix variant.
    if identifier:
        values.append(re.sub(r"\.(?:de|at|ch)$","",identifier,flags=re.I))
    return {_norm(v) for v in values if _norm(v)}


def _title(text,sender):
    value=re.sub(r"^\s*live(?:\s*:\s*|\s+)","",str(text or ""),flags=re.I)
    # Sky titles may include their own channel name before a colon.
    if ":" in value:
        prefix,tail=value.split(":",1)
        if _norm(prefix)==_norm(sender) and tail.strip():value=tail
    return _norm(value)


def _date(value):
    try:
        s=str(value or "").strip()
        return datetime.strptime(s,"%Y%m%d%H%M%S %z").astimezone(UTC)
    except ValueError:return None


def _iso(value):
    try:return datetime.fromisoformat(value.replace("Z","+00:00")).astimezone(UTC)
    except (ValueError,AttributeError,TypeError):return None


def _safe_image(url):
    if not isinstance(url,str) or len(url)>2500:return None
    p=urlsplit(url)
    if p.scheme!="https" or not p.hostname or p.username or p.password:return None
    hostname=p.hostname.casefold()
    if "." not in hostname or hostname.endswith((".local",".lan",".internal",".localhost")):return None
    try:
        if not ipaddress.ip_address(hostname).is_global:return None
    except ValueError:pass
    return url


def parse_guide(raw,now):
    """Bound input and cache only image-bearing programme entries nearby."""
    channels={}; programmes={}
    start_window=now-timedelta(hours=3)
    end_window=now+timedelta(hours=25)
    tree=ET.iterparse(io.BytesIO(raw),events=("start","end"))
    root=None
    for event,elem in tree:
        if root is None:
            root=elem
        if event!="end":continue
        if elem.tag=="channel":
            channels[elem.get("id","")]=_channel_names(elem)
            elem.clear()
            root.remove(elem)
        elif elem.tag=="programme":
            start=_date(elem.get("start")); end=_date(elem.get("stop"))
            if start and end and start<end and end>=start_window and start<=end_window:
                titles=[t.text for t in elem.findall("title") if t.text]
                subtitles=[t.text for t in elem.findall("sub-title") if t.text]
                icons=[_safe_image(i.get("src")) for i in elem.findall("icon")]
                icons=[url for url in icons if url]
                if titles and icons:
                    programmes.setdefault(elem.get("channel",""),[]).append((start,end,titles,icons[0],subtitles))
            elem.clear()
            root.remove(elem)
    return channels,programmes


def programme_image(guide,sender,programme,now):
    channels,programmes=guide
    start=_iso(programme.get("start"));end=_iso(programme.get("end"))
    title=_title(programme.get("title"),sender)
    if not start or not end or not title or not start<=now<end:return None
    # Do not use a similarly named channel, different broadcast or previous
    # episode. Require an exact normalized title plus near-identical times.
    matches=set()
    for cid,names in channels.items():
        if _norm(sender) not in names:continue
        for a,b,titles,url,subtitles in programmes.get(cid,[]):
            if not a<=now<b:continue
            if abs((a-start).total_seconds())>600 or abs((b-end).total_seconds())>600:continue
            exact=any(_title(t,sender)==title for t in titles)
            if not exact and sport_sender(sender):
                exact=any(title_matches(t,programme.get("title")) or
                          any(sport_event_matches(programme.get("title"),t,sub,programme) for sub in subtitles)
                          for t in titles)
            if not exact:continue
            matches.add(url)
    return next(iter(matches)) if len(matches)==1 else None


class XMLTVArtwork:
    """One shared cache for all MagentaTV entries, not a guide per box."""
    def __init__(self,fetch=None):
        self.fetch=fetch or self._fetch
        self.cache={}
        self.lock=threading.Lock()

    @staticmethod
    def _fetch(url):
        request=Request(url,headers={"User-Agent":USER_AGENT,"Accept":"application/gzip,application/xml"})
        with urlopen(request,timeout=12) as reply:
            data=reply.read(MAX_COMPRESSED+1)
        if len(data)>MAX_COMPRESSED:raise ValueError("XMLTV-Datei zu groß")
        if data.startswith(b"\x1f\x8b"):
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:raw=stream.read(MAX_XML+1)
        else:raw=data
        if len(raw)>MAX_XML:raise ValueError("XMLTV-Inhalt zu groß")
        # XMLTV's external DTD declaration is common and is not loaded by
        # ElementTree. Reject entity declarations and internal DTD subsets.
        if re.search(rb"<!ENTITY|<!DOCTYPE[^>]*\[",raw,re.I):
            raise ValueError("Unsichere XMLTV-Deklaration")
        return raw

    def resolve(self,sender,programme,now,validator=None):
        if not programme:return {"image":None,"source":None,"status":"Keine aktuelle Sendung"}
        errors=[]
        with self.lock:
            for label,url in SOURCES:
                cached=self.cache.get(label)
                if cached is None or now-cached[0]>=timedelta(minutes=30):
                    try:cached=(now,parse_guide(self.fetch(url),now),None)
                    except Exception as exc:cached=(now,None,type(exc).__name__)
                    self.cache[label]=cached
                _,guide,error=cached
                if error:errors.append(f"{label}: {error}");continue
                image=programme_image(guide,sender,programme,now)
                if image and (validator is None or validator(image)):return {"image":image,"source":label,"status":"Programmbild gefunden"}
        return {"image":None,"source":None,"status":"Kein eindeutiges XMLTV-Sendungsbild",
                "error":"; ".join(errors) or None}
