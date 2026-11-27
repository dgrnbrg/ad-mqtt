import json
import logging
import socket
import time
import types
import unittest
from unittest import mock

import alarmdecoder as AD

from ad_mqtt import poll
from ad_mqtt.Bridge import Bridge
from ad_mqtt.Client import Client
from ad_mqtt.Devices import Zone
from ad_mqtt.Discovery import Discovery
from ad_mqtt.Mqtt import Mqtt


def _make_zone(zone_num=25, entity="front_door", is_virtual=True):
    z = Zone(zone_num, entity, f"Zone {zone_num}", is_virtual=is_virtual)
    z.unique_id = f"admqtt_{entity}"
    return z


class TestStartupSafety(unittest.TestCase):
    def test_single_subscribe_and_discovery_on_mqtt_connect(self):
        mqtt = Mqtt(id="ad-mqtt-test")
        mqtt.client = mock.MagicMock()
        a_sock, b_sock = socket.socketpair()
        self.addCleanup(a_sock.close)
        self.addCleanup(b_sock.close)
        mqtt._fd = a_sock.fileno()

        z1 = _make_zone(25, "virt_a", is_virtual=True)
        z2 = _make_zone(26, "virt_b", is_virtual=True)
        zones = {25: z1, 26: z2}

        ad = mock.MagicMock()
        bridge = Bridge(mqtt, ad, "9876", zones, {})
        discovery = Discovery(mqtt, bridge, zones)

        bypass_disc = [
            p for t, p in discovery.messages
            if t == "homeassistant/switch/admqtt_alarm_panel_bypass/config"
        ][0]
        self.assertNotIn("retain", bypass_disc)

        mgr = poll.Manager()
        self.addCleanup(lambda: mgr.remove(mqtt))

        # Before CONNACK, mqtt.connected is False; Manager.add emits
        # signal_connected(True) prematurely and both Bridge & Discovery must ignore it.
        mqtt.connected = False
        mgr.add(mqtt, connected=True)
        mqtt.client.subscribe.assert_not_called()
        self.assertGreater(len(discovery.messages), 0)

        # Actual CONNACK sets connected=True and triggers exactly one subscribe/discovery pass.
        mqtt._on_connect(mqtt.client, None, {}, 0)
        self.assertEqual(mqtt.client.subscribe.call_count, 5)  # panel, chime, bypass + 2 virtual zones
        self.assertEqual(len(discovery.messages), 0)

    def test_client_paces_discrete_commands_and_flushes_on_open(self):
        a_sock, b_sock = socket.socketpair()
        self.addCleanup(a_sock.close)
        self.addCleanup(b_sock.close)
        a_sock.setblocking(False)
        b_sock.setblocking(False)

        client = Client("127.0.0.1", 10000, min_cmd_interval=0.6)
        client.socket = a_sock
        decoder = AD.AlarmDecoder(client)
        decoder._wire_events()

        mgr = poll.Manager()
        self.addCleanup(lambda: mgr.remove(client))

        with mock.patch("ad_mqtt.Client.time.time", return_value=100.0):
            decoder._on_open(client)
            self.assertEqual(client._write_buf, b"C\r")
            self.assertEqual(list(client._cmd_queue), [b"V\r"])
            self.assertTrue(client.has_pending_write())

        # Manager.add connects signal_needs_write and runs link.poll(), arming POLLOUT for C\r.
        mgr.add(client, connected=True)
        client.write_to_link(100.0)
        self.assertEqual(b_sock.recv(64), b"C\r")
        self.assertEqual(client._write_buf, b"")
        self.assertEqual(list(client._cmd_queue), [b"V\r"])

        # Queue a coalesced multi-zone burst while interval has not elapsed.
        with mock.patch("ad_mqtt.Client.time.time", return_value=100.1):
            client.write(b"L250\rL260\r")

        client.poll(100.59)
        self.assertEqual(client._write_buf, b"")

        # At t >= 100.6, exactly one discrete command moves to _write_buf.
        client.poll(100.60)
        self.assertEqual(client._write_buf, b"V\r")
        client.write_to_link(100.60)
        self.assertEqual(b_sock.recv(64), b"V\r")

        # Next commands are released one at a time >= 0.6s apart.
        client.poll(101.19)
        self.assertEqual(client._write_buf, b"")
        client.poll(101.20)
        self.assertEqual(client._write_buf, b"L250\r")
        client.write_to_link(101.20)
        self.assertEqual(b_sock.recv(64), b"L250\r")

        client.poll(101.80)
        self.assertEqual(client._write_buf, b"L260\r")
        client.write_to_link(101.80)
        self.assertEqual(b_sock.recv(64), b"L260\r")
        self.assertFalse(client.has_pending_write())

        self.assertNotIn("9876", client._format_cmd_for_log(b"98762"))
        self.assertIn("L250", client._format_cmd_for_log(b"L250\r"))

    def test_cb_virtual_fault_set_retained_and_redundant_guards(self):
        mqtt = mock.MagicMock()
        ad = mock.MagicMock()
        ad._device = mock.MagicMock()
        ad._device.is_connected.return_value = True

        zone = _make_zone(25, "basement_virtual", is_virtual=True)
        bridge = Bridge(mqtt, ad, "9876", {25: zone}, {})

        msg = types.SimpleNamespace(
            topic="alarm/sensor/admqtt_basement_virtual_fault/virtual/set",
            payload=b"OFF",
            retain=True,
        )
        bridge.cb_virtual_fault_set(None, None, msg, zone)
        mqtt.publish.assert_called_once()
        ad.clear_zone.assert_not_called()
        ad.fault_zone.assert_not_called()

        # Retained ON must still pass through when connected.
        msg_on_retained = types.SimpleNamespace(
            topic="alarm/sensor/admqtt_basement_virtual_fault/virtual/set",
            payload=b"ON",
            retain=True,
        )
        bridge.cb_virtual_fault_set(None, None, msg_on_retained, zone)
        ad.fault_zone.assert_called_once_with(25)

        # Non-retained OFF clears when faulted is None or True, and skips if already False.
        zone.faulted = False
        msg_off_live = types.SimpleNamespace(
            topic="alarm/sensor/admqtt_basement_virtual_fault/virtual/set",
            payload=b"OFF",
            retain=False,
        )
        bridge.cb_virtual_fault_set(None, None, msg_off_live, zone)
        ad.clear_zone.assert_not_called()

        zone.faulted = True
        bridge.cb_virtual_fault_set(None, None, msg_off_live, zone)
        ad.clear_zone.assert_called_once_with(25)

        # Disconnected AD skips fault_zone.
        ad.fault_zone.reset_mock()
        ad._device.is_connected.return_value = False
        msg_on_live = types.SimpleNamespace(
            topic="alarm/sensor/admqtt_basement_virtual_fault/virtual/set",
            payload=b"ON",
            retain=False,
        )
        bridge.cb_virtual_fault_set(None, None, msg_on_live, zone)
        ad.fault_zone.assert_not_called()

    def test_cb_panel_set_guards_and_pin_redaction(self):
        mqtt = mock.MagicMock()
        ad = mock.MagicMock()
        ad._device = mock.MagicMock()
        ad._device.is_connected.return_value = True
        bridge = Bridge(mqtt, ad, "9876", {}, {})

        payload = json.dumps({"action": "arm_away", "code": "9876"}).encode("utf-8")

        bridge.cb_panel_set(None, None, types.SimpleNamespace(
            topic="alarm/panel/set", payload=payload, retain=True
        ))
        ad.send.assert_not_called()

        ad._device.is_connected.return_value = False
        bridge.cb_panel_set(None, None, types.SimpleNamespace(
            topic="alarm/panel/set", payload=payload, retain=False
        ))
        ad.send.assert_not_called()

        ad._device.is_connected.return_value = True
        with self.assertLogs("ad_mqtt.Bridge", level=logging.INFO) as cm:
            bridge.cb_panel_set(None, None, types.SimpleNamespace(
                topic="alarm/panel/set", payload=payload, retain=False
            ))
        ad.send.assert_called_once_with("98762")
        self.assertFalse(any("9876" in line for line in cm.output))


if __name__ == "__main__":
    unittest.main()
