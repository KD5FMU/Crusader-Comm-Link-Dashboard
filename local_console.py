"""Serve Crusader Comm/Link and a read-only SkywarnPlus status endpoint."""
import argparse
from collections import OrderedDict
from copy import copy
import errno
import base64
import hashlib
import logging
import secrets
import sqlite3
import struct
from concurrent.futures import ThreadPoolExecutor
from http.cookies import SimpleCookie, CookieError
from os import cpu_count, environ, fchmod, fsync, geteuid, replace
import html
import getpass
import hmac
from threading import BoundedSemaphore, Lock, Thread
import socket
import ssl
from ipaddress import IPv4Address, IPv4Network, ip_address
import json
import math
import re
from random import uniform
import time
import subprocess
from shutil import which
from datetime import datetime, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from os import fstat
from pathlib import Path
from stat import S_ISREG
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, unquote, urljoin, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree

import yaml


SKYWARN_CONFIG = Path("/usr/local/bin/SkywarnPlus/config.yaml")
SKYWARN_REPORT = Path("/tmp/AUTOSKY/warnings.txt")


def skywarn_county_names(config):
    # SkywarnPlus ships this table alongside its configuration.
    for folder in (config.resolve().parent, SKYWARN_CONFIG.parent):
        try:
            contents = (folder / "CountyCodes.md").read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        names = {}
        for line in contents.splitlines():
            match = re.fullmatch(r"\|\s*([^|]+?)\s*\|\s*([A-Z]{2}[CZ][0-9]{3})\s*\|\s*", line)
            if match:
                name, code = match.groups()
                names[code] = name
        if names:
            return names
    return {}


def skywarn_saved_alerts(path, county_names):
    with path.open(encoding="utf-8") as stream:
        modified = fstat(stream.fileno()).st_mtime_ns
        raw = stream.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024 or fstat(stream.fileno()).st_mtime_ns != modified:
            raise ValueError("SkywarnPlus state changed while being read")
    now = datetime.now(timezone.utc)
    alerts = []
    for title, counties in json.loads(raw)["last_alerts"]:
        active = [county for county in counties
                  if datetime.fromisoformat(county["end_time_utc"].replace("Z", "+00:00")) > now]
        if active:
            test = all(county.get("description") == "This alert was manually injected as a test."
                       for county in active)
            codes = sorted({county["county_code"] for county in active})
            areas = ", ".join(county_names.get(code, code) for code in codes)
            alerts.append(f"{'TEST · ' if test else ''}{title} [{areas}]")
    timestamp = datetime.fromtimestamp(modified / 1e9, timezone.utc).isoformat(timespec="seconds")
    return dict(status="active" if alerts else "clear", alerts="\n".join(alerts),
                updatedAt=timestamp, source="state")


def skywarn_status(config, warnings, max_age):
    config = config or SKYWARN_CONFIG
    try:
        settings = yaml.safe_load(config.read_text(encoding="utf-8"))
        enabled = settings["SKYWARNPLUS"]["Enable"]
    except FileNotFoundError:
        return dict(status="missing", detail="The configured SkywarnPlus file was not found.")
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError):
        return dict(status="unavailable", detail="The SkywarnPlus configuration could not be read.")
    if enabled is False:
        return dict(status="disabled", detail="The SkywarnPlus master setting is disabled.")
    if enabled is not True:
        return dict(status="unavailable", detail="The SkywarnPlus master setting could not be interpreted.")
    if warnings is None:
        try:
            state_dir = Path(settings.get("DEV", {}).get("TmpDir", "/tmp/SkywarnPlus"))
            state = skywarn_saved_alerts(state_dir / "data.json", skywarn_county_names(config))
        except FileNotFoundError:
            warnings = SKYWARN_REPORT
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return dict(status="stale", detail="Could not read SkywarnPlus saved alert state. Check that the Crusader account can read data.json.")
        else:
            if state["status"] == "clear":
                report = skywarn_report_status(SKYWARN_REPORT, max_age)
                # SkywarnPlus can refresh its report without rewriting the saved alert expiry.
                if report["status"] == "active" and report["updatedAt"] > state["updatedAt"]:
                    return report
            return state
    return skywarn_report_status(warnings, max_age)


def skywarn_report_status(warnings, max_age):
    try:
        with warnings.open(encoding="utf-8") as stream:
            modified = fstat(stream.fileno()).st_mtime
            report = stream.read(16385)
            if fstat(stream.fileno()).st_mtime != modified or len(report) > 16384:
                return dict(status="stale", detail="The SkywarnPlus alert report could not be read consistently.")
    except (OSError, ValueError):
        return dict(status="stale", detail="The SkywarnPlus alert report is unavailable.")
    if not 0 <= time.time() - modified <= max_age:
        return dict(status="stale", detail="The SkywarnPlus alert report is outside the configured freshness window.")
    alerts = html.unescape(re.sub(r"<br\s*/?>", "\n", report, flags=re.IGNORECASE)).strip()
    timestamp = datetime.fromtimestamp(modified, timezone.utc).isoformat(timespec="seconds")
    return dict(status="active" if alerts else "clear", alerts=alerts, updatedAt=timestamp)


class SkywarnBulletins:
    def __init__(self, config):
        self.config = config or SKYWARN_CONFIG
        self.lock = Lock()
        self.zones = ()
        self.checked_at = float("-inf")
        self.result = {}

    def active(self):
        try:
            settings = yaml.safe_load(self.config.read_text(encoding="utf-8"))
            if settings["SKYWARNPLUS"]["Enable"] is not True:
                return {"status": "disabled"}
            counties = settings.get("Alerting", {}).get("CountyCodes") or []
            if not isinstance(counties, list):
                raise ValueError("Expected a list of county codes")
            zones = tuple(sorted({code.strip().upper() for code in counties
                                  if isinstance(code, str)
                                  and re.fullmatch(r"[A-Z]{2}[CZ][0-9]{3}", code.strip(), re.I)}))
        except (OSError, ValueError, KeyError, TypeError, AttributeError, yaml.YAMLError):
            return {"status": "unavailable"}
        if not zones:
            return {"status": "unconfigured"}
        with self.lock:
            if zones != self.zones or time.monotonic() - self.checked_at >= 60:
                self.result = self.fetch(zones)
                self.zones = zones
                self.checked_at = time.monotonic()
            return self.result

    @staticmethod
    def fetch_zone(zone):
        request = Request("https://api.weather.gov/alerts/active?zone=" + zone,
                          headers={"User-Agent": "Crusader Comm/Link Dashboard",
                                   "Accept": "application/geo+json"})
        limit = 8 * 1024 * 1024
        try:
            with urlopen(request, timeout=8) as response:
                raw = response.read(limit + 1)
            if len(raw) > limit:
                raise ValueError("NWS response exceeds size limit")
            return {p["id"]: p for feature in json.loads(raw)["features"]
                    if (p := feature["properties"]).get("status") == "Actual"}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None

    @classmethod
    def fetch(cls, zones):
        alerts = {}
        failed_zones = []
        with ThreadPoolExecutor(max_workers=8) as pool:
            for zone, bulletins in zip(zones, pool.map(cls.fetch_zone, zones)):
                if bulletins is None:
                    failed_zones.append(zone)
                    continue
                # NWS can return a county match for a bulletin issued under forecast-zone UGCs.
                for identifier, properties in bulletins.items():
                    alert = alerts.setdefault(identifier, {
                        key: properties.get(key) for key in (
                            "event", "headline", "senderName", "onset", "effective", "ends",
                            "expires", "description", "instruction"
                        )
                    })
                    alert.setdefault("zones", []).append(zone)
        if len(failed_zones) == len(zones):
            return {"status": "unavailable"}
        return {"status": "partial" if failed_zones else "online",
                "alerts": list(alerts.values()), "failedZones": failed_zones}


def parse_links(output):
    lines = output.strip().splitlines()
    if len(lines) < 2 or lines[0].split() != [
        "NODE", "PEER", "RECONNECTS", "DIRECTION", "CONNECT", "TIME", "CONNECT", "STATE"
    ] or any(set(column) != {"-"} for column in lines[1].split()):
        raise ValueError("Unexpected link table")
    links = []
    for line in lines[2:]:
        match = re.fullmatch(r"(\S+)\s+(.+?)\s+(\d+)\s+(IN|OUT)\s+(\d+:\d{2}:\d{2}:\d+)\s+(ESTABLISHED|CONNECTING)", line.strip())
        if not match:
            raise ValueError("Unexpected link row")
        node, _, reconnects, direction, duration, status = match.groups()
        links.append(dict(node=node, reconnects=int(reconnects), direction=direction, duration=duration, status=status))
    return links


def node_status(node, sudo_lstats=False):
    if node is None:
        return dict(status="disabled")
    try:
        binary = which("asterisk") or "/usr/sbin/asterisk"
        command = [binary, "-rx", f"rpt lstats {node}"]
        if sudo_lstats:
            command = ["/usr/bin/sudo", "-n", "/usr/sbin/asterisk", *command[1:]]
        result = subprocess.run(command, capture_output=True, text=True, timeout=3, check=True)
        return dict(status="online", node=node, links=parse_links(result.stdout))
    except (OSError, subprocess.SubprocessError, ValueError):
        return dict(status="unavailable", node=node)


def ami_request(username, secret, fields):
    def request(connection, reader, fields):
        message = "".join(f"{key}: {value}\r\n" for key, value in fields.items()) + "\r\n"
        connection.sendall(message.encode("utf-8"))
        response = []
        for _ in range(4096):
            line = reader.readline(4096)
            if not line or len(line) == 4096:
                raise ValueError("Incomplete AMI response")
            if line == b"\r\n":
                if "Response: Success" not in response:
                    raise ValueError("AMI request failed")
                return response
            response.append(line.decode("utf-8").rstrip("\r\n"))
        raise ValueError("AMI response too large")

    with socket.create_connection(("127.0.0.1", 5038), timeout=1) as connection:
        with connection.makefile("rb") as reader:
            if not reader.readline(4096).startswith(b"Asterisk Call Manager/"):
                raise ValueError("Unexpected AMI banner")
            request(connection, reader, {"Action":"Login","Username":username,"Secret":secret,"Events":"off"})
            return request(connection, reader, fields)


def receive_activity(node, username, secret):
    response = ami_request(username, secret, {"Action":"RptStatus","Command":"SawStat","Node":node})
    if f"Node: {node}" not in response:
        raise ValueError("Unexpected AMI node")
    active = []
    for line in response:
        if line.startswith("Conn: "):
            peer, keyed, _, _ = line[6:].split()
            if keyed == "1":
                active.append(peer)
    return active


def radio_keying(node, username, secret):
    response = ami_request(username, secret, {"Action":"RptStatus","Command":"XStat","Node":node})
    if f"Node: {node}" not in response:
        raise ValueError("Unexpected AMI node")
    variables = {}
    for line in response:
        if line.startswith("Var: "):
            name, _, value = line[5:].partition("=")
            variables[name] = value
    keyed = {"0": False, "1": True}
    return dict(tx=keyed.get(variables.get("RPT_TXKEYED")),
                cos=keyed.get(variables.get("RPT_RXKEYED")))


LINK_COMMANDS = {"disconnect": 1, "monitor": 2, "transceive": 3, "local-monitor": 8, "permanent-monitor": 12,
                 "permanent-transceive": 13, "permanent-local-monitor": 18, "disconnect-permanent": 11}


def change_link(options, peer, action):
    def current_links():
        snapshot = node_status(options.node, options.sudo_lstats)
        if snapshot["status"] != "online":
            raise ValueError("Link status unavailable")
        return {link["node"]: link["status"] for link in snapshot["links"]}

    before = current_links()
    if action == "disconnect" and peer not in before:
        return {"status": "confirmed", "message": "Node is already disconnected."}
    if not action.startswith("disconnect") and peer in before:
        return {"status": "conflict", "message": "Disconnect the existing link before choosing a connection mode."}
    command = f"rpt cmd {options.node} ilink {LINK_COMMANDS[action]} {peer}"
    ami_request(options.ami_user, options.ami_secret, {"Action": "Command", "Command": command})
    for _ in range(8):
        time.sleep(0.5)
        try:
            links = current_links()
        except ValueError:
            continue
        confirmed = peer not in links if action.startswith("disconnect") else links.get(peer) == "ESTABLISHED"
        if confirmed:
            return {"status": "confirmed", "message": f"Node {peer} is " + ("disconnected." if action.startswith("disconnect") else "established.")}
    return {"status": "pending", "message": "Command sent. Asterisk has not confirmed the requested link state yet."}


NEWS_FEEDS = {
    "abc": ("ABC News", "https://abcnews.com/abcnews/topstories"),
    "abc-us": ("ABC News U.S.", "https://abcnews.com/abcnews/usheadlines"),
    "kjrh": ("KJRH Tulsa", "https://www.kjrh.com/news/local-news.rss"),
    "kwgs": ("Public Radio Tulsa", "https://www.publicradiotulsa.org/index.rss"),
    "kosu": ("KOSU Oklahoma", "https://www.kosu.org/index.rss"),
}


class NewsFeeds:
    def __init__(self):
        self.cache = {}
        self.lock = Lock()

    def headlines(self, source):
        name, url = NEWS_FEEDS[source]
        with self.lock:
            expiry, result = self.cache.get(source, (0, {}))
            if expiry > time.monotonic():
                return result
            try:
                with urlopen(url, timeout=5) as response:
                    body = response.read(1024 * 1024 + 1)
                if len(body) > 1024 * 1024 or re.search(rb"<!DOCTYPE|<!ENTITY", body, re.I):
                    raise ValueError("Unexpected news feed")
                root = ElementTree.fromstring(body)
                if root.tag != "rss":
                    raise ValueError("Expected RSS")
                headlines = []
                for item in root.findall("./channel/item")[:20]:
                    title = " ".join(html.unescape(item.findtext("title", "")).split())[:240]
                    tags = [tag.text or "" for tag in item.findall("category")]
                    breaking = bool(re.match(r"^breaking(?: news)?\s*[:—–-]", title, re.I)) or any(
                        tag.strip().lower() in {"breaking", "breaking news"} for tag in tags
                    )
                    if title:
                        href = ""
                        link = item.findtext("link", "").strip()
                        if link:
                            try:
                                candidate = urljoin(url, link)
                                parsed = urlsplit(candidate)
                                if parsed.scheme in {"https", "http"} and parsed.hostname and not parsed.username:
                                    href = candidate
                            except ValueError:
                                pass
                        headlines.append({"title":title, "breaking":breaking, "url":href})
                result = dict(status="online", source=name, headlines=headlines)
            except (OSError, ValueError, ElementTree.ParseError):
                result = dict(status="unavailable", source=name, headlines=[])
            self.cache[source] = (time.monotonic() + (180 if result["status"] == "online" else 45), result)
            return result


MAP_FEED = "https://stats.allstarlink.org/api/stats/mapData"


def inside_ring(longitude, latitude, ring):
    inside = False
    previous_x, previous_y = ring[-1]
    for x, y in ring:
        if (y > latitude) != (previous_y > latitude):
            crossing = x + (previous_x - x) * (latitude - y) / (previous_y - y)
            if longitude < crossing:
                inside = not inside
        previous_x, previous_y = x, y
    return inside


def country_at(latitude, longitude, countries, codes):
    for feature in countries:
        code = codes.get(feature.get("id"))
        if not code:
            continue
        geometry = feature["geometry"]
        polygons = geometry["coordinates"]
        if geometry["type"] == "Polygon":
            polygons = [polygons]
        for outline, *holes in polygons:
            if inside_ring(longitude, latitude, outline) and not any(
                inside_ring(longitude, latitude, ring) for ring in holes
            ):
                return code
    return None


class StationDirectory:
    def __init__(self):
        self.locations = {}
        self.stations = {}
        assets = Path(__file__).resolve().parent / "dist"
        self.countries = json.loads((assets / "countries.json").read_text(encoding="utf-8"))["features"]
        self.country_codes = json.loads((assets / "country-codes.json").read_text(encoding="utf-8"))
        self.refresh_at = 0
        self.status = "unavailable"
        self.lock = Lock()

    def lookup(self, nodes):
        with self.lock:
            if time.monotonic() >= self.refresh_at:
                try:
                    with urlopen(MAP_FEED, timeout=5) as response:
                        limit = 8 * 1024 * 1024
                        body = response.read(limit + 1)
                    if len(body) > limit:
                        raise ValueError("Map feed too large")
                    locations = {}
                    stations = {}
                    for line in body.decode("utf-8-sig", errors="replace").splitlines():
                        fields = line.split("\t")
                        if len(fields) < 4 or not re.fullmatch(r"[0-9]{3,10}", fields[0].strip()):
                            continue
                        node = fields[0].strip()
                        stations[node] = dict(callsign=fields[1].strip()[:40],
                                              location=fields[4].strip()[:160] if len(fields) > 4 else "",
                                              description=fields[5].strip()[:160] if len(fields) > 5 else "")
                        try:
                            lat, lon = map(float, fields[2:4])
                        except ValueError:
                            continue
                        if -85 <= lat <= 85 and -180 <= lon <= 180 and (lat, lon) != (0, 0):
                            locations[fields[0].strip()] = [lat, lon]
                    if not locations:
                        raise ValueError("No usable map locations")
                    self.locations = locations
                    self.stations = stations
                    self.status = "online"
                    self.refresh_at = time.monotonic() + 900
                except (OSError, ValueError):
                    self.status = "cached" if self.locations else "unavailable"
                    self.refresh_at = time.monotonic() + 60
            for node in nodes:
                station = self.stations.get(node)
                if station is not None and "country" not in station:
                    coordinates = self.locations.get(node)
                    station["country"] = country_at(*coordinates, self.countries, self.country_codes) if coordinates else None
            return {"status":self.status,
                    "locations":{node:self.locations[node] for node in nodes if node in self.locations},
                    "stations":{node:self.stations[node] for node in nodes if node in self.stations}}


SYSTEM_ACTIONS = {
    "start": ["/usr/bin/systemctl", "--no-ask-password", "start", "asterisk.service"],
    "stop": ["/usr/bin/systemctl", "--no-ask-password", "stop", "asterisk.service"],
    "restart": ["/usr/bin/systemctl", "--no-ask-password", "restart", "asterisk.service"],
    "reboot": ["/usr/bin/systemctl", "--no-ask-password", "reboot"],
}
LOCAL_REPORTS = {
    "cpu": ["/usr/bin/uptime"],
    "linux": ["/usr/bin/journalctl", "-n", "80", "--no-pager"],
    "connection-log": ["/usr/bin/tail", "-n", "80", "/var/log/asterisk/connectlog"],
    "asterisk": ["/usr/bin/journalctl", "-u", "asterisk.service", "-n", "80", "--no-pager"],
    "web-access": ["/usr/bin/tail", "-n", "80", "/var/log/apache2/access.log"],
    "web-error": ["/usr/bin/tail", "-n", "80", "/var/log/apache2/error.log"],
}
REPEATER_REPORTS = {"rpt-stats": "stats", "connections": "lstats", "topology": "nodes"}
STATION_COMMANDS = {"identify": "status 11", "time": "status 12"}


CONFIG_FILES = {name: Path("/etc/asterisk") / name for name in ("rpt.conf", "iax.conf", "extensions.conf")}
CONFIG_LIMIT = 128 * 1024


def read_config_file(path):
    if path.is_symlink() or not S_ISREG(path.stat().st_mode):
        raise ValueError("Select an installed regular configuration file.")
    with path.open("rb") as stream:
        content = stream.read(CONFIG_LIMIT + 1)
        metadata = fstat(stream.fileno())
    if len(content) > CONFIG_LIMIT:
        raise ValueError("Configuration file exceeds the editor size limit.")
    return content, metadata


def save_config_file(path, text, revision):
    content = text.encode("utf-8")
    if not content or len(content) > CONFIG_LIMIT or "\0" in text:
        raise ValueError("Enter a nonempty configuration within the editor size limit.")
    original, metadata = read_config_file(path)
    if hashlib.sha256(original).hexdigest() != revision:
        raise ValueError("The file changed since it was opened. Reopen it before saving.")
    if metadata.st_uid != geteuid():
        raise ValueError("The Crusader service account must own this file to save it.")
    with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.backup-", delete=False) as backup:
        backup.write(original)
        backup.flush()
        fsync(backup.fileno())
    pending = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as stream:
            pending = Path(stream.name)
            if fstat(stream.fileno()).st_gid != metadata.st_gid:
                raise ValueError("Saving would change the file's group.")
            stream.write(content)
            fchmod(stream.fileno(), metadata.st_mode & 0o777)
            stream.flush()
            fsync(stream.fileno())
        if path.is_symlink() or path.stat().st_mtime_ns != metadata.st_mtime_ns:
            raise ValueError("The file changed while saving. Reopen it before retrying.")
        replace(pending, path)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)
    return dict(message=f"Saved. Backup: {Path(backup.name).name}", revision=hashlib.sha256(content).hexdigest())


def run_local_report(command):
    result = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=8, check=True)
    return result.stdout[-24000:]


def station_action(options, action, digits):
    if action in SYSTEM_ACTIONS:
        run_local_report(SYSTEM_ACTIONS[action])
        return "System command accepted."
    if not options.ami_user or not options.node:
        raise ValueError("Configure the local node and AMI account first.")
    if action == "reload":
        commands = ["iax2 reload", "module reload app_rpt.so", "dialplan reload"]
    elif action == "dtmf":
        commands = [f"rpt fun {options.node} {digits}"]
    else:
        commands = [f"rpt cmd {options.node} {STATION_COMMANDS[action]}"]
    for command in commands:
        lines = ami_request(options.ami_user, options.ami_secret, {"Action":"Command","Command":command})
        if any(re.search(r"No such command|Command failed|Unable to", line, re.I) for line in lines):
            raise ValueError("Asterisk rejected a command.")
    return "Command sent to Asterisk."


ROLES = {"Administrator", "Sysop", "Observer"}
SESSION_SECONDS = 28800
LOGIN_MAX_CONCURRENT = 2
LOGIN_MAX_DELAY = 30
LOGIN_FAILURE_WINDOW = 300
LOGIN_SOURCE_LIMIT = 1024
LOGIN_MAX_PENDING = 8
LOGIN_SLOT_WAIT = 2
LOGGER = logging.getLogger(__name__)


def password_hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600_000)


class Accounts:
    def __init__(self, path):
        self.path = path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.touch(mode=0o600, exist_ok=True)
        self.lock = Lock()
        self.sessions = {}
        self.login_failures = OrderedDict()
        self.login_slots = BoundedSemaphore(LOGIN_MAX_CONCURRENT)
        self.login_in_progress = set()
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS users (name TEXT PRIMARY KEY, role TEXT, salt BLOB, digest BLOB)")
            db.execute("CREATE TABLE IF NOT EXISTS logo (id INTEGER PRIMARY KEY, image BLOB)")
            db.execute("CREATE TABLE IF NOT EXISTS landing (key TEXT PRIMARY KEY, value BLOB)")

    def connect(self):
        return sqlite3.connect(self.path)

    def users(self):
        with self.connect() as db:
            return [dict(name=name, role=role) for name, role in db.execute("SELECT name, role FROM users ORDER BY name")]

    def save(self, name, password, role):
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", name)
                or not isinstance(password, str) or not 12 <= len(password) <= 128
                or not isinstance(role, str) or role not in ROLES):
            raise ValueError("Use a valid username, role, and password of 12–128 characters.")
        salt = secrets.token_bytes(16)
        digest = password_hash(password, salt)
        with self.lock, self.connect() as db:
            db.execute("INSERT OR REPLACE INTO users VALUES (?, ?, ?, ?)", (name, role, salt, digest))
            self.sessions = {token: session for token, session in self.sessions.items() if session[0] != name}

    def login(self, name, password, source="127.0.0.1"):
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", name)
                or not isinstance(password, str) or len(password) > 128):
            return None
        with self.lock:
            if source in self.login_in_progress or len(self.login_in_progress) >= LOGIN_MAX_PENDING:
                return None
            attempts = self.login_failures
            now = time.monotonic()
            while attempts and next(iter(attempts.values()))[2] <= now:
                attempts.popitem(last=False)
            failures, retry_at, _ = attempts.get(source, (0, 0, 0))
            if now < retry_at:
                return None
            self.login_in_progress.add(source)

        acquired = False
        try:
            acquired = self.login_slots.acquire(timeout=LOGIN_SLOT_WAIT)
            if not acquired:
                return None
            with self.connect() as db:
                row = db.execute("SELECT role, salt, digest FROM users WHERE name=?", (name,)).fetchone()
            role, salt, digest = row or (None, bytes(16), bytes(32))
            try:
                matches = hmac.compare_digest(password_hash(password, salt), digest)
            except UnicodeError:
                matches = False
            with self.lock, self.connect() as db:
                # A password or role change during hashing must invalidate this attempt.
                current = db.execute("SELECT role, salt, digest FROM users WHERE name=?", (name,)).fetchone()
                if current != row:
                    return None
                now = time.monotonic()
                if not matches or not role:
                    delay = min(2 ** failures, LOGIN_MAX_DELAY)
                    attempts[source] = (min(failures + 1, 5), now + delay, now + LOGIN_FAILURE_WINDOW)
                    attempts.move_to_end(source)
                    if len(attempts) > LOGIN_SOURCE_LIMIT:
                        attempts.popitem(last=False)
                    LOGGER.warning("Failed Crusader sign-in for username %s from %s", name, source)
                    return None
                self.sessions = {token: session for token, session in self.sessions.items() if session[2] > now}
                token = secrets.token_urlsafe(32)
                self.sessions[token] = (name, role, now + SESSION_SECONDS)
                return token, dict(name=name, role=role)
        finally:
            with self.lock:
                self.login_in_progress.remove(source)
            if acquired:
                self.login_slots.release()

    def session(self, token):
        with self.lock:
            row = self.sessions.get(token)
            if row and row[2] > time.monotonic():
                return dict(name=row[0], role=row[1])
            self.sessions.pop(token, None)
            return None

    def logout(self, token):
        with self.lock:
            self.sessions.pop(token, None)

    def landing(self):
        with self.connect() as db:
            metadata = db.execute("SELECT value FROM landing WHERE key='settings'").fetchone()
            assets = [key for key, in db.execute("SELECT key FROM landing WHERE key<>'settings'")]
        return {**(json.loads(metadata[0]) if metadata else {"text": "", "font": "oxanium"}), "assets": assets}

    def landing_asset(self, key):
        with self.connect() as db:
            row = db.execute("SELECT value FROM landing WHERE key=?", (key,)).fetchone()
            return row[0] if row else None

    def save_landing(self, request):
        welcome, font = request["text"], request["font"]
        if not isinstance(welcome, str) or len(welcome) > 1200 or font not in ("oxanium", "system", "serif", "mono", "custom"):
            raise ValueError("Invalid landing page text or font.")
        assets = {}
        for key, limit in (("foreground", 2_000_000), ("background", 2_000_000), ("font", 2_000_000)):
            field = "fontFile" if key == "font" else key
            if field not in request:
                continue
            encoded = request[field]
            if encoded is None:
                assets[key] = None
                continue
            data = base64.b64decode(encoded, validate=True)
            if not 16 <= len(data) <= limit:
                raise ValueError(f"Invalid landing {key} file size.")
            if key == "foreground":
                valid = (len(data) >= 24 and data[:16] == b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR"
                         and struct.unpack(">II", data[16:24]) == (640, 640))
            elif key == "background":
                valid = data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9")
            else:
                valid = data[:4] in (b"wOFF", b"wOF2", b"OTTO", b"\x00\x01\x00\x00")
            if not valid:
                raise ValueError(f"Invalid landing {key} file format.")
            assets[key] = data
        with self.connect() as db:
            for key, data in assets.items():
                if data is None:
                    db.execute("DELETE FROM landing WHERE key=?", (key,))
                else:
                    db.execute("INSERT OR REPLACE INTO landing VALUES (?, ?)", (key, data))
            if font == "custom" and not db.execute("SELECT 1 FROM landing WHERE key='font'").fetchone():
                raise ValueError("Upload a custom font or select a built-in font.")
            db.execute("INSERT OR REPLACE INTO landing VALUES ('settings', ?)", (json.dumps({"text":welcome, "font":font}),))

    def logo(self):
        with self.connect() as db:
            row = db.execute("SELECT image FROM logo WHERE id=1").fetchone()
            return row[0] if row else None

    def save_logo(self, encoded):
        with self.connect() as db:
            if encoded is None:
                db.execute("DELETE FROM logo WHERE id=1")
                return
            data = base64.b64decode(encoded, validate=True)
            if (not 24 <= len(data) <= 300000 or data[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR"
                    or struct.unpack(">II", data[16:24]) != (256, 256)):
                raise ValueError("Logo must be a 256 × 256 PNG no larger than 300 KB.")
            db.execute("INSERT OR REPLACE INTO logo VALUES (1, ?)", (data,))


def link_modes(lines):
    modes = {"T":"Transceive", "R":"Monitor", "C":"Connecting"}
    return {item[1:]: modes[item[0]] for line in lines if line.startswith("LinkedNodes:")
            for item in line.partition(":")[2].replace(",", " ").split() if len(item) > 1 and item[0] in modes}


WEATHER_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError)


class CurrentWeather:
    def __init__(self, path):
        self.key = ""
        try:
            with path.open(encoding="ascii") as stream:
                info = fstat(stream.fileno())
                if info.st_uid == geteuid() and not info.st_mode & 0o077:
                    key = stream.read(130).strip()
                    if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key):
                        self.key = key
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            LOGGER.warning("Could not read the WeatherAPI credential file.")
        self.lock = Lock()
        self.cache = OrderedDict()

    @staticmethod
    def read_json(request, timeout, limit):
        with urlopen(request, timeout=timeout) as response:
            raw = response.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("Weather response exceeds size limit")
        return json.loads(raw)

    @staticmethod
    def wind_direction(degrees):
        compass = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")
        if isinstance(degrees, (int, float)) and math.isfinite(degrees):
            return compass[int((degrees + 22.5) // 45) % 8]
        return None

    @classmethod
    def fetch_nws(cls, point):
        headers = {
            "User-Agent": "Crusader Comm/Link (https://github.com/KD5FMU/Crusader-Comm-Link-Dashboard)",
            "Accept": "application/geo+json",
        }
        base = "https://api.weather.gov"
        stations = cls.read_json(Request(f"{base}/points/{point}/stations", headers=headers),
                                 timeout=3, limit=1024 * 1024)
        for station in stations["features"][:2]:
            try:
                station_id = station["properties"]["stationIdentifier"]
                if not re.fullmatch(r"[A-Z0-9]{3,12}", station_id):
                    continue
                url = f"{base}/stations/{station_id}/observations/latest"
                observation = cls.read_json(Request(url, headers=headers), timeout=2,
                                            limit=64 * 1024)["properties"]
                observed_at = datetime.fromisoformat(observation["timestamp"])
                age = (datetime.now(timezone.utc) - observed_at).total_seconds()
                if not -300 <= age <= 7200:
                    continue
                temperature = cls.observation_value(observation, "temperature", "wmoUnit:degC")
                if temperature is None:
                    continue
                wind = cls.observation_value(observation, "windSpeed", "wmoUnit:km_h-1")
                degrees = cls.observation_value(observation, "windDirection", "wmoUnit:degree_(angle)")
                return {
                    "provider": "National Weather Service",
                    "description": observation.get("textDescription"),
                    "temperatureC": temperature, "temperatureF": round(temperature * 1.8 + 32, 1),
                    "windKph": wind, "windMph": round(wind / 1.609344, 1) if wind is not None else None,
                    "windDirection": cls.wind_direction(degrees),
                    "humidity": cls.observation_value(observation, "relativeHumidity", "wmoUnit:percent"),
                }
            except WEATHER_ERRORS:
                continue
        raise ValueError("No recent NWS temperature observation")

    @staticmethod
    def observation_value(observation, field, unit):
        measurement = observation.get(field)
        if isinstance(measurement, dict) and measurement.get("unitCode") == unit:
            value = measurement.get("value")
            if isinstance(value, (int, float)) and math.isfinite(value):
                return value
        return None

    def fetch(self, point):
        if self.key:
            return self.fetch_primary(point)
        try:
            return self.fetch_primary(point)
        except WEATHER_ERRORS:
            return self.fetch_nws(point)

    def fetch_primary(self, point):
        if self.key:
            url = "https://api.weatherapi.com/v1/current.json?" + urlencode(
                {"key": self.key, "q": point, "aqi": "no"})
        else:
            lat, lon = point.split(",")
            url = "https://api.open-meteo.com/v1/forecast?" + urlencode({
                "latitude": lat, "longitude": lon,
                "current": "temperature_2m,weather_code,relative_humidity_2m,wind_speed_10m,wind_direction_10m",
            })
        current = self.read_json(url, timeout=4, limit=64 * 1024)["current"]
        if self.key:
            return {
                "provider": "WeatherAPI.com", "description": current["condition"]["text"],
                "temperatureC": current["temp_c"], "temperatureF": current["temp_f"],
                "windKph": current["wind_kph"], "windMph": current["wind_mph"],
                "windDirection": current["wind_dir"], "humidity": current["humidity"],
            }

        temperature = current["temperature_2m"]
        if not isinstance(temperature, (int, float)) or not math.isfinite(temperature):
            raise ValueError("Missing temperature")
        wind = current.get("wind_speed_10m")
        degrees = current.get("wind_direction_10m")
        return {
            "provider": "Open-Meteo", "weatherCode": current.get("weather_code"),
            "temperatureC": temperature, "temperatureF": round(temperature * 1.8 + 32, 1),
            "windKph": wind, "windMph": round(wind / 1.609344, 1) if isinstance(wind, (int, float)) else None,
            "windDirection": self.wind_direction(degrees),
            "humidity": current.get("relative_humidity_2m"),
        }

    def current(self, query):
        params = parse_qs(query)
        try:
            lat, lon = (float(params[name][0]) for name in ("lat", "lon"))
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                raise ValueError
        except (KeyError, ValueError):
            return {"message": "Invalid weather coordinates."}, 400

        point = f"{lat + 0.0:.3f},{lon + 0.0:.3f}"
        with self.lock:
            now = time.monotonic()
            retry_at, fetched_at, payload, stale = self.cache.get(point, (0, 0, None, False))
            if point in self.cache:
                self.cache.move_to_end(point)
            if now >= retry_at:
                try:
                    payload = self.fetch(point)
                    fetched_at = time.monotonic()
                    stale = False
                except WEATHER_ERRORS:
                    stale = True
                now = time.monotonic()
                delay = (30 if stale else 300) if self.key else uniform(12 * 60, 18 * 60)
                self.cache[point] = (now + delay, fetched_at, payload, stale)
                if len(self.cache) > 128:
                    self.cache.popitem(last=False)
            if payload is not None and now - fetched_at < 3600:
                return {**payload, "stale": stale}, 200
            provider = "WeatherAPI.com" if self.key else "Open-Meteo and NWS"
            return {"message": f"{provider} conditions are unavailable."}, 502


class AircraftFeed:
    def __init__(self):
        self.lock = Lock()
        self.next_fetch = 0
        self.area = None
        self.aircraft = None

    def nearby(self, query):
        try:
            params = parse_qs(query)
            lat, lon = (float(params[key][0]) for key in ("lat", "lon"))
            radius = int(params["radius"][0])
            if not (-90 <= lat <= 90 and -180 <= lon <= 180 and 1 <= radius <= 250):
                raise ValueError
        except (KeyError, ValueError):
            return {"message":"Invalid aircraft search area."}, 400

        area = f"{lat:.3f}/{lon:.3f}/{radius}"
        with self.lock:
            now = time.monotonic()
            if now < self.next_fetch:
                if self.area == area and self.aircraft is not None:
                    return {"ac":self.aircraft}, 200
                return {"message":"Waiting for the next adsb.lol refresh.",
                        "retryAfter":math.ceil(self.next_fetch - now)}, 429

            self.next_fetch = now + 60
            self.area = None
            self.aircraft = None
            try:
                with urlopen("https://api.adsb.lol/v2/point/" + area, timeout=5) as response:
                    raw = response.read(2_000_001)
                if len(raw) > 2_000_000:
                    raise ValueError
                aircraft = json.loads(raw)["ac"]
                if not isinstance(aircraft, list):
                    raise ValueError
            except HTTPError as error:
                if error.code == 429:
                    retry = error.headers.get("Retry-After", "")
                    seconds = int(retry) if re.fullmatch(r"[0-9]{1,6}", retry) else 900
                    self.next_fetch = time.monotonic() + max(60, seconds)
                    return {"message":"adsb.lol request limit reached.",
                            "retryAfter":max(60, seconds)}, 429
                return {"message":"adsb.lol feed unavailable."}, 502
            except (OSError, ValueError, KeyError, TypeError):
                return {"message":"adsb.lol feed unavailable."}, 502

            fields = ("lat", "lon", "flight", "hex", "track", "alt_baro")
            self.aircraft = [{key:plane[key] for key in fields if key in plane}
                             for plane in aircraft if isinstance(plane, dict)]
            self.area = area
            return {"ac":self.aircraft}, 200


def station_shortcuts(https_origin):
    if not https_origin:
        host = socket.gethostname()
        if not re.fullmatch(r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*", host):
            return []
        https_origin = "https://" + (host if "." in host else host + ".local")
    shortcuts = [
        {"label": "ASL Cockpit", "url": https_origin + ":9090/"},
        {"label": "ASL Web UI", "url": https_origin + "/asl-web-ui/"},
    ]
    optional = [
        ("Supermon", "/supermon/", ("/var/www/html/supermon/index.php", "/usr/share/supermon/index.php")),
        ("DVSwitch", "/dvswitch/", ("/usr/share/dvswitch/index.php", "/var/www/html/dvswitch/index.php")),
    ]
    for label, route, files in optional:
        if any(Path(file).is_file() for file in files):
            shortcuts.append({"label": label, "url": https_origin + route})
    return shortcuts


TWINGATE_PORT = 8444


class TwingateServer(ThreadingHTTPServer):
    def __init__(self, settings, handler, *, listen=True):
        host = settings["hostname"].lower()
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+", host) or host.endswith(".local"):
            raise ValueError("Use a DNS hostname matching your HTTPS certificate, outside .local.")
        bind = IPv4Address(settings["bind"])
        connector = IPv4Address(settings["connector"])
        lan_networks = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
        for address in (bind, connector):
            if not any(address in network for network in lan_networks):
                raise ValueError("Use private LAN IPv4 addresses for the node and Connector.")
        self.origin = f"https://{host}:{TWINGATE_PORT}"
        self.connector = str(connector)
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.minimum_version = ssl.TLSVersion.TLSv1_2
        self.tls.load_cert_chain(settings["certificate"], settings["key"], password=lambda: "")
        super().__init__((str(bind), TWINGATE_PORT), handler, bind_and_activate=listen)

    def verify_request(self, request, client_address):
        return client_address[0] == self.connector

    def finish_request(self, request, client_address):
        request.settimeout(10)
        try:
            connection = self.tls.wrap_socket(request, server_side=True)
        except OSError:
            return
        with connection:
            super().finish_request(connection, client_address)


# The script hash permits only the inline session-pending bootstrap in index.html.
CONTENT_SECURITY_POLICY = (
    "default-src 'none'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'; "
    "script-src 'self' 'sha256-YLRxI5tSccIexq+Tced507eDExAswuiGvDg9akkUWDA='; "
    "style-src 'self' 'unsafe-inline'; font-src 'self'; "
    "img-src 'self' data: https://mesonet.agron.iastate.edu "
    "https://tilecache.rainviewer.com https://mapservices.weather.noaa.gov; "
    "connect-src 'self' https://api.zippopotam.us https://api.open-meteo.com "
    "https://api.weather.gov https://api.rainviewer.com"
)


class ConsoleHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, options, **kwargs):
        self.options = options
        super().__init__(*args, **kwargs)

    def setup(self):
        if self.request.gettimeout() is None:
            self.request.settimeout(30)
        super().setup()

    def list_directory(self, path):
        self.send_error(404)
        return None

    def end_headers(self):
        self.send_header("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def prepare_route(self):
        if "\0" in unquote(self.path.partition("?")[0]):
            return False
        if isinstance(self.server, TwingateServer):
            self.route_origin = self.server.origin
            self.mount = "/crusader"
            if (self.headers.get("Host", "").lower() != self.route_origin.removeprefix("https://")
                    or not self.path.startswith(self.mount + "/")):
                return False
            self.path = self.path[len(self.mount):]
            # Keep traversal and directory listings outside the remote surface.
            path = urlsplit(self.path).path
            segments = unquote(path).split("/")
            return not any(part in {".", ".."} for part in segments) and (
                path == "/" or path.startswith("/api/") or Path(self.translate_path(path)).is_file()
            )
        self.mount = ""
        self.route_origin = self.options.https_origin
        forwarded_host = self.headers.get("X-Forwarded-Host", "")
        self.tailscale_request = bool(self.options.tailscale_origin and
                                      "https://" + forwarded_host == self.options.tailscale_origin)
        if self.tailscale_request:
            if (self.headers.get("X-Forwarded-Proto") != "https" or
                    not self.headers.get("Tailscale-User-Login") or
                    self.options.tailscale_disabled.exists() or
                    not self.path.startswith("/crusader/")):
                return False
            self.route_origin = self.options.tailscale_origin
        if self.path.startswith("/crusader/") and self.route_origin:
            self.mount = "/crusader"
            self.path = self.path[len(self.mount):]
        return not self.path.startswith("/crusader/")

    def do_HEAD(self):
        if not self.prepare_route():
            self.send_error(404)
            return
        super().do_HEAD()

    def session_cookie(self, value, max_age):
        secure = "; Secure" if self.mount else ""
        return (f"crusader_session={value}; Path={self.mount}/; HttpOnly; "
                f"SameSite=Strict; Max-Age={max_age}{secure}")

    def token(self):
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
            return cookie["crusader_session"].value if "crusader_session" in cookie else ""
        except CookieError:
            return ""

    def read_json(self, limit):
        length = int(self.headers.get("Content-Length", "0"))
        if self.headers.get_content_type() != "application/json" or not 0 < length <= limit:
            raise ValueError("Invalid request body.")
        self.connection.settimeout(3)
        data = json.loads(self.rfile.read(length))
        if not isinstance(data, dict):
            raise ValueError("Invalid request body.")
        return data

    def request_node(self, url):
        selected = parse_qs(url.query, keep_blank_values=True).get("source")
        if selected is None:
            return self.options.node
        if len(selected) != 1 or selected[0] not in self.options.local_nodes:
            raise ValueError("Control node is not configured.")
        return selected[0]

    def do_GET(self):
        if not self.prepare_route():
            self.send_error(404)
            return
        url = urlsplit(self.path)
        path = url.path
        account = self.options.accounts.session(self.token())
        if path in {"/", "/index.html"} and self.options.node and "live" not in parse_qs(url.query):
            self.send_response(303)
            self.send_header("Location", self.mount + "/?live=1")
            self.end_headers()
            return
        if path == "/api/session":
            session = {"account":account, "logo":bool(self.options.accounts.logo()),
                       "landing":self.options.accounts.landing()}
            if account:
                session.update(defaultNode=self.options.node, localNodes=[
                    {"id": node, "private": node in self.options.private_node}
                    for node in self.options.local_nodes
                ])
                session.update(version=self.options.version, stationShortcuts=station_shortcuts(self.options.https_origin))
            self.send_json(session)
            return
        landing_types = {"/api/landing/foreground":"image/png", "/api/landing/background":"image/jpeg",
                         "/api/landing/font":"application/octet-stream"}
        if path in landing_types:
            asset = self.options.accounts.landing_asset(path.rsplit("/", 1)[1])
            if asset is None:
                self.send_error(404)
                return
            self.send_asset(asset, landing_types[path])
            return
        if path == "/api/logo":
            logo = self.options.accounts.logo()
            if logo is None:
                self.send_error(404)
                return
            self.send_asset(logo, "image/png")
            return
        if path.startswith("/api/") and not account:
            self.send_json({"message":"Sign in to continue."}, 401)
            return
        if path == "/api/remote-access":
            if account["role"] != "Administrator":
                self.send_json({"message":"Administrator access required."}, 403)
                return
            origin = self.options.tailscale_origin
            self.send_json({"url":origin + "/crusader/" if origin else "",
                            "enabled":bool(origin and not self.options.tailscale_disabled.exists())})
            return
        if path == "/api/users":
            self.send_json({"users":self.options.accounts.users()} if account["role"] == "Administrator" else {"message":"Administrator access required."}, 200 if account["role"] == "Administrator" else 403)
            return
        if path == "/api/current-weather":
            payload, status = self.options.current_weather.current(url.query)
            self.send_json(payload, status)
            return
        if path == "/api/aircraft":
            payload, status = self.options.aircraft_feed.nearby(url.query)
            self.send_json(payload, status)
            return
        if path == "/api/news":
            source = parse_qs(url.query).get("source", ["abc"])[0]
            if source not in NEWS_FEEDS:
                self.send_json({"message":"Unknown news source."}, 400)
                return
            self.send_json(self.options.news_feeds.headlines(source))
            return
        if path == "/api/asterisk-config":
            if account["role"] != "Administrator":
                self.send_json({"message":"Administrator access required."}, 403)
                return
            try:
                path = CONFIG_FILES[parse_qs(url.query).get("file", [""])[0]]
                content, _ = read_config_file(path)
                self.send_json({"text":content.decode("utf-8"), "revision":hashlib.sha256(content).hexdigest()})
            except (OSError, ValueError, KeyError):
                self.send_json({"message":"Configuration file unavailable to the Crusader service account."}, 400)
            return
        node = self.options.node
        if path in {"/api/node", "/api/activity", "/api/local-report"}:
            try:
                node = self.request_node(url)
            except ValueError as error:
                self.send_json({"message": str(error)}, 400)
                return
        if path == "/api/local-report":
            report = parse_qs(url.query).get("report", [""])[0]
            if (report in LOCAL_REPORTS.keys() - {"cpu"} or report == "database") and account["role"] != "Administrator":
                self.send_json({"message":"Administrator access required."}, 403)
                return
            try:
                if report in LOCAL_REPORTS:
                    output = run_local_report(LOCAL_REPORTS[report])
                    if report == "cpu":
                        output += "Logical CPUs: " + str(cpu_count() or "Unknown")
                        try:
                            temperature = int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000
                            output += f"\nThermal zone 0: {temperature:.1f} °C / {temperature * 1.8 + 32:.1f} °F"
                        except (OSError, ValueError):
                            pass
                elif report == "database" or (report in REPEATER_REPORTS and node):
                    cli = "database show" if report == "database" else f"rpt {REPEATER_REPORTS[report]} {node}"
                    command = ["/usr/sbin/asterisk", "-rx", cli]
                    if report == "connections" and self.options.sudo_lstats:
                        command = ["/usr/bin/sudo", "-n", *command]
                    elif self.options.ami_user:
                        lines = ami_request(self.options.ami_user, self.options.ami_secret,
                                            {"Action":"Command", "Command":command[-1]})
                        self.send_json({"output":"\n".join(line.removeprefix("Output: ") for line in lines if line.startswith("Output: ")) or "No report returned."})
                        return
                    output = run_local_report(command)
                else:
                    self.send_json({"message":"Report unavailable."}, 404)
                    return
                self.send_json({"output":output})
            except (OSError, ValueError, subprocess.SubprocessError):
                self.send_json({"message":"Report unavailable to the Crusader service account."}, 502)
            return
        if path == "/api/node":
            result = node_status(node, self.options.sudo_lstats)
            can_control = account["role"] in {"Administrator", "Sysop"}
            result["controlPeers"] = [peer for peer in self.options.control_peer if peer != node] if can_control else []
            result["freeEntry"] = can_control and self.options.control_any_peer
            if result["status"] == "online" and result["links"] and self.options.ami_user:
                try:
                    lines = ami_request(self.options.ami_user, self.options.ami_secret,
                                        {"Action":"RptStatus", "Command":"XStat", "Node":node})
                    modes = link_modes(lines)
                    for link in result["links"]:
                        link["mode"] = modes.get(link["node"])
                except (OSError, ValueError):
                    pass
        elif path == "/api/station-locations":
            query = parse_qs(url.query).get("nodes", [""])[0]
            nodes = query.split(",")
            if len(nodes) > 512 or any(not re.fullmatch(r"[0-9]{3,10}", node) for node in nodes):
                self.send_json({"message":"Invalid node list."}, 400)
                return
            result = self.options.station_directory.lookup([item for item in nodes if item not in self.options.private_node])
        elif path == "/api/activity":
            result = dict(status="disabled")
            if self.options.ami_user:
                try:
                    active = receive_activity(node, self.options.ami_user, self.options.ami_secret)
                    result = dict(status="online", active=active, node=node)
                except (OSError, ValueError):
                    result = dict(status="unavailable")
            if self.options.ami_user:
                try:
                    result.update(radio_keying(node, self.options.ami_user, self.options.ami_secret))
                except (OSError, ValueError):
                    pass
        elif path == "/api/skywarn-bulletins":
            result = self.options.skywarn_bulletins.active()
        elif path == "/api/skywarn":
            result = skywarn_status(self.options.config, self.options.warnings, self.options.max_age)
        else:
            super().do_GET()
            return
        self.send_json(result)

    def login_source(self):
        peer = ip_address(self.client_address[0])
        if (peer.is_loopback and self.mount and self.route_origin == self.options.https_origin
                and not getattr(self, "tailscale_request", False)
                and not isinstance(self.server, TwingateServer)):
            # The managed Apache proxy appends its client address after supplied values.
            forwarded = self.headers.get_all("X-Forwarded-For", [])
            if len(forwarded) == 1:
                try:
                    return str(ip_address(forwarded[0].rsplit(",", 1)[-1].strip()))
                except ValueError:
                    pass
        return str(peer)

    def drain_rejected_body(self):
        lengths = self.headers.get_all("Content-Length", [])
        if (len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,5}", lengths[0])
                or self.headers.get("Transfer-Encoding") is not None):
            return
        remaining = int(lengths[0])
        if remaining > 16 * 1024:
            return
        timeout = self.connection.gettimeout()
        deadline = time.monotonic() + 0.25
        try:
            while remaining:
                budget = deadline - time.monotonic()
                if budget <= 0:
                    break
                self.connection.settimeout(budget)
                chunk = self.rfile.read1(remaining)
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass
        finally:
            self.connection.settimeout(timeout)

    def do_POST(self):
        if not self.prepare_route():
            self.drain_rejected_body()
            self.send_error(404)
            return
        options = self.options
        origin = self.headers.get("Origin")
        allowed_origins = {self.route_origin} if self.mount else {
            f"http://127.0.0.1:{options.port}", f"http://localhost:{options.port}"
        }
        if origin not in allowed_origins:
            self.drain_rejected_body()
            self.send_json({"message": "Open the dashboard using its configured address."}, 403)
            return
        if self.path == "/api/login":
            try:
                request = self.read_json(2048)
                session = options.accounts.login(request.get("name"), request.get("password"),
                                                 self.login_source())
            except (OSError, ValueError):
                session = None
            if session is None:
                self.send_json({"message":"Sign-in failed. Check your credentials and try again."}, 401)
            else:
                token, account = session
                self.send_json({"account":account}, cookie=self.session_cookie(token, SESSION_SECONDS))
            return
        account = options.accounts.session(self.token())
        if not account:
            self.send_json({"message":"Sign in to continue."}, 401)
            return
        if self.path == "/api/logout":
            options.accounts.logout(self.token())
            self.send_json({}, cookie=self.session_cookie("", 0))
            return
        if self.path == "/api/remote-access":
            if account["role"] != "Administrator":
                self.send_json({"message":"Administrator access required."}, 403)
                return
            if not options.tailscale_origin:
                self.send_json({"message":"Set up Tailscale on the node first."}, 409)
                return
            try:
                enabled = self.read_json(128).get("enabled")
                if type(enabled) is not bool:
                    raise ValueError
                if enabled:
                    options.tailscale_disabled.unlink(missing_ok=True)
                else:
                    options.tailscale_disabled.touch(mode=0o600)
                self.send_json({"enabled":enabled})
            except ValueError:
                self.send_json({"message":"Invalid remote access request."}, 400)
            except OSError:
                self.send_json({"message":"Could not save remote access settings."}, 500)
            return
        if self.path in {"/api/users", "/api/logo", "/api/landing"}:
            if account["role"] != "Administrator":
                self.send_json({"message":"Administrator access required."}, 403)
                return
            try:
                request = self.read_json({"/api/logo":410000, "/api/landing":8_010_000}.get(self.path,2048))
                if self.path == "/api/logo":
                    options.accounts.save_logo(request["image"])
                elif self.path == "/api/landing":
                    options.accounts.save_landing(request)
                else:
                    if request["name"] == account["name"] and request["role"] != "Administrator":
                        raise ValueError("You cannot demote your own administrator account.")
                    options.accounts.save(request["name"], request["password"], request["role"])
                self.send_json({"message":"Saved."})
            except (OSError, KeyError, TypeError, ValueError) as error:
                self.send_json({"message":str(error) if isinstance(error, ValueError) else "Invalid request."}, 400)
            return
        if self.path == "/api/asterisk-config":
            if account["role"] != "Administrator":
                self.send_json({"message":"Administrator access required."}, 403)
                return
            try:
                payload = self.read_json(CONFIG_LIMIT * 6 + 1024)
                if not isinstance(payload["text"], str) or not isinstance(payload["revision"], str):
                    raise ValueError("Invalid configuration request.")
                with options.control_lock:
                    result = save_config_file(CONFIG_FILES[payload["file"]], payload["text"], payload["revision"])
                self.send_json(result)
            except (OSError, KeyError, TypeError):
                self.send_json({"message":"The file could not be saved with the current filesystem permissions."}, 400)
            except ValueError as error:
                self.send_json({"message":str(error)}, 400)
            return
        url = urlsplit(self.path)
        if url.path in {"/api/link", "/api/station-action"}:
            try:
                node = self.request_node(url)
            except ValueError as error:
                self.send_json({"message": str(error)}, 400)
                return
            options = copy(options)
            options.node = node
        if url.path == "/api/station-action":
            try:
                payload = self.read_json(512)
                action = payload["action"]
                digits = payload.get("digits", "")
                if not isinstance(action, str) or action not in {*SYSTEM_ACTIONS, *STATION_COMMANDS, "reload", "dtmf"}:
                    raise ValueError
                if action == "dtmf" and (not isinstance(digits, str) or not re.fullmatch(r"[0-9*#A-D]{1,16}", digits)):
                    raise ValueError
            except (OSError, ValueError, KeyError, TypeError):
                self.send_json({"message":"Invalid station command."}, 400)
                return
            roles = {"Administrator", "Sysop"} if action in {*STATION_COMMANDS, "dtmf"} else {"Administrator"}
            if account["role"] not in roles:
                self.send_json({"message":"This action requires a higher access level."}, 403)
                return
            if not options.control_lock.acquire(blocking=False):
                self.send_json({"message":"Another station action is running."}, 409)
                return
            try:
                self.send_json({"message":station_action(options, action, digits)})
            except (OSError, subprocess.SubprocessError, ValueError):
                self.send_json({"message":"Command could not be confirmed. Check Asterisk or the service account permissions before retrying."}, 502)
            finally:
                options.control_lock.release()
            return
        if url.path != "/api/link" or not (options.control_peer or options.control_any_peer):
            self.send_json({"message": "Link controls are disabled."}, 404)
            return
        if account["role"] not in {"Administrator", "Sysop"}:
            self.send_json({"message": "Operator access required."}, 403)
            return
        try:
            request = self.read_json(512)
            peer = request["peer"]
            action = request["action"]
            if (not isinstance(peer, str) or not re.fullmatch(r"[1-9][0-9]{2,9}", peer)
                    or peer == options.node or (not options.control_any_peer and peer not in options.control_peer)
                    or not isinstance(action, str) or action not in LINK_COMMANDS):
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError):
            self.send_json({"message": "Invalid link request."}, 400)
            return
        if not options.control_lock.acquire(blocking=False):
            self.send_json({"message": "Another link command is in progress."}, 409)
            return
        try:
            result = change_link(options, peer, action)
            self.send_json(result, 409 if result["status"] == "conflict" else 200)
        except (OSError, ValueError):
            self.send_json({"message": "Could not confirm the command. Check Station Links before retrying."}, 502)
        finally:
            options.control_lock.release()

    def log_request(self, code="-", size="-"):
        path = urlsplit(self.path).path
        if self.command == "GET" and path.startswith("/api/") and str(code) == "200":
            return
        super().log_request(code, size)

    def send_asset(self, payload, mime):
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def send_json(self, result, status=200, cookie=None):
        payload = json.dumps(result).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="Path to the installed SkywarnPlus config.yaml")
    parser.add_argument("--warnings", type=Path, help="Override the SkywarnPlus alert source with a legacy warnings.txt file")
    parser.add_argument("--max-age", type=int, default=900, help="Maximum alert report age in seconds")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--node", help="Enable read-only ASL3 status for this local node number")
    parser.add_argument("--local-node", action="append", default=[], help="Allow selecting this additional local node")
    parser.add_argument("--private-node", action="append", default=[], help="Keep this configured node out of public station lookups")
    parser.add_argument("--sudo-lstats", action="store_true", help="Use an existing sudo rule for the exact local status command")
    parser.add_argument("--ami-user", help="Enable per-link receive telemetry with a local AMI account")
    parser.add_argument("--control-peer", action="append", default=[], help="Allow link commands for this specific peer; repeat for more peers")
    parser.add_argument("--control-any-peer", action="store_true", help="Allow operators to enter a numeric peer directly")
    launch_mode = parser.add_mutually_exclusive_group()
    launch_mode.add_argument("--setup-service", action="store_true", help="Initialize the account and save optional AMI credentials for systemd")
    launch_mode.add_argument("--service", action="store_true", help="Start without interactive prompts")
    options = parser.parse_args()
    if options.control_peer or options.control_any_peer:
        if not options.ami_user or not options.node:
            parser.error("Link controls require --node and --ami-user")
        if any(not re.fullmatch(r"[0-9]{3,10}", peer) or peer == options.node for peer in options.control_peer):
            parser.error("--control-peer must be a numeric peer ID different from --node")
    if options.node is not None and not re.fullmatch(r"[0-9]{3,10}", options.node):
        parser.error("--node must be a numeric node ID")
    if options.local_node and not options.node:
        parser.error("Additional local nodes require --node")
    options.local_nodes = tuple(dict.fromkeys([options.node, *options.local_node])) if options.node else ()
    if any(not re.fullmatch(r"[0-9]{3,10}", node) for node in options.local_nodes):
        parser.error("Local nodes must be numeric node IDs")
    if not set(options.private_node).issubset(options.local_nodes):
        parser.error("Private nodes must be configured local nodes")
    if options.setup_service:
        for node in options.local_node:
            if node_status(node, options.sudo_lstats)["status"] != "online":
                parser.error(f"Could not read Asterisk link status for local node {node}.")
    data = Path(environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "crusader-comm-link"
    credential = data / "ami-credential.json"
    if options.ami_user:
        if not options.node:
            parser.error("AMI requires --node")
        if options.service:
            try:
                with credential.open(encoding="utf-8") as stream:
                    details = fstat(stream.fileno())
                    if details.st_uid != geteuid() or details.st_mode & 0o077:
                        raise ValueError("Credential file must be private")
                    stored = json.load(stream)
                if stored["username"] != options.ami_user:
                    raise ValueError("AMI username changed")
                options.ami_secret = stored["secret"]
            except (OSError, ValueError, KeyError, TypeError):
                parser.error("Run the service setup again to configure the AMI credential.")
        else:
            options.ami_secret = getpass.getpass("Local Asterisk AMI secret: ")
        if (not isinstance(options.ami_secret, str) or not options.ami_secret
                or any(c in options.ami_user + options.ami_secret for c in "\r\n")):
            parser.error("Invalid AMI credentials")
        if options.setup_service:
            try:
                for node in options.local_nodes:
                    receive_activity(node, options.ami_user, options.ami_secret)
            except (OSError, ValueError):
                parser.error("Could not verify the AMI account and node. Check the credentials and local Asterisk before retrying.")
    origin_file = data / "https-origin"
    options.https_origin = origin_file.read_text(encoding="utf-8").strip() if origin_file.is_file() else ""
    if options.https_origin and not re.fullmatch(r"https://[a-zA-Z0-9.-]+", options.https_origin):
        parser.error("Invalid HTTPS origin in the Crusader configuration directory.")
    tailscale_file = data / "tailscale-origin"
    options.tailscale_origin = tailscale_file.read_text(encoding="utf-8").strip() if tailscale_file.is_file() else ""
    if options.tailscale_origin and not re.fullmatch(r"https://[a-z0-9-]+(?:\.[a-z0-9-]+)+\.ts\.net:8443", options.tailscale_origin):
        parser.error("Invalid Tailscale HTTPS origin in the Crusader configuration directory.")
    options.tailscale_disabled = data / "tailscale-disabled"
    options.accounts = Accounts(data / "accounts.sqlite3")
    if options.node and not options.accounts.users():
        if options.service:
            parser.error("Initialize the administrator account with the service setup first.")
        print("Create your first Crusader Administrator account.")
        name = input("Administrator username: ").strip()
        password = getpass.getpass("Administrator password (12+ characters): ")
        if password != getpass.getpass("Confirm administrator password: "):
            parser.error("Passwords did not match")
        try:
            options.accounts.save(name, password, "Administrator")
        except ValueError as error:
            parser.error(str(error))
    if options.setup_service:
        if options.ami_user:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=data, delete=False) as stream:
                json.dump({"username":options.ami_user, "secret":options.ami_secret}, stream)
            pending = Path(stream.name)
            try:
                replace(pending, credential)
            finally:
                pending.unlink(missing_ok=True)
        else:
            credential.unlink(missing_ok=True)
        return
    options.version = Path(__file__).with_name("VERSION").read_text(encoding="utf-8").strip()
    options.station_directory = StationDirectory()
    options.news_feeds = NewsFeeds()
    options.aircraft_feed = AircraftFeed()
    options.current_weather = CurrentWeather(data / "weatherapi-key")
    options.skywarn_bulletins = SkywarnBulletins(options.config)
    options.control_lock = Lock()
    handler = partial(ConsoleHandler, options=options, directory=Path(__file__).resolve().parent / "dist")
    try:
        server = ThreadingHTTPServer(("127.0.0.1", options.port), handler)
    except OSError as error:
        if error.errno == errno.EADDRINUSE:
            parser.exit(1, f"Port {options.port} is already in use. Stop the earlier Crusader server before restarting.\n")
        raise
    remote = None
    twingate_config = data / "twingate.json"
    if options.node and twingate_config.is_file():
        try:
            remote = TwingateServer(json.loads(twingate_config.read_text(encoding="utf-8")), handler)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            print(f"Crusader Twingate listener unavailable: {error}", flush=True)
        else:
            Thread(target=remote.serve_forever, daemon=True).start()
            print(f"Crusader Twingate listener ready at {remote.origin}/crusader/?live=1", flush=True)
    with server:
        print(f"Crusader Comm/Link is listening on 127.0.0.1:{options.port}. Press Ctrl+C to stop.", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("Crusader Comm/Link stopped.", flush=True)
        finally:
            if remote:
                remote.shutdown()
                remote.server_close()


if __name__ == "__main__":
    main()
