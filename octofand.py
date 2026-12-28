#!/usr/bin/env python3
"""octofand - keep an Octominer chassis usable on plain Ubuntu.

Talks to the Octominer "Fan-Controller" board (USB 16c0:05dc) directly through
usbdevfs (no libusb, no vendor binary, standard library only) and does what the
mining OS did for it:

  * stops the board's hardware watchdog from resetting the motherboard
    (disables it, or feeds it, as configured);
  * drives the chassis fans from temperature curves instead of 100 %;
  * keeps the small OLED display showing something useful.

The protocol is documented in docs/PROTOCOL.md.  The reset (0x91), power (0x92)
and bootloader (0x93) requests are deliberately not implemented.
"""

import argparse
import configparser
import ctypes
import fcntl
import glob
import os
import signal
import socket
import struct
import subprocess
import sys
import time

VID, PID = "16c0", "05dc"
MANUFACTURER, PRODUCT = "info@octominer.com", "Fan-Controller"

# bRequest values (all are vendor control-IN transfers, bmRequestType 0xC0)
REQ_WD_FEED = 0x00
REQ_GET_DEFAULT_PWM = 0x01
REQ_SET_DEFAULT_PWM = 0x02
REQ_GET_RPM = 0x03
REQ_SET_PWM = 0x04
REQ_SET_LED = 0x05
REQ_WD_STATUS = 0x06
REQ_WD_SET = 0x07
REQ_GET_TEMP = 0x08
REQ_GET_PWM = 0x09
REQ_GET_VERSION = 0x0A
REQ_GET_SERIAL = 0x0B
REQ_GET_MAX_RPM = 0x0E
REQ_OLED = 0x11

WD_RETRIES = 0x64  # high byte of wIndex, as the current vendor CLI sends it
OLED_COLS, OLED_ROWS = 20, 8

USBDEVFS_CONTROL = 0xC0185500  # _IOWR('U', 0, struct usbdevfs_ctrltransfer)


class _CtrlTransfer(ctypes.Structure):
    _fields_ = [
        ("bRequestType", ctypes.c_uint8),
        ("bRequest", ctypes.c_uint8),
        ("wValue", ctypes.c_uint16),
        ("wIndex", ctypes.c_uint16),
        ("wLength", ctypes.c_uint16),
        ("timeout", ctypes.c_uint32),
        ("data", ctypes.c_void_p),
    ]


class BoardError(Exception):
    pass


def find_boards(sysfs="/sys/bus/usb/devices"):
    """Device nodes of every Octominer fan controller on this machine."""

    def read(path):
        try:
            with open(path) as f:
                return f.read().strip()
        except OSError:
            return ""

    nodes = []
    for dev in sorted(glob.glob(os.path.join(sysfs, "*"))):
        if read(dev + "/idVendor") != VID or read(dev + "/idProduct") != PID:
            continue
        # 16c0:05dc is a shared id (USBasp and others use it): check strings.
        if read(dev + "/manufacturer") != MANUFACTURER or read(dev + "/product") != PRODUCT:
            continue
        bus, num = read(dev + "/busnum"), read(dev + "/devnum")
        if bus and num:
            nodes.append("/dev/bus/usb/%03d/%03d" % (int(bus), int(num)))
    return nodes


class UsbTransport:
    def __init__(self, node):
        self.node = node
        self.fd = os.open(node, os.O_RDWR)

    def request(self, req, value=0, index=0, timeout_ms=5000):
        buf = ctypes.create_string_buffer(256)
        ct = _CtrlTransfer(0xC0, req, value & 0xFFFF, index & 0xFFFF, 256,
                           timeout_ms, ctypes.cast(buf, ctypes.c_void_p))
        last = None
        for _ in range(3):  # the board's software USB stack drops the odd request
            try:
                n = fcntl.ioctl(self.fd, USBDEVFS_CONTROL, ct)
                return buf.raw[:n]
            except OSError as e:
                last = e
                time.sleep(0.05)
        raise BoardError("USB request 0x%02x failed: %s" % (req, last))

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass


class Board:
    """The fan controller's commands."""

    def __init__(self, transport):
        self.t = transport

    # --- identity -------------------------------------------------------
    def version(self):
        b = self.t.request(REQ_GET_VERSION)
        if len(b) < 3:
            raise BoardError("short version reply")
        # A fourth byte, when present, is the hardware the board really is; the
        # vendor CLI trusts it over the second (which is what the firmware was built for).
        hw = b[3] if len(b) > 3 else b[1]
        return {"fw": b[0] / 10, "hw": hw / 10, "boot": b[2] / 10, "hw_raw": hw,
                "fw_mismatch": len(b) > 3 and b[3] != b[1]}

    def serial(self):
        return self.t.request(REQ_GET_SERIAL)[:10].hex()

    def fan_channels(self):
        """Number of fan channels, by hardware revision (as the vendor CLI decides it)."""
        hw = self.version()["hw_raw"]
        if hw <= 4:
            return 6
        if hw in (5, 6, 7):
            return 18
        if hw in (8, 9):
            return 9
        return 12  # hw 1.2 (X12 Ultra); also the fallback for unknown boards

    # --- watchdog -------------------------------------------------------
    def wd_feed(self):
        self.t.request(REQ_WD_FEED)

    def wd_status(self):
        b = self.t.request(REQ_WD_STATUS)
        if len(b) < 8:
            raise BoardError("short watchdog status reply (%d bytes)" % len(b))
        return {
            "mode": b[0],                 # 0 off, 1 long timeout, 2 short timeout
            "tries_left": b[1],
            "resets_allowed": b[2],
            "short_s": 3 * struct.unpack_from("<H", b, 3)[0],
            "long_s": 3 * struct.unpack_from("<H", b, 5)[0],
            "resets": struct.unpack_from("<H", b, 7)[0] if len(b) >= 9 else b[7],
            "raw": b[:9].hex(),
        }

    def wd_set(self, short_s, long_s):
        """Arm the watchdog.  long_s is kept by the board in whole minutes."""
        if not 30 <= short_s <= 0xFFFF:
            raise ValueError("short timeout must be 30..65535 s")
        minutes = max(1, long_s // 60)
        if minutes > 255:
            raise ValueError("long timeout must be at most 15300 s")
        self.t.request(REQ_WD_SET, short_s, (WD_RETRIES << 8) | minutes)

    def wd_disable(self):
        """Zero timeouts: the board stores watchdog mode 0 (off) in its EEPROM."""
        self.t.request(REQ_WD_SET, 0, WD_RETRIES << 8)

    # --- fans, sensors, LEDs --------------------------------------------
    def set_pwm(self, fan, pwm):
        self.t.request(REQ_SET_PWM, max(0, min(255, int(pwm))), fan)

    def set_default_pwm(self, fan, pwm):
        self.t.request(REQ_SET_DEFAULT_PWM, max(0, min(255, int(pwm))), fan)

    def _u8(self, req, index):
        b = self.t.request(req, 0, index)
        return b[0] if b else None

    def _u16(self, req, index):
        b = self.t.request(req, 0, index)
        return struct.unpack_from("<H", b)[0] if len(b) >= 2 else None

    def pwm(self, fan):
        return self._u8(REQ_GET_PWM, fan)

    def default_pwm(self, fan):
        return self._u8(REQ_GET_DEFAULT_PWM, fan)

    def rpm(self, fan):
        return self._u16(REQ_GET_RPM, fan)

    def max_rpm(self, fan):
        return self._u16(REQ_GET_MAX_RPM, fan)

    def temp(self, sensor):
        """Board temperature sensor 0..3 in degrees C (0 = intake, 1 = outlet)."""
        b = self.t.request(REQ_GET_TEMP, 0, sensor)
        return struct.unpack_from("<h", b)[0] if len(b) >= 2 else None

    def set_led(self, led, value):
        self.t.request(REQ_SET_LED, value, led)

    # --- OLED -----------------------------------------------------------
    def oled_char(self, x, y, ch):
        """One small character, not saved to EEPROM (flag 0)."""
        self.t.request(REQ_OLED, ord(ch) & 0x7F, (y << 8) | x)

    def oled_erase_saved(self):
        """Erase the text the mining OS saved in the board's EEPROM (flag 4)."""
        self.t.request(REQ_OLED, 4 << 8, 0)


class Oled:
    """Sends only the characters that changed."""

    def __init__(self, board):
        self.board = board
        self.shadow = None

    def show(self, lines):
        rows = [(l[:OLED_COLS]).ljust(OLED_COLS) for l in lines[:OLED_ROWS]]
        rows += [" " * OLED_COLS] * (OLED_ROWS - len(rows))
        for y, row in enumerate(rows):
            for x, ch in enumerate(row):
                if self.shadow is None or self.shadow[y][x] != ch:
                    self.board.oled_char(x, y, ch if 32 <= ord(ch) < 127 else "?")
        self.shadow = rows


# --- fan curves ----------------------------------------------------------
def parse_curve(text):
    pts = []
    for part in text.replace("\n", ",").split(","):
        part = part.strip()
        if not part:
            continue
        t, p = part.split(":")
        pts.append((float(t), int(p)))
    pts.sort()
    if not pts or any(not 0 <= p <= 255 for _, p in pts):
        raise ValueError("bad curve %r (want 'temp:pwm, temp:pwm, ...', pwm 0-255)" % text)
    return pts


def curve_pwm(curve, temp):
    if temp <= curve[0][0]:
        return curve[0][1]
    for (t0, p0), (t1, p1) in zip(curve, curve[1:]):
        if temp <= t1:
            return round(p0 + (p1 - p0) * (temp - t0) / (t1 - t0))
    return curve[-1][1]


class Sensor:
    def __init__(self, name, kind, curve, optional=False, **opts):
        self.name, self.kind, self.curve, self.optional, self.opts = name, kind, curve, optional, opts
        self.last = None

    def read(self, board):
        """Hottest reading in degrees C, or None."""
        try:
            if self.kind == "board":
                v = board.temp(int(self.opts.get("index", 1)))
                return float(v) if v is not None and -40 < v < 150 else None
            if self.kind == "hwmon":
                names = [n.strip() for n in self.opts.get("names", "coretemp,k10temp").split(",")]
                vals = []
                for d in glob.glob("/sys/class/hwmon/hwmon*"):
                    try:
                        with open(d + "/name") as f:
                            if f.read().strip() not in names:
                                continue
                    except OSError:
                        continue
                    for p in glob.glob(d + "/temp*_input"):
                        try:
                            with open(p) as f:
                                vals.append(int(f.read()) / 1000.0)
                        except (OSError, ValueError):
                            pass
                return max(vals) if vals else None
            if self.kind in ("nvidia", "command"):
                cmd = self.opts.get("command") or \
                    "nvidia-smi --query-gpu=temperature.gpu --format=csv,noheader,nounits"
                out = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=10)
                if out.returncode != 0:
                    return None
                vals = [float(x) for x in out.stdout.replace(",", " ").split()]
                return max(vals) if vals else None
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
        raise ValueError("sensor %s: unknown type %r" % (self.name, self.kind))


class FanLogic:
    """Turns sensor readings into one PWM value, with hysteresis and a fail-safe."""

    def __init__(self, sensors, min_pwm, max_pwm, failsafe_pwm, hysteresis, max_misses=3):
        self.sensors, self.min_pwm, self.max_pwm = sensors, min_pwm, max_pwm
        self.failsafe_pwm, self.hysteresis, self.max_misses = failsafe_pwm, hysteresis, max_misses
        self.misses = {s.name: 0 for s in sensors}
        self.prev = None
        self.failsafe = False

    def step(self, readings):
        """readings: {sensor name: temp or None}.  Returns the PWM to set."""
        up, down, usable, failed = 0, 0, 0, False
        for s in self.sensors:
            t = readings.get(s.name)
            s.last = t
            if t is None:
                self.misses[s.name] += 1
                if not s.optional and self.misses[s.name] >= self.max_misses:
                    failed = True
                continue
            self.misses[s.name] = 0
            usable += 1
            up = max(up, curve_pwm(s.curve, t))
            down = max(down, curve_pwm(s.curve, t + self.hysteresis))
        if not usable:
            # no temperature at all: never slow the fans down blind
            failed = failed or all(m >= self.max_misses for m in self.misses.values())
            if not failed and self.prev is not None:
                return self.prev
            failed = True
        self.failsafe = failed
        if failed:
            self.prev = None
            return self.failsafe_pwm
        # speed up at once; slow down only once the temperature has fallen by `hysteresis`
        pwm = up if self.prev is None else max(up, min(self.prev, down))
        pwm = max(self.min_pwm, min(self.max_pwm, pwm))
        self.prev = pwm
        return pwm


# --- configuration -------------------------------------------------------
DEFAULT_CONFIG = """
[watchdog]
mode = disable
short_timeout = 120
long_timeout = 1500
feed_interval = 5
disable_on_exit = yes

[fans]
poll_seconds = 5
min_pwm = 40
max_pwm = 255
failsafe_pwm = 255
hysteresis = 3
default_pwm = 110
exit_pwm = 255

[oled]
enabled = yes
erase_saved_text = no
title =

[sensor:cpu]
type = hwmon
names = coretemp,k10temp,zenpower
curve = 45:40, 60:90, 75:180, 85:255

[sensor:gpu]
type = nvidia
optional = yes
curve = 45:40, 60:100, 72:180, 80:255

[sensor:outlet]
type = board
index = 1
optional = yes
curve = 30:40, 40:110, 50:255
"""


def load_config(path):
    cp = configparser.ConfigParser(inline_comment_prefixes=("#", ";"))
    cp.read_string(DEFAULT_CONFIG)
    if path:
        default_sensors = [s for s in cp.sections() if s.startswith("sensor:")]
        user = configparser.ConfigParser(inline_comment_prefixes=("#", ";"))
        with open(path) as f:
            user.read_file(f)
        if any(s.startswith("sensor:") for s in user.sections()):
            for s in default_sensors:  # a config with sensors replaces the default ones
                cp.remove_section(s)
        cp.read_dict(user)
    return cp


def build_sensors(cp):
    sensors = []
    for sec in cp.sections():
        if not sec.startswith("sensor:"):
            continue
        s = dict(cp[sec])
        sensors.append(Sensor(sec[7:], s.pop("type"), parse_curve(s.pop("curve")),
                              cp[sec].getboolean("optional", False),
                              **{k: v for k, v in s.items() if k != "optional"}))
    if not sensors:
        raise ValueError("no [sensor:NAME] sections configured")
    return sensors


# --- daemon --------------------------------------------------------------
def log(msg):
    print(msg, flush=True)


def local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))  # no packet is sent
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "no network"


def open_board():
    nodes = find_boards()
    if not nodes:
        raise BoardError("no Octominer fan controller on USB (16c0:05dc, 'Fan-Controller')")
    return Board(UsbTransport(nodes[0]))


class Daemon:
    def __init__(self, cp):
        self.cp = cp
        self.wd, self.fans, self.oledcfg = cp["watchdog"], cp["fans"], cp["oled"]
        self.logic = FanLogic(build_sensors(cp), self.fans.getint("min_pwm"),
                              self.fans.getint("max_pwm"), self.fans.getint("failsafe_pwm"),
                              self.fans.getfloat("hysteresis"))
        self.board = None
        self.oled = None
        self.channels = 12
        self.stop = False
        self.last_pwm = None
        self.was_failsafe = False

    def setup_board(self):
        b = open_board()
        v = b.version()
        self.channels = b.fan_channels()
        log("board %s: fw %.1f hw %.1f boot %.1f, %d fan channels"
            % (b.t.node, v["fw"], v["hw"], v["boot"], self.channels))
        if v["fw_mismatch"]:
            log("WARNING: the board reports firmware built for different hardware")
        mode = self.wd.get("mode")
        if mode == "disable":
            b.wd_disable()
            st = b.wd_status()
            if st["mode"] == 0:
                log("watchdog disabled (board reports mode 0); feeding anyway")
            else:
                log("WARNING: board still reports watchdog mode %d after disable; "
                    "relying on feeding it (raw %s)" % (st["mode"], st["raw"]))
        elif mode == "feed":
            b.wd_set(self.wd.getint("short_timeout"), self.wd.getint("long_timeout"))
            st = b.wd_status()
            log("watchdog armed: short %d s, long %d s, %d resets so far"
                % (st["short_s"], st["long_s"], st["resets"]))
        elif mode != "ignore":
            raise ValueError("watchdog mode must be disable, feed or ignore")
        default = self.fans.get("default_pwm", "").strip()
        if default:
            for ch in range(self.channels):
                if b.default_pwm(ch) != int(default):  # EEPROM: write only on change
                    b.set_default_pwm(ch, int(default))
        self.oled = Oled(b) if self.oledcfg.getboolean("enabled") else None
        if self.oled and self.oledcfg.getboolean("erase_saved_text"):
            b.oled_erase_saved()
        self.board = b

    def drop_board(self):
        if self.board:
            self.board.t.close()
        self.board = None

    def poll(self):
        b = self.board
        readings = {s.name: s.read(b) for s in self.logic.sensors}
        pwm = self.logic.step(readings)
        for ch in range(self.channels):  # re-assert every poll
            b.set_pwm(ch, pwm)
        shown = " ".join("%s=%s" % (k, "--" if v is None else "%.0f" % v) for k, v in readings.items())
        if self.logic.failsafe and not self.was_failsafe:
            log("FAIL-SAFE: temperature unavailable (%s) -> fans at pwm %d" % (shown, pwm))
        elif self.was_failsafe and not self.logic.failsafe:
            log("temperatures back (%s), resuming curves" % shown)
        elif pwm != self.last_pwm:
            log("fans pwm %d (%d%%)  %s" % (pwm, round(pwm * 100 / 255), shown))
        self.was_failsafe, self.last_pwm = self.logic.failsafe, pwm
        if self.oled:
            self.draw(readings, pwm)

    def draw(self, readings, pwm):
        b = self.board
        rpms = [r for r in (b.rpm(ch) for ch in range(self.channels)) if r]
        lines = [(self.oledcfg.get("title") or socket.gethostname())[:OLED_COLS], local_ip()]
        for name, t in list(readings.items())[:3]:
            lines.append("%-8s %s" % (name[:8], "--" if t is None else "%3.0f C" % t))
        while len(lines) < 5:
            lines.append("")
        inlet, outlet = b.temp(0), b.temp(1)
        lines.append("In %s C  Out %s C" % (inlet, outlet))
        lines.append("Fans %3d%% %s" % (round(pwm * 100 / 255), "FAILSAFE" if self.logic.failsafe else ""))
        lines.append("%d fans %d rpm" % (len(rpms), max(rpms)) if rpms else "no fan tach")
        self.oled.show(lines)

    def run(self):
        signal.signal(signal.SIGTERM, lambda *_: setattr(self, "stop", True))
        signal.signal(signal.SIGINT, lambda *_: setattr(self, "stop", True))
        feed_every = self.wd.getfloat("feed_interval")
        poll_every = self.fans.getfloat("poll_seconds")
        next_feed = next_poll = 0.0
        complained = False
        while not self.stop:
            now = time.monotonic()
            try:
                if self.board is None:
                    self.setup_board()
                    complained = False
                    next_feed = next_poll = 0.0
                if now >= next_feed and self.wd.get("mode") != "ignore":
                    self.board.wd_feed()
                    next_feed = now + feed_every
                if now >= next_poll:
                    self.poll()
                    next_poll = now + poll_every
            except (BoardError, OSError) as e:
                if not complained:
                    log("board problem: %s (retrying every 2 s)" % e)
                    complained = True
                self.drop_board()
                time.sleep(2)
                continue
            time.sleep(0.25)
        self.shutdown()

    def shutdown(self):
        if not self.board:
            return
        try:
            exit_pwm = self.fans.get("exit_pwm", "").strip()
            if exit_pwm:
                for ch in range(self.channels):
                    self.board.set_pwm(ch, int(exit_pwm))
            if self.wd.getboolean("disable_on_exit") and self.wd.get("mode") != "ignore":
                self.board.wd_disable()
                log("stopping: watchdog mode now %d" % self.board.wd_status()["mode"])
        except (BoardError, OSError) as e:
            log("shutdown: %s" % e)


# --- command line --------------------------------------------------------
def cmd_status(board, _args):
    v, st = board.version(), board.wd_status()
    n = board.fan_channels()
    print("serial %s  fw %.1f  hw %.1f  boot %.1f" % (board.serial(), v["fw"], v["hw"], v["boot"]))
    print("watchdog: mode %d (%s), short %d s, long %d s, resets %d, raw %s"
          % (st["mode"], {0: "off", 1: "long timeout", 2: "short timeout"}.get(st["mode"], "?"),
             st["short_s"], st["long_s"], st["resets"], st["raw"]))
    print("board temps: " + "  ".join("%d:%s C" % (i, board.temp(i)) for i in range(4)))
    print("fan  pwm  default  rpm  max_rpm")
    for ch in range(n):
        print("%3d  %3s  %7s  %5s  %5s" % (ch, board.pwm(ch), board.default_pwm(ch),
                                         board.rpm(ch), board.max_rpm(ch)))


def cmd_watchdog(board, args):
    if args.action == "disable":
        board.wd_disable()
    elif args.action == "feed":
        board.wd_feed()
    elif args.action == "set":
        board.wd_set(args.short, args.long)
    st = board.wd_status()
    print("watchdog mode %d, short %d s, long %d s, resets %d (raw %s)"
          % (st["mode"], st["short_s"], st["long_s"], st["resets"], st["raw"]))
    if args.action == "disable" and st["mode"] != 0:
        sys.exit("the board did NOT accept the disable: keep feeding it (watchdog mode = feed)")


def cmd_fan(board, args):
    chans = range(board.fan_channels()) if args.fan == "all" else [int(args.fan)]
    for ch in chans:
        board.set_pwm(ch, args.pwm)
    time.sleep(3)
    for ch in chans:
        print("fan %d: pwm %s, %s rpm" % (ch, board.pwm(ch), board.rpm(ch)))


def cmd_sweep(board, _args):
    """Find which channels have a fan: blip each one and watch the tach."""
    n = board.fan_channels()
    for ch in range(n):
        board.set_pwm(ch, 60)
    time.sleep(6)
    base = [board.rpm(ch) for ch in range(n)]
    for ch in range(n):
        board.set_pwm(ch, 255)
        time.sleep(5)
        now = [board.rpm(c) for c in range(n)]
        moved = [c for c in range(n) if (now[c] or 0) > (base[c] or 0) * 1.3 + 200]
        print("channel %2d -> tach rose on channels %s" % (ch, moved or "none"))
        board.set_pwm(ch, 60)
        time.sleep(4)


def cmd_led(board, args):
    board.set_led(args.led, args.value)


def cmd_oled(board, args):
    if args.erase_saved:
        board.oled_erase_saved()
    if args.text is not None:
        for i, ch in enumerate(args.text[:OLED_COLS - args.x]):
            board.oled_char(args.x + i, args.y, ch)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run", help="the daemon: watchdog, fan curves, display")
    p.add_argument("-c", "--config", default=None)
    sub.add_parser("status", help="board, watchdog, temperatures and fans")
    p = sub.add_parser("watchdog", help="status | feed | disable | set SHORT LONG")
    p.add_argument("action", choices=["status", "feed", "disable", "set"])
    p.add_argument("short", nargs="?", type=int, default=120)
    p.add_argument("long", nargs="?", type=int, default=1500)
    p = sub.add_parser("fan", help="set one fan channel (or 'all') to a PWM value 0-255")
    p.add_argument("fan")
    p.add_argument("pwm", type=int)
    sub.add_parser("sweep", help="find which channels have fans (takes ~2 minutes, noisy)")
    p = sub.add_parser("led", help="LED: 0 off, 1 on, 2 blink 0.1 s, 3 blink 1 s, 4 blink 3 s")
    p.add_argument("led", type=int)
    p.add_argument("value", type=int)
    p = sub.add_parser("oled", help="write text to the display")
    p.add_argument("--erase-saved", action="store_true", help="erase text saved in EEPROM")
    p.add_argument("-x", type=int, default=0)
    p.add_argument("-y", type=int, default=0)
    p.add_argument("text", nargs="?")
    sub.add_parser("print-config", help="print the default configuration")
    args = ap.parse_args(argv)

    if args.cmd == "print-config":
        print(DEFAULT_CONFIG.strip())
        return
    try:
        if args.cmd == "run":
            path = args.config or ("/etc/octofand.conf" if os.path.exists("/etc/octofand.conf") else None)
            Daemon(load_config(path)).run()
            return
        board = open_board()
        {"status": cmd_status, "watchdog": cmd_watchdog, "fan": cmd_fan, "sweep": cmd_sweep,
         "led": cmd_led, "oled": cmd_oled}[args.cmd](board, args)
    except PermissionError:
        sys.exit("permission denied on the USB device: run as root (sudo)")
    except (BoardError, ValueError) as e:
        sys.exit("octofand: %s" % e)


if __name__ == "__main__":
    main()
