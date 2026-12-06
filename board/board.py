#!/usr/bin/env python3
"""Cluster board: node agents post stats, this draws them on the 128x64 panel.

    agents ──POST /ingest──▶ board ──POST /frame──▶ relay ──TLS──▶ panel
                               └── GET /  (every layout, live, as LED dots)

  GET  /                    gallery of every layout against the live data
  GET  /preview/<name>.png  one layout, LED style (?scale=N)
  GET  /state               the nodes as the layouts see them
  GET  /health              no auth
  POST /ingest              one node report (agent.py), X-Api-Key
  POST /layout              {"layout": "rows"} pins one, {"layout": "auto"} rotates, X-Api-Key

A node is live or idle while it reports, stale after TTL seconds of silence and
absent until its first report, so a dead agent never leaves old numbers on the panel.
"""
from __future__ import annotations

import argparse
import hmac
import http.client
import io
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import ha_dim
import layouts
import peaks as _peaks
import preview
from layouts import ABSENT, IDLE, LIVE, STALE, Node

TTL_S = 10
TICK_S = 1.0
ROTATE_S = 15
BUSY_TPS = 0.5
LAST_S = 30   # how long a request average shows, counted from when the agent measured it
MAX_BODY = 4096
RATE_FIELDS = ("dec", "pre", "dec_last", "pre_last", "dec_last_age", "pre_last_age")
LAST_FIELDS = ("dec_last", "pre_last")


def number(v, lo=0.0, hi=1e9):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
        return None
    return float(min(hi, max(lo, v)))


class Board:
    def __init__(self, names, pinned="auto", rotation=None, clock=time.time, peaks=None, layout_file=""):
        self.names = list(names)
        if not self.names:
            raise ValueError("a board needs at least one node")
        self.clock = clock
        self.lock = threading.Lock()
        self.reports = {}
        self.seen = {}
        self.hist = {n: deque(maxlen=layouts.HIST) for n in self.names}
        self.pinned = pinned
        self.layout_file = layout_file
        self.rotation = rotation or list(layouts.LAYOUTS)
        self.started = clock()
        self.peaks = peaks if peaks is not None else _peaks.Peaks(clock=clock)
        self.ticks = 0      # numbers tick() calls, so the peaks can tell consecutive ticks from skipped ones
        if self.pinned == "auto" and self.layout_file:
            saved = load_saved_layout(self.layout_file)
            if saved is not None:
                self.pinned = saved

    def ingest(self, body):
        """Store one agent report; returns an error string or None."""
        name = body.get("node")
        if name not in self.names:
            return "unknown node"
        report = {"gpu": number(body.get("gpu"), 0, 100), "mem_gb": number(body.get("mem_gb")),
                  "mem_total_gb": number(body.get("mem_total_gb")),
                  "running": number(body.get("running"))}
        report.update({k: number(body.get(k)) for k in RATE_FIELDS})
        temp = body.get("temp")
        report["temp"] = float(temp) if (isinstance(temp, (int, float)) and not isinstance(temp, bool)
                                         and 10 <= temp <= 130) else None   # NaN and inf fail the comparison
        for field, in_range in (("watts", lambda v: 0 < v <= 1000), ("cpu", lambda v: 0 <= v <= 100)):
            v = body.get(field)
            report[field] = float(v) if (isinstance(v, (int, float)) and not isinstance(v, bool)
                                         and in_range(v)) else None
        follows = body.get("follows")
        report["worker"] = body.get("worker") is True
        report["follows"] = follows if follows in self.names else None
        with self.lock:
            self.reports[name] = report
            self.seen[name] = self.clock()
        return None

    def nodes(self):
        now = self.clock()
        with self.lock:
            views = [self._view(n, now) for n in self.names]
            self._mirror(views)
            self._attach_peaks(views)
            return views

    @staticmethod
    def peak_key(view, views):
        """Whom a rate belongs to: the node that serves and how many nodes share the job, because four
        Studios in tensor parallel decode at a different rate from one alone."""
        leader = view.tp or view.name
        return f"{leader}/{1 + sum(1 for v in views if v.tp == leader)}"

    def _attach_peaks(self, views):
        for v in views:
            if v.fresh:
                key = self.peak_key(v, views)
                v.dec_peak = self.peaks.get(key, "dec", None)
                v.pre_peak = self.peaks.get(key, "pre", None)

    def _mirror(self, views):
        """A tensor-parallel worker has no server of its own, so it reports no tokens, yet every rank
        decodes every token. Its view shows its leader's rates and state instead: the node it names, or
        else the busiest fresh node that is not a worker. A worker never follows a worker or itself."""
        by_name = {v.name: v for v in views}
        is_worker = {n: bool((self.reports.get(n) or {}).get("worker")) for n in self.names}
        servers = [v for v in views if v.fresh and not is_worker[v.name]]
        for v in views:
            if not is_worker[v.name] or not v.fresh:
                continue
            named = self.reports[v.name]["follows"]
            lead = by_name.get(named) if named else max(servers, key=lambda s: s.activity, default=None)
            if lead is None or not lead.fresh or is_worker[lead.name]:
                continue
            v.dec, v.pre, v.dec_last, v.pre_last = lead.dec, lead.pre, lead.dec_last, lead.pre_last
            v.state, v.tp = lead.state, lead.name

    def _view(self, name, now):
        node = Node(name, hist=list(self.hist[name]))
        if name not in self.seen:
            return node
        node.age = int(now - self.seen[name])
        if node.age > TTL_S:
            node.state = STALE
            return node
        r = self.reports[name]
        node.gpu, node.dec, node.pre, node.temp = r["gpu"], r["dec"], r["pre"], r["temp"]
        node.watts, node.cpu = r["watts"], r["cpu"]
        node.dec_last, node.pre_last = r["dec_last"], r["pre_last"]
        if r["mem_gb"] is not None and r["mem_total_gb"]:
            node.mem = min(100.0, 100.0 * r["mem_gb"] / r["mem_total_gb"])
        busy = (r["running"] or 0) > 0 or (node.dec or 0) > BUSY_TPS or (node.pre or 0) > BUSY_TPS
        node.state = LIVE if busy else IDLE
        for k in LAST_FIELDS:
            measured_ago = r[k + "_age"]
            if measured_ago is None or measured_ago + (now - self.seen[name]) > LAST_S:
                setattr(node, k, None)
        return node

    def tick(self):
        """Append every fresh node's sample to its history; call once a second."""
        self.ticks += 1
        views = self.nodes()
        for n in views:
            if n.fresh:
                self.hist[n.name].append((n.dec or 0.0, n.gpu or 0.0, n.pre or 0.0))
            if n.state == LIVE and n.tp is None:
                key = self.peak_key(n, views)
                self.peaks.observe(key, "dec", n.dec, self.ticks)
                self.peaks.observe(key, "pre", n.pre, self.ticks)

    def layout(self, now=None):
        if self.pinned != "auto":
            return self.pinned
        now = self.clock() if now is None else now
        return self.rotation[int((now - self.started) // ROTATE_S) % len(self.rotation)]

    def pin(self, name, persist=True):
        if name != "auto" and name not in layouts.LAYOUTS:
            return False
        self.pinned = name
        if persist and self.layout_file:
            save_layout(self.layout_file, name)
        return True

    def frame(self):
        name = self.layout()
        return name, layouts.render(name, self.nodes())


class Relay:
    """Pushes a frame to the relay when it differs from the last one sent."""

    def __init__(self, url, key):
        self.url, self.key, self.last, self.failing = url.rstrip("/"), key, None, False

    def push(self, img):
        body = img.tobytes()
        if body == self.last:
            return False
        req = urllib.request.Request(self.url + "/frame?fmt=888", data=body, method="POST", headers={
            "Content-Type": "application/octet-stream", "X-Api-Key": self.key})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                r.read()
        except (OSError, urllib.error.URLError, http.client.HTTPException) as err:
            if not self.failing:
                print(f"relay push failed: {err}", flush=True)
            self.failing = True
            return False
        if self.failing:
            print("relay reachable again", flush=True)
        self.failing, self.last = False, body
        return True


def scale_param(text, default=5):
    """The preview scale from a query value, 1 to 8; anything that is not a number gets the default."""
    try:
        return min(8, max(1, int(text)))
    except ValueError:
        return default


def png(img, scale):
    out = io.BytesIO()
    preview.leds(img, scale).save(out, "PNG")
    return out.getvalue()


PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Pixoticker board</title>
<style>
:root{color-scheme:dark}body{margin:0;padding:16px;background:#0d0d10;color:#ccc;font:14px/1.4 system-ui,sans-serif}
h1{font-size:16px;margin:0 0 4px}p{margin:0 0 16px;color:#888}code{color:#9ad}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:16px}
figure{margin:0}figcaption{margin-top:4px;font-weight:600}figcaption span{color:#7c7;font-weight:400}
img{width:100%;display:block;border-radius:4px;image-rendering:pixelated}
</style>
<h1>Pixoticker board</h1>
<p>Showing on the panel: <b id=now>?</b>. Pin one: <code>curl -H "X-Api-Key: $KEY" -d '{"layout":"rows"}' HOST/layout</code></p>
<div class=grid>@FIGURES@</div>
<script>
function tick(){document.querySelectorAll('img').forEach(i=>{i.src='/preview/'+i.dataset.n+'.png?scale=5&t='+Date.now()});
fetch('/state').then(r=>r.json()).then(s=>{document.getElementById('now').textContent=s.layout+(s.pinned==='auto'?' (rotating)':' (pinned)');
document.querySelectorAll('figcaption span').forEach(e=>{e.textContent=e.dataset.n===s.layout?' on the panel':''})})}
tick();setInterval(tick,2000);
</script>"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30  # a client that stalls mid-request frees its thread instead of holding it forever
    board = None
    key = ""
    dimmer = None

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype):
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, code, obj):
        self._send(code, json.dumps(obj).encode(), "application/json")

    def _authed(self):
        supplied = self.headers.get("X-Api-Key", "")
        return bool(self.key) and hmac.compare_digest(supplied.encode(), self.key.encode())

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/health":
            return self._json(200, {"ok": True, "layout": self.board.layout()})
        if u.path == "/":
            figs = "".join(f'<figure><img data-n="{n}" alt="{n}"><figcaption>{n}<span data-n="{n}"></span>'
                           f"</figcaption></figure>" for n in layouts.LAYOUTS)
            return self._send(200, PAGE.replace("@FIGURES@", figs).encode(), "text/html; charset=utf-8")
        if u.path == "/state":
            state = {"layout": self.board.layout(), "pinned": self.board.pinned,
                     "nodes": [vars(n) | {"hist": len(n.hist)} for n in self.board.nodes()]}
            if self.dimmer is not None and hasattr(self.dimmer, "status"):
                state["dim"] = self.dimmer.status()
            return self._json(200, state)
        if u.path.startswith("/preview/") and u.path.endswith(".png"):
            name = u.path[len("/preview/"):-4]
            if name not in layouts.LAYOUTS:
                return self._json(404, {"error": "no such layout"})
            scale = scale_param(q.get("scale", [""])[0])
            return self._send(200, png(layouts.render(name, self.board.nodes()), scale), "image/png")
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        if not self._authed():
            self.close_connection = True
            return self._json(401, {"error": "unauthorized"})
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = 0
        if n <= 0 or n > MAX_BODY:
            self.close_connection = True
            return self._json(413, {"error": "bad size"})
        try:
            body = json.loads(self.rfile.read(n))
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self._json(400, {"error": "bad json"})
        if u.path == "/ingest":
            err = self.board.ingest(body)
            return self._json(400, {"error": err}) if err else self._json(200, {"ok": True})
        if u.path == "/layout":
            if not self.board.pin(str(body.get("layout", ""))):
                return self._json(400, {"error": "unknown layout", "known": ["auto"] + list(layouts.LAYOUTS)})
            return self._json(200, {"ok": True, "layout": self.board.pinned})
        return self._json(404, {"error": "not found"})


NIGHT_FLOOR = 40    # the dimmest a pixel that carries content may be while dimmed; below it the LEDs read as off
FLOOR_SLOPE = 0.5   # above the floor, brightness still climbs at this share of the dim level, so two colours never meet
MIN_SLOPE = 0.025   # but never slower than this, so 40 levels of source brightness are still a whole level apart at any dim level
CONTENT_MIN = 50    # a pixel whose brightest channel is below this is structure (a bar track, a rule) and may fade out


class Dimmer:
    """Scales what goes to the panel by `level` from `start` until `end` (local time in `tz`, the end
    itself not dimmed; a window may run past midnight), never below `floor` for anything that carries
    content. Spec: HH:MM-HH:MM@LEVEL[:FLOOR], e.g. 20:00-07:30@0.25 or 20:00-07:30@0.25:40."""

    SPEC = re.compile(r"^(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})@(\d(?:\.\d+)?)(?::(\d{1,3}))?$")

    def __init__(self, spec, tz):
        m = self.SPEC.match(spec or "")
        if not m:
            raise ValueError(f"dim spec {spec!r} is not HH:MM-HH:MM@LEVEL[:FLOOR], for example 20:00-07:30@0.25")
        h1, m1, h2, m2 = (int(g) for g in m.groups()[:4])
        if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59:
            raise ValueError(f"dim spec {spec!r} has a time that is not on the clock")
        self.floor = NIGHT_FLOOR if m.group(6) is None else int(m.group(6))
        if self.floor > 255:
            raise ValueError(f"dim floor {self.floor} must be 0 to 255")
        self.start, self.end, self.level = h1 * 60 + m1, h2 * 60 + m2, float(m.group(5))
        if self.start == self.end:
            raise ValueError(f"dim spec {spec!r} starts and ends at the same minute")
        if not 0 < self.level <= 1:
            raise ValueError(f"dim level {self.level} must be above 0 and at most 1")
        try:
            self.tz = ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"unknown time zone {tz!r}") from None

    def factor(self, now):
        local = datetime.fromtimestamp(now, self.tz)
        minute = local.hour * 60 + local.minute
        inside = self.start <= minute < self.end if self.start < self.end else minute >= self.start or minute < self.end
        return self.level if inside else 1.0


def dim_image(img, factor, floor=NIGHT_FLOOR):
    """Dim by the pixel's brightest channel, so its hue survives, and give content a floor. Scaling every
    channel by 0.25 takes a grey label from 95 to 24, which the LEDs barely show: a pixel at CONTENT_MIN or
    above is never dimmed below `floor`, while the faint structure (tracks, rules) is free to fade. The floor
    is a ramp, not a clamp: a brighter source stays brighter, so a live colour and its dimmed idle variant differ
    at any level. A pixel is never made brighter than it was."""
    if factor >= 1.0:
        return img
    out = img.copy()
    px = out.load()
    for y in range(out.height):
        for x in range(out.width):
            r, g, b = px[x, y]
            top = max(r, g, b)
            if not top:
                continue
            target = factor * top
            if top >= CONTENT_MIN:
                target = max(target, floor + (top - CONTENT_MIN) * max(factor * FLOOR_SLOPE, MIN_SLOPE))
            k = min(1.0, target / top)
            px[x, y] = (min(255, int(r * k + 0.5)), min(255, int(g * k + 0.5)), min(255, int(b * k + 0.5)))
    return out


def step(board, relay, dimmer=None, now=None):
    board.tick()
    board.peaks.save_if_due()
    if relay:
        frame = board.frame()[1]
        if dimmer:
            frame = dim_image(frame, dimmer.factor(time.time() if now is None else now), dimmer.floor)
        relay.push(frame)


def render_loop(board, relay, dimmer=None):
    """One step a second for the life of the process. A step that raises is logged once and the
    loop carries on, because a dead thread would leave the panel showing its last numbers."""
    failing = False
    while True:
        started = time.time()
        try:
            step(board, relay, dimmer)
            failing = False
        except Exception as err:
            if not failing:
                print(f"render step failed: {err!r}", flush=True)
            failing = True
        time.sleep(max(0.0, TICK_S - (time.time() - started)))


def layout_state_path(state_file):
    """Sibling file beside --state-file that remembers a pinned layout across restarts."""
    if not state_file:
        return ""
    return os.path.join(os.path.dirname(os.path.abspath(os.path.expanduser(state_file))), "layout")


def load_saved_layout(path):
    try:
        name = open(path).read().strip()
    except OSError:
        return None
    return name if (name == "auto" or name in layouts.LAYOUTS) else None


def save_layout(path, name):
    tmp = f"{path}.tmp"
    try:
        with open(tmp, "w") as f:
            f.write(name + "\n")
        os.replace(tmp, path)
    except OSError as err:
        print(f"layout save failed: {err}", flush=True)


def read_key(path):
    with open(os.path.expanduser(path)) as f:
        key = f.read().strip()
    if len(key) < 16:
        raise SystemExit(f"key in {path} is shorter than 16 characters")
    return key


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=18101)
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--nodes", default=os.environ.get("BOARD_NODES", "studio1,studio2,studio3,studio4"))
    ap.add_argument("--layout", default=os.environ.get("BOARD_LAYOUT", "auto"))
    ap.add_argument("--ingest-key-file", default=os.environ.get("BOARD_INGEST_KEY_FILE", "~/.pxt_ingest_key"))
    ap.add_argument("--relay", default=os.environ.get("BOARD_RELAY_URL", ""), help="relay base URL; empty draws previews only")
    ap.add_argument("--relay-key-file", default=os.environ.get("BOARD_RELAY_KEY_FILE", "~/.pxt_relay_key"))
    ap.add_argument("--state-file", default=os.environ.get("BOARD_STATE_FILE", ""),
                    help="where the learned peaks are saved, so a restart keeps them; empty keeps them in memory")
    ap.add_argument("--dim", default=os.environ.get("BOARD_DIM", ""),
                    help="HH:MM-HH:MM@LEVEL[:FLOOR] (or @LEVEL[:FLOOR] with --ha-url): scale the panel's frames "
                         "by LEVEL in night mode, content never below FLOOR (default 40), e.g. 20:00-07:30@0.25")
    ap.add_argument("--tz", default=os.environ.get("BOARD_TZ", "UTC"), help="time zone of --dim, e.g. America/New_York")
    ap.add_argument("--ha-url", default=os.environ.get("BOARD_HA_URL", ""),
                    help="Home Assistant base URL (e.g. http://homeassistant:8123) for live sun + lights night mode")
    ap.add_argument("--ha-token-file", default=os.environ.get("BOARD_HA_TOKEN_FILE", ""),
                    help="path to a Home Assistant long-lived access token file")
    ap.add_argument("--ha-lights", default=os.environ.get("BOARD_HA_LIGHTS", ""),
                    help="Home Assistant lights to watch: area:<id> (e.g. area:office) or comma-separated entity IDs")
    ap.add_argument("--ha-sun", default=os.environ.get("BOARD_HA_SUN", ha_dim.DEFAULT_SUN_ENTITY),
                    help="optional Home Assistant sun entity ID (e.g. sun.sun); empty dims whenever lights are off")
    args = ap.parse_args()

    names = [n.strip() for n in args.nodes.split(",") if n.strip()]
    if not names:
        raise SystemExit("--nodes names no node")
    board = Board(names, peaks=_peaks.Peaks(args.state_file), layout_file=layout_state_path(args.state_file))
    if args.layout != "auto":
        if not board.pin(args.layout, persist=False):
            raise SystemExit(f"unknown layout {args.layout!r}")
    Handler.board, Handler.key = board, read_key(args.ingest_key_file)
    relay = Relay(args.relay, read_key(args.relay_key_file)) if args.relay else None
    try:
        dimmer = build_dimmer(args)
    except ValueError as err:
        raise SystemExit(str(err))
    Handler.dimmer = dimmer
    if isinstance(dimmer, ha_dim.HADimmer):
        dimmer.start()
    threading.Thread(target=render_loop, args=(board, relay, dimmer), daemon=True).start()
    srv = ThreadingHTTPServer((args.bind, args.port), Handler)
    dim_desc = args.dim or "off"
    if isinstance(dimmer, ha_dim.HADimmer):
        watch = f"{args.ha_lights}, {args.ha_sun}" if args.ha_sun else args.ha_lights
        dim_desc = f"ha({watch})@{dimmer.level}:{dimmer.floor}" + (
            f" fallback {args.dim} {args.tz}" if dimmer.fallback else ""
        )
    elif args.dim:
        dim_desc = f"{args.dim} {args.tz}"
    print(f"board on {args.bind}:{args.port}, nodes {board.names}, relay {args.relay or 'off'}, "
          f"dim {dim_desc}".rstrip(), flush=True)
    srv.serve_forever()


def build_dimmer(args):
    """Build either a schedule Dimmer, a Home Assistant HADimmer (with optional schedule fallback), or None."""
    if not args.ha_url:
        return Dimmer(args.dim, args.tz) if args.dim else None
    if not args.ha_token_file:
        raise ValueError("--ha-url requires --ha-token-file (or BOARD_HA_TOKEN_FILE)")
    if not args.ha_lights:
        raise ValueError("--ha-url requires --ha-lights (or BOARD_HA_LIGHTS)")
    if not args.dim:
        raise ValueError("--ha-url requires --dim (e.g. @0.25 or 20:00-07:30@0.25) for night level")
    fallback = None
    if "-" in args.dim:
        fallback = Dimmer(args.dim, args.tz)
        level, floor = fallback.level, fallback.floor
    else:
        level, floor = ha_dim.parse_level_spec(args.dim, default_floor=NIGHT_FLOOR)
    token = read_key(args.ha_token_file)
    return ha_dim.HADimmer(
        url=args.ha_url,
        token=token,
        lights=args.ha_lights,
        level=level,
        floor=floor,
        sun_entity=args.ha_sun,
        fallback=fallback,
    )


if __name__ == "__main__":
    main()
