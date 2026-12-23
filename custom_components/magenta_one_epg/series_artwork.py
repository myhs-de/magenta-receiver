"""Optional series artwork from TVmaze (CC BY-SA, attribution in player)."""
from datetime import datetime,timedelta,timezone
from urllib.request import urlopen,Request
from .const import USER_AGENT
from urllib.parse import urlencode,urlparse
import json,re,threading
UTC=timezone.utc

def identity(value):
    return " ".join(re.findall(r"[^\W_]+",str(value or "").casefold(),re.UNICODE))

def select_image(rows,title,subtitle=None):
    """No fuzzy title, no guess between remakes, no unrelated sporting art."""
    if not isinstance(rows,list) or not identity(title):return None
    matches=[r["show"] for r in rows if isinstance(r,dict) and isinstance(r.get("show"),dict)
             and identity(r["show"].get("name"))==identity(title)]
    ids={r.get("id") for r in matches}
    if len(ids)!=1 or None in ids:return None
    show=matches[0]
    if show.get("type") not in ("Scripted","Animation","Documentary","Reality","Talk Show","Variety","Game Show"):
        return None
    image=show.get("image")
    if not isinstance(image,dict):return None
    url=image.get("original") or image.get("medium")
    if not isinstance(url,str):return None
    parsed=urlparse(url)
    if parsed.scheme!="https" or parsed.hostname not in ("static.tvmaze.com","static.tvmaze.net") or parsed.username or parsed.password:return None
    link=show.get("url")
    if not isinstance(link,str) or urlparse(link).hostname!="www.tvmaze.com":link="https://www.tvmaze.com/"
    return {"image":url,"source":"TVmaze (Serienbild)","status":"Serienbild als Ersatz", "attribution":link}

class SeriesArtwork:
    def __init__(self):
        self.cache={};self.lock=threading.Lock()
    def resolve(self,title,subtitle=None):
        if not isinstance(title,str) or not 2<=len(title)<=100 or ":" in title or " - " in title or re.search(r"\b(?:live|bundesliga|sport|news|nachrichten|sendepause)\b",title,re.I):
            return None
        key=identity(title)
        with self.lock:
            now=datetime.now(UTC)
            cached=self.cache.get(key)
            if cached and now-cached[0]<(timedelta(minutes=3) if len(cached)>2 else timedelta(hours=24)):return cached[1]
            try:
                req=Request("https://api.tvmaze.com/search/shows?"+urlencode({"q":title}),headers={"User-Agent":USER_AGENT,"Accept":"application/json"})
                with urlopen(req,timeout=5) as reply:
                    rows=json.loads(reply.read(512*1024))
                found=select_image(rows,title,subtitle)
            except Exception:
                self.cache[key]=(now,None,"error")
                if len(self.cache)>200:self.cache.pop(next(iter(self.cache)))
                return None
            self.cache[key]=(now,found)
            if len(self.cache)>200:self.cache.pop(next(iter(self.cache)))
            return found

    def resolve_programme(self,title,subtitle=None):
        """Prefer exact episode art; a split title never implies a series match."""
        if not isinstance(title,str) or not 2<=len(title)<=100 or re.search(r"\b(?:live|bundesliga|sport|news|nachrichten|sendepause)\b",title,re.I):
            return None
        parts=re.split(r":\s+|\s+[–—-]\s+",title,maxsplit=1)
        split=len(parts)==2
        if split and (not subtitle or identity(subtitle) in (identity(title),identity(parts[0]),identity(parts[1]))):
            show_title,episode=parts
        elif isinstance(subtitle,str) and identity(subtitle) and identity(subtitle)!=identity(title):
            show_title,episode=title,subtitle
        else:
            return self.resolve(title)
        if not identity(show_title) or not identity(episode) or len(episode)>120:
            return self.resolve(title)
        key=("episode",identity(show_title),identity(episode))
        with self.lock:
            now=datetime.now(UTC)
            cached=self.cache.get(key)
            if cached and now-cached[0]<(timedelta(minutes=3) if len(cached)>2 else timedelta(hours=24)):return cached[1]
            found=None;error=False
            try:
                def read(url,limit):
                    req=Request(url,headers={"User-Agent":USER_AGENT,"Accept":"application/json"})
                    with urlopen(req,timeout=5) as reply:data=reply.read(limit+1)
                    if len(data)>limit:raise ValueError("Too large")
                    return json.loads(data)
                rows=read("https://api.tvmaze.com/search/shows?"+urlencode({"q":show_title}),512*1024)
                shows=[r["show"] for r in rows if isinstance(r,dict) and isinstance(r.get("show"),dict) and identity(r["show"].get("name"))==identity(show_title)]
                ids={r.get("id") for r in shows}
                if len(ids)==1 and isinstance(next(iter(ids)),int) and shows[0].get("type") in ("Scripted","Animation","Documentary","Reality","Talk Show","Variety","Game Show"):
                    episodes=read("https://api.tvmaze.com/shows/"+str(shows[0]["id"])+"/episodes",2*1024*1024)
                    matches=[r for r in episodes if isinstance(r,dict) and identity(r.get("name"))==identity(episode)]
                    if len(matches)==1:
                        e=matches[0];image=e.get("image")
                        if isinstance(image,dict):
                            url=image.get("medium") or image.get("original")
                            parsed=urlparse(url or "")
                            if parsed.scheme=="https" and parsed.hostname in ("static.tvmaze.com","static.tvmaze.net") and not parsed.username and not parsed.password:
                                link=e.get("url") or ""
                                if urlparse(link).hostname!="www.tvmaze.com":link="https://www.tvmaze.com/"
                                found={"image":url,"source":"TVmaze (Episodenbild)","status":"Episodenbild gefunden","attribution":link,"image_kind":"episode"}
                    if not found and not split:
                        found=select_image(rows,title)
            except Exception:
                error=True
            self.cache[key]=(now,found,"error") if error else (now,found)
            if len(self.cache)>200:self.cache.pop(next(iter(self.cache)))
            return found
