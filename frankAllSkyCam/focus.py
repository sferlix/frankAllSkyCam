'''
CLI tool: live view for focusing the lens by hand. Installed as the console script
frankallskycam-focus; where ~/.local/bin is not on PATH run python3 -m frankAllSkyCam.focus.

It serves a web page with a live stream of the camera, a 1:1 zoom of a chosen spot and a
focus number that is updated on every frame:
 - night: the median width (FWHM, pixels) of the stars around the zoom spot; smaller is sharper;
 - day: the edge sharpness of the zoom; higher is sharper.

Night frames are long exposures (--exposure, default NIGHT_EXPOSURE_SECS) streamed by
libcamera-vid; if it delivers no frame in time the tool falls back to a loop of
libcamera-still captures (--stills forces it). Day frames are an auto-exposed video stream.

While it runs the camera lock is held, and the regular capture job and the watchdog are
paused (crontab.pauseCaptureJobs()). They are restored when the session ends: Stop on the
page, Ctrl-C, closing the SSH session, or after --minutes. A detached fail-safe restores
them FAILSAFE_GRACE_SECS later even if this process is killed; --resume does it by hand.

The page listens on 127.0.0.1 only by default: reach it through an SSH tunnel.

Usage: frankallskycam-focus [--mode auto|day|night] [--minutes N] [--port P]
                            [--exposure SECS] [--gain G] [--stills] [--listen ADDRESS]
       frankallskycam-focus --resume
'''

import argparse
import datetime
import json
import math
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from configparser import ConfigParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import cv2
import numpy as np

from frankAllSkyCam import fileManager

DEFAULT_MINUTES = 20
MAX_MINUTES = 120
DEFAULT_PORT = 8080
NIGHT_SUN_ALT = -12.0            # auto mode: night below this sun altitude (a long exposure clips in brighter twilight)
NIGHT_EXPOSURE_SECS = 4.0
NIGHT_GAIN = 16.0
WIDTH, HEIGHT = 2028, 1520       # full-field binned sensor mode: 1:1 pixels of the whole sky
DAY_FRAMERATE = 10
JPEG_QUALITY = 90                # the camera's MJPEG; lower quality smears faint stars
PREVIEW_WIDTH = 1014
PREVIEW_MAX_FPS = 4.0
PREVIEW_QUALITY = 75
ZOOM_SIZE = 256                  # px of the full frame shown 1:1 in the zoom ...
ZOOM_DISPLAY = 512               # ... enlarged to this
HISTORY_LENGTH = 120
CAMERA_LOCK_WAIT_SECS = 180
FAILSAFE_GRACE_SECS = 120
BACKUP_FILE = "focus_crontab_backup.json"

STAR_MIN_SNR = 8.0               # stars fainter than this (peak / sky noise) are too noisy to size
STAR_PATCH_RADIUS = 6
STAR_MIN_CORE_PIXELS = 3         # pixels of the 3x3 core at a quarter of the peak or more
STAR_UPSAMPLE = 4                # the half-maximum area is counted on a 4x enlarged patch
STAR_SATURATED = 250             # a clipped star's width is meaningless
MEASURE_SIZE = 640               # stars are measured in this square around the zoom spot


def star_fwhm(gray):
    '''
    (median full width at half maximum in pixels, number of stars measured) of the stars in
    gray (2-D uint8); (None, 0) when there are none. The width comes from the area above
    half the peak, so the sky noise around a star does not inflate it.
    '''
    r = STAR_PATCH_RADIUS
    residual = gray.astype(np.float32) - cv2.medianBlur(gray, 31).astype(np.float32)
    noise = max(1.4826 * float(np.median(np.abs(residual - np.median(residual)))), 1.0)
    smooth = cv2.GaussianBlur(residual, (0, 0), 1.0)
    peaks = (smooth == cv2.dilate(smooth, np.ones((5, 5), np.uint8))) & (smooth > 0.5 * STAR_MIN_SNR * noise)
    h, w = gray.shape
    widths = []
    for y, x in zip(*np.nonzero(peaks)):
        if not (r <= x < w - r and r <= y < h - r) or gray[y, x] >= STAR_SATURATED:
            continue
        patch = residual[y - r:y + r + 1, x - r:x + r + 1]
        patch = patch - np.median(np.concatenate([patch[0], patch[-1], patch[:, 0], patch[:, -1]]))
        if patch.max() < STAR_MIN_SNR * noise:
            continue
        core = patch[r - 1:r + 2, r - 1:r + 2]
        if int((core >= 0.25 * core.max()).sum()) < STAR_MIN_CORE_PIXELS:
            continue  # a hot pixel: a star spreads over its neighbours
        up = cv2.resize(patch, None, fx=STAR_UPSAMPLE, fy=STAR_UPSAMPLE, interpolation=cv2.INTER_CUBIC)
        _, labels = cv2.connectedComponents((up >= 0.5 * up.max()).astype(np.uint8))
        cy, cx = np.unravel_index(int(np.argmax(up)), up.shape)
        area = float((labels == labels[cy, cx]).sum()) / STAR_UPSAMPLE ** 2
        widths.append(2.0 * math.sqrt(area / math.pi))
    if not widths:
        return None, 0
    return float(np.median(widths)), len(widths)


def sharpness(gray):
    # edge sharpness: variance of the Laplacian relative to the brightness, so the auto
    # exposure does not move it
    g = gray.astype(np.float32)
    lap = cv2.Laplacian(g, cv2.CV_32F)
    return float(lap.var()) / max(float(g.mean()), 1.0) ** 2 * 1000.0


def split_jpegs(buffer):
    # (complete JPEG frames, remaining bytes) from an MJPEG byte stream
    frames = []
    while True:
        start = buffer.find(b"\xff\xd8")
        if start < 0:
            return frames, b""
        end = buffer.find(b"\xff\xd9", start + 2)
        if end < 0:
            return frames, buffer[start:]
        frames.append(buffer[start:end + 2])
        buffer = buffer[end + 2:]


def preview_image(frame, night):
    # the frame shrunk for the stream; a night frame is stretched so stars show
    scale = PREVIEW_WIDTH / float(frame.shape[1])
    small = cv2.resize(frame, (PREVIEW_WIDTH, int(round(frame.shape[0] * scale))), interpolation=cv2.INTER_AREA)
    if night:
        lo, hi = np.percentile(small, (5, 99.7))
        small = np.clip((small.astype(np.float32) - lo) * (255.0 / max(hi - lo, 1.0)), 0, 255).astype(np.uint8)
    return small


def zoom_box(shape, centre, size=ZOOM_SIZE):
    # (x0, y0, x1, y1) of the size-pixel square around centre (fractions of width, height)
    h, w = shape[:2]
    size = min(size, w, h)
    x0 = int(round(centre[0] * w - size / 2))
    y0 = int(round(centre[1] * h - size / 2))
    x0 = min(max(x0, 0), w - size)
    y0 = min(max(y0, 0), h - size)
    return x0, y0, x0 + size, y0 + size


def choose_mode(mode, sun_alt):
    if mode in ("day", "night"):
        return mode
    return "night" if sun_alt is not None and sun_alt < NIGHT_SUN_ALT else "day"


def instructions(mode, port, minutes, listen, exposure, gain):
    # the text printed when the session starts
    host = socket.gethostname()
    lines = [
        "FOCUS MODE - " + mode.upper(),
        "",
        "1. On your PC open an SSH tunnel to this Pi (same user and SSH port you use now):",
        "     ssh -L %d:localhost:%d -p <ssh port> pi@<address of %s>" % (port, port, host),
        "   Next time, one connection does both (tunnel and start):",
        "     ssh -t -L %d:localhost:%d -p <ssh port> pi@<address> python3 -m frankAllSkyCam.focus" % (port, port),
        "2. Open http://localhost:%d in a browser." % port,
    ]
    if listen not in ("127.0.0.1", "localhost"):
        lines.append("   (listening on %s: http://<address of %s>:%d also works)" % (listen, host, port))
    lines.append("3. Click the live image on the spot to judge; the right panel shows it 1:1.")
    if mode == "night":
        lines += [
            "4. Pick a spot with several stars, away from the Moon and the horizon glow.",
            "5. Turn the focus ring a little, then wait for the next frame (one every %.0f s, gain %g)." % (exposure, gain),
            "6. The focus number is the star size (FWHM, pixels): turn toward the SMALLEST value.",
            "   Go past the best point, then come back to it; 'Best' shows the lowest seen so far.",
        ]
    else:
        lines += [
            "4. Pick a distant, contrasty edge: a roof line, an antenna, a far tree line.",
            "5. Turn the focus ring slowly; the view updates several times per second.",
            "6. The focus number is the edge sharpness: turn toward the HIGHEST value.",
            "   Daylight focus is close; check it on stars the first clear night.",
        ]
    lines += [
        "7. Lock the focus ring (and the back-focus ring) without moving it.",
        "",
        "Regular captures and the watchdog are paused now. Stop with the Stop button, Ctrl-C",
        "or by closing this SSH session; after %d minutes the session ends by itself." % minutes,
        "If this process is killed, captures resume automatically a few minutes later, or run:",
        "     python3 -m frankAllSkyCam.focus --resume",
    ]
    width = max(len(l) for l in lines) + 4
    out = ["+" + "-" * width + "+"]
    out += ["|  " + l.ljust(width - 2) + "|" for l in lines]
    out.append("+" + "-" * width + "+")
    return "\n".join(out)


class FocusState:
    # latest preview, zoom and focus numbers, shared by the camera thread and the web server
    def __init__(self, mode):
        self.mode = mode
        self.lock = threading.Condition()
        self.centre = (0.5, 0.5)
        self.frame_id = 0
        self.preview = None
        self.zoom = None
        self.value = None
        self.stars = 0
        self.best = None
        self.history = []
        self.source = ""
        self.message = ""
        self.ends_at = 0.0
        self.stop = threading.Event()
        self._last_preview = 0.0

    def better(self, a, b):
        return a < b if self.mode == "night" else a > b

    def add_frame(self, frame):
        with self.lock:
            centre = self.centre
        x0, y0, x1, y1 = zoom_box(frame.shape, centre)
        crop = frame[y0:y1, x0:x1]
        if self.mode == "night":
            # one zoom holds too few stars for a stable number: they are sized in a larger square
            mx0, my0, mx1, my1 = zoom_box(frame.shape, centre, MEASURE_SIZE)
            value, stars = star_fwhm(cv2.cvtColor(frame[my0:my1, mx0:mx1], cv2.COLOR_BGR2GRAY))
            shown = preview_image(crop, True)
        else:
            value, stars = sharpness(cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)), 0
            shown = crop
        zoom = cv2.resize(shown, (ZOOM_DISPLAY, ZOOM_DISPLAY), interpolation=cv2.INTER_NEAREST)
        now = time.time()
        preview = None
        if now - self._last_preview >= 1.0 / PREVIEW_MAX_FPS:
            self._last_preview = now
            preview = preview_image(frame, self.mode == "night")
            s = preview.shape[1] / float(frame.shape[1])
            if self.mode == "night":
                cv2.rectangle(preview, (int(mx0 * s), int(my0 * s)), (int(mx1 * s), int(my1 * s)), (90, 90, 90), 1)
            cv2.rectangle(preview, (int(x0 * s), int(y0 * s)), (int(x1 * s), int(y1 * s)), (0, 200, 255), 1)
            preview = cv2.imencode(".jpg", preview, [cv2.IMWRITE_JPEG_QUALITY, PREVIEW_QUALITY])[1].tobytes()
        zoom = cv2.imencode(".jpg", zoom, [cv2.IMWRITE_JPEG_QUALITY, 90])[1].tobytes()
        with self.lock:
            self.frame_id += 1
            if preview is not None:
                self.preview = preview
            self.zoom = zoom
            self.value, self.stars = value, stars
            if value is not None:
                if self.best is None or self.better(value, self.best):
                    self.best = value
                self.history = (self.history + [round(value, 3)])[-HISTORY_LENGTH:]
            self.lock.notify_all()

    def set_centre(self, x, y):
        with self.lock:
            self.centre = (min(max(x, 0.0), 1.0), min(max(y, 0.0), 1.0))
            self.best = None
            self.history = []

    def status(self):
        with self.lock:
            return dict(mode=self.mode, frame=self.frame_id, value=self.value, stars=self.stars,
                        best=self.best, history=self.history, source=self.source, message=self.message,
                        remaining=max(0, int(self.ends_at - time.time())), centre=self.centre)


class CameraSource:
    '''
    Runs the camera in a thread and hands each decoded frame to state.add_frame: an MJPEG
    video stream, or with stills=True a loop of single captures.
    '''

    def __init__(self, state, night, exposure, gain, awbgains, stills):
        self.state, self.night, self.exposure, self.gain, self.awbgains = state, night, exposure, gain, awbgains
        self.stills = stills
        self.proc = None
        self.thread = None
        self.got_frame = threading.Event()

    def video_command(self):
        binary = "rpicam-vid" if shutil.which("rpicam-vid") else "libcamera-vid"
        cmd = [binary, "-n", "-t", "0", "--codec", "mjpeg", "--quality", str(JPEG_QUALITY),
               "--width", str(WIDTH), "--height", str(HEIGHT), "-o", "-"]
        if self.night:
            cmd += ["--shutter", str(int(self.exposure * 1e6)), "--gain", str(self.gain),
                    "--framerate", "%.4f" % (1.0 / self.exposure)]
            if self.awbgains:
                cmd += ["--awbgains", self.awbgains]
        else:
            cmd += ["--framerate", str(DAY_FRAMERATE)]
        return cmd

    def still_command(self, path):
        cmd = [fileManager.getCameraBinary(), "-n", "--immediate", "-o", path, "-q", str(JPEG_QUALITY),
               "--width", str(WIDTH), "--height", str(HEIGHT)]
        if self.night:
            cmd += ["--shutter", str(int(self.exposure * 1e6)), "--gain", str(self.gain)]
            if self.awbgains:
                cmd += ["--awbgains", self.awbgains]
        return cmd

    def start(self):
        target = self._run_stills if self.stills else self._run_video
        self.state.source = "stills" if self.stills else "video"
        self.thread = threading.Thread(target=target, daemon=True)
        self.thread.start()

    def first_frame_timeout(self):
        return (self.exposure * 4 + 10) if self.night else 15

    def switch_to_stills(self):
        self.stop()
        self.stills = True
        self.state.message = "the video stream gave no frame - using single captures"
        print("No frame from the video stream: switching to single captures.")
        self.start()

    def _handle(self, data):
        frame = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        if frame is not None:
            self.got_frame.set()
            self.state.add_frame(frame)

    def _run_video(self):
        # the pipe is read continuously; a separate thread analyses the newest complete frame,
        # so frames that arrive during an analysis are skipped instead of stalling the camera
        proc = self.proc = subprocess.Popen(self.video_command(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        latest = {"data": None}
        ready = threading.Condition()
        done = threading.Event()

        def analyse():
            while not done.is_set():
                with ready:
                    ready.wait_for(lambda: latest["data"] is not None or done.is_set(), timeout=1.0)
                    data, latest["data"] = latest["data"], None
                if data is not None:
                    self._handle(data)
        worker = threading.Thread(target=analyse, daemon=True)
        worker.start()
        buffer = b""
        try:
            while not self.state.stop.is_set():
                chunk = proc.stdout.read1(1 << 16)
                if not chunk:
                    break
                frames, buffer = split_jpegs(buffer + chunk)
                if frames:
                    with ready:
                        latest["data"] = frames[-1]
                        ready.notify()
        finally:
            done.set()

    def _run_stills(self):
        path = os.path.join("/tmp", "frankallskycam_focus.jpg")
        while not self.state.stop.is_set():
            timeout = int(self.exposure * 3 + 20) if self.night else 30
            self.proc = subprocess.Popen(self.still_command(path), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                self.proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.stop()
                continue
            if self.state.stop.is_set():
                break
            try:
                with open(path, "rb") as f:
                    self._handle(f.read())
                os.remove(path)
            except OSError:
                time.sleep(1)

    def stop(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None


PAGE = '''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Focus</title><style>
body{margin:0;background:#0b0e14;color:#d8dee9;font:14px system-ui,sans-serif}
header{padding:10px 16px;border-bottom:1px solid #222;display:flex;gap:16px;align-items:center;flex-wrap:wrap}
h1{font-size:16px;margin:0}main{display:flex;flex-wrap:wrap;gap:16px;padding:16px}
#live{max-width:100%;cursor:crosshair;border:1px solid #333}#zoom{width:512px;max-width:100%;image-rendering:pixelated;border:1px solid #333}
.big{font-size:44px;font-weight:600}.panel{min-width:280px;max-width:560px}
button{background:#1f2633;color:#d8dee9;border:1px solid #445;padding:6px 12px;border-radius:4px;cursor:pointer}
ol{padding-left:20px;line-height:1.5}.hint{color:#8fa1b3}#trend{width:100%;height:80px;background:#11151c}
</style></head><body>
<header><h1>Focus mode: <span id="mode"></span></h1><span id="remaining"></span><span id="source" class="hint"></span>
<button onclick="post('/reset')">Reset best</button><button onclick="if(confirm('End the focus session?'))post('/stop')">Stop session</button></header>
<main><div><img id="live" src="/stream.mjpg" alt="live"><div class="hint">Click the image to choose the spot shown on the right.</div></div>
<div class="panel"><img id="zoom" alt="zoom"><div><span class="hint" id="label"></span><div class="big" id="value">-</div>
<div>Best: <b id="best">-</b> <span id="stars" class="hint"></span></div><canvas id="trend" width="560" height="80"></canvas>
<div id="msg" class="hint"></div></div><ol id="steps"></ol></div></main>
<script>
const NIGHT=["Click a spot with several stars, away from the Moon and the horizon glow.",
"Turn the focus ring a little, then wait for the next frame.","The number is the star size (FWHM, pixels), measured in the grey square: turn toward the SMALLEST value.",
"Go past the best point, then come back to it.","Lock the focus ring without moving it, then press Stop session."];
const DAY=["Click a distant, contrasty edge: a roof line, an antenna, a far tree line.","Turn the focus ring slowly.",
"The number is the edge sharpness: turn toward the HIGHEST value.","Go past the best point, then come back to it.",
"Lock the focus ring, then press Stop session. Check the focus on stars the first clear night."];
let last=-1;
function post(u){fetch(u,{method:'POST'})}
document.getElementById('live').onclick=e=>{const r=e.target.getBoundingClientRect();
 post('/zoom?x='+((e.clientX-r.left)/r.width).toFixed(4)+'&y='+((e.clientY-r.top)/r.height).toFixed(4))};
function trend(h,night){const c=document.getElementById('trend'),x=c.getContext('2d');x.clearRect(0,0,c.width,c.height);
 if(h.length<2)return;const lo=Math.min(...h),hi=Math.max(...h),s=(hi-lo)||1;x.strokeStyle='#5fb3ff';x.beginPath();
 h.forEach((v,i)=>{const px=i*c.width/(h.length-1),py=c.height-4-(v-lo)/s*(c.height-8);i?x.lineTo(px,py):x.moveTo(px,py)});x.stroke()}
async function tick(){try{const s=await (await fetch('/status.json')).json();const night=s.mode=='night';
 document.getElementById('mode').textContent=s.mode;document.getElementById('source').textContent=s.source;
 document.getElementById('remaining').textContent='ends in '+Math.floor(s.remaining/60)+':'+String(s.remaining%60).padStart(2,'0');
 document.getElementById('label').textContent=night?'Star size (FWHM, px) - smaller is sharper':'Sharpness - higher is sharper';
 document.getElementById('value').textContent=s.value==null?(night?'no stars here':'-'):s.value.toFixed(night?2:1);
 document.getElementById('best').textContent=s.best==null?'-':s.best.toFixed(night?2:1);
 document.getElementById('stars').textContent=night?('('+s.stars+' stars)'):'';document.getElementById('msg').textContent=s.message;
 const st=document.getElementById('steps');if(!st.children.length)(night?NIGHT:DAY).forEach(t=>{const li=document.createElement('li');li.textContent=t;st.appendChild(li)});
 if(s.frame!=last){last=s.frame;document.getElementById('zoom').src='/zoom.jpg?'+s.frame;trend(s.history,night)}
 if(s.remaining<=0)document.getElementById('msg').textContent='Session ended - captures resumed.';}
 catch(e){document.getElementById('msg').textContent='Session ended - captures resumed.'}}
setInterval(tick,700);tick();
</script></body></html>'''


def make_handler(state):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, body, ctype, code=200):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/":
                self._send(PAGE.encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/status.json":
                self._send(json.dumps(state.status()).encode("utf-8"), "application/json")
            elif path == "/zoom.jpg":
                with state.lock:
                    zoom = state.zoom
                if zoom is None:
                    self._send(b"", "text/plain", 404)
                else:
                    self._send(zoom, "image/jpeg")
            elif path == "/stream.mjpg":
                self._stream()
            else:
                self._send(b"not found", "text/plain", 404)

        def do_POST(self):
            url = urlparse(self.path)
            if url.path == "/zoom":
                q = parse_qs(url.query)
                try:
                    state.set_centre(float(q["x"][0]), float(q["y"][0]))
                except (KeyError, ValueError):
                    return self._send(b"bad request", "text/plain", 400)
            elif url.path == "/reset":
                with state.lock:
                    state.best = None
                    state.history = []
            elif url.path == "/stop":
                state.stop.set()
            else:
                return self._send(b"not found", "text/plain", 404)
            self._send(b"ok", "text/plain")

        def _stream(self):
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            sent = None
            try:
                while not state.stop.is_set():
                    with state.lock:
                        state.lock.wait_for(lambda: state.preview is not sent or state.stop.is_set(), timeout=1.0)
                        preview = state.preview
                    if preview is None or preview is sent:
                        continue
                    sent = preview
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " +
                                     str(len(preview)).encode() + b"\r\n\r\n" + preview + b"\r\n")
            except (BrokenPipeError, ConnectionResetError):
                pass
    return Handler


def _app_path():
    return os.path.expanduser("~") + "/frankAllSkyCam/"


def _log_folder(config):
    return _app_path() + str(config['system']['logFolder'])


def _backup_path(config):
    return os.path.join(_log_folder(config), BACKUP_FILE)


def write_backup(path, session, lines):
    with open(path + ".tmp", "w") as f:
        json.dump({"session": session, "crontab": lines}, f)
    os.replace(path + ".tmp", path)


def resume_from_backup(path, session=None, install=None):
    '''
    Restores the crontab saved by a focus session and removes the backup. With session, only
    that session's backup is restored (a fail-safe never undoes a newer session's pause).
    Returns True when the crontab was restored.
    '''
    try:
        with open(path) as f:
            backup = json.load(f)
    except (OSError, ValueError):
        return False
    if session is not None and backup.get("session") != session:
        return False
    if install is None:
        from frankAllSkyCam import crontab
        install = crontab.resumeCaptureJobs
    install(backup["crontab"])
    os.remove(path)
    return True


def pause_for_session(path, session, pause=None, install=None):
    '''
    Pauses the capture job and the watchdog and saves the crontab to restore at the end.
    A backup left by a session that was killed is restored first, so its paused crontab is
    never saved as the one to restore.
    '''
    if pause is None:
        from frankAllSkyCam import crontab
        pause = crontab.pauseCaptureJobs
    resume_from_backup(path, None, install)
    write_backup(path, session, pause())


def _sun_altitude(config):
    try:
        import ephem
        obs = ephem.Observer()
        obs.lat, obs.lon = str(config['site']['latitude']), str(config['site']['longitude'])
        obs.date = datetime.datetime.utcnow()
        return math.degrees(float(ephem.Sun(obs).alt))
    except Exception:
        return None


def _acquire_camera_lock(path):
    import fcntl  # POSIX only, like the capture job
    fd = open(path, "w")
    waited = 0
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if waited >= CAMERA_LOCK_WAIT_SECS:
                fd.close()
                return None
            if waited == 0:
                print("Waiting for the current capture to finish...")
            time.sleep(2)
            waited += 2


def _parse_args(argv):
    p = argparse.ArgumentParser(description="Live view for focusing the lens by hand.")
    p.add_argument("--mode", choices=("auto", "day", "night"), default="auto")
    p.add_argument("--minutes", type=int, default=DEFAULT_MINUTES, help="session length (max %d)" % MAX_MINUTES)
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--listen", default="127.0.0.1", help="address the page listens on")
    p.add_argument("--exposure", type=float, default=NIGHT_EXPOSURE_SECS, help="night exposure, seconds")
    p.add_argument("--gain", type=float, default=NIGHT_GAIN, help="night analogue gain")
    p.add_argument("--stills", action="store_true", help="single captures instead of the video stream")
    p.add_argument("--resume", nargs="?", const="", default=None, help=argparse.SUPPRESS)
    return p.parse_args(argv)


def main(argv=None):
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    config = ConfigParser()
    config.read(fileManager.getConfigFileName())

    if args.resume is not None:
        restored = resume_from_backup(_backup_path(config), args.resume or None)
        print("Capture schedule restored." if restored else "Nothing to restore.")
        return 0

    minutes = min(max(args.minutes, 1), MAX_MINUTES)
    exposure = min(max(args.exposure, 0.1), 30.0)
    mode = choose_mode(args.mode, _sun_altitude(config))
    night_params = str(config['libcamera'].get('additional_night_params', ''))
    m = re.search(r"--awbgains\s+(\S+)", night_params)
    awbgains = m.group(1) if m else None

    lock = _acquire_camera_lock(os.path.join(_log_folder(config), "camera.lock"))
    if lock is None:
        print("The camera stayed busy for %d s - try again in a minute." % CAMERA_LOCK_WAIT_SECS)
        return 1

    session = uuid.uuid4().hex[:12]
    backup = _backup_path(config)
    pause_for_session(backup, session)
    subprocess.Popen(["sh", "-c", "sleep %d; python3 -m frankAllSkyCam.focus --resume %s" %
                      (minutes * 60 + FAILSAFE_GRACE_SECS, session)],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

    state = FocusState(mode)
    state.ends_at = time.time() + minutes * 60
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *a: state.stop.set())
    server = None
    source = None
    try:
        try:
            server = ThreadingHTTPServer((args.listen, args.port), make_handler(state))
        except OSError as e:
            print("Cannot open the page on port %d: %s - try --port." % (args.port, e))
            return 1
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        source = CameraSource(state, mode == "night", exposure, args.gain, awbgains, args.stills)
        source.start()
        print(instructions(mode, args.port, minutes, args.listen, exposure, args.gain))
        if not source.stills and not source.got_frame.wait(source.first_frame_timeout()) and not state.stop.is_set():
            source.switch_to_stills()
        while not state.stop.is_set() and time.time() < state.ends_at:
            state.stop.wait(1.0)
        print("Focus session ended.")
    except KeyboardInterrupt:
        print("\nFocus session stopped.")
    finally:
        # restore first: after a dropped SSH session even a print can fail
        state.stop.set()
        resume_from_backup(backup, session)
        # the watchdog reboots when the newest frame is older than rebootAfter minutes:
        # the camera worked during the session, so the clock restarts now
        try:
            os.utime(os.path.join(_log_folder(config), "alive.txt"), None)
        except OSError:
            pass
        if source is not None:
            source.stop()
        lock.close()  # closing the file releases its flock
        if server is not None:
            server.shutdown()
            server.server_close()
        try:
            print("Regular captures and the watchdog are running again.")
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
