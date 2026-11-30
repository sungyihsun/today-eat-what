# -*- coding: utf-8 -*-
"""
Places API budget guard. Python imports this automatically at start-up when scripts/places_guard is on
PYTHONPATH (the workflows that hold GOOGLE_PLACES_API_KEY set it). It patches urllib's opener so that EVERY
request to places.googleapis.com is counted by kind (text_search / details / photo / other) against the
monthly caps in limits.json BEFORE it is sent. Over the cap -> PlacesBudgetExceeded (a BaseException, so
scripts' `except Exception` handlers cannot swallow it) and the job stops, spending nothing more.

Counters live in a private Supabase Storage object `ops/places-usage-YYYY-MM.json`, merged by delta on flush
(re-read, add this run's calls, write back), so concurrent jobs lose at most a few counts. Fails CLOSED: if the
counter cannot be read (no Supabase credentials / network), Places calls are refused.
Set PLACES_GUARD_DISABLE=1 only for a deliberate one-off override.
"""
import atexit, json, os, re, sys, urllib.error, urllib.parse, urllib.request

_HERE = os.path.dirname(os.path.abspath(__file__))


class PlacesBudgetExceeded(BaseException):
    pass


def _month():
    from datetime import datetime
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m")
    except Exception:
        from datetime import timezone, timedelta
        return (datetime.now(timezone.utc) - timedelta(hours=8)).strftime("%Y-%m")


class _Guard:
    BUCKET = "ops"

    def __init__(self):
        self.limits = json.load(open(os.path.join(_HERE, "limits.json"), encoding="utf-8"))
        self.month = _month()
        self.base = None          # counts as read from storage at first use
        self.delta = {}           # this process' unflushed calls
        self.run_total = 0
        self.since_flush = 0
        self.sb = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
        self.key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or ""
        self.path = f"places-usage-{self.month}.json"
        atexit.register(self.flush)

    # --- storage -------------------------------------------------------
    def _req(self, method, url, data=None, headers=None):
        h = {"Authorization": f"Bearer {self.key}", "apikey": self.key}
        h.update(headers or {})
        r = urllib.request.Request(url, data=data, method=method, headers=h)
        # use the unpatched opener path: these are not Places hosts, so the patch ignores them
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, resp.read()

    def _read(self):
        if not self.sb or not self.key:
            raise PlacesBudgetExceeded("places guard: SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY missing, refusing to call the Places API")
        try:
            code, body = self._req("GET", f"{self.sb}/storage/v1/object/authenticated/{self.BUCKET}/{self.path}")
            return json.loads(body.decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (400, 404):  # no counter yet this month
                return {}
            raise PlacesBudgetExceeded(f"places guard: cannot read usage counter (HTTP {e.code}), refusing to call the Places API")
        except PlacesBudgetExceeded:
            raise
        except Exception as e:
            raise PlacesBudgetExceeded(f"places guard: cannot read usage counter ({type(e).__name__}), refusing to call the Places API")

    def _write(self, counts):
        body = json.dumps(counts, ensure_ascii=False).encode("utf-8")
        for attempt in (0, 1):
            try:
                self._req("POST", f"{self.sb}/storage/v1/object/{self.BUCKET}/{self.path}", body,
                          {"Content-Type": "application/json", "x-upsert": "true"})
                return True
            except urllib.error.HTTPError as e:
                if attempt == 0 and e.code in (400, 404):  # bucket missing: create it, retry once
                    try:
                        self._req("POST", f"{self.sb}/storage/v1/bucket", json.dumps({"id": self.BUCKET, "name": self.BUCKET, "public": False}).encode(),
                                  {"Content-Type": "application/json"})
                    except Exception:
                        pass
                    continue
                return False
            except Exception:
                return False
        return False

    def flush(self):
        if not self.delta:
            return
        try:
            cur = self._read()
        except PlacesBudgetExceeded:
            return
        for k, v in self.delta.items():
            cur[k] = int(cur.get(k, 0)) + v
        if self._write(cur):
            self.base = cur
            self.delta = {}
            self.since_flush = 0
        else:
            print("places guard: WARNING could not save usage counter", file=sys.stderr)

    # --- accounting ----------------------------------------------------
    def spend(self, kind):
        if self.base is None:
            self.base = self._read()
        cap = int(self.limits.get(kind, 0))
        used = int(self.base.get(kind, 0)) + self.delta.get(kind, 0)
        if used + 1 > cap:
            raise PlacesBudgetExceeded(f"places guard: monthly cap for '{kind}' reached ({used}/{cap}, month {self.month}); raise scripts/places_guard/limits.json only if you accept the cost")
        if self.run_total + 1 > int(self.limits.get("per_run", 600)):
            raise PlacesBudgetExceeded(f"places guard: per-run cap of {self.limits.get('per_run')} Places calls reached")
        self.delta[kind] = self.delta.get(kind, 0) + 1
        self.run_total += 1
        self.since_flush += 1
        if self.since_flush >= 25:
            self.flush()


def _kind(method, path):
    if path.endswith(":searchText"):
        return "text_search"
    if re.search(r"/photos/[^/]+/media$", path):
        return "photo"
    if re.match(r"^/v1/places/[^/:]+$", path):
        return "details"
    return "other"


_guard = None


def _install():
    global _guard
    if os.environ.get("PLACES_GUARD_DISABLE") == "1":
        return
    orig_open = urllib.request.OpenerDirector.open

    def guarded_open(self, fullurl, data=None, timeout=urllib.request.socket._GLOBAL_DEFAULT_TIMEOUT):
        global _guard
        url = fullurl.full_url if hasattr(fullurl, "full_url") else str(fullurl)
        p = urllib.parse.urlparse(url)
        if p.hostname == "places.googleapis.com":
            if _guard is None:
                _guard = _Guard()
            method = fullurl.get_method() if hasattr(fullurl, "get_method") else ("POST" if data else "GET")
            _guard.spend(_kind(method, p.path))
        return orig_open(self, fullurl, data, timeout)

    urllib.request.OpenerDirector.open = guarded_open


_install()
