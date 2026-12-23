"""Look up public Google Play metadata by the installed package ID.

No credentials, account data, device identifiers or viewing history are sent.
Failures preserve verified built-in metadata and previously successful lookups.
"""
from datetime import datetime,timedelta,timezone
from html.parser import HTMLParser
from urllib.parse import urlencode,urlparse,parse_qs
from urllib.request import Request,build_opener,HTTPRedirectHandler
from urllib.error import HTTPError
import re,threading
from .apps import KNOWN,MAGENTA_PACKAGE,PACKAGE_RE,app_name
from .app_logos import app_logo

HOST="play.google.com"
ICON_HOSTS={"play-lh.googleusercontent.com","lh3.googleusercontent.com"}
MAX_HTML=2*1024*1024
SYSTEM_STORE="com.android.vending"

def valid_icon(value):
    if not isinstance(value,str) or not 1<=len(value)<=2500:return None
    try:
        p=urlparse(value)
        if p.scheme!="https" or p.hostname not in ICON_HOSTS or p.username or p.password or not p.path or p.port not in (None,443):return None
    except ValueError:return None
    return value

def valid_store_url(url,package):
    try:
        p=urlparse(url)
        return p.scheme=="https" and p.hostname==HOST and not p.username and not p.password and p.port in (None,443) and p.path.startswith("/store/apps/details") and parse_qs(p.query).get("id")==[package]
    except (ValueError,TypeError):
        return False

class SameListingRedirect(HTTPRedirectHandler):
    def __init__(self,package):self.package=package
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        if not valid_store_url(newurl,self.package):
            raise HTTPError(req.full_url,code,"Google Play redirected outside the app listing",headers,fp)
        return super().redirect_request(req,fp,code,msg,headers,newurl)

class Metadata(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.values={};self.in_title=False;self.title="";self.icon=None
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if tag=="meta":
            key=a.get("property") or a.get("name") or a.get("itemprop")
            if key and a.get("content"):self.values.setdefault(key.lower(),a["content"])
        elif tag=="title":self.in_title=True
        elif tag=="link" and "canonical" in (a.get("rel") or "").lower().split() and a.get("href"):
            self.values.setdefault("canonical",a["href"])
        elif tag=="img" and (a.get("alt") or "").strip().casefold() in ("icon image","bild für symbol","app icon"):
            if not self.icon:self.icon=valid_icon(a.get("src"))
    def handle_endtag(self,tag):
        if tag=="title":self.in_title=False
    def handle_data(self,data):
        if self.in_title and len(self.title)<512:self.title+=data

def clean_title(title):
    title=" ".join(str(title or "").split())
    title=re.sub(r"\s*[-–—]\s*(?:Apps? (?:on|bei|su|sur|en|in) Google Play|Google Play)\s*$","",title,flags=re.I).strip()
    if not title or len(title)>150 or title.casefold() in ("google play","apps","not found","error","fehler"):return None
    if re.search(r"(?:requested url|page not found|page not available|seite nicht gefunden|seite nicht verfügbar)",title,re.I):return None
    return title

def parse_listing(html,package,page_url):
    if not valid_store_url(page_url,package):return {}
    parser=Metadata()
    parser.feed(html)
    for field in ("canonical","og:url"):
        if parser.values.get(field) and not valid_store_url(parser.values[field],package):
            return {}
    title=clean_title(parser.values.get("og:title") or parser.title or parser.values.get("name"))
    icon=valid_icon(parser.values.get("og:image")) or valid_icon(parser.values.get("image")) or parser.icon
    if not title:return {}
    return {k:v for k,v in (("name",title),("logo",icon)) if v}

def fetch_listing(package):
    url="https://"+HOST+"/store/apps/details?"+urlencode({"id":package,"hl":"de","gl":"DE"})
    request=Request(url,headers={"User-Agent":"Mozilla/5.0","Accept":"text/html","Accept-Language":"de-DE,de;q=0.9,en;q=0.5"})
    with build_opener(SameListingRedirect(package)).open(request,timeout=5) as reply:
        if not valid_store_url(reply.geturl(),package):return {}
        if "text/html" not in reply.headers.get("Content-Type","").lower():return {}
        html=reply.read(MAX_HTML).decode("utf-8",errors="replace")
        return parse_listing(html,package,reply.geturl())

def fallback_logo(package,metadata=None):
    metadata=metadata or {}
    filename=metadata.get("cached_icon")
    if isinstance(filename,str) and re.fullmatch(r"[0-9a-f]{24}-(?:play|box)-[0-9a-f]{16}\.(?:png|jpg|webp|ico)",filename):
        return "/magenta_one_epg_assets/apps/"+filename
    return valid_icon(metadata.get("logo")) or app_logo(package)

def catalog_name(package,metadata=None):
    # Known service names deliberately stay short. Newly discovered apps use
    # the actual store name, rather than guessing a name from Java package IDs.
    return KNOWN.get(package) or (metadata or {}).get("name") or app_name(package)

def catalog_options(raw,metadata=None):
    metadata=metadata or {}
    result={}
    for old_label,row in sorted(raw.items(),key=lambda item:item[1]["package"]):
        package=row["package"]
        info=metadata.get(package,{})
        label=catalog_name(package,info) or old_label
        base=label
        n=2
        while label in result:
            label=f"{base} ({n})";n+=1
        result[label]={**row,"logo":fallback_logo(package,info),"legacy_label":old_label}
    return dict(sorted(result.items(),key=lambda item:(item[1]["package"]!=MAGENTA_PACKAGE,item[0].casefold())))

class PlayCatalog:
    def __init__(self,fetch=None):
        self.fetch=fetch or fetch_listing
        self.cache={};self.lock=threading.Lock()
    def lookup(self,package):
        if not isinstance(package,str) or not re.fullmatch(PACKAGE_RE,package) or package==SYSTEM_STORE:
            return {}
        # The One's built-in Magenta package is not a public store listing.
        # Use the official public Android TV app with the same brand.
        store_package="de.telekom.magentatv.tv" if package==MAGENTA_PACKAGE else package
        now=datetime.now(timezone.utc)
        with self.lock:
            old=self.cache.get(package)
            if old and now<old[0]:return dict(old[1])
        try:info=self.fetch(store_package) or {}
        except Exception:info={}
        if not isinstance(info,dict):info={}
        info={k:v for k,v in (("name",clean_title(info.get("name"))),("logo",valid_icon(info.get("logo")))) if v}
        # An incomplete or failed page must not erase the last valid icon/name.
        last=old[1] if old else {}
        merged={**last,**info}
        lifetime=timedelta(days=7) if info.get("name") and info.get("logo") else timedelta(hours=6)
        with self.lock:
            self.cache[package]=(now+lifetime,merged)
            if len(self.cache)>250:self.cache.pop(next(iter(self.cache)))
        return dict(merged)
