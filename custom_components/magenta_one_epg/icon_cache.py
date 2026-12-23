"""Bounded on-disk app artwork cache; only trusted Play URLs and own APK icons."""
import base64
import hashlib
import os
from pathlib import Path
import re
import shlex
import threading
import time
from urllib.request import Request, build_opener, HTTPRedirectHandler
from .apps import PACKAGE_RE
from .app_logos import app_logo
from .play_catalog import valid_icon

MAX_IMAGE=1024*1024
ASSET_BASE="/magenta_one_epg_assets"
PLAY_STORE_ICON=app_logo("com.android.vending")

def image_extension(data):
    if not isinstance(data,bytes) or not 16<=len(data)<=MAX_IMAGE:return None
    if data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16]==b"IHDR":return "png"
    if data.startswith(b"\xff\xd8\xff"):return "jpg"
    if data[:4]==b"RIFF" and data[8:12]==b"WEBP":return "webp"
    if data[:4]==b"\x00\x00\x01\x00":return "ico"
    return None

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None

def download_image(url):
    if not (valid_icon(url) or url==PLAY_STORE_ICON):return None
    request=Request(url,headers={"User-Agent":"Mozilla/5.0","Accept":"image/*"})
    with build_opener(NoRedirect()).open(request,timeout=5) as response:
        if not response.headers.get("Content-Type","").lower().startswith("image/"):return None
        data=response.read(MAX_IMAGE+1)
    return data if image_extension(data) else None

class IconCache:
    def __init__(self,root,fetch=download_image):
        self.root=Path(root);self.fetch=fetch;self.lock=threading.RLock()
    def prepare(self):self.root.mkdir(parents=True,exist_ok=True)
    @staticmethod
    def prefix(package):
        if not isinstance(package,str) or not re.fullmatch(PACKAGE_RE,package):raise ValueError("Ungültiges App-Paket")
        return hashlib.sha256(package.encode()).hexdigest()[:24]+"-"
    def _existing(self,package,kind=None):
        prefix=self.prefix(package)
        files=sorted(self.root.glob(prefix+(kind or "*")+"-*.*"),key=lambda p:p.stat().st_mtime,reverse=True)
        for path in files:
            if path.is_file() and not path.is_symlink() and path.stat().st_size<=MAX_IMAGE:
                if image_extension(path.read_bytes())==path.suffix[1:]:return path
        return None
    def _save(self,package,kind,data):
        ext=image_extension(data)
        if not ext:return None
        self.prepare()
        name=self.prefix(package)+kind+"-"+hashlib.sha256(data).hexdigest()[:16]+"."+ext
        path=self.root/name
        tmp=path.with_suffix(".tmp")
        tmp.write_bytes(data);os.replace(tmp,path)
        # Keep only one successful version per source and package.
        for old in self.root.glob(self.prefix(package)+kind+"-*.*"):
            if old!=path:old.unlink(missing_ok=True)
        # Bound the total cache; no more than 256 image files.
        files=sorted((p for p in self.root.iterdir() if p.is_file()),key=lambda p:p.stat().st_mtime,reverse=True)
        for old in files[256:]:old.unlink(missing_ok=True)
        return path
    def resolve(self,package,url=None,local_fetch=None):
        """Return local icon filename + provenance. Keep cached Play icon on failure."""
        try:
            with self.lock:
                self.prepare()
                cached=self._existing(package,"play")
                if cached and time.time()-cached.stat().st_mtime<7*86400:
                    return cached.name,"Google Play"
            # Network fetches are not under the shared cache lock.
            if url and (valid_icon(url) or url==PLAY_STORE_ICON):
                try:
                    data=self.fetch(url)
                    if data:
                        with self.lock:path=self._save(package,"play",data)
                        if path:return path.name,"Google Play"
                except Exception:pass
            with self.lock:
                cached=self._existing(package,"play")
                if cached:return cached.name,"Google Play (Cache)"
                cached=self._existing(package,"box")
                if cached:return cached.name,"MagentaTV One (APK)"
            if local_fetch:
                try:
                    data=local_fetch(package)
                    if data:
                        with self.lock:path=self._save(package,"box",data)
                        if path:return path.name,"MagentaTV One (APK)"
                except Exception:pass
        except (OSError,ValueError):pass
        return None,None
    def read(self,name):
        if not isinstance(name,str) or not re.fullmatch(r"[0-9a-f]{24}-(?:play|box)-[0-9a-f]{16}\.(?:png|jpg|webp|ico)",name):return None,None
        try:
            path=self.root/name
            if path.is_symlink() or path.stat().st_size>MAX_IMAGE:return None,None
            data=path.read_bytes();ext=image_extension(data)
            return (data,{"png":"image/png","jpg":"image/jpeg","webp":"image/webp","ico":"image/x-icon"}[ext]) if ext else (None,None)
        except OSError:return None,None

def apk_icon(shell,package):
    """Best effort: read a conventional, unambiguous raster launcher icon
    from the installed app's own APK. No full APK copy, no root, no UI changes.
    Adaptive/vector-only or obfuscated resource names remain unsupported.
    """
    if not isinstance(package,str) or not re.fullmatch(PACKAGE_RE,package):return None
    raw=shell("pm path "+shlex.quote(package))
    if not isinstance(raw,str):return None
    paths=[line[8:] for line in raw.splitlines() if line.startswith("package:") and line.endswith(".apk")]
    base=[path for path in paths if path.endswith("/base.apk")]
    paths=base or paths
    if len(paths)!=1 or not re.fullmatch(r"/(?:data|system|product|vendor|system_ext|odm)/[A-Za-z0-9_=+./~-]+\.apk",paths[0]) or ".." in paths[0].split("/"):return None
    apk=shlex.quote(paths[0])
    listing=shell("unzip -l "+apk+" | grep -E 'res/(mipmap|drawable)[^ ]*/(ic_launcher|app_icon)\\.png$' | head -n 65")
    if not isinstance(listing,str) or len(listing)>20000:return None
    matches=[]
    for line in listing.splitlines():
        m=re.search(r"^\s*(\d+)\s+.*?\s+(res/(?:mipmap|drawable)[A-Za-z0-9_-]*/(?:ic_launcher|app_icon)\.png)$",line)
        if m and 0<int(m[1])<=MAX_IMAGE:matches.append(m[2])
    if not matches or len(matches)>64:return None
    if len({p.rsplit("/",1)[1] for p in matches})!=1:return None
    density={"xxxhdpi":5,"xxhdpi":4,"xhdpi":3,"hdpi":2,"mdpi":1}
    def rank(p):
        return max((v for k,v in density.items() if k in p.split("/")[1].split("-")),default=0)
    ordered=sorted(set(matches),key=rank,reverse=True)
    if len(ordered)>1 and rank(ordered[0])==rank(ordered[1]):return None
    result=shell("unzip -p "+apk+" "+shlex.quote(ordered[0])+" | head -c "+str(MAX_IMAGE+1)+" | base64")
    if not isinstance(result,str) or len(result)>2*MAX_IMAGE:return None
    try:data=base64.b64decode("".join(result.split()),validate=True)
    except (ValueError,TypeError):return None
    return data if image_extension(data)=="png" else None
