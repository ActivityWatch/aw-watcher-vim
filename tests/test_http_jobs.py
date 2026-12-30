"""Exercise real editor job callbacks against a local HTTP server.

Run with: python3 -m unittest discover -s tests -v
Set AW_TEST_EDITORS to a path-separated list to override vim/nvim discovery.
"""

import fcntl
import json
import os
from pathlib import Path
import pty
import re
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import termios
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PLUGIN = Path(__file__).resolve().parents[1] / "plugin/activitywatch.vim"


def _vim_str(value):
    """Single-quoted Vim string literal for a path (quotes doubled)."""
    return "'" + str(value).replace("'", "''") + "'"


EDITORS = list(
    dict.fromkeys(
        os.environ["AW_TEST_EDITORS"].split(os.pathsep)
        if "AW_TEST_EDITORS" in os.environ
        else (
            str(Path(editor).resolve())
            for editor in (shutil.which("vim"), shutil.which("nvim"))
            if editor
        )
    )
)


class HTTPJobsTest(unittest.TestCase):
    def setUp(self):
        if not EDITORS:
            self.skipTest("Vim or Neovim is required")

    def serve(self, respond):
        """Serve POSTs on an OS-chosen port; respond(path) returns the status."""
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                requests.append(self.path)
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(respond(self.path))
                self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            thread.join()
            server.server_close()

        self.addCleanup(stop)
        return server.server_port, requests

    def run_editor(
        self,
        editor,
        port,
        curl_script=None,
        api_timeout="1",
        commands=None,
        settings=(),
        proxy=None,
    ):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = root / "result.json"
            script = root / "probe.vim"
            script.write_text(
                "\n".join(
                    [
                        "set nomore",
                        "let g:aw_apiurl_host = '127.0.0.1'",
                        f"let g:aw_apiurl_port = {port}",
                        f"let g:aw_api_timeout = {api_timeout}",
                        "let g:aw_hostname = 'http-job-test'",
                        *settings,
                        f"execute 'source ' . fnameescape({_vim_str(PLUGIN)})",
                        *(
                            commands
                            or ["AWStart", "sleep 500m", "AWHeartbeat", "sleep 500m"]
                        ),
                        f"call writefile([json_encode({{'messages': execute('messages'), 'status': execute('AWStatus'), 'error': v:errmsg, 'vars': get(g:, 'aw_test', {{}})}})], {_vim_str(result)})",
                        "qa!",
                    ]
                )
                + "\n"
            )
            env = os.environ.copy()
            if proxy is None:
                env["NO_PROXY"] = "127.0.0.1"
            else:
                env.pop("NO_PROXY", None)
                env.pop("no_proxy", None)
                env["http_proxy"] = proxy
            if curl_script is not None:
                curl = root / "curl"
                curl.write_text(curl_script)
                curl.chmod(0o755)
                env["PATH"] = str(root)
            version = subprocess.check_output([editor, "--version"], env=env, text=True)
            mode = ["--headless"] if version.startswith("NVIM") else ["-es"]
            process = subprocess.run(
                [editor, *mode, "-u", "NONE", "-n", "-S", str(script)],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertTrue(result.exists(), process.stderr)
            return json.loads(result.read_text())

    def test_refused_connection_reports_endpoint_and_curl_error(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            for editor in EDITORS:
                with self.subTest(editor=editor):
                    result = self.run_editor(editor, port)
                    self.assertIn(
                        f"http://127.0.0.1:{port}/api/0/buckets/", result["messages"]
                    )
                    self.assertIn("curl: (7)", result["messages"])
                    self.assertIn("running: 0", result["status"])

    def test_reconnects_when_the_server_starts_later(self):
        # The editor is often open before aw-server (autostart) or while it
        # restarts: say so once, then log again without :AWStart.
        for editor in EDITORS:
            with self.subTest(editor=editor), tempfile.TemporaryDirectory() as d:
                up = Path(d) / "up"
                curl = f"#!/bin/sh\n[ -e {up} ] && printf 200 && exit\nprintf 000\nexit 7\n"
                beat = ["AWHeartbeat", "sleep 200m"]
                result = self.run_editor(
                    editor,
                    5600,
                    curl,
                    commands=[
                        "AWStart",
                        "sleep 200m",
                        *["sleep 1100m", *beat] * 2,
                        "let g:aw_test = {'down': execute('AWStatus')}",
                        f"call writefile([], {_vim_str(up)})",
                        "sleep 1100m",
                        *beat,
                    ],
                    settings=["let g:aw_retry_interval = 1"],
                )
                self.assertIn("running: 0", result["vars"]["down"])
                self.assertIn("running: 1", result["status"])
                self.assertEqual(1, result["messages"].count("Failed to connect"))

    def test_server_error_on_bucket_create_retries_until_it_answers(self):
        # aw-server often answers 5xx while it is still starting: the create
        # sent by :AWStart must be retried, and the message must not claim that
        # heartbeats continue when none are being sent.
        for editor in EDITORS:
            with self.subTest(editor=editor), tempfile.TemporaryDirectory() as d:
                up = Path(d) / "up"
                curl = f"#!/bin/sh\n[ -e {up} ] && printf 200 && exit\nprintf 503\n"
                beat = ["AWHeartbeat", "sleep 200m"]
                result = self.run_editor(
                    editor,
                    5600,
                    curl,
                    commands=[
                        "AWStart",
                        "sleep 200m",
                        *["sleep 1100m", *beat] * 2,
                        "let g:aw_test = {'down': execute('AWStatus')}",
                        f"call writefile([], {_vim_str(up)})",
                        "sleep 1100m",
                        *beat,
                    ],
                    settings=["let g:aw_retry_interval = 1"],
                )
                self.assertIn("running: 0", result["vars"]["down"])
                self.assertIn("running: 1", result["status"])
                self.assertEqual(1, result["messages"].count("status code 503"))
                self.assertNotIn("Heartbeats continue", result["messages"])

    def test_stop_ends_the_retries(self):
        for editor in EDITORS:
            with self.subTest(editor=editor), tempfile.TemporaryDirectory() as d:
                calls = Path(d) / "calls"
                self.run_editor(
                    editor,
                    5600,
                    f"#!/bin/sh\necho x >> {calls}\nprintf 000\nexit 7\n",
                    commands=[
                        "AWStart",
                        "sleep 200m",
                        "AWStop",
                        "sleep 1100m",
                        "AWHeartbeat",
                        "sleep 200m",
                    ],
                    settings=["let g:aw_retry_interval = 1"],
                )
                self.assertEqual("x\n", calls.read_text())

    def test_empty_stdout_reports_error_without_missing_dictionary_key(self):
        for editor in EDITORS:
            with self.subTest(editor=editor):
                result = self.run_editor(
                    editor,
                    5600,
                    "#!/bin/sh\necho 'curl diagnostic with no stdout' >&2\nexit 7\n",
                )
                self.assertNotIn("E716", result["messages"])
                self.assertIn("curl diagnostic with no stdout", result["messages"])
                self.assertIn("running: 0", result["status"])

    def test_status_code_split_across_stdout_callbacks(self):
        # Neovim only: on_stdout delivers a partial line as separate callbacks
        # ('2', then '01'), so `.=` is load-bearing. Vim's job_start defaults
        # to out_mode "nl", which hands a newline-less status to out_cb as one
        # piece, so no fake curl can split it and the test would pass
        # vacuously there. Verified with Vim 9.1 and nvim: changing `.=` to `=`
        # in HTTPPostOnStdoutNeovim fails this test; the same change in
        # HTTPPostOnStdoutVim fails nothing, because it cannot misbehave.
        neovim = [
            e
            for e in EDITORS
            if subprocess.check_output([e, "--version"], text=True).startswith("NVIM")
        ]
        if not neovim:
            self.skipTest("Neovim is required")
        for editor in neovim:
            with self.subTest(editor=editor):
                result = self.run_editor(
                    editor,
                    5600,
                    "#!/bin/sh\nprintf 2\n/bin/sleep 0.1\nprintf 01\n",
                )
                self.assertIn("running: 1", result["status"])
                self.assertEqual("", result["error"])

    def test_float_api_timeout_starts_plugin(self):
        # The README documents `2.0`; a Float in the job argv used to raise E806.
        # Succeed only when curl receives the timeout as the plain value `0.5`.
        curl = '#!/bin/sh\ncase "$*" in *"-m 0.5 "*) printf 200;; esac\n'
        for editor in EDITORS:
            for value in ("0.5", "'0.5'"):
                with self.subTest(editor=editor, value=value):
                    result = self.run_editor(editor, 5600, curl, api_timeout=value)
                    self.assertNotIn("E806", result["messages"])
                    self.assertIn("running: 1", result["status"])

    def test_http_success_and_rejection(self):
        for status in (201, 503):
            requests = []

            class Handler(BaseHTTPRequestHandler):
                def do_POST(self):
                    requests.append(self.path)
                    self.rfile.read(int(self.headers["Content-Length"]))
                    self.send_response(status)
                    self.end_headers()

                def log_message(self, *args):
                    pass

            with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    for editor in EDITORS:
                        with self.subTest(editor=editor, status=status):
                            requests.clear()
                            result = self.run_editor(editor, server.server_port)
                            if status == 201:
                                self.assertIn("running: 1", result["status"])
                                self.assertEqual("", result["error"])
                                self.assertTrue(
                                    any("/heartbeat?" in path for path in requests)
                                )
                            else:
                                self.assertIn("status code 503", result["messages"])
                                self.assertIn("running: 0", result["status"])
                finally:
                    server.shutdown()
                    thread.join()

    # Send a heartbeat right away by changing the reported language, instead of
    # waiting out the plugin's one-heartbeat-per-second throttle.
    HEARTBEATS = [f"set filetype=lang{n}\nAWHeartbeat\nsleep 400m" for n in range(1, 4)]

    def test_deleted_bucket_is_recreated_once_without_errors(self):
        # The bucket disappears after the first heartbeat, as when it is deleted
        # in the web UI or aw-server restarts onto a fresh database.
        state = {"bucket": False, "heartbeats": 0}

        def respond(path):
            if "/heartbeat?" not in path:
                state["bucket"] = True
                return 200
            state["heartbeats"] += 1
            if state["heartbeats"] == 1:
                state["bucket"] = False
                return 200
            return 200 if state["bucket"] else 404

        port, requests = self.serve(respond)
        commands = ["AWStart", "sleep 500m", *self.HEARTBEATS]
        for editor in EDITORS:
            with self.subTest(editor=editor):
                requests.clear()
                state.update(bucket=False, heartbeats=0)
                result = self.run_editor(editor, port, commands=commands)
                creates = [path for path in requests if "/heartbeat?" not in path]
                self.assertEqual(2, len(creates), requests)
                self.assertNotIn("status code", result["messages"])
                self.assertEqual("", result["error"])
                self.assertIn("running: 1", result["status"])
                # Heartbeats resume against the re-created bucket.
                self.assertTrue(requests[-1].endswith("/heartbeat?pulsetime=180"))

    def test_heartbeat_rejection_disconnects_with_one_error(self):
        # A bucket that cannot be re-created (404 persists) and any other
        # refusal stop heartbeats instead of erroring on every cursor move.
        for status in (404, 400):
            port, requests = self.serve(
                lambda path, status=status: status if "/heartbeat?" in path else 200
            )
            commands = ["AWStart", "sleep 500m", *self.HEARTBEATS]
            for editor in EDITORS:
                with self.subTest(editor=editor, status=status):
                    requests.clear()
                    result = self.run_editor(editor, port, commands=commands)
                    self.assertEqual(
                        1, result["messages"].count(f"status code {status}")
                    )
                    self.assertIn(":AWStart", result["messages"])
                    self.assertNotIn(":AWStop", result["messages"])
                    self.assertIn("running: 0", result["status"])
                    heartbeats = [p for p in requests if "/heartbeat?" in p]
                    self.assertEqual(1 if status == 400 else 2, len(heartbeats))

    def test_server_error_keeps_heartbeats_with_one_message(self):
        # A 5xx can pass (a restart, a full disk): heartbeats continue and the
        # error is shown once, not on every heartbeat.
        port, requests = self.serve(
            lambda path: 500 if "/heartbeat?" in path else 200
        )
        commands = ["AWStart", "sleep 500m", *self.HEARTBEATS]
        for editor in EDITORS:
            with self.subTest(editor=editor):
                requests.clear()
                result = self.run_editor(editor, port, commands=commands)
                self.assertEqual(1, result["messages"].count("status code 500"))
                self.assertIn("running: 1", result["status"])
                heartbeats = [p for p in requests if "/heartbeat?" in p]
                # One more comes when git has answered with the branch
                self.assertGreaterEqual(len(heartbeats), len(self.HEARTBEATS))

    def test_stop_wins_over_late_success_reply(self):
        # A heartbeat sent just before :AWStop (e.g. by CmdlineEnter when
        # :AWStop is mapped) must not reconnect the plugin when it succeeds.
        def respond(path):
            if "/heartbeat?" in path:
                time.sleep(0.5)
            return 200

        port, requests = self.serve(respond)
        commands = [
            "AWStart",
            "sleep 500m",
            "AWHeartbeat",
            "AWStop",
            "sleep 1000m",
            "let g:aw_test = {'stopped': execute('AWStatus')}",
            "AWStart",
            "sleep 500m",
        ]
        for editor in EDITORS:
            with self.subTest(editor=editor):
                requests.clear()
                result = self.run_editor(editor, port, commands=commands)
                self.assertIn("running: 0", result["vars"]["stopped"])
                self.assertIn("running: 1", result["status"])
                self.assertEqual("", result["error"])

    def test_heartbeat_rejection_wins_over_late_success_reply(self):
        # An in-flight heartbeat that succeeds after a 4xx disables logging
        # must not silently reconnect the plugin.
        state = {"heartbeats": 0}

        def respond(path):
            if "/heartbeat?" not in path:
                return 200
            state["heartbeats"] += 1
            if state["heartbeats"] == 1:
                time.sleep(0.5)
                return 200
            return 400

        port, requests = self.serve(respond)
        commands = [
            "AWStart",
            "sleep 500m",
            "AWHeartbeat",
            "edit other.py",
            "AWHeartbeat",
            "sleep 1000m",
        ]
        for editor in EDITORS:
            with self.subTest(editor=editor):
                requests.clear()
                state["heartbeats"] = 0
                result = self.run_editor(editor, port, commands=commands)
                self.assertIn("status code 400", result["messages"])
                self.assertIn("running: 0", result["status"])

    def test_local_server_is_reached_despite_a_proxy(self):
        port, requests = self.serve(lambda path: 200)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))  # bound, not listening: refuses
            proxy = f"http://127.0.0.1:{sock.getsockname()[1]}"
            for editor in EDITORS:
                with self.subTest(editor=editor):
                    requests.clear()
                    result = self.run_editor(editor, port, proxy=proxy)
                    self.assertEqual("", result["error"])
                    self.assertTrue(any("/heartbeat?" in path for path in requests))

    def test_heartbeats_are_sent_one_after_the_other(self):
        # Parallel requests can overtake each other, and aw-server then loses
        # the time between them.
        lock = threading.Lock()
        state = {"active": 0, "most": 0}

        def respond(path):
            if "/heartbeat?" in path:
                with lock:
                    state["active"] += 1
                    state["most"] = max(state["most"], state["active"])
                time.sleep(0.2)
                with lock:
                    state["active"] -= 1
            return 200

        port, requests = self.serve(respond)
        commands = ["AWStart", "sleep 500m"]
        commands += [f"set filetype=lang{n}\nAWHeartbeat" for n in range(4)]
        commands += ["sleep 1500m"]
        for editor in EDITORS:
            with self.subTest(editor=editor):
                requests.clear()
                state.update(active=0, most=0)
                result = self.run_editor(editor, port, commands=commands)
                self.assertEqual("", result["error"])
                self.assertEqual(1, state["most"])
                self.assertGreaterEqual(
                    sum("/heartbeat?" in path for path in requests), 4
                )

    def test_time_before_a_switch_belongs_to_the_file_being_left(self):
        # Reading without a key press and then changing the window sends nothing
        # for the old file, unless the switch itself does.
        curl = '#!/bin/sh\nprintf "%s\\n" "$*" >> "${0%/*}/log"\nprintf 200\n'
        commands = [
            "AWStart",
            "sleep 300m",
            "edit old.py",
            "AWHeartbeat",
            "sleep 2100m",
            "edit new.py",
            "AWHeartbeat",
            "sleep 500m",
            "let g:aw_test = {'log': readfile($PATH . '/log')}",
        ]
        for editor in EDITORS:
            with self.subTest(editor=editor):
                result = self.run_editor(editor, 5600, curl, commands=commands)
                files = [
                    name
                    for line in result["vars"]["log"]
                    for name in ("old.py", "new.py")
                    if name in line
                ]
                self.assertEqual(["old.py", "old.py", "new.py"], files)

    def heartbeats(self, editor, commands, settings=(), curl_script=None):
        """Run the commands and return [(pulsetime, file)] of what was sent."""
        curl = curl_script or "#!/bin/sh\n@log\nprintf 200\n"
        curl = curl.replace("@log", 'printf "%s\\n" "$*" >> "${0%/*}/log"')
        commands = [*commands, "let g:aw_test = {'log': readfile($PATH . '/log')}"]
        result = self.run_editor(
            editor, 5600, curl, commands=commands, settings=settings
        )
        return [
            (float(pulsetime), Path(file).name)
            for line in result["vars"]["log"]
            for pulsetime, file in re.findall(
                r'/heartbeat\?pulsetime=(\S+) .*"file": ?"([^"]*)"', line
            )
        ]

    def check_heartbeats(self, expected, commands, **kwargs):
        for editor in EDITORS:
            with self.subTest(editor=editor):
                self.assertEqual(expected, self.heartbeats(editor, commands, **kwargs))

    # A pulsetime of 0 means that the time before the heartbeat doesn't count.
    OPEN = ["edit a.py", "AWStart", "sleep 300m"]
    LATER = ["sleep 2100m", "AWHeartbeat", "sleep 300m"]

    def test_the_open_file_is_sent_as_soon_as_the_server_answers(self):
        # Reading sends nothing else until the first key, and the time before
        # the editor was opened is not part of it.
        self.check_heartbeats([(0, "a.py")], self.OPEN)

    def test_pulsetime_can_be_set(self):
        for value in ("60", "60.0"):
            with self.subTest(value=value):
                self.check_heartbeats(
                    [(0, "a.py"), (60, "a.py")],
                    self.OPEN + self.LATER,
                    settings=[f"let g:aw_pulsetime = {value}"],
                )

    def test_time_in_another_window_does_not_count(self):
        # The time until leaving belongs to the file, the time away to nothing,
        # also when the first thing after it is another file.
        for leave, back in (("FocusLost", "FocusGained"), ("VimSuspend", "VimResume")):
            with self.subTest(leave=leave):
                self.check_heartbeats(
                    [(0, "a.py"), (180, "a.py"), (0, "b.py"), (180, "b.py")],
                    self.OPEN
                    + [f"doautocmd {leave}", "sleep 2100m", "noautocmd edit b.py"]
                    + [f"doautocmd {back}"]
                    + self.LATER,
                )

    def test_a_heartbeat_while_away_does_not_count_the_time_away(self):
        self.check_heartbeats(
            [(0, "a.py"), (180, "a.py"), (0, "a.py"), (0, "a.py")],
            self.OPEN
            + ["doautocmd FocusLost", "AWHeartbeat", "sleep 300m"]
            + ["doautocmd FocusGained", "sleep 300m"],
        )

    def test_a_terminal_that_never_reports_the_return_still_records(self):
        self.check_heartbeats(
            [(0, "a.py"), (180, "a.py"), (0, "a.py"), (180, "a.py")],
            self.OPEN + ["doautocmd FocusLost", "AWHeartbeat"] + self.LATER,
        )

    def test_a_return_without_leaving_counts_the_time_before(self):
        self.check_heartbeats(
            [(0, "a.py"), (180, "a.py")],
            self.OPEN + ["sleep 2100m", "doautocmd FocusGained", "sleep 300m"],
        )

    def test_time_while_stopped_does_not_count(self):
        self.check_heartbeats(
            [(0, "a.py"), (0, "a.py")],
            self.OPEN + ["AWStop", "sleep 2100m", "AWStart", "sleep 300m"],
        )

    def test_an_outage_is_not_credited_to_the_file_before_it(self):
        # The heartbeat at 2 s fails, b.py is opened, the server comes back.
        curl = """#!/bin/sh
case "$*" in *pulsetime=180*) [ -e "$0.up" ] || { : > "$0.up"; printf 000; exit 7; };; esac
@log
printf 200
"""
        self.check_heartbeats(
            [(0, "a.py"), (0, "b.py")],
            self.OPEN
            + ["sleep 2100m", "silent! AWHeartbeat", "silent! sleep 300m"]
            + ["edit b.py", "sleep 1100m", "AWHeartbeat", "sleep 300m"],
            curl_script=curl,
            settings=["let g:aw_retry_interval = 1"],
        )

    def test_time_away_stays_out_when_the_server_fails_on_the_return(self):
        curl = """#!/bin/sh
@log
[ -e "$0.fail" ] && { read -r _ < "$0.fail"; printf 500; exit; }
printf 200
"""
        self.check_heartbeats(
            [(0, "a.py"), (180, "a.py"), (0, "a.py"), (0, "a.py")],
            self.OPEN
            + ["doautocmd FocusLost", "sleep 300m"]
            + ["call writefile(['x'], $PATH . '/curl.fail')"]
            + ["silent! doautocmd FocusGained", "silent! sleep 300m"]
            + ["call delete($PATH . '/curl.fail')"]
            + self.LATER,
            curl_script=curl,
        )

    def test_time_away_stays_out_when_the_next_heartbeat_already_waits(self):
        # The server fails slowly: a key is pressed before its answer is there.
        curl = """#!/bin/sh
@log
[ -e "$0.fail" ] && { /bin/rm "$0.fail"; /bin/sleep 3; printf 500; exit; }
printf 200
"""
        self.check_heartbeats(
            [(0, "a.py"), (180, "a.py"), (0, "a.py"), (0, "a.py"), (180, "a.py")],
            self.OPEN
            + ["doautocmd FocusLost", "sleep 300m"]
            + ["call writefile(['x'], $PATH . '/curl.fail')"]
            + ["silent! doautocmd FocusGained", "sleep 2100m", "AWHeartbeat"]
            + ["silent! sleep 1500m"]
            + self.LATER,
            curl_script=curl,
        )

    def test_keys_in_a_terminal_count_and_its_output_does_not(self):
        for editor in EDITORS:
            with self.subTest(editor=editor), tempfile.TemporaryDirectory() as d:
                probe = "has('nvim-0.6') || exists('##KeyInputPre')"
                found = self.run_editor(
                    editor, 5600, commands=[f"let g:aw_test = {{'keys': {probe}}}"]
                )
                if not found["vars"]["keys"]:
                    self.skipTest("this Vim does not tell about keys in :terminal")
                root = Path(d)
                log = root / "log"
                log.touch()
                curl = root / "curl"
                curl.write_text(f'#!/bin/sh\necho "$*" >> {log}\nprintf 200\n')
                curl.chmod(0o755)
                # A branch would send a heartbeat of its own, without a key
                git = root / "git"
                git.write_text("#!/bin/sh\nexit 1\n")
                git.chmod(0o755)
                # Reads a line, then prints without end
                program = root / "program"
                program.write_text("read -r _\nwhile sleep 0.1; do echo out; done\n")
                script = root / "probe.vim"
                script.write_text(
                    f"execute 'source ' . fnameescape({_vim_str(PLUGIN)})\n"
                    f"autocmd VimEnter * terminal sh {program}\n"
                    "autocmd VimEnter * if has('nvim') | startinsert | endif\n"
                )

                def beats():
                    return log.read_text().count("/heartbeat?")

                env = {**os.environ, "TERM": "xterm"}
                env["PATH"] = f"{root}:{env['PATH']}"
                pid, tty = pty.fork()
                if pid == 0:
                    args = [editor, "-u", "NONE", "-n", "-S", str(script)]
                    try:
                        os.execvpe(editor, args, env)
                    finally:
                        os._exit(127)  # never go on as a second test runner
                size = struct.pack("HHHH", 24, 80, 0, 0)
                fcntl.ioctl(tty, termios.TIOCSWINSZ, size)
                reader = threading.Thread(target=self.drain, args=(tty,), daemon=True)
                reader.start()
                try:
                    deadline = time.monotonic() + 5
                    while not beats() and time.monotonic() < deadline:
                        time.sleep(0.1)
                    time.sleep(0.5)
                    before = beats()
                    for _ in range(10):
                        os.write(tty, b"x")
                        time.sleep(0.3)
                    typed = beats()
                    os.write(tty, b"\r")
                    time.sleep(0.5)
                    started = beats()
                    time.sleep(2.5)
                    printed = beats()
                finally:
                    os.kill(pid, signal.SIGKILL)
                    os.waitpid(pid, 0)
                    reader.join(5)
                    os.close(tty)
                self.assertGreater(before, 0)
                self.assertGreater(typed, before)
                self.assertEqual(started, printed)

    @staticmethod
    def drain(tty):
        try:
            while os.read(tty, 65536):
                pass
        except OSError:
            pass

    def test_branch_is_sent_without_waiting_for_a_key(self):
        # git answers after the first heartbeat of a project. The time until the
        # next key press must not go to a file without a branch.
        if not shutil.which("git"):
            self.skipTest("git is required")
        curl = '#!/bin/sh\nprintf "%s\\n" "$*" >> "${0%/*}/log"\nprintf 200\n'
        with tempfile.TemporaryDirectory() as repo:
            subprocess.run(["git", "init", "-q", repo], check=True)
            head = Path(repo, ".git/HEAD")
            head.write_text("ref: refs/heads/topic\n")
            settings = [
                "let g:log = $PATH . '/log'",
                f"let $PATH .= ':' . {_vim_str(os.environ['PATH'])}",
            ]
            commands = [
                "AWStart",
                "sleep 300m",
                f"execute 'cd ' . fnameescape({_vim_str(repo)})",
                "AWHeartbeat",
                "sleep 700m",
                "let g:aw_test = {'log': readfile(g:log)}",
            ]
            for editor in EDITORS:
                with self.subTest(editor=editor):
                    result = self.run_editor(
                        editor, 5600, curl, commands=commands, settings=settings
                    )
                    beats = [x for x in result["vars"]["log"] if "/heartbeat?" in x]
                    self.assertIn("topic", beats[-1])


if __name__ == "__main__":
    unittest.main()
