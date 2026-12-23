"""Only local legacy ADB advertisements; discovery never opens a connection."""
import ipaddress
import re
from .direct_adb import valid_serial

def candidate(info):
    try:
        addr=ipaddress.IPv4Address(str(info.ip_address));port=int(info.port)
        if not addr.is_private or addr.is_loopback or addr.is_unspecified or addr.is_multicast or not 1<=port<=65535:return None
        if str(info.type).lower()!="_adb._tcp.local.":return None
        return str(addr),port
    except (ValueError,AttributeError,TypeError):return None

def discovered_serial(info):
    """Android announces classic ADB as adb-<serial>._adb._tcp.local."""
    match=re.match(r"adb-([A-Za-z0-9]+)(?:-[A-Za-z0-9]+)?\._adb\._tcp\.",str(getattr(info,"name","")))
    return valid_serial(match[1]) if match else None
