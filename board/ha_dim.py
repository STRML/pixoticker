"""Home Assistant driven night-mode dimmer for the cluster board.

Subscribes to Home Assistant's WebSocket API using `render_template` so the board
tracks either an entire Home Assistant area (e.g. `area:office`) or an explicit
list of light entity IDs (`light.a,light.b`), with optional `sun.sun` gating:

  Default (lights-only, no sun entity):
    - any watched light on                       -> day mode (factor 1.0)
    - all watched lights off                     -> night mode (factor = level, floor)

  Optional sun gating (when `sun_entity` is set, e.g. `sun.sun`):
    - sun above_horizon (daytime)                -> day mode (factor 1.0)
    - sun below_horizon and any watched light on -> day mode (factor 1.0)
    - sun below_horizon and no watched light on  -> night mode (factor = level, floor)

  - HA unavailable / unknown past stale window   -> fallback Dimmer schedule (or 1.0)
"""
from __future__ import annotations

import json
import re
import threading
import time
from urllib.parse import urlparse, urlunparse

DEFAULT_FLOOR = 40
DEFAULT_SUN_ENTITY = ""
DEFAULT_STALE_S = 60.0

_LEVEL_SPEC = re.compile(r"^@?(\d(?:\.\d+)?)(?::(\d{1,3}))?$")
_AREA_ID = re.compile(r"^[A-Za-z0-9_-]+$")
_ENTITY_ID = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")


def parse_level_spec(spec: str, default_floor: int = DEFAULT_FLOOR) -> tuple[float, int]:
    """Parse `@LEVEL[:FLOOR]` or `LEVEL[:FLOOR]` into `(level, floor)`."""
    m = _LEVEL_SPEC.match((spec or "").strip())
    if not m:
        raise ValueError(f"dim level spec {spec!r} is not @LEVEL[:FLOOR], for example @0.25 or @0.25:40")
    level = float(m.group(1))
    if not 0 < level <= 1:
        raise ValueError(f"dim level {level} must be above 0 and at most 1")
    floor = default_floor if m.group(2) is None else int(m.group(2))
    if floor > 255:
        raise ValueError(f"dim floor {floor} must be 0 to 255")
    return level, floor


def parse_lights_spec(spec: str) -> tuple[str, str | list[str]]:
    """Parse `area:<id>` or comma-separated entity IDs (`light.a,light.b`)."""
    raw = (spec or "").strip()
    if not raw:
        raise ValueError("Home Assistant lights spec is empty; use area:<id> or light.a,light.b")
    if raw.lower().startswith("area:"):
        area_id = raw.split(":", 1)[1].strip()
        if not _AREA_ID.match(area_id):
            raise ValueError(f"invalid Home Assistant area id {area_id!r}")
        return ("area", area_id)
    entities = [item.strip() for item in raw.split(",") if item.strip()]
    if not entities:
        raise ValueError("Home Assistant lights spec names no entity")
    for entity in entities:
        if not _ENTITY_ID.match(entity):
            raise ValueError(f"invalid Home Assistant entity id {entity!r}")
    return ("entities", entities)


def build_template(lights_spec: str, sun_entity: str = DEFAULT_SUN_ENTITY) -> str:
    """Build the Jinja template evaluated and tracked live by Home Assistant."""
    sun = (sun_entity or "").strip()
    if sun and not _ENTITY_ID.match(sun):
        raise ValueError(f"invalid Home Assistant sun entity id {sun!r}")
    kind, target = parse_lights_spec(lights_spec)
    if kind == "area":
        if not sun:
            return (
                f"{{% set ls = area_entities('{target}') | select('match', '^light\\\\.') | list %}}"
                f"{{% if ls | count == 0 %}}unknown"
                f"{{% else %}}{{{{ 'night' if (ls | select('is_state', 'on') | list | count) == 0 else 'day' }}}}"
                f"{{% endif %}}"
            )
        lights_expr = f"area_entities('{target}') | select('match', '^light\\\\.') | select('is_state', 'on') | list | count"
    else:
        assert isinstance(target, list)
        quoted = ", ".join(f"'{e}'" for e in target)
        lights_expr = f"[{quoted}] | select('is_state', 'on') | list | count"
        if not sun:
            return f"{{{{ 'night' if ({lights_expr}) == 0 else 'day' }}}}"
    return (
        f"{{% set sun = states('{sun}') %}}"
        f"{{% if sun == 'above_horizon' %}}day"
        f"{{% elif sun == 'below_horizon' %}}{{{{ 'night' if ({lights_expr}) == 0 else 'day' }}}}"
        f"{{% else %}}unknown{{% endif %}}"
    )


def ws_url(base_url: str) -> str:
    """Turn an HA base URL (`http://host:8123` or `https://...`) into its WebSocket endpoint."""
    raw = (base_url or "").strip()
    if not raw:
        raise ValueError("Home Assistant URL is empty")
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https", "ws", "wss") or not parsed.netloc:
        raise ValueError(f"invalid Home Assistant URL {base_url!r}")
    scheme = {"http": "ws", "https": "wss"}.get(parsed.scheme, parsed.scheme)
    path = parsed.path.rstrip("/")
    if not path.endswith("/api/websocket"):
        path = f"{path}/api/websocket"
    return urlunparse((scheme, parsed.netloc, path, "", "", ""))


def _default_connect(url: str):
    from websockets.sync.client import connect
    return connect(url, open_timeout=10, ping_interval=30, ping_timeout=10)


class HADimmer:
    """Dims the panel from Home Assistant's sun + office-lights state, with optional schedule fallback."""

    def __init__(
        self,
        url: str,
        token: str,
        lights: str,
        level: float,
        floor: int = DEFAULT_FLOOR,
        sun_entity: str = DEFAULT_SUN_ENTITY,
        fallback=None,
        stale_s: float = DEFAULT_STALE_S,
        clock=time.time,
        connect=None,
        log=None,
    ):
        self.ws_endpoint = ws_url(url)
        self.token = (token or "").strip()
        if not self.token:
            raise ValueError("Home Assistant access token is empty")
        self.lights = lights.strip()
        self.sun_entity = sun_entity.strip()
        self.template = build_template(self.lights, self.sun_entity)
        if not 0 < level <= 1:
            raise ValueError(f"dim level {level} must be above 0 and at most 1")
        if not 0 <= floor <= 255:
            raise ValueError(f"dim floor {floor} must be 0 to 255")
        self.level = float(level)
        self.floor = int(floor)
        self.fallback = fallback
        self.stale_s = float(stale_s)
        self.clock = clock
        self._connect = connect or _default_connect
        self._log = log or (lambda msg: print(msg, flush=True))

        self._lock = threading.Lock()
        self._mode: str | None = None          # "day" | "night" | None
        self._connected = False
        self._disconnected_at: float | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._active_ws = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name="ha-dimmer", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        ws = self._active_ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def _set_mode(self, raw_result) -> None:
        result = str(raw_result).strip().lower()
        next_mode = result if result in ("day", "night") else None
        with self._lock:
            changed = next_mode != self._mode
            self._mode = next_mode
        if changed:
            if next_mode == "night":
                self._log(f"ha dim: night (factor {self.level}, floor {self.floor})")
            elif next_mode == "day":
                self._log("ha dim: day (factor 1.0)")
            else:
                self._log(f"ha dim: unknown ({raw_result!r}), using fallback")

    def _run_session(self, ws) -> None:
        self._active_ws = ws
        try:
            hello = json.loads(ws.recv())
            if hello.get("type") != "auth_required":
                raise RuntimeError(f"unexpected HA greeting: {hello.get('type')!r}")
            ws.send(json.dumps({"type": "auth", "access_token": self.token}))
            auth = json.loads(ws.recv())
            if auth.get("type") != "auth_ok":
                raise PermissionError(f"HA auth failed: {auth.get('message') or auth.get('type')}")

            ws.send(json.dumps({
                "id": 1,
                "type": "render_template",
                "template": self.template,
            }))
            with self._lock:
                self._connected = True
                self._disconnected_at = None
            watch = f"{self.lights}, {self.sun_entity}" if self.sun_entity else self.lights
            self._log(f"ha dim: connected to {self.ws_endpoint} ({watch})")

            while not self._stop.is_set():
                raw = ws.recv()
                msg = json.loads(raw)
                mtype = msg.get("type")
                if mtype == "result" and not msg.get("success", True):
                    err = msg.get("error", {})
                    raise RuntimeError(f"HA template subscription failed: {err}")
                if mtype == "event":
                    event = msg.get("event") or {}
                    if "result" in event:
                        self._set_mode(event["result"])
        finally:
            self._active_ws = None
            with self._lock:
                if self._connected:
                    self._disconnected_at = self.clock()
                self._connected = False

    def _loop(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                with self._connect(self.ws_endpoint) as ws:
                    backoff = 1.0
                    self._run_session(ws)
            except PermissionError as err:
                self._log(f"ha dim: {err}; retrying in 60s")
                self._stop.wait(60.0)
            except Exception as err:
                if not self._stop.is_set():
                    self._log(f"ha dim: disconnected ({err!r}); retrying in {backoff:.0f}s")
                    self._stop.wait(backoff)
                    backoff = min(30.0, backoff * 2.0)

    def _fallback_factor(self, now: float) -> float:
        return self.fallback.factor(now) if self.fallback is not None else 1.0

    def factor(self, now: float) -> float:
        with self._lock:
            mode = self._mode
            connected = self._connected
            disconnected_at = self._disconnected_at
        if mode is None:
            return self._fallback_factor(now)
        if not connected and disconnected_at is not None and (now - disconnected_at) > self.stale_s:
            return self._fallback_factor(now)
        return self.level if mode == "night" else 1.0

    def status(self, now: float | None = None) -> dict:
        ts = self.clock() if now is None else now
        with self._lock:
            mode = self._mode
            connected = self._connected
            disconnected_at = self._disconnected_at
        stale = (not connected and disconnected_at is not None and (ts - disconnected_at) > self.stale_s)
        using_fallback = mode is None or stale
        return {
            "source": "fallback" if using_fallback else "ha",
            "mode": "night" if self.factor(ts) < 1.0 else "day",
            "factor": self.factor(ts),
            "ha_connected": connected,
            "lights": self.lights,
            "sun": self.sun_entity or None,
        }
