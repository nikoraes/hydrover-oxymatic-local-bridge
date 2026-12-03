#!/usr/bin/env python3
"""Regression tests for the MQTT resilience layer.

Background: on 2026-12-03 the bridge kept receiving and logging the controller's
uplink every ~17 s while its paho network thread was dead. Nothing logged, nothing
reconnected, every publish was skipped, and Home Assistant showed values two days
old — the dashboard looked broken in a way no log line explained. These tests pin
the four things that make that state visible and self-healing:

  * a dropped publish is logged (mqtt_ok), not silently skipped;
  * the watchdog rebuilds a dead client and nags a live-but-disconnected one;
  * connect publishes the availability topic before the discovery configs, and a
    raise inside the callback is contained instead of killing the loop thread;
  * /healthz separates "bridge is broken" (liveness) from "controller is quiet"
    (readiness).

Run:  python3 tests/test_resilience.py
(no pytest needed — the bridge is stdlib + paho, and this keeps it that way)
"""
import importlib.util
import json
import logging
import pathlib
import sys
import threading
import time
import types

# The bridge imports paho at module level but only uses it for the real client;
# stub it so the logic can be tested without the MQTT dependency.
if "paho.mqtt.client" not in sys.modules:
    for name in ("paho", "paho.mqtt", "paho.mqtt.client"):
        sys.modules.setdefault(name, types.ModuleType(name))
    class _Client:  # minimal surface used at import time
        def __init__(self, *a, **kw):
            pass
    sys.modules["paho.mqtt.client"].Client = _Client

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("bridge", ROOT / "bridge.py")
assert spec and spec.loader
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


class FakeClient:
    """Just enough of paho to exercise the publishing path."""

    def __init__(self, connected=True, thread_alive=True, publish_raises=False):
        self.connected = connected
        self.thread_alive = thread_alive
        self.publish_raises = publish_raises
        self.sent = []
        self.reconnects = 0
        self._thread = types.SimpleNamespace(is_alive=lambda: self.thread_alive) \
            if thread_alive is not None else None

    def is_connected(self):
        return self.connected

    def publish(self, topic, payload=None, retain=False, qos=0):
        if self.publish_raises:
            raise RuntimeError("boom")
        self.sent.append((topic, payload, retain, qos))

    def subscribe(self, topic):
        self.sent.append((f"SUB {topic}", topic, False, 0))

    def reconnect(self):
        self.reconnects += 1

    def loop_stop(self):
        pass

    def disconnect(self):
        pass

    def will_set(self, *a, **kw):
        pass

    def topics(self):
        return [t for t, *_ in self.sent]


class Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def messages(self, level=None):
        return [r.getMessage() for r in self.records if level is None or r.levelno == level]


def fresh(down=None, ticks=0):
    bridge.mqtt_client = None
    bridge._mqtt_down_since = down
    bridge._watchdog_ticks_down = ticks
    bridge._last_drop_log = 0.0
    bridge.last_uplink = 0.0


def test_publish_drop_is_logged_not_swallowed():
    """A dead link must produce a warning, and not one per 16 s reading."""
    fresh()
    cap = Capture()
    bridge.logger.addHandler(cap)
    bridge.logger.setLevel(logging.DEBUG)
    try:
        assert bridge.mqtt_ok() is False
        assert bridge.mqtt_ok() is False          # second call within the minute
        warnings = [m for m in cap.messages() if "dropping message" in m]
        assert len(warnings) == 1, f"expected one rate-limited warning, got {warnings}"

        # and it is silent again while connected
        bridge.mqtt_client = FakeClient(connected=True)
        assert bridge.mqtt_ok() is True
    finally:
        bridge.logger.removeHandler(cap)


def test_connected_without_a_running_thread_counts_as_down():
    """The subtle half of the outage: is_connected() said True while nothing
    drained the socket, so publishes were buffered instead of refused."""
    fresh()
    client = FakeClient(connected=True, thread_alive=False)
    bridge.mqtt_client = client
    assert client.is_connected() is True
    assert bridge.mqtt_connected() is False
    assert bridge.mqtt_ok() is False


def test_watchdog_rebuilds_a_dead_network_thread():
    """The 2026-12-03 failure: connected() False and no thread left to recover."""
    fresh()
    bridge.mqtt_client = FakeClient(connected=False, thread_alive=False)
    calls = []
    real = bridge.start_mqtt
    bridge.start_mqtt = lambda: calls.append(1)
    try:
        result = bridge.watchdog_tick()
    finally:
        bridge.start_mqtt = real
    assert calls == [1], "a dead network thread must trigger a client rebuild"
    assert result == "mqtt-down"
    assert bridge._mqtt_down_since is not None, "the outage must be timestamped for /healthz"


def test_watchdog_leaves_a_live_loop_to_paho_then_rebuilds_a_wedged_one():
    """A live loop thread retries on its own; only a wedged one is rebuilt."""
    fresh()
    client = FakeClient(connected=False, thread_alive=True)
    bridge.mqtt_client = client
    calls = []
    real = bridge.start_mqtt
    bridge.start_mqtt = lambda: calls.append(1)
    try:
        bridge.watchdog_tick()                     # tick 1: paho is still trying
        assert calls == [], "must not fight paho's own reconnect backoff"
        while bridge._watchdog_ticks_down < bridge.RECONNECT_GRACE_TICKS:
            bridge.watchdog_tick()                 # grace reached: log, keep waiting
        assert calls == [], "a live loop thread gets paho's backoff, not a rebuild"
        while bridge._watchdog_ticks_down < bridge.REBUILD_AFTER_TICKS:
            bridge.watchdog_tick()
        assert calls == [1], "a thread that never recovers must be rebuilt in the end"
    finally:
        bridge.start_mqtt = real


def test_watchdog_reports_recovery_and_clears_state():
    fresh(down=time.monotonic() - 90, ticks=3)
    bridge.mqtt_client = FakeClient(connected=True)
    assert bridge.watchdog_tick() == "ok"
    assert bridge._mqtt_down_since is None
    assert bridge._watchdog_ticks_down == 0


def test_connect_announces_availability_before_discovery():
    """HA only re-enables an entity on 'online'; publishing it after the configs
    leaves the entity unavailable until the next reconnect."""
    fresh()
    client = FakeClient()
    bridge.on_mqtt_connect(client, None, {}, 0)
    topics = client.topics()
    assert topics[0] == bridge.AVAILABILITY_TOPIC, topics[:3]
    assert client.sent[0][1] == "online" and client.sent[0][2] is True
    assert any(t.startswith("homeassistant/sensor/") for t in topics), "discovery must follow"
    assert any("oxymatic/set/" in t for t in topics), "command topics must be subscribed"


def test_connect_swallows_a_raising_publish():
    """A raise in on_connect used to kill paho's loop thread for good."""
    fresh()
    client = FakeClient(publish_raises=True)
    bridge.on_mqtt_connect(client, None, {}, 0)   # must not raise
    cap = Capture()
    bridge.logger.addHandler(cap)
    try:
        bridge.on_mqtt_connect(FakeClient(publish_raises=True), None, {}, 0)
        assert any("on_connect handling failed" in m for m in cap.messages())
    finally:
        bridge.logger.removeHandler(cap)


def test_discovery_payloads_carry_the_availability_topic():
    fresh()
    client = FakeClient()
    bridge.publish_discovery_configs(client)
    configs = [(t, json.loads(p)) for t, p, *_ in client.sent
               if t.endswith("/config") and isinstance(p, str) and p.startswith("{")]
    assert configs, "no discovery configs published"
    for topic, payload in configs:
        assert payload.get("availability_topic") == bridge.AVAILABILITY_TOPIC, topic
        assert payload.get("payload_available") == "online", topic
        assert payload.get("payload_not_available") == "offline", topic


def test_healthz_separates_broken_bridge_from_quiet_controller():
    fresh()
    bridge.mqtt_client = FakeClient(connected=False)
    assert bridge.health_status("mqtt")[0] == 503, "no MQTT = pod is useless, restart it"
    assert bridge.health_status("uplink")[0] == 503

    bridge.mqtt_client = FakeClient(connected=True)
    bridge.last_uplink = time.monotonic()
    status, body = bridge.health_status("mqtt")
    assert status == 200 and body["ok"] is True
    assert bridge.health_status("uplink")[0] == 200

    # the controller can be off the network without the bridge being broken:
    # readiness fails, liveness must not (a restart would not fix a dead ESP)
    bridge.last_uplink = time.monotonic() - bridge.UPLINK_STALE_SECONDS - 5
    assert bridge.health_status("mqtt")[0] == 200
    status, body = bridge.health_status("uplink")
    assert status == 503 and body["controller_silent"] is True


def test_uplink_tap_marks_the_controller_as_seen():
    """The handler records activity, which is what /healthz?require=uplink reads."""
    fresh()
    assert bridge.uplink_age() is None
    bridge.last_uplink = time.monotonic() - 3
    age = bridge.uplink_age()
    assert age is not None and 2.5 <= age <= 5, age


def main():
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except AssertionError as e:
                failures += 1
                print(f"FAIL {name}: {e}")
            except Exception as e:  # noqa: BLE001 - a crash is a failure too
                failures += 1
                print(f"ERROR {name}: {type(e).__name__}: {e}")
    print(f"\n{failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
