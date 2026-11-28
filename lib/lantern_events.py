"""A tiny publish/subscribe hub that feeds the UI's Server-Sent Events stream."""

import json
import queue
import threading


class Hub:
    def __init__(self):
        self._subs = set()
        self._lock = threading.Lock()

    def subscribe(self):
        q = queue.Queue(maxsize=512)
        with self._lock:
            self._subs.add(q)
        return q

    def unsubscribe(self, q):
        with self._lock:
            self._subs.discard(q)

    def publish(self, kind, data):
        msg = f"event: {kind}\ndata: {json.dumps(data)}\n\n".encode()
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(msg)
            except queue.Full:
                pass  # a stuck client misses events rather than stalling everyone

    def listeners(self):
        with self._lock:
            return len(self._subs)


hub = Hub()
