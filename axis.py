# A local replacement web GUI for old AXIS network cameras (VAPIX 2 / firmware 4.x),
# plus a receiver for the images the camera uploads on motion.
#
# The camera's own GUI needs a Java applet for motion detection and ActiveX or a Java applet
# for live video, so it is unusable in a current browser. Everything it does is a thin layer
# over a handful of CGIs, which is what this file talks to instead.
#
# Note on speed: firmware 4.x runs Linux 2.6.23 with tcp_tw_recycle, which silently drops
# SYNs for up to 60 s after a closed connection when the client's TCP timestamp is lower than
# the previous one. Any single request can therefore take 35 or 67 s. Optional fix on the
# host running this file:
#   macOS:  sudo sysctl -w net.inet.tcp.rfc1323=0
#   Linux:  iptables -t mangle -A OUTPUT -d <camera-ip> -p tcp --syn -j TCPOPTSTRIP --strip-options timestamp
import datetime
import io
import json
import os
import re
import socket
import socketserver
import sys
import threading
import time
import xml.etree.ElementTree as ET
from urllib.parse import urlencode

import requests
from flask import Flask, Response, jsonify, request, send_from_directory
from requests.auth import HTTPBasicAuth
from werkzeug.serving import WSGIRequestHandler

# The camera speaks HTTP/1.0 and waits for the connection to close instead of honouring
# Content-Length. Werkzeug answers HTTP/1.1 and keeps the socket open, so the camera stalls
# for 60 s, gives up and retries the same image; only one picture per event ever arrives.
# Answering HTTP/1.0 makes the server close after each response.
WSGIRequestHandler.protocol_version = "HTTP/1.0"

sys.stdout.reconfigure(line_buffering=True)  # so print() reaches a log file / journal promptly

HOST = os.environ.get("AXIS_HOST", "")
UPLOAD_DIR = os.path.abspath(os.environ.get("UPLOAD_DIR", "./uploads"))
PORT = int(os.environ.get("PORT", "6001"))  # not 6000: browsers refuse it as an unsafe port
# The camera uploads to its own listener, not to Flask; see UploadHandler.
UPLOAD_PORT = int(os.environ.get("UPLOAD_PORT", PORT + 1))
CREDS = os.environ.get("AXIS_CREDS", ".axis-creds")
# Address the camera should upload to. Only needed when this cannot be detected from the
# route to the camera, i.e. behind NAT (a bridged container) or a reverse proxy.
# Accepts "host" or "host:port".
ADVERTISE = os.environ.get("ADVERTISE_HOST", "")
TIMEOUT = (130, 30)  # connect: Linux retries SYN at 63 and 127 s, see the note above
# Push notifications. An empty NTFY_URL turns the feature off entirely, so nobody has to
# run a notification server to use the rest of this.
NTFY_URL = os.environ.get("NTFY_URL", "")  # e.g. http://127.0.0.1:8080/axis-motion
NTFY_TOKEN = os.environ.get("NTFY_TOKEN", "")
# Measured traffic is around 29 events a day, which is a lot of pushes. One notification,
# then quiet. Suppressed events are still recorded and still listed under Recordings.
NOTIFY_COOLDOWN = int(os.environ.get("NOTIFY_COOLDOWN", "600"))  # seconds; 0 sends always
# Retention. Nothing is ever deleted unless this is set, so upgrading to a newer version of
# this file never starts throwing away somebody's recordings on its own.
RETENTION_DAYS = int(os.environ.get("RETENTION_DAYS", "0"))  # 0 keeps everything
# Monitoring. A camera that simply stops looks exactly like a quiet week, because the
# absence of notifications is indistinguishable from nothing happening.
HEALTH_INTERVAL = int(os.environ.get("HEALTH_INTERVAL", "3600"))  # seconds; 0 disables
# Measured over 31 days on a camera watching a front door: the longest normal silence was
# 17.9 h, and 24 h would have produced no false alarms at all. Below ~18 h it starts crying
# wolf about quiet Saturdays.
UPLOAD_SILENCE = int(os.environ.get("UPLOAD_SILENCE", "86400"))  # seconds without uploads

if not HOST:
    sys.exit("AXIS_HOST is not set. Example: AXIS_HOST=192.0.2.10 python3 axis.py")
try:
    with open(CREDS) as f:
        USER, PASS = f.read().strip().split(":", 1)
except (OSError, ValueError):
    sys.exit(f"Cannot read camera credentials from {CREDS!r}. "
             "Create it with a single line: username:password")
os.makedirs(UPLOAD_DIR, exist_ok=True)

# Left-hand menu. Every parameter group the camera exposes belongs to exactly one section;
# adding a section is one line here and nothing else.
SECTIONS = [
    ("image", "Image", ["Image", "ImageSource"]),
    ("network", "Network", ["Network", "SOCKS", "HTTPS", "SNMP", "Bandwidth"]),
    ("time", "Time", ["Time"]),
    ("audio", "Audio", ["Audio", "AudioSource"]),
    ("notify", "Notifications", ["Notify", "SMTP", "MailLogd"]),
    ("layout", "Live View", ["Layout"]),
    ("events", "Event parameters", ["Event", "EventServers", "Motion"]),
    ("system", "System", ["System", "Log", "StatusLED", "Input", "Output",
                          "Brand", "Properties"]),
]

# Parameters that can make the camera unreachable. Flagged for the user, never blocked.
RISKY = re.compile(r"^root\.(Network\.(BootProto|IPAddress|SubnetMask|DefaultRouter|"
                   r"Interface\.|Resolver\.|Routing\.|Filter\.|HTTP\.Authentication)|"
                   r"System\.(BoaPort|AlternateBoaPort|BoaProtViewer))")
KEY = re.compile(r"^root\.[A-Za-z0-9_.]+$")


class CameraError(Exception):
    pass


class Camera:
    def __init__(self, host, user, pw):
        self.base = f"http://{host}/axis-cgi/"
        self.auth = HTTPBasicAuth(user, pw)
        self.lock = threading.Lock()  # one connection at a time, see the note at the top

    def _request(self, method, path, **kw):
        with self.lock:  # released once the headers are in, also for streams
            try:
                return requests.request(method, self.base + path, auth=self.auth,
                                        timeout=TIMEOUT, **kw)
            except requests.ConnectionError as e:  # connect refused outright: one fresh try
                print("camera connect failed, retrying:", e)
                return requests.request(method, self.base + path, auth=self.auth,
                                        timeout=TIMEOUT, **kw)

    def get(self, path, stream=False, **params):
        r = self._request("GET", path, params=params, stream=stream)
        if r.status_code != 200:
            if stream:
                r.close()
            raise CameraError(f"{path} returned HTTP {r.status_code}")
        return r

    def param(self, kv):
        body = urlencode(kv, encoding="iso-8859-1")  # the camera speaks Latin-1
        r = self._request("POST", "admin/param.cgi", data=body,
                          headers={"Content-Type": "application/x-www-form-urlencoded"})
        r.encoding = "iso-8859-1"
        if r.status_code != 200 or r.text.lstrip().startswith("#"):  # errors: "# Error: ..."
            raise CameraError(r.text.strip() or f"HTTP {r.status_code}")
        return r.text

    def list(self):
        return dict(line.split("=", 1) for line in self.param({"action": "list"}).splitlines()
                    if "=" in line)

    def update(self, params):
        self.param({"action": "update", **params})

    def add(self, group, template, params):
        text = self.param({"action": "add", "group": group, "template": template, **params})
        m = re.search(r"\b([A-Z]\d+)\b", text)  # the camera answers "M1 OK"
        if not m:
            raise CameraError(text)
        return m.group(1)

    def remove(self, group):
        self.param({"action": "remove", "group": group})


app = Flask(__name__)
cam = Camera(HOST, USER, PASS)


# --------------------------------------------------------------------- upload receiver

def save_upload(ts, filename, data):
    name = f"{ts}-{os.path.basename(filename or 'image.jpg')}"
    with open(os.path.join(UPLOAD_DIR, name), "wb") as f:
        f.write(data)
    return name


# The address uploads actually arrive from. Reported, never trusted: see the warning text
# and note_camera_address() below.
_camera_seen = None
_camera_warned = None


def note_camera_address(ip):
    """Remember where uploads come from, and say so once when it is not where we are looking.

    The camera reveals its address on every upload. When that stops matching AXIS_HOST,
    everything that talks *to* the camera breaks — live video, the parameter editor, Capture,
    the test trigger — while uploads and notifications carry on arriving, because the camera
    pushes to us. That asymmetry hid a moved camera for six days once and three days again.

    This is only ever reported, never acted on. Anything on the network can post to the upload
    port, so treating the source address as the camera's would mean a single JPEG could
    redirect the credentials in AXIS_CREDS to whoever sent it. Hence the warning tells the
    reader to check the address rather than to apply it."""
    global _camera_seen, _camera_warned
    _camera_seen = ip
    if ip != HOST and _camera_warned != ip:
        _camera_warned = ip
        print(f"WARNING: uploads are arriving from {ip}, but AXIS_HOST is {HOST}. Live video "
              f"and every setting will fail until that is corrected. Check that {ip} really "
              f"is the camera before pointing AXIS_HOST at it.")


class UploadHandler(socketserver.StreamRequestHandler):
    """Receives the images the camera posts.

    This is deliberately not a Flask route. The camera's HTTP client waits for the server
    to close the connection and ignores Content-Length, and Werkzeug keeps the socket open
    after responding. The camera then stalls for 60 s, abandons the upload and retries the
    same picture, so only one image per event ever arrives. Forty lines of socket code that
    shut the connection down explicitly are worth more here than a WSGI server."""

    timeout = 30

    def handle(self):
        try:
            line = self.rfile.readline(8192)
            if not line:
                return
            method = line.split(b" ", 1)[0].upper()
            headers = {}
            while True:
                h = self.rfile.readline(8192)
                if h in (b"\r\n", b"\n", b""):
                    break
                k, _, v = h.decode("latin-1").partition(":")
                headers[k.strip().lower()] = v.strip()
            body = b""
            n = int(headers.get("content-length", "0") or 0)
            while n > 0:  # read exactly Content-Length; the camera appends a stray CRLF
                chunk = self.rfile.read(min(n, 65536))
                if not chunk:
                    break
                body += chunk
                n -= len(chunk)
            if method == b"POST" and body:
                ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
                m = re.search(r'filename="([^"]+)"', headers.get("content-disposition", ""))
                name = save_upload(ts, m.group(1) if m else "image.jpg", body)
                print("upload from", self.client_address[0], len(body), "bytes:", name)
                note_camera_address(self.client_address[0])
                notify_after_event()
            self.wfile.write(b"HTTP/1.0 200 OK\r\nContent-Length: 0\r\n"
                             b"Connection: close\r\n\r\n")
            self.wfile.flush()
        except (OSError, ValueError) as e:
            print("upload from", self.client_address[0], "failed:", e)
        finally:
            try:  # the camera is waiting for this, and only this
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class UploadServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


EVENT_GAP = 8  # seconds between two captures that starts a new event
# The camera boots at the Unix epoch and only reaches NTP once an hour, so a power cut is
# followed by an hour of pictures stamped 1970. Wide enough to allow any time zone between
# the camera's local time and this host's, narrow enough to catch a clock that never synced.
MAX_CLOCK_SKEW = datetime.timedelta(days=1)


def received_time(name):
    """When we wrote the file, from the prefix save_upload() puts on it. Always our own
    clock, so it is the trustworthy half of the name."""
    m = re.match(r"(\d{8})-(\d{6})", name)
    if m:
        try:
            return datetime.datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
        except ValueError:
            pass
    return None


def capture_time(name):
    """When the camera took the picture, from its own stamp in the filename, falling back
    to when we received it.

    The camera's stamp is the better answer when its clock is set, because it is when the
    shutter fired rather than when the upload landed. It is worthless after a power cut, and
    a 1970 stamp read as 2070 sorts the whole event into the future, ahead of everything
    real. So trust it only while it agrees with our own receive time."""
    received = received_time(name)
    m = re.search(r"(\d\d)-(\d\d)-(\d\d)_(\d\d)-(\d\d)-(\d\d)", name)
    if m:
        y, mo, d, H, M, S = (int(g) for g in m.groups())
        try:
            shot = datetime.datetime(2000 + y, mo, d, H, M, S)
            if received is None or abs(shot - received) <= MAX_CLOCK_SKEW:
                return shot
        except ValueError:
            pass
    return received or datetime.datetime.min


def uploaded_events():
    """Files grouped into events, newest event first, images within an event in order."""
    files = []
    for e in os.scandir(UPLOAD_DIR):
        if e.is_file():
            try:
                files.append((capture_time(e.name), e.name, e.stat().st_size))
            except OSError:
                pass  # removed while listing
    files.sort()
    events = []
    for f in files:
        if events and (f[0] - events[-1][-1][0]).total_seconds() <= EVENT_GAP:
            events[-1].append(f)
        else:
            events.append([f])
    events.reverse()
    return events


_UPLOAD_NAME = re.compile(r"^\d{8}-\d{6}-\d{6}-")  # the prefix save_upload() writes


def prune_uploads():
    """Delete uploads older than RETENTION_DAYS.

    Judged by capture_time(), so a picture ages out on the date the Recordings list shows it
    under rather than on some other clock.

    Deliberately narrow about what it will touch: regular files, sitting directly in
    UPLOAD_DIR, whose names this program wrote itself. A subdirectory, a symlink, a file
    somebody dropped in by hand: all left alone. This is the only code here that destroys
    data, so it would rather miss something than take something it should not."""
    if RETENTION_DAYS <= 0:
        return
    cutoff = datetime.datetime.now() - datetime.timedelta(days=RETENTION_DAYS)
    gone = freed = 0
    for e in os.scandir(UPLOAD_DIR):
        try:
            if not e.is_file(follow_symlinks=False) or not _UPLOAD_NAME.match(e.name):
                continue
            if capture_time(e.name) >= cutoff:
                continue
            size = e.stat().st_size
            os.remove(e.path)
        except OSError as err:  # one awkward file must not stop the sweep
            print("prune: cannot remove", e.name, err)
            continue
        gone += 1
        freed += size
    if gone:
        print(f"pruned {gone} images older than {RETENTION_DAYS} days, "
              f"{freed // 1024} kB freed")


def prune_periodically():
    """Sweep at startup, then daily. Daily is enough when the cutoff moves by the day, and
    sweeping at startup makes a configuration change visible at once."""
    while True:
        try:
            prune_uploads()
        except Exception as err:  # never let this thread die and stop all future pruning
            print("prune failed:", type(err).__name__, err)
        time.sleep(24 * 3600)


@app.get("/api/events")
def api_events():
    """The upload directory is the source of truth, so the list survives a restart."""
    try:
        limit = max(1, min(100, int(request.args.get("limit", 15))))
        offset = max(0, int(request.args.get("offset", 0)))
    except ValueError:
        return jsonify(error="Invalid offset or limit"), 400
    events = uploaded_events()
    items = [{"start": g[0][0].isoformat(sep=" ", timespec="seconds"),
              "seconds": int((g[-1][0] - g[0][0]).total_seconds()),
              "bytes": sum(f[2] for f in g),
              "files": [f[1] for f in g]}
             for g in events[offset:offset + limit]]
    return jsonify(items=items, total=len(events), offset=offset, limit=limit)


@app.get("/uploads/<name>")
def uploaded_file(name):
    return send_from_directory(UPLOAD_DIR, os.path.basename(name))


# --------------------------------------------------------------------------- our address

def _advertise():
    """"host:port" the camera can reach this server's upload listener on."""
    where = ADVERTISE
    if not where:  # the address the camera can reach us on; a UDP connect sends nothing
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect((HOST, 80))
            where = s.getsockname()[0]
            s.close()
        except OSError:
            where = "127.0.0.1"
    if ":" not in where:
        where = f"{where}:{UPLOAD_PORT}"
    return where


def upload_url():
    return f"http://{_advertise()}/upload"


def ui_url():
    """Where to send someone who taps a notification: the same host, but the web port.
    A reverse proxy in front of this would need a setting of its own; ADVERTISE_HOST
    describes the upload path, not this one."""
    return f"http://{_advertise().split(':')[0]}:{PORT}/#recordings"


# ------------------------------------------------------------------------- notifications

_notify_timer = None
_notify_lock = threading.Lock()
_last_notify = 0.0


def notify_after_event():
    """Arm a one-shot timer, restarting it on every picture that arrives.

    An event is over once nothing new has come in for EVENT_GAP seconds, which is the rule
    uploaded_events() groups by. Waiting for that silence is what makes this one
    notification per event instead of one per image, and it needs no second definition of
    where an event ends."""
    global _notify_timer
    if not NTFY_URL:
        return
    with _notify_lock:
        if _notify_timer:
            _notify_timer.cancel()
        _notify_timer = threading.Timer(EVENT_GAP + 1, send_notification)
        _notify_timer.daemon = True
        _notify_timer.start()


def best_frame(paths):
    """The picture least like the first one.

    The first picture of an event is pre-trigger, taken before anything happened, so the
    frame differing most from it holds whatever set the event off. Compared in greyscale at
    64x48, which is plenty to find the one with a person in it.

    Without Pillow, the largest file is the best guess available, on the theory that a
    busier frame compresses worse. Measured over 59 real events it is the weakest link
    here: it names the same frame 19% of the time and lands in the top three 44%, against
    6% for picking at random. Better than nothing, and better than the middle frame at
    17%, but do install Pillow if the picture matters."""
    try:
        from PIL import Image
    except ImportError:
        return max(paths, key=os.path.getsize)
    try:
        ref = list(Image.open(paths[0]).convert("L").resize((64, 48)).getdata())
    except OSError:
        return paths[0]
    best, score = paths[0], -1
    for q in paths[1:]:
        try:
            px = list(Image.open(q).convert("L").resize((64, 48)).getdata())
        except OSError:
            continue  # an upload still being written
        d = sum(abs(a - b) for a, b in zip(ref, px))
        if d > score:
            best, score = q, d
    return best


def event_attachment(paths):
    """(bytes, filename, content type) for the notification: a GIF of the whole event, or a
    single frame when there is only one or Pillow is missing.

    Pillow is imported here rather than at the top so it stays a soft dependency and the
    promise of two dependencies holds. Sizes measured on a real 13-image event: 640x480 is
    2686 kB, 320x240 is 692 kB, and every other frame at 320x240 is 372 kB."""
    def single():
        with open(best_frame(paths), "rb") as f:
            return f.read(), "motion.jpg", "image/jpeg"

    try:
        from PIL import Image
    except ImportError:
        return single()
    frames = []
    for q in paths:
        try:
            frames.append(Image.open(q).convert("RGB").resize((320, 240)))
        except OSError:
            pass  # an upload still being written
    if len(frames) < 2:
        return single()
    frames = frames[::2] if len(frames) > 12 else frames
    buf = io.BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:],
                   duration=700, loop=0, optimize=True)
    return buf.getvalue(), "motion.gif", "image/gif"


def ntfy(title, message, tags="", priority="", blob=None, filename=None, ctype=None):
    """PUT one message to ntfy, returning whether it was accepted.

    Shared by the motion notification and the health alarms, so there is a single place that
    knows about the headers, the token and what a failure looks like."""
    if not NTFY_URL:
        return False
    headers = {"Title": title, "Message": message, "Click": ui_url()}
    if tags:
        headers["Tags"] = tags
    if priority:
        headers["Priority"] = priority
    if filename:
        headers["Filename"] = filename
        headers["Content-Type"] = ctype
    if NTFY_TOKEN:
        headers["Authorization"] = f"Bearer {NTFY_TOKEN}"
    r = requests.put(NTFY_URL, data=blob or b"", headers=headers, timeout=30)
    if r.status_code != 200:
        print("ntfy returned HTTP", r.status_code, r.text.strip()[:200])
        return False
    return True


def send_notification():
    """Push one notification for the event that has just ended.

    Guarded as a whole on purpose: losing pictures because the notifier broke would be a
    worse failure than the one this feature exists to fix."""
    global _last_notify
    try:
        events = uploaded_events()
        if not events:
            return
        event = events[0]
        if NOTIFY_COOLDOWN:
            left = NOTIFY_COOLDOWN - (time.time() - _last_notify)
            if left > 0:
                print(f"notification suppressed, {int(left)} s of cooldown left")
                return
        paths = [os.path.join(UPLOAD_DIR, name) for _, name, _ in event]
        blob, filename, ctype = event_attachment(paths)
        seconds = int((event[-1][0] - event[0][0]).total_seconds())
        if not ntfy(f"Motion at {event[0][0]:%H:%M}",
                    f"{len(event)} images over {seconds} s",
                    tags="camera", blob=blob, filename=filename, ctype=ctype):
            return  # leave _last_notify alone, so the next event tries again
        _last_notify = time.time()
        print(f"notified: {len(event)} images, {len(blob)} bytes as {filename}")
    except Exception as e:  # deliberately broad; see the docstring
        print("notification failed:", type(e).__name__, e)


# ---------------------------------------------------------------------------- monitoring

_health = "ok"  # "ok" | "unreachable" | "silent"
_health_reported = False  # has the first check said anything yet


def camera_answers():
    """(model, None) when the camera answers, (None, reason) when it does not.

    Asks for one parameter rather than the whole list: 24 bytes and a tenth of a second
    against 17 kB and five seconds. The reply carries the model name, which makes this an
    identity check as well as a liveness check — when DHCP hands the camera's old address to
    some other device, that device will answer something, but not a model number. That is
    exactly what happened to .51 here."""
    try:
        text = cam.param({"action": "list", "group": "root.Brand.ProdNbr"})
    except (CameraError, requests.RequestException) as e:
        return None, type(e).__name__
    if "root.Brand.ProdNbr=" not in text:
        return None, "something answered but it is not an AXIS camera"
    return text.split("=", 1)[1].strip(), None


def last_upload_age():
    """Seconds since the newest upload, or None when there are none.

    Deliberately received_time() and not capture_time(). capture_time() prefers the camera's
    own stamp, which is in the camera's local time: here that is UTC+2 against a UTC host, so
    subtracting it from now() gave an age of minus 1.7 hours. The receive prefix is written by
    this program from this clock, so it is the only half of the name that can be compared
    against now() at all. Recordings wants the shutter time; this wants elapsed time."""
    newest = None
    for e in os.scandir(UPLOAD_DIR):
        try:
            if not e.is_file(follow_symlinks=False) or not _UPLOAD_NAME.match(e.name):
                continue
        except OSError:
            continue
        t = received_time(e.name)
        if t and (newest is None or t > newest):
            newest = t
    if newest is None:
        return None
    return (datetime.datetime.now() - newest).total_seconds()


def check_camera_health():
    """Resolve one of three states and notify only when it changes.

    A camera that is down for a week should produce one notification, not one per hour, and
    coming back has to be said too — otherwise there is no way to learn that it sorted itself
    out. Hence the state is remembered and only transitions are reported."""
    global _health, _health_reported
    model, why = camera_answers()
    if model is None:
        state = "unreachable"
        title = "Camera is not answering"
        message = (f"No reply from {HOST}: {why}. Nothing is being recorded. Check that the "
                   f"camera has power and that {HOST} is still its address.")
    else:
        age = last_upload_age()
        if age is not None and age > UPLOAD_SILENCE:
            state = "silent"
            title = "Camera is up but not recording"
            message = (f"{model} at {HOST} answers, but nothing has been uploaded for "
                       f"{age / 3600:.0f} h. Check that the event is enabled and that "
                       f"FileFormat is jpg — anything else disables uploading silently.")
        else:
            state = "ok"
            title = "Camera is back"
            message = f"{model} at {HOST} is answering again."
    if _health_reported and state == _health:
        return
    was, _health = _health, state
    if not _health_reported:
        # Say something once after start even when all is well, so the journal shows that
        # monitoring is actually running. Silence is the normal output of this function, and
        # silence is indistinguishable from a thread that died.
        _health_reported = True
        if state == "ok":
            print(f"camera health: {model} at {HOST} is answering, "
                  f"last upload {last_upload_age() or 0:.0f} s ago")
            return
    if state == "ok":
        print(f"camera recovered from {was}: {model} at {HOST}")
        ntfy(title, message, tags="white_check_mark", priority="default")
    else:
        print(f"WARNING: {title.lower()} ({was} -> {state}): {message}")
        ntfy(title, message, tags="rotating_light", priority="high")


def monitor_camera():
    """Sleeps before the first check on purpose: at startup the upload directory may be empty
    and the camera may be mid-handshake, and an alarm half a minute after a restart is noise.

    One connection an hour. Two things worth knowing, both inherited from the camera rather
    than introduced here: Camera.lock serialises camera access, and a check against a camera
    that has gone away takes about 260 s to fail, because the connect timeout has to tolerate
    this hardware's legitimate 67 s stalls and _request retries once. So a dead camera is
    reported roughly HEALTH_INTERVAL plus four minutes after it dies, and that check holds the
    lock while it waits."""
    while True:
        time.sleep(HEALTH_INTERVAL)
        try:
            check_camera_health()
        except Exception as e:  # this thread must outlive any single failure
            print("health check failed:", type(e).__name__, e)


# ------------------------------------------------------------------------------- state

def groups(p, prefix):
    """{"M0": {"Name": ..}, ...} for all keys under prefix."""
    out = {}
    for k, v in p.items():
        if k.startswith(prefix):
            idx, _, key = k[len(prefix):].partition(".")
            if key:
                out.setdefault(idx, {})[key] = v
    return out


def state(p=None):
    """Everything the page needs, from a single camera connection."""
    p = p or cam.list()
    return {
        "motion": groups(p, "root.Motion."),
        "servers": groups(p, "root.EventServers.HTTP."),
        "actions": groups(p, "root.Event.E0.Actions."),
        "event": {k[len("root.Event.E0."):]: v for k, v in p.items()
                  if k.startswith("root.Event.E0.")
                  and not k.startswith("root.Event.E0.Actions.")},
        "params": p,
        "risky": [k for k in p if RISKY.match(k)],
    }


@app.errorhandler(requests.RequestException)
def cam_unreachable(e):
    print("camera unreachable:", type(e).__name__)
    return jsonify(error=f"Camera is not responding ({type(e).__name__})"), 504


@app.errorhandler(CameraError)
def cam_error(e):
    return jsonify(error=str(e)), 502


@app.get("/")
def index():
    return (HTML.replace("__UPLOAD_URL__", upload_url())
                .replace("__SECTIONS__", json.dumps(SECTIONS))
                .replace("__CAMERA__", HOST))


@app.get("/api/camera-address")
def camera_address():
    """Deliberately does not touch the camera: this has to answer precisely when the camera
    is unreachable, which is when a mismatch matters most. Going through state() would mean
    returning 504 exactly then."""
    return jsonify(configured=HOST, seen=_camera_seen)


@app.get("/api/state")
def api_state():
    return jsonify(state())


# ------------------------------------------------------------------- generic parameters

def parse_defs(xml_text):
    """The camera describes every parameter's type, allowed values and label in
    listdefinitions. Turn that into {key: {kind, nice, values|min|max|true|false}}."""
    # Re-encode: the document declares iso-8859-1, and ElementTree rejects a str that does.
    root = ET.fromstring(xml_text.encode("iso-8859-1"))
    out = {}

    def walk(el, path):
        for child in el:
            tag = child.tag.rpartition("}")[2]
            name = child.get("name")
            if tag == "group":
                walk(child, f"{path}.{name}" if path else name)
            elif tag == "parameter":
                d = {"nice": child.get("niceName") or name}
                ty = child.find("{*}type")
                if ty is not None and len(ty):
                    k = ty[0]
                    d["kind"] = kind = k.tag.rpartition("}")[2]
                    if kind == "bool":
                        d["true"], d["false"] = k.get("true"), k.get("false")
                    elif kind == "enum":
                        d["values"] = [[e.get("value"), e.get("niceValue") or e.get("value")]
                                       for e in k]
                    else:
                        for a in ("min", "max", "maxlen"):
                            if k.get(a) is not None:
                                d[a] = k.get(a)
                out[f"{path}.{name}"] = d

    walk(root, "")
    return out


_defs = None
_defs_lock = threading.Lock()


@app.get("/api/defs")
def api_defs():
    """Parameter definitions. Fixed for a given firmware, so fetched once and cached."""
    global _defs
    with _defs_lock:
        if _defs is None:
            _defs = parse_defs(cam.param({"action": "listdefinitions",
                                          "listformat": "xmlschema"}))
    return jsonify(_defs)


@app.put("/api/params")
def put_params():
    changed = request.json or {}
    bad = [k for k in changed if not KEY.match(k)]
    if bad:
        return jsonify(error=f"Invalid parameter key: {bad[0]}"), 400
    if changed:
        cam.update(changed)  # the whole batch in one connection
        print("params updated:", " ".join(sorted(changed)))  # keys only, never values
    return jsonify(state())


# ------------------------------------------------------------------------ motion windows

FIELDS = ("Name", "WindowType", "Left", "Top", "Right", "Bottom",
          "Sensitivity", "History", "ObjectSize")


def window_fields(prefix):
    return {f"{prefix}.{k}": request.json[k] for k in FIELDS}


@app.post("/api/motion")
def motion_add():
    new = cam.add("Motion", "motion",
                  {"Motion.M.ImageSource": "0", **window_fields("Motion.M")})
    return jsonify(added=new, **state())


@app.put("/api/motion/<idx>")
def motion_update(idx):
    if not re.fullmatch(r"M\d", idx):
        return jsonify(error="Invalid window"), 400
    cam.update(window_fields(f"root.Motion.{idx}"))
    return jsonify(state())


@app.delete("/api/motion/<idx>")
def motion_delete(idx):
    if not re.fullmatch(r"M\d", idx):
        return jsonify(error="Invalid window"), 400
    cam.remove(f"root.Motion.{idx}")
    return jsonify(state())


# -------------------------------------------------------------------- upload target (event)

@app.put("/api/upload-target")
def upload_target():
    b = request.json
    p = cam.list()
    servers = groups(p, "root.EventServers.HTTP.")
    actions = groups(p, "root.Event.E0.Actions.")
    upd = {}
    srv = next(iter(servers), None)
    if srv:
        upd[f"root.EventServers.HTTP.{srv}.Address"] = b["url"]
    else:
        h = "root.EventServers.HTTP.H."
        srv = cam.add("root.EventServers.HTTP", "http_config", {
            h + "Name": "axis.py", h + "Address": b["url"], h + "Login": "", h + "Password": "",
            h + "Proxy": "", h + "ProxyPort": "0", h + "ProxyLogin": "", h + "ProxyPassword": ""})
    http = next((a for a, v in actions.items()
                 if v.get("Type") == "U" and v.get("Protocol") == "HTTP"), None)
    if http:
        upd[f"root.Event.E0.Actions.{http}.Server"] = srv
    else:
        a = "root.Event.E0.Actions.A."
        cam.add("root.Event.E0.Actions", "httpaction",
                {a + "Type": "U", a + "Protocol": "HTTP", a + "Server": srv, a + "Order": "0"})
    for a, v in actions.items():  # drop other upload actions (the stock SMTP mail action)
        if a != http and v.get("Type") == "U":
            cam.remove(f"root.Event.E0.Actions.{a}")
    pre, post, mi = int(b["pre"]), int(b["post"]), int(b["min_interval"])
    jpg = b["fileformat"] != "mp4"
    window = next(iter(groups(p, "root.Motion.")), "M0")
    e = "root.Event.E0."
    upd.update({  # Enabled flips last, so a timeout never leaves a half-built event enabled
        e + "Enabled": "yes" if b["enabled"] else "no",
        e + "SWInput": f"IO5:/|{window}:/",  # web button, or motion starting in the window
        e + "FileFormat": "jpg" if jpg else "mp4",  # "jpg" as in the camera's own page
        e + "FileName": "image.jpg" if jpg else "image.mp4",
        e + "IncludePreTrigger": "yes" if pre else "no",
        e + "PreTriggerSize": pre, e + "MPEGPreTriggerDuration": pre,
        e + "IncludePostTrigger": "yes" if post else "no",
        e + "PostTriggerSize": post, e + "MPEGPostTriggerDuration": post,
        e + "MinimumTriggerInterval": "%02d:%02d:%02d" % (mi // 3600, mi // 60 % 60, mi % 60),
    })
    cam.update(upd)
    return jsonify(state())


@app.post("/api/upload-target/test")
def upload_target_test():
    r = cam.get("operator/httptest.cgi", address=request.json["url"], username="", password="",
                proxyaddress="", proxyport="", proxylogin="", proxypassword="")
    t = r.text.strip()
    return jsonify(ok="Error" not in t and "Fail" not in t, text=t)


@app.post("/api/trigger")
def trigger():
    """Fire virtual input 6 (the web button, IO5) so the event runs without real motion."""
    cam.get("io/virtualinput.cgi", action="6:/")
    # The input must stay high long enough for the event to run: a back-to-back pulse
    # is missed entirely, and a short one yields pre-trigger frames but no post-trigger.
    time.sleep(6)
    cam.get("io/virtualinput.cgi", action="6:\\")
    return jsonify(ok=True)


# ------------------------------------------------------------------------ live video/level

@app.get("/video.mjpg")
def video():
    r = cam.get("mjpg/video.cgi", stream=True, resolution="640x480", camera="1")

    def gen():
        try:
            for chunk in r.iter_content(8192):
                yield chunk
        finally:
            r.close()  # GeneratorExit when the browser drops the connection

    return Response(gen(), content_type=r.headers.get("Content-Type", "multipart/x-mixed-replace"),
                    headers={"Cache-Control": "no-store"})


@app.get("/snapshot.jpg")
def snapshot():
    r = cam.get("jpg/image.cgi", resolution="640x480")
    return Response(r.content, mimetype="image/jpeg", headers={"Cache-Control": "no-store"})


@app.get("/api/motionlevel")
def motionlevel():
    r = cam.get("motion/motiondata.cgi", stream=True, group=request.args.get("group", "0"))

    def gen():
        try:
            # 1-byte reads: the stream is neither chunked nor length-delimited, so a larger
            # read would block until that many bytes have trickled in.
            for line in r.iter_lines(chunk_size=1):
                m = re.search(rb"level=(\d+);threshold=(\d+)", line)
                if m:
                    yield f"data: {m[1].decode()} {m[2].decode()}\n\n"
        finally:
            r.close()

    return Response(gen(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache"})


# ------------------------------------------------------------------------------ maintenance

@app.get("/api/systemlog")
def systemlog():
    return Response(cam.get("admin/systemlog.cgi").text, mimetype="text/plain")


@app.get("/api/serverreport")
def serverreport():
    return Response(cam.get("admin/serverreport.cgi").text, mimetype="text/plain")


@app.get("/api/backup")
def backup():
    r = cam.get("admin/backup.cgi")
    return Response(r.content, mimetype="application/octet-stream",
                    headers={"Content-Disposition": 'attachment; filename="axis-backup.bin"'})


@app.post("/api/action/<name>")
def action(name):
    paths = {"restart": "admin/restart.cgi", "factorydefault": "admin/factorydefault.cgi"}
    if name not in paths:
        return jsonify(error="Unknown action"), 400
    cam.get(paths[name])
    return jsonify(ok=True)


HTML = r"""<!doctype html>
<meta charset="utf-8">
<title>AXIS __CAMERA__</title>
<style>
 body{font:14px system-ui,sans-serif;margin:0;color:#222;background:#fafafa}
 #status{padding:8px 14px;background:#eef;min-height:1.2em;border-bottom:1px solid #dde}
 #moved{padding:8px 14px;background:#fdd;border-bottom:1px solid #daa;font-weight:600}
 #status.err{background:#fdd}
 #wrap{display:flex;align-items:flex-start}
 nav{width:170px;flex:none;padding:12px 0;border-right:1px solid #ddd;min-height:90vh;background:#fff}
 nav a{display:block;padding:6px 14px;color:#225;text-decoration:none;cursor:pointer}
 nav a:hover{background:#eef}
 nav a.on{background:#225;color:#fff}
 nav hr{border:0;border-top:1px solid #ddd;margin:8px 12px}
 main{padding:14px 20px;flex:1;min-width:0}
 h2{font-size:16px;margin:0 0 10px}
 .row{display:flex;gap:24px;align-items:flex-start;flex-wrap:wrap}
 #stage{position:relative;width:640px;height:480px;background:#000;touch-action:none;user-select:none}
 #stage img,#livevid{display:block;width:640px;height:480px;background:#000}
 .win{position:absolute;box-sizing:border-box;border:2px solid #0c0;background:rgba(0,200,0,.08);cursor:move}
 .win.exclude{border-color:#c00;background:rgba(200,0,0,.1)}
 .win.sel{border-width:3px}
 .win .name{position:absolute;left:0;top:0;font-size:11px;background:rgba(0,0,0,.6);color:#fff;padding:0 3px;pointer-events:none;white-space:nowrap}
 .grip{position:absolute;right:0;bottom:0;width:12px;height:12px;background:#fff;opacity:.7;cursor:nwse-resize}
 fieldset{border:1px solid #ccc;border-radius:4px;min-width:300px;background:#fff}
 label{display:block;margin:5px 0}
 label[hidden]{display:none}
 label span{display:inline-block;width:190px;vertical-align:top}
 #sec-capture label span,#panel label span{width:130px}
 input[type=range]{width:130px;vertical-align:middle}
 output{display:inline-block;width:2em;text-align:right}
 #bar{position:relative;height:14px;background:#ddd;margin:6px 0;width:640px}
 #lvl{height:100%;width:0;background:#0a0}
 #thr{position:absolute;top:0;width:2px;height:100%;background:#000}
 button{margin:6px 4px 0 0}
 button.mini{margin:0 0 0 6px;font-size:11px}
 table{border-collapse:collapse}td{padding:2px 10px 2px 0;border-bottom:1px solid #eee}
 small{color:#666}
 table.pick tr{cursor:pointer}
 table.pick tr:hover td{background:#eef}
 table.pick tr.sel td{background:#225;color:#fff}
 #shot{width:640px;height:480px;background:#000;display:flex;align-items:center;justify-content:center}
 #shot img{max-width:100%;max-height:100%;display:block}
 details{border:1px solid #ddd;border-radius:4px;margin:6px 0;padding:4px 10px;background:#fff}
 summary{cursor:pointer;font-weight:600;padding:3px 0}
 label.risk span{color:#a30}
 label.risk::after{content:" ⚠";color:#a30}
 pre{background:#fff;border:1px solid #ddd;padding:10px;max-height:60vh;overflow:auto;white-space:pre-wrap}
</style>
<div id="moved" hidden></div>
<div id="status">Loading…</div>
<div id="wrap">
<nav id="nav"></nav>
<main>

<section id="sec-live" hidden>
 <h2>Live</h2>
 <img id="livevid" alt="">
 <p><small>The stream comes from the camera's MJPEG output and is closed when you leave this section.</small></p>
</section>

<section id="sec-motion" hidden>
 <h2>Motion windows</h2>
 <div class="row">
  <div>
   <div id="stage"><img id="camimg" alt=""></div>
   <div id="bar"><div id="lvl"></div><div id="thr"></div></div>
   <small>Live activity level for the selected window. Red means above the trigger threshold (object size).</small>
  </div>
  <fieldset id="panel">
   <legend>Selected window: <span id="selname">–</span></legend>
   <label><span>Name</span><input autocomplete="off" id="Name" pattern="[A-Za-z0-9 _-]+" size="18"></label>
   <label><span>Type</span><select autocomplete="off" id="WindowType"><option value="include">Include</option><option value="exclude">Exclude</option></select></label>
   <label><span>Object size</span><input autocomplete="off" type="range" id="ObjectSize" min="0" max="100" oninput="this.nextElementSibling.textContent=this.value"><output></output></label>
   <label><span>History</span><input autocomplete="off" type="range" id="History" min="0" max="100" oninput="this.nextElementSibling.textContent=this.value"><output></output></label>
   <label><span>Sensitivity</span><input autocomplete="off" type="range" id="Sensitivity" min="0" max="100" oninput="this.nextElementSibling.textContent=this.value"><output></output></label>
   <small>Recommended: object size 5–15, history 60–90, sensitivity 75–95. If the level stays above the threshold with an empty room, the camera is triggering on noise.</small><br>
   <button id="save">Save</button><button id="neu">New window</button><button id="del">Delete</button><button id="reload">Reload</button>
  </fieldset>
 </div>
</section>

<section id="sec-capture" hidden>
 <h2>Capture on motion</h2>
 <fieldset>
  <label><span>Upload to</span><select autocomplete="off" id="dest"><option value="self">This server</option><option value="other">Another server</option></select></label>
  <label id="urlrow" hidden><span>URL</span><input autocomplete="off" id="url" size="40"></label>
  <label><span>Format</span><select autocomplete="off" id="fileformat"><option value="jpg">JPEG images</option><option value="mp4">MP4 clips</option></select></label>
  <label><span>Pre-trigger</span><input autocomplete="off" id="pre" type="number" min="0" max="30"> <small>seconds, one image per second</small></label>
  <label><span>Post-trigger</span><input autocomplete="off" id="post" type="number" min="0" max="30"> <small>seconds, one image per second</small></label>
  <label><span>Min interval (s)</span><input autocomplete="off" id="min_interval" type="number" min="0"></label>
  <label><span>Enabled</span><input autocomplete="off" id="enabled" type="checkbox"></label>
  <div id="target"></div>
  <button id="test">Test connection</button><button id="savet">Save</button><button id="trig">Trigger event now</button>
 </fieldset>
</section>

<section id="sec-recordings" hidden>
 <h2>Recordings</h2>
 <div class="row">
  <div>
   <table id="events" class="pick"></table>
   <p><button id="evprev">Previous</button><button id="evnext">Next</button>
      <small id="evpage"></small></p>
  </div>
  <div id="viewer" hidden>
   <div id="shot"><img id="shotimg" alt=""></div>
   <p><button id="imgprev">&#9664;</button><button id="imgplay">Play</button><button id="imgnext">&#9654;</button>
      <small id="imgpos"></small> &nbsp;<a id="imglink" target="_blank">open full size</a></p>
  </div>
 </div>
</section>

<section id="sec-params" hidden>
 <h2 id="ptitle"></h2>
 <div id="params"></div>
 <button id="psave">Save changes</button><button id="preload">Reload</button>
 <span id="pcount"></span>
</section>

<section id="sec-maint" hidden>
 <h2>Maintenance</h2>
 <p>
  <button id="mlog">System log</button>
  <button id="mrep">Server report</button>
  <a href="/api/backup">Download backup</a>
 </p>
 <pre id="mout">The server report contains the camera's passwords in cleartext. Do not share it.</pre>
 <p>
  <button id="mrestart">Restart camera</button>
  <button id="mfact">Factory reset</button>
  <small>Factory reset keeps the network settings. Restoring from a backup is done in the camera's own interface.</small>
 </p>
</section>

</main>
</div>
<script>
const SECTIONS=__SECTIONS__;
const SELF_URL='__UPLOAD_URL__';
// Menu groups, separated by a rule. Fixed entries and the generated parameter sections
// mix freely: SECTIONS entries are [id,label,groups] and the extra element is ignored.
const NAV=[[['live','Live'],['motion','Motion'],['recordings','Recordings']],
           [['capture','Capture'],...SECTIONS],
           [['maint','Maintenance']]];
const IDS=new Set(NAV.flat().map(x=>x[0]));
const W=640,H=480,S=9999;  // camera coords 0..9999, origin top-left, y down
const px=(v,d)=>Math.round(v/S*d), un=(p,d)=>Math.max(0,Math.min(S,Math.round(p/d*S)));
const $=id=>document.getElementById(id);
const statusEl=$('status'), stage=$('stage');
let st=null, P=null, RISK=new Set(), sel=null, es=null, cur=null, snapTried=false;

function status(m,err){statusEl.textContent=m;statusEl.className=err?'err':'';}
async function api(method,url,body){
  status('Talking to the camera… (can take up to 70 s)');
  document.querySelectorAll('button').forEach(b=>b.disabled=true);
  try{
    const r=await fetch(url,{method,headers:{'Content-Type':'application/json'},body:body&&JSON.stringify(body)});
    const j=await r.json();
    if(!r.ok){if(st)render(st);status('Error: '+j.error+' - showing the last confirmed state. Reload fetches the camera\'s.',true);return null;}
    status('Done');return j;
  }catch(e){status('Error: '+e.message,true);return null;}
  finally{document.querySelectorAll('button').forEach(b=>b.disabled=false);}
}

/* ---------------------------------------------------------------- navigation */
function buildNav(){
  const n=$('nav');
  NAV.forEach((group,i)=>{
    if(i)n.appendChild(document.createElement('hr'));
    for(const [id,label] of group){
      const a=document.createElement('a');a.dataset.id=id;a.textContent=label;
      a.onclick=()=>go(id);n.appendChild(a);}
  });
}
function videoOn(el){el.src='/video.mjpg?'+Date.now();}
function videoOff(el){el.removeAttribute('src');}
function go(id){
  if(cur===id)return;
  videoOff($('livevid'));videoOff($('camimg'));      // free the camera connection
  stopPlay();
  if(es){es.close();es=null;}
  cur=id;location.hash=id;
  document.querySelectorAll('#nav a').forEach(a=>a.classList.toggle('on',a.dataset.id===id));
  document.querySelectorAll('main > section').forEach(s=>s.hidden=true);
  if(id==='live'){$('sec-live').hidden=false;videoOn($('livevid'));}
  else if(id==='motion'){$('sec-motion').hidden=false;snapTried=false;videoOn($('camimg'));if(sel)live(sel);}
  else if(id==='recordings'){$('sec-recordings').hidden=false;loadUploads();}
  else if(id==='capture'){$('sec-capture').hidden=false;}
  else if(id==='maint'){$('sec-maint').hidden=false;}
  else{$('sec-params').hidden=false;renderParams(id);}
}
$('camimg').onerror=()=>{if(!snapTried){snapTried=true;$('camimg').src='/snapshot.jpg?'+Date.now();}};

/* ---------------------------------------------------------------- motion windows */
function render(s){
  st=s;
  if(s.params){P=s.params;RISK=new Set(s.risky||[]);}
  stage.querySelectorAll('.win').forEach(e=>e.remove());
  if(!(sel in s.motion))sel=Object.keys(s.motion)[0]||null;
  for(const [id,w] of Object.entries(s.motion)){
    const d=document.createElement('div');
    d.className='win '+w.WindowType+(id===sel?' sel':'');d.dataset.id=id;
    d.style.left=px(+w.Left,W)+'px';d.style.top=px(+w.Top,H)+'px';
    d.style.width=px(w.Right-w.Left,W)+'px';d.style.height=px(w.Bottom-w.Top,H)+'px';
    d.innerHTML='<span class="name"></span><div class="grip"></div>';
    d.firstChild.textContent=id+' '+w.Name;
    stage.appendChild(d);
  }
  fillPanel();fillTarget();
}
function fillPanel(){
  const w=sel&&st.motion[sel];
  $('selname').textContent=sel||'–';
  if(!w)return;
  $('Name').value=w.Name;$('WindowType').value=w.WindowType;
  for(const k of ['ObjectSize','History','Sensitivity']){$(k).value=w[k];$(k).nextElementSibling.textContent=w[k];}
}
function select(id){
  sel=id;
  stage.querySelectorAll('.win').forEach(e=>e.classList.toggle('sel',e.dataset.id===id));
  fillPanel();live(id);
}
function live(id){
  if(es)es.close();
  es=new EventSource('/api/motionlevel?group='+id.slice(1));
  es.onmessage=e=>{const [l,t]=e.data.split(' ').map(Number);
    $('lvl').style.width=Math.min(l,100)+'%';$('thr').style.left=Math.min(t,100)+'%';
    $('lvl').style.background=l>=t?'#c00':'#0a0';};
  // no auto-reconnect: every retry would be a new camera connection
  es.onerror=()=>{es.close();status('Live level interrupted - click the window to reconnect.',true);};
}
stage.onpointerdown=e=>{
  const el=e.target.closest('.win');if(!el)return;
  if(el.dataset.id!==sel)select(el.dataset.id);else if(!es||es.readyState===2)live(sel);
  const grip=e.target.classList.contains('grip');
  const x0=e.clientX,y0=e.clientY,L=el.offsetLeft,T=el.offsetTop,Wd=el.offsetWidth,Ht=el.offsetHeight;
  const cl=(v,a,b)=>Math.max(a,Math.min(b,v));
  stage.setPointerCapture(e.pointerId);
  stage.onpointermove=m=>{
    const dx=m.clientX-x0,dy=m.clientY-y0;
    if(grip){el.style.width=cl(Wd+dx,16,W-L)+'px';el.style.height=cl(Ht+dy,16,H-T)+'px';}
    else{el.style.left=cl(L+dx,0,W-Wd)+'px';el.style.top=cl(T+dy,0,H-Ht)+'px';}
  };
  stage.onpointerup=()=>{stage.onpointermove=stage.onpointerup=null;};
  e.preventDefault();
};
function rectOf(id){
  const el=stage.querySelector('.win[data-id="'+id+'"]');
  return {Left:un(el.offsetLeft,W),Top:un(el.offsetTop,H),Right:un(el.offsetLeft+el.offsetWidth,W),Bottom:un(el.offsetTop+el.offsetHeight,H)};
}
const vals=()=>({Name:$('Name').value,WindowType:$('WindowType').value,ObjectSize:+$('ObjectSize').value,History:+$('History').value,Sensitivity:+$('Sensitivity').value});
$('save').onclick=async()=>{
  if(!sel)return;
  if(!$('Name').checkValidity()||!$('Name').value)return status('Name: only A-Z, 0-9, space, _ and -.',true);
  const s=await api('PUT','/api/motion/'+sel,{...rectOf(sel),...vals()});if(s)render(s);
};
$('neu').onclick=async()=>{
  const s=await api('POST','/api/motion',{Name:'Window',WindowType:'include',Sensitivity:80,History:90,ObjectSize:35,Left:2500,Top:2500,Right:7500,Bottom:7500});
  if(s){render(s);select(s.added);}
};
$('del').onclick=async()=>{
  if(!sel||!confirm('Delete '+sel+'?'))return;
  const s=await api('DELETE','/api/motion/'+sel);if(s){sel=null;render(s);if(sel)select(sel);}
};
$('reload').onclick=load;

/* ---------------------------------------------------------------- upload target */
function destChanged(){$('urlrow').hidden=$('dest').value==='self';}
$('dest').onchange=destChanged;
const uploadUrl=()=>$('dest').value==='self'?SELF_URL:$('url').value.trim();
function fillTarget(){
  const e=st.event,srv=Object.keys(st.servers)[0];
  const act=Object.entries(st.actions).find(([a,v])=>v.Type==='U'&&v.Protocol==='HTTP');
  // The camera decides the mode: our own address means "This server", anything else is
  // someone else's. With no server configured yet, offer ours.
  const addr=srv?st.servers[srv].Address:SELF_URL;
  $('dest').value=addr===SELF_URL?'self':'other';
  $('url').value=addr;
  destChanged();
  $('fileformat').value=e.FileFormat==='mp4'?'mp4':'jpg';
  $('pre').value=e.IncludePreTrigger==='yes'?e.PreTriggerSize:0;
  $('post').value=e.IncludePostTrigger==='yes'?e.PostTriggerSize:0;
  $('min_interval').value=(e.MinimumTriggerInterval||'0').split(':').reduce((a,b)=>a*60+ +b,0);
  $('enabled').checked=e.Enabled==='yes';
  $('target').textContent=act
    ?'Camera: upload action '+act[0]+' -> server '+act[1].Server+(srv?' ('+st.servers[srv].Address+')':'')+', format '+e.FileFormat+', event '+(e.Enabled==='yes'?'enabled':'disabled')+', trigger '+e.SWInput
    :'The camera has no HTTP upload action yet. Save to create the server and action.';
}
const target=()=>({url:uploadUrl(),fileformat:$('fileformat').value,pre:+$('pre').value,post:+$('post').value,min_interval:+$('min_interval').value,enabled:$('enabled').checked});
$('savet').onclick=async()=>{
  // Changing the format is easy to do by accident and quietly changes what arrives.
  const now=st.event.FileFormat==='mp4'?'mp4':'jpg', want=$('fileformat').value;
  if(now!==want&&!confirm('Change the upload format from '+now+' to '+want+'?\n\n'
      +'jpg uploads a burst of still images per event, mp4 uploads one video clip.'))return;
  const s=await api('PUT','/api/upload-target',target());if(s)render(s);};
$('test').onclick=async()=>{const j=await api('POST','/api/upload-target/test',{url:uploadUrl()});if(j)status((j.ok?'Test OK: ':'Test failed: ')+j.text,!j.ok);};
$('trig').onclick=async()=>{const j=await api('POST','/api/trigger');if(j)status('Event triggered. Images appear in the list within a few seconds.');};
const PAGE=15;
let evOffset=0, evTotal=0, evShown=0, EV=[], evSel=-1, imgIdx=0, play=null, evSig='';
async function loadUploads(){
  const j=await (await fetch('/api/events?offset='+evOffset+'&limit='+PAGE)).json();
  // Rebuilding an unchanged table swallows a click that lands during the refresh.
  const sig=JSON.stringify([j.total,j.offset,j.items.map(e=>e.start+'/'+e.files.length)]);
  if(sig===evSig&&$('events').rows.length)return;
  evSig=sig;
  evTotal=j.total; evShown=j.items.length; EV=j.items;
  const t=$('events');t.innerHTML='';
  if(!EV.length){t.innerHTML='<tr><td>No events in the upload directory yet.</td></tr>';}
  EV.forEach((e,i)=>{const tr=t.insertRow();
    tr.onclick=()=>selectEvent(i);
    if(i===evSel)tr.className='sel';
    tr.insertCell().textContent=e.start;
    tr.insertCell().textContent=e.files.length+(e.files.length===1?' image':' images');
    tr.insertCell().textContent=e.seconds+' s';
    tr.insertCell().textContent=(e.bytes/1024).toFixed(0)+' kB';});
  $('evpage').textContent=j.total?(j.offset+1)+'-'+(j.offset+evShown)+' of '+j.total:'';
  $('evprev').disabled=evOffset===0;
  $('evnext').disabled=evOffset+evShown>=evTotal;
  if(evSel>=EV.length){evSel=-1;$('viewer').hidden=true;stopPlay();}
}
$('evprev').onclick=()=>{if(evOffset===0)return;evOffset=Math.max(0,evOffset-PAGE);evSel=-1;$('viewer').hidden=true;stopPlay();loadUploads();};
$('evnext').onclick=()=>{if(evOffset+evShown>=evTotal)return;evOffset+=PAGE;evSel=-1;$('viewer').hidden=true;stopPlay();loadUploads();};

function selectEvent(i){
  stopPlay();
  evSel=i;imgIdx=0;
  document.querySelectorAll('#events tr').forEach((tr,n)=>tr.className=n===i?'sel':'');
  $('viewer').hidden=false;
  showImage();
  if(EV[i].files.length>1)startPlay();   // an event is a short clip; play it
}
function showImage(){
  const e=EV[evSel];if(!e)return;
  const name=e.files[imgIdx];
  const url='/uploads/'+encodeURIComponent(name);
  $('shotimg').src=url;
  $('imglink').href=url;
  $('imgpos').textContent=(imgIdx+1)+' / '+e.files.length+'  '+name;
  $('imgprev').disabled=imgIdx===0;
  $('imgnext').disabled=imgIdx>=e.files.length-1;
}
function step(d){
  const e=EV[evSel];if(!e)return;
  imgIdx=(imgIdx+d+e.files.length)%e.files.length;
  showImage();
}
$('imgprev').onclick=()=>{stopPlay();step(-1);};
$('imgnext').onclick=()=>{stopPlay();step(1);};
function stopPlay(){if(play){clearInterval(play);play=null;$('imgplay').textContent='Play';}}
function startPlay(){   // loops; prev/next or leaving the section stops it
  if(play||evSel<0)return;
  $('imgplay').textContent='Stop';
  play=setInterval(()=>step(1),700);
}
$('imgplay').onclick=()=>{play?stopPlay():startPlay();};

/* ---------------------------------------------------------------- generic parameters */
const READONLY=/^root\.(Properties|Brand)\./;
let DEFS=null;
async function ensureDefs(){
  if(DEFS)return true;
  const j=await api('GET','/api/defs');   // fixed per firmware, fetched once
  if(!j)return false;
  DEFS=j;return true;
}
function field(k){
  const v=P[k], d=(DEFS&&DEFS[k])||{}, leaf=k.slice(k.lastIndexOf('.')+1);
  const pw=d.kind==='password'||/Password$/.test(k);
  const lab=document.createElement('label');
  const sp=document.createElement('span');sp.textContent=d.nice||leaf;sp.title=k;
  let inp;
  if(d.kind==='enum'&&d.values){
    inp=document.createElement('select');
    for(const [val,nice] of d.values){
      const o=document.createElement('option');o.value=val;o.textContent=nice;inp.appendChild(o);}
    if(!d.values.some(x=>x[0]===v)){   // keep an out-of-range current value visible
      const o=document.createElement('option');o.value=v;o.textContent=v+' (current)';inp.appendChild(o);}
    inp.value=v;
  }else if(d.kind==='bool'){
    inp=document.createElement('input');inp.type='checkbox';inp.checked=v===d.true;
    inp.dataset.true=d.true;inp.dataset.false=d.false;   // not always yes/no
  }else{
    inp=document.createElement('input');
    if(pw){inp.type='password';inp.value=v;inp.size=24;}
    else if(d.kind==='int'||(!d.kind&&/^\d+$/.test(v))){
      inp.type='number';inp.value=v;
      if(d.min!==undefined)inp.min=d.min;
      if(d.max!==undefined)inp.max=d.max;
    }
    else if(v==='yes'||v==='no'){inp.type='checkbox';inp.checked=v==='yes';}
    else{inp.type='text';inp.value=v;inp.size=30;if(d.maxlen)inp.maxLength=d.maxlen;}
  }
  inp.dataset.key=k;
  if(READONLY.test(k))inp.disabled=true;
  lab.append(sp,inp);
  if(d.kind==='int'&&d.min!==undefined&&d.max!==undefined){
    const s=document.createElement('small');s.textContent=' '+d.min+'–'+d.max;lab.appendChild(s);}
  if(pw){const b=document.createElement('button');b.type='button';b.className='mini';b.textContent='show';
    b.onclick=()=>{inp.type=inp.type==='password'?'text':'password';};lab.appendChild(b);}
  if(RISK.has(k))lab.classList.add('risk');
  return lab;
}
async function renderParams(id){
  const sec=SECTIONS.find(s=>s[0]===id);if(!sec||!P)return;
  if(!await ensureDefs())return;
  $('ptitle').textContent=sec[1];
  const keys=Object.keys(P).filter(k=>sec[2].includes(k.split('.')[1])).sort();
  const by={};
  for(const k of keys){const path=k.slice(5,k.lastIndexOf('.'));(by[path]=by[path]||[]).push(k);}
  const paths=Object.keys(by).sort();
  const box=$('params');box.innerHTML='';
  for(const path of paths){
    const d=document.createElement('details');d.open=paths.length<=4;
    const s=document.createElement('summary');
    s.textContent=path.split('.').join(' · ')+' ('+by[path].length+')';
    d.appendChild(s);
    for(const k of by[path])d.appendChild(field(k));
    box.appendChild(d);
  }
  $('pcount').textContent=keys.length+' parameters';
}
function changedParams(){
  const out={};
  document.querySelectorAll('#params [data-key]').forEach(i=>{
    if(i.disabled)return;
    const k=i.dataset.key;
    const v=i.type==='checkbox'?(i.checked?(i.dataset.true||'yes'):(i.dataset.false||'no')):i.value;
    if(v!==P[k])out[k]=v;
  });
  return out;
}
$('psave').onclick=async()=>{
  const ch=changedParams(), keys=Object.keys(ch);
  if(!keys.length)return status('Nothing changed.');
  const risky=keys.filter(k=>RISK.has(k));
  if(risky.length&&!confirm('These settings can make the camera unreachable:\n\n'+risky.join('\n')+'\n\nSave anyway?'))return;
  const s=await api('PUT','/api/params',ch);
  if(s){render(s);renderParams(cur);status(keys.length+' parameters saved.');}
};
$('preload').onclick=async()=>{const s=await api('GET','/api/state');if(s){render(s);renderParams(cur);}};

/* ---------------------------------------------------------------- maintenance */
async function showText(url,label){
  status('Fetching '+label+'…');
  document.querySelectorAll('button').forEach(b=>b.disabled=true);
  try{$('mout').textContent=await (await fetch(url)).text();status('Done');}
  catch(e){status('Error: '+e.message,true);}
  finally{document.querySelectorAll('button').forEach(b=>b.disabled=false);}
}
$('mlog').onclick=()=>showText('/api/systemlog','system log');
$('mrep').onclick=()=>showText('/api/serverreport','server report');
$('mrestart').onclick=async()=>{
  if(!confirm('Restart the camera? It will be unavailable for about a minute.'))return;
  if(await api('POST','/api/action/restart'))status('Restart requested. Wait about a minute, then press Reload.');
};
$('mfact').onclick=async()=>{
  if(!confirm('Factory reset the camera? All configuration except network settings is erased, including motion windows and upload settings.'))return;
  if(await api('POST','/api/action/factorydefault'))status('Factory reset requested.');
};

/* ---------------------------------------------------------------- startup */
async function checkCameraAddress(){
  // Separate from load() on purpose: this must still work when the camera is unreachable,
  // which is exactly when a moved camera needs saying out loud.
  try{
    const j=await (await fetch('/api/camera-address')).json();
    if(!j.seen||j.seen===j.configured)return;
    $('moved').textContent='Uploads are arriving from '+j.seen+', but this server is '
      +'configured to talk to '+j.configured+'. Live video and every setting will fail '
      +'until AXIS_HOST is corrected. Check that '+j.seen+' really is the camera first.';
    $('moved').hidden=false;
  }catch(e){}   // a missing warning must never be what breaks the page
}
async function load(){
  const s=await api('GET','/api/state');
  if(s){render(s);if(cur&&SECTIONS.some(x=>x[0]===cur))renderParams(cur);
        if(cur==='motion'&&sel&&(!es||es.readyState===2))live(sel);}
}
buildNav();
checkCameraAddress();
load().then(()=>{const h=location.hash.slice(1);go(IDS.has(h)?h:'live');});
// only refresh the newest page, and never while paging or playing back
setInterval(()=>{if(cur==='recordings'&&evOffset===0&&!play&&evSel<0)loadUploads();},5000);
</script>
"""

upload_server = UploadServer(("0.0.0.0", UPLOAD_PORT), UploadHandler)
threading.Thread(target=upload_server.serve_forever, daemon=True).start()
threading.Thread(target=prune_periodically, daemon=True).start()
if HEALTH_INTERVAL > 0:
    threading.Thread(target=monitor_camera, daemon=True).start()
print(f"upload receiver on :{UPLOAD_PORT}, web interface on :{PORT}")
app.run(host="0.0.0.0", port=PORT, threaded=True)
