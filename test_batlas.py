"""Offline acceptance checks; no production requests or real viewing reports."""
import contextlib
import http.server
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request
import urllib.parse

import batlas as b


KEY = "bar_" + "x" * 43
ACTIVE = {"pause": False, "mute": False, "volume": 100, "idle-active": False,
          "paused-for-cache": False, "time-pos": 0}
CHANNEL = {"id": "news", "name": "News", "url": b.SITE + "/channels/news"}
STREAMS = [{"url": "https://station.example/live.m3u8", "quality": "720p"},
           {"url": "http://station.example/backup", "quality": "480p"}]


class Terminal(io.StringIO):
    def isatty(self):
        return True


@contextlib.contextmanager
def mpv_connection(address, ready):
    """A byte-oriented mpv peer on Unix sockets or Windows named pipes."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        import msvcrt
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateNamedPipeW
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                           wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
        create.restype = wintypes.HANDLE
        connect = kernel.ConnectNamedPipe
        connect.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        close = kernel.CloseHandle
        close.argtypes = [wintypes.HANDLE]
        handle = create(address, 3, 0, 1, 65536, 65536, 0, None)
        if handle == ctypes.c_void_p(-1).value:
            raise OSError(ctypes.get_last_error())
        ready.set()
        if not connect(handle, None) and ctypes.get_last_error() != 535:
            close(handle)
            raise OSError(ctypes.get_last_error())
        fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
        with os.fdopen(fd, "r+b", buffering=0) as stream:
            yield stream
    else:
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(address)
            server.listen(1)
            ready.set()
            connection, _ = server.accept()
            with connection, connection.makefile("rwb", buffering=0) as stream:
                yield stream


def mpv_address(directory):
    return (r"\\.\pipe\batlas-test-" + Path(directory).name) if os.name == "nt" else str(Path(directory) / "mpv.sock")


class StandIn(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.respond()

    def do_POST(self):
        self.respond()

    def respond(self):
        size = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(size)) if size else None
        self.server.requests.append((self.path, body, dict(self.headers)))
        path = self.path.split("?")[0]
        if self.server.bad_parameter:
            self.send_response(self.server.bad_status)
            self.end_headers()
            self.wfile.write(json.dumps(self.server.bad_parameter).encode())
            return
        if self.server.busy:
            self.server.busy -= 1
            self.send_response(429)
            self.send_header("Retry-After", "1")
            self.end_headers()
            return
        replies = {
            "/api/v1/filters": {"countries": [{"value": "US", "label": "United States"},
                                                {"value": "EE", "label": "Estonia"}]},
            "/api/v1/channels": {"channels": self.server.rows, "next_cursor": None},
            "/api/v1/channels/news": dict(CHANNEL, type=self.server.kind,
                where_to_watch={"streams": self.server.streams, "live_pages": self.server.pages}),
            "/api/v1/now": {"channels": self.server.rows},
            "/api/v1/ratings": {"rows": [dict(r, slug=r["id"]) for r in self.server.rows]},
            "/api/v1/playlists": {"world": {"daily_playlist": b.SITE + "/all.m3u"},
                "countries": [{"code": "US", "name": "United States", "daily_playlist": b.SITE + "/us.m3u"}]},
            "/api/v1/report/key": {"key": KEY, "test": "test=1" in self.path},
            "/api/v1/report": {"key": KEY, "test": False, "report_id": "stand-in", "accepted_minutes": 1},
        }
        data = self.server.playlist if path.endswith(".m3u") else json.dumps(replies.get(path, {}))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(data.encode())


class LocalTransport:
    """Redirect the transport, after the production client's origin checks."""
    def __init__(self, server):
        self.base = "http://127.0.0.1:%s" % server.server_port
        self.opener = urllib.request.build_opener()

    def open(self, request, timeout):
        url = request.full_url.replace(b.SITE, self.base, 1)
        return self.opener.open(urllib.request.Request(url, request.data, dict(request.headers)), timeout=timeout)


class CLITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StandIn)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "config"
        self.settings = b.Settings(self.path)
        self.settings.values["count_minutes"] = "no"
        self.settings.save()
        self.server.rows, self.server.streams = [dict(CHANNEL)], list(STREAMS)
        self.server.kind, self.server.pages = "television", []
        self.server.requests, self.server.busy = [], 0
        self.server.bad_parameter = None
        self.server.bad_status = 400
        self.server.playlist = "#EXTM3U\nhttps://station.example/live\n"
        self.api = b.Api()
        self.api.opener = LocalTransport(self.server)

    def run_cli(self, argv, answer="", tty=False, process=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        player = process or mock.Mock()
        player.wait.return_value, player.poll.return_value = 0, 0
        with mock.patch.object(b, "config_path", return_value=self.path), \
             mock.patch.object(b, "Api", return_value=self.api), \
             mock.patch.object(b.shutil, "which", return_value="/player/mpv"), \
             mock.patch.object(b.subprocess, "Popen", return_value=player) as launch, \
             mock.patch.object(sys, "stdin", Terminal(answer) if tty else io.StringIO(answer)), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = b.main(argv)
        return code, stdout.getvalue(), stderr.getvalue(), launch

    def test_registry_drives_every_command_and_help(self):
        expected = {"search", "play", "radio", "top", "now", "surprise", "playlist", "config", "help"}
        self.assertTrue(expected.issubset(b.COMMANDS))
        code, output, _, _ = self.run_cli(["help"])
        self.assertEqual(code, 0)
        for name, (line, _, function) in b.COMMANDS.items():
            self.assertIn(line, output)
            self.assertTrue(callable(function))
        with self.assertRaises(SystemExit) as ex, contextlib.redirect_stdout(io.StringIO()) as output:
            b.main(["--version"])
        self.assertEqual(ex.exception.code, 0)
        self.assertIn(b.VERSION, output.getvalue())

    def test_large_playlist_streams_with_longer_timeout(self):
        self.server.playlist = "#EXTM3U\n" + "https://station.example/live\n" * 400000
        destination = Path(self.temp.name) / "large.m3u"
        with mock.patch.object(self.api.opener, "open", wraps=self.api.opener.open) as opened:
            code, _, err, _ = self.run_cli(["playlist", "-o", str(destination)])
        self.assertEqual((code, err), (0, ""))
        self.assertGreater(destination.stat().st_size, 10 * 1024 * 1024)
        self.assertEqual(destination.read_text(), self.server.playlist)
        self.assertEqual(opened.call_args.kwargs["timeout"], 60)

    def test_slow_answer_differs_from_offline(self):
        for exc in (socket.timeout(), urllib.error.URLError(socket.timeout())):
            with mock.patch.object(self.api.opener, "open", side_effect=exc):
                self.assertIn("Broadcast Atlas is slow to answer; try again", self.run_cli(["playlist"])[2])

    def test_surprise_bounded_requests_with_settings_and_empty_retry(self):
        self.settings.values.update(country="Estonia", language="est")
        self.settings.save()
        code, _, _, launch = self.run_cli(["surprise", "--radio"])
        self.assertEqual(code, 0)
        self.assertIn("--vid=no", launch.call_args.args[0])
        queries = [urllib.parse.parse_qs(urllib.parse.urlsplit(r[0]).query)
                   for r in self.server.requests if r[0].startswith("/api/v1/channels?")]
        self.assertEqual(len(queries), 1)
        self.assertEqual(queries[0]["country"], ["Estonia"])
        self.assertEqual(queries[0]["language"], ["est"])
        self.assertEqual(queries[0]["type"], ["radio"])
        self.assertEqual(int(queries[0]["limit"][0]), 100)
        self.server.rows, self.server.requests = [], []
        self.assertIn("No channels found", self.run_cli(["surprise", "--radio"])[1])
        self.assertLessEqual(len(self.server.requests), 3)
        self.assertEqual(sum(r[0].startswith("/api/v1/channels?") for r in self.server.requests), 1)

    def test_exact_play_and_ambiguous_nonterminal(self):
        self.server.rows = [dict(CHANNEL, name="Other"), dict(CHANNEL, name="Néws")]
        for tty in (False, True):
            code, _, _, launch = self.run_cli(["play", "news"], tty=tty)
            self.assertEqual(code, 0)
            launch.assert_called_once()
        self.server.rows *= 2
        code, out, err, launch = self.run_cli(["play", "news"])
        self.assertEqual(code, 1)
        self.assertIn("1.", out)
        self.assertIn("type the full name", err)
        launch.assert_not_called()

    def test_search_ranking_stable_and_fetches_more_than_displayed(self):
        names = ["TVLatinaSat", "NASA News", "The NASA Channel", "Nása", "Another NASA", "NASA Live"]
        self.server.rows = [dict(CHANNEL, name=n) for n in names]
        for command in ("search", "play", "radio"):
            code, out, _, launch = self.run_cli([command, "NASA", "--json"])
            self.assertEqual(code, 0)
            self.assertEqual([r["name"] for r in json.loads(out)],
                             ["Nása", "NASA News", "NASA Live", "The NASA Channel", "Another NASA", "TVLatinaSat"])
            launch.assert_not_called()
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.server.requests[-1][0]).query)
            self.assertGreater(int(query["limit"][0]), 20)
            self.assertLessEqual(int(query["limit"][0]), 60)
        self.server.rows = [dict(CHANNEL, name="News " + str(i)) for i in range(60)]
        self.assertEqual(len(json.loads(self.run_cli(["search", "news", "--json"])[1])), 20)

    def test_bad_filter_parameters_in_plain_words(self):
        for parameter, message in (("country", "Unknown country; use its name or two-letter code"),
                                   ("language", "Unknown language; use its name or three-letter code")):
            for reply in ({"parameter": parameter}, {"error": {"parameter": parameter}},
                          {"error": "Invalid parameter: " + parameter, "parameter": parameter},
                          {"error": {"code": "invalid_parameter", "message": parameter + ": unknown value"}}):
                self.server.bad_parameter = reply
                self.assertIn(message, self.run_cli(["top", "Nowhereland"])[2])
        self.server.bad_status = 404
        self.server.bad_parameter = {"error": {"code": "not_found", "message": 'Unknown country "Nowhereland"; see /api/v1/filters'}}
        self.assertIn("Unknown country; use its name", self.run_cli(["top", "Nowhereland"])[2])
        self.server.bad_parameter = {"parameter": "\x1bunknown\r"}
        self.assertNotIn("\x1b", self.run_cli(["top"])[2])

    def test_real_language_error(self):
        self.server.bad_parameter = {"error": {"code": "invalid_parameter",
            "message": 'language: unknown value "zzz"; see /api/v1/filters'}}
        self.assertIn("Unknown language; use its name or three-letter code", self.run_cli(["top"])[2])

    def test_ratings_country_code_fallback(self):
        self.server.rows = [dict(CHANNEL, country_code="IN"),
                            dict(CHANNEL, country={"name": "Estonia"}, country_code="EE")]
        code, out, err, _ = self.run_cli(["top"])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("1. News (IN)", out)
        self.assertIn("2. News (Estonia)", out)

    def test_country_radio_labels_and_terminal_width(self):
        self.server.rows = [dict(CHANNEL, country={"name": "Estonia", "code": "EE"}),
                            dict(CHANNEL, name="Jazz24", type="radio", country={"name": "United States"}),
                            dict(CHANNEL, name="長" * 200)]
        with mock.patch.object(b.shutil, "get_terminal_size", return_value=os.terminal_size((40, 20))):
            _, out, _, _ = self.run_cli(["search", "news"])
        lines = out.splitlines()
        self.assertIn("1. News (Estonia)", lines)
        self.assertIn("2. Jazz24 (United States, radio)", lines)
        self.assertTrue(lines[2].endswith("…"))
        self.assertLessEqual(sum(2 if b.unicodedata.east_asian_width(c) in "WF" else 1 for c in lines[2]), 40)

    def test_help_usage_examples_and_unknown_command(self):
        out = self.run_cli(["help"])[1]
        for usage in ("search WORDS", "radio [WORDS]", "top [COUNTRY]", "playlist [COUNTRY] [-o FILE]"):
            self.assertIn(usage, out)
        self.assertIn("batlas play", out)
        self.assertIn("batlas radio", out)
        code, out, err, _ = self.run_cli(["nonexistent-command"])
        self.assertEqual(code, 1)
        self.assertIn("batlas help", err)
        self.assertNotIn("usage:", out + err)

    def test_radio_stop_hint_and_interrupt_terminates_player(self):
        process = mock.Mock()
        process.wait.side_effect = [KeyboardInterrupt(), 0]
        code, out, err, _ = self.run_cli(["radio"], "1\n", tty=True, process=process)
        self.assertEqual(code, 130)
        self.assertIn("Press Ctrl+C to stop", out)
        self.assertNotIn("Traceback", err)
        process.terminate.assert_called_once()

    def test_interrupt_keeps_counted_minutes_and_stops_player(self):
        self.settings.values["count_minutes"] = "yes"
        self.settings.save()
        clock = [0]
        process, ipc = mock.Mock(), mock.Mock()
        ipc.snapshot.side_effect = lambda: dict(ACTIVE, **{"time-pos": clock[0]})
        def sleep(_):
            clock[0] += 1
            if clock[0] == 66:
                raise KeyboardInterrupt()
        watcher = b.watch_player
        def watch(*args):
            return watcher(*args, sleep=sleep, monotonic=lambda: clock[0])
        with mock.patch.object(b, "watch_player", side_effect=watch), \
             mock.patch.object(b, "MpvIPC", return_value=ipc), \
             mock.patch.object(b.Api, "now", side_effect=lambda: 1800000000 + clock[0]):
            process.poll.return_value = None
            # run_cli sets poll=0; retain a running process through a side effect.
            process.poll.side_effect = lambda: None
            code, _, err, _ = self.run_cli(["play", "news"], process=process)
        self.assertEqual(code, 130)
        self.assertEqual(err, "")
        process.terminate.assert_called_once()
        reports = [r[1] for r in self.server.requests if r[0] == "/api/v1/report"]
        self.assertEqual([r["entries"] for r in reports], [[{"channel": "news", "minutes": 1}]])
        ipc.close.assert_called_once()

    @unittest.skipIf(os.name == "nt", "Unix file modes")
    def test_playlist_uses_normal_permissions_settings_stay_private(self):
        normal = Path(self.temp.name) / "normal"
        normal.write_text("normal")
        destination = normal.with_suffix(".m3u")
        self.assertEqual(self.run_cli(["playlist", "-o", str(destination)])[0], 0)
        self.assertEqual(destination.stat().st_mode & 0o777, normal.stat().st_mode & 0o777)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_list_commands_json_and_empty(self):
        for command in ("search", "radio", "top", "now"):
            argv = [command] + (["news"] if command == "search" else []) + ["--json"]
            with self.subTest(command=command):
                code, out, err, launch = self.run_cli(argv)
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out)[0]["name"], "News")
                self.assertEqual(err, "")
                launch.assert_not_called()
                self.server.rows = []
                self.assertEqual(json.loads(self.run_cli(argv)[1]), [])
                self.server.rows = [dict(CHANNEL)]

    def test_selection_and_no_result(self):
        self.server.rows *= 2
        code, out, _, launch = self.run_cli(["search", "news"], "2\n", tty=True)
        self.assertEqual(code, 0)
        self.assertIn("2. News", out)
        self.assertEqual(launch.call_args.args[0][-2:], ["--", STREAMS[0]["url"]])
        self.assertEqual(self.run_cli(["play", "news"], "x\n", tty=True)[0], 1)
        self.server.rows = []
        self.assertIn("No channels found", self.run_cli(["play", "nothing"])[1])

    def test_first_stream_explicit_second_and_quick_failure(self):
        for index in (1, 2):
            result = self.run_cli(["play", "news", "--stream", str(index)])
            self.assertEqual(result[0], 0)
            self.assertEqual(result[3].call_count, 1)
            self.assertEqual(result[3].call_args.args[0][-1], STREAMS[index - 1]["url"])
        self.assertEqual(self.run_cli(["play", "news", "--stream", "0"])[0], 1)
        process = mock.Mock()
        # run_cli normally sets a successful wait; use its return-value side effect.
        process.wait.side_effect = [1]
        code, out, _, launch = self.run_cli(["play", "news"], process=process)
        self.assertEqual(code, 1)
        self.assertIn("stopped with an error", out)
        self.assertIn("Other stream 2", out)
        self.assertEqual(launch.call_count, 1)

    def test_radio_and_surprise(self):
        code, _, _, launch = self.run_cli(["radio", "jazz"], "1\n", tty=True)
        self.assertEqual(code, 0)
        self.assertIn("--vid=no", launch.call_args.args[0])
        self.assertIn("type=radio", self.server.requests[0][0])
        self.assertEqual(self.run_cli(["surprise", "--radio"])[0], 0)
        self.server.rows = []
        self.assertIn("No channels found", self.run_cli(["surprise"])[1])

    def test_country_queries_and_playlist(self):
        self.run_cli(["top", "United", "States", "--json"])
        self.assertIn("country=United+States", self.server.requests[0][0])
        self.run_cli(["now", "US", "--json"])
        self.assertIn("country=US", self.server.requests[-1][0])
        for country in (["US"], ["United", "States"], []):
            code, out, _, _ = self.run_cli(["playlist"] + country)
            self.assertEqual(code, 0)
            self.assertTrue(out.startswith("#EXTM3U\n"))
        destination = Path(self.temp.name) / "test.m3u"
        self.assertEqual(self.run_cli(["playlist", "US", "-o", str(destination)])[0], 0)
        self.assertIn("#EXTM3U", destination.read_text())
        self.assertEqual(self.run_cli(["playlist", "Atlantis"])[0], 1)

    def test_browser_only_on_our_page(self):
        self.server.streams = []
        for platform in ("youtube", "twitch"):
            self.server.pages = [{"platform": platform, "url": "https://foreign.example"}]
            with mock.patch.object(b.webbrowser, "open") as browser:
                self.assertEqual(self.run_cli(["play", "news"])[0], 0)
                browser.assert_called_once_with(CHANNEL["url"])
        self.server.pages = []
        self.assertIn("no playable streams", self.run_cli(["play", "news"])[2])

    def test_control_codes_and_option_url(self):
        self.server.rows[0]["name"] = "\x1b[31mNews\r\x00\x9b!\u202e"
        code, out, _, _ = self.run_cli(["search", "news"])
        self.assertEqual(code, 0)
        for char in ("\x1b", "\r", "\x00", "\x9b", "\u202e"):
            self.assertNotIn(char, out)
        for url in ("-script=bad", "file:///etc/passwd", "https://x/\n--bad", "https://u:p@x/a"):
            self.server.streams = [{"url": url}]
            code, _, _, launch = self.run_cli(["play", "news"])
            self.assertEqual(code, 1)
            launch.assert_not_called()
        self.server.streams = [{"url": "https://station.example/--bad?x=;touch"}]
        result = self.run_cli(["play", "news"])
        self.assertEqual(result[0], 0)
        self.assertNotIn("shell", result[3].call_args.kwargs)

    def test_offline_429_and_user_agent(self):
        with mock.patch.object(self.api.opener, "open", side_effect=OSError("offline")):
            self.assertIn("check your connection", self.run_cli(["search", "news"])[2])
        self.server.busy = 1
        with mock.patch.object(b.time, "sleep") as sleep:
            self.assertEqual(self.run_cli(["search", "news", "--json"])[0], 0)
            sleep.assert_called_once_with(1)
        self.assertEqual(self.server.requests[-1][2]["User-Agent"], "batlas-cli/" + b.VERSION)
        self.server.busy = 2
        with mock.patch.object(b.time, "sleep"):
            self.assertIn("try again in", self.run_cli(["search", "news"])[2])

    def test_missing_player_and_bad_settings_config_still_opens(self):
        with mock.patch.object(b, "find_player", side_effect=b.Error("No player found. Install mpv")):
            self.assertIn("Install mpv", self.run_cli(["play", "news"])[2])
        for line in ("unknown = yes", "count_minutes = maybe", "oops"):
            self.path.write_text(line, encoding="utf-8")
            self.assertIn("line 1", self.run_cli(["search", "news"])[2])
        with mock.patch.dict(os.environ, {"EDITOR": "editor --wait"}), mock.patch.object(b.subprocess, "run") as run:
            code, out, _, _ = self.run_cli(["config"])
            self.assertEqual(code, 0)
            self.assertIn(str(self.path), out)
            self.assertEqual(run.call_args.args[0], ["editor", "--wait", str(self.path)])
        self.assertEqual(self.path.read_text(), "oops")

    def test_no_consent_means_no_reports(self):
        for choice in ("no", "ask"):
            self.settings.values["count_minutes"] = choice
            self.settings.save()
            self.assertEqual(self.run_cli(["play", "news"])[0], 0)
        self.assertFalse(any("report" in req[0] for req in self.server.requests))
        self.assertFalse(self.path.with_name("minutes.json").exists())
        self.settings.values["count_minutes"] = "no"
        self.settings.save()
        self.path.with_name("minutes.json").write_text("pending state must not even be read", encoding="utf-8")
        with mock.patch.object(b, "Reporter", side_effect=AssertionError("counting is disabled")):
            self.assertEqual(self.run_cli(["play", "news"])[0], 0)

    def test_reporting_local_api_key_permissions_backoff_and_replay(self):
        with b.Reporter(self.settings, self.api) as reporter:
            now = self.api.now()
            reporter.enqueue(now - 120, now - 1, "news", 1)
            reporter.send()
            reports = [r for r in self.server.requests if r[0] == "/api/v1/report"]
            self.assertEqual(len(reports), 1)
            self.assertEqual(reports[0][1]["entries"], [{"channel": "news", "minutes": 1}])
            self.assertEqual(reports[0][1]["key"], KEY)
            reporter.enqueue(now, now + 120, "news", 2)
            reporter.send()
            self.assertEqual(len([r for r in self.server.requests if r[0] == "/api/v1/report"]), 1)
            if os.name != "nt":
                self.assertEqual(reporter.path.stat().st_mode & 0o777, 0o600)
        with b.Reporter(self.settings, self.api) as reporter:
            self.assertEqual(reporter.state["key"], KEY)
            self.assertEqual(len(reporter.state["queue"]), 1)
            reporter.state["next_send"] = 0
            self.server.busy = 1
            reporter.send()
            self.assertEqual(len(reporter.state["queue"]), 1)
            self.assertGreaterEqual(reporter.state["next_send"], self.api.now() + 3599)

    def test_test_key_separate_and_concurrent_lock(self):
        with b.Reporter(self.settings, self.api, test=True) as reporter:
            at = self.api.now()
            reporter.enqueue(at - 65, at - 1, "news", 1)
            reporter.send()
            self.assertTrue(reporter.path.name.endswith("-test.json"))
            self.assertIn("test=1", self.server.requests[0][0])
            with self.assertRaises(b.Error):
                with b.Reporter(self.settings, self.api, test=True):
                    pass

    def test_windows_lock_refusal_is_plain_error_even_when_close_fails(self):
        lock = mock.Mock()
        lock.write.side_effect = PermissionError("locked byte")
        lock.close.side_effect = PermissionError("flush refused")
        windows = mock.Mock()
        windows.locking.side_effect = PermissionError("already locked")
        reporter = b.Reporter(self.settings, self.api)
        # Keep real filesystem setup on the host before imitating Windows.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(b.os, "name", "nt"), \
                mock.patch.object(b.os, "open", return_value=123), \
                mock.patch.object(b.os, "fdopen", return_value=lock) as opened, \
                mock.patch.object(b, "private_file"), \
                mock.patch.dict(sys.modules, {"msvcrt": windows}):
            with self.assertRaisesRegex(b.Error, "another player may be counting"):
                reporter.__enter__()
        opened.assert_called_once_with(123, "r+b", buffering=0)
        lock.write.assert_not_called()
        windows.locking.assert_called_once_with(lock.fileno.return_value, windows.LK_NBLCK, 1)
        lock.close.assert_called_once()
        self.assertIsNone(reporter.lock)

    def test_readme_install_is_ready_for_publication(self):
        readme = Path(__file__).with_name("README.md").read_text(encoding="utf-8")
        self.assertIn("pipx install batlas", readme)
        self.assertLess(readme.index("pipx install batlas"), readme.index("Or download `batlas.py`"))
        for stale in ("not on PyPI", "awaiting review", "The master copy", "publication require owner approval"):
            self.assertNotIn(stale, readme)

    def test_short_sessions_merge_but_uncertain_report_is_immutable(self):
        with b.Reporter(self.settings, self.api) as reporter:
            at = self.api.now() - 600
            reporter.enqueue(at, at + 120, "news", 2)
            reporter.enqueue(at + 120, at + 240, "news", 2)
            self.assertEqual(len(reporter.state["queue"]), 1)
            self.assertEqual(reporter.state["queue"][0]["entries"][0]["minutes"], 4)
            self.server.busy = 1
            with contextlib.redirect_stderr(io.StringIO()):
                reporter.send()
            unanswered = json.dumps(reporter.state["queue"][0], sort_keys=True)
            reporter.enqueue(at + 240, at + 360, "news", 2)
            self.assertEqual(len(reporter.state["queue"]), 2)
            self.assertEqual(json.dumps(reporter.state["queue"][0], sort_keys=True), unanswered)
            reporter.enqueue(at + 360, at + 480, "another-channel", 2)
            self.assertEqual(len(reporter.state["queue"]), 2)
            reporter.validate()

    def test_reporting_bad_state_fails_closed(self):
        for data in ("broken", "null", '{"key": "oops"}', json.dumps({"key": KEY, "next_send": "soon", "end": 0, "queue": [], "inflight": False})):
            self.path.with_name("minutes.json").write_text(data, encoding="utf-8")
            with self.assertRaises(b.Error):
                with b.Reporter(self.settings, self.api):
                    pass
        self.assertEqual(self.server.requests, [])

    def test_key_latency_does_not_shorten_hour_between_reports(self):
        clock = [1800000000]
        api = mock.Mock()
        api.now.side_effect = lambda: clock[0]
        def request(path, params=None, body=None):
            if path.endswith("/key"):
                clock[0] += 30
                return {"key": KEY, "test": False}
            return {"report_id": "stand-in", "key": KEY}
        api.request.side_effect = request
        with b.Reporter(self.settings, api) as reporter:
            reporter.enqueue(clock[0] - 120, clock[0], "news", 2)
            reporter.send()
            self.assertEqual(reporter.state["next_send"], clock[0] + 3600)

    def test_expired_reports_are_removed_without_sending(self):
        with b.Reporter(self.settings, self.api) as reporter:
            now = self.api.now()
            reporter.enqueue(now - 172900, now - 172800, "news", 1)
            reporter.send()
            self.assertEqual(reporter.state["queue"], [])
            self.assertEqual(json.loads(reporter.path.read_text())["queue"], [])
        self.assertEqual(self.server.requests, [])


class UnitTests(unittest.TestCase):
    def test_settings_consent_once_default_no(self):
        with tempfile.TemporaryDirectory() as directory:
            for answer, expected in (("yes\n", True), ("\n", False), ("no\n", False), ("", False)):
                settings = b.Settings(Path(directory) / "config")
                settings.values["count_minutes"] = "ask"
                with mock.patch.object(sys, "stdin", Terminal(answer)), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(settings.consent(), expected)
                with mock.patch("builtins.input", side_effect=AssertionError("asked twice")):
                    self.assertEqual(settings.consent(), expected)
                self.assertEqual(b.Settings(settings.path).values["count_minutes"], "yes" if expected else "no")

    def test_consent_cannot_be_saved_means_no_counting(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = b.Settings(Path(directory) / "config")
            with mock.patch.object(sys, "stdin", Terminal("yes\n")), \
                 mock.patch.object(settings, "save", side_effect=OSError("read-only")), \
                 contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertFalse(settings.consent())

    def test_auto_detection_and_player_options(self):
        for name in ("mpv", "vlc", "iina", "ffplay"):
            with mock.patch.object(b.shutil, "which", side_effect=lambda n: "/bin/" + n if n == name else None):
                self.assertEqual(b.find_player("")[0], "/bin/" + name)
            args = b.player_args([name], STREAMS[0]["url"], radio=name != "iina")
            self.assertEqual(args[-1], STREAMS[0]["url"])
        with self.assertRaisesRegex(b.Error, "Radio without a window"):
            b.player_args(["iina"], STREAMS[0]["url"], radio=True)
        if os.name == "nt":
            with tempfile.TemporaryDirectory() as directory:
                installed = Path(directory) / "VideoLAN/VLC/vlc.exe"
                installed.parent.mkdir(parents=True)
                installed.touch()
                with mock.patch.dict(os.environ, {"ProgramFiles": directory}), mock.patch.object(b.shutil, "which", return_value=None):
                    self.assertEqual(b.find_player("")[0], str(installed))
        with mock.patch.object(b.shutil, "which", return_value=None), mock.patch.object(Path, "is_file", return_value=False):
            with self.assertRaisesRegex(b.Error, "Install mpv"):
                b.find_player("")

    def test_outside_redirect_and_url_rejected_before_network(self):
        for url in ("https://evil.example/a", "https://broadcastatlas.com.evil/a", "http://broadcastatlas.com/a"):
            with self.assertRaises(b.Error):
                b.Api().request(url)
        with self.assertRaises(b.Error):
            b.OwnRedirect().redirect_request(urllib.request.Request(b.SITE), None, 302, "", {}, "https://foreign.example")

    def test_counter_all_playback_states_and_cap(self):
        counter = b.MinuteCounter(0)
        for second in range(10801):
            counter.sample(second, dict(ACTIVE, **{"time-pos": second}))
        self.assertEqual(counter.minutes, 180)
        for second in range(10801, 12001):
            counter.sample(second, dict(ACTIVE, **{"time-pos": second}))
        self.assertEqual(counter.minutes, 180)
        for state in ({"pause": True}, {"mute": True}, {"volume": 0}, {"idle-active": True}, {"paused-for-cache": True}):
            counter = b.MinuteCounter(0)
            for second in range(181):
                counter.sample(second, dict(ACTIVE, **{"time-pos": second}, **(state if 60 <= second <= 120 else {})))
            self.assertEqual(counter.minutes, 0, state)

    def test_counter_stall_seek_unknown_and_gap(self):
        for position in (lambda n: 0, lambda n: n * 50, lambda n: -n):
            counter = b.MinuteCounter(0)
            for second in range(200):
                counter.sample(second, dict(ACTIVE, **{"time-pos": position(second)}))
            self.assertEqual(counter.minutes, 0)
        counter = b.MinuteCounter(0)
        counter.sample(0, ACTIVE)
        counter.sample(60, dict(ACTIVE, **{"time-pos": 60}))
        counter.sample(61, None)
        self.assertEqual(counter.minutes, 0)

    def test_real_ipc_stand_in_mpv(self):
        with tempfile.TemporaryDirectory() as directory:
            address = mpv_address(directory)
            ready = threading.Event()
            failures = []

            def serve():
                try:
                    with mpv_connection(address, ready) as stream:
                        for state in (ACTIVE, dict(ACTIVE, pause=True), dict(ACTIVE, mute=True), dict(ACTIVE, volume=0)):
                            for _ in ACTIVE:
                                request = json.loads(stream.readline())
                                prop = request["command"][1]
                                reply = {"request_id": request["request_id"], "error": "success", "data": state[prop]}
                                stream.write((json.dumps(reply) + "\n").encode())
                except Exception as exc:
                    failures.append(exc)

            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            self.assertTrue(ready.wait(2))
            ipc = b.MpvIPC(address)
            try:
                self.assertEqual(ipc.snapshot(), ACTIVE)
                self.assertTrue(ipc.snapshot()["pause"])
                self.assertTrue(ipc.snapshot()["mute"])
                self.assertEqual(ipc.snapshot()["volume"], 0)
            finally:
                ipc.close()
                thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(failures, [])

    def test_partial_ipc_reply_times_out_without_counting(self):
        with tempfile.TemporaryDirectory() as directory:
            address = mpv_address(directory)
            ready, finish = threading.Event(), threading.Event()
            failures = []
            def serve():
                try:
                    with mpv_connection(address, ready) as stream:
                        stream.readline()
                        stream.write(b'{"request_id":1')
                        finish.wait(3)
                except Exception as exc:
                    failures.append(exc)
            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            self.assertTrue(ready.wait(2))
            ipc = b.MpvIPC(address)
            started = time.monotonic()
            try:
                self.assertIsNone(ipc.snapshot())
                self.assertLess(time.monotonic() - started, 2)
            finally:
                ipc.close()
                finish.set()
                thread.join(2)
            self.assertEqual(failures, [])

    def test_watch_loop_reports_exact_minutes_and_stops(self):
        clock = [0]
        process = mock.Mock()
        process.poll.side_effect = lambda: None if clock[0] <= 10900 else 0
        ipc = mock.Mock()
        ipc.snapshot.side_effect = lambda: dict(ACTIVE, **{"time-pos": clock[0]})
        api = mock.Mock()
        api.now.side_effect = lambda: 1800000000 + clock[0]
        reporter = mock.Mock(api=api, state={"end": 0})
        def sleep(_):
            clock[0] += 1
        b.watch_player(process, ipc, reporter, "news", sleep=sleep, monotonic=lambda: clock[0])
        self.assertEqual(sum(call.args[3] for call in reporter.enqueue.call_args_list), 180)
        self.assertEqual(clock[0], 10801)
        ipc.close.assert_called_once()

    def test_watcher_pause_mute_and_zero_volume_report_exactly(self):
        clock = [0]
        api, process, ipc = mock.Mock(), mock.Mock(), mock.Mock()
        api.now.side_effect = lambda: 1800000000 + clock[0]
        process.poll.side_effect = lambda: None if clock[0] <= 421 else 0
        def snapshot():
            state = dict(ACTIVE, **{"time-pos": clock[0]})
            if 121 <= clock[0] <= 180:
                state["pause"] = True
            elif 181 <= clock[0] <= 240:
                state["mute"] = True
            elif 241 <= clock[0] <= 300:
                state["volume"] = 0
            return state
        ipc.snapshot.side_effect = snapshot
        reporter = mock.Mock(api=api, state={"end": 0})
        def sleep(_):
            clock[0] += 1
        b.watch_player(process, ipc, reporter, "news", sleep=sleep, monotonic=lambda: clock[0])
        self.assertEqual(reporter.enqueue.call_args.args[3], 4)

    def test_windows_command_quoting(self):
        with mock.patch.object(b.os, "name", "nt"):
            self.assertEqual(b.command_words('"C:\\Program Files\\mpv\\mpv.exe" --cache=yes'),
                             ["C:\\Program Files\\mpv\\mpv.exe", "--cache=yes"])

    def test_extensions_builtin_precedence_and_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            ext = Path(directory) / ("batlas-party.exe" if os.name == "nt" else "batlas-party")
            ext.write_text("", encoding="utf-8")
            ext.chmod(0o755)
            built = Path(directory) / "batlas-search"
            built.write_text("", encoding="utf-8")
            built.chmod(0o755)
            with mock.patch.object(os, "get_exec_path", return_value=[directory]):
                self.assertNotIn("search", b.extensions())
                self.assertEqual(b.extensions()["party"], str(ext.resolve()))
                with mock.patch.object(b.subprocess, "call", return_value=7) as run:
                    self.assertEqual(b.main(["party", "a b", ";"]), 7)
                    run.assert_called_once_with([str(ext.resolve()), "a b", ";"])
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    b.help_command(None)
                self.assertIn("not from Broadcast Atlas", out.getvalue())


def report_fixture():
    """Pass an actual counter/reporter payload to the site's TypeScript parser."""
    import datetime as dt
    clock = [0]
    start = dt.datetime(2026, 12, 28, 12, tzinfo=dt.timezone.utc).timestamp()
    process, ipc, api = mock.Mock(), mock.Mock(), mock.Mock()
    process.poll.side_effect = lambda: None if clock[0] <= 120 else 0
    ipc.snapshot.side_effect = lambda: dict(ACTIVE, **{"time-pos": clock[0]})
    api.now.side_effect = lambda: start + clock[0]
    def request(path, params=None, body=None):
        if path.endswith("/key"):
            return {"key": KEY, "test": False}
        print(json.dumps(body))
        return {"key": KEY, "report_id": "fixture"}
    api.request.side_effect = request
    def sleep(_):
        clock[0] += 1
    with tempfile.TemporaryDirectory() as directory:
        with b.Reporter(b.Settings(Path(directory) / "config"), api) as reporter:
            b.watch_player(process, ipc, reporter, "news", sleep=sleep, monotonic=lambda: clock[0])


if __name__ == "__main__":
    if sys.argv[1:] == ["--report-fixture"]:
        report_fixture()
    else:
        unittest.main()
