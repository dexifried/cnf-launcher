"""Discord IPC: fake Discord server (message-mode pipe on Windows, Unix
socket on Linux) vs the real DiscordPresence client and a live server."""
import ctypes
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import cnf_core as core  # noqa: E402

TEST_ID = "123456789012345678"
TEST_ID2 = "987654321098765432"


class FakeDiscord:
    def __init__(self, tmp):
        self.transport = None
        self.reader = None
        self._tmp = tmp
        if core.WINDOWS:
            self.path = rf"\\.\pipe\cnf-test-discord-{os.getpid()}"
            k32 = ctypes.WinDLL("kernel32", use_errno=True)
            k32.CreateNamedPipeW.restype = ctypes.c_void_p
            k32.CreateNamedPipeW.argtypes = [ctypes.c_wchar_p] + [ctypes.c_uint32] * 6 + [ctypes.c_void_p]
            k32.ConnectNamedPipe.restype = ctypes.c_int
            k32.ConnectNamedPipe.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            k32.DisconnectNamedPipe.restype = ctypes.c_int
            k32.DisconnectNamedPipe.argtypes = [ctypes.c_void_p]
            k32.CloseHandle.restype = ctypes.c_int
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            self.k32 = k32
            # message mode: byte-mode pipe creation fails on some Windows installs;
            # message mode carries our length-prefixed frames fine
            self.handle = k32.CreateNamedPipeW(self.path, 0x3, 0x4 | 0x2, 255, 65536, 65536, 0, None)
            if not self.handle or self.handle == core._PipeTransport._INVALID:
                raise OSError(ctypes.get_last_error(), "CreateNamedPipeW failed")
            self.listener = None
        else:
            self.path = os.path.join(tmp, "discord.sock")
            self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.listener.bind(self.path)
            self.listener.listen(5)
            self.handle = None

    def accept(self, timeout=20):
        done = {}

        def _do():
            try:
                if core.WINDOWS:
                    self.k32.DisconnectNamedPipe(self.handle)
                    if not self.k32.ConnectNamedPipe(self.handle, None):
                        err = ctypes.get_last_error()
                        if err != 535:
                            raise OSError(err, "ConnectNamedPipe failed")
                    self.transport = core._PipeTransport(self.handle)
                else:
                    self.listener.settimeout(timeout)
                    conn, _addr = self.listener.accept()
                    conn.settimeout(0.5)
                    self.transport = core._SocketTransport(conn)
                self.reader = core._IpcReader(self.transport)
                done["ok"] = True
            except Exception as err:  # noqa: BLE001 - surfaced by assertion in caller
                done["err"] = err

        thread = threading.Thread(target=_do, daemon=True)
        thread.start()
        thread.join(timeout)
        assert done.get("ok"), f"fake Discord accept failed: {done.get('err')}"
        return self

    def accept_async(self):
        result = {}

        def _run():
            try:
                self.accept()
                result["ok"] = True
            except Exception as err:  # noqa: BLE001
                result["err"] = err

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
        return thread, result

    def wait_accept(self, thread, result, timeout=25):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if result.get("ok") or result.get("err"):
                break
            time.sleep(0.1)
        assert result.get("ok"), f"client never connected: {result.get('err')}"

    def send(self, opcode, payload):
        core.DiscordPresence._send_frame(self.transport, opcode, payload)

    def read_until(self, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                return self.reader.read_frame()
            except socket.timeout:
                continue
        raise AssertionError("timed out waiting for a frame from the client")

    def expect_eof(self, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                frame = self.reader.read_frame()
                raise AssertionError(f"expected EOF, got frame {frame}")
            except socket.timeout:
                continue
            except (ConnectionError, OSError):
                return
        raise AssertionError("timed out waiting for client disconnect")

    def close(self):
        try:
            if core.WINDOWS:
                self.k32.DisconnectNamedPipe(self.handle)
                self.k32.CloseHandle(self.handle)
            else:
                if self.transport is not None:
                    try:
                        self.transport.close()
                    except Exception:
                        pass
                self.listener.close()
                os.unlink(self.path)
        except Exception:
            pass


def _readline(proc, timeout=20):
    box = {}

    def rd():
        try:
            box["line"] = proc.stdout.readline()
        except Exception:
            box["line"] = ""

    t = threading.Thread(target=rd, daemon=True)
    t.start()
    t.join(timeout)
    return box.get("line", "")


class TestDiscordIpc(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="cnf-discord-test-")
        cls.fake = FakeDiscord(cls.tmp)
        cls._old_env = os.environ.get("CNF_DISCORD_IPC")
        os.environ["CNF_DISCORD_IPC"] = cls.fake.path

    @classmethod
    def tearDownClass(cls):
        if cls._old_env is None:
            os.environ.pop("CNF_DISCORD_IPC", None)
        else:
            os.environ["CNF_DISCORD_IPC"] = cls._old_env
        cls.fake.close()

    def test_01_direct_client(self):
        idle = core.discord_activity(core.normalise({}))
        presence = core.DiscordPresence()
        presence.configure(TEST_ID, True)
        presence.update(idle)
        thread, result = self.fake.accept_async()
        presence.start()
        try:
            self.fake.wait_accept(thread, result)
            opcode, payload = self.fake.read_until()
            self.assertEqual(opcode, 0)
            self.assertEqual(payload, {"v": 1, "client_id": TEST_ID})
            # real Discord answers READY as opcode-1 DISPATCH; mirror that here
            self.fake.send(1, {"cmd": "DISPATCH", "evt": "READY",
                               "data": {"user": {"id": "1", "username": "tester"}}})
            opcode, payload = self.fake.read_until()
            self.assertEqual(opcode, 1)
            self.assertEqual(payload["cmd"], "SET_ACTIVITY")
            self.assertEqual(payload["args"]["pid"], os.getpid())
            self.assertEqual(payload["args"]["activity"], idle)
            self.fake.send(3, {"nonce": "ping-1"})
            opcode, payload = self.fake.read_until()
            self.assertEqual((opcode, payload), (4, {"nonce": "ping-1"}))
            playing = core.discord_activity(core.normalise({}), playing=True, started_at=1700000000)
            presence.update(playing)
            opcode, payload = self.fake.read_until()
            self.assertEqual(payload["args"]["activity"], playing)
            presence.configure(TEST_ID, False)
            self.fake.expect_eof()
        finally:
            presence.close()

    def test_02_server_subprocess(self):
        tmp = tempfile.mkdtemp(prefix="cnf-discord-srv-")
        larp = Path(tmp) / "Larp"
        game = Path(tmp) / "Game"
        (larp / "bin").mkdir(parents=True)
        (larp / "bin" / "larp.exe").write_text("")
        game.mkdir(parents=True)
        (game / "game_scarlett_master.exe").write_text("")
        settings = Path(tmp) / "launcher.json"
        settings.write_text(json.dumps({"larp_dir": str(larp), "game_dir": str(game),
                                         "discord_client_id": TEST_ID2, "discord_enabled": True}))
        env = dict(os.environ)
        env["CNF_DISCORD_IPC"] = self.fake.path
        proc = subprocess.Popen(
            [sys.executable, "-I", "serve.py", "--no-window", "--port", "0",
             "--stay", "--settings", str(settings)],
            cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
        try:
            thread, result = self.fake.accept_async()
            line = _readline(proc)
            m = re.search(r"127\.0\.0\.1:(\d+)", line or "")
            self.assertTrue(m, f"server did not report port: {line!r}")
            base = f"http://127.0.0.1:{m.group(1)}"
            self.fake.wait_accept(thread, result)
            opcode, payload = self.fake.read_until()
            self.assertEqual(payload.get("client_id"), TEST_ID2)
            self.fake.send(1, {"cmd": "DISPATCH", "evt": "READY",
                               "data": {"user": {"id": "1", "username": "tester"}}})
            opcode, payload = self.fake.read_until()
            self.assertEqual(payload["args"]["pid"], proc.pid)
            self.assertEqual(payload["args"]["activity"]["details"], "In CNF Launcher")

            page = None
            for _ in range(60):
                try:
                    with urllib.request.urlopen(base + "/", timeout=3) as r:
                        page = r.read().decode("utf-8")
                    break
                except Exception:
                    time.sleep(0.5)
            self.assertTrue(page)
            tok = re.search(r'name="cnf-token" content="([^"]+)"', page).group(1)

            def call(path, body=None):
                data = json.dumps(body).encode() if body is not None else None
                headers = {"X-CNF-Token": tok}
                if body is not None:
                    headers["Content-Type"] = "application/json"
                req = urllib.request.Request(base + path, data=data, headers=headers,
                                             method="POST" if body is not None else "GET")
                with urllib.request.urlopen(req, timeout=30) as r:
                    return json.loads(r.read().decode("utf-8"))

            state = call("/api/state")
            self.assertEqual(state["settings"]["discord_client_id"], TEST_ID2)
            new_settings = dict(state["settings"])
            new_settings["discord_enabled"] = False
            call("/api/settings", new_settings)
            self.fake.expect_eof()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
            if proc.stdout:
                try:
                    proc.stdout.close()
                except OSError:
                    pass


if __name__ == "__main__":
    unittest.main()
