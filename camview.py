#!/usr/bin/env python3
"""camview.py - HND ear camera, unified single-process client.

No child processes and no shell glue: networking, protocol, decoding, GUI,
snapshots and H.264 recording all live in this one file and this one process.

Network policy: this program does not manage the Wi-Fi link at all. It talks to
the camera's IP address and treats the 511-byte JSON reply as the only readiness
test; joining the AP is NetworkManager's business. Note the camera serves one
client per power cycle, so a second run needs the camera switched off and on.

Output folders default to ~/Pictures and can be split: --PIC_DIR for snapshots,
--VID_DIR for recordings.

Usage:
  ./camview.py                  live window with overlay buttons
  ./camview.py --probe 15       no window, print frame rate, 15 s
  ./camview.py --test 10        record 10 s to ~/Pictures/HND-<date>-<time>.mp4
  ./camview.py --rec out.mp4    record until Ctrl+C
  ./camview.py --PIC_DIR ~/shots --VID_DIR ~/clips

Buttons (23x23 px, drawn with lines, top-left):
  1 four corner brackets  fullscreen                        key f
  2 horizontal line       mirror top/bottom                 key h
  3 vertical line         mirror left/right                 key v
  4 circled arrows        auto-rotate from the accelerometer key a
  5 sine wave             smooth the auto-rotate angle       key m
  6 square outline        snapshot -> <PIC_DIR>/HND-<date>-<time>.jpg
  7 red dot               record -> <VID_DIR>/HND-<date>-<time>.mp4
  i  toast with device info, frame rate and current angle
Quit: q, Esc, or close the window.

The four view toggles are remembered in ~/.config/hnd-cam/view.json, so they
survive a restart. Python-only equivalent of the Go client in HND-go/; the
protocol, the smoothing filter and the easter egg behave identically.
"""
import argparse
import io
import json
import math
import os
import queue
import signal
import socket
import sys
import threading
import time
import tkinter as tk

from PIL import Image, ImageTk

try:
    import av
except ImportError:      # recording disabled, everything else still works
    av = None

CAM = "192.168.1.1"
BCAST = "255.255.255.255"
PORT_CTRL = 46526
PORT_VID = 44506
PORT_IMU = 52219
HS = b"\x66\x30\x01\x01"
VIDEO_REQ = b"\x20\x36"
IMU_REQ = b"\x86\x06\x01"

PIC_DIR = (os.environ.get("HND_PIC_DIR") or os.environ.get("HND_DIR")
           or os.path.join(os.path.expanduser("~"), "Pictures"))
VID_DIR = (os.environ.get("HND_VID_DIR") or os.environ.get("HND_DIR")
           or os.path.join(os.path.expanduser("~"), "Pictures"))
WIN = int(os.environ.get("SIZE", "576"))
ROT_OFFSET = 90          # degrees CCW added to the auto-rotate angle (calibrated)
FPS = 17
VIDEO_TIMEOUT = 12.0

# smoothing, mirroring HND-go/ui/src/smoothing.ts
TAU = 0.150              # low-pass time constant, seconds
MAX_STEP = 60.0          # deg of error: beyond this it is probably a glitch
HOLD_SAMPLES = 5         # ... unless it persists this long, then it is real
SINGULAR_COUNTS = 22.0   # |gravity| below this: the angle does not exist
SPIN_BASE = 200.0        # easter egg start speed, deg/s (33 1/3 rpm)
SPIN_GROWTH = 1.2        # multiplied every second
SPIN_MAX = 1500.0        # deg/s cap

CFG_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME")
                       or os.path.join(os.path.expanduser("~"), ".config"),
                       "hnd-cam")
CFG_FILE = os.path.join(CFG_DIR, "view.json")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


def stamp():
    return time.strftime("HND-%Y%m%d-%H%M%S")


def wrap180(deg):
    """Shortest signed representation, -180..180."""
    a = deg % 360.0
    return a - 360.0 if a > 180.0 else a


def trim_jpeg(buf):
    """The camera appends 5 bytes after the end marker: 00 + u32 jpeg length.

    Cut at the last ff d9 instead of trusting the datagram end, exactly like
    trimJPEG in the Go client."""
    if len(buf) < 4 or buf[:2] != b"\xff\xd8":
        return None
    end = buf.rfind(b"\xff\xd9")
    if end < 2:
        return None
    return bytes(buf[:end + 2])


def load_prefs():
    try:
        with open(CFG_FILE, "r", encoding="utf-8") as fh:
            d = json.load(fh)
        return {k: bool(d[k]) for k in ("flip_h", "flip_v", "auto_rot", "smooth")
                if isinstance(d.get(k), bool)}
    except Exception:
        return {}


def save_prefs(d):
    try:
        os.makedirs(CFG_DIR, exist_ok=True)
        with open(CFG_FILE, "w", encoding="utf-8") as fh:
            json.dump(d, fh)
    except Exception as e:
        log("could not save view state:", e)


# --------------------------------------------------------------------------- net
class Net(threading.Thread):
    """Owns the camera sockets: handshake, video fragments, accelerometer angle."""

    def __init__(self):
        super().__init__(daemon=True)
        self.stop_ev = threading.Event()
        self.frames = queue.Queue(maxsize=2)
        self.angle = 0.0
        self.info = None
        self.raw_angle = 0.0          # last atan2(ay, az), unsmoothed
        self.reliable = False         # False when gravity is near the lens axis
        self.samples = 0              # telemetry packet counter, 0 = none yet
        self.frames_seen = 0
        self.first_frame_at = None
        self.connected = False
        self.sock_v = None
        self.sock_i = None
        self._cur = bytearray()
        self._frag = 0                # next expected fragment index
        self._bad = False             # a fragment is missing in this frame
        self.dropped = 0              # frames thrown away incomplete

    # -- setup helpers
    @staticmethod
    def _bind(port):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
        except OSError:
            pass
        s.bind(("", port))
        s.setblocking(False)
        return s

    def _handshake(self):
        hs = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        hs.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        hs.settimeout(0.25)
        try:
            for dst in (BCAST, CAM):
                try:
                    hs.sendto(HS, (dst, PORT_CTRL))
                except OSError:
                    pass
            t = time.time()
            while time.time() - t < 0.25:
                try:
                    d, _ = hs.recvfrom(4096)
                except OSError:
                    break
                if len(d) > 100:
                    self.info = d
                    return True
        finally:
            hs.close()
        return False

    def _ask(self):
        for s, port, payload in ((self.sock_v, PORT_VID, VIDEO_REQ),
                                 (self.sock_i, PORT_IMU, IMU_REQ)):
            try:
                s.sendto(payload, (CAM, port))
            except OSError:
                pass

    # -- main loop
    def run(self):
        self.sock_v = self._bind(PORT_VID)
        self.sock_i = self._bind(PORT_IMU)
        next_hs = 0.0
        next_ask = 0.0
        last_frame = time.time()
        while not self.stop_ev.is_set():
            now = time.time()
            if now >= next_hs:
                if self._handshake():
                    self.connected = True
                    self._ask()
                    next_ask = now + 3.0
                    last_frame = now
                next_hs = now + 0.5
            if now >= next_ask:
                self._ask()
                next_ask = now + 3.0
            got = False
            while True:                              # drain video
                try:
                    d, _ = self.sock_v.recvfrom(2048)
                except OSError:
                    break
                got = True
                if len(d) < 5 or d[3] != 0x04:
                    continue
                last, frag = d[1], d[2]
                # Fragment indices are 1-based. Radio loss is real: about 4 %
                # of frames are missing a fragment, and a frame missing a
                # middle fragment still starts with SOI and ends with EOI, so
                # it would decode into a torn image. Track the exact index and
                # throw the whole frame away instead.
                if frag <= 1:
                    self._cur = bytearray(d[4:])
                    self._frag = 2
                    self._bad = False
                elif frag == self._frag and not self._bad:
                    self._cur += d[4:]
                    self._frag += 1
                else:
                    self._bad = True
                if last & 0x01:
                    jpg = trim_jpeg(self._cur) if not self._bad else None
                    if jpg:
                        self._push(jpg)
                        last_frame = time.time()
                    elif self._cur:
                        self.dropped += 1
                    self._cur = bytearray()
                    self._frag = 0
                    self._bad = False
            while True:                              # drain imu
                try:
                    m, _ = self.sock_i.recvfrom(2048)
                except OSError:
                    break
                got = True
                if len(m) >= 24:
                    ay = m[2] - 256 if m[2] > 127 else m[2]
                    az = m[4] - 256 if m[4] > 127 else m[4]
                    self.raw_angle = math.degrees(math.atan2(ay, az))
                    self.reliable = math.hypot(ay, az) >= SINGULAR_COUNTS
                    self.angle = self.raw_angle
                    self.samples += 1
            if not got:
                time.sleep(0.002)
            if self.connected and time.time() - last_frame > VIDEO_TIMEOUT:
                self.connected = False
                log("no video for %.0f s, re-handshaking" % VIDEO_TIMEOUT)
                next_hs = 0.0
        for s in (self.sock_v, self.sock_i):
            try:
                s.close()
            except OSError:
                pass

    def _push(self, jpg):
        self.frames_seen += 1
        if self.first_frame_at is None:
            self.first_frame_at = time.time()
        try:
            self.frames.get_nowait()          # keep only the newest
        except queue.Empty:
            pass
        try:
            self.frames.put_nowait(jpg)
        except queue.Full:
            pass

    def stop(self):
        self.stop_ev.set()


# --------------------------------------------------------------------- smoothing
class AngleSmoother:
    """Wrap-aware low-pass of the absolute angle. Port of smoothing.ts.

    atan2 is periodic, and a running sum of steps would keep every lost or
    mis-measured step forever - after a couple of turns the picture ends up
    rotated by a few degrees. This filters the absolute angle instead, using
    the shortest signed error, so an error is always corrected and never
    accumulates:

        err    = wrap180(raw - value)      # always the short way round
        value += (1 - exp(-dt / TAU)) * err

    A jump bigger than MAX_STEP is treated as a corrupt sample and ignored,
    unless it persists for HOLD_SAMPLES, in which case it is real motion (or
    the camera was simply turned fast) and is followed.
    """

    def __init__(self):
        self.value = None             # filtered angle, degrees
        self.big = 0                  # consecutive samples with a big error
        self.held = 0                 # glitch samples ignored
        self.last = 0.0
        self.unreliable = False
        self.spin_now = False
        self.rate = SPIN_BASE
        self.spins = 0

    @property
    def spinning(self):
        return self.spin_now

    def reset(self, deg):
        self.value = deg
        self.big = 0
        self.held = 0
        self.last = 0.0
        self.unreliable = False
        self.spin_now = False
        self.rate = SPIN_BASE

    def push(self, raw, now, reliable, easter=False):
        if self.value is None:
            self.reset(raw)
            self.last = now
            return self.value

        dt = 0.0 if self.last == 0 else max(0.001, min(now - self.last, 0.5))
        self.last = now

        if not reliable:
            # gravity is parallel to the lens axis: the angle does not exist
            self.unreliable = True
            if not easter:
                self.spin_now = False
                self.rate = SPIN_BASE
                return self.value
            if not self.spin_now:
                self.spins += 1
                self.rate = SPIN_BASE
                self.spin_now = True
            self.rate = min(SPIN_MAX, self.rate * (SPIN_GROWTH ** dt))
            self.value = wrap180(self.value + self.rate * dt)
            return self.value

        self.spin_now = False
        self.rate = SPIN_BASE
        self.unreliable = False

        err = (raw - self.value + 180.0) % 360.0 - 180.0
        if abs(err) > MAX_STEP:
            self.big += 1
            if self.big < HOLD_SAMPLES:
                self.held += 1
                return self.value
        else:
            self.big = 0

        if dt > 0:
            self.value = wrap180(self.value + (1.0 - math.exp(-dt / TAU)) * err)
        return self.value


# ----------------------------------------------------------------------- encoder
class Encoder:
    """H.264 writer; encoding happens in this process through PyAV."""

    def __init__(self):
        self.container = None
        self.stream = None
        self.path = None
        self.frames = 0
        self.t0 = None

    @property
    def active(self):
        return self.container is not None

    def start(self, path):
        if av is None:
            log("recording unavailable: PyAV not installed")
            return False
        self.path = path
        self.container = av.open(path, mode="w")
        self.stream = self.container.add_stream("h264", rate=FPS)
        self.stream.width = 432
        self.stream.height = 432
        self.stream.pix_fmt = "yuv420p"
        self.frames = 0
        self.t0 = time.time()
        return True

    def write(self, img):
        if not self.active:
            return
        try:
            for pkt in self.stream.encode(av.VideoFrame.from_image(img)):
                self.container.mux(pkt)
            self.frames += 1
        except Exception as e:
            log("encode error:", e)
            self.close()

    def close(self):
        if self.container is None:
            return self.path, self.frames, 0.0
        dur = time.time() - (self.t0 or time.time())
        try:
            for pkt in self.stream.encode():
                self.container.mux(pkt)
        except Exception as e:
            log("flush error:", e)
        try:
            self.container.close()
        except Exception as e:
            log("close error:", e)
        path, self.path = self.path, None
        n, self.frames = self.frames, 0
        self.container, self.stream, self.t0 = None, None, None
        return path, n, dur


# -------------------------------------------------------------------------- gui
class App:
    def __init__(self, root, net):
        self.root = root
        self.net = net
        prefs = load_prefs()
        self.flip_h = prefs.get("flip_h", False)
        self.flip_v = prefs.get("flip_v", False)
        self.auto_rot = prefs.get("auto_rot", True)
        self.smooth = prefs.get("smooth", False)
        self.smoother = AngleSmoother()
        self.angle = 0.0
        self.seen_samples = 0
        self.announced_spins = 0
        self.frame_times = []
        self.status_at = 0.0
        self.dirty = False
        self.full = False
        self.last = None
        self.raw = None            # exact JPEG of the displayed frame, for snapping
        self.tkimg = None
        self.enc = Encoder()
        self.after_id = None
        self.toast_job = None
        self.done = False

        os.makedirs(PIC_DIR, exist_ok=True)
        os.makedirs(VID_DIR, exist_ok=True)
        root.title("HND ear camera")
        root.geometry("%dx%d+40+40" % (WIN, WIN))
        root.configure(bg="#101010")
        root.minsize(200, 200)
        root.protocol("WM_DELETE_WINDOW", self.quit)

        self.label = tk.Label(root, bg="#101010", fg="#888888",
                              text="waiting for camera ...", bd=0,
                              highlightthickness=0)
        self.label.pack(fill="both", expand=True)

        self.b_f = self.make_button(6, "full")
        self.b_h = self.make_button(33, "hline")
        self.b_v = self.make_button(60, "vline")
        self.b_a = self.make_button(87, "rotate")
        self.b_m = self.make_button(114, "wave")
        self.b_s = self.make_button(141, "square")
        self.b_r = self.make_button(168, "dot")
        self.b_f.bind("<Button-1>", lambda e: self.toggle_full())
        self.b_h.bind("<Button-1>", lambda e: self.toggle_h())
        self.b_v.bind("<Button-1>", lambda e: self.toggle_v())
        self.b_a.bind("<Button-1>", lambda e: self.toggle_auto())
        self.b_m.bind("<Button-1>", lambda e: self.toggle_smooth())
        self.b_s.bind("<Button-1>", lambda e: self.snapshot())
        self.b_r.bind("<Button-1>", lambda e: self.toggle_record())
        for b in (self.b_f, self.b_h, self.b_v, self.b_a, self.b_m, self.b_s, self.b_r):
            tk.Misc.lift(b)       # Canvas.lift() would raise an item, not the widget

        # status readout, top right: "17.3 fps - 168 deg ~"
        self.status = tk.Label(root, text="", font=("TkFixedFont", 9),
                               fg="#8fe08f", bg="#000000", bd=0, padx=4, pady=1)
        self.status.place(relx=1.0, x=-6, y=6, anchor="ne")
        tk.Misc.lift(self.status)

        # transient message line, bottom centre: black plate, white border
        self.toast_lbl = tk.Label(root, text="", font=("TkDefaultFont", 10),
                                  fg="#ffffff", bg="#000000", bd=1,
                                  relief="solid", padx=8, pady=2,
                                  highlightthickness=1,
                                  highlightbackground="#ffffff")

        for widget, flag in ((self.b_h, self.flip_h), (self.b_v, self.flip_v),
                             (self.b_a, self.auto_rot), (self.b_m, self.smooth)):
            self.set_active(widget, flag)

        for k, fn in (("f", self.toggle_full), ("h", self.toggle_h),
                      ("v", self.toggle_v), ("a", self.toggle_auto),
                      ("m", self.toggle_smooth), ("s", self.snapshot),
                      ("r", self.toggle_record), ("i", self.show_info)):
            root.bind(k, lambda e, fn=fn: fn())
        root.bind("<Escape>", lambda e: self.quit())
        root.bind("q", lambda e: self.quit())
        self.label.bind("<Configure>", lambda e: self.render())

        self.after_id = root.after(25, self.pump)

    # -- transient message
    def toast(self, msg, secs=10):
        self.toast_lbl.config(text=msg)
        self.toast_lbl.place(relx=0.5, rely=1.0, anchor="s", y=-8)
        tk.Misc.lift(self.toast_lbl)
        if self.toast_job:
            try:
                self.root.after_cancel(self.toast_job)
            except Exception:
                pass
        self.toast_job = self.root.after(int(secs * 1000), self.hide_toast)

    def hide_toast(self):
        self.toast_job = None
        try:
            self.toast_lbl.place_forget()
        except tk.TclError:
            pass

    # -- widgets
    def make_button(self, x, kind):
        c = tk.Canvas(self.root, width=23, height=23, bg="#e8e8e8",
                      bd=0, highlightthickness=1, highlightbackground="#777777")
        c.place(x=x, y=6, width=23, height=23)
        c.configure(cursor="hand2")
        self.draw_icon(c, kind)
        return c

    def draw_icon(self, c, kind):
        c.delete("all")
        if kind == "full":
            for x0, y0, dx, dy in ((5, 5, 1, 1), (18, 5, -1, 1),
                                   (5, 18, 1, -1), (18, 18, -1, -1)):
                c.create_line(x0, y0, x0 + 5 * dx, y0, fill="#000000", width=2)
                c.create_line(x0, y0, x0, y0 + 5 * dy, fill="#000000", width=2)
        elif kind == "hline":
            c.create_line(3, 12, 20, 12, fill="#000000", width=2)
        elif kind == "vline":
            c.create_line(11, 3, 11, 20, fill="#000000", width=2)
        elif kind == "rotate":
            c.create_oval(4, 4, 19, 19, outline="#000000", width=2)
            c.create_arc(7, 7, 16, 16, start=200, extent=110, style="arc",
                         outline="#000000", width=2)
            c.create_polygon(6, 12, 10, 11, 8, 15, fill="#000000", outline="")
            c.create_arc(7, 7, 16, 16, start=20, extent=110, style="arc",
                         outline="#000000", width=2)
            c.create_polygon(17, 11, 13, 12, 15, 8, fill="#000000", outline="")
        elif kind == "wave":
            for y in (9, 15):
                pts = []
                for x in range(3, 21):
                    pts.extend((x, y + 3 * math.sin((x - 3) * math.pi / 4)))
                c.create_line(*pts, fill="#000000", width=2, smooth=True)
        elif kind == "square":
            c.create_rectangle(4, 5, 19, 18, outline="#000000", width=2)
        elif kind == "dot":
            c.create_oval(4, 4, 19, 19, fill="#d40000", outline="#000000", width=1)
        elif kind == "stop":
            c.create_rectangle(5, 5, 18, 18, fill="#d40000", outline="#000000", width=1)

    @staticmethod
    def set_active(c, on):
        c.config(bg="#ffcf70" if on else "#e8e8e8")

    # -- image pipeline: flips, then rotation, then (for display) scaling
    def picture(self):
        """The frame at native 432x432 with the current view transform."""
        img = self.last
        if img is None:
            return None
        if self.flip_h:
            img = img.transpose(Image.FLIP_TOP_BOTTOM)
        if self.flip_v:
            img = img.transpose(Image.FLIP_LEFT_RIGHT)
        if self.auto_rot:
            img = img.rotate(-self.angle + ROT_OFFSET,
                             resample=Image.BILINEAR, expand=False)
        return img

    def shaped(self, img, scale_to=None):
        w, h = img.size
        if scale_to:
            k = min(scale_to[0] / w, scale_to[1] / h)
        else:
            k = 1.0
        size = (max(1, int(w * k)), max(1, int(h * k)))
        return img.resize(size, Image.BILINEAR) if size != img.size else img

    def render(self):
        pic = self.picture()
        if pic is None:
            return
        try:
            # always fit the current widget: freezing the scale while rotation
            # was on meant a window resize did not rescale the picture
            w = self.label.winfo_width()
            h = self.label.winfo_height()
            img = self.shaped(pic, (w, h) if w > 8 and h > 8 else None)
            self.tkimg = ImageTk.PhotoImage(img)
            self.label.configure(image=self.tkimg, text="")
        except tk.TclError:
            pass

    # -- actions
    def toggle_full(self):
        self.full = not self.full
        try:
            self.root.attributes("-fullscreen", self.full)
        except tk.TclError:
            pass
        self.set_active(self.b_f, self.full)

    def save(self):
        save_prefs({"flip_h": self.flip_h, "flip_v": self.flip_v,
                    "auto_rot": self.auto_rot, "smooth": self.smooth})

    def toggle_h(self):
        self.flip_h = not self.flip_h
        self.set_active(self.b_h, self.flip_h)
        self.save()
        self.render()

    def toggle_v(self):
        self.flip_v = not self.flip_v
        self.set_active(self.b_v, self.flip_v)
        self.save()
        self.render()

    def toggle_auto(self):
        self.auto_rot = not self.auto_rot
        self.set_active(self.b_a, self.auto_rot)
        if self.auto_rot:
            self.smoother.reset(self.angle)
        else:
            self.angle = 0.0
        self.save()
        self.render()

    def toggle_smooth(self):
        self.smooth = not self.smooth
        self.smoother.reset(self.angle)
        self.set_active(self.b_m, self.smooth)
        self.save()
        self.render()

    def show_info(self):
        info = {}
        if self.net.info:
            try:
                info = json.loads(self.net.info.decode("utf-8", "replace"))
            except Exception:
                info = {}
        fps = self.fps()
        tail = "%.1f fps - %d deg%s%s" % (
            fps, int(self.display_angle()), " ~" if self.smooth else "",
            " spinning" if self.smoother.spinning else "")
        if info.get("model"):
            self.toast("%s %s hw %s fw %s - %s"
                       % (info.get("brand", "?"), info.get("model", "?"),
                          info.get("hardware", "?"), info.get("firmware", "?"),
                          tail), 4)
        else:
            self.toast("no device info yet - " + tail, 4)

    def fps(self):
        now = time.time()
        self.frame_times = [t for t in self.frame_times if now - t < 2.0]
        if len(self.frame_times) < 2:
            return 0.0
        span = self.frame_times[-1] - self.frame_times[0]
        return (len(self.frame_times) - 1) / span if span > 0 else 0.0

    def display_angle(self):
        a = self.angle % 360
        return a - 360 if a > 180 else a

    def update_status(self):
        now = time.time()
        if now - self.status_at < 0.2:
            return
        self.status_at = now
        if self.net.samples == 0:
            self.status.config(text="waiting", fg="#f0c060")
            return
        text = "%.1f fps  %d deg%s%s" % (
            self.fps(), int(self.display_angle()),
            " ~" if self.smooth else "",
            " ↻" if self.smoother.spinning else "")
        self.status.config(text=text, fg="#8fe08f")

    def snapshot(self):
        img = self.picture()
        if img is None:
            return
        fn = os.path.join(PIC_DIR, stamp() + ".jpg")
        try:
            img.save(fn, quality=92)
            log("snapshot:", fn)
            self.toast("snapshot: %s" % os.path.basename(fn))
        except Exception as e:
            log("snapshot failed:", e)
            self.toast("snapshot failed: %s" % e)
            return
        self.b_s.config(bg="#8fe08f")
        self.root.after(250, lambda: self.b_s.config(bg="#e8e8e8"))

    def toggle_record(self):
        if self.enc.active:
            path, n, dur = self.enc.close()
            self.draw_icon(self.b_r, "dot")
            self.set_active(self.b_r, False)
            if path and n:
                log("recording saved: %s (%d frames, %.1f s)" % (path, n, dur))
                self.toast("recording saved: %s (%d frames, %.1f s)"
                           % (os.path.basename(path), n, dur))
            elif path:
                log("recording empty:", path)
                self.toast("recording empty: %s"
                           % os.path.basename(path))
                if os.path.exists(path):
                    os.remove(path)
        else:
            fn = os.path.join(VID_DIR, stamp() + ".mp4")
            if self.enc.start(fn):
                self.draw_icon(self.b_r, "stop")
                self.set_active(self.b_r, True)
                log("recording started:", fn)
                self.toast("recording started: %s" % os.path.basename(fn))
            else:
                self.toast("recording unavailable: PyAV missing")

    # -- frame pump
    def pump(self):
        if self.done:
            return
        if self.net.stop_ev.is_set():
            self.quit()
            return
        jpg = None
        try:
            jpg = self.net.frames.get_nowait()
        except queue.Empty:
            pass
        if jpg is not None:
            try:
                img = Image.open(io.BytesIO(jpg))
                img.load()
            except Exception:
                img = None
            if img is not None:
                self.last = img
                self.raw = jpg
                self.frame_times.append(time.time())
                self.dirty = True
                if self.enc.active:
                    self.enc.write(self.picture())

        # one smoother push per telemetry sample, not per gui tick
        if self.net.samples and self.net.samples != self.seen_samples:
            self.seen_samples = self.net.samples
            if self.auto_rot:
                if self.smooth:
                    # the easter egg stays hidden unless every view toggle is on
                    easter = self.flip_h and self.flip_v and self.auto_rot and self.smooth
                    self.angle = self.smoother.push(self.net.raw_angle, time.time(),
                                                    self.net.reliable, easter)
                    if self.smoother.spinning and self.smoother.spins > self.announced_spins:
                        self.announced_spins = self.smoother.spins
                        self.toast("no gravity - spinning up", 3)
                else:
                    self.angle = self.net.raw_angle
                self.dirty = True

        if self.dirty:
            self.render()
            self.dirty = False
        if self.last is None:
            self.label.config(
                text="%s waiting for camera at %s ..."
                     % (time.strftime("%H:%M:%S"), CAM))
        self.update_status()
        self.after_id = self.root.after(25, self.pump)

    def quit(self):
        if self.done:
            return
        self.done = True
        if self.after_id:
            try:
                self.root.after_cancel(self.after_id)
            except Exception:
                pass
        if self.enc.active:
            path, n, _ = self.enc.close()
            if path and n:
                log("recording saved:", path)
        self.net.stop()
        self.net.join(timeout=2.0)
        try:
            self.root.quit()        # tear the window down after mainloop returns
        except tk.TclError:
            pass


# ------------------------------------------------------------------------- modes
def run_headless(seconds, out_path=None, quiet=False):
    net = Net()
    net.start()
    stop = {"flag": False}
    signal.signal(signal.SIGINT, lambda *a: stop.update(flag=True))
    enc = Encoder()
    if out_path:
        enc.start(out_path)
    t0 = time.time()
    try:
        while not stop["flag"] and (seconds <= 0 or time.time() - t0 < seconds):
            try:
                jpg = net.frames.get(timeout=0.3)
            except queue.Empty:
                continue
            if out_path:
                img = Image.open(io.BytesIO(jpg))
                img.load()
                enc.write(img)
    finally:
        net.stop()
        net.join(timeout=2.0)
    dt = time.time() - t0
    n = net.frames_seen
    if out_path:
        path, frames, dur = enc.close()
        log("recorded %s: %d frames in %.1f s (%.1f fps)" % (
            path, frames, dur, frames / dur if dur else 0))
    if not quiet:
        log("frames=%d in %.1f s (%.1f fps), %d torn frames dropped"
            % (n, dt, n / dt if dt else 0, net.dropped))
    return n


def main():
    global PIC_DIR, VID_DIR
    ap = argparse.ArgumentParser(description="HND ear camera client")
    ap.add_argument("--probe", type=float, metavar="SEC", help="headless frame-rate test")
    ap.add_argument("--test", type=float, metavar="SEC", help="record SEC to VID_DIR")
    ap.add_argument("--rec", metavar="FILE", help="record until Ctrl+C")
    ap.add_argument("--PIC_DIR", metavar="PATH", help="snapshot folder")
    ap.add_argument("--VID_DIR", metavar="PATH", help="recording folder")
    a = ap.parse_args()
    if a.PIC_DIR:
        PIC_DIR = os.path.expanduser(a.PIC_DIR)
    if a.VID_DIR:
        VID_DIR = os.path.expanduser(a.VID_DIR)

    if a.probe:
        run_headless(a.probe)
        return 0
    if a.test:
        out = os.path.join(VID_DIR, stamp() + ".mp4")
        os.makedirs(VID_DIR, exist_ok=True)
        run_headless(a.test, out_path=out, quiet=True)
        return 0
    if a.rec:
        out = a.rec if os.path.isabs(a.rec) else os.path.join(os.getcwd(), a.rec)
        run_headless(0, out_path=out, quiet=True)
        return 0

    net = Net()
    net.start()
    root = tk.Tk()
    app = App(root, net)
    signal.signal(signal.SIGINT, lambda *x: net.stop())
    root.mainloop()
    try:
        root.destroy()
    except tk.TclError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
