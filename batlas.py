#!/usr/bin/env python3
"""Broadcast Atlas terminal player. Python 3.9+, standard library only."""
import argparse
import codecs
import datetime as dt
import email.utils
import json
import math
import os
from pathlib import Path
import random
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

VERSION = "0.1.0"
SITE = "https://broadcastatlas.com"
APP = {"name": "batlas-cli", "version": VERSION}
DEFAULTS = {"player": "", "country": "", "language": "", "quality": "",
            "count_minutes": "ask"}


class Error(Exception):
    pass


def clean(value):
    return "".join(c for c in str(value) if not unicodedata.category(c).startswith("C"))


def say(value, file=None):
    print(clean(value), file=file or sys.stdout)


def http_url(value):
    if not isinstance(value, str) or clean(value) != value or any(c.isspace() for c in value):
        raise Error("The stream has an unsafe address.")
    try:
        parsed = urllib.parse.urlsplit(value)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError()
        parsed.port
    except ValueError:
        raise Error("The stream needs an http or https address.") from None
    return value


def own_url(value):
    parsed = urllib.parse.urlsplit(http_url(value))
    if parsed.scheme != "https" or parsed.netloc != "broadcastatlas.com":
        raise Error("Refusing a connection outside broadcastatlas.com.")
    return value


class OwnRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        own_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def retry_seconds(value, now=None):
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        try:
            return max(1, math.ceil(email.utils.parsedate_to_datetime(value).timestamp()
                                    - (time.time() if now is None else now)))
        except (TypeError, ValueError, OverflowError):
            return 60


class Api:
    def __init__(self):
        self.opener = urllib.request.build_opener(OwnRedirect())
        self.clock = None

    def now(self):
        return self.clock[0] + time.monotonic() - self.clock[1] if self.clock else time.time()

    def request(self, path, params=None, body=None, raw=False, output=None):
        url = own_url(path if path.startswith("https:") else SITE + path)
        if params:
            url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v != ""})
        payload = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"User-Agent": "batlas-cli/" + VERSION, "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        for attempt in range(2):
            try:
                with self.opener.open(urllib.request.Request(url, payload, headers), timeout=60 if raw else 15) as response:
                    stamp = response.headers.get("Date")
                    if stamp and self.clock is None:
                        self.clock = (email.utils.parsedate_to_datetime(stamp).timestamp(), time.monotonic())
                    if raw:
                        decoder = codecs.getincrementaldecoder("utf-8")()
                        size, parts = 0, []
                        while True:
                            data = response.read(64 * 1024)
                            size += len(data)
                            if size > 100 * 1024 * 1024:
                                raise Error("The playlist was too large (over 100 MB).")
                            text = decoder.decode(data, final=not data)
                            if output is None:
                                parts.append(text)
                            else:
                                output(text)
                            if not data:
                                return "".join(parts) if output is None else None
                    data = response.read(8 * 1024 * 1024 + 1)
                    if len(data) > 8 * 1024 * 1024:
                        raise Error("The API reply was too large.")
                    return json.loads(data)
            except urllib.error.HTTPError as exc:
                wait = retry_seconds(exc.headers.get("Retry-After"))
                parameter = None
                if exc.code in (400, 404):
                    try:
                        reply = json.loads(exc.read(65536))
                        detail = reply.get("error", reply)
                        if not isinstance(detail, dict):
                            detail = {}
                        parameter = reply.get("parameter") or detail.get("parameter")
                        message = detail.get("message", "")
                        if not parameter and isinstance(message, str):
                            if message.startswith("country:") or message.startswith("Unknown country "):
                                parameter = "country"
                            elif message.startswith("language:"):
                                parameter = "language"
                    except (OSError, ValueError, AttributeError):
                        pass
                exc.close()
                if exc.code in (429, 503) and body is None and attempt == 0 and wait <= 60:
                    time.sleep(wait)
                    continue
                message = "The API could not complete the request (HTTP %s)." % exc.code
                if exc.code in (429, 503):
                    message = "The API is busy; try again in %s seconds." % wait
                elif parameter == "country":
                    message = "Unknown country; use its name or two-letter code."
                elif parameter == "language":
                    message = "Unknown language; use its name or three-letter code."
                error = Error(message)
                error.status, error.wait = exc.code, wait
                raise error from None
            except (OSError, ValueError, urllib.error.URLError) as exc:
                if isinstance(exc, (TimeoutError, socket.timeout)) or isinstance(getattr(exc, "reason", None), (TimeoutError, socket.timeout)):
                    raise Error("Broadcast Atlas is slow to answer; try again.") from None
                raise Error("Cannot reach Broadcast Atlas; check your connection and try again.") from None


def config_path():
    if os.name == "nt":
        root = Path(os.environ.get("APPDATA", str(Path.home() / "AppData/Roaming")))
    elif sys.platform == "darwin":
        root = Path.home() / "Library/Application Support"
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    return root / "batlas/config"


def private_file(path):
    if os.name != "nt":
        os.chmod(path, 0o600)
        return
    # Protected DACL granting only the owner access, including in inherited folders.
    import ctypes
    from ctypes import wintypes
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    descriptor = ctypes.c_void_p()
    convert = adv.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    setter = adv.SetFileSecurityW
    setter.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    if not convert("D:P(A;;FA;;;OW)", 1, ctypes.byref(descriptor), None):
        raise Error("Cannot protect the minute-report key; counting is off.")
    try:
        if not setter(str(path), 0x80000004, descriptor):
            raise Error("Cannot protect the minute-report key; counting is off.")
    finally:
        free = ctypes.WinDLL("kernel32").LocalFree
        free.argtypes = [ctypes.c_void_p]
        free(descriptor)


def atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(prefix=".batlas-", dir=str(path.parent))
    try:
        private_file(Path(name))
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            fd = None
            stream.write(text)
        os.replace(name, path)
    finally:
        if fd is not None:
            os.close(fd)
        if os.path.exists(name):
            os.unlink(name)


class Settings:
    def __init__(self, path=None):
        self.path = path or config_path()
        self.values = dict(DEFAULTS)
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return
        except (OSError, UnicodeError):
            raise Error("Cannot read settings: " + str(self.path)) from None
        for number, line in enumerate(lines, 1):
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            key, separator, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if not separator or key not in DEFAULTS or (key == "count_minutes" and value not in ("yes", "no", "ask")):
                raise Error("Settings line %s is invalid; use name = value (count_minutes: yes, no or ask)." % number)
            if key == "quality" and value and (not value.isascii() or not value.isdigit() or len(value) > 10 or not 0 < int(value) <= 2147483647):
                raise Error("Settings line %s: quality must be a positive bitrate in bits per second." % number)
            self.values[key] = value

    def save(self):
        atomic_write(self.path, "# Broadcast Atlas settings; commands run without a shell.\n" +
                     "".join("%s = %s\n" % item for item in self.values.items()))

    def consent(self):
        choice = self.values["count_minutes"]
        if choice == "ask":
            if not sys.stdin.isatty():
                return False
            try:
                choice = "yes" if input("Count your played minutes anonymously in Broadcast Atlas ratings (yes/no)? ").strip().lower() == "yes" else "no"
            except (EOFError, KeyboardInterrupt):
                choice = "no"
            self.values["count_minutes"] = choice
            try:
                self.save()
            except (Error, OSError):
                say("Could not save your choice; minutes will not be counted.", file=sys.stderr)
                return False
        return choice == "yes"


def command_words(text):
    # Keep Windows backslashes, while allowing quoted executable paths and arguments.
    try:
        words = shlex.split(text, posix=os.name != "nt")
        return [word[1:-1] if os.name == "nt" and word[:1] == word[-1:] == '"' else word for word in words]
    except ValueError:
        raise Error("The player command has an unmatched quote in settings.") from None


def find_player(configured, radio=False):
    if configured:
        words = command_words(configured)
        if words and (shutil.which(words[0]) or Path(words[0]).is_file()):
            return words
    else:
        for name in (("mpv", "vlc", "ffplay") if radio else ("mpv", "vlc", "iina", "ffplay")):
            found = shutil.which(name)
            if found:
                return [found]
        locations = ["/Applications/VLC.app/Contents/MacOS/VLC"]
        if not radio:
            locations.append("/Applications/IINA.app/Contents/MacOS/iina-cli")
        if os.name == "nt":
            for variable in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
                root = os.environ.get(variable)
                if root:
                    locations.extend(str(Path(root) / relative) for relative in
                                     ("mpv/mpv.exe", "Programs/mpv/mpv.exe", "VideoLAN/VLC/vlc.exe", "ffmpeg/bin/ffplay.exe"))
        for location in locations:
            if Path(location).is_file():
                return [location]
    raise Error("No player found. Install mpv (https://mpv.io/installation/) or VLC, or set player in 'batlas config'.")


def player_kind(words):
    return Path(words[0]).stem.lower().removesuffix("-cli")


def player_args(words, url, radio=False, quality="", ipc=None):
    kind = player_kind(words)
    extra = []
    if kind == "mpv":
        extra = ["--no-terminal", "--no-ytdl"]
        if radio:
            extra += ["--vid=no", "--force-window=no"]
        if quality:
            extra += ["--hls-bitrate=" + quality] if quality.isdigit() else []
        if ipc:
            extra += ["--input-ipc-server=" + ipc]
    elif kind == "vlc":
        extra = ["--play-and-exit"] + (["--intf=dummy", "--no-video"] if radio else [])
    elif kind == "ffplay":
        extra = ["-autoexit"] + (["-nodisp"] if radio else [])
    elif kind == "iina":
        if radio:
            raise Error("Radio without a window needs mpv, VLC or ffplay; choose one in 'batlas config'.")
        extra = ["--no-stdin"]
    elif radio:
        raise Error("For radio without a window, set player to mpv, VLC, IINA or ffplay.")
    # The URL has a scheme and an end-of-options marker, never an option.
    return words + extra + (["-i", http_url(url)] if kind == "ffplay" else ["--", http_url(url)])


class MpvIPC:
    def __init__(self, address):
        self.address, self.connection, self.stream = address, None, None
        self.serial = 0
        self.buffer = b""

    def close(self):
        if self.stream:
            self.stream.close()
        if self.connection:
            self.connection.close()
        self.stream = self.connection = None
        self.buffer = b""

    def line(self, deadline):
        while b"\n" not in self.buffer and time.monotonic() < deadline:
            if os.name == "nt":
                import ctypes
                import msvcrt
                available = ctypes.c_ulong()
                peek = ctypes.WinDLL("kernel32").PeekNamedPipe
                peek.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong,
                                 ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p]
                if not peek(msvcrt.get_osfhandle(self.stream.fileno()), None, 0, None, ctypes.byref(available), None):
                    raise OSError()
                if not available.value:
                    time.sleep(0.01)
                    continue
                data = self.stream.read(min(available.value, 4096))
            else:
                data = self.connection.recv(4096)
            if not data or len(self.buffer) + len(data) > 65536:
                raise OSError()
            self.buffer += data
        if b"\n" not in self.buffer:
            raise OSError()
        line, self.buffer = self.buffer.split(b"\n", 1)
        return line

    def snapshot(self):
        try:
            if self.stream is None:
                if os.name == "nt":
                    # PeekNamedPipe prevents an unresponsive player from hanging the CLI.
                    self.stream = open(self.address, "r+b", buffering=0)
                else:
                    self.connection = socket.socket(socket.AF_UNIX)
                    self.connection.settimeout(0.5)
                    self.connection.connect(self.address)
                    self.stream = self.connection.makefile("rwb", buffering=0)
            result = {}
            for prop in ("pause", "mute", "volume", "idle-active", "paused-for-cache", "time-pos"):
                self.serial += 1
                self.stream.write((json.dumps({"command": ["get_property", prop], "request_id": self.serial}) + "\n").encode())
                deadline = time.monotonic() + 0.5
                while time.monotonic() < deadline:
                    reply = json.loads(self.line(deadline))
                    if not isinstance(reply, dict):
                        raise ValueError()
                    if reply.get("request_id") == self.serial:
                        if reply.get("error") != "success":
                            return None
                        result[prop] = reply.get("data")
                        break
                else:
                    raise OSError()
            return result
        except (OSError, ValueError):
            self.close()
            return None


class MinuteCounter:
    """Conservative samples: both ends active, advancing media, no long gaps/seeks."""
    def __init__(self, started):
        self.started, self.previous, self.seconds = started, None, 0.0
        self.minutes = 0

    def sample(self, now, state):
        active = (isinstance(state, dict) and state.get("pause") is False and
                  state.get("mute") is False and state.get("idle-active") is False and
                  state.get("paused-for-cache") is False and
                  type(state.get("volume")) in (int, float) and math.isfinite(state["volume"]) and state["volume"] > 0 and
                  type(state.get("time-pos")) in (int, float) and math.isfinite(state["time-pos"]))
        previous, self.previous = self.previous, (now, state["time-pos"]) if active else None
        if now - self.started > 10800 or not active or previous is None:
            self.seconds = 0
            return 0
        elapsed, progress = now - previous[0], state["time-pos"] - previous[1]
        if not (0 < elapsed <= 2.5 and 0 < progress <= elapsed + 0.5):
            self.seconds = 0
            return 0
        self.seconds += min(elapsed, progress)
        whole = int((self.seconds + 1e-6) // 60)
        self.seconds -= whole * 60
        self.minutes += whole
        return whole


def iso(stamp):
    return dt.datetime.fromtimestamp(stamp, dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Reporter:
    """One owner-only state file and OS lock across concurrent CLI invocations."""
    def __init__(self, settings, api, test=False):
        self.api, self.path = api, settings.path.with_name("minutes.json")
        self.test = test
        if test:
            self.path = self.path.with_name("minutes-test.json")
        self.lock = None
        self.state = {"key": None, "next_send": 0, "end": 0, "queue": [], "inflight": False}

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = self.path.with_suffix(".lock")
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        self.lock = os.fdopen(fd, "r+b", buffering=0)
        try:
            private_file(lock_path)
            if os.name == "nt":
                import msvcrt
                self.lock.seek(0)
                msvcrt.locking(self.lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if self.path.exists():
                private_file(self.path)
                self.state = json.loads(self.path.read_text(encoding="utf-8"))
                self.validate()
            return self
        except (OSError, ValueError, TypeError, KeyError, Error):
            self.close_lock()
            raise Error("Minute counting is unavailable (another player may be counting); playback still works.") from None

    def __exit__(self, *args):
        self.close_lock()

    def close_lock(self):
        if self.lock:
            try:
                self.lock.close()
            except OSError:
                pass
            finally:
                self.lock = None

    def save(self):
        atomic_write(self.path, json.dumps(self.state))

    def validate(self):
        state = self.state
        if (not isinstance(state, dict) or
                not all(isinstance(state[k], (int, float)) and math.isfinite(state[k]) and state[k] >= 0 for k in ("next_send", "end")) or
                not isinstance(state["inflight"], bool) or not isinstance(state["queue"], list) or
                (state["key"] is not None and not re.fullmatch(r"bar_[A-Za-z0-9_-]{43}", state["key"]))):
            raise ValueError()
        previous = 0
        for report in state["queue"]:
            start, end = [dt.datetime.fromisoformat(report["period"][k].replace("Z", "+00:00")).timestamp() for k in ("start", "end")]
            if not previous <= start < end <= state["end"] or end - start > 86400 or not 1 <= len(report["entries"]) <= 100:
                raise ValueError()
            for entry in report["entries"]:
                if (not isinstance(entry["channel"], str) or not 1 <= len(entry["channel"]) <= 200 or
                        type(entry["minutes"]) is not int or not 1 <= entry["minutes"] <= min(1440, int((end - start) // 60))):
                    raise ValueError()
            previous = end

    def enqueue(self, start, end, channel, minutes):
        minutes = min(minutes, int(max(0, end - start) // 60))
        if minutes and end > start and start >= self.state["end"]:
            queue = self.state["queue"]
            last = queue[-1] if queue and not (len(queue) == 1 and self.state["inflight"]) else None
            if last and end - dt.datetime.fromisoformat(last["period"]["start"].replace("Z", "+00:00")).timestamp() <= 86400 and len(last["entries"]) < 100:
                match = next((e for e in last["entries"] if e["channel"] == channel), None)
                if match:
                    match["minutes"] += minutes
                else:
                    last["entries"].append({"channel": channel, "minutes": minutes})
                last["period"]["end"] = iso(end)
            else:
                queue.append({"period": {"start": iso(start), "end": iso(end)},
                              "entries": [{"channel": channel, "minutes": minutes}]})
        self.state["end"] = max(end, self.state["end"])
        self.save()

    def send(self):
        now = self.api.now()
        old_first = self.state["queue"][:1]
        self.state["queue"] = [q for q in self.state["queue"]
                               if dt.datetime.fromisoformat(q["period"]["start"].replace("Z", "+00:00")).timestamp() >= now - 172800]
        if old_first != self.state["queue"][:1]:
            self.state["inflight"] = False
            self.save()
        if not self.state["queue"] or now < self.state["next_send"]:
            return
        # Persist BEFORE networking: even an interrupted or lost reply waits an hour.
        self.state["next_send"] = now + 3600
        self.state["inflight"] = True
        self.save()
        try:
            if not self.state["key"]:
                reply = self.api.request("/api/v1/report/key", params={"test": "1"} if self.test else None, body={"app": APP})
                if not re.fullmatch(r"bar_[A-Za-z0-9_-]{43}", reply.get("key", "")) or reply.get("test") is not self.test:
                    raise Error("The report API returned an invalid key; counting is deferred.")
                self.state["key"] = reply["key"]
                self.save()
            payload = dict(self.state["queue"][0], app=APP, key=self.state["key"])
            self.state["next_send"] = self.api.now() + 3600
            self.save()
            reply = self.api.request("/api/v1/report", body=payload)
            if not isinstance(reply, dict) or not reply.get("report_id"):
                raise Error("The minute report was not confirmed; it will be retried later.")
            self.state["queue"].pop(0)
            self.state["inflight"] = False
        except Error as exc:
            self.state["next_send"] = max(self.state["next_send"], self.api.now() + getattr(exc, "wait", 3600))
            if getattr(exc, "status", None) in (400, 409, 413, 415):
                self.state["queue"].pop(0)
                self.state["inflight"] = False
            say(str(exc), file=sys.stderr)
        self.save()


def watch_player(process, ipc, reporter, channel, sleep=time.sleep, monotonic=time.monotonic):
    started = monotonic()
    counter = MinuteCounter(started)
    period_start = max(reporter.api.now(), reporter.state["end"])
    boundary, pending = started, 0
    try:
        while process.poll() is None and monotonic() - started <= 10800:
            at = monotonic()
            pending += counter.sample(at, ipc.snapshot())
            if at - boundary >= 3600:
                end = reporter.api.now()
                reporter.enqueue(period_start, end, channel, pending)
                reporter.send()
                period_start, boundary, pending = end, at, 0
            sleep(1)
    finally:
        ipc.close()
        reporter.enqueue(period_start, reporter.api.now(), channel, pending)
        reporter.send()


def play_channel(ctx, channel):
    detail = ctx.api.request("/api/v1/channels/" + urllib.parse.quote(channel.get("id", channel.get("slug", "")), safe=""))
    streams = detail.get("where_to_watch", {}).get("streams", [])
    if not streams:
        pages = detail.get("where_to_watch", {}).get("live_pages", [])
        if any(p.get("platform") in ("youtube", "twitch") for p in pages):
            page = own_url(detail["url"])
            say("Opening " + page)
            webbrowser.open(page)
            return 0
        raise Error("This channel has no playable streams right now.")
    index = ctx.args.stream - 1
    if index < 0 or index >= len(streams):
        raise Error("Choose --stream 1 through %s." % len(streams))
    selected = streams[index]
    url = http_url(selected["url"])
    radio = ctx.args.command == "radio" or getattr(ctx.args, "radio", False) or detail.get("type") == "radio"
    words = find_player(ctx.settings.values["player"], radio=radio)
    say("Playing %s — stream %s (%s): %s" % (detail["name"], index + 1, selected.get("quality") or "quality unknown", url))
    if radio:
        say("Press Ctrl+C to stop.")
    reporter = None
    if player_kind(words) == "mpv" and ctx.settings.consent():
        try:
            reporter = Reporter(ctx.settings, ctx.api, ctx.args.test_reports).__enter__()
        except Error as exc:
            say(exc, file=sys.stderr)
    try:
        with tempfile.TemporaryDirectory(prefix="batlas-") as scratch:
            address = (r"\\.\pipe\batlas-" + os.path.basename(scratch)) if os.name == "nt" else str(Path(scratch) / "mpv.sock")
            command = player_args(words, url, radio, ctx.settings.values["quality"], address if reporter else None)
            start = time.monotonic()
            try:
                # Do not echo untrusted station metadata from the player's terminal output.
                process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                raise Error("The player could not start; check player in 'batlas config'.") from None
            try:
                if reporter:
                    try:
                        watch_player(process, MpvIPC(address), reporter, detail["id"])
                    except (Error, OSError) as exc:
                        say("Minute counting stopped: " + str(exc), file=sys.stderr)
                code = process.wait()
            except KeyboardInterrupt:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                return 130
            if code and time.monotonic() - start < 10:
                say("The player stopped with an error; this stream may be offline or blocked in your country.")
                for i, stream in enumerate(streams, 1):
                    if i != index + 1:
                        say("Other stream %s (%s): %s — try --stream %s" % (i, stream.get("quality") or "quality unknown", stream["url"], i))
            return 1 if code else 0
    finally:
        if reporter:
            reporter.__exit__()


def name_key(value):
    return " ".join("".join(c for c in unicodedata.normalize("NFKD", clean(value).casefold())
                            if not unicodedata.combining(c)).split())


def fit_line(value):
    text, width = clean(value), max(1, shutil.get_terminal_size().columns)
    result, used = [], 0
    for char in text:
        size = 0 if unicodedata.combining(char) else 2 if unicodedata.east_asian_width(char) in "WF" else 1
        if used + size > width:
            while result and used > width - 1:
                last = result.pop()
                used -= 0 if unicodedata.combining(last) else 2 if unicodedata.east_asian_width(last) in "WF" else 1
            return "".join(result) + "…"
        result.append(char)
        used += size
    return text


class Context:
    def __init__(self, args, settings, api):
        self.args, self.settings, self.api = args, settings, api

    def filters(self, country="", radio=False):
        return {"country": country or self.settings.values["country"],
                "language": self.settings.values["language"], "limit": 20,
                **({"type": "radio"} if radio else {})}

    def matches(self, radio=False):
        query = " ".join(self.args.words)
        rows = self.api.request("/api/v1/channels", dict(self.filters(radio=radio), q=query, limit=60))["channels"]
        key = name_key(query)
        def rank(row):
            name = name_key(row["name"])
            return (0 if name == key else 1 if name.startswith(key) else
                    2 if re.search(r"(?<!\w)" + re.escape(key) + r"(?!\w)", name) else 3)
        return sorted(rows, key=rank) if key else rows

    def listing(self, rows, require_choice=False):
        rows = rows[:20]
        if self.args.json:
            print(json.dumps(rows, ensure_ascii=True))
            return 0
        if not rows:
            say("No channels found.")
            return 0
        for i, row in enumerate(rows, 1):
            programme = row.get("now") or {}
            country = (row.get("country") or {}).get("name") or row.get("country_code", "")
            labels = [country] if country else []
            if row.get("type") == "radio":
                labels.append("radio")
            say(fit_line("%s. %s%s%s" % (i, row["name"], " (" + ", ".join(labels) + ")" if labels else "",
                                        " — " + programme["title"] if programme else "")))
        if not sys.stdin.isatty():
            if require_choice:
                raise Error("Several channels match; type the full name with 'batlas play'.")
            return 0
        try:
            answer = input("Number to play (Enter to leave): ").strip()
        except EOFError:
            return 0
        if not answer:
            return 0
        if not answer.isdecimal() or not 1 <= int(answer) <= len(rows):
            raise Error("Type one of the listed numbers.")
        return play_channel(self, rows[int(answer) - 1])


# Each decorator keeps a command's name, help, options and implementation together.
COMMANDS = {}


def command(name, help_line, options=()):
    def register(function):
        COMMANDS[name] = (help_line, options, function)
        return function
    return register


@command("search", "Search channels by name.", (("words", {"nargs": "+"}),))
def search(ctx):
    return ctx.listing(ctx.matches())


@command("play", "Play a channel's first stream.", (("words", {"nargs": "+"}),))
def play(ctx):
    rows = ctx.matches()
    if not ctx.args.json:
        exact = [row for row in rows if name_key(row["name"]) == name_key(" ".join(ctx.args.words))]
        if len(exact) == 1 or len(rows) == 1:
            return play_channel(ctx, exact[0] if len(exact) == 1 else rows[0])
    return ctx.listing(rows, require_choice=True)


@command("radio", "Find and play radio without a window.", (("words", {"nargs": "*"}),))
def radio(ctx):
    return ctx.listing(ctx.matches(radio=True))


@command("top", "Most watched channels this week.", (("country", {"nargs": "*"}),))
def top(ctx):
    return ctx.listing(ctx.api.request("/api/v1/ratings", ctx.filters(" ".join(ctx.args.country)))["rows"])


@command("now", "What is on now.", (("country", {"nargs": "*"}),))
def now(ctx):
    return ctx.listing(ctx.api.request("/api/v1/now", ctx.filters(" ".join(ctx.args.country)))["channels"])


@command("surprise", "Play a random channel from the public catalog.", (("--radio", {"action": "store_true"}),))
def surprise(ctx):
    saved = ctx.settings.values["country"]
    countries = [] if saved else [row["value"] for row in ctx.api.request("/api/v1/filters")["countries"]]
    country = saved or (random.choice(countries) if countries else "")
    if not country:
        return ctx.listing([])
    for attempt in range(2):
        rows = ctx.api.request("/api/v1/channels", dict(ctx.filters(country, radio=ctx.args.radio), limit=100))["channels"]
        if rows:
            return play_channel(ctx, random.choice(rows))
        if saved:
            break
        remaining = [c for c in countries if name_key(c) != name_key(country)]
        if not remaining or attempt:
            break
        country = random.choice(remaining)
    return ctx.listing([])


@command("playlist", "Print or save a daily M3U playlist.", (("country", {"nargs": "*"}), ("-o", {"dest": "output", "metavar": "FILE"})))
def playlist(ctx):
    links = ctx.api.request("/api/v1/playlists")
    country = " ".join(ctx.args.country) or ctx.settings.values["country"]
    row = links["world"]
    if country:
        row = next((c for c in links["countries"] if country.casefold() in (c["code"].casefold(), c["name"].casefold())), None)
        if row is None:
            raise Error("Unknown country; use its name or two-letter code.")
    url = row.get("daily_playlist") or row.get("official_playlist")
    if not url:
        raise Error("No playlist is available for this country.")
    url = own_url(url)
    if ctx.args.output:
        path = Path(ctx.args.output)
        # Unlike keys/settings, a playlist uses the user's ordinary umask.
        temporary = path.with_name(".batlas-" + os.urandom(12).hex())
        try:
            fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                ctx.api.request(url, raw=True, output=stream.write)
            os.replace(temporary, path)
        finally:
            if temporary.exists():
                temporary.unlink()
        say("Saved playlist to " + ctx.args.output)
    else:
        # Preserve line breaks, cleaning controls even across download chunks.
        ctx.api.request(url, raw=True, output=lambda text: print("\n".join(clean(line) for line in text.split("\n")), end=""))
    return 0


@command("config", "Show the settings path and open the file.")
def config(ctx):
    if not ctx.settings.path.exists():
        ctx.settings.save()
    say(ctx.settings.path)
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR")
    if editor:
        subprocess.run(command_words(editor) + [str(ctx.settings.path)], check=False)
    elif os.name == "nt":
        os.startfile(str(ctx.settings.path))
    else:
        executable = "open" if sys.platform == "darwin" else "xdg-open"
        if shutil.which(executable):
            subprocess.run([executable, str(ctx.settings.path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        else:
            say("Open this plain text file in your editor.")
    return 0


def extensions():
    found = {}
    for directory in os.get_exec_path():
        try:
            for path in Path(directory).glob("batlas-*"):
                name = path.stem if os.name == "nt" else path.name
                name = name[7:]
                if re.fullmatch(r"[a-z][a-z0-9-]*", name) and name not in COMMANDS and path.is_file() and os.access(path, os.X_OK):
                    found.setdefault(name, str(path.resolve()))
        except OSError:
            continue
    return found


@command("help", "Show commands and local extensions.")
def help_command(ctx):
    say("Broadcast Atlas " + VERSION)
    for name, (line, options, _) in COMMANDS.items():
        usage = [name]
        for flag, kwargs in options:
            label = kwargs.get("metavar", flag.upper())
            if flag.startswith("-"):
                usage.append("[" + flag + (" " + label if not kwargs.get("action") else "") + "]")
            else:
                usage.append("[" + label + "]" if kwargs.get("nargs") == "*" else label)
        say("  %s  %s" % (" ".join(usage), line))
    say("List options: --json; playback: --stream NUMBER. Settings: batlas config.")
    say("Examples: batlas play NASA; batlas radio jazz")
    extra = extensions()
    if extra:
        say("Local extensions (not from Broadcast Atlas):")
        for name, path in sorted(extra.items()):
            say("  %s  %s" % (name, path))
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and not argv[0].startswith("-") and argv[0] not in COMMANDS:
        extra = extensions()
        if argv[0] in extra:
            try:
                return subprocess.call([extra[argv[0]]] + argv[1:])
            except OSError:
                say("The local extension could not start: " + argv[0], file=sys.stderr)
                return 1
        say("Unknown command: %s; run 'batlas help'." % argv[0], file=sys.stderr)
        return 1
    parser = argparse.ArgumentParser(prog="batlas", description="Search and play Broadcast Atlas.")
    parser.add_argument("--version", action="version", version="batlas " + VERSION)
    sub = parser.add_subparsers(dest="command")
    for name, (line, options, _) in COMMANDS.items():
        child = sub.add_parser(name, help=line, description=line)
        child.add_argument("--stream", type=int, default=1, metavar="NUMBER")
        child.add_argument("--test-reports", action="store_true", help="Use a separate test key; these minutes never enter ratings")
        child.add_argument("--json", action="store_true", help="Print list JSON without a prompt")
        for flag, kwargs in options:
            child.add_argument(flag, **kwargs)
    args = parser.parse_args(argv)
    if not args.command:
        args = parser.parse_args(["help"])
    try:
        settings = Settings() if args.command not in ("help", "config") else Settings.__new__(Settings)
        if args.command in ("help", "config"):
            settings.path, settings.values = config_path(), dict(DEFAULTS)
        return COMMANDS[args.command][2](Context(args, settings, Api()))
    except (Error, OSError) as exc:
        say(str(exc), file=sys.stderr)
        return 1
    except (KeyError, TypeError, ValueError):
        say("The API returned an unexpected reply; please try again later.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
