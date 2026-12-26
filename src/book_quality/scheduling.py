"""Shared admission control for all books and chunks in one scan client."""
from contextlib import contextmanager
import threading
import time


class NodePool:
    def __init__(self, urls, limit, cooldown, adaptive=True, byte_limit=128 * 1024**2):
        self.byte_limit = byte_limit
        self.active_bytes = self.peak_bytes = 0
        self.urls, self.limit, self.cooldown = urls, limit, cooldown
        self.adaptive = adaptive
        self.changed = threading.Condition()
        self.turn = 0
        self.last = dict.fromkeys(urls, -1)
        self.until = dict.fromkeys(urls, 0.0)
        self.streak = dict.fromkeys(urls, 0)
        self.stats = {url: dict(requests=0, pages=0, errors=0, active=0, peak=0,
                                limit=limit, secondsPerPage=None, throttles=0) for url in urls}

    def acquire(self, exclude, forced=None, size=0):
        """Reserve only ready capacity. Probe recovered nodes before trusting old speeds."""
        if size > self.byte_limit:
            raise ValueError("Request exceeds in-flight byte limit")
        urls = [forced] if forced else self.urls
        with self.changed:
            while True:
                now = time.monotonic()
                ready = [u for u in urls if self.until[u] <= now]
                free = [u for u in ready if self.stats[u]["active"] < self.stats[u]["limit"]]
                if free and self.active_bytes + size <= self.byte_limit:
                    choices = [u for u in free if u not in exclude] or free
                    explore = self.adaptive and self.turn % 12 == 11

                    def rank(u):
                        node = self.stats[u]
                        # Probe the longest-idle node periodically, including with 3+ nodes.
                        if explore:
                            return self.last[u], node["active"]
                        speed = node["secondsPerPage"] if self.adaptive else 1
                        work = (node["active"] + 1) * (speed or 0.0)
                        return work, self.last[u]

                    url = min(choices, key=rank)
                    self.last[url] = self.turn
                    self.turn += 1
                    node = self.stats[url]
                    self.active_bytes += size
                    self.peak_bytes = max(self.peak_bytes, self.active_bytes)
                    node["active"] += 1
                    node["peak"] = max(node["active"], node["peak"])
                    return url
                waits = [self.until[u] - now for u in urls if self.until[u] > now]
                self.changed.wait(min(waits, default=None))

    def cooling(self, url):
        with self.changed:
            return self.until[url] > time.monotonic()

    def release(self, url, *, ok, pages, elapsed, congested=False, retry_after=0, size=0):
        with self.changed:
            node = self.stats[url]
            self.active_bytes -= size
            node["active"] -= 1
            now = time.monotonic()
            if ok:
                node["requests"] += 1
                node["pages"] += pages
                sample = max(0.0001, elapsed) / max(1, pages)
                old = node["secondsPerPage"]
                node["secondsPerPage"] = sample if old is None else old * .75 + sample * .25
                if self.until[url] <= now:
                    self.streak[url] += 1
                    if self.streak[url] >= max(3, node["limit"] * 2):
                        self.streak[url] = 0
                        node["limit"] = min(self.limit, node["limit"] + 1)
            else:
                node["errors"] += 1
                if congested:
                    self.streak[url] = 0
                    node["throttles"] += 1
                    if self.adaptive:
                        node["limit"] = max(1, node["limit"] // 2)
                    # Ordinary single-node backoff happens outside the reservation.
                    delay = retry_after or (self.cooldown if len(self.urls) > 1 else 0)
                    self.until[url] = max(self.until[url], now + delay)
                    node["secondsPerPage"] = None
            self.changed.notify_all()


class BatchWindow:
    """Bound concurrent input pages. Learn smaller future batches from large requests."""
    def __init__(self, pages, batch, adaptive=True):
        self.pages = pages
        self.maximum = self.size = min(batch, pages)
        self.adaptive = adaptive
        self.active = self.peak = self.successes = 0
        self.changed = threading.Condition()

    @contextmanager
    def reserve(self, count):
        if not 0 < count <= self.pages:
            raise ValueError("Batch exceeds pipeline capacity")
        with self.changed:
            self.changed.wait_for(lambda: self.active + count <= self.pages)
            self.active += count
            self.peak = max(self.peak, self.active)
        try:
            yield
        finally:
            with self.changed:
                self.active -= count
                self.changed.notify_all()

    def observe(self, count, byte_count, maximum_bytes, rejected=False):
        if not self.adaptive:
            return
        with self.changed:
            if rejected or byte_count > maximum_bytes * .8:
                self.size = min(self.size, max(1, count // 2))
                self.successes = 0
            elif count == self.size and byte_count < maximum_bytes * .5:
                self.successes += 1
                if self.successes >= 8:
                    self.size = min(self.maximum, self.size + 1)
                    self.successes = 0
