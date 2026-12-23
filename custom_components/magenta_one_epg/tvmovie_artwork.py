"""TV Movie public station schedules: only dated, unambiguous broadcast images."""
from collections import OrderedDict
from datetime import datetime
import gzip
import io
import json
import re
import threading
import time
from html.parser import HTMLParser
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
from .api import norm
from .programme_matching import title_key, title_matches, timing, sport_sender, sport_event_matches

BASE = "https://www.tvmovie.de/tv/sender-"
MAX_BYTES = 2 * 1024 * 1024
# Slugs observed in the public TV Movie station navigation. Never map
# numbered sports channels to the main channel or different regional feeds.
SLUGS = dict(item.split("=", 1) for item in """
daserste=ard ard=ard zdf=zdf rtl=rtl sat1=sat1 prosieben=pro-7 kabeleins=kabel-1
rtlzwei=rtl-ii vox=vox dmax=dmax prosiebenmaxx=prosieben-maxx sixx=sixx nitro=nitro
hgtv=hgtv tlc=tlc rtlliving=rtl-living rtlcrime=rtl-crime rtlpassion=rtl-passion
rtlup=rtlup voxup=voxup skyone=sky-one-hd skyatlantic=sky-atlantic-hd skykrimi=sky-krimi-hd
axnwhite=axn-white axnblack=axn-black universaltv=universal-tv-hd
disneytv=disney-tv 13thstreet=13th-street warnertvserie=warner-tv-serie
warnertvcomedy=warner-tv-comedy warnertvfilm=warner-tv-film skycinemapremiere=sky-cinema-premieren
skycinemaaction=sky-cinema-action-hd skycinemaclassics=sky-cinema-classics-hd
sport1=sport1 eurosport1=eurosport skysportnews=sky-sport-news-hd
skysporttopevent=sky-sport-top-event-hd skysportmix=sky-sport-mix-hd skysportf1=sky-sport-f1-hd
skysportbundesliga=sky-sport-bundesliga-hd skysportpremierleague=sky-sport-premier-league
skysporttennis=sky-sport-tennis-hd skysportgolf=sky-sport-golf df1=df1
skydocumentaries=sky-documentaries thehistorychannel=history kabeleinsdoku=kabel-eins-doku
n24doku=n24-doku skynature=sky-nature zdfinfo=zdfinfo arte=arte phoenix=phoenix
welt=welt ntv=ntv 3sat=3sat one=one zdfneo=zdf-neo heimatkanal=heimatkanal sat1gold=sat1gold
tagesschau24=tagesschau24 mtv=mtv deluxemusic=deluxe-music-tv jukebox=jukebox
magentasport=magentasport morethansportstv=more-than-sports-tv fashiontv=fashiontv-hd
romancetv=romance-tv comedycentral=comedy-central superrtl=super-rtl toggoplus=toggo-plus kika=kika
cnninternational=cnn bbcnews=bbc-world
""".split())
ALIASES = {"ard":"daserste","kabel1":"kabeleins","pro7":"prosieben","rtlii":"rtlzwei","rtl2":"rtlzwei",
           "eurosport":"eurosport1","history":"thehistorychannel","historychannel":"thehistorychannel",
           "cnn":"cnninternational","bbcworld":"bbcnews","bbcworldnews":"bbcnews","deluxemusictv":"deluxemusic",
           "satsgold":"sat1gold"}

def station_key(name):
    key = norm(re.sub(r"(?i)\s*\(sky\)\s*", " ", str(name or "")))
    return ALIASES.get(key, key)

def page_url(url):
    try:
        p = urlsplit(url)
        return p.scheme == "https" and p.hostname == "www.tvmovie.de" and p.port in (None,443) and not p.username and not p.password and re.fullmatch(r"/tv/sender-[a-z0-9-]+",p.path) is not None
    except (ValueError,TypeError):
        return False

class SameSite(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not page_url(newurl): return None
        return super().redirect_request(req,fp,code,msg,headers,newurl)

def fetch(url):
    if not page_url(url): raise ValueError("Invalid TV Movie URL")
    request = Request(url,headers={"User-Agent":"Mozilla/5.0","Accept":"text/html","Accept-Encoding":"gzip","Accept-Language":"de-DE,de;q=0.9"})
    with build_opener(SameSite()).open(request,timeout=8) as reply:
        if not page_url(reply.geturl()): raise ValueError("Invalid redirect")
        raw=reply.read(MAX_BYTES+1)
    if len(raw)>MAX_BYTES: raise ValueError("Response too large")
    if raw.startswith(b"\x1f\x8b"):
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream: raw=stream.read(MAX_BYTES+1)
    if len(raw)>MAX_BYTES: raise ValueError("Response too large")
    return raw

class StructuredData(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False); self.parts=None; self.documents=[]
    def handle_starttag(self,tag,attrs):
        if tag=="script" and dict(attrs).get("type")=="application/ld+json": self.parts=[]
    def handle_data(self,data):
        if self.parts is not None: self.parts.append(data)
    def handle_endtag(self,tag):
        if tag=="script" and self.parts is not None:
            try: self.documents.append(json.loads("".join(self.parts)))
            except (ValueError,TypeError): pass
            self.parts=None

def valid_image(url):
    if not isinstance(url,str) or len(url)>2000: return None
    try:
        p=urlsplit(url)
        if p.scheme!="https" or p.hostname!="images.tvmovie.de" or p.port not in (None,443) or p.username or p.password: return None
    except ValueError: return None
    # Verified generic placeholder id and slug on TV Movie's current schedule.
    if re.search(r"(?i)62e71af4|epg-16-9|fallback|placeholder|default[-_]?image|no[-_]?image|logo|\.svg",p.path): return None
    return url

def parse_rows(raw):
    parser=StructuredData(); parser.feed(raw.decode("utf-8",errors="replace"))
    rows=[]
    for doc in parser.documents:
        if not isinstance(doc,dict) or doc.get("@type")!="ItemList": continue
        for row in doc.get("itemListElement",[])[:400]:
            if not isinstance(row,dict): continue
            item=row.get("item")
            if not isinstance(item,dict) or item.get("@type")!="BroadcastEvent": continue
            station=item.get("publishedOn") or {}; work=item.get("workFeatured") or {}
            if not isinstance(station,dict) or not isinstance(work,dict): continue
            try:
                a=datetime.fromisoformat(item["startDate"].replace("Z","+00:00"))
                b=datetime.fromisoformat(item["endDate"].replace("Z","+00:00"))
                if not a.tzinfo or not b.tzinfo or b<=a: continue
            except (TypeError,KeyError,AttributeError,ValueError): continue
            name=item.get("name")
            if not isinstance(name,str) or not name: continue
            rows.append({"title":name,"subtitle":work.get("name"),"stations":{station_key(station.get("name")),station_key(station.get("broadcastDisplayName"))},
                         "start":a,"end":b,"image":valid_image(work.get("image"))})
    return rows

def select(rows,sender,title,programme,now,validate):
    key=station_key(sender)
    # Exact title and timing. For differently formatted sports broadcasts use
    # only verified event names, not simply the competition or a team prefix.
    titles={title_key(title)}
    if programme: titles.add(title_key(programme.get("title")))
    titles.discard("")
    matches=[]
    for row in rows:
        if key not in row["stations"] or not timing(row["start"],row["end"],now,programme): continue
        exact=title_key(row["title"]) in titles
        # A receiver may omit a descriptive suffix (e.g. Punkt 12).
        # Don't relax an already known programme title or sports event.
        shortened=not programme and not sport_sender(sender) and title_matches(row["title"],title)
        if not exact and not shortened and not (sport_sender(sender) and sport_event_matches(title,row["title"],row.get("subtitle"),programme)): continue
        matches.append(row)
    if len(matches)!=1: return None
    url=matches[0]["image"]
    if not url or not validate(url): return None
    return {"image":url,"image_source":"TV Movie","image_status":"Programmbild gefunden","image_attribution":"https://www.tvmovie.de/","end":matches[0]["end"].isoformat()}

class TVMovieArtwork:
    def __init__(self, fetcher=None):
        self.fetch=fetcher or fetch; self.cache=OrderedDict(); self.lock=threading.Lock()
    def resolve(self,sender,title,programme,now,validate):
        slug=SLUGS.get(station_key(sender))
        if not slug or not title: return None
        with self.lock:
            stamp=time.monotonic(); cached=self.cache.get(slug)
            if cached and stamp-cached[0] < cached[2]:
                rows=cached[1]; self.cache.move_to_end(slug)
            else:
                try:
                    rows=parse_rows(self.fetch(BASE+slug)); ttl=1800 if rows else 180
                except Exception:
                    rows=[]; ttl=180
                self.cache[slug]=(stamp,rows,ttl); self.cache.move_to_end(slug)
                while len(self.cache)>12: self.cache.popitem(last=False)
        return select(rows,sender,title,programme,now,validate)
