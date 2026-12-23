"""Local, RSA-authorized ADB transport. No Home Assistant ADB entity required."""
from pathlib import Path
import hashlib
import re
import socket
import threading
import time
from datetime import datetime,timezone
from .api import parse_adb
from .apps import FOREGROUND_QUERY, foreground, MAGENTA_PACKAGE, app_media

STATUS_COMMAND = ("dumpsys power; echo __MAGENTA_MEDIA__; dumpsys media_session; "
    "echo __MAGENTA_VOLUME__; cmd media_session volume --stream 3 --get; "
    "echo __MAGENTA_AUDIO__; dumpsys audio; echo __MAGENTA_APP__; "+FOREGROUND_QUERY+
    "; echo __MAGENTA_UPTIME__; cat /proc/uptime")

# Same sections, but the bulky dumps are filtered on the receiver itself.
COMPACT_STATUS_COMMAND = ("dumpsys power | grep -E 'mWakefulness *=|Display Power: *state='; "
    "echo __MAGENTA_MEDIA__; dumpsys media_session; "
    "echo __MAGENTA_VOLUME__; cmd media_session volume --stream 3 --get; "
    "echo __MAGENTA_AUDIO__; dumpsys audio | grep -A 8 -E '^ *-? *STREAM_MUSIC *: *$'; "
    "echo __MAGENTA_APP__; "+FOREGROUND_QUERY+"; echo __MAGENTA_UPTIME__; cat /proc/uptime")
IDENTITY_COMMAND = ("getprop ro.serialno; getprop ro.boot.serialno; echo __MAC__; "
    "cat /sys/class/net/eth0/address /sys/class/net/wlan0/address 2>/dev/null")
WAKE_COMMAND = "input keyevent KEYCODE_WAKEUP"

class NotAuthorized(Exception):
    """The receiver answers, but debugging was not confirmed on the TV."""

def is_unreachable(exc):
    """Powered off, closed port or lost network, as opposed to a real fault."""
    from adb_shell.exceptions import AdbConnectionError,AdbTimeoutError,TcpTimeoutException
    return isinstance(exc,(OSError,AdbConnectionError,AdbTimeoutError,TcpTimeoutException))

def valid_serial(value):
    value=str(value or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9]{6,40}",value) or len(set(value))<3:return None
    return None if value.casefold() in ("unknown","0123456789abcdef","1234567890") else value

def parse_identity(reply):
    head,_,tail=str(reply or "").partition("__MAC__")
    serial=next((s for line in head.splitlines() if (s:=valid_serial(line))),None)
    macs=[m.lower() for m in re.findall(r"\b(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}\b",tail)]
    macs=[m for m in dict.fromkeys(macs) if m not in ("00:00:00:00:00:00","02:00:00:00:00:00","ff:ff:ff:ff:ff:ff")]
    return {"serial":serial,"macs":macs[:4]}

def default_key_id(host,port):
    return "adb-"+hashlib.sha256(f"{host}:{int(port)}".encode()).hexdigest()[:24]

def send_wol(macs,host):
    """Wake-on-LAN; receivers without support simply ignore the packet."""
    targets=("255.255.255.255",host.rsplit(".",1)[0]+".255",host)
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET,socket.SO_BROADCAST,1)
        for mac in macs:
            packet=b"\xff"*6+bytes.fromhex(mac.replace(":",""))*16
            for target in targets:
                try:sock.sendto(packet,(target,9))
                except OSError:pass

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
    def __init__(self,host,port,key_root,auth_timeout=5,key_id=None):
        self.host=host
        self.port=int(port)
        self.key_root=Path(key_root)
        self.auth_timeout=auth_timeout
        # The key belongs to the entry, not to the address: a new IP address
        # must not require another confirmation on the TV.
        self.key_id=key_id if re.fullmatch(r"adb-[0-9a-f]{24}",str(key_id or "")) else default_key_id(host,port)
        self._command=None
        self._device=None
        self._signer=None
        self._lock=threading.RLock()

    def _key(self):
        if self._signer is not None:return self._signer
        from adb_shell.auth.keygen import keygen
        from adb_shell.auth.sign_pythonrsa import PythonRSASigner
        self.key_root.mkdir(parents=True,exist_ok=True,mode=0o700)
        path=self.key_root/self.key_id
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
        from adb_shell.exceptions import DeviceAuthError
        device=AdbDeviceTcp(self.host,self.port,default_transport_timeout_s=8.)
        prompted=[]
        try:
            if not device.connect(rsa_keys=[self._key()],transport_timeout_s=4.,auth_timeout_s=self.auth_timeout,
                                  auth_callback=lambda _:prompted.append(True)):
                raise ConnectionError("ADB-Verbindung nicht bestätigt")
        except Exception as exc:
            try:device.close()
            except Exception:pass
            if prompted or isinstance(exc,DeviceAuthError):
                raise NotAuthorized("ADB-Freigabe am Fernseher fehlt") from exc
            raise
        self._device=device

    def shell(self,command,repeat=False):
        """Run a command. Only idempotent commands may be sent again."""
        with self._lock:
            for attempt in range(2 if repeat else 1):
                try:
                    self._connect()
                    return self._device.shell(command,transport_timeout_s=8.)
                except NotAuthorized:raise
                except Exception:
                    self.close()
                    if attempt or not repeat:raise

    def close(self):
        with self._lock:
            device=self._device
            self._device=None
            if device is not None:
                try:device.close()
                except Exception:pass

    @property
    def compact(self):return self._command==COMPACT_STATUS_COMMAND

    def probe(self):
        """Check for the MagentaTV app and return the receiver's identity."""
        try:
            reply=self.shell("pm path "+MAGENTA_PACKAGE)
            if not isinstance(reply,str) or "package:" not in reply:
                raise ValueError("MagentaTV-App nicht gefunden")
            return self.identity()
        finally:
            self.close()

    def identity(self):
        return parse_identity(self.shell(IDENTITY_COMMAND,repeat=True))

    def _choose_command(self):
        """Use the filtered query only if it reports the same as the full one."""
        full=self.shell(STATUS_COMMAND,repeat=True)
        expected=parse_status(full)
        self._command=STATUS_COMMAND
        try:
            reply=self.shell(COMPACT_STATUS_COMMAND)
            compact=parse_status(reply)
            fields=("is_volume_muted","volume_max","volume_min")
            markers=r"mWakefulness\s*=|Display Power:\s*state="
            if (all(compact.get(k)==expected.get(k) for k in fields)
                    and (compact["playback"]=="off")==(expected["playback"]=="off")
                    and bool(re.search(markers,reply.split("__MAGENTA_MEDIA__")[0]))
                        ==bool(re.search(markers,full.split("__MAGENTA_MEDIA__")[0]))):
                self._command=COMPACT_STATUS_COMMAND
        except Exception:
            self.close()
        return expected

    def status(self):
        # Reading is safe to repeat after a dropped session; key presses are not.
        with self._lock:
            if self._command is None:return self._choose_command()
            return parse_status(self.shell(self._command,repeat=True))

    def wake(self,macs=(),timeout=20):
        """Wake up via ADB, otherwise via Wake-on-LAN and a new connection."""
        try:
            self.shell(WAKE_COMMAND,repeat=True);return
        except NotAuthorized:raise
        except Exception as exc:last=exc
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            if macs:send_wol(macs,self.host)
            time.sleep(1)
            try:
                self.shell(WAKE_COMMAND);return
            except NotAuthorized:raise
            except Exception as exc:last=exc
        raise last
