#!/usr/bin/env python3
"""printer-glance: every Klipper printer you own on one screen.

Polls each printer's Moonraker and serves the status page, its JSON and the printers' camera snapshots.
Standard library only; needs Python 3.11 or newer.
"""

import argparse
import base64
import email.utils
import hashlib
import ipaddress
import itertools
import json
import math
import mimetypes
import os
import re
import select
import socket
import statistics
import threading
import time
import tomllib
import traceback
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
OFFLINE_AFTER = 3  # failed polls in a row before a printer shows as offline
HISTORY_S = 60
META_RETRY_S = 10  # wait before asking again for a file's metadata after a failed request
PREP_MAX_S = 3 * 3600  # longer than this from start to first layer is not a preparation to learn from
UNSETTLED_S = 10  # retry interval while the newest history job still reads in_progress
SPOOL_S = 60
CAM_CACHE_S = 1.5
RECONNECT_S = 2
KEEPALIVE_S = 5
STALE_FRAME_S = 15  # a Snapmaker monitor frame older than this means the camera monitor stopped

SETTINGS = {"bind": "0.0.0.0", "port": 7180, "locale": "", "poll_seconds": 2.0, "offline_poll_seconds": 10.0,
            "video": "live", "fps": 10.0, "snapshot_seconds": 2.0, "screen_sleep_minutes": 10.0, "stay_on_while_printing": True,
            "done_minutes": 15.0,
            "thumbnail": True, "learn_prep": True}
PRINTER_KEYS = {"id", "name", "moonraker", "web", "camera", "chamber_sensor", "camera_keepalive", "video", "thumbnail"}
PRINTER_BOOLS = {"thumbnail"}
# Settings the page's panel may change, everywhere and per printer; a key added here also needs a control in the panel.
EDITABLE = ("fps", "snapshot_seconds", "screen_sleep_minutes", "stay_on_while_printing", "done_minutes", "learn_prep")
EDITABLE_PER_PRINTER = ("video", "thumbnail")
VIDEO_MODES = ("live", "snapshot")
# Moonraker webcam services mapped to how the page plays them live; a new entry also needs a player in index.html.
LIVE_SERVICES = {"webrtc-camerastreamer": "webrtc", "mjpegstreamer": "mjpeg"}
KEEPALIVES = ("", "snapmaker-monitor")
TYPE_WORDS = {int: "a whole number", float: "a number", str: "text in quotes", bool: "true or false"}


def log(msg):
    print(msg, flush=True)


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "printer"


def load_config(text, changes=None):
    """Parse and check the TOML configuration with the settings panel's `changes` on top; raises ValueError with a
    message for the user."""
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"config is not valid TOML: {e}") from None
    apply_changes(raw, changes or {})
    unknown = set(raw) - set(SETTINGS) - {"printer"}
    if unknown:
        raise ValueError(f"unknown setting: {', '.join(sorted(unknown))}")
    cfg = dict(SETTINGS)
    for key, default in SETTINGS.items():
        if key in raw:
            value = raw[key]
            right_type = isinstance(value, type(default)) or (isinstance(default, float) and isinstance(value, int))
            if not right_type or isinstance(value, bool) != isinstance(default, bool):
                raise ValueError(f"{key} must be {TYPE_WORDS[type(default)]}")
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError(f"{key} must be a finite number")
            cfg[key] = raw[key]
    if not 1 <= cfg["port"] <= 65535:
        raise ValueError("port must be between 1 and 65535")
    if cfg["video"] not in VIDEO_MODES:
        raise ValueError(f"video must be one of {', '.join(repr(v) for v in VIDEO_MODES)}")
    if not 0 < cfg["fps"] <= 60:
        raise ValueError("fps must be more than 0 and at most 60")
    for key, least in (("snapshot_seconds", 0.5), ("poll_seconds", 0.5), ("offline_poll_seconds", 0.5)):
        if cfg[key] < least:
            raise ValueError(f"{key} must be at least {least}")
    for key in ("screen_sleep_minutes", "done_minutes"):
        if cfg[key] < 0:
            raise ValueError(f"{key} must be 0 or more")
    printers = raw.get("printer")
    if not isinstance(printers, list) or not printers:
        raise ValueError("add at least one [[printer]] section")
    cfg["printers"], seen = [], set()
    for n, p in enumerate(printers, 1):
        if not isinstance(p, dict):
            raise ValueError(f"printer {n} must be a [[printer]] section")
        unknown = set(p) - PRINTER_KEYS
        if unknown:
            raise ValueError(f"printer {n}: unknown setting: {', '.join(sorted(unknown))}")
        for key, value in p.items():
            want = bool if key in PRINTER_BOOLS else str
            if not isinstance(value, want):
                raise ValueError(f"printer {n}: {key} must be {TYPE_WORDS[want]}")
        if not p.get("name") or not p.get("moonraker"):
            raise ValueError(f"printer {n}: name and moonraker are required")
        moonraker = p["moonraker"].rstrip("/")
        if "://" not in moonraker:
            moonraker = "http://" + moonraker
        url = urllib.parse.urlsplit(moonraker)
        if not url.hostname:
            raise ValueError(f"printer {n}: moonraker must look like http://host:7125")
        host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
        if url.port is None and not url.path:
            moonraker = f"{url.scheme}://{host}:7125"
        pid = p.get("id") or slug(p["name"])
        if not re.fullmatch(r"[a-z0-9_-]+", pid):
            raise ValueError(f"printer {n}: id may use only lowercase letters, digits, - and _")
        if pid in seen:
            raise ValueError(f"two printers have the id {pid!r}; give one of them an id")
        seen.add(pid)
        if p.get("camera_keepalive", "") not in KEEPALIVES:
            raise ValueError(f"printer {n}: camera_keepalive must be one of {', '.join(repr(k) for k in KEEPALIVES)}")
        if p.get("camera_keepalive") and url.scheme != "http":
            raise ValueError(f"printer {n}: camera_keepalive needs an http:// moonraker address")
        if p.get("video", cfg["video"]) not in VIDEO_MODES:
            raise ValueError(f"printer {n}: video must be one of {', '.join(repr(v) for v in VIDEO_MODES)}")
        cfg["printers"].append({
            "id": pid, "name": p["name"], "moonraker": moonraker,
            "web": (p.get("web") or f"{url.scheme}://{host}").rstrip("/"),
            "camera": p.get("camera"),  # None: ask Moonraker; "": no camera
            "chamber_sensor": p.get("chamber_sensor", ""),
            "camera_keepalive": p.get("camera_keepalive", ""),
            "video": p.get("video", cfg["video"]),
            "thumbnail": p.get("thumbnail", cfg["thumbnail"]),
        })
    return cfg


def apply_changes(raw, changes):
    """Lay the settings panel's saved changes over the parsed TOML, matching printers by id."""
    for key, value in (changes.get("settings") or {}).items():
        if key in EDITABLE:
            raw[key] = value
    per_printer = changes.get("printers") or {}
    for p in raw.get("printer") if isinstance(raw.get("printer"), list) else []:
        if isinstance(p, dict) and isinstance(p.get("name", ""), str):
            for key, value in (per_printer.get(p.get("id") or slug(p.get("name", ""))) or {}).items():
                if key in EDITABLE_PER_PRINTER:
                    p[key] = value


def find_extruders(objects):
    """Klipper's extruder objects sorted by tool number."""
    found = [o for o in objects if re.fullmatch(r"extruder\d*", o)]
    return sorted(found, key=lambda o: int(o[8:] or 0))


def find_chamber(objects):
    """The first sensor whose name says chamber or cavity, preferring a heater that has a target."""
    for prefix in ("heater_generic ", "temperature_fan ", "temperature_sensor "):
        for o in objects:
            if o.startswith(prefix) and re.search(r"chamber|cavity", o[len(prefix):], re.I):
                return o
    return ""


def absolute_url(url, web):
    """A webcam URL from Moonraker made absolute against the web interface, or "" for a placeholder or script."""
    url = (url or "").strip() if isinstance(url, str) else ""
    if "your_ip" in url.lower():
        return ""
    if url.startswith(("http://", "https://")):
        return url
    return web + url if url.startswith("/") else ""


def pick_camera(webcams, web):
    """The first enabled webcam Moonraker lists: its snapshot URL, and (kind, URL) of a live stream the page can play."""
    for cam in webcams:
        snapshot = absolute_url(cam.get("snapshot_url"), web)
        if not cam.get("enabled", True) or not snapshot:
            continue
        kind = LIVE_SERVICES.get(cam.get("service"))
        stream = absolute_url(cam.get("stream_url"), web) if kind else ""
        return snapshot, ((kind, stream) if stream else None)
    return "", None


def pick_thumbnail(thumbnails, at_least=200):
    """The relative path of the smallest thumbnail a browser can show that is at least `at_least` pixels on its
    shorter side, else of the largest one; "" when there is none."""
    usable = [t for t in thumbnails or [] if isinstance(t, dict) and t.get("relative_path")
              and t["relative_path"].lower().endswith((".png", ".jpg", ".jpeg", ".webp"))
              and isinstance(t.get("width"), int) and isinstance(t.get("height"), int)]
    if not usable:
        return ""
    big_enough = [t for t in usable if min(t["width"], t["height"]) >= at_least]
    if big_enough:
        return min(big_enough, key=lambda t: t["width"] * t["height"])["relative_path"]
    return max(usable, key=lambda t: t["width"] * t["height"])["relative_path"]


def pace(due, now, gap):
    """When the frame after this one may go out, or None to drop this one; averages one frame per gap."""
    if now < due:
        return None
    return now + gap if due + gap <= now else due + gap  # a stream that fell behind starts a new schedule


def mjpeg_frames(stream):
    """The JPEG frames of a multipart MJPEG stream, found by each part's Content-Length; ends when the stream does."""
    while line := stream.readline():
        if not line.startswith(b"--"):
            continue
        length = None
        while (header := stream.readline()) not in (b"\r\n", b"\n", b""):
            name, _, value = header.partition(b":")
            if name.strip().lower() == b"content-length":
                length = int(value)
        if length is None:
            return
        yield stream.read(length)


def pretty_file(path):
    """The job's file name without folders and extension; a plate inside a 3MF becomes 'name (plate N)'."""
    if not path:
        return ""
    name, plate = path, None
    if "/Metadata/plate_" in path:
        name, _, tail = path.partition("/Metadata/plate_")
        plate = tail.split(".")[0]
    name = name.rsplit("/", 1)[-1]
    while name.lower().endswith((".gcode", ".3mf")):
        name = name.rsplit(".", 1)[0]
    return f"{name} (plate {plate})" if plate else name


def time_left(progress, duration, estimate, start=0.0, timed=False):
    """Seconds left, blending the slicer's estimate with the measured rate as the print goes on.

    `duration` and the share of the print done both count from the first layer, which began at progress `start`.
    `timed` means progress is the slicer's M73 percentage of its time estimate, so the slicer's own remaining time is
    estimate x (1 - progress); otherwise progress is Klipper's position in the file."""
    done = (progress - start) / (1 - start) if progress > start and start < 1 else 0.0
    slicer = (estimate * (1 - progress) if timed else max(0.0, estimate - duration)) if estimate else None
    measured = duration / done - duration if done > 0.01 and duration > 0 else None
    if slicer is not None and measured is not None:
        return slicer * (1 - done) + measured * done
    return slicer if slicer is not None else measured


def hex_color(value):
    """'#RRGGBB' from a hex colour with or without '#' and alpha, or None for anything else."""
    m = re.fullmatch(r"#?([0-9a-fA-F]{6})(?:[0-9a-fA-F]{2})?", value) if isinstance(value, str) else None
    return "#" + m.group(1).upper() if m else None


def prep_left(estimate, elapsed, typical_prep):
    """Seconds left while preparing: the slicer's print time plus whatever remains of the usual preparation."""
    return estimate + max(0.0, typical_prep - elapsed) if estimate else None


def tool_list(status, extruders, spool):
    """What each tool or lane has loaded, or None when the printer gives no way to know."""
    task = status.get("print_task_config")
    if task:  # Snapmaker U1 firmware
        exist = task.get("filament_exist") or []
        rgba = task.get("filament_color_rgba") or []
        types = task.get("filament_type") or []
        out = []
        for i in range(len(extruders)):
            has = i < len(exist) and exist[i] and i < len(rgba)
            kind = types[i] if has and i < len(types) and types[i] != "NONE" else ""
            out.append({"color": hex_color(rgba[i]) if has else None, "type": kind, "name": ""})
        return out
    lanes = sorted((v for k, v in status.items() if k.startswith("AFC_lane ") and isinstance(v, dict)),
                   key=lambda v: (v.get("unit") or "", v.get("lane") or 0))
    if lanes:  # Armored Turtle AFC lanes, which may outnumber the toolheads
        out = []
        for lane in lanes:
            has = bool(lane.get("prep") or lane.get("load") or lane.get("tool_loaded"))
            kind = lane.get("material") if has and lane.get("material") not in (None, "NONE") else ""
            out.append({"color": hex_color(lane.get("color")) if has else None, "type": kind, "name": "",
                        "label": lane.get("map") or lane.get("name") or "", "active": bool(lane.get("tool_loaded"))})
        return out
    if len(extruders) == 1 and spool:  # Moonraker's active Spoolman spool
        return [spool]
    return None


def make_view(cfg, status, extruders, chamber, meta, tools, prep_s=0.0, typical_prep=0.0, prep_progress=0.0):
    """What the page shows for one printer. `prep_s` and `prep_progress` are Klipper's print time and progress when the
    first layer began, and `typical_prep` how long this printer usually takes from starting a print to its first layer."""
    ps = status.get("print_stats") or {}
    state = ps.get("state") or "standby"
    message = ps.get("message") or (status.get("display_status") or {}).get("message") or ""
    webhooks = status.get("webhooks") or {}
    if webhooks.get("state") not in (None, "ready"):
        state, message = "klippy", webhooks.get("state_message") or "Klipper is not ready"
    active_job = state in ("printing", "paused")
    duration = ps.get("print_duration") or 0.0
    info = ps.get("info") or {}
    shown = (status.get("display_status") or {}).get("progress")
    file_progress = (status.get("virtual_sdcard") or {}).get("progress")
    progress = shown or file_progress or 0.0
    # Klipper shows the file position unless the G-code sends M73, so a differing value is the slicer's time percentage.
    timed = shown is not None and file_progress is not None and abs(shown - file_progress) > 1e-6
    # Klipper's print timer starts at the first extrusion, which some start sequences make well before the first
    # layer, so a file that reports layers prepares until its first one begins; past 10% of the file it can't be.
    no_layer_yet = bool(info.get("total_layer")) and not info.get("current_layer") and progress < 0.1
    preparing = state == "printing" and (duration <= 0 or no_layer_yet)

    active_name = (status.get("toolhead") or {}).get("extruder") or extruders[0]
    active = extruders.index(active_name) if active_name in extruders else 0
    nozzle = status.get(active_name) or {}
    bed = status.get("heater_bed")
    temps = [{"label": "Nozzle", "t": nozzle.get("temperature"), "target": nozzle.get("target")}]
    if bed:
        temps.append({"label": "Bed", "t": bed.get("temperature"), "target": bed.get("target")})
    if chamber and status.get(chamber):
        temps.append({"label": "Chamber", "t": status[chamber].get("temperature"), "target": status[chamber].get("target")})
    if tools is not None:
        tools = [{"label": f"T{i}" if len(tools) > 1 else "Spool", "active": i == active, **t} for i, t in enumerate(tools)]
    return {
        "id": cfg["id"], "name": cfg["name"], "state": state, "message": message,
        "file": pretty_file(ps.get("filename")), "progress": progress,
        "left": prep_left(meta.get("estimated_time"), ps.get("total_duration") or 0.0, typical_prep) if preparing
        else time_left(progress, max(0.0, duration - prep_s), meta.get("estimated_time"), prep_progress, timed)
        if active_job else None,
        "preparing": preparing,
        "layer": info.get("current_layer"), "layers": info.get("total_layer") or meta.get("layer_count"),
        "tool": active, "multi": len(extruders) > 1, "temps": temps, "tools": tools,
    }


def fetch(url, timeout=3, data=None, method=None):
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(), r.headers


def moonraker(url, timeout=3, body=None):
    data = json.dumps(body).encode() if body is not None else None
    return json.loads(fetch(url, timeout, data)[0])["result"]


class WebSocket:
    """Just enough of a websocket client to make one JSON-RPC call to Moonraker."""

    def __init__(self, host, port, path="/websocket"):
        self.sock = socket.create_connection((host, port), timeout=5)
        self.buf = b""
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        while b"\r\n\r\n" not in self.buf:
            self._fill()
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)  # frame bytes received with the handshake stay buffered
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError(head.split(b"\r\n", 1)[0].decode(errors="replace"))

    def _fill(self):
        chunk = self.sock.recv(4096)
        if not chunk:
            raise ConnectionError("websocket closed")
        self.buf += chunk

    def _take(self, n):
        while len(self.buf) < n:
            self._fill()
        data, self.buf = self.buf[:n], self.buf[n:]
        return data

    def send(self, opcode, payload):
        mask = os.urandom(4)
        n = len(payload)
        if n < 126:
            length = bytes([0x80 | n])
        elif n < 65536:
            length = bytes([0x80 | 126]) + n.to_bytes(2, "big")
        else:
            length = bytes([0x80 | 127]) + n.to_bytes(8, "big")
        self.sock.sendall(bytes([0x80 | opcode]) + length + mask
                          + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def message(self):
        """Next complete text message; answers pings and joins fragments."""
        parts = []
        while True:
            b0, b1 = self._take(2)
            n = b1 & 0x7F
            if n == 126:
                n = int.from_bytes(self._take(2), "big")
            elif n == 127:
                n = int.from_bytes(self._take(8), "big")
            fin, opcode, payload = bool(b0 & 0x80), b0 & 0x0F, self._take(n)
            if opcode == 0x8:
                raise ConnectionError("websocket closed")
            if opcode == 0x9:
                self.send(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            parts.append(payload)
            if fin:
                return b"".join(parts).decode(errors="replace")

    def call(self, method, params, timeout=5):
        """Send one JSON-RPC request and return its reply, skipping notifications."""
        self.send(0x1, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode())
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            msg = json.loads(self.message())
            if msg.get("id") == 1 and "method" not in msg:
                return msg
        raise TimeoutError(f"no reply to {method}")

    def close(self):
        try:
            self.send(0x8, b"")
        finally:
            self.sock.close()


class PrepTimes:
    """How long each printer's recent prints took from starting to their first layer, kept in a JSON file."""

    KEEP = 5

    def __init__(self, path=None):
        self.path, self.lock, self.data = path, threading.Lock(), {}
        try:
            saved = json.loads(path.read_text(encoding="utf-8")) if path else {}
            self.data = {pid: [float(s) for s in times][-self.KEEP:] for pid, times in saved.items()}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, AttributeError) as e:
            log(f"ignoring {path}: {e}")

    def add(self, pid, seconds):
        with self.lock:
            times = self.data.setdefault(pid, [])
            times.append(round(seconds, 1))
            del times[:-self.KEEP]
            if self.path:
                try:
                    tmp = self.path.with_name(self.path.name + ".tmp")
                    tmp.write_text(json.dumps(self.data), encoding="utf-8")
                    os.replace(tmp, self.path)
                except OSError as e:
                    log(f"could not save {self.path}: {e}")

    def typical(self, pid):
        """The median of the printer's recent preparation times, or 0 before it has any."""
        with self.lock:
            times = self.data.get(pid)
            return statistics.median(times) if times else 0.0


class Printer:
    def __init__(self, cfg, settings, prep_times=None):
        self.cfg = cfg
        self.settings = settings
        self.base = cfg["moonraker"]
        self.lock = threading.Lock()
        self.view = {"id": cfg["id"], "name": cfg["name"], "state": "offline", "message": "Not checked yet",
                     "since": time.time(), "cam": False}
        self.fails = 0
        self.discovered = False
        self.extruders, self.chamber, self.query, self.camera_url, self.stream = ["extruder"], "", "", "", None
        self.meta_for, self.meta = None, {}
        self.last_job, self.history_at, self.history_state = None, 0.0, None
        self.spoolman, self.spool, self.spool_at = True, None, 0.0
        self.keepalive_at, self.restart_at = 0.0, 0.0
        self.cam_lock = threading.Lock()
        self.cam_bytes, self.cam_at = None, 0.0
        self.thumb_url, self.thumb_id, self.thumb_bytes, self.meta_retry_at = "", "", None, 0.0
        self.prep_s, self.prep_progress, self.prep_for, self.preparing_file, self.prep_paused = 0.0, 0.0, None, None, False
        self.prep_times = prep_times or PrepTimes()

    def snapshot(self):
        with self.lock:
            return dict(self.view)

    def publish(self, view):
        with self.lock:
            old = self.view.get("state")
            view["since"] = self.view["since"] if old == view["state"] else time.time()
            self.view = view
        if old != view["state"]:
            log(f"{self.cfg['id']}: {old} -> {view['state']}")

    def discover(self):
        """Learn the printer's tools, chamber sensor and camera; repeated after the printer was offline or Klipper was not ready."""
        objects = moonraker(f"{self.base}/printer/objects/list")["objects"]
        self.extruders = find_extruders(objects) or ["extruder"]
        self.chamber = self.cfg["chamber_sensor"] or find_chamber(objects)
        names = ["print_stats", "virtual_sdcard", "display_status", "toolhead", "webhooks", *self.extruders]
        names += [o for o in ("heater_bed", self.chamber) if o and o in objects]
        names += [o for o in objects if o.startswith("AFC_lane ")]
        parts = [urllib.parse.quote(n) for n in names]
        if "print_task_config" in objects:
            parts.append("print_task_config=filament_exist,filament_color_rgba,filament_type")
        self.query = "&".join(parts)
        if self.cfg["camera"] is not None:
            self.camera_url, self.stream = self.cfg["camera"], None
        else:
            try:
                self.camera_url, self.stream = pick_camera(moonraker(f"{self.base}/server/webcams/list")["webcams"],
                                                           self.cfg["web"])
            except (OSError, ValueError, KeyError):
                self.camera_url, self.stream = "", None
        self.spoolman = True
        self.discovered = True
        log(f"{self.cfg['id']}: tools {', '.join(self.extruders)}; chamber {self.chamber or 'none'}; "
            f"camera {self.camera_url or 'none'}; live video {self.stream[0] if self.stream else 'none'}")

    def live(self, kind):
        """The live stream's URL when it is of this kind and live video is on for this printer, else ""."""
        if self.stream and self.stream[0] == kind and self.cfg["video"] == "live":
            return self.stream[1]
        return ""

    def camera_fields(self):
        video = self.stream[0] if self.stream and self.cfg["video"] == "live" else ""
        return {"cam": bool(self.camera_url), "video": video}

    def metadata(self, filename, refresh=False):
        """The file's slicer metadata, fetched again for each new print, since a re-upload keeps the name; a failed
        request is retried after META_RETRY_S."""
        retry = not self.meta and filename == self.meta_for and time.time() >= self.meta_retry_at
        if filename == self.meta_for and not refresh and not retry:
            return self.meta
        self.meta_for, self.meta, self.thumb_url, self.thumb_id = filename, {}, "", ""
        if not filename:
            return self.meta
        try:
            self.meta = moonraker(f"{self.base}/server/files/metadata?filename={urllib.parse.quote(filename)}")
        except (OSError, ValueError, KeyError):
            self.meta_retry_at = time.time() + META_RETRY_S
            return self.meta
        thumb = pick_thumbnail(self.meta.get("thumbnails"))
        if thumb:  # thumbnail paths are relative to the G-code file's folder
            folder = filename.rsplit("/", 1)[0] + "/" if "/" in filename else ""
            self.thumb_url = f"{self.base}/server/files/gcodes/{urllib.parse.quote(folder + thumb)}"
            self.thumb_id = hashlib.sha1(f"{self.thumb_url}|{self.meta.get('modified')}".encode()).hexdigest()[:10]
        return self.meta

    def thumb_key(self):
        return self.thumb_id

    def thumbnail(self, key):
        """The current print's thumbnail and its type, when `key` still names it."""
        url, thumb_id = self.thumb_url, self.thumb_id
        if not url or not thumb_id or key != thumb_id:
            raise FileNotFoundError("no such thumbnail")
        cached = self.thumb_bytes
        if not cached or cached[0] != thumb_id:
            cached = self.thumb_bytes = (thumb_id, fetch(url, timeout=4)[0])
        return cached[1], mimetypes.guess_type(urllib.parse.urlsplit(url).path)[0] or "image/png"

    def history(self, state):
        now = time.time()
        unsettled = bool(self.last_job and self.last_job["status"] == "in_progress" and state not in ("printing", "paused"))
        if state != self.history_state or now - self.history_at > (UNSETTLED_S if unsettled else HISTORY_S):
            self.history_state, self.history_at = state, now
            try:
                jobs = moonraker(f"{self.base}/server/history/list?limit=1&order=desc")["jobs"]
                j = jobs[0] if jobs else None
                self.last_job = j and {"file": pretty_file(j.get("filename")), "status": j.get("status"),
                                       "end": j.get("end_time"), "duration": j.get("total_duration")}
            except (OSError, ValueError, KeyError):
                pass
        return self.last_job

    def active_spool(self):
        """The spool Moonraker's Spoolman integration has active, read through Moonraker's proxy."""
        now = time.time()
        if not self.spoolman or now - self.spool_at < SPOOL_S:
            return self.spool
        self.spool_at = now
        try:
            sid = moonraker(f"{self.base}/server/spoolman/spool_id").get("spool_id")
            if sid:
                spool = moonraker(f"{self.base}/server/spoolman/proxy",
                                  body={"request_method": "GET", "path": f"/v1/spool/{int(sid)}"})
                f = spool.get("filament") or {}
                hexes = f.get("color_hex") or (f.get("multi_color_hexes") or "").split(",")[0]
                self.spool = {"color": hex_color(hexes),
                              "type": f.get("material") or "", "name": f.get("name") or ""}
            else:
                self.spool = None
        except urllib.error.HTTPError as e:
            if e.code == 404:
                self.spoolman, self.spool = False, None  # no Spoolman on this printer until the next discovery
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return self.spool

    def keep_camera_alive(self):
        """Snapmaker printers write monitor.jpg only for a few minutes after camera.start_monitor; restart it when stale."""
        now = time.time()
        if now - self.keepalive_at < KEEPALIVE_S or not self.camera_url:
            return
        self.keepalive_at = now
        try:
            _, headers = fetch(self.camera_url, method="HEAD")
            served, modified = email.utils.parsedate_to_datetime(headers["Date"]), email.utils.parsedate_to_datetime(headers["Last-Modified"])
            age = (served - modified).total_seconds()
        except (OSError, TypeError, ValueError, KeyError):
            age = None  # a missing frame or unreadable dates count as stale
        if (age is not None and age <= STALE_FRAME_S) or now - self.restart_at < 2 * KEEPALIVE_S:
            return
        self.restart_at = now
        url = urllib.parse.urlsplit(self.base)
        try:
            ws = WebSocket(url.hostname, url.port or 80)
            try:
                reply = ws.call("camera.start_monitor", {"domain": "lan", "interval": 0})
            finally:
                ws.close()
            log(f"{self.cfg['id']}: camera frame {'missing' if age is None else f'{age:.0f}s old'}, "
                f"started monitor: {reply.get('result', reply.get('error'))}")
        except (OSError, ValueError) as e:
            log(f"{self.cfg['id']}: could not start the camera monitor: {e}")

    def poll(self):
        try:
            if not self.discovered:
                self.discover()
            status = moonraker(f"{self.base}/printer/objects/query?{self.query}")["status"]
        except urllib.error.HTTPError as e:
            self.discovered = False
            if e.code in (401, 403):
                self.publish({"id": self.cfg["id"], "name": self.cfg["name"], "state": "denied",
                              "message": "Moonraker refused access; add this machine to trusted_clients",
                              "cam": False, "last": self.last_job})
                return
            info = moonraker(f"{self.base}/server/info")  # Moonraker answers but Klipper is not ready
            self.publish({"id": self.cfg["id"], "name": self.cfg["name"], "state": "klippy",
                          "message": f"Klipper is {info.get('klippy_state', 'not ready')}",
                          **self.camera_fields(), "last": self.history("klippy")})
            return
        state = (status.get("print_stats") or {}).get("state")
        filename = (status.get("print_stats") or {}).get("filename") or ""
        new_print = state == "printing" and self.snapshot()["state"] not in ("printing", "paused")
        meta = self.metadata(filename, new_print) if state in ("printing", "paused", "complete", "cancelled", "error") else {}
        spool = self.active_spool() if len(self.extruders) == 1 else None
        if filename != self.prep_for or state not in ("printing", "paused"):
            self.prep_s, self.prep_progress, self.prep_for = 0.0, 0.0, filename
        view = make_view(self.cfg, status, self.extruders, self.chamber, meta,
                         tool_list(status, self.extruders, spool), self.prep_s,
                         self.prep_times.typical(self.cfg["id"]) if self.settings["learn_prep"] else 0.0, self.prep_progress)
        ps = status.get("print_stats") or {}
        if view.get("preparing"):
            if self.preparing_file != filename:
                self.preparing_file, self.prep_paused = filename, False
            self.prep_s, self.prep_progress = ps.get("print_duration") or 0.0, view["progress"]
        elif view["state"] == "printing" and self.preparing_file == filename:
            # The first layer just began. Klipper's total includes pauses, and a print past 10% of its file stopped
            # preparing without reporting a layer, so neither one teaches a preparation time.
            total = ps.get("total_duration") or 0.0
            if self.settings["learn_prep"] and 0 < total < PREP_MAX_S and not self.prep_paused and view["progress"] < 0.1:
                self.prep_times.add(self.cfg["id"], total)
            self.preparing_file = None
        elif view["state"] == "paused" and self.preparing_file == filename:
            self.prep_paused = True
        else:
            self.preparing_file = None
        view["last"] = self.history(view["state"])
        view.update(self.camera_fields())
        view["thumb"] = self.thumb_key() if meta and self.cfg["thumbnail"] else ""
        if view["state"] == "klippy":
            self.discovered = False
        self.publish(view)
        if self.cfg["camera_keepalive"] == "snapmaker-monitor":
            self.keep_camera_alive()

    def run(self):
        while True:
            try:
                self.poll()
                self.fails = 0
            except Exception as e:
                self.fails += 1
                if not isinstance(e, (OSError, ValueError, KeyError)) and self.fails == 1:
                    log(f"{self.cfg['id']}: unexpected error\n{traceback.format_exc()}")
                elif self.fails == OFFLINE_AFTER:
                    log(f"{self.cfg['id']}: {e}")
                if self.fails >= OFFLINE_AFTER:
                    self.discovered = False
                    self.publish({"id": self.cfg["id"], "name": self.cfg["name"], "state": "offline",
                                  "message": "Not answering", "cam": False, "last": self.last_job})
            offline = self.fails >= OFFLINE_AFTER
            time.sleep(self.settings["offline_poll_seconds"] if offline else self.settings["poll_seconds"])

    def camera(self):
        with self.cam_lock:
            if self.cam_bytes is None or time.time() - self.cam_at > CAM_CACHE_S:
                self.cam_bytes = fetch(self.camera_url, timeout=4)[0]
                self.cam_at = time.time()
            return self.cam_bytes


class SettingsEditor:
    """The settings panel's changes, kept in a JSON file beside config.toml and applied to the running server."""

    def __init__(self, config_text, path, settings, printers, changes):
        self.config_text, self.path, self.settings, self.printers = config_text, path, settings, printers
        self.changes, self.lock = changes, threading.Lock()

    @staticmethod
    def read(path):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            log(f"ignoring {path}: {e}")
            return {}
        return data if isinstance(data, dict) else {}

    def current(self):
        return {"settings": {key: self.settings[key] for key in EDITABLE},
                "printers": [{"id": p.cfg["id"], "name": p.cfg["name"], **{key: p.cfg[key] for key in EDITABLE_PER_PRINTER}}
                             for p in self.printers]}

    def change(self, body):
        """Apply a change from the panel and save it; raises ValueError saying why a change can't be made."""
        if not isinstance(body, dict) or not all(isinstance(body.get(k) or {}, dict) for k in ("settings", "printers")):
            raise ValueError("expected {\"settings\": {...}, \"printers\": {id: {...}}}")
        with self.lock:
            merged = {"settings": dict(self.changes.get("settings") or {}),
                      "printers": {pid: dict(v) for pid, v in (self.changes.get("printers") or {}).items()}}
            for key, value in (body.get("settings") or {}).items():
                if key not in EDITABLE:
                    raise ValueError(f"{key} can't be changed here")
                merged["settings"][key] = value
            ids = {p.cfg["id"] for p in self.printers}
            for pid, values in (body.get("printers") or {}).items():
                if pid not in ids or not isinstance(values, dict):
                    raise ValueError(f"no printer {pid!r}")
                for key, value in values.items():
                    if key not in EDITABLE_PER_PRINTER:
                        raise ValueError(f"{key} can't be changed here")
                    merged["printers"].setdefault(pid, {})[key] = value
            cfg = load_config(self.config_text, merged)
            for key in EDITABLE:
                self.settings[key] = cfg[key]
            new = {c["id"]: c for c in cfg["printers"]}
            for p in self.printers:
                for key in EDITABLE_PER_PRINTER:
                    p.cfg[key] = new[p.cfg["id"]][key]
            self.changes = merged
            try:
                tmp = self.path.with_name(self.path.name + ".tmp")
                tmp.write_text(json.dumps(merged, indent=1), encoding="utf-8")
                os.replace(tmp, self.path)
            except OSError as e:
                log(f"could not save {self.path}: {e}")
        return self.current()


def known_host(host_header):
    """Whether a Host header names this server: an IP address, localhost, or this machine's own host name. Refusing
    other names stops a DNS-rebinding page from posting changes as if it came from this origin."""
    host = urllib.parse.urlsplit("//" + host_header).hostname or ""
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    me = socket.gethostname().lower().split(".")[0]
    return host.lower() in ("localhost", me, me + ".local", socket.getfqdn().lower())


def make_handler(printers, settings, editor=None):
    by_id = {p.cfg["id"]: p for p in printers}
    page = HERE / "static" / "index.html"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = urllib.parse.urlsplit(self.path).path
            try:
                if path in ("/", "/index.html"):
                    self.reply(200, page.read_bytes(), "text/html; charset=utf-8")
                elif path == "/api/settings" and editor:
                    self.reply(200, json.dumps(editor.current()).encode(), "application/json")
                elif path == "/api/state":
                    body = {"now": time.time(), "locale": settings["locale"], "snapshot_seconds": settings["snapshot_seconds"],
                            "screen_sleep_minutes": settings["screen_sleep_minutes"], "done_minutes": settings["done_minutes"],
                            "stay_on_while_printing": settings["stay_on_while_printing"],
                            "printers": [p.snapshot() for p in printers]}
                    self.reply(200, json.dumps(body).encode(), "application/json")
                elif path.startswith("/cam/") and path[5:] in by_id:
                    p = by_id[path[5:]]
                    if not p.snapshot().get("cam"):
                        self.reply(503, b"no camera", "text/plain")
                        return
                    try:
                        self.reply(200, p.camera(), "image/jpeg")
                    except OSError:
                        self.reply(502, b"camera not answering", "text/plain")
                elif path.startswith("/thumb/") and path[7:] in by_id:
                    key = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("v", [""])[0]
                    try:  # each thumbnail has its own ?v= key, so caching it is safe
                        self.reply(200, *by_id[path[7:]].thumbnail(key), cache="max-age=86400")
                    except OSError:
                        self.reply(404, b"no thumbnail", "text/plain")
                elif path.startswith("/live/") and path[6:] in by_id and by_id[path[6:]].snapshot().get("cam"):
                    url = by_id[path[6:]].live("mjpeg")
                    if url:
                        self.relay_mjpeg(url)
                    else:
                        self.reply(404, b"no live stream", "text/plain")
                else:
                    self.reply(404, b"not found", "text/plain")
            except ConnectionError:
                pass  # the browser closed the connection mid-reply

        def do_POST(self):
            path = urllib.parse.urlsplit(self.path).path
            if path == "/api/settings" and editor:
                self.change_settings()
            else:
                self.signal_webrtc(path)

        def change_settings(self):
            if not known_host(self.headers.get("Host", "")):
                self.reply(403, json.dumps({"error": "open this page by its IP address or host name to change settings"}).encode(),
                           "application/json")
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                # Only JSON is accepted, so another site's page can't send a change without a CORS preflight.
                if self.headers.get_content_type() != "application/json" or not 0 < length <= 65536:
                    raise ValueError("bad request")
                body = json.loads(self.rfile.read(length))
                self.reply(200, json.dumps(editor.change(body)).encode(), "application/json")
            except ValueError as e:
                self.reply(400, json.dumps({"error": str(e)}).encode(), "application/json")
            except ConnectionError:
                pass

        def signal_webrtc(self, path):
            """Pass the page's WebRTC signaling to camera-streamer, which answers no cross-origin requests."""
            p = by_id.get(path[8:]) if path.startswith("/webrtc/") else None
            url = p.live("webrtc") if p else ""
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if not url or not 0 < length <= 65536:
                    self.reply(404 if not url else 400, b"no WebRTC stream" if not url else b"bad request", "text/plain")
                    return
                try:
                    self.reply(200, fetch(url, timeout=5, data=self.rfile.read(length))[0], "application/json")
                except OSError:
                    self.reply(502, b"camera not answering", "text/plain")
            except (ConnectionError, ValueError):
                pass

        def relay_mjpeg(self, url):
            """Pass an MJPEG stream through within the fps setting, reconnecting to the camera while the page watches."""
            gap, due = 1 / settings["fps"], 0.0
            try:  # no frame, no stream: the page's image fails and it falls back to snapshots
                upstream = urllib.request.urlopen(url, timeout=5)
                frames = mjpeg_frames(upstream)
                first = [next(frames)]
            except (OSError, ValueError, StopIteration):
                self.reply(502, b"no MJPEG frames from the camera", "text/plain")
                return
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            while True:
                try:
                    with upstream:
                        for frame in itertools.chain(first, frames):
                            due_next = pace(due, time.monotonic(), gap)
                            if due_next is None:
                                continue
                            due = due_next
                            try:
                                self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n%s\r\n"
                                                 % (len(frame), frame))
                            except OSError:
                                return  # the browser closed the connection
                except (OSError, ValueError):
                    pass
                while True:  # the camera stream ended: try again until it answers or the browser leaves
                    if self.client_gone(RECONNECT_S):
                        return
                    try:
                        upstream = urllib.request.urlopen(url, timeout=5)
                        frames, first = mjpeg_frames(upstream), []
                        break
                    except OSError:
                        pass

        def client_gone(self, wait):
            """Wait up to `wait` seconds, and say whether the browser closed the connection meanwhile."""
            readable, _, _ = select.select([self.connection], [], [], wait)
            try:
                return bool(readable) and not self.connection.recv(1, socket.MSG_PEEK)
            except OSError:
                return True

        def reply(self, code, body, ctype, cache="no-store"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    return Handler


def check(printers):
    """Print what printer-glance finds on each printer, for setting up the config."""
    ok = True
    for p in printers:
        try:
            p.discover()
            p.poll()
            v = p.snapshot()
            tools = v.get("tools")
            source = "none (no swatches)" if tools is None else ", ".join(t["color"] or "empty" for t in tools)
            log(f"  state {v['state']}; tool colours {source}")
        except (OSError, ValueError, KeyError) as e:
            ok = False
            log(f"{p.cfg['id']}: cannot reach {p.base}: {e}")
    return ok


def main():
    parser = argparse.ArgumentParser(description="Every Klipper printer you own on one screen.")
    parser.add_argument("--config", default=str(HERE / "config.toml"), help="path to config.toml")
    parser.add_argument("--check", action="store_true", help="test the config against the printers and exit")
    args = parser.parse_args()
    changes_path = Path(args.config).resolve().with_name("printer-glance-settings.json")
    changes = SettingsEditor.read(changes_path)
    try:
        config_text = Path(args.config).read_text(encoding="utf-8")
        try:
            settings = load_config(config_text, changes)
        except ValueError as e:
            if not changes:
                raise
            log(f"ignoring {changes_path.name}: {e}")
            changes, settings = {}, load_config(config_text)
    except (OSError, ValueError) as e:
        raise SystemExit(f"{args.config}: {e}")
    prep_times = PrepTimes(Path(args.config).resolve().with_name("printer-glance-state.json"))
    printers = [Printer(c, settings, prep_times) for c in settings["printers"]]
    if args.check:
        raise SystemExit(0 if check(printers) else 1)
    for p in printers:
        threading.Thread(target=p.run, daemon=True, name=p.cfg["id"]).start()
    try:
        editor = SettingsEditor(config_text, changes_path, settings, printers, changes)
        httpd = ThreadingHTTPServer((settings["bind"], settings["port"]), make_handler(printers, settings, editor))
    except OSError as e:
        raise SystemExit(f"cannot listen on {settings['bind'] or '*'}:{settings['port']}: {e.strerror or e}")
    log(f"Serving on {settings['bind'] or '*'}:{settings['port']}")
    httpd.serve_forever()


if __name__ == "__main__":
    main()
