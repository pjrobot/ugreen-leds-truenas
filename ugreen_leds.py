#!/usr/bin/env python3
"""ugreen-leds — userspace front-panel LED daemon for UGREEN DXP NAS units.

Speaks to the LED controller (I2C address 0x3a on the Intel SMBus I801 adapter) through
the stock i2c-dev interface, using the wire protocol documented and reverse-engineered by
miskcoo/ugreen_leds_controller (cli/ugreen_leds.cpp and kmod/led-ugreen.c). No out-of-tree
kernel module, so nothing to rebuild when TrueNAS ships a new kernel.

Behaviour, mirroring UGOS:
  power    steady
  netdev   steady while a physical NIC has carrier, blinks on traffic like a switch
           port LED, off with no link
  disk1-4  steady while a SATA disk is present in the bay, blinks on I/O, red while any
           ZFS pool is not ONLINE, off for an empty bay

With UGREEN_IDLE=off the network and disk LEDs are dark when idle and only blink on
activity; a bay still shows steady red while a pool is not ONLINE.

Blinking is done by the controller's own hardware blink mode, so an I/O burst costs two
I2C writes (blink on, steady again), not one per poll.

Usage:  ugreen_leds.py            run the daemon (foreground, logs to stdout)
        ugreen_leds.py status     print what it detects and each LED's controller state

Environment (all optional):
  UGREEN_I2C_DEV          /dev/i2c-N to use; default auto-detects the SMBus I801 adapter
  UGREEN_BAYS             SATA ports in bay order, default ata1,ata2,ata3,ata4
  UGREEN_NET_IFACES       NICs for the network LED, default every interface with a device
  UGREEN_BRIGHTNESS       0-255, default 64
  UGREEN_COLOR_POWER / _NETDEV / _DISK / _FAIL   R,G,B; defaults white, white, white, red
  UGREEN_POLL_SECONDS     activity sampling interval, default 0.1
  UGREEN_HOLD_SECONDS     keep blinking this long after the last I/O, default 0.3
  UGREEN_IDLE             on|off: network and disk LEDs steady or dark when idle, default on
  UGREEN_NET_MIN_BYTES    bytes per sample before the network LED counts it as traffic,
                          default 1 (any packet, like a switch port LED); 65536 is
                          ~5 Mbit/s at the default poll if you want background
                          chatter ignored
  UGREEN_RESCAN_SECONDS   disk/NIC/pool re-discovery and full LED re-sync, default 30
  UGREEN_SYSFS / UGREEN_PROCFS   roots for /sys and /proc (test fixtures)
  UGREEN_DRY_RUN=1        log I2C frames instead of sending them (no hardware needed)
"""
import ctypes
import errno
import fcntl
import glob
import os
import re
import signal
import struct
import sys
import time

# ----------------------------------------------------------------- configuration
LEVEL_MAX = 255   # top of the controller's brightness and per-channel colour range
MAX_BAYS = 8      # disk LEDs the controller has ids for (disk1-disk8)


def _env(name, default):
    return os.environ.get(name, default)


def _rgb(value):
    parts = tuple(int(p) for p in value.split(","))
    if len(parts) != 3 or not all(0 <= p <= LEVEL_MAX for p in parts):
        raise SystemExit(f"bad colour {value!r}: want R,G,B with each 0-{LEVEL_MAX}")
    return parts


# Bumped with each release tag (vX.Y.Z), so a log pasted into an issue says which code ran.
VERSION = "0.3.1"

SYSFS = _env("UGREEN_SYSFS", "/sys")
PROCFS = _env("UGREEN_PROCFS", "/proc")
I2C_DEV = _env("UGREEN_I2C_DEV", "")
DRY_RUN = _env("UGREEN_DRY_RUN", "") == "1"
BAYS = [b.strip() for b in _env("UGREEN_BAYS", "ata1,ata2,ata3,ata4").split(",")]
if len(BAYS) > MAX_BAYS:
    raise SystemExit(f"UGREEN_BAYS supports up to {MAX_BAYS} bays (got {len(BAYS)})")
NET_IFACES = [n.strip() for n in _env("UGREEN_NET_IFACES", "").split(",") if n.strip()]
BRIGHTNESS = max(0, min(LEVEL_MAX, int(_env("UGREEN_BRIGHTNESS", "64"))))
COLOR_POWER = _rgb(_env("UGREEN_COLOR_POWER", "255,255,255"))
COLOR_NETDEV = _rgb(_env("UGREEN_COLOR_NETDEV", "255,255,255"))
COLOR_DISK = _rgb(_env("UGREEN_COLOR_DISK", "255,255,255"))
COLOR_FAIL = _rgb(_env("UGREEN_COLOR_FAIL", "255,0,0"))
POLL = float(_env("UGREEN_POLL_SECONDS", "0.1"))
HOLD = float(_env("UGREEN_HOLD_SECONDS", "0.3"))
IDLE = _env("UGREEN_IDLE", "on").strip().lower()
if IDLE not in ("on", "off"):
    raise SystemExit(f"bad UGREEN_IDLE {IDLE!r}: want on or off")
NET_MIN_BYTES = max(1, int(_env("UGREEN_NET_MIN_BYTES", "1")))
RESCAN = float(_env("UGREEN_RESCAN_SECONDS", "30"))
BLINK_ON_MS, BLINK_OFF_MS = 100, 100   # upstream's ledtrig-oneshot defaults

LED_IDS = {"power": 0, "netdev": 1}
LED_IDS.update({f"disk{i}": 1 + i for i in range(1, MAX_BAYS + 1)})
UGREEN_I2C_ADDR = 0x3A


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


# ----------------------------------------------------------------- i2c-dev / SMBus
I2C_SLAVE = 0x0703
I2C_SMBUS = 0x0720
I2C_SMBUS_WRITE, I2C_SMBUS_READ = 0, 1
I2C_SMBUS_BYTE_DATA = 2
I2C_SMBUS_I2C_BLOCK_DATA = 8
I2C_SMBUS_BLOCK_MAX = 32


class _SmbusData(ctypes.Union):
    _fields_ = [("byte", ctypes.c_uint8), ("word", ctypes.c_uint16),
                ("block", ctypes.c_uint8 * (I2C_SMBUS_BLOCK_MAX + 2))]


class _SmbusIoctlData(ctypes.Structure):
    _fields_ = [("read_write", ctypes.c_uint8), ("command", ctypes.c_uint8),
                ("size", ctypes.c_uint32), ("data", ctypes.POINTER(_SmbusData))]


class I2CDevice:
    """Minimal i2c-dev client: the three SMBus transfers the LED controller needs."""

    def __init__(self, path, addr):
        self.fd = os.open(path, os.O_RDWR)
        fcntl.ioctl(self.fd, I2C_SLAVE, addr)

    def _xfer(self, read_write, command, size, data):
        msg = _SmbusIoctlData(read_write, command, size, ctypes.pointer(data))
        fcntl.ioctl(self.fd, I2C_SMBUS, msg)

    def write_i2c_block(self, command, payload):
        data = _SmbusData()
        data.block[0] = len(payload)
        for i, b in enumerate(payload):
            data.block[i + 1] = b
        self._xfer(I2C_SMBUS_WRITE, command, I2C_SMBUS_I2C_BLOCK_DATA, data)

    def read_i2c_block(self, command, length):
        data = _SmbusData()
        data.block[0] = length
        self._xfer(I2C_SMBUS_READ, command, I2C_SMBUS_I2C_BLOCK_DATA, data)
        return bytes(data.block[1:1 + length])

    def read_byte(self, command):
        data = _SmbusData()
        self._xfer(I2C_SMBUS_READ, command, I2C_SMBUS_BYTE_DATA, data)
        return data.byte


def find_i2c_bus():
    """Return the /dev/i2c-N behind the Intel SMBus, the way the upstream CLI finds it."""
    if I2C_DEV:
        return I2C_DEV
    for entry in sorted(glob.glob(f"{SYSFS}/class/i2c-dev/i2c-*")):
        try:
            with open(f"{entry}/device/name") as fh:
                name = fh.read().strip()
        except OSError:
            continue
        if name.startswith("SMBus I801 adapter"):
            return "/dev/" + os.path.basename(entry)
    return None


def bus_busy(exc):
    """True for the transient errors i2c-dev returns while another transfer holds the bus."""
    return exc.errno in (errno.EAGAIN, errno.EBUSY)


# ----------------------------------------------------------------- LED controller
class Controller:
    """The UGREEN LED controller's command set.

    Every write is a 12-byte frame sent as an SMBus I2C-block write to register <led id>:
      [id, 0xA0, 0x01, 0x00, 0x00, cmd, p1, p2, p3, p4, cksum_hi, cksum_lo]
    where cksum is the plain sum of bytes 1..9 (the id is excluded — both upstream
    implementations agree on that). Register 0x80 then reads 1 if the controller
    accepted the command. Status is an 11-byte I2C-block read from 0x81 + id:
      [mode, brightness, r, g, b, t_cycle (2), t_on (2), cksum (2)], big-endian,
    with cksum the plain sum of the first 9 bytes.
    """

    CMD_BRIGHTNESS, CMD_COLOR, CMD_ONOFF, CMD_BLINK, CMD_BREATH = 0x01, 0x02, 0x03, 0x04, 0x05
    CMD_RETRIES = 5
    MODES = {0: "off", 1: "on", 2: "blink", 3: "breath"}

    FRAME_HEADER = [0xA0, 0x01, 0x00, 0x00]   # fixed bytes between the LED id and cmd
    PARAM_COUNT = 4                            # p1-p4, zero-padded
    REG_ACCEPTED = 0x80                        # reads ACCEPTED after a command is taken
    ACCEPTED = 1
    REG_STATUS = 0x81                          # + LED id
    STATUS_FORMAT = ">5B3H"                    # mode, brightness, r, g, b, t_cycle, t_on, cksum
    STATUS_LEN = struct.calcsize(STATUS_FORMAT)
    STATUS_CKSUM_LEN = 2

    # Pacing, from upstream's kmod: before the first write, between retries, and between a
    # write and reading REG_ACCEPTED.
    WRITE_DELAY_SECONDS = 0.001
    RETRY_DELAY_SECONDS = 0.03
    ACK_DELAY_SECONDS = 0.002

    def __init__(self, dev):
        self.dev = dev

    def _command(self, led, cmd, params=()):
        params = list(params) + [0] * (self.PARAM_COUNT - len(params))
        body = self.FRAME_HEADER + [cmd] + params
        cksum = sum(body)
        frame = [led] + body + [(cksum >> 8) & 0xFF, cksum & 0xFF]
        if DRY_RUN:
            log("i2c write " + " ".join(f"{b:02x}" for b in frame))
            return True
        # The controller is a slow MCU: it wants a moment before taking a frame and another
        # before 0x80 reflects it, and it still drops the odd frame. Same pacing and retry
        # budget as upstream's kmod (ugreen_led_change_state_robust).
        # A busy bus (another process, e.g. `status` beside the daemon, mid-transfer) counts as
        # a dropped frame and is retried the same way.
        for attempt in range(self.CMD_RETRIES):
            time.sleep(self.WRITE_DELAY_SECONDS if attempt == 0 else self.RETRY_DELAY_SECONDS)
            try:
                self.dev.write_i2c_block(led, frame)
                time.sleep(self.ACK_DELAY_SECONDS)
                if self.dev.read_byte(self.REG_ACCEPTED) == self.ACCEPTED:
                    return True
            except OSError as exc:
                if not bus_busy(exc):
                    raise
        return False

    def on(self, led):
        return self._command(led, self.CMD_ONOFF, [1])

    def off(self, led):
        return self._command(led, self.CMD_ONOFF, [0])

    def brightness(self, led, value):
        return self._command(led, self.CMD_BRIGHTNESS, [value])

    def color(self, led, rgb):
        return self._command(led, self.CMD_COLOR, list(rgb))

    def blink(self, led, t_on_ms, t_off_ms):
        cycle = (t_on_ms + t_off_ms) & 0xFFFF
        return self._command(led, self.CMD_BLINK,
                             [cycle >> 8, cycle & 0xFF, t_on_ms >> 8, t_on_ms & 0xFF])

    def status(self, led):
        if DRY_RUN:
            return None
        # `status` usually runs beside the daemon, so the bus can be busy; retry like _command.
        for attempt in range(self.CMD_RETRIES):
            if attempt:
                time.sleep(self.RETRY_DELAY_SECONDS)
            try:
                raw = self.dev.read_i2c_block(self.REG_STATUS + led, self.STATUS_LEN)
                break
            except OSError as exc:
                if not bus_busy(exc) or attempt == self.CMD_RETRIES - 1:
                    raise
        if len(raw) != self.STATUS_LEN:
            return None
        mode, brightness, r, g, b, t_cycle, t_on, cksum = struct.unpack(self.STATUS_FORMAT, raw)
        expected = sum(raw[:-self.STATUS_CKSUM_LEN])
        if expected == 0 or cksum != expected:
            return None
        return {"mode": self.MODES.get(mode, f"?{mode}"), "brightness": brightness,
                "rgb": (r, g, b), "t_on": t_on, "t_off": t_cycle - t_on}


class Led:
    """Desired-state cache for one LED, so the bus only sees changes."""

    # Under load the controller still drops the odd command after all 5 tries; it is resent
    # next tick and upstream's kmod only reports it with verbose=1. A LED that stays rejected
    # this many ticks running is stuck, though, and worth a log line.
    STUCK_TICKS = 10

    def __init__(self, ctl, name):
        self.ctl, self.name, self.id = ctl, name, LED_IDS[name]
        self.mode = self.rgb = self.brightness = None
        self.rejected_ticks = 0

    def apply(self, mode, rgb, force=False):
        if force:
            self.mode = self.rgb = self.brightness = None
        # Only cache what the controller accepted, so a rejected command is resent next tick.
        rejected = []
        if self.brightness != BRIGHTNESS:
            if self.ctl.brightness(self.id, BRIGHTNESS):
                self.brightness = BRIGHTNESS
            else:
                rejected.append("brightness")
        if mode != "off" and self.rgb != rgb:
            if self.ctl.color(self.id, rgb):
                self.rgb = rgb
            else:
                rejected.append("colour")
        if self.mode != mode:
            if mode == "off":
                ok = self.ctl.off(self.id)
            elif mode == "on":
                ok = self.ctl.on(self.id)
            else:
                ok = self.ctl.blink(self.id, BLINK_ON_MS, BLINK_OFF_MS)
            if ok:
                self.mode = mode
            else:
                rejected.append(mode)
        if rejected:
            self.rejected_ticks += 1
            if self.rejected_ticks == self.STUCK_TICKS:
                log(f"{self.name}: controller has rejected {', '.join(rejected)} "
                    f"{self.STUCK_TICKS} ticks running; still retrying")
        else:
            if self.rejected_ticks >= self.STUCK_TICKS:
                log(f"{self.name}: controller accepting commands again")
            self.rejected_ticks = 0


# ----------------------------------------------------------------- host discovery
_ATA_RE = re.compile(r"/(ata\d+)/")


def scan_bays():
    """Map bay number → block device for every SATA disk, by the ATA port in its sysfs path.

    /sys/block/sdX → ../devices/pci.../ataN/host.../block/sdX. ataN is stable across
    boots (it's the controller port), unlike /dev/sdX. The DXP4800 Plus wires ata1-4 to
    bays 1-4 in order (upstream applies no override for it; the gist users confirm).
    """
    bays = {}
    for path in sorted(glob.glob(f"{SYSFS}/block/sd*")):
        try:
            target = os.readlink(path)
        except OSError:
            continue
        match = _ATA_RE.search(target)
        if match and match.group(1) in BAYS:
            bays[BAYS.index(match.group(1)) + 1] = os.path.basename(path)
    return bays


def scan_nics():
    if NET_IFACES:
        return NET_IFACES
    return sorted(os.path.basename(p) for p in glob.glob(f"{SYSFS}/class/net/*")
                  if os.path.exists(f"{p}/device"))


def _read(path, default=""):
    try:
        with open(path) as fh:
            return fh.read().strip()
    except OSError:
        return default


def disk_stat(dev):
    return _read(f"{SYSFS}/block/{dev}/stat")


def net_bytes(nics):
    return sum(int(_read(f"{SYSFS}/class/net/{n}/statistics/{d}_bytes", "0") or 0)
               for n in nics for d in ("rx", "tx"))


def net_carrier(nics):
    return any(_read(f"{SYSFS}/class/net/{n}/carrier") == "1" for n in nics)


def degraded_pools():
    return sorted(os.path.basename(os.path.dirname(p))
                  for p in glob.glob(f"{PROCFS}/spl/kstat/zfs/*/state")
                  if _read(p) != "ONLINE")


# ----------------------------------------------------------------- main loop
def open_controller():
    bus = find_i2c_bus()
    if bus is None and not DRY_RUN:
        raise SystemExit("no SMBus I801 adapter under /sys/class/i2c-dev — is i2c-dev "
                         "loaded? (Pre Init task: modprobe i2c-dev)")
    log(f"LED controller: {bus or 'dry-run'} addr 0x{UGREEN_I2C_ADDR:02x}")
    return Controller(None if DRY_RUN else I2CDevice(bus, UGREEN_I2C_ADDR))


def print_status(ctl):
    bays, nics, bad = scan_bays(), scan_nics(), degraded_pools()
    for bay in range(1, len(BAYS) + 1):
        print(f"bay{bay} ({BAYS[bay - 1]}): {bays.get(bay, '- empty -')}")
    print(f"network LED NICs: {', '.join(nics) or 'none'}; carrier: {net_carrier(nics)}")
    print(f"pools not ONLINE: {', '.join(bad) or 'none'}")
    for name in ["power", "netdev"] + [f"disk{i}" for i in range(1, len(BAYS) + 1)]:
        try:
            state = ctl.status(LED_IDS[name])
        except OSError as exc:
            if not bus_busy(exc):
                raise
            state = "unavailable (I2C bus busy, try again)"
        print(f"{name:7s} {state}")


class Daemon:
    # Consecutive I2C errors before giving up, and the pause after each one.
    I2C_ERROR_LIMIT = 10
    I2C_ERROR_BACKOFF_SECONDS = 1

    def __init__(self, ctl):
        self.ctl = ctl
        self.leds = {n: Led(ctl, n) for n in ["power", "netdev"]
                     + [f"disk{i}" for i in range(1, len(BAYS) + 1)]}
        self.bays, self.nics, self.bad_pools = {}, [], []
        self.last_stat, self.active_until = {}, {}
        self.last_net = None
        self.net_active_until = 0.0
        self.stop = False
        signal.signal(signal.SIGTERM, self._on_signal)
        signal.signal(signal.SIGINT, self._on_signal)

    def _on_signal(self, *_):
        self.stop = True

    def rescan(self):
        bays, nics, bad = scan_bays(), scan_nics(), degraded_pools()
        if bays != self.bays:
            log("bays: " + ", ".join(f"bay{b}={d}" for b, d in sorted(bays.items())))
        if nics != self.nics:
            log("network LED NICs: " + (", ".join(nics) or "none"))
        if bad != self.bad_pools:
            log("pools not ONLINE: " + (", ".join(bad) or "none"))
        self.bays, self.nics, self.bad_pools = bays, nics, bad

    def tick(self, now, force=False):
        # A counter changing since the last sample means activity; the first sample
        # of a device just seeds the baseline, so nothing blinks merely for appearing.
        for bay, dev in self.bays.items():
            stat = disk_stat(dev)
            if dev in self.last_stat and stat != self.last_stat[dev]:
                self.active_until[dev] = now + HOLD
            self.last_stat[dev] = stat
        # Network: like a switch port LED, any traffic blinks it. A NAS is rarely
        # quiet, so NET_MIN_BYTES is there for anyone who wants chatter ignored.
        net = net_bytes(self.nics)
        if self.last_net is not None and net - self.last_net >= NET_MIN_BYTES:
            self.net_active_until = now + HOLD
        self.last_net = net

        disk_rgb = COLOR_FAIL if self.bad_pools else COLOR_DISK
        self.leds["power"].apply("on", COLOR_POWER, force)
        if not net_carrier(self.nics):
            self.leds["netdev"].apply("off", COLOR_NETDEV, force)
        else:
            mode = "blink" if now < self.net_active_until else IDLE
            self.leds["netdev"].apply(mode, COLOR_NETDEV, force)
        # A fault must stay visible with UGREEN_IDLE=off, so an idle disk shows steady red.
        disk_idle = "on" if self.bad_pools else IDLE
        for bay in range(1, len(BAYS) + 1):
            dev = self.bays.get(bay)
            if dev is None:
                self.leds[f"disk{bay}"].apply("off", disk_rgb, force)
            else:
                mode = "blink" if now < self.active_until.get(dev, 0) else disk_idle
                self.leds[f"disk{bay}"].apply(mode, disk_rgb, force)

    def settle(self):
        """Leave every LED in its idle state on exit, so a stopped app doesn't freeze a blink."""
        self.active_until.clear()
        self.net_active_until = 0.0
        self.tick(time.monotonic())

    def run(self):
        failures = 0
        next_rescan = 0.0
        while not self.stop:
            now = time.monotonic()
            try:
                force = now >= next_rescan
                if force:
                    self.rescan()
                    next_rescan = now + RESCAN
                self.tick(now, force)
                failures = 0
            except OSError as exc:
                failures += 1
                log(f"I2C error ({failures}): {exc}")
                if failures >= self.I2C_ERROR_LIMIT:
                    raise SystemExit(f"giving up after {self.I2C_ERROR_LIMIT} "
                                     "consecutive I2C errors")
                time.sleep(self.I2C_ERROR_BACKOFF_SECONDS)
                next_rescan = 0.0
                continue
            time.sleep(POLL)
        log("stopping; leaving LEDs steady")
        self.settle()


def main(argv):
    if argv[1:] not in ([], ["status"]):
        raise SystemExit(__doc__)
    ctl = open_controller()
    if argv[1:] == ["status"]:
        print_status(ctl)
        return 0
    log(f"ugreen-leds {VERSION}: poll {POLL}s, hold {HOLD}s, rescan {RESCAN}s, "
        f"brightness {BRIGHTNESS}, idle {IDLE}, bays {','.join(BAYS)}")
    Daemon(ctl).run()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
