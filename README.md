<p align="center">
  <img src="assets/icon.png" width="160" alt="">
</p>

<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: light)"
            srcset="assets/title-light.svg">
    <img src="assets/title-dark.svg"
         height="48" alt="ugreen-leds-truenas">
  </picture>
</h1>

Front-panel LEDs for UGREEN DX/DXP NAS units running TrueNAS SCALE, with **no kernel module**:
power and network LEDs, plus one per drive bay, behaving the way UGOS drives them.

| LED | Behaviour |
| --- | --- |
| Power | steady |
| Network | steady with link, blinks on traffic like a switch port LED, off without link |
| Bay 1–n | steady while a SATA disk is present, blinks on disk I/O, **red while any ZFS pool is not `ONLINE`**, off when the bay is empty |

Set `UGREEN_IDLE=off` for a dark panel: the network and bay LEDs then light only to blink on
activity, and a bay still shows steady red while a pool is not `ONLINE`.

It installs as a **TrueNAS Custom App** from a single YAML paste. It survives TrueNAS updates,
because it never touches the read-only root filesystem.

**Tested:** UGREEN DXP4800 Plus on TrueNAS SCALE 25.04.2.6, and reported working on a DXP2800 (see
the compatibility table below). Other DX/DXP models use the same controller and should work; please
report back.

## Why not the existing options

The LED controller was reverse-engineered by
[miskcoo/ugreen_leds_controller](https://github.com/miskcoo/ugreen_leds_controller), which every
other guide builds on. Its main path is an out-of-tree kernel module (`led-ugreen`). On TrueNAS
that module has to be rebuilt against the exact kernel and re-installed after **every** update,
because the root filesystem is read-only and replaced wholesale — the single most-reported
problem in [upstream issue #13](https://github.com/miskcoo/ugreen_leds_controller/issues/13).
The cron-job alternative using the upstream CLI survives updates but only shows pool health every
few minutes, with no activity blinking.

The controller is just an I2C device (address `0x3a` on the Intel SMBus). This project speaks
the same wire protocol from userspace through the stock `i2c-dev` interface, in ~300 lines of
standard-library Python, packaged as a container. Nothing depends on the kernel version.

## Install on TrueNAS SCALE

1. **Load `i2c-dev` at boot.** The TrueNAS kernel ships it but doesn't load it, and a container
   can't `modprobe` on the host. **System → Advanced → Init/Shutdown Scripts → Add:**
   type *Command*, command `modprobe i2c-dev`, when *Pre Init*, enabled. Init scripts live in
   the TrueNAS config database, so this survives updates and is in your config backup.

   Load it now without rebooting, from **System → Shell**:

   ```bash
   sudo modprobe i2c-dev
   grep -l 'SMBus I801' /sys/class/i2c-dev/i2c-*/device/name   # the bus the daemon will pick
   ```

2. **Install the app.** **Apps → Discover Apps → Custom App → Install via YAML.** Name it
   `ugreen-leds` and paste [`ugreen-leds.yml`](ugreen-leds.yml) unchanged. The daemon is
   embedded in the YAML under `configs:`, so there is nothing to copy onto the NAS.

   Within a few seconds the power and network LEDs come on and the bay LEDs light, then flicker
   as the disks are read.

3. **Verify.**

   ```bash
   sudo docker logs ugreen-leds                                      # bus found; bay1=sda …
   sudo docker exec ugreen-leds python3 /app/ugreen_leds.py status    # per-LED controller state
   sudo dd if=/dev/sda of=/dev/null bs=1M count=512 iflag=direct      # bay 1 alone should blink
   ```

   If the wrong bay blinks, see *Bay mapping* below.

To change a setting later, edit the app's YAML in the UI and redeploy. The file has no
placeholders and no secrets, so pasting a newer `ugreen-leds.yml` over the running app's YAML is
safe.

## Settings

All optional, set as environment variables on the service in the YAML:

| Variable | Default | Meaning |
| --- | --- | --- |
| `UGREEN_BRIGHTNESS` | `64` | 0–255. UGOS runs the panel fairly dim. |
| `UGREEN_BAYS` | `ata1,ata2,ata3,ata4` | SATA ports in physical bay order (up to 8). Add ports for 6/8-bay units. |
| `UGREEN_NET_MIN_BYTES` | `1` | Bytes per sample before the network LED counts it as traffic. `65536` (~5 Mbit/s at the default poll) ignores background chatter; `1048576` blinks only for LAN-speed transfers. |
| `UGREEN_NET_IFACES` | all NICs with a device | Comma-separated interfaces for the network LED. |
| `UGREEN_COLOR_POWER` / `_NETDEV` / `_DISK` / `_FAIL` | white, white, white, red | `R,G,B` each 0–255. If a LED shows the wrong colour, try each channel alone (e.g. `0,255,0`). A channel that stays dark usually means that colour has failed in the LED itself, which happens to these RGB LEDs with age ([#5](https://github.com/pjrobot/ugreen-leds-truenas/issues/5), [Reddit](https://www.reddit.com/r/UgreenNASync/comments/1xftclu/2_years_in_and_the_green_leds_are_dying_out/)). Pick a colour that doesn't use it. |
| `UGREEN_POLL_SECONDS` | `0.1` | Activity sampling interval. |
| `UGREEN_HOLD_SECONDS` | `0.3` | Keep blinking this long after the last I/O. |
| `UGREEN_IDLE` | `on` | `off` leaves the network and bay LEDs dark when idle, so they only blink on activity. Power stays on, and a degraded pool still turns the bays steady red. |
| `UGREEN_RESCAN_SECONDS` | `30` | Disk/NIC/pool re-discovery and full LED re-sync. |
| `UGREEN_I2C_DEV` | auto | Force a `/dev/i2c-N` instead of detecting the SMBus I801 adapter. |

The container runs `privileged` (for the `/dev/i2c-*` nodes and the `I2C_SMBUS` ioctl — the same
posture as Scrutiny's disk passthrough) with `network_mode: host` (so the network LED sees the
host's NICs; nothing is published). It idles around 12 MiB under a 64 MB cap.

## Bay mapping

Bays are mapped by the SATA port in each disk's sysfs path (`ata1`…), which is stable across
boots unlike `/dev/sdX`. On the DXP4800 Plus `ata1`–`ata4` are bays 1–4 in order. Other models
may wire the ports differently — the DXP6800 Pro, for example, is known upstream to be
`ata3,ata4,ata5,ata6,ata1,ata2`. The `dd` in step 3 is the test: if the wrong bay blinks, run
`status` to see which disk is on which port and set `UGREEN_BAYS` to the ports in physical order.

## Compatibility

| Model | OS | Status |
| --- | --- | --- |
| DX4600 Pro | TrueNAS 27.0.1 | ✅ reported working by a user ([#5](https://github.com/pjrobot/ugreen-leds-truenas/issues/5)); that unit's power LED has lost its green, a hardware fault, not the model |
| DXP2800 | version not reported | ✅ reported working by a user ([#1](https://github.com/pjrobot/ugreen-leds-truenas/issues/1)) |
| DXP4800 Plus | TrueNAS SCALE 25.04.2.6 | ✅ tested |
| DXP8800 Plus | TrueNAS SCALE (version not reported), app v0.2.0 | ✅ reported working by a user ([#1](https://github.com/pjrobot/ugreen-leds-truenas/issues/1#issuecomment-6675425700)); correct disk mapping required |
| other DX/DXP | any Linux with `i2c-dev` | untested — same controller per upstream; please open an issue with your `status` output |

## Running without Docker

`ugreen_leds.py` is a standalone script (Python 3.8+, no dependencies) and the same code that is
embedded in the YAML. For Debian, Proxmox or any systemd host with a writable root, see
[`ugreen-leds.service`](ugreen-leds.service). Not recommended on TrueNAS, where the root
filesystem is reset on every update.

`UGREEN_DRY_RUN=1` logs the I2C frames instead of sending them, and `UGREEN_SYSFS` /
`UGREEN_PROCFS` point the discovery at a fixture tree, which is how it is tested without
hardware. `mise run test` runs the unit tests in [`tests/`](tests/) against a simulated LED
controller that speaks the wire protocol below (and drops commands on request, like the real
one under load); `mise run check` runs them too and confirms the YAML embeds the same daemon.
Without [mise](https://mise.jdx.dev), run the scripts directly: `mise-tasks/test`,
`mise-tasks/check`.

## How it works

Each command is a 12-byte SMBus I2C-block write to register *led id*:
`[id, 0xA0, 0x01, 0x00, 0x00, cmd, p1, p2, p3, p4, cksum_hi, cksum_lo]`, where the checksum is
the plain sum of bytes 1–9. Commands: `0x01` brightness, `0x02` colour (R,G,B), `0x03` on/off,
`0x04` blink and `0x05` breathe (cycle and on-time in ms, big-endian). Register `0x80` reads `1`
if the last command was accepted; an 11-byte block read from `0x81 + id` returns the LED's
state. LED ids: power 0, network 1, bays 2–9.

Blinking uses the controller's own hardware blink mode (100 ms on / 100 ms off), so an I/O burst
costs two writes — blink on, steady again — rather than one per sample. Activity is detected by
watching `/sys/block/<dev>/stat` and `/sys/class/net/<if>/statistics`; pool health comes from
`/proc/spl/kstat/zfs/<pool>/state`.

## Credits and licence

The protocol, the LED ids and the model-specific port orders come from
[miskcoo/ugreen_leds_controller](https://github.com/miskcoo/ugreen_leds_controller) (MIT), which
did all the reverse-engineering. This is an independent userspace implementation of that
protocol, MIT licensed — see [LICENSE](LICENSE).
