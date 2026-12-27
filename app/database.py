from __future__ import annotations
import os
import json
import threading
from typing import Optional, Dict, Any, List, Tuple
from datetime import datetime, timezone
from pathlib import Path
from app.config import settings

def utc_now():
    return datetime.now(timezone.utc)

class Predicate:
    def __init__(self, func):
        self.func = func

    def __call__(self, obj):
        try:
            return bool(self.func(obj))
        except Exception:
            return False

    def __and__(self, other):
        return Predicate(lambda obj: self(obj) and other(obj))

    def __or__(self, other):
        return Predicate(lambda obj: self(obj) or other(obj))

    def __invert__(self):
        return Predicate(lambda obj: not self(obj))

class OrderSpec:
    def __init__(self, field_name: str, is_desc: bool = False):
        self.field_name = field_name
        self.is_desc = is_desc

def desc(field_or_spec):
    if isinstance(field_or_spec, OrderSpec):
        field_or_spec.is_desc = True
        return field_or_spec
    if hasattr(field_or_spec, "name"):
        return OrderSpec(field_or_spec.name, is_desc=True)
    if isinstance(field_or_spec, str):
        return OrderSpec(field_or_spec, is_desc=True)
    return field_or_spec

def asc(field_or_spec):
    if isinstance(field_or_spec, OrderSpec):
        field_or_spec.is_desc = False
        return field_or_spec
    if hasattr(field_or_spec, "name"):
        return OrderSpec(field_or_spec.name, is_desc=False)
    if isinstance(field_or_spec, str):
        return OrderSpec(field_or_spec, is_desc=False)
    return field_or_spec

class Field:
    def __init__(self, name: str = "", default=None, default_factory=None, primary_key: bool = False):
        self.name = name
        self.default = default
        self.default_factory = default_factory
        self.primary_key = primary_key

    def __eq__(self, other):
        if other is None:
            return Predicate(lambda obj: getattr(obj, self.name, None) is None)
        return Predicate(lambda obj: getattr(obj, self.name, None) == other)

    def __ne__(self, other):
        if other is None:
            return Predicate(lambda obj: getattr(obj, self.name, None) is not None)
        return Predicate(lambda obj: getattr(obj, self.name, None) != other)

    def __gt__(self, other):
        return Predicate(lambda obj: (getattr(obj, self.name, None) or 0) > other)

    def __lt__(self, other):
        return Predicate(lambda obj: (getattr(obj, self.name, None) or 0) < other)

    def __ge__(self, other):
        return Predicate(lambda obj: (getattr(obj, self.name, None) or 0) >= other)

    def __le__(self, other):
        return Predicate(lambda obj: (getattr(obj, self.name, None) or 0) <= other)

    def ilike(self, pattern: str):
        clean = str(pattern).lower().replace("%", "")
        return Predicate(lambda obj: clean in str(getattr(obj, self.name, "") or "").lower())

    def like(self, pattern: str):
        clean = str(pattern).replace("%", "")
        return Predicate(lambda obj: clean in str(getattr(obj, self.name, "") or ""))

    def in_(self, collection):
        col_set = set(collection)
        return Predicate(lambda obj: getattr(obj, self.name, None) in col_set)

    def desc(self):
        return OrderSpec(self.name, is_desc=True)

    def asc(self):
        return OrderSpec(self.name, is_desc=False)

def Column(*args, **kwargs):
    default = kwargs.get("default")
    default_factory = None
    if callable(default):
        default_factory = default
        default = None
    primary_key = kwargs.get("primary_key", False)
    return Field(default=default, default_factory=default_factory, primary_key=primary_key)

class Integer: pass
class String:
    def __init__(self, *args, **kwargs): pass
class Boolean: pass
class DateTime: pass
class Text: pass
class Float: pass
class ForeignKey:
    def __init__(self, *args, **kwargs): pass

class Relationship:
    def __init__(self, target_model_name: str, back_populates: str = "", cascade: str = ""):
        self.target_model_name = target_model_name
        self.back_populates = back_populates

def relationship(*args, **kwargs):
    target = args[0] if args else kwargs.get("argument")
    return Relationship(target, back_populates=kwargs.get("back_populates", ""))

_REGISTERED_MODELS = {}

class ModelMeta(type):
    def __new__(mcs, name, bases, namespace):
        fields = {}
        for k, v in list(namespace.items()):
            if isinstance(v, Field):
                v.name = k
                fields[k] = v
        namespace["_fields"] = fields
        if "__tablename__" not in namespace:
            namespace["__tablename__"] = name.lower() + "s"
        cls = super().__new__(mcs, name, bases, namespace)
        _REGISTERED_MODELS[namespace["__tablename__"]] = cls
        return cls

class MetaDataDummy:
    def create_all(self, bind=None):
        get_json_db().load()

class BaseModel(metaclass=ModelMeta):
    metadata = MetaDataDummy()

    def __init__(self, **kwargs):
        for k, field in self._fields.items():
            if k in kwargs:
                setattr(self, k, kwargs[k])
            elif field.default_factory:
                setattr(self, k, field.default_factory())
            else:
                setattr(self, k, field.default)
        for k, v in kwargs.items():
            if k not in self._fields:
                setattr(self, k, v)

    def to_dict(self):
        d = {}
        for k in self._fields:
            val = getattr(self, k, None)
            if isinstance(val, datetime):
                d[k] = val.isoformat()
            else:
                d[k] = val
        return d

    @classmethod
    def from_dict(cls, data):
        obj = cls()
        for k, v in data.items():
            field = cls._fields.get(k)
            if v is not None and ('time' in k.lower() or 'at' in k.lower()):
                try:
                    setattr(obj, k, datetime.fromisoformat(str(v).replace('Z', '+00:00')))
                    continue
                except Exception:
                    pass
            setattr(obj, k, v)
        return obj

    def __repr__(self):
        pk = getattr(self, "id", getattr(self, "key", None))
        return f"<{self.__class__.__name__} id={pk}>"

Base = BaseModel

class JsonDatabase:
    def __init__(self, filepath=None):
        self.filepath = filepath or getattr(settings, "DATABASE_FILE", "films_over_web.json")
        self.lock = threading.RLock()
        self.collections = {
            "users": [],
            "drive_folders": [],
            "movies": [],
            "series": [],
            "episodes": [],
            "system_settings": [],
            "watch_progress": [],
            "tv_login_codes": [],
            "movie_share_pins": []
        }
        self._last_mtime = None
        self._cloud_disabled = False
        self._cloud_failure_count = 0
        self._cloud_cooldown_until = 0.0
        self._cloud_sync_in_progress = False
        self._cloud_sync_timer = None
        self._cloud_dirty = False
        self._has_local_writes = False
        self._last_cloud_sync_at = None
        self._last_cloud_error = None
        self._last_cloud_payload_kb = None

        # Load local database immediately (takes <5ms, never blocks startup)
        self.load()

        # Non-blocking background fetch if cloud is configured
        if self._can_use_cloud():
            self.fetch_and_apply_cloud_snapshot()

    def _seed_persistent_disk_if_needed(self):
        if not os.path.exists(self.filepath):
            base_seed = getattr(settings, "BASE_DIR", Path(".")) / "films_over_web.json"
            if os.path.exists(base_seed) and os.path.abspath(self.filepath) != os.path.abspath(base_seed):
                try:
                    import shutil
                    os.makedirs(os.path.dirname(os.path.abspath(self.filepath)), exist_ok=True)
                    shutil.copyfile(base_seed, self.filepath)
                    print(f"[JSON_DB] Seeded persistent database to {self.filepath}")
                except Exception as e:
                    print(f"[JSON_DB] Warning seeding persistent database: {e}")

    def _get_cloud_env(self) -> dict:
        def _clean(name: str) -> str:
            val = (os.getenv(name) or "").strip()
            if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
                val = val[1:-1].strip()
            return val

        cf_db_secret = _clean("CLOUDFLARE_DB_SECRET")
        cf_db_url = _clean("CLOUDFLARE_DB_URL")
        if not cf_db_url and cf_db_secret:
            cf_db_url = _clean("CLOUDFLARE_WORKER_URL")
        if cf_db_url:
            cf_db_url = cf_db_url.rstrip("/")
            if not cf_db_url.endswith("/db"):
                cf_db_url = f"{cf_db_url}/db"

        return {
            "cf_db_url": cf_db_url,
            "cf_db_secret": cf_db_secret,
            "upstash_url": _clean("UPSTASH_REDIS_REST_URL"),
            "upstash_token": _clean("UPSTASH_REDIS_REST_TOKEN"),
            "jsonbin_id": _clean("JSONBIN_BIN_ID"),
            "jsonbin_key": _clean("JSONBIN_API_KEY"),
        }

    def _is_cloud_configured(self) -> bool:
        cfg = self._get_cloud_env()
        return bool(
            (cfg["cf_db_url"] and cfg["cf_db_secret"])
            or (cfg["upstash_url"] and cfg["upstash_token"])
            or (cfg["jsonbin_id"] and cfg["jsonbin_key"])
        )

    def _can_use_cloud(self) -> bool:
        if self._cloud_disabled:
            return False
        import time
        if time.time() < self._cloud_cooldown_until:
            return False
        return self._is_cloud_configured()

    def _fetch_from_cloud(self) -> Optional[dict]:
        """Fetches the latest database JSON from cloud storage (Cloudflare KV, Upstash Redis, or JSONBin) if configured."""
        if not self._can_use_cloud():
            return None

        import time
        browser_ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 FilmsOverWeb/1.0"
        cfg = self._get_cloud_env()

        cf_db_url = cfg["cf_db_url"]
        cf_db_secret = cfg["cf_db_secret"]
        if cf_db_url and cf_db_secret:
            try:
                import urllib.request
                req = urllib.request.Request(
                    cf_db_url,
                    headers={
                        "X-DB-Secret": cf_db_secret,
                        "User-Agent": browser_ua
                    }
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                    record = res.get("record")
                    self._cloud_failure_count = 0
                    self._last_cloud_error = None
                    if record and isinstance(record, dict):
                        print("[JSON_DB] Successfully loaded database from Cloudflare KV!")
                        return record
                    print("[JSON_DB] Cloudflare KV is empty (not initialized yet). Keeping local database.")
                    return None
            except urllib.error.HTTPError as e:
                err_body = ""
                try:
                    err_body = e.read().decode("utf-8", errors="replace").strip()
                except Exception:
                    pass
                if e.code in (401, 403):
                    self._cloud_disabled = True
                    self._last_cloud_error = f"Cloudflare KV GET HTTP {e.code}: {err_body or e.reason}"
                    print(f"[JSON_DB] Cloudflare KV credentials rejected (HTTP {e.code}: {err_body}). Cloud sync disabled.")
                    return None
                elif e.code == 429:
                    self._cloud_cooldown_until = time.time() + 600
                    self._last_cloud_error = f"Cloudflare KV GET HTTP 429 rate limit: {err_body}"
                    print("[JSON_DB] Cloudflare KV rate limit reached (HTTP 429). Pausing cloud sync for 10 minutes.")
                    return None
                else:
                    self._cloud_failure_count += 1
                    self._last_cloud_error = f"Cloudflare KV GET HTTP {e.code}: {err_body or e.reason}"
                    print(f"[JSON_DB] Cloud fetch error from Cloudflare KV: HTTP {e.code} {err_body}")
            except Exception as e:
                self._cloud_failure_count += 1
                self._last_cloud_error = f"Cloudflare KV GET error: {e}"
                print(f"[JSON_DB] Cloud fetch error from Cloudflare KV: {e}")

        upstash_url = cfg["upstash_url"]
        upstash_token = cfg["upstash_token"]
        if upstash_url and upstash_token:
            try:
                import urllib.request
                req = urllib.request.Request(
                    f"{upstash_url.rstrip('/')}/get/films_over_web_db",
                    headers={
                        "Authorization": f"Bearer {upstash_token}",
                        "User-Agent": browser_ua
                    }
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                    val = res.get("result")
                    if val:
                        self._cloud_failure_count = 0
                        self._last_cloud_error = None
                        return json.loads(val) if isinstance(val, str) else val
            except urllib.error.HTTPError as e:
                err_body = ""
                try:
                    err_body = e.read().decode("utf-8", errors="replace").strip()
                except Exception:
                    pass
                if e.code in (401, 403):
                    self._cloud_disabled = True
                    self._last_cloud_error = f"Upstash HTTP {e.code}: {err_body or e.reason}"
                    print(f"[JSON_DB] Upstash credentials rejected (HTTP {e.code}). Cloud sync disabled. Running on local JSON.")
                    return None
                else:
                    self._cloud_failure_count += 1
                    self._last_cloud_error = f"Upstash HTTP {e.code}: {err_body or e.reason}"
            except Exception as e:
                self._cloud_failure_count += 1
                self._last_cloud_error = f"Upstash fetch error: {e}"
                print(f"[JSON_DB] Cloud fetch error from Upstash: {e}")

        jsonbin_id = cfg["jsonbin_id"]
        jsonbin_key = cfg["jsonbin_key"]
        if jsonbin_id and jsonbin_key and not self._cloud_disabled:
            for key_header in ["X-Master-Key", "X-Access-Key"]:
                try:
                    import urllib.request
                    req = urllib.request.Request(
                        f"https://api.jsonbin.io/v3/b/{jsonbin_id}/latest",
                        headers={
                            key_header: jsonbin_key,
                            "User-Agent": browser_ua
                        }
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        res = json.loads(resp.read().decode("utf-8"))
                        record = res.get("record")
                        if record and isinstance(record, dict):
                            self._cloud_failure_count = 0
                            self._last_cloud_error = None
                            print(f"[JSON_DB] Successfully loaded database from JSONBin using {key_header}!")
                            return record
                except urllib.error.HTTPError as e:
                    err_body = ""
                    try:
                        err_body = e.read().decode("utf-8", errors="replace").strip()
                    except Exception:
                        pass
                    if e.code in (401, 403) and key_header == "X-Master-Key":
                        continue
                    if e.code in (401, 403):
                        self._cloud_disabled = True
                        self._last_cloud_error = f"JSONBin GET HTTP {e.code}: {err_body or e.reason}"
                        print(f"[JSON_DB] JSONBin credentials rejected (HTTP {e.code}: {err_body}). Cloud sync disabled permanently for this process. Running on local JSON.")
                        return None
                    elif e.code == 429:
                        self._cloud_cooldown_until = time.time() + 600
                        self._last_cloud_error = f"JSONBin GET HTTP 429 rate limit: {err_body}"
                        print("[JSON_DB] JSONBin rate limit reached (HTTP 429). Pausing cloud sync for 10 minutes.")
                        return None
                    else:
                        self._cloud_failure_count += 1
                        self._last_cloud_error = f"JSONBin GET HTTP {e.code}: {err_body or e.reason}"
                        print(f"[JSON_DB] Cloud fetch error from JSONBin ({key_header}): HTTP {e.code} {err_body}")
                        break
                except Exception as e:
                    self._cloud_failure_count += 1
                    self._last_cloud_error = f"JSONBin GET error: {e}"
                    print(f"[JSON_DB] Cloud fetch error from JSONBin: {e}")
                    break

        if self._cloud_failure_count >= 3:
            self._cloud_cooldown_until = time.time() + 600
            print("[JSON_DB] Cloud provider unreachable after 3 attempts. Pausing cloud sync for 10 minutes.")

        return None

    def fetch_and_apply_cloud_snapshot(self):
        """Asynchronously pulls latest cloud DB snapshot on startup without blocking server boot."""
        if not self._can_use_cloud():
            return

        def _worker():
            try:
                cloud_data = self._fetch_from_cloud()
                if cloud_data and isinstance(cloud_data, dict):
                    has_tables = any(k in cloud_data for k in ["users", "movies", "drive_folders", "movie_share_pins"])
                    if has_tables:
                        with self.lock:
                            if self._has_local_writes:
                                print("[JSON_DB] Skipping startup cloud overwrite because local writes already occurred.")
                                return
                            for table_name, rows in cloud_data.items():
                                model_cls = _REGISTERED_MODELS.get(table_name)
                                if model_cls:
                                    self.collections[table_name] = [
                                        model_cls.from_dict(r) if isinstance(r, dict) else r for r in rows
                                    ]
                                else:
                                    self.collections[table_name] = list(rows)
                            try:
                                with open(self.filepath, "w", encoding="utf-8") as f:
                                    json.dump(cloud_data, f, indent=2, default=str)
                                self._last_mtime = os.path.getmtime(self.filepath)
                                print("[JSON_DB] Successfully synced and updated database from cloud!")
                            except Exception as e:
                                print(f"[JSON_DB] Warning saving cloud snapshot to disk: {e}")
            except Exception as e:
                print(f"[JSON_DB] Background cloud fetch error: {e}")

        threading.Thread(target=_worker, daemon=True, name="CloudDbPull").start()

    def _schedule_cloud_sync(self):
        """Debounces cloud push so rapid local commits don't bombard cloud APIs with requests."""
        if not self._can_use_cloud():
            return

        with self.lock:
            self._cloud_dirty = True
            if self._cloud_sync_timer is not None:
                try:
                    self._cloud_sync_timer.cancel()
                except Exception:
                    pass
            self._cloud_sync_timer = threading.Timer(3.0, self._perform_cloud_push)
            self._cloud_sync_timer.daemon = True
            self._cloud_sync_timer.start()

    def _snapshot_data(self) -> dict:
        with self.lock:
            data = {}
            for table_name, objects in self.collections.items():
                data[table_name] = [obj.to_dict() if hasattr(obj, "to_dict") else obj for obj in objects]
            return data

    def _perform_cloud_push(self):
        if not self._can_use_cloud():
            return

        with self.lock:
            if not self._cloud_dirty or self._cloud_sync_in_progress:
                return
            self._cloud_sync_in_progress = True
            self._cloud_dirty = False
        data = self._snapshot_data()

        def _push_worker():
            try:
                self._push_to_cloud(data)
            finally:
                with self.lock:
                    self._cloud_sync_in_progress = False
                    if self._cloud_dirty and self._can_use_cloud():
                        self._schedule_cloud_sync()

        threading.Thread(target=_push_worker, daemon=True, name="CloudDbPush").start()

    def push_cloud_now(self) -> Tuple[bool, str]:
        """Synchronously pushes the current database snapshot to configured cloud provider(s)."""
        if not self._is_cloud_configured():
            return False, "No cloud provider configured (set CLOUDFLARE_DB_URL & CLOUDFLARE_DB_SECRET, UPSTASH_REDIS_REST_*, or JSONBIN_*)."
        self._cloud_disabled = False
        self._cloud_cooldown_until = 0.0
        self._cloud_failure_count = 0
        data = self._snapshot_data()
        ok = self._push_to_cloud(data)
        if ok:
            return True, f"Cloud sync succeeded ({self._last_cloud_payload_kb} KB pushed)."
        return False, self._last_cloud_error or "Cloud sync failed."

    def get_cloud_sync_status(self) -> dict:
        import time
        cfg = self._get_cloud_env()
        providers = []
        if cfg["cf_db_url"] and cfg["cf_db_secret"]:
            providers.append("Cloudflare KV")
        if cfg["upstash_url"] and cfg["upstash_token"]:
            providers.append("Upstash Redis")
        if cfg["jsonbin_id"] and cfg["jsonbin_key"]:
            providers.append("JSONBin")
        payload_bytes = len(json.dumps(self._snapshot_data(), default=str).encode("utf-8"))
        return {
            "configured": bool(providers),
            "providers": providers,
            "disabled": self._cloud_disabled,
            "cooldown_active": time.time() < self._cloud_cooldown_until,
            "payload_kb": round(payload_bytes / 1024.0, 2),
            "last_sync_at": self._last_cloud_sync_at,
            "last_error": self._last_cloud_error,
            "jsonbin_id": cfg["jsonbin_id"],
        }

    def _push_to_cloud(self, data: dict) -> bool:
        if not self._can_use_cloud():
            return False

        import time
        browser_ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 FilmsOverWeb/1.0"
        cfg = self._get_cloud_env()
        cf_db_url = cfg["cf_db_url"]
        cf_db_secret = cfg["cf_db_secret"]
        upstash_url = cfg["upstash_url"]
        upstash_token = cfg["upstash_token"]
        jsonbin_id = cfg["jsonbin_id"]
        jsonbin_key = cfg["jsonbin_key"]

        pushed_any = False

        if cf_db_url and cf_db_secret:
            body = json.dumps(data, default=str).encode("utf-8")
            payload_kb = round(len(body) / 1024.0, 2)
            self._last_cloud_payload_kb = payload_kb
            try:
                import urllib.request
                req = urllib.request.Request(
                    cf_db_url,
                    data=body,
                    headers={
                        "X-DB-Secret": cf_db_secret,
                        "Content-Type": "application/json",
                        "User-Agent": browser_ua
                    },
                    method="PUT"
                )
                with urllib.request.urlopen(req, timeout=15):
                    pass
                self._cloud_failure_count = 0
                self._last_cloud_error = None
                self._last_cloud_sync_at = utc_now()
                pushed_any = True
                print(f"[JSON_DB] Successfully pushed database to Cloudflare KV ({payload_kb} KB).")
            except urllib.error.HTTPError as e:
                err_body = ""
                try:
                    err_body = e.read().decode("utf-8", errors="replace").strip()
                except Exception:
                    pass
                self._last_cloud_error = f"Cloudflare KV PUT HTTP {e.code} ({payload_kb} KB): {err_body or e.reason}"
                if e.code in (401, 403):
                    self._cloud_disabled = True
                    print(f"[JSON_DB] Cloudflare KV credentials rejected (HTTP {e.code}, {payload_kb} KB): {err_body}. Cloud sync disabled.")
                elif e.code == 429:
                    self._cloud_cooldown_until = time.time() + 600
                    print(f"[JSON_DB] Cloudflare KV rate limit reached (HTTP 429): {err_body}. Pausing cloud sync for 10 minutes.")
                else:
                    self._cloud_failure_count += 1
                    print(f"[JSON_DB] Cloud sync error to Cloudflare KV ({payload_kb} KB): HTTP {e.code} {err_body}")
            except Exception as e:
                self._cloud_failure_count += 1
                self._last_cloud_error = f"Cloudflare KV PUT error ({payload_kb} KB): {e}"
                print(f"[JSON_DB] Cloud sync error to Cloudflare KV ({payload_kb} KB): {e}")

        if upstash_url and upstash_token and not self._cloud_disabled:
            try:
                import urllib.request
                serialized = json.dumps(data, default=str)
                body = json.dumps(["SET", "films_over_web_db", serialized]).encode("utf-8")
                self._last_cloud_payload_kb = round(len(body) / 1024.0, 2)
                req = urllib.request.Request(
                    upstash_url.rstrip("/"),
                    data=body,
                    headers={
                        "Authorization": f"Bearer {upstash_token}",
                        "Content-Type": "application/json",
                        "User-Agent": browser_ua
                    },
                    method="POST"
                )
                with urllib.request.urlopen(req, timeout=15):
                    pass
                self._cloud_failure_count = 0
                self._last_cloud_error = None
                self._last_cloud_sync_at = utc_now()
                pushed_any = True
                print(f"[JSON_DB] Successfully pushed database to Upstash ({self._last_cloud_payload_kb} KB).")
            except urllib.error.HTTPError as e:
                err_body = ""
                try:
                    err_body = e.read().decode("utf-8", errors="replace").strip()
                except Exception:
                    pass
                self._last_cloud_error = f"Upstash PUT HTTP {e.code}: {err_body or e.reason}"
                if e.code in (401, 403):
                    self._cloud_disabled = True
                    print(f"[JSON_DB] Upstash credentials rejected (HTTP {e.code}: {err_body}). Cloud sync disabled.")
                else:
                    self._cloud_failure_count += 1
                    print(f"[JSON_DB] Cloud sync error to Upstash: HTTP {e.code} {err_body}")
            except Exception as e:
                self._cloud_failure_count += 1
                self._last_cloud_error = f"Upstash PUT error: {e}"
                print(f"[JSON_DB] Cloud sync error to Upstash: {e}")

        if jsonbin_id and jsonbin_key and not self._cloud_disabled:
            body = json.dumps(data, default=str).encode("utf-8")
            payload_kb = round(len(body) / 1024.0, 2)
            self._last_cloud_payload_kb = payload_kb
            for key_header in ["X-Master-Key", "X-Access-Key"]:
                try:
                    import urllib.request
                    req = urllib.request.Request(
                        f"https://api.jsonbin.io/v3/b/{jsonbin_id}",
                        data=body,
                        headers={
                            key_header: jsonbin_key,
                            "Content-Type": "application/json",
                            "User-Agent": browser_ua
                        },
                        method="PUT"
                    )
                    with urllib.request.urlopen(req, timeout=15):
                        self._cloud_failure_count = 0
                        self._last_cloud_error = None
                        self._last_cloud_sync_at = utc_now()
                        pushed_any = True
                        print(f"[JSON_DB] Successfully pushed database to JSONBin ({payload_kb} KB) using {key_header}.")
                        break
                except urllib.error.HTTPError as e:
                    err_body = ""
                    try:
                        err_body = e.read().decode("utf-8", errors="replace").strip()
                    except Exception:
                        pass
                    if e.code in (401, 403) and key_header == "X-Master-Key":
                        continue
                    self._last_cloud_error = f"JSONBin PUT HTTP {e.code} ({payload_kb} KB): {err_body or e.reason}"
                    if e.code in (401, 403):
                        self._cloud_disabled = True
                        print(f"[JSON_DB] JSONBin credentials rejected (HTTP {e.code}, {payload_kb} KB): {err_body}. Cloud sync disabled permanently for this process. Running on local JSON.")
                        break
                    elif e.code == 429:
                        self._cloud_cooldown_until = time.time() + 600
                        print(f"[JSON_DB] JSONBin rate limit reached (HTTP 429): {err_body}. Pausing cloud sync for 10 minutes.")
                        break
                    else:
                        self._cloud_failure_count += 1
                        print(f"[JSON_DB] Cloud sync error to JSONBin ({key_header}, {payload_kb} KB): HTTP {e.code} {err_body}")
                        break
                except Exception as e:
                    self._cloud_failure_count += 1
                    self._last_cloud_error = f"JSONBin PUT error ({payload_kb} KB): {e}"
                    print(f"[JSON_DB] Cloud sync error to JSONBin ({payload_kb} KB): {e}")
                    break

        if self._cloud_failure_count >= 3:
            self._cloud_cooldown_until = time.time() + 600
            print("[JSON_DB] Cloud provider unreachable after 3 attempts. Pausing cloud sync for 10 minutes.")

        return pushed_any

    def load(self):
        with self.lock:
            self._seed_persistent_disk_if_needed()

            if not os.path.exists(self.filepath):
                sqlite_path = getattr(settings, "BASE_DIR", Path(".")) / "films_over_web.db"
                if os.path.exists(sqlite_path):
                    self._migrate_from_sqlite(sqlite_path)
                return

            try:
                mtime = os.path.getmtime(self.filepath)
                self._last_mtime = mtime
                with open(self.filepath, "r", encoding="utf-8") as f:
                    raw_data = json.load(f)
            except Exception as e:
                print(f"[JSON_DB] Warning: failed to parse {self.filepath}: {e}")
                return

            if isinstance(raw_data, dict):
                for table_name, rows in raw_data.items():
                    model_cls = _REGISTERED_MODELS.get(table_name)
                    if model_cls:
                        self.collections[table_name] = [
                            model_cls.from_dict(r) if isinstance(r, dict) else r for r in rows
                        ]
                    else:
                        self.collections[table_name] = list(rows)

    def _migrate_from_sqlite(self, sqlite_path):
        try:
            import sqlite3
            conn = sqlite3.connect(sqlite_path)
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            raw_data = {}
            for table in ["users", "drive_folders", "movies", "system_settings", "watch_progress"]:
                try:
                    cur.execute(f"SELECT * FROM {table}")
                    raw_data[table] = [dict(r) for r in cur.fetchall()]
                except Exception:
                    raw_data[table] = []
            conn.close()

            for table_name, rows in raw_data.items():
                model_cls = _REGISTERED_MODELS.get(table_name)
                if model_cls:
                    self.collections[table_name] = [model_cls.from_dict(r) for r in rows]
                else:
                    self.collections[table_name] = list(rows)

            self.save()
            print(f"[JSON_DB] Automatically migrated SQLite database to {self.filepath} successfully!")
        except Exception as err:
            print(f"[JSON_DB] Migration from SQLite failed: {err}")

    def save(self):
        with self.lock:
            data = {}
            for table_name, objects in self.collections.items():
                data[table_name] = [obj.to_dict() if hasattr(obj, "to_dict") else obj for obj in objects]
            tmp_path = self.filepath + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, default=str)
            
            import time
            for attempt in range(5):
                try:
                    os.replace(tmp_path, self.filepath)
                    break
                except (PermissionError, OSError):
                    if attempt == 4:
                        try:
                            with open(self.filepath, "w", encoding="utf-8") as f:
                                json.dump(data, f, indent=2, default=str)
                            if os.path.exists(tmp_path):
                                os.remove(tmp_path)
                        except Exception:
                            pass
                    else:
                        time.sleep(0.05)
            try:
                self._last_mtime = os.path.getmtime(self.filepath)
            except Exception:
                pass

            self._has_local_writes = True
            self._schedule_cloud_sync()

    def get_collection(self, model_cls):
        with self.lock:
            try:
                if os.path.exists(self.filepath):
                    mtime = os.path.getmtime(self.filepath)
                    if not hasattr(self, "_last_mtime") or mtime > self._last_mtime:
                        self.load()
            except Exception:
                pass
            table_name = getattr(model_cls, "__tablename__", model_cls.__name__.lower() + "s")
            if table_name not in self.collections:
                self.collections[table_name] = []
            col = self.collections[table_name]
            for i in range(len(col)):
                if isinstance(col[i], dict):
                    col[i] = model_cls.from_dict(col[i])
            return list(self.collections[table_name])

    def get_by_id(self, model_cls, pk_val):
        if pk_val is None:
            return None
        for obj in self.get_collection(model_cls):
            if getattr(obj, "id", None) == pk_val or getattr(obj, "key", None) == pk_val:
                return obj
        return None

    def add(self, obj):
        with self.lock:
            table_name = getattr(obj, "__tablename__", obj.__class__.__name__.lower() + "s")
            if table_name not in self.collections:
                self.collections[table_name] = []

            col = self.collections[table_name]
            # Primary key auto-generation if id is empty
            if hasattr(obj, "id") and not obj.id:
                max_id = max([getattr(x, "id", 0) or 0 for x in col], default=0)
                obj.id = max_id + 1
            if obj not in col:
                col.append(obj)

    def add_all(self, objs):
        for obj in objs:
            self.add(obj)

    def delete(self, obj):
        with self.lock:
            table_name = getattr(obj, "__tablename__", obj.__class__.__name__.lower() + "s")
            if table_name in self.collections:
                col = self.collections[table_name]
                if obj in col:
                    col.remove(obj)

            # Cascade deletions
            if table_name == "drive_folders":
                movie_col = self.collections.get("movies", [])
                self.collections["movies"] = [m for m in movie_col if getattr(m, "folder_id", None) != obj.id]
                ep_col = self.collections.get("episodes", [])
                self.collections["episodes"] = [e for e in ep_col if getattr(e, "folder_id", None) != obj.id]
            elif table_name == "users":
                wp_col = self.collections.get("watch_progress", [])
                self.collections["watch_progress"] = [p for p in wp_col if getattr(p, "user_id", None) != obj.id]
            elif table_name == "movies":
                wp_col = self.collections.get("watch_progress", [])
                self.collections["watch_progress"] = [p for p in wp_col if getattr(p, "movie_id", None) != obj.id]
                share_col = self.collections.get("movie_share_pins", [])
                self.collections["movie_share_pins"] = [s for s in share_col if getattr(s, "movie_id", None) != obj.id]
            elif table_name == "series":
                ep_col = self.collections.get("episodes", [])
                self.collections["episodes"] = [e for e in ep_col if getattr(e, "series_id", None) != obj.id]
            elif table_name == "episodes":
                wp_col = self.collections.get("watch_progress", [])
                self.collections["watch_progress"] = [p for p in wp_col if getattr(p, "episode_id", None) != obj.id]

    def query(self, model_cls):
        return JsonQuery(self, model_cls)

class JsonQuery:
    def __init__(self, db, model_cls, items=None):
        self.db = db
        self.model_cls = model_cls
        self.items = list(items if items is not None else db.get_collection(model_cls))

    def filter(self, *predicates):
        filtered = self.items
        for pred in predicates:
            if callable(pred):
                filtered = [item for item in filtered if pred(item)]
        return JsonQuery(self.db, self.model_cls, filtered)

    def order_by(self, *specs):
        sorted_items = list(self.items)
        for spec in reversed(specs):
            field_name = spec.field_name if isinstance(spec, OrderSpec) else getattr(spec, "name", str(spec))
            is_desc = spec.is_desc if isinstance(spec, OrderSpec) else False

            def sort_key(item):
                val = getattr(item, field_name, None)
                if val is None:
                    return (1, 0) if is_desc else (-1, 0)
                if isinstance(val, datetime):
                    if val.tzinfo is not None:
                        val = val.astimezone(timezone.utc).replace(tzinfo=None)
                    return (0, val.timestamp())
                return (0, val)

            sorted_items.sort(key=sort_key, reverse=is_desc)
        return JsonQuery(self.db, self.model_cls, sorted_items)

    def limit(self, n: int):
        return JsonQuery(self.db, self.model_cls, self.items[:n])

    def offset(self, n: int):
        return JsonQuery(self.db, self.model_cls, self.items[n:])

    def all(self):
        return list(self.items)

    def first(self):
        return self.items[0] if self.items else None

    def count(self):
        return len(self.items)

class JsonSession:
    def __init__(self, db=None):
        self.db = db or get_json_db()

    def query(self, model_cls):
        return JsonQuery(self.db, model_cls)

    def add(self, obj):
        self.db.add(obj)

    def add_all(self, objs):
        self.db.add_all(objs)

    def delete(self, obj):
        self.db.delete(obj)

    def commit(self):
        self.db.save()

    def refresh(self, obj):
        pass

    def rollback(self):
        self.db.load()

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

# Global Singleton DB Instance
_GLOBAL_JSON_DB = None

def get_json_db() -> JsonDatabase:
    global _GLOBAL_JSON_DB
    if _GLOBAL_JSON_DB is None:
        _GLOBAL_JSON_DB = JsonDatabase()
    return _GLOBAL_JSON_DB

class EngineDummy:
    def connect(self):
        return self
    def close(self):
        pass

engine = EngineDummy()
SessionLocal = JsonSession
Session = JsonSession

def get_db():
    db = JsonSession()
    try:
        yield db
    finally:
        db.close()
