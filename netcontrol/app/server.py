"""NetControl: block internet access per device (by MAC) on a LAN where this
machine is the default gateway, controlled from Home Assistant.

Enforcement: an iptables chain NETCONTROL hooked into FORWARD.
Discovery:   dnsmasq lease file + the kernel ARP table.
HA:          entities via MQTT discovery; schedules are HA Schedule helpers
             (schedule.*), read through the Supervisor's Home Assistant API.
"""
import asyncio
import json
import logging
import os
import re
import shutil
import socket
import struct
import subprocess
import time
import urllib.request

import paho.mqtt.client as mqtt

DATA_DIR = os.environ.get("NETCONTROL_DATA", "/data")
STATE_FILE = os.path.join(DATA_DIR, "state.json")
LEASE_FILE = os.path.join(DATA_DIR, "dnsmasq.leases")
OPTIONS_FILE = os.path.join(DATA_DIR, "options.json")
DRY_RUN = os.environ.get("NETCONTROL_DRY_RUN") == "1"
HA_API = os.environ.get("NETCONTROL_HA_API", "http://supervisor/core/api")
ONLINE_WINDOW = 300  # seconds since last seen to count as online
SYNC_EVERY = 15
CHAIN = "NETCONTROL"
NONE = "None"
PREFIX = "netcontrol"
DISCOVERY = "homeassistant"
MAC_RE = re.compile(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")

log = logging.getLogger("netcontrol")


def load_options():
    try:
        with open(OPTIONS_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


# ---------------------------------------------------------------- state

class Store:
    def __init__(self, path):
        self.path = path
        self.data = {"internet_off": False, "house_schedule": "", "devices": {}}
        if os.path.exists(path):
            with open(path) as f:
                self.data.update(json.load(f))

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.data, f, indent=2)
        os.replace(tmp, self.path)

    @property
    def devices(self):
        return self.data["devices"]

    def device(self, mac):
        return self.devices.setdefault(mac, {
            "mac": mac, "hostname": "", "ip": "", "blocked": False, "exempt": False,
            "schedule": "", "last_seen": 0, "first_seen": int(time.time()),
        })


# ---------------------------------------------------------------- discovery

def read_leases(path=LEASE_FILE):
    out = []
    try:
        with open(path) as f:
            for line in f:
                p = line.split()
                if len(p) >= 4 and MAC_RE.match(p[1].lower()):
                    out.append({"mac": p[1].lower(), "ip": p[2],
                                "hostname": "" if p[3] == "*" else p[3]})
    except OSError:
        pass
    return out


def read_arp(iface):
    out = []
    try:
        with open("/proc/net/arp") as f:
            next(f)
            for line in f:
                p = line.split()
                # flags 0x2 = complete entry
                if len(p) >= 6 and p[2] == "0x2" and p[5] == iface and MAC_RE.match(p[3].lower()):
                    out.append({"mac": p[3].lower(), "ip": p[0]})
    except OSError:
        pass
    return out


def discover(store, iface, exclude_macs, exclude_ips=(), names=None):
    """Update devices from leases/ARP. Returns True if a new device appeared."""
    now = int(time.time())
    new = False
    names = names or {}
    for entry in read_leases() + read_arp(iface):
        mac = entry["mac"]
        if mac in exclude_macs or entry.get("ip") in exclude_ips:
            continue
        if mac not in store.devices:
            new = True
            log.info("New device %s (%s)", mac, entry.get("hostname") or entry.get("ip"))
        d = store.device(mac)
        d["ip"] = entry.get("ip") or d["ip"]
        if names.get(mac):
            d["hostname"] = names[mac]
        elif entry.get("hostname"):
            d["hostname"] = entry["hostname"]
        d["last_seen"] = now
    if new:
        store.save()
    return new


def default_route():
    """(interface, gateway ip) of the default route."""
    try:
        with open("/proc/net/route") as f:
            next(f)
            for line in f:
                p = line.split()
                if p[1] == "00000000":
                    return p[0], socket.inet_ntoa(struct.pack("<L", int(p[2], 16)))
    except (OSError, ValueError):
        pass
    return "eth0", ""


def own_mac(iface):
    try:
        with open(f"/sys/class/net/{iface}/address") as f:
            return f.read().strip().lower()
    except OSError:
        return ""


# ---------------------------------------------------------------- HA schedules

def fetch_schedules():
    """Return {entity_id: {"name": friendly name, "on": bool}} for HA schedule helpers,
    or None if Home Assistant can't be reached."""
    token = os.environ.get("SUPERVISOR_TOKEN", "")
    req = urllib.request.Request(f"{HA_API}/states", headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            states = json.load(r)
    except Exception as e:  # noqa: BLE001 - any failure means "unknown"
        log.warning("Can't read schedules from Home Assistant: %s", e)
        return None
    return {s["entity_id"]: {"name": s.get("attributes", {}).get("friendly_name") or s["entity_id"],
                             "on": s.get("state") == "on"}
            for s in states if s.get("entity_id", "").startswith("schedule.")}


def evaluate(store, schedules):
    """Return (house_off_reason or None, {mac: reason}) — the effective block decisions."""
    def sched_reason(entity_id):
        s = schedules.get(entity_id) if entity_id else None
        return f"Schedule: {s['name']}" if s and s["on"] else None

    house = "Turned off" if store.data["internet_off"] else sched_reason(store.data["house_schedule"])
    blocked = {}
    for mac, d in store.devices.items():
        if d.get("exempt"):
            continue
        reason = ("Blocked manually" if d.get("blocked") else None) \
            or sched_reason(d.get("schedule")) or (f"House: {house}" if house else None)
        if reason:
            blocked[mac] = reason
    return house, blocked


# ---------------------------------------------------------------- firewall

class Firewall:
    def __init__(self, iface):
        self.iface = iface
        self.cmd = self._pick_binary()
        self.last = None

    @staticmethod
    def _pick_binary():
        if DRY_RUN:
            return "iptables"
        # Use the same backend Docker uses on this host, or rules won't interact correctly.
        for b in ("iptables-legacy", "iptables-nft"):
            if shutil.which(b):
                r = subprocess.run([b, "-S", "FORWARD"], capture_output=True, text=True)
                if r.returncode == 0 and "DOCKER" in r.stdout:
                    return b
        return "iptables-nft" if shutil.which("iptables-nft") else "iptables"

    def _run(self, *args, check=True):
        cmd = [self.cmd, "-w", *args]
        if DRY_RUN:
            log.debug("DRY: %s", " ".join(cmd))
            return subprocess.CompletedProcess(cmd, 0 if check else 1, "", "")
        return subprocess.run(cmd, capture_output=True, text=True, check=check)

    def setup(self):
        log.info("Using %s on interface %s", self.cmd, self.iface)
        self._run("-N", CHAIN, check=False)
        self.ensure_hooks()
        if not DRY_RUN:
            try:
                with open("/proc/sys/net/ipv4/ip_forward", "w") as f:
                    f.write("1")
            except OSError:
                log.info("Can't write ip_forward (normally already 1 on Docker hosts)")

    def ensure_hooks(self):
        if self._run("-C", "FORWARD", "-j", CHAIN, check=False).returncode != 0:
            self._run("-I", "FORWARD", "1", "-j", CHAIN)
        # The Pi forwards on the same interface the client is on. Without this the kernel
        # sends ICMP redirects telling clients to skip the Pi and go straight to the router.
        redirect = ["OUTPUT", "-o", self.iface, "-p", "icmp", "--icmp-type", "redirect", "-j", "DROP"]
        if self._run("-C", *redirect, check=False).returncode != 0:
            self._run("-I", *redirect)

    def apply(self, house_off, blocked_macs, exempt_macs):
        key = (bool(house_off), tuple(sorted(blocked_macs)), tuple(sorted(exempt_macs)))
        self.ensure_hooks()
        if key == self.last:
            return
        self._run("-F", CHAIN)
        base = ["-A", CHAIN, "-i", self.iface]
        for mac in sorted(exempt_macs):
            self._run(*base, "-m", "mac", "--mac-source", mac, "-j", "ACCEPT")
        for mac in sorted(blocked_macs):
            self._run(*base, "-m", "mac", "--mac-source", mac, "-j", "DROP")
        if house_off:
            # also covers devices that appeared since the last discovery pass
            self._run(*base, "-j", "DROP")
        # Docker sets FORWARD policy to DROP; let normal LAN->router traffic through.
        self._run(*base, "-o", self.iface, "-j", "ACCEPT")
        self.last = key
        log.info("Firewall applied: house_off=%s blocked=%s", bool(house_off), sorted(blocked_macs))


# ---------------------------------------------------------------- MQTT / HA entities

class Mqtt:
    """Publishes HA discovery + state, and forwards commands to the asyncio loop."""

    def __init__(self, loop, on_command):
        self.loop = loop
        self.on_command = on_command
        self.sent = {}  # topic -> last payload, to publish only changes
        self.connected = asyncio.Event()
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="netcontrol")
        if os.environ.get("MQTT_USER"):
            c.username_pw_set(os.environ["MQTT_USER"], os.environ.get("MQTT_PASSWORD", ""))
        c.will_set(f"{PREFIX}/status", "offline", retain=True)
        c.on_connect = self._on_connect
        c.on_message = self._on_message
        c.on_disconnect = lambda *a: log.warning("MQTT disconnected")
        self.client = c

    def start(self):
        host = os.environ.get("MQTT_HOST", "core-mosquitto")
        port = int(os.environ.get("MQTT_PORT", "1883"))
        log.info("Connecting to MQTT %s:%d", host, port)
        self.client.connect_async(host, port, keepalive=60)
        self.client.loop_start()

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        if reason_code.is_failure:
            log.error("MQTT connect failed: %s", reason_code)
            return
        log.info("MQTT connected")
        client.subscribe(f"{PREFIX}/+/+/set")
        client.subscribe(f"{DISCOVERY}/status")
        client.publish(f"{PREFIX}/status", "online", retain=True)
        self.sent.clear()  # republish everything after a (re)connect
        self.loop.call_soon_threadsafe(self.connected.set)

    def _on_message(self, client, userdata, msg):
        payload = msg.payload.decode(errors="replace")
        if msg.topic == f"{DISCOVERY}/status":
            if payload == "online":  # HA restarted: send discovery again
                self.sent.clear()
                self.loop.call_soon_threadsafe(self.on_command, None, None, None)
            return
        _, obj, field, _ = msg.topic.split("/")
        self.loop.call_soon_threadsafe(self.on_command, obj, field, payload)

    def publish(self, topic, payload, retain=True):
        if not isinstance(payload, str):
            payload = json.dumps(payload)
        if self.sent.get(topic) == payload:
            return
        self.client.publish(topic, payload, retain=retain)
        self.sent[topic] = payload

    def remove(self, topic):
        self.client.publish(topic, "", retain=True)
        self.sent.pop(topic, None)


def mac_id(mac):
    return mac.replace(":", "")


def device_label(d):
    return d.get("hostname") or d["mac"].upper()


class App:
    def __init__(self, loop):
        opts = load_options()
        route_iface, self.router_ip = default_route()
        self.iface = opts.get("interface") or os.environ.get("NETCONTROL_IFACE") or route_iface
        self.ignore = {own_mac(self.iface)} | {m.lower() for m in opts.get("ignore_macs", [])}
        # names given to static leases become the device names in HA
        self.names = {l["mac"].strip().lower().replace("-", ":"): l["name"].strip()
                      for l in opts.get("static_leases", []) if l.get("name")}
        self.store = Store(STATE_FILE)
        self.fw = Firewall(self.iface)
        self.schedules = {}
        self.mqtt = Mqtt(loop, self.handle_command)
        self.wake = asyncio.Event()

    # ---- commands from HA (runs on the event loop thread)
    def handle_command(self, obj, field, payload):
        if obj is not None:
            log.info("Command %s/%s = %s", obj, field, payload)
            on = payload.upper() == "ON"
            if obj == "house":
                if field == "internet":
                    self.store.data["internet_off"] = not on
                elif field == "schedule":
                    self.store.data["house_schedule"] = self.option_to_entity(payload)
            else:
                d = next((d for m, d in self.store.devices.items() if mac_id(m) == obj), None)
                if d is None:
                    return
                if field == "internet":
                    d["blocked"] = not on
                elif field == "exempt":
                    d["exempt"] = on
                elif field == "schedule":
                    d["schedule"] = self.option_to_entity(payload)
            self.store.save()
        self.wake.set()

    # ---- schedule select options: friendly names, made unique
    def schedule_options(self):
        names, seen = {}, set()
        for eid, s in sorted(self.schedules.items(), key=lambda kv: kv[1]["name"].lower()):
            label = s["name"] if s["name"] not in seen else f"{s['name']} ({eid})"
            seen.add(label)
            names[label] = eid
        return names

    def option_to_entity(self, label):
        return self.schedule_options().get(label, "")

    def entity_to_option(self, eid):
        for label, e in self.schedule_options().items():
            if e == eid:
                return label
        return NONE

    # ---- main loop
    async def run(self):
        self.fw.setup()
        self.mqtt.start()
        while True:
            try:
                await self.sync()
            except Exception:
                log.exception("sync failed")
            self.wake.clear()
            try:
                await asyncio.wait_for(self.wake.wait(), SYNC_EVERY)
            except asyncio.TimeoutError:
                pass

    async def sync(self):
        fetched = await asyncio.to_thread(fetch_schedules)
        if fetched is not None:
            self.schedules = fetched
        discover(self.store, self.iface, self.ignore, {self.router_ip}, self.names)
        house, blocked = evaluate(self.store, self.schedules)
        exempt = [m for m, d in self.store.devices.items() if d.get("exempt")]
        await asyncio.to_thread(self.fw.apply, house, list(blocked), exempt)
        if self.mqtt.connected.is_set():
            self.publish(house, blocked)

    def publish(self, house, blocked):
        m = self.mqtt
        options = [NONE] + list(self.schedule_options())
        avail = {"availability_topic": f"{PREFIX}/status"}
        hub = {"identifiers": [f"{PREFIX}_house"], "name": "Home Internet", "manufacturer": "NetControl"}

        def entity(component, obj, field, name, device, **extra):
            uid = f"{PREFIX}_{obj}_{field}"
            cfg = {"name": name, "unique_id": uid, "device": device,
                   "state_topic": f"{PREFIX}/{obj}/{field}/state", **avail, **extra}
            if component in ("switch", "select"):
                cfg["command_topic"] = f"{PREFIX}/{obj}/{field}/set"
            m.publish(f"{DISCOVERY}/{component}/{PREFIX}_{obj}/{field}/config", cfg)

        # whole house
        entity("switch", "house", "internet", "Internet", hub, icon="mdi:web")
        entity("select", "house", "schedule", "Off schedule", hub, options=options,
               icon="mdi:calendar-clock", entity_category="config")
        entity("sensor", "house", "status", "Status", hub, icon="mdi:router-network")
        m.publish(f"{PREFIX}/house/internet/state", "OFF" if self.store.data["internet_off"] else "ON")
        m.publish(f"{PREFIX}/house/schedule/state", self.entity_to_option(self.store.data["house_schedule"]))
        m.publish(f"{PREFIX}/house/status/state", f"Off ({house})" if house else "On")

        now = int(time.time())
        for mac, d in self.store.devices.items():
            obj = mac_id(mac)
            dev = {"identifiers": [f"{PREFIX}_{obj}"], "connections": [["mac", mac]],
                   "name": device_label(d), "via_device": f"{PREFIX}_house"}
            entity("switch", obj, "internet", "Internet", dev, icon="mdi:web")
            entity("sensor", obj, "access", "Internet access", dev, icon="mdi:shield-lock-outline",
                   json_attributes_topic=f"{PREFIX}/{obj}/attrs/state")
            entity("binary_sensor", obj, "online", "Connected", dev, device_class="connectivity",
                   entity_category="diagnostic")
            entity("select", obj, "schedule", "Block schedule", dev, options=options,
                   icon="mdi:calendar-clock", entity_category="config")
            entity("switch", obj, "exempt", "Always allowed", dev, icon="mdi:shield-star-outline",
                   entity_category="config")
            m.publish(f"{PREFIX}/{obj}/internet/state", "OFF" if d.get("blocked") else "ON")
            m.publish(f"{PREFIX}/{obj}/access/state", "Blocked" if mac in blocked else "Allowed")
            m.publish(f"{PREFIX}/{obj}/attrs/state",
                      {"reason": blocked.get(mac, ""), "mac": mac, "ip": d.get("ip", ""),
                       "hostname": d.get("hostname", "")})
            m.publish(f"{PREFIX}/{obj}/online/state",
                      "ON" if now - d.get("last_seen", 0) < ONLINE_WINDOW else "OFF")
            m.publish(f"{PREFIX}/{obj}/schedule/state", self.entity_to_option(d.get("schedule")))
            m.publish(f"{PREFIX}/{obj}/exempt/state", "ON" if d.get("exempt") else "OFF")


async def main():
    logging.basicConfig(level=logging.DEBUG if DRY_RUN else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("paho").setLevel(logging.WARNING)
    await App(asyncio.get_running_loop()).run()


if __name__ == "__main__":
    asyncio.run(main())
