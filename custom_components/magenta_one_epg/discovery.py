"""Only local legacy ADB advertisements; discovery never opens a connection."""
import ipaddress

def candidate(info):
    try:
        addr=ipaddress.IPv4Address(str(info.ip_address));port=int(info.port)
        if not addr.is_private or addr.is_loopback or addr.is_unspecified or addr.is_multicast or not 1<=port<=65535:return None
        if str(info.type).lower()!="_adb._tcp.local.":return None
        return str(addr),port
    except (ValueError,AttributeError,TypeError):return None
