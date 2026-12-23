"""Shared, bounded in-memory EPG and validated artwork cache. No disk writes."""
from collections import OrderedDict
from copy import deepcopy
from functools import lru_cache
from datetime import datetime,timedelta,timezone
import asyncio
import http.client
import ipaddress
import socket
import ssl
import threading
import time
from urllib.parse import urlsplit,urljoin
from weakref import WeakValueDictionary
from .const import USER_AGENT, reachable_image

MAX_IMAGE=3*1024*1024
MAX_CACHE=16*1024*1024
MAX_ENTRIES=300  # Programme previews and logos are small; MAX_CACHE limits the memory.
UTC=timezone.utc

def _public_url(url):
    if not isinstance(url,str) or len(url)>2500:return None
    try:
        p=urlsplit(url)
        if p.scheme not in ("http","https") or not p.hostname or p.username or p.password or p.port not in (None,80,443):return None
        # No single-label, localhost, or local DNS names.
        host=p.hostname
        if "." not in host or host.endswith((".local",".lan",".internal",".localhost")):return None
        try:
            ip=ipaddress.ip_address(host)
            if not ip.is_global or ip.is_multicast or ip.is_reserved:return None
        except ValueError:pass
        return p
    except ValueError:return None

def _public_addresses(host,port):
    addresses=socket.getaddrinfo(host,port,type=socket.SOCK_STREAM)
    if not addresses:raise ValueError("Keine IP-Adresse")
    result=[]
    for family,typ,proto,_,address in addresses:
        ip=ipaddress.ip_address(address[0])
        if not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_unspecified or ip.is_loopback or ip.is_link_local:raise ValueError("Nicht öffentliche Bildadresse")
        result.append((family,typ,proto,address))
    return result

def image_mime(data):
    if not isinstance(data,bytes) or not 16<=len(data)<=MAX_IMAGE:return None
    if data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16]==b"IHDR" and b"IEND" in data[-32:]:return "image/png"
    if data.startswith(b"\xff\xd8\xff") and data.rstrip().endswith(b"\xff\xd9"):return "image/jpeg"
    if data[:4]==b"RIFF" and data[8:12]==b"WEBP" and int.from_bytes(data[4:8],"little")+8<=len(data):return "image/webp"
    if data[:6] in (b"GIF87a",b"GIF89a") and data.endswith(b";"):return "image/gif"
    return None

@lru_cache(maxsize=1)
def _ssl_context():return ssl.create_default_context()

def download_public_image(url):
    """Pin the connection to a validated public address, including redirects.
    No credentials or proxy environment variables are used; cap the read."""
    url=reachable_image(url,960,540) if _public_url(url) else url
    for _ in range(3):
        p=_public_url(url)
        if not p:return None
        port=p.port or (443 if p.scheme=="https" else 80)
        addresses=_public_addresses(p.hostname,port)
        def pinned(address,timeout=None,source_address=None):
            last=None
            for family,typ,proto,target in addresses[:3]:
                sock=socket.socket(family,typ,proto)
                try:
                    sock.settimeout(3)
                    sock.connect(target);return sock
                except OSError as exc:
                    sock.close();last=exc
            raise last or OSError("Keine Verbindung")
        conn=http.client.HTTPSConnection(p.hostname,port,timeout=4,context=_ssl_context()) if p.scheme=="https" else http.client.HTTPConnection(p.hostname,port,timeout=4)
        conn._create_connection=pinned
        try:
            path=p.path or "/"
            if p.query:path+="?"+p.query
            conn.request("GET",path,headers={"User-Agent":USER_AGENT,"Accept":"image/*","Accept-Encoding":"identity"})
            response=conn.getresponse()
            if response.status in (301,302,303,307,308):
                location=response.getheader("Location")
                if not location:return None
                url=urljoin(url,location)
                if p.scheme=="https" and not url.startswith("https://"):return None
                continue
            if response.status!=200 or not (response.getheader("Content-Type") or "").lower().startswith("image/"):return None
            length=response.getheader("Content-Length")
            if length and (not length.isdigit() or int(length)>MAX_IMAGE):return None
            data=response.read(MAX_IMAGE+1)
            return data if image_mime(data) else None
        finally:conn.close()
    return None

class _Download:
    def __init__(self):self.lock=threading.Lock()

class ProgrammeImageCache:
    def __init__(self,fetch=None,max_bytes=MAX_CACHE,max_entries=MAX_ENTRIES):
        self.fetch=fetch or download_public_image
        self.max_bytes=max_bytes;self.max_entries=max_entries
        self.cache=OrderedDict();self.failures=OrderedDict();self.bytes=0
        self.lock=threading.RLock()
        self.downloads=WeakValueDictionary()
    def _drop(self,url):
        item=self.cache.pop(url,None)
        if item:self.bytes-=len(item[1])
    def _cached(self,url):
        """(found, data, mime); a slow download must never block other images."""
        with self.lock:
            stamp=time.monotonic()
            hit=self.cache.get(url)
            if hit and stamp-hit[0]<24*3600:
                self.cache.move_to_end(url);return True,hit[1],hit[2]
            if self.failures.get(url,0)>stamp:
                return (True,hit[1],hit[2]) if hit else (True,None,None)
            return False,None,None
    def get(self,url):
        if not _public_url(url):return None,None
        found,data,mime=self._cached(url)
        if found:return data,mime
        with self.lock:
            download=self.downloads.get(url)
            if download is None:download=self.downloads[url]=_Download()
        with download.lock:
            found,data,mime=self._cached(url)
            if found:return data,mime
            try:data=self.fetch(url);mime=image_mime(data)
            except Exception:data=mime=None
            with self.lock:
                stamp=time.monotonic()
                if not mime or len(data)>self.max_bytes:
                    self.failures[url]=stamp+180
                    while len(self.failures)>128:self.failures.popitem(last=False)
                    hit=self.cache.get(url)
                    return (hit[1],hit[2]) if hit else (None,None)
                self.failures.pop(url,None)
                self._drop(url)
                self.cache[url]=(stamp,data,mime);self.bytes+=len(data)
                while len(self.cache)>self.max_entries or self.bytes>self.max_bytes:
                    self._drop(next(iter(self.cache)))
                return data,mime
    def valid(self,url):
        return bool(self.get(url)[0])

def active_programme(p,now):
    try:
        return datetime.fromisoformat(p["start"].replace("Z","+00:00"))<=now<datetime.fromisoformat(p["end"].replace("Z","+00:00"))
    except (TypeError,KeyError,ValueError,AttributeError):return False

class SharedEPG:
    """A single client and raw in-memory cache shared across all receivers."""
    def __init__(self,client):
        self.client=client
        # One lock per request: a slow channel must not delay the other ones.
        self.locks=WeakValueDictionary()
        self.current_cache=OrderedDict();self.guide_cache=OrderedDict();self.bundesliga_cache=None
        # Both boxes reuse the completed artwork decision, not just raw schedules.
        self.resolved_cache=OrderedDict()
        self._logos=(None,{})
        self.saved_logos={}  # From the last run, until the directory is loaded.
    def _lock(self,*key):
        lock=self.locks.get(key)
        if lock is None:lock=self.locks[key]=asyncio.Lock()
        return lock
    def logo(self,identity,identify):
        """Official station logo from the already loaded channel directory."""
        channels=self.client.channels
        if self._logos[0] is not channels:
            logos={}
            for channel in channels:
                if channel.get("logo"):logos.setdefault(identify(channel["name"]),channel["logo"])
            self._logos=(channels,logos)
        return (self._logos[1].get(identity) or self.saved_logos.get(identity)) if identity else None
    def all_logos(self,identify):
        self.logo("",identify)
        return self._logos[1]
    @staticmethod
    def _put(cache,key,value,limit):
        cache[key]=value;cache.move_to_end(key)
        while len(cache)>limit:cache.popitem(last=False)
    async def current(self,hass,sender,now,live_title=None):
        if not sender:return {"sender":None,"status":"kein_live_tv"}
        key=(sender.casefold(),str(live_title or "").casefold())
        lock=self._lock("current",key)
        async with lock:
            hit=self.current_cache.get(key)
            if hit:
                age=now-hit[0]
                if (age<timedelta(minutes=3) and active_programme(hit[1].get("aktuell"),now)) or (hit[1].get("status")!="verfügbar" and age<timedelta(seconds=30)):
                    self.current_cache.move_to_end(key)
                    result=deepcopy(hit[1]);result["sender"]=sender;return result
            result=await hass.async_add_executor_job(self.client.current,sender,now)
            self._put(self.current_cache,key,(now,deepcopy(result)),32)
            return result
    async def guide(self,hass,sender,now):
        key=sender.casefold()
        lock=self._lock("guide",key)
        async with lock:
            hit=self.guide_cache.get(key)
            if hit and now-hit[0]<timedelta(minutes=5):
                self.guide_cache.move_to_end(key)
                return deepcopy([p for p in hit[1] if datetime.fromisoformat(p["end"].replace("Z","+00:00"))>now])
            try:rows=await hass.async_add_executor_job(self.client.guide,sender,now)
            except Exception:rows=[]
            self._put(self.guide_cache,key,(now,deepcopy(rows)),16)
            return rows
    async def bundesliga(self,hass,now):
        lock=self._lock("bundesliga")
        async with lock:
            hit=self.bundesliga_cache
            if hit and now-hit[0]<timedelta(minutes=14):return deepcopy(hit[1])
            data=await hass.async_add_executor_job(self.client.bundesliga,now)
            self.bundesliga_cache=(now,deepcopy(data))
            return data
    async def directory(self,hass,now):
        lock=self._lock("directory")
        async with lock:
            await hass.async_add_executor_job(self.client.refresh_directory,now)
            return self.client.channels

def get_shared(hass):
    """The one EPG client of this Home Assistant instance."""
    from .api import EPGClient
    from .const import DOMAIN
    key=DOMAIN+"_shared_epg"
    if key not in hass.data:hass.data[key]=SharedEPG(EPGClient())
    return hass.data[key]
