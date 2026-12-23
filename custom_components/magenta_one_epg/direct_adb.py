"""Local, RSA-authorized ADB transport. No Home Assistant ADB entity required."""
from pathlib import Path
import hashlib
import os
import re
import threading
from datetime import datetime,timezone
from .api import parse_adb
from .apps import FOREGROUND_QUERY, foreground, MAGENTA_PACKAGE, app_media

STATUS_COMMAND = ("dumpsys power; echo __MAGENTA_MEDIA__; dumpsys media_session; "
    "echo __MAGENTA_VOLUME__; cmd media_session volume --stream 3 --get; "
    "echo __MAGENTA_AUDIO__; dumpsys audio; echo __MAGENTA_APP__; "+FOREGROUND_QUERY+
    "; echo __MAGENTA_UPTIME__; cat /proc/uptime")

def parse_status(response):
    if not isinstance(response,str):
        raise ValueError("Keine ADB-Statusantwort")
    try:
        power,tail=response.split("__MAGENTA_MEDIA__",1)
        media,tail=tail.split("__MAGENTA_VOLUME__",1)
        volume,audio=tail.split("__MAGENTA_AUDIO__",1)
    except ValueError as exc:
        raise ValueError("Unvollständige ADB-Statusantwort") from exc
    audio,_,app_dump=audio.partition("__MAGENTA_APP__")
    app_dump,_,uptime=app_dump.partition("__MAGENTA_UPTIME__")
    uptime_match=re.match(r"\s*(\d{1,12}(?:\.\d{1,6})?)\s+",uptime)
    uptime_ms=int(float(uptime_match[1])*1000) if uptime_match else None
    package=foreground(app_dump)
    result=parse_adb(media)
    if package and package!=MAGENTA_PACKAGE:
        # A background Magenta session is not the foreground app.
        metadata=app_media(media,package,uptime_ms,datetime.now(timezone.utc))
        result={"sender":None,"titel":None,"playback":"idle",**metadata}
        result["app_metadaten_status"]=(
            "Titel verfügbar" if any(metadata.get(k) for k in ("app_title","app_series_title","app_episode_title"))
            else "Wiedergabe ohne Titel" if metadata.get("playback") in ("playing","paused","buffering")
            else "Keine eindeutige aktive Medien-Sitzung"
        )
    result["app_id"]=package or (MAGENTA_PACKAGE if result.get("sender") else None)
    wake=re.search(r"\bmWakefulness\s*=\s*(Awake|Asleep|Dozing|Dreaming)\b",power,re.I)
    screen=re.search(r"Display Power:\s*state=(ON|OFF)\b",power,re.I)
    if (wake and wake.group(1).lower() in ("asleep","dozing")) or (screen and screen.group(1).upper()=="OFF"):
        result={"sender":None,"titel":None,"playback":"off","app_id":None}
    result["connected"]=True
    match=re.search(r"volume is\s+(\d+)\s+in range\s*\[\s*(\d+)\s*\.\.\s*(\d+)\s*\]",volume,re.I)
    if match:
        value,low,high=map(int,match.groups())
        if low<=value<=high and high>low:
            result.update(volume_level=(value-low)/(high-low),volume_min=low,volume_max=high)
    stream=re.search(r"(?ms)^\s*-?\s*STREAM_MUSIC\s*:\s*\n(.*?)(?=^\s*-?\s*STREAM_[A-Z_]+\s*:|\Z)",audio)
    if stream:
        mute=re.search(r"\bMuted\s*:\s*(true|false)",stream.group(1),re.I)
        if mute: result["is_volume_muted"]=mute.group(1).lower()=="true"
    return result

def control_command(action, status, **kwargs):
    keys={"turn_on":"WAKEUP","turn_off":"SLEEP","volume_up":"VOLUME_UP","volume_down":"VOLUME_DOWN"}
    if action in keys: return "input keyevent KEYCODE_"+keys[action]
    if action=="volume_set":
        low,high=status.get("volume_min"),status.get("volume_max")
        if low is None or high is None: raise ValueError("Lautstärkebereich der Box nicht verfügbar")
        v=float(kwargs["volume_level"])
        if not 0<=v<=1: raise ValueError("Ungültige Lautstärke")
        return f"cmd media_session volume --stream 3 --set {round(low+(high-low)*v)}"
    if action=="volume_mute":
        current=status.get("is_volume_muted")
        if current is None: raise ValueError("Stummschaltzustand nicht auslesbar")
        return None if current==bool(kwargs["is_volume_muted"]) else "input keyevent KEYCODE_VOLUME_MUTE"
    raise ValueError("Unbekannter Befehl")

class DirectADB:
    """Serialize all TCP transactions and keep the private key only on the HA host."""
    def __init__(self,host,port,key_root,auth_timeout=5):
        self.host=host
        self.port=int(port)
        self.key_root=Path(key_root)
        self.auth_timeout=auth_timeout
        self._device=None
        self._signer=None
        self._lock=threading.RLock()

    def _key(self):
        if self._signer is not None:return self._signer
        from adb_shell.auth.keygen import keygen
        from adb_shell.auth.sign_pythonrsa import PythonRSASigner
        self.key_root.mkdir(parents=True,exist_ok=True,mode=0o700)
        path=self.key_root/("adb-"+hashlib.sha256(f"{self.host}:{self.port}".encode()).hexdigest()[:24])
        pub=Path(str(path)+".pub")
        if not path.exists() or not pub.exists():
            # A private parent directory protects key creation before chmod.
            keygen(str(path))
        path.chmod(0o600)
        pub.chmod(0o600)
        self._signer=PythonRSASigner(pub.read_text(),path.read_text())
        return self._signer

    def _connect(self):
        if self._device is not None:return
        from adb_shell.adb_device import AdbDeviceTcp
        device=AdbDeviceTcp(self.host,self.port,default_transport_timeout_s=8.)
        try:
            if not device.connect(rsa_keys=[self._key()],auth_timeout_s=self.auth_timeout):
                raise ConnectionError("ADB-Verbindung nicht bestätigt")
        except Exception:
            try:device.close()
            except Exception:pass
            raise
        self._device=device

    def shell(self,command):
        with self._lock:
            self._connect()
            try:
                return self._device.shell(command,transport_timeout_s=12.)
            except Exception:
                self.close()
                raise
    def close(self):
        with self._lock:
            device=self._device
            self._device=None
            if device is not None:
                try:device.close()
                except Exception:pass

    def probe(self):
        try:
            reply=self.shell("pm path de.telekom.magentatv.androidtv")
            if not isinstance(reply,str) or "package:" not in reply:
                raise ValueError("MagentaTV-App nicht gefunden")
        finally:
            self.close()

    def status(self):
        # Retry a read once after a dropped session; never replay a key press.
        try:return parse_status(self.shell(STATUS_COMMAND))
        except Exception:
            self.close()
            return parse_status(self.shell(STATUS_COMMAND))
