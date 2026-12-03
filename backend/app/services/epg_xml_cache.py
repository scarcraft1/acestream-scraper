"""Short-lived reuse of the guide built by GET /api/v1/epg/xml."""
import threading
import time


class RecentXml:
    """The last guide built by GET /xml, reused for a short while.

    IPTV Simple asks for the guide twice in a row on every reload. Building it
    loads every programme of the window through the ORM, which on a small box
    is a large, lasting step in the process size; the second build is pure cost.
    """

    TTL_SECONDS = 120.0

    def __init__(self):
        self.lock = threading.Lock()
        self._entry = None
        self._generation = 0

    def get(self, key):
        entry = self._entry
        if entry is None:
            return None
        built_at, entry_key, content = entry
        if entry_key != key or time.monotonic() - built_at > self.TTL_SECONDS:
            return None
        return content

    def put(self, key, content):
        self._generation += 1
        self._entry = (time.monotonic(), key, content)
        # Nothing asks for the guide between Kodi reloads (30 min), so an
        # expired entry has to let go by itself or the idle process keeps it.
        # The timer holds only the generation, never the guide.
        timer = threading.Timer(self.TTL_SECONDS, self._expire, args=(self._generation,))
        timer.daemon = True
        timer.start()

    def _expire(self, generation):
        if self._generation == generation:
            self._entry = None

    def clear(self):
        self._entry = None


recent_xml = RecentXml()
