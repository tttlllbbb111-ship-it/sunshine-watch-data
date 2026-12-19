import hashlib, logging, time
from pathlib import Path
from urllib.parse import urlparse

import requests

from . import config

log = logging.getLogger("tracker.http")


class Polite:
    """requests wrapper: browser UA, per-host rate limit, retries with backoff."""

    def __init__(self, min_delay=None):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": config.USER_AGENT, "Accept": "*/*"})
        self.min_delay = config.MIN_DELAY if min_delay is None else min_delay
        self._last: dict[str, float] = {}
        self.stats = {"requests": 0, "bytes": 0, "retries": 0}

    def _wait(self, url):
        host = urlparse(url).netloc
        dt = time.time() - self._last.get(host, 0)
        if dt < self.min_delay:
            time.sleep(self.min_delay - dt)
        self._last[host] = time.time()

    def request(self, method, url, tries=4, stream=False, **kw):
        kw.setdefault("timeout", config.TIMEOUT)
        err = None
        for i in range(tries):
            self._wait(url)
            try:
                r = self.s.request(method, url, stream=stream, **kw)
                self.stats["requests"] += 1
                if r.status_code in (429, 500, 502, 503, 504):
                    err = f"HTTP {r.status_code}"
                    self.stats["retries"] += 1
                    time.sleep(2 ** (i + 1))
                    continue
                return r
            except requests.RequestException as e:  # network error
                err = repr(e)
                self.stats["retries"] += 1
                time.sleep(2 ** (i + 1))
        raise RuntimeError(f"{method} {url} failed after {tries} tries: {err}")

    def get(self, url, **kw):
        return self.request("GET", url, **kw)

    def get_json(self, url, **kw):
        r = self.get(url, **kw)
        if r.status_code != 200:
            raise RuntimeError(f"GET {url} -> HTTP {r.status_code}")
        self.stats["bytes"] += len(r.content)
        return r.json()

    def post_json(self, url, body, **kw):
        r = self.request("POST", url, json=body, **kw)
        if r.status_code != 200:
            raise RuntimeError(f"POST {url} -> HTTP {r.status_code}: {r.text[:200]}")
        self.stats["bytes"] += len(r.content)
        return r.json()

    def download(self, url, dest: Path, max_bytes=None):
        """Stream to dest. Returns (sha256, size, content_type). Raises on HTTP error."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        r = self.get(url, stream=True)
        if r.status_code != 200:
            raise RuntimeError(f"GET {url} -> HTTP {r.status_code}")
        h = hashlib.sha256()
        n = 0
        try:
            with open(tmp, "wb") as f:
                for chunk in r.iter_content(1 << 16):
                    f.write(chunk)
                    h.update(chunk)
                    n += len(chunk)
                    if max_bytes and n > max_bytes:
                        r.close()
                        raise RuntimeError(f"{url} exceeds max_bytes")
            tmp.replace(dest)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        self.stats["bytes"] += n
        return h.hexdigest(), n, r.headers.get("Content-Type")
