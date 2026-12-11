#!/usr/bin/env python3
"""Focus Timer: a pomodoro timer for the Cardputer Zero.

Draws straight to the Linux framebuffer and reads keys from evdev, using only
the Python standard library.

Keys
  space / enter   start or pause
  r               reset the current session
  up / down       one minute more or less (f / x, or the arrow keys)
  tab             switch between focus and break
  esc / ` / bksp  quit

When a session runs out the timer shows a "done" alert and plays a two-tone
alarm (through pw-play, paplay or aplay) up to three times until a key is
pressed. Space on the alert starts the next session. While the timer runs or
the alert shows, the app asks gh0st to keep the screen on.

Set FOCUS_TIMER_PREVIEW=frame.png to render one frame to a PNG instead
(handy on a desktop computer without a framebuffer).
"""

import fcntl
import glob
import mmap
import json
import os
import select
import shutil
import socket
import struct
import subprocess
import sys
import time
import zlib

W, H = 320, 170

# Colours (r, g, b), close to the SPKG Store look.
BG = (17, 24, 39)
PANEL = (30, 41, 59)
TEXT = (229, 231, 235)
MUTED = (148, 163, 184)
FOCUS = (250, 204, 21)
BREAK = (52, 211, 153)

# ---------------------------------------------------------------- settings

DATA_DIR = os.environ.get("SPKG_DATA_DIR") or os.environ.get("HOME") or "/tmp"
SETTINGS = os.path.join(DATA_DIR, "settings.json")
DEFAULTS = {"focus": 25, "break": 5}


def load_settings():
    s = dict(DEFAULTS)
    try:
        with open(SETTINGS) as f:
            for k, v in json.load(f).items():
                if k in s and isinstance(v, int) and 1 <= v <= 99:
                    s[k] = v
    except (OSError, ValueError):
        pass
    return s


def save_settings(s):
    try:
        tmp = SETTINGS + ".tmp"
        with open(tmp, "w") as f:
            json.dump(s, f)
        os.replace(tmp, SETTINGS)
    except OSError:
        pass  # no storage.app grant, or read-only: keep going without saving


# ---------------------------------------------------------------- drawing

class Canvas:
    """An RGB canvas kept as rows of packed framebuffer pixels."""

    def __init__(self, pack, bpp):
        self.pack = pack
        self.bpp = bpp // 8
        self.rows = [bytearray(W * self.bpp) for _ in range(H)]
        self._cache = {}

    def px(self, color):
        p = self._cache.get(color)
        if p is None:
            p = self._cache[color] = self.pack(color)
        return p

    def rect(self, x, y, w, h, color):
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(W, x + w), min(H, y + h)
        if x1 <= x0 or y1 <= y0:
            return
        run = self.px(color) * (x1 - x0)
        a, b = x0 * self.bpp, x1 * self.bpp
        for yy in range(y0, y1):
            self.rows[yy][a:b] = run

    def fill(self, color):
        self.rect(0, 0, W, H, color)


# 5x7 font, one string of 7 rows per glyph ('#' = on).
FONT = {
    "A": ".###.#...##...#######...##...##...#", "B": "####.#...#####.#...##...##...#####.",
    "C": ".###.#...##....#....#....#...#.###.", "D": "####.#...##...##...##...##...#####.",
    "E": "######....####.#....#....#....#####", "F": "######....####.#....#....#....#....",
    "G": ".###.#...##....#.####...##...#.###.", "H": "#...##...#######...##...##...##...#",
    "I": ".###...#....#....#....#....#...###.", "K": "#...##..#.###..#.#..#..#.#...##...#",
    "L": "#....#....#....#....#....#....#####", "M": "#...###.###.#.##...##...##...##...#",
    "N": "#...###..##.#.##..###...##...##...#", "O": ".###.#...##...##...##...##...#.###.",
    "P": "####.#...##...#####.#....#....#....", "R": "####.#...##...#####.#.#..#..#.#...#",
    "S": ".#####....#.....###.....#....#####.", "T": "#####..#....#....#....#....#....#..",
    "U": "#...##...##...##...##...##...#.###.", "W": "#...##...##...##.#.##.#.###.###...#",
    "V": "#...##...##...##...##...#.#.#...#..",
    "X": "#...##...#.#.#...#...#.#.#...##...#", "Y": "#...##...#.#.#...#....#....#....#..",
    "0": ".###.#...##..###.#.###..##...#.###.", "1": "..#...##....#....#....#....#...###.",
    "2": ".###.#...#....#...#...#...#...#####", "3": ".###.#...#....#..##.....##...#.###.",
    "4": "...#...##..#.#.#..#.#####...#....#.", "5": "######....####.....#....##...#.###.",
    "6": ".###.#....#....####.#...##...#.###.", "7": "#####....#...#...#...#....#....#...",
    "8": ".###.#...##...#.###.#...##...#.###.", "9": ".###.#...##...#.####....#....#.###.",
    " ": "." * 35, ":": "......#.........#.........#........",
    "/": "....#....#...#...#...#...#....#....", "-": "...............###.................",
    "+": ".......#....#..#####..#....#.......", "<": "...#...#...#...#.....#.....#.....#.",
    ">": ".#.....#.....#.....#...#...#...#...", "^": "..#...#.#.#...#....................",
    "v": "...............#...#.#...#.#...#..#",
}


def text(cv, x, y, s, color, scale=1):
    for ch in s:
        g = FONT.get(ch) or FONT.get(ch.upper(), FONT[" "])
        for i, c in enumerate(g):
            if c == "#":
                cv.rect(x + (i % 5) * scale, y + (i // 5) * scale, scale, scale, color)
        x += 6 * scale
    return x


def text_width(s, scale=1):
    return len(s) * 6 * scale - scale


# Seven-segment digits for the big clock: segments a b c d e f g.
SEGMENTS = {
    "0": "abcdef", "1": "bc", "2": "abged", "3": "abgcd", "4": "fgbc",
    "5": "afgcd", "6": "afgedc", "7": "abc", "8": "abcdefg", "9": "abcdfg",
}
DW, DH, T = 40, 76, 9  # digit width, height, stroke


def digit(cv, x, y, d, color):
    h2 = DH // 2
    seg = {
        "a": (x, y, DW, T), "d": (x, y + DH - T, DW, T), "g": (x, y + h2 - T // 2, DW, T),
        "f": (x, y, T, h2), "b": (x + DW - T, y, T, h2),
        "e": (x, y + h2, T, DH - h2), "c": (x + DW - T, y + h2, T, DH - h2),
    }
    for s in SEGMENTS[d]:
        cv.rect(*seg[s], color)


def clock(cv, y, seconds, color):
    m, s = divmod(max(0, int(seconds)), 60)
    digits = "%02d%02d" % (min(m, 99), s)
    gap, colon = 10, 22
    total = 4 * DW + 2 * gap + colon + 2 * gap
    x = (W - total) // 2
    for i, d in enumerate(digits):
        digit(cv, x, y, d, color)
        x += DW + gap
        if i == 1:
            cv.rect(x + (colon - T) // 2 - gap // 2, y + DH // 3 - T // 2, T, T, color)
            cv.rect(x + (colon - T) // 2 - gap // 2, y + 2 * DH // 3 - T // 2, T, T, color)
            x += colon


def centered(cv, y, s, color, scale):
    text(cv, (W - text_width(s, scale)) // 2, y, s, color, scale)


def render_alert(cv, st):
    """Full-screen card shown when a session runs out, until a key is pressed."""
    finished = st.alert
    accent = FOCUS if finished == "focus" else BREAK
    pulse = int(time.monotonic() * 2) % 2
    cv.fill(BG)
    cv.rect(10, 10, W - 20, H - 20, accent if pulse else PANEL)
    cv.rect(14, 14, W - 28, H - 28, BG)
    title = "FOCUS DONE" if finished == "focus" else "BREAK OVER"
    centered(cv, 34, title, accent, 4)
    sub = "TIME FOR A BREAK" if finished == "focus" else "BACK TO FOCUS"
    centered(cv, 82, sub, TEXT, 2)
    if finished == "focus":
        centered(cv, 106, "SESSIONS DONE: %d" % st.done, MUTED, 1)
    nxt = st.settings[st.mode]
    centered(cv, 134, "SPACE START %d MIN %s" % (nxt, st.mode.upper()), MUTED, 1)
    centered(cv, 146, "ANY OTHER KEY DISMISS", MUTED, 1)


def render(cv, st):
    if st.alert:
        render_alert(cv, st)
        return
    accent = FOCUS if st.mode == "focus" else BREAK
    cv.fill(BG)
    # Header: mode tabs and the session count.
    x = 12
    for mode in ("focus", "break"):
        on = st.mode == mode
        label = mode.upper()
        text(cv, x, 10, label, TEXT if on else MUTED, 2)
        if on:
            cv.rect(x, 28, text_width(label, 2), 3, accent)
        x += text_width(label, 2) + 18
    done = "DONE %d" % st.done
    text(cv, W - 12 - text_width(done, 2), 10, done, MUTED, 2)
    # Big clock.
    clock(cv, 42, st.remaining(), accent if st.running or st.remaining() < st.length() else TEXT)
    # Progress bar.
    cv.rect(12, 128, W - 24, 6, PANEL)
    frac = 1 - st.remaining() / st.length()
    cv.rect(12, 128, int((W - 24) * frac), 6, accent)
    # Footer hints.
    hint = "SPACE PAUSE" if st.running else ("SPACE START" if st.remaining() >= st.length() else "SPACE RESUME")
    text(cv, 12, 148, hint, MUTED, 1)
    text(cv, 108, 148, "R RESET", MUTED, 1)
    text(cv, 168, 148, "+/- %d MIN" % st.settings[st.mode], MUTED, 1)
    text(cv, 250, 148, "TAB MODE", MUTED, 1)


# ---------------------------------------------------------------- timer

class State:
    def __init__(self, settings):
        self.settings = settings
        self.mode = "focus"
        self.running = False
        self.started = 0.0     # monotonic time the current run began
        self.elapsed = 0.0     # seconds banked before the current run
        self.done = 0
        self.alert = None      # the mode that just ran out, while its alert shows
        self.alert_since = 0.0
        self.chimes = 0

    def length(self):
        return self.settings[self.mode] * 60

    def spent(self):
        return self.elapsed + (time.monotonic() - self.started if self.running else 0)

    def remaining(self):
        return max(0.0, self.length() - self.spent())

    def toggle(self):
        if self.running:
            self.elapsed = self.spent()
            self.running = False
        else:
            self.started = time.monotonic()
            self.running = True

    def reset(self):
        self.running = False
        self.elapsed = 0.0

    def switch(self):
        self.mode = "break" if self.mode == "focus" else "focus"
        self.reset()

    def adjust(self, delta):
        if self.running:
            return
        self.settings[self.mode] = max(1, min(99, self.settings[self.mode] + delta))
        self.elapsed = 0.0
        save_settings(self.settings)

    def tick(self):
        """Moves to the next session when the current one runs out."""
        if self.running and self.remaining() <= 0:
            if self.mode == "focus":
                self.done += 1
            self.alert = self.mode
            self.alert_since = time.monotonic()
            self.chimes = 0
            self.switch()
        return False

    def chime_due(self):
        """The chime plays when the alert opens and twice more, 8 s apart, until dismissed."""
        if self.alert and self.chimes < 3 and time.monotonic() >= self.alert_since + 8 * self.chimes:
            self.chimes += 1
            return True
        return False


# ---------------------------------------------------------------- sound

def chime_wav(rate=48000):
    """Two-tone alarm (880 / 1175 Hz), three times: steady, loud notes with soft
    edges. The Cardputer Zero's small speaker loses soft, fading bell sounds."""
    import math
    pcm = bytearray()
    def note(f, dur):
        n = int(rate * dur); ramp = int(rate * 0.012)
        for i in range(n):
            env = min(1.0, i / ramp, (n - i) / ramp)
            v = math.sin(2 * math.pi * f * i / rate) + 0.25 * math.sin(6 * math.pi * f * i / rate)
            s = int(26000 * env * v / 1.25)
            pcm.extend(struct.pack("<hh", s, s))
    def rest(dur):
        pcm.extend(bytes(int(rate * dur) * 4))
    rest(0.15)
    for _ in range(3):
        note(880, 0.18); rest(0.04); note(1175, 0.30); rest(0.30)
    head = b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt "
    head += struct.pack("<IHHIIHH", 16, 1, 2, rate, rate * 4, 4, 16) + b"data" + struct.pack("<I", len(pcm))
    return head + bytes(pcm)


def play_chime():
    """Plays the chime with whatever player the device has; never blocks or fails."""
    path = "/tmp/focus-timer-alarm-v3.wav"
    try:
        if not os.path.exists(path):
            with open(path, "wb") as f:
                f.write(chime_wav())
        # PipeWire owns the sound card on the Cardputer Zero, so plain aplay fails with "busy".
        for player in (["pw-play"], ["paplay"], ["aplay", "-q"]):
            exe = shutil.which(player[0])
            if exe:
                proc = subprocess.Popen([exe] + player[1:] + [path], stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                try:
                    _, err = proc.communicate(timeout=0.3)
                    if proc.returncode:
                        log("%s failed (%d): %s" % (player[0], proc.returncode, err.decode(errors="replace").strip()))
                        continue
                except subprocess.TimeoutExpired:
                    pass  # still playing: good
                log("chime via %s" % player[0])
                return True
    except OSError:
        pass
    log("no working audio player (pw-play, paplay or aplay)")
    return False


# ---------------------------------------------------------------- keep awake

class Bus:
    """Tiny D-Bus client (session bus, EXTERNAL auth) for a few method calls."""
    def __init__(self):
        addr = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
        path = addr.split("path=", 1)[1].split(",")[0] if "path=" in addr else \
            os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/run/user/%d" % os.getuid()), "bus")
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.settimeout(2)
        self.s.connect(path)
        self.s.sendall(b"\0AUTH EXTERNAL " + str(os.getuid()).encode().hex().encode() + b"\r\n")
        if not self._line().startswith(b"OK"):
            raise OSError("dbus auth failed")
        self.s.sendall(b"BEGIN\r\n")
        self.serial = 0
        self.buf = b""
        self.call("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "Hello")

    def _line(self):
        d = b""
        while not d.endswith(b"\r\n"):
            d += self.s.recv(1)
        return d

    @staticmethod
    def _pad(b, n):
        return b + b"\0" * (-len(b) % n)

    def _marshal(self, sig, args):
        body = b""
        for t, v in zip(sig, args):
            if t == "s":
                e = v.encode()
                body = self._pad(body, 4) + struct.pack("<I", len(e)) + e + b"\0"
            elif t == "u" or t == "i":
                body = self._pad(body, 4) + struct.pack("<I" if t == "u" else "<i", v)
            elif t == "b":
                body = self._pad(body, 4) + struct.pack("<I", 1 if v else 0)
            else:
                raise ValueError(t)
        return body

    def call(self, dest, path, iface, member, sig="", args=(), body_raw=None):
        self.serial += 1
        body = body_raw if body_raw is not None else self._marshal(sig, args)
        fields = b""
        def field(code, tsig, val):
            nonlocal fields
            fields = self._pad(fields, 8) + bytes([code, 1]) + tsig.encode() + b"\0"
            if tsig in ("o", "s"):
                e = val.encode(); fields = self._pad(fields, 4) + struct.pack("<I", len(e)) + e + b"\0"
            elif tsig == "g":
                e = val.encode(); fields += bytes([len(e)]) + e + b"\0"
        field(1, "o", path); field(2, "s", iface); field(3, "s", member); field(6, "s", dest)
        if sig:
            field(8, "g", sig)
        head = b"l\x01\0\x01" + struct.pack("<III", len(body), self.serial, len(fields)) + fields
        self.s.sendall(self._pad(head, 8) + body)
        return self._reply(self.serial)

    def _reply(self, serial):
        while True:
            while len(self.buf) < 16:
                self.buf += self.s.recv(4096)
            blen, _, flen = struct.unpack_from("<III", self.buf, 4)
            total = 16 + flen + (-(16 + flen) % 8) + blen
            while len(self.buf) < total:
                self.buf += self.s.recv(4096)
            msg, self.buf = self.buf[:total], self.buf[total:]
            mtype = msg[1]
            # find reply serial (field 5)
            fields = msg[16:16 + flen]; i = 0; rs = None
            while i < len(fields):
                i += -i % 8
                code = fields[i]; slen = fields[i + 1]; tsig = fields[i + 2:i + 2 + slen].decode(); i += 3 + slen
                if tsig in ("o", "s"):
                    i += -i % 4; n = struct.unpack_from("<I", fields, i)[0]; i += 4 + n + 1
                elif tsig == "g":
                    n = fields[i]; i += 1 + n + 1
                elif tsig == "u":
                    i += -i % 4; v = struct.unpack_from("<I", fields, i)[0]; i += 4
                    if code == 5: rs = v
            if rs == serial:
                body = msg[16 + flen + (-(16 + flen) % 8):]
                if mtype == 3:
                    raise OSError("dbus error: %r" % body[4:].split(b"\0")[0])
                return body


class KeepAwake:
    """Holds gh0st's screen-saver inhibitor (org.freedesktop.ScreenSaver) while
    the timer runs or its alert shows, so the screen stays on for the alert."""

    def __init__(self):
        self.bus = None
        self.cookie = None
        self.retry_at = 0.0

    def set(self, on):
        if on == (self.cookie is not None) or time.monotonic() < self.retry_at:
            return
        try:
            if self.bus is None:
                self.bus = Bus()
            ss = ("org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver", "org.freedesktop.ScreenSaver")
            if on:
                r = self.bus.call(*ss, "Inhibit", "ss", ("Focus Timer", "timer running"))
                self.cookie = struct.unpack_from("<I", r)[0]
                log("screen kept on (cookie %d)" % self.cookie)
            else:
                self.bus.call(*ss, "UnInhibit", "u", (self.cookie,))
                self.cookie = None
                log("screen may sleep again")
        except (OSError, ValueError, struct.error) as e:
            log("keep-awake failed: %s" % e)
            self.bus, self.cookie = None, None
            self.retry_at = time.monotonic() + 30


# ---------------------------------------------------------------- devices

FBIOGET_VSCREENINFO = 0x4600
FBIOGET_FSCREENINFO = 0x4602
FBIOPUT_VSCREENINFO = 0x4601
FBIOPAN_DISPLAY = 0x4606
FBIOBLANK = 0x4611
FB_ACTIVATE_FORCE = 128


class Framebuffer:
    """The panel: written through mmap like LVGL's fbdev driver, then panned so
    the kernel's DRM fbdev emulation flushes it to the screen."""

    def __init__(self, fd, path, var, line, smem_len):
        self.fd, self.path, self.var, self.line = fd, path, bytearray(var), line
        self.map = None
        try:
            self.map = mmap.mmap(fd, smem_len, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
        except (OSError, ValueError) as e:
            log("mmap failed (%s); writing with pwrite" % e)
        self._try("unblank", FBIOBLANK, 0)
        self.flush_mode = None

    def _try(self, what, req, arg):
        try:
            fcntl.ioctl(self.fd, req, arg)
            return True
        except OSError as e:
            log("%s failed: %s" % (what, e))
            return False

    def write(self, offset, data):
        if self.map is not None:
            self.map[offset:offset + len(data)] = data
        else:
            os.pwrite(self.fd, data, offset)

    def flush(self):
        # Pan to the first buffer, or re-apply the mode, which makes the DRM
        # fbdev helper take the display back and push the damage.
        if self.flush_mode in (None, "pan"):
            if self._try("pan", FBIOPAN_DISPLAY, bytes(self.var)):
                if self.flush_mode is None:
                    log("flushing with FBIOPAN_DISPLAY")
                self.flush_mode = "pan"
                return
        var = bytearray(self.var)
        struct.pack_into("I", var, 84, struct.unpack_from("I", var, 84)[0] | FB_ACTIVATE_FORCE)
        if self._try("put vscreeninfo", FBIOPUT_VSCREENINFO, bytes(var)) and self.flush_mode != "put":
            log("flushing with FBIOPUT_VSCREENINFO")
        self.flush_mode = "put"


def open_framebuffer():
    candidates = [os.environ.get(v) for v in ("LV_LINUX_FBDEV_DEVICE", "APPLAUNCH_LINUX_FBDEV_DEVICE")]
    candidates += ["/dev/fb_lcd", "/dev/fb0"]
    for path in candidates:
        if not path:
            continue
        try:
            fd = os.open(path, os.O_RDWR)
        except OSError:
            continue
        var = bytearray(fcntl.ioctl(fd, FBIOGET_VSCREENINFO, bytes(160)))
        fix = fcntl.ioctl(fd, FBIOGET_FSCREENINFO, bytes(80))
        xres, yres = struct.unpack_from("II", var, 0)
        bpp = struct.unpack_from("I", var, 24)[0]
        ro, rl, _, go, gl, _, bo, bl, _ = struct.unpack_from("9I", var, 32)
        line = struct.unpack_from("I", fix, 48)[0]
        smem_len = struct.unpack_from("I", fix, 24)[0]
        log("framebuffer %s: %dx%d, %d bpp, line %d bytes, rgb offsets %d/%d/%d" % (path, xres, yres, bpp, line, ro, go, bo))

        def pack(c, ro=ro, rl=rl, go=go, gl=gl, bo=bo, bl=bl, nb=bpp // 8):
            r, g, b = c
            v = ((r >> (8 - rl)) << ro) | ((g >> (8 - gl)) << go) | ((b >> (8 - bl)) << bo)
            return v.to_bytes(nb, "little")

        struct.pack_into("II", var, 16, 0, 0)  # x/y offset: the first buffer
        return Framebuffer(fd, path, var, line, smem_len), xres, yres, line, bpp, pack
    sys.exit("focus-timer: no framebuffer found (is the display permission granted?)")


def present(fd, cv, xres, yres, line):
    # Centre the 320x170 canvas on panels of another size.
    ox = max(0, (xres - W) // 2) * cv.bpp
    oy = max(0, (yres - H) // 2)
    width = min(W, xres) * cv.bpp
    for y in range(min(H, yres)):
        fd.write((oy + y) * line + ox, bytes(cv.rows[y][:width]))
    fd.flush()


def open_keyboard():
    paths = [os.environ.get("LV_LINUX_KEYBOARD_DEVICE"), os.environ.get("APPLAUNCH_LINUX_KEYBOARD_DEVICE")]
    paths += sorted(glob.glob("/dev/input/by-path/*kbd*")) + sorted(glob.glob("/dev/input/by-path/*event*"))
    paths += sorted(glob.glob("/dev/input/event*"))
    fds = []
    for p in paths:
        if not p:
            continue
        try:
            fds.append(os.open(p, os.O_RDONLY | os.O_NONBLOCK))
        except OSError:
            pass
        if fds and p in paths[:2]:
            break  # the launcher named the keyboard: use only that one
    return fds


EVENT = struct.Struct("llHHi")  # struct input_event on 64-bit Linux
KEY_ESC, KEY_BACKSPACE, KEY_TAB, KEY_ENTER, KEY_SPACE = 1, 14, 15, 28, 57
KEY_R, KEY_F, KEY_X, KEY_GRAVE, KEY_KPENTER = 19, 33, 45, 41, 96
KEY_UP, KEY_DOWN, KEY_EQUAL, KEY_MINUS = 103, 108, 13, 12


def read_keys(fd):
    keys = []
    while True:
        try:
            data = os.read(fd, EVENT.size * 32)
        except BlockingIOError:
            break
        except OSError:
            break
        if not data:
            break
        for i in range(0, len(data) - EVENT.size + 1, EVENT.size):
            _, _, etype, code, value = EVENT.unpack_from(data, i)
            if etype == 1 and value in (1, 2):  # EV_KEY press or repeat
                keys.append(code)
    return keys


def handle(st, code):
    """Applies one key; returns False to quit."""
    if st.alert:
        st.alert = None
        if code in (KEY_SPACE, KEY_ENTER, KEY_KPENTER):
            st.toggle()  # start the next session straight away
        return True
    if code in (KEY_ESC, KEY_GRAVE, KEY_BACKSPACE):
        return False
    if code in (KEY_SPACE, KEY_ENTER, KEY_KPENTER):
        st.toggle()
    elif code == KEY_R:
        st.reset()
    elif code == KEY_TAB:
        st.switch()
    elif code in (KEY_UP, KEY_F, KEY_EQUAL):
        st.adjust(+1)
    elif code in (KEY_DOWN, KEY_X, KEY_MINUS):
        st.adjust(-1)
    return True


# ---------------------------------------------------------------- preview

def write_png(path, cv, unpack):
    raw = b"".join(b"\0" + b"".join(unpack(row[i:i + cv.bpp]) for i in range(0, len(row), cv.bpp))
                   for row in cv.rows)

    def chunk(kind, data):
        c = kind + data
        return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c) & 0xFFFFFFFF)

    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", W, H, 8, 2, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b"")
    with open(path, "wb") as f:
        f.write(png)


def preview(path):
    cv = Canvas(lambda c: bytes(c), 24)
    st = State(load_settings())
    if os.environ.get("FOCUS_TIMER_PREVIEW_RUNNING"):
        st.running, st.started = True, time.monotonic() - 7 * 60 - 18
        st.done = 2
    if os.environ.get("FOCUS_TIMER_PREVIEW_ALERT"):
        st.done, st.alert, st.mode = 3, "focus", "break"
    render(cv, st)
    write_png(path, cv, lambda b: b)


# ---------------------------------------------------------------- main

def main():
    if os.environ.get("FOCUS_TIMER_PREVIEW"):
        preview(os.environ["FOCUS_TIMER_PREVIEW"])
        return
    fd, xres, yres, line, bpp, pack = open_framebuffer()
    if bpp not in (16, 24, 32):
        sys.exit("focus-timer: unsupported framebuffer depth %d" % bpp)
    keyboards = open_keyboard()
    if not keyboards:
        print("focus-timer: no keyboard found; the timer will run without input", file=sys.stderr)
    cv = Canvas(pack, bpp)
    st = State(load_settings())
    awake = KeepAwake()
    last_drawn = None
    while True:
        st.tick()
        awake.set(bool(st.running or st.alert))
        if st.chime_due():
            play_chime()
        frame = (st.mode, st.running, int(st.remaining()), st.done, st.settings[st.mode],
                 st.alert, st.alert and int(time.monotonic() * 2) % 2)
        if frame != last_drawn:
            render(cv, st)
            present(fd, cv, xres, yres, line)
            last_drawn = frame
        # Wake for a key, or in time for the next second to tick over.
        timeout = (st.remaining() % 1) or 1.0 if st.running else 1.0
        if st.alert:
            timeout = min(timeout, 0.25)
        ready, _, _ = select.select(keyboards, [], [], max(0.02, timeout))
        for kfd in ready:
            for code in read_keys(kfd):
                if not handle(st, code):
                    cv.fill((0, 0, 0))
                    present(fd, cv, xres, yres, line)
                    return


def log(msg):
    """Writes to stderr and to focus-timer.log in the data folder, for debugging on the device."""
    line = "%s focus-timer: %s" % (time.strftime("%H:%M:%S"), msg)
    print(line, file=sys.stderr, flush=True)
    try:
        with open(os.path.join(DATA_DIR, "focus-timer.log"), "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


if __name__ == "__main__":
    try:
        log("start pid %d, python %s, env %s" % (os.getpid(), sys.version.split()[0], {
            k: v for k, v in os.environ.items()
            if k.startswith(("LV_", "APPLAUNCH_", "SPKG_")) or k in ("DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR")}))
        log("devices: %s %s" % (glob.glob("/dev/fb*"), glob.glob("/dev/input/*") + glob.glob("/dev/input/by-path/*")))
        main()
        log("exit")
    except SystemExit as e:
        log("exit: %s" % e)
        raise
    except BaseException:
        import traceback
        log("crashed:\n" + traceback.format_exc())
        sys.exit(1)
