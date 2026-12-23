"""One-shot, read-only diagnostic for Android TV's Watch Next provider.

Never use watch history alone as the current playing title. This probe returns
only counts, freshness and positional agreement, not titles or account data.
"""
import re
import shlex
import math
from datetime import datetime, timezone
from .apps import PACKAGE_RE, MAGENTA_PACKAGE

_FIELDS="package_name:title:watch_next_type:last_engagement_time_utc_millis:last_playback_position_millis"

def probe_command(package):
    if not isinstance(package,str) or not re.fullmatch(PACKAGE_RE,package) or package==MAGENTA_PACKAGE:
        raise ValueError("Keine Streaming-App")
    where=shlex.quote("package_name='"+package+"' AND watch_next_type=0")
    return ("content query --uri content://android.media.tv/watch_next_program "
            "--projection "+_FIELDS+" --where "+where+
            " --sort 'last_engagement_time_utc_millis DESC' | head -n 21")

def probe_result(reply,package,position=None,now=None):
    if not isinstance(reply,str):
        return {"status":"Keine Antwort"}
    if re.search(r"SecurityException|Permission Denial|permission denied",reply,re.I):
        return {"status":"Zugriff verweigert"}
    if re.search(r"Error while accessing provider|Unknown URI|IllegalArgumentException|No content provider|Failed to find provider|Exception",reply,re.I):
        return {"status":"Anbieter nicht verfügbar"}
    rows=[line for line in reply.splitlines() if re.match(r"^Row:\s*\d+\s+",line)]
    if not rows:
        return {"status":"Keine Daten" if "No result found" in reply or not reply.strip() else "Antwort unbekannt"}
    now_ms=(now or datetime.now(timezone.utc)).timestamp()*1000
    fresh=matching=with_title=total=0
    for line in rows[:20]:
        fields=dict(re.findall(r"(?:^Row:\s*\d+\s+|, )("+_FIELDS.replace(":","|")+r")=(.*?)(?=, (?:"+_FIELDS.replace(":","|")+r")=|$)",line))
        if fields.get("package_name")!=package or fields.get("watch_next_type")!="0":continue
        total+=1
        if not fields.get("title","").strip() or fields["title"].strip().casefold()=="null":continue
        with_title+=1
        try:
            age=now_ms-int(fields["last_engagement_time_utc_millis"])
            candidate=int(fields["last_playback_position_millis"])/1000
        except (KeyError,ValueError,TypeError):continue
        if not 0<=age<=120000:continue
        fresh+=1
        if isinstance(position,(int,float)) and math.isfinite(position) and position>=0 and abs(position-candidate)<=90:
            matching+=1
    return {"status":"Daten vorhanden" if with_title else "Keine Titel",
            "rows":total,"titles":with_title,"recent_titles":fresh,
            "position_matches":matching,"truncated":len(rows)>20}
