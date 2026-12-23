"""Allowed Android remote keys; never accept arbitrary shell commands."""
KEYS={
 "HOME":"HOME","BACK":"BACK","MENU":"MENU","EPG":"GUIDE","GUIDE":"GUIDE",
 "UP":"DPAD_UP","DOWN":"DPAD_DOWN","LEFT":"DPAD_LEFT","RIGHT":"DPAD_RIGHT",
 "OK":"DPAD_CENTER","ENTER":"DPAD_CENTER","SELECT":"DPAD_CENTER",
 "DPAD_UP":"DPAD_UP","DPAD_DOWN":"DPAD_DOWN","DPAD_LEFT":"DPAD_LEFT",
 "DPAD_RIGHT":"DPAD_RIGHT","DPAD_CENTER":"DPAD_CENTER",
 "CHANNEL_UP":"CHANNEL_UP","CHANNEL_DOWN":"CHANNEL_DOWN",
 "VOLUME_UP":"VOLUME_UP","VOLUME_DOWN":"VOLUME_DOWN","MUTE":"VOLUME_MUTE",
 "VOLUME_MUTE":"VOLUME_MUTE","PLAY":"MEDIA_PLAY","PAUSE":"MEDIA_PAUSE",
 "PLAY_PAUSE":"MEDIA_PLAY_PAUSE","STOP":"MEDIA_STOP",
 "REWIND":"MEDIA_REWIND","FAST_FORWARD":"MEDIA_FAST_FORWARD",
 "NEXT":"MEDIA_NEXT","PREVIOUS":"MEDIA_PREVIOUS",
 "LIVE_TV":"TV","TV":"TV","INFO":"INFO","SETTINGS":"SETTINGS",
 "POWER":"POWER","WAKEUP":"WAKEUP","SLEEP":"SLEEP",
 "RED":"PROG_RED","GREEN":"PROG_GREEN","YELLOW":"PROG_YELLOW","BLUE":"PROG_BLUE",
 **{str(n):str(n) for n in range(10)},
}
KEYS.update({v:v for v in tuple(KEYS.values())})

def make_key_command(commands,repeats=1,delay=0.2,hold=0):
    if isinstance(commands,str):commands=[commands]
    names=[str(c).upper().removeprefix("KEYCODE_") for c in commands]
    if not names or len(names)>30 or any(k not in KEYS for k in names):
        raise ValueError("Unbekannte oder zu viele Fernbedienungstasten")
    repeats=int(repeats);delay=float(delay);hold=float(hold)
    if not 1<=repeats<=10 or not 0<=delay<=3 or not 0<=hold<=1:
        raise ValueError("Ungültige Wiederholung, Wartezeit oder Haltezeit")
    if len(names)*repeats>30 or len(names)*repeats*(delay+hold)>8:
        raise ValueError("Tastenfolge zu lang")
    # Android supports a standard long press, not arbitrary hold duration.
    prefix="input keyevent "+("--longpress " if hold>0 else "")
    return f"; sleep {delay:.3f}; ".join(prefix+"KEYCODE_"+KEYS[n] for n in names*repeats)
