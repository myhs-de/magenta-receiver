"""Only report persistent faults; clear repair issues when the device recovers."""
from datetime import datetime,timedelta,timezone

class HealthTracker:
    def __init__(self,delay=timedelta(minutes=5)):
        self.delay=delay;self.started={};self.active=set()
    def update(self,key,fault,now=None,delay=None):
        now=now or datetime.now(timezone.utc)
        if not fault:
            self.started.pop(key,None)
            self.active.discard(key)
            return False
        start=self.started.setdefault(key,now)
        if now-start>=(delay or self.delay):self.active.add(key);return True
        return None
