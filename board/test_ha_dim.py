"""Tests for Home Assistant sun + office-lights dimming: python3 board/test_ha_dim.py"""
from __future__ import annotations

import argparse
import json
import os
import queue
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import board as boardmod
import ha_dim

NY = "America/New_York"


class FakeWS:
    """In-memory stand-in for `websockets.sync.client.ClientConnection`."""

    def __init__(self, incoming):
        self.sent = []
        self._incoming = queue.Queue()
        for item in incoming:
            self._incoming.put(item)
        self.closed = False

    def push(self, msg):
        self._incoming.put(json.dumps(msg) if isinstance(msg, dict) else msg)

    def send(self, data):
        self.sent.append(json.loads(data))

    def recv(self):
        item = self._incoming.get(timeout=2.0)
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self):
        self.closed = True
        self._incoming.put(EOFError("closed"))

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class SpecsAndTemplates(unittest.TestCase):
    def test_ws_url_converts_http_and_https(self):
        self.assertEqual(ha_dim.ws_url("http://homeassistant:8123"), "ws://homeassistant:8123/api/websocket")
        self.assertEqual(ha_dim.ws_url("http://homeassistant:8123/"), "ws://homeassistant:8123/api/websocket")
        self.assertEqual(ha_dim.ws_url("https://ha.example.com:4443"), "wss://ha.example.com:4443/api/websocket")
        self.assertEqual(ha_dim.ws_url("ws://homeassistant:8123/api/websocket"), "ws://homeassistant:8123/api/websocket")
        for bad in ("", "ftp://ha:8123", "homeassistant:8123"):
            with self.assertRaises(ValueError):
                ha_dim.ws_url(bad)

    def test_parse_level_spec(self):
        self.assertEqual(ha_dim.parse_level_spec("@0.25"), (0.25, ha_dim.DEFAULT_FLOOR))
        self.assertEqual(ha_dim.parse_level_spec("0.25:55"), (0.25, 55))
        self.assertEqual(ha_dim.parse_level_spec("@1:0"), (1.0, 0))
        for bad in ("", "@0", "@1.5", "@0.25:256", "20:00-07:30@0.25"):
            with self.assertRaises(ValueError):
                ha_dim.parse_level_spec(bad)

    def test_build_template_for_area_and_entities(self):
        # Default ignores sunrise/sunset and dims strictly from light states.
        area_tpl = ha_dim.build_template("area:office")
        self.assertNotIn("sun.sun", area_tpl)
        self.assertIn("area_entities('office')", area_tpl)
        self.assertIn("ls | count == 0", area_tpl)

        ent_tpl = ha_dim.build_template("light.desk, light.ceiling")
        self.assertNotIn("sun.sun", ent_tpl)
        self.assertIn("['light.desk', 'light.ceiling']", ent_tpl)

        # Optional sun gating still works when explicitly configured.
        sun_tpl = ha_dim.build_template("area:office", sun_entity="sun.sun")
        self.assertIn("states('sun.sun')", sun_tpl)
        self.assertIn("above_horizon", sun_tpl)
        self.assertIn("below_horizon", sun_tpl)

        for bad in ("", "area:bad space", "area:x';drop", "not_an_entity", "light.ok,bad"):
            with self.assertRaises(ValueError):
                ha_dim.build_template(bad)


class HADimmerSession(unittest.TestCase):
    def test_handshake_transitions_and_step_dimming(self):
        now = [1000.0]
        ws = FakeWS([
            json.dumps({"type": "auth_required"}),
            json.dumps({"type": "auth_ok"}),
            json.dumps({"id": 1, "type": "result", "success": True}),
            json.dumps({"id": 1, "type": "event", "event": {"result": "night"}}),
        ])
        ready = threading.Event()
        logs = []

        def on_log(msg):
            logs.append(msg)
            if "night" in msg or "day" in msg:
                ready.set()

        dimmer = ha_dim.HADimmer(
            url="http://homeassistant:8123",
            token="secret-long-lived-token-value",
            lights="area:office",
            level=0.25,
            floor=45,
            clock=lambda: now[0],
            connect=lambda _url: ws,
            log=on_log,
        )
        dimmer.start()
        try:
            self.assertTrue(ready.wait(2.0), logs)
            self.assertEqual(dimmer.factor(now[0]), 0.25)
            self.assertEqual(dimmer.floor, 45)
            self.assertEqual(ws.sent[0], {"type": "auth", "access_token": "secret-long-lived-token-value"})
            self.assertEqual(ws.sent[1]["type"], "render_template")
            self.assertIn("area_entities('office')", ws.sent[1]["template"])

            # Office lights turn on after sunset -> immediate day mode.
            ready.clear()
            ws.push({"id": 1, "type": "event", "event": {"result": "day"}})
            self.assertTrue(ready.wait(2.0), logs)
            self.assertEqual(dimmer.factor(now[0]), 1.0)
            self.assertEqual(dimmer.status(now[0])["source"], "ha")
            self.assertEqual(dimmer.status(now[0])["mode"], "day")
            self.assertTrue(dimmer.status(now[0])["ha_connected"])

            # Office lights turn off again -> immediate night mode and frame dimming.
            ready.clear()
            ws.push({"id": 1, "type": "event", "event": {"result": "night"}})
            self.assertTrue(ready.wait(2.0), logs)
            self.assertEqual(dimmer.factor(now[0]), 0.25)

            class Spy:
                def __init__(self):
                    self.sent = []

                def push(self, img):
                    self.sent.append(img.tobytes())

            board = boardmod.Board(["studio1"], clock=lambda: now[0])
            board.ingest({"node": "studio1", "gpu": 70, "mem_gb": 120, "mem_total_gb": 256, "dec": 40.0, "pre": 0.0})
            spy = Spy()
            boardmod.step(board, spy, dimmer, now[0])
            frame = board.frame()[1]
            self.assertEqual(spy.sent[0], boardmod.dim_image(frame, 0.25, floor=45).tobytes())
        finally:
            dimmer.stop()

    def test_falls_back_to_schedule_when_unknown_or_stale(self):
        day_ts = datetime(2026, 11, 10, 14, 0, tzinfo=ZoneInfo(NY)).timestamp()
        night_ts = datetime(2026, 11, 10, 22, 30, tzinfo=ZoneInfo(NY)).timestamp()
        now = [night_ts]
        fallback = boardmod.Dimmer("20:00-07:30@0.25:40", NY)

        ws = FakeWS([
            json.dumps({"type": "auth_required"}),
            json.dumps({"type": "auth_ok"}),
            json.dumps({"id": 1, "type": "result", "success": True}),
            json.dumps({"id": 1, "type": "event", "event": {"result": "day"}}),
            EOFError("ha restarted"),
        ])
        done = threading.Event()
        calls = [0]

        def connect(_url):
            calls[0] += 1
            if calls[0] == 1:
                return ws
            done.set()
            raise ConnectionRefusedError("still down")

        dimmer = ha_dim.HADimmer(
            url="http://homeassistant:8123",
            token="secret-long-lived-token-value",
            lights="area:office",
            level=0.25,
            floor=40,
            fallback=fallback,
            stale_s=60.0,
            clock=lambda: now[0],
            connect=connect,
            log=lambda _m: None,
        )
        # Before HA reports, fallback schedule applies (night at 22:30, day at 14:00).
        self.assertEqual(dimmer.factor(night_ts), 0.25)
        self.assertEqual(dimmer.factor(day_ts), 1.0)

        dimmer.start()
        try:
            self.assertTrue(done.wait(2.0))
            # Right after disconnect (within stale_s), keeps last HA mode ("day").
            self.assertEqual(dimmer.factor(night_ts + 10), 1.0)
            # Past stale_s while disconnected, falls back to schedule (night at 22:30).
            self.assertEqual(dimmer.factor(night_ts + 61), 0.25)
            self.assertEqual(dimmer.status(night_ts + 61)["source"], "fallback")
        finally:
            dimmer.stop()

    def test_build_dimmer_supports_schedule_fallback_and_level_only(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as tf:
            tf.write("a-valid-long-lived-ha-access-token\n")
            token_path = tf.name
        try:
            args_fb = argparse.Namespace(
                ha_url="http://homeassistant:8123",
                ha_token_file=token_path,
                ha_lights="area:office",
                ha_sun="sun.sun",
                dim="20:00-07:30@0.25:50",
                tz=NY,
            )
            d1 = boardmod.build_dimmer(args_fb)
            self.assertIsInstance(d1, ha_dim.HADimmer)
            self.assertIsNotNone(d1.fallback)
            self.assertEqual((d1.level, d1.floor), (0.25, 50))

            args_only = argparse.Namespace(
                ha_url="http://homeassistant:8123",
                ha_token_file=token_path,
                ha_lights="light.office_back_left,light.office_front_left",
                ha_sun="",
                dim="@0.2:35",
                tz="UTC",
            )
            d2 = boardmod.build_dimmer(args_only)
            self.assertIsInstance(d2, ha_dim.HADimmer)
            self.assertIsNone(d2.fallback)
            self.assertEqual((d2.level, d2.floor), (0.2, 35))
            self.assertIsNone(d2.status()["sun"])
        finally:
            os.unlink(token_path)

    def test_pinned_layout_persists_across_board_restarts(self):
        with tempfile.TemporaryDirectory() as td:
            layout_path = os.path.join(td, "layout")
            b1 = boardmod.Board(["studio1"], layout_file=layout_path)
            self.assertEqual(b1.pinned, "auto")
            self.assertTrue(b1.pin("focus"))
            self.assertEqual(boardmod.load_saved_layout(layout_path), "focus")

            b2 = boardmod.Board(["studio1"], layout_file=layout_path)
            self.assertEqual(b2.pinned, "focus")

            # Unpinning back to auto persists too.
            self.assertTrue(b2.pin("auto"))
            b3 = boardmod.Board(["studio1"], layout_file=layout_path)
            self.assertEqual(b3.pinned, "auto")


if __name__ == "__main__":
    unittest.main()
