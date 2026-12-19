# NetControl: internet on/off for the house and per device, from Home Assistant

A Home Assistant add-on for the Pi (10.0.0.1). The Pi becomes the network's DHCP server
and gateway, and blocks internet per device by MAC address. It works with any router,
including your ISP box. Everything shows up in HA as normal switches, so you control it
from the HA app and dashboards.

## What you get in Home Assistant

**Device "Home Internet"**
| Entity | What it does |
|---|---|
| `switch` Internet | Turns internet off for the whole house |
| `select` Off schedule | An HA Schedule helper during which the whole house is off |
| `sensor` Status | `On` or `Off (reason)` |

**One device per phone, TV or computer** (named after its hostname; rename it in HA)
| Entity | What it does |
|---|---|
| `switch` Internet | Manual on/off for this device |
| `select` Block schedule | An HA Schedule helper during which this device is blocked |
| `switch` Always allowed | Never blocked: ignores house-off and schedules (e.g. your phone) |
| `sensor` Internet access | `Allowed` / `Blocked`; attribute `reason` says why, plus `ip`, `mac` |
| `binary_sensor` Connected | Seen on the network in the last 5 minutes |

A device is blocked if it's switched off, **or** its schedule is active, **or** the house is off,
unless "Always allowed" is on.

**Schedules** use HA's own Schedule helper (Settings → Devices & services → Helpers →
Create helper → Schedule), which has a weekly grid editor. Make e.g. "Kids bedtime" covering
Sun–Thu 22:00–07:00, then pick it in the device's *Block schedule* dropdown. One schedule
can be used by many devices. New helpers appear in the dropdowns within ~15 seconds.

## How the traffic flows (and why streaming isn't affected)

Devices still join the ISP router's Wi-Fi. The Pi's DHCP gives them an IP address with the Pi
as their gateway, so their **outgoing** packets go device → Pi → router. **Incoming** data
(the video stream) goes router → device directly and never touches the Pi. A wired Pi 4
handles this easily. If the Pi is down, devices lose internet until it's back (see *Rollback*).

## Install

1. **Mosquitto broker**: Settings → Add-ons → Add-on store → *Mosquitto broker* → Install → Start.
   Then Settings → Devices & services: the *MQTT* integration is discovered → Configure.
2. **Add this repository** to the add-on store: Settings → Add-ons → Add-on store → ⋮ (top right)
   → *Repositories* → add the URL below → Add.
   - The repository is private, so HA needs a GitHub token in the URL. On GitHub go to Settings →
     Developer settings → Fine-grained tokens → Generate, with **only this repository** and
     **Contents: Read-only**. Then add:
     `https://morfi11:YOUR_TOKEN@github.com/morfi11/ha-netcontrol`
   - Or make the repository public (it contains no secrets) and add
     `https://github.com/morfi11/ha-netcontrol`.
   - *Alternative without GitHub:* copy the `netcontrol` folder into the Pi's `addons` share
     (Samba share add-on) and it appears under *Local add-ons* after ⋮ → *Check for updates*.
3. Close the dialog, reload the store, find **NetControl** and Install it (it builds on the Pi,
   which takes a few minutes), then Start.
4. Turn on **Watchdog** on the add-on's Info tab, so it restarts itself if it ever stops.
5. Check the add-on's **Log** tab. You should see `MQTT connected` and `Firewall applied`.

At this point DHCP is still **off**. Nothing in the house has changed.

## Test with one phone first

1. On one phone: Wi-Fi settings → your network → IP settings **Static**:
   IP `10.0.0.50`, gateway `10.0.0.1`, prefix length 24, DNS `1.1.1.1`.
2. Browse a bit. The phone appears in HA as a new device within ~20 seconds (it's discovered
   from the Pi's ARP table).
3. Turn its *Internet* switch off: pages stop loading within a second. Turn it on: they work again.
4. Stream something on it to confirm quality is fine.
5. Set the phone back to DHCP when done.

## Go live (whole house)

1. **Pi static IP**: Settings → System → Network → your Ethernet adapter → IPv4 **Static**:
   address `10.0.0.1/24`, gateway = your ISP router's IP (often `10.0.0.138`; check the
   router's admin page), DNS = `1.1.1.1`. Do this even if it already looks fixed.
2. **Fixed addresses**: copy every reserved IP from the ISP router's DHCP page into the
   add-on's `static_leases` option (see *Fixed IP addresses* below). Check the pool
   `dhcp_start`–`dhcp_end` doesn't overlap them.
3. In the same Configuration tab set `dhcp_enabled: true` → Save → Restart the add-on,
   then go straight to step 4 so two DHCP servers don't run side by side for long.
4. In the **ISP router's admin page**:
   - **Turn off DHCP** on the LAN. Two DHCP servers on one network would hand out conflicting answers.
   - **Turn off IPv6 on the LAN** if there's an option. Otherwise devices can reach the
     internet over IPv6 straight through the router, bypassing the Pi.
5. Reconnect devices to Wi-Fi (or just wait; they pick up the Pi as gateway when their old
   lease renews). They appear in HA as they come online.
6. **Exclude infrastructure** from the house-off switch: set *Always allowed* on things that
   must keep working, such as cameras, Wi-Fi extenders or mesh nodes, and your own phone.

### Fixed IP addresses (printer, projector, ...)

Add one entry per device to `static_leases` in the add-on's Configuration tab (YAML mode):

```yaml
static_leases:
  - mac: "AA:BB:CC:DD:EE:01"
    ip: 10.0.0.20
    name: Printer
  - mac: "AA:BB:CC:DD:EE:02"
    ip: 10.0.0.21
    name: Projector
```

- The device always gets that IP from the Pi. `name` is optional and also becomes the device's name in HA.
- Fixed IPs may be outside the `dhcp_start`–`dhcp_end` pool, and it's tidier if they are (e.g. 10.0.0.2–99).
- MACs can be written with `:` or `-`, in any case.
- The Pi itself doesn't need an entry: its IP is set in HA's network settings (step 1).
- Devices whose IP is typed into the device itself (not reserved on the router) need nothing.
  Just keep those IPs outside the pool.

### Rollback
Turn DHCP back on in the ISP router, set `dhcp_enabled: false`, and reconnect devices to Wi-Fi.
Do the same if the Pi ever dies.

## Ideas for automations

```yaml
# "30 more minutes": a script that lifts the block for a device, then restores it
script:
  extra_30_min_kids_phone:
    sequence:
      - action: switch.turn_on
        target: { entity_id: switch.kids_phone_always_allowed }
      - delay: "00:30:00"
      - action: switch.turn_off
        target: { entity_id: switch.kids_phone_always_allowed }
```

A dashboard card with the house switch and the kids' devices:
```yaml
type: entities
title: Internet
entities:
  - switch.home_internet_internet
  - switch.kids_phone_internet
  - sensor.kids_phone_internet_access
  - switch.livingroomtv_internet
```
(Entity IDs depend on the device names HA assigns. Check them in Settings → Entities, search "netcontrol".)

## Limits worth knowing

- **Private / random MAC addresses**: Android and iPhone use a per-network random MAC
  that normally stays the same for your Wi-Fi, which works fine. If a phone is set to
  rotate it ("non-persistent" on Android, "Rotating" on iOS 18), it shows up as a new device each time.
  Set it to "Fixed"/"Use randomized MAC" (per-network) for your home network.
- **A tech-savvy kid** can set a static IP with the ISP router as the gateway and bypass the Pi.
  This can't be prevented without a router that supports blocking.
- **Cleaning up**: devices you delete in HA come back if they're still on the network. Guests'
  devices accumulate. You can disable them in HA; uninstalling and reinstalling the add-on resets its device list.
- Blocking only affects internet access. Local things (casting to the TV, printing, HA itself)
  keep working.

## Updating

When a new version is pushed here (the `version` in `netcontrol/config.yaml` goes up), HA shows
an *Update* button on the add-on. Your settings and device list are kept.

## Add-on options

| Option | Default | Meaning |
|---|---|---|
| `interface` | auto | Network interface (auto = the one with the default route) |
| `dhcp_enabled` | `false` | Run the DHCP server |
| `gateway_ip` | `10.0.0.1` | Gateway handed to devices; must be the Pi's own IP |
| `dhcp_start` / `dhcp_end` | `10.0.0.100`–`250` | Address pool |
| `netmask`, `lease_time` | `255.255.255.0`, `12h` | |
| `dns_servers` | `1.1.1.1`, `8.8.8.8` | DNS handed to devices (the router's IP works too) |
| `static_leases` | `[]` | Fixed IPs: list of `mac`, `ip`, optional `name` |
| `ignore_macs` | `[]` | MACs never listed or blocked |
