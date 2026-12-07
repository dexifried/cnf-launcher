#!/usr/bin/env python3
"""The CNF Launcher's page and the small local server behind it.

    python -I serve.py                (Windows: Launch-CNF.bat)
    python -I serve.py --no-window --no-run --port 8790     (look at the page; nothing is ever started)

Serves index.html on http://127.0.0.1:<port> (this machine only), opens it in a window of its own and does
what the page asks: read and save the settings, and start and stop the game through bin\\larp.exe. The settings,
the command line and the checks are the functions of cnf_core.py beside this file.

Ported from the Mandy/Leonida launcher (launcher/serve.py, ProjectLeonida/mandy, GPL-3.0-or-later): the server
shape, the token checks and the window opening are theirs; the CNF settings and launch are new.

Who may ask: only a page this server handed out. Requests must name the loopback address in Host, every /api
request carries the token written into the page for this run, and the picture and event streams carry it as a
cookie. A page on another site can therefore neither read anything nor start anything.

Standard library only. Nothing is fetched from the internet: with no background picture chosen or kept, the
page draws its own art.
"""
from __future__ import annotations

import argparse
import collections
import hmac
import http.server
import importlib.util
import json
import os
import queue
import secrets
import shutil
import subprocess
import sys
import threading
import time
import webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
MAX_BODY = 16 * 1024 * 1024  # cropped avatar uploads (base64) ride along; everything else is tiny, POSTs are token-gated
MAX_PICTURE = 40 * 1024 * 1024
PICTURE_NAMES = ("background.webp", "background.png", "background.jpg", "background.jpeg")
EXTENSIONS = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}
QUIET_SECONDS = 12.0     # with no page connected for this long, and nothing running, the server ends
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}


def _load(name: str, path: str):
    """A module beside this file loaded by path (`python -I` leaves its folder off sys.path)."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


core = _load("cnf_core", os.path.join(HERE, "cnf_core.py"))


def host_allowed(host: str | None) -> bool:
    """True when a request's Host header names the loopback address (from the Mandy viewer's server).

    Browsers always send Host; a request without one comes from a local tool, not a web page, and is allowed.
    The value must be `name` or `name:port`: text after an IPv6 literal's `]` other than `:port`, a second
    colon, or a port that is not 1-5 ASCII digits up to 65535 is malformed and refused."""
    if host is None:
        return True
    host = host.strip().lower()
    if host.startswith("["):                        # [::1] or [::1]:8765
        end = host.find("]")
        if end < 0:
            return False
        name, rest = host[:end + 1], host[end + 1:]
        if rest and not rest.startswith(":"):
            return False                            # [::1]junk, [::1].
        port = rest[1:] if rest else None
    else:
        name, colon, port = host.partition(":")
        if not colon:
            port = None
        elif ":" in port:
            return False                            # a bare IPv6 address, or name:port:more
        if name.endswith("."):                      # one trailing dot: the fully qualified form
            name = name[:-1]
    # The length cap comes before int(): a port of thousands of digits would hit Python's int conversion limit.
    if port is not None and not (0 < len(port) <= 5 and port.isascii() and port.isdigit() and int(port) <= 65535):
        return False
    return name in _LOOPBACK_HOSTS


def sniff(head: bytes) -> str | None:
    """image/png, image/jpeg or image/webp from a file's first 12 bytes; None for anything else."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def picture_type(path: str) -> str | None:
    """The type of a file with a picture's name that is one by its bytes; None for anything else, so that no
    other file can be served as the background."""
    if os.path.splitext(path)[1].lower() not in (".png", ".jpg", ".jpeg", ".webp"):
        return None
    try:
        if not 0 < os.path.getsize(path) <= MAX_PICTURE:
            return None
        with open(path, "rb") as f:
            return sniff(f.read(12))
    except OSError:
        return None


def background_picture(settings: dict, folder: str | None = None) -> str:
    """The picture behind PLAY: the one chosen in Settings, else the newest background.webp, .png or .jpg in
    the launcher's settings folder (%APPDATA%\\CNFLauncher on Windows); "" when there is none."""
    chosen = str(settings.get("background", "")).strip()
    if chosen:
        return chosen if os.path.isfile(chosen) and picture_type(chosen) else ""
    found = []
    for name in PICTURE_NAMES:
        path = os.path.join(folder or core.config_dir(), name)
        try:
            if os.path.isfile(path) and picture_type(path):
                found.append((os.path.getmtime(path), path))
        except OSError:
            continue
    return max(found)[1] if found else ""


class Launcher:
    """What the page shows and what it can ask for. One job (the game) runs at a time."""

    def __init__(self, settings_path: str | None = None, can_run: bool = True):
        self.settings_path = settings_path
        self.can_run = can_run
        self.lock = threading.RLock()
        self.process: subprocess.Popen | None = None
        self.kind = ""
        self.job_state = "Ready"
        self.log: collections.deque = collections.deque(["The launcher is ready."], maxlen=2000)
        self.listeners: list[queue.Queue] = []
        self.last_seen = time.monotonic()
        self.update: dict = {"status": "idle", "message": "", "latest": "", "installed": "",
                             "asset_name": "", "asset_size": 0, "path": "", "notes": None}
        self._bg: dict[str, threading.Thread] = {}
        self._update_checked_at = 0.0
        self._gpu_cache: dict = {}
        self._gpu_at = 0.0
        self._linux_cache: dict = {}
        self._linux_at = 0.0
        self.presence = core.DiscordPresence()
        self._play_started_at = 0.0
        self._diagnosis = None
        self._save_watcher = None
        self._candidates: list[str] = []
        self._searched = False
        self._lcandidates: list[str] = []
        self._lsearched = False
        self.refresh_presence()

    # ---- what the page shows

    def settings(self) -> dict:
        return core.load_settings(self.settings_path)

    def refresh_presence(self) -> None:
        """Pushes the current Discord activity (idle vs playing) from live settings/state.

        Called on startup, game start/exit, and after settings/profile changes; the
        presence worker de-dupes unchanged payloads and reconnects on its own when
        Discord (re)starts. Preview mode (--no-run) never talks to Discord.
        """
        if not self.can_run:
            return
        settings = self.settings()
        self.presence.configure(settings.get("discord_client_id", ""), settings.get("discord_enabled", True))
        playing = bool(self._play_started_at and self.running())
        self.presence.update(core.discord_activity(
            settings, playing=playing, started_at=self._play_started_at if playing else None))
        self.presence.start()

    def _start_save_watcher(self) -> None:
        """Watches the live saves folder for autosaves while the game runs (see SaveWatcher)."""
        self._stop_save_watcher()
        settings = self.settings()
        if not settings.get("checkpoint_backups", True):
            return
        saves_dir = os.path.join(core._container_dir(core.data_dir(settings)), "saves")
        watcher = core.SaveWatcher(saves_dir, self._checkpoint_saved)
        self._save_watcher = watcher
        watcher.start()

    def _stop_save_watcher(self) -> None:
        if self._save_watcher is not None:
            self._save_watcher.stop()
            self._save_watcher = None

    def _checkpoint_saved(self) -> None:
        """An autosave settled: snapshot it so that mission point stays replayable."""
        try:
            core.snapshot_save(self.settings(), kind="checkpoint")
        except Exception as err:
            self.say(f"Checkpoint backup failed ({err}).")
            return
        self.say("Autosave detected — backed up a checkpoint you can restore from Saves.")
        self._send("state", None)

    def background(self, settings: dict) -> str:
        return background_picture(settings)

    def avatar_path(self, settings: dict, profile: dict | None = None) -> str:
        """A profile's picture: its chosen file or preset, else the tile key art; "" when neither exists."""
        if profile is None:
            profile = next((p for p in settings["profiles"] if p["id"] == settings["active_profile"]),
                           settings["profiles"][0])
        chosen = str(profile.get("avatar", "")).strip()
        if chosen.startswith("preset:"):
            name = chosen.split(":", 1)[1].strip().lower()
            if name in ("lucia", "jason"):
                preset = os.path.join(HERE, "avatars", name + ".jpg")
                if os.path.isfile(preset):
                    return preset
            chosen = ""
        if chosen and os.path.isfile(chosen) and picture_type(chosen):
            return chosen
        tile = os.path.join(HERE, "tile.jpg")
        return tile if os.path.isfile(tile) else ""

    def avatar_url(self, settings: dict, profile: dict | None = None) -> str:
        path = self.avatar_path(settings, profile)
        if not path:
            return ""
        pid = profile["id"] if profile else settings["active_profile"]
        return f"/media/avatar?p={pid}&v={int(os.path.getmtime(path))}"

    def hero(self, settings: dict) -> dict | None:
        """The picture behind PLAY: the background picture, else None (the page draws one)."""
        path = self.background(settings)
        if path:
            stamp = os.path.getmtime(path)
            return {"url": f"/media/background?v={int(stamp)}", "time": stamp, "kind": "picture"}
        return None

    def version(self, settings: dict) -> str:
        return core.larp_version(settings["larp_dir"]) or "(version unknown)"

    def state(self, with_log: bool = True) -> dict:
        settings = self.settings()
        self.maybe_scan(settings["game_dir"])
        self.maybe_scan_larp(settings["larp_dir"])
        command = core.command_display(settings)
        with self.lock:
            job = {"running": self.running(), "state": self.job_state, "kind": self.kind,
                   "diagnosis": dict(self._diagnosis) if self._diagnosis else None}
            log = list(self.log) if with_log else []
            update = dict(self.update)
        return {
            "sample": False, "can_run": self.can_run, "platform": "windows" if core.WINDOWS else "linux",
            "version": self.version(settings), "settings": settings, "checks": core.checks(settings),
            "command": command,
            "hero": self.hero(settings), "background": self.background(settings),
            "input": {"controller": core.controller_connected()},
            "gpu": self._gpu_state(),
            "linux": self._linux_state(),
            "has_snapshot": core.load_snapshot() is not None,
            "snapshots": core.list_snapshots(settings),
            "current_save": core.current_save_info(settings),
            "avatar": self.avatar_path(settings),
            "avatar_url": self.avatar_url(settings),
            "profiles": [{"id": p["id"], "name": p["name"],
                          "active": p["id"] == settings["active_profile"],
                          "avatar_url": self.avatar_url(settings, p),
                          "avatar_kind": ("preset" if p["avatar"].startswith("preset:")
                                          else "custom" if p["avatar"].strip() else "default")}
                         for p in settings["profiles"]],
            "scanning": self._bg_busy("scan"),
            "candidates": list(self._candidates),
            "searched": self._searched,
            "lscanning": self._bg_busy("lscan"),
            "lcandidates": list(self._lcandidates),
            "lsearched": self._lsearched,
            "getting_cnf": self._bg_busy("get"),
            "job": job, "log": log, "update": update,
        }

    # ---- the stream of output and state

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=4000)
        with self.lock:
            self.listeners.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            if q in self.listeners:
                self.listeners.remove(q)
            self.last_seen = time.monotonic()

    def _send(self, event: str, data: object) -> None:
        with self.lock:
            listeners = list(self.listeners)
        for q in listeners:
            try:
                q.put_nowait((event, data))
            except queue.Full:
                pass    # a page that stopped reading; it gets the whole state when it asks again

    def say(self, *lines: str) -> None:
        with self.lock:
            self.log.extend(lines)
        self._send("log", list(lines))

    def set_state(self, process: subprocess.Popen, text: str) -> None:
        with self.lock:
            if self.process is not process:
                return
            changed = text != self.job_state
            self.job_state = text
        if changed:
            self._send("state", None)

    # ---- running the game

    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def start(self, kind: str, argv: list[str], env: dict, cwd: str) -> str:
        """Starts the game as the one job. Returns the message for the page ("" when it started)."""
        shown = subprocess.list2cmdline(argv) if core.WINDOWS else " ".join(argv)
        with self.lock:
            if self.running():
                return "The game is already running. Stop it first, or wait for it."
            if not self.can_run:
                self.say("Preview (--no-run): nothing was started. This would run:", "  " + shown)
                return "Preview: nothing was started. The command is in the log on the Play page."
            try:
                process = core.spawn(argv, cwd, env)
            except OSError as err:
                self.say(f"Could not start: {err}")
                return f"Could not start: {err}"
            self.process = process
            self.kind = kind
            self.job_state = "Starting"
            self._play_started_at = time.time() if kind == "play" else 0.0
            if kind == "play":
                self._diagnosis = None
        log_path = os.path.join(core.logs_dir(self.settings()), "play.log") if kind == "play" else None
        if kind == "play":
            self.refresh_presence()
            self._start_save_watcher()
        self.say("> " + shown)
        self._send("state", None)
        threading.Thread(target=self._follow, args=(process, kind, log_path), daemon=True).start()
        return ""

    def _follow(self, process: subprocess.Popen, kind: str, log_path: str | None) -> None:
        state = "Starting"
        log_file = None
        if log_path:
            try:
                os.makedirs(os.path.dirname(log_path), exist_ok=True)
                log_file = open(log_path, "w", encoding="utf-8", errors="replace", buffering=1)
            except OSError:
                log_file = None
        for raw in process.stdout:
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            self.say(line)
            if log_file:
                log_file.write(line + "\n")
            if kind == "play":
                new = core.state_for_line(state, line + "\n")
                if new != state:
                    state = new
                    self.set_state(process, state)
        code = process.wait()
        self.say(f"Exited with code {code} ({core.exit_code_note(code)}).")
        if log_file:
            log_file.write(f"Exited with code {code} ({core.exit_code_note(code)}).\n")
            log_file.close()
        with self.lock:
            if self.process is not process:
                return
            self.kind = ""
            self.job_state = "Ready" if code == 0 else f"Exited with code {code}"
        if kind == "play" and code:
            diagnosis = core.diagnose_exit(code)
            if diagnosis:
                urls = {"nvidia": "https://www.nvidia.com/en-us/drivers/",
                        "amd": "https://www.amd.com/en/support/download/drivers.html",
                        "intel": "https://www.intel.com/content/www/us/en/download-center/detect.html"}
                diagnosis["driver_url"] = urls.get(self.gpu().get("vendor", ""), "")
                with self.lock:
                    self._diagnosis = diagnosis
        if kind == "play":
            self._stop_save_watcher()
            self._play_started_at = 0.0
            self.refresh_presence()
        self._send("state", None)

    def play(self) -> str:
        if self.update.get("status") == "installing":
            return "An update is being installed. Wait for it to finish."
        try:
            argv, env, cwd = core.play_command(self.settings())
        except ValueError as err:
            return str(err)
        settings = self.settings()
        if settings.get("auto_backup", True):
            try:
                core.snapshot_save(settings, kind="auto")
                self.say("Backed up your saves before launch.")
            except Exception as err:
                self.say(f"Save backup before launch failed ({err}); launching anyway.")
        return self.start("play", argv, env, cwd)

    def stop(self) -> str:
        with self.lock:
            process = self.process if self.running() else None
        if process is None:
            return "Nothing is running."
        self.say("Stopping ...")
        core.stop_tree(process)
        return ""

    # ---- background jobs (one registry: start-if-idle, always clear + broadcast when done)

    def _bg_start(self, key: str, target) -> bool:
        with self.lock:
            current = self._bg.get(key)
            if current is not None and current.is_alive():
                return False
            thread = threading.Thread(target=self._bg_run, args=(key, target), daemon=True)
            self._bg[key] = thread
        thread.start()
        return True

    def _bg_run(self, key: str, target) -> None:
        try:
            target()
        except Exception as err:  # a background step must never die silently in a traceback
            self.say(f"Something went wrong: {err}")
        finally:
            with self.lock:
                self._bg.pop(key, None)
            self._send("state", None)

    def _bg_busy(self, key: str) -> bool:
        thread = self._bg.get(key)
        return thread is not None and thread.is_alive()

    # ---- graphics card / NVIDIA profile

    def gpu(self, force: bool = False) -> dict:
        """The cached GPU probe (re-asked at most once a minute; the probe spawns two short commands)."""
        if force or not self._gpu_cache or time.monotonic() - self._gpu_at > 60:
            with self.lock:
                self._gpu_cache = core.gpu_info(self.settings()["larp_dir"])
                self._gpu_at = time.monotonic()
        return self._gpu_cache

    def _gpu_state(self) -> dict:
        gpu = dict(self.gpu())
        gpu["setting"] = self._bg_busy("nv")
        return gpu

    # ---- Linux runtime (Proton) detection and one-time setup

    def linux(self, force: bool = False) -> dict:
        """The cached Linux probe (re-asked at most once a minute; it walks a few folders)."""
        if force or not self._linux_cache or time.monotonic() - self._linux_at > 60:
            with self.lock:
                self._linux_cache = core.linux_setup_info(self.settings())
                self._linux_at = time.monotonic()
        return self._linux_cache

    def _linux_state(self) -> dict:
        lx = dict(self.linux())
        lx["setting_up"] = self._bg_busy("linuxsetup")
        return lx

    def linux_setup(self) -> str:
        """Runs upstream's one-time setup.sh (Proton prefix + d3dcompiler) as a streamed log job.

        User-space only (downloads into the profile's data base), never sudo: system packages
        stay the user's own install command, shown on the Linux card.
        """
        if core.WINDOWS:
            return "Linux setup is only for Linux installs."
        settings = self.settings()
        run_script = core.linux_run_script(settings["larp_dir"])
        if not run_script:
            return "This CNF folder has no linux/run.sh — choose the Linux build folder in Settings first."
        if self.running():
            return "The game is running. Stop it before running Linux setup."
        setup_script = os.path.join(os.path.dirname(run_script), "setup.sh")
        if not os.path.isfile(setup_script):
            return "This install has no linux/setup.sh to run."
        if self._bg_busy("linuxsetup"):
            return "Linux setup is already running (see the log)."
        if not self.can_run:
            return "Preview: Linux setup would run here (nothing was started)."
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("LARP_")}
        env["LARP_NO_NIX_AUTO"] = "1"  # the launcher should not re-exec into a nix shell mid-job
        if settings.get("active_profile", "default") != "default":
            env["LARP_LINUX_DATA"] = core.linux_profile_base(settings)
        chosen = str(settings.get("proton_dir", "")).strip()
        if chosen and core._proton_in(chosen) and "PROTONPATH" not in env:
            env["PROTONPATH"] = chosen
        self.say("Running upstream Linux setup (one-time Proton prefix + DLLs); output goes to this log...")
        started = self._bg_start("linuxsetup",
                                 lambda: self._linux_setup_run(setup_script, settings["larp_dir"], env))
        return "" if started else "Linux setup is already running (see the log)."

    def _linux_setup_run(self, setup_script: str, cwd: str, env: dict) -> None:
        try:
            process = core.spawn(["bash", setup_script], cwd, env)
        except OSError as err:
            self.say(f"Linux setup could not start: {err}")
            return
        for raw in process.stdout:
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if line:
                self.say(line)
        code = process.wait()
        with self.lock:  # force a fresh probe on the next state (prefix may now exist)
            self._linux_cache = {}
            self._linux_at = 0.0
        if code == 0:
            self.say("Linux setup finished.")
        else:
            self.say(f"Linux setup failed with code {code}. The lines above say what is missing; "
                     "the Linux card on the Play page lists each piece.")

    def clear_cache(self) -> str:
        """Deletes the CNF shader cache so the next launch rebuilds it (the common fix for stale-cache crashes)."""
        if self.running():
            return "Stop the game first."
        larp_dir = self.settings()["larp_dir"].strip()
        if not larp_dir:
            return "No CNF folder is set."
        cache = os.path.join(larp_dir, "cache")
        if not os.path.isdir(cache) or not any(files for _d, _ds, files in os.walk(cache)):
            return "There is no shader cache to clear."
        shutil.rmtree(cache, ignore_errors=True)
        self.say(f"Deleted the shader cache ({cache}). It rebuilds on the next launch.")
        return "Shader cache deleted. The next launch rebuilds it (the first launch takes longer)."

    def set_nv_profile(self) -> str:
        """Runs the profile command once, elevated (Windows asks first). Already-set needs no elevation."""
        if self._bg_busy("nv"):
            return "Already waiting on the Windows permission prompt."
        gpu = self.gpu(force=True)
        if not gpu.get("detected"):
            return "No NVIDIA card detected — nothing to set."
        if gpu["profile_mb"] == gpu["recommended_mb"]:
            return f"Already set to {gpu['recommended_mb']} MB."
        larp_dir = self.settings()["larp_dir"]
        mb = gpu["recommended_mb"]
        if not self.can_run:
            return f"Preview: Windows would ask for permission, then set the profile to {mb} MB."
        argv = core.nv_profile_elevated_argv(larp_dir, mb)
        self.say(f"Setting the NVIDIA profile to {mb} MB — Windows will ask for permission; click Yes.")
        self._bg_start("nv", lambda: self._nv_run(argv, larp_dir))
        return ""

    def _nv_run(self, argv: list[str], larp_dir: str) -> None:
        try:
            kwargs: dict = {"creationflags": subprocess.CREATE_NO_WINDOW} if core.WINDOWS else {}
            done = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, timeout=300, check=False, **kwargs)
            code = done.returncode
        except Exception as err:
            code = -1
            self.say(f"NVIDIA profile: could not start the elevated command ({err}).")
        fresh = self.gpu(force=True)
        if fresh.get("profile_mb") is not None:
            self.say(f"NVIDIA profile is now {fresh['profile_mb']} MB.")
        elif code == 0:
            self.say("The profile command finished, but the new value could not be read back.")
        else:
            self.say("NVIDIA profile was not set — the permission prompt may have been cancelled.")
        self._send("state", None)

    # ---- settings helpers (auto-optimize / reset)

    def optimize_settings(self) -> str:
        if self.running():
            return "The game is running. Stop it before optimizing."
        gpu = self.gpu(force=True)
        if not gpu.get("detected"):
            return "Couldn't detect your graphics card — optimize needs to know its memory."
        if not self.can_run:
            return "Preview: optimize would adjust the profile, frame rate and texture memory for your card."
        settings = self.settings()
        core.save_snapshot(settings)
        plan = core.optimize_plan(gpu["vram_mb"])
        settings.update(plan)
        core.save_settings(settings, self.settings_path)
        profile = "Series X" if plan["profile"] == "x" else "Series S"
        budget = "game-decided textures" if plan["stream_auto"] else f"textures capped at {plan['stream_mb']} MB"
        self.say(f"Optimized for {gpu['name']} ({gpu['vram_mb']} MiB): {profile}, {plan['frame_rate']} fps cap, {budget}. "
                 "Previous settings saved — Reset can restore them.")
        return ""

    def reset_settings(self, mode: str) -> str:
        if self.running():
            return "The game is running. Stop it before resetting settings."
        if not self.can_run:
            return "Preview: reset would apply here."
        if mode == "previous":
            snapshot = core.load_snapshot()
            if not snapshot:
                return "No saved settings from before optimizing."
            core.save_settings(snapshot, self.settings_path)
            self.say("Restored your settings from before optimizing.")
            return ""
        gpu = self.gpu()
        settings = self.settings()
        settings.update(core.default_settings(gpu["vram_mb"] if gpu.get("detected") else 8192))
        core.save_settings(settings, self.settings_path)
        self.say("Reset to CNF defaults for this PC (folders and picture choice kept).")
        return ""

    # ---- profiles (each with its own saves folder)

    def create_profile(self, name: object) -> str:
        if not isinstance(name, str):
            return "Give the profile a name first."
        try:
            settings = core.add_profile(self.settings(), name)
        except ValueError as err:
            return str(err)
        os.makedirs(core.data_dir(settings), exist_ok=True)
        core.save_settings(settings, self.settings_path)
        self.say(f"Profile “{settings['profiles'][-1]['name']}” created and active. Its saves start fresh.")
        return ""

    def switch_profile(self, profile_id: object) -> str:
        if not isinstance(profile_id, str):
            return "That profile is not here."
        if self.running():
            return "The game is running. Stop it before switching profiles."
        try:
            settings = core.switch_profile(self.settings(), profile_id)
        except ValueError as err:
            return str(err)
        core.save_settings(settings, self.settings_path)
        name = next(p["name"] for p in settings["profiles"] if p["id"] == profile_id)
        self.say(f"Active profile: {name}. It takes effect at the next launch.")
        return ""

    def delete_profile(self, profile_id: object) -> str:
        if not isinstance(profile_id, str):
            return "That profile is not here."
        if self.running():
            return "The game is running. Stop it before deleting a profile."
        try:
            settings, doomed = core.remove_profile(self.settings(), profile_id)
        except ValueError as err:
            return str(err)
        # Only ever delete the folder this launcher created for that profile, inside the Larp folder.
        root = os.path.abspath(os.path.join(settings["larp_dir"], "profiles", profile_id))
        target = os.path.abspath(doomed)
        if os.path.commonpath([root, target]) != root:
            return "Refusing: that folder is outside the profiles folder."
        if os.path.isdir(root):
            shutil.rmtree(root, ignore_errors=True)
        core.save_settings(settings, self.settings_path)
        self.say(f"Profile deleted, with its saves folder ({root}).")
        return ""

    # ---- upstream updates (check, download, verify, install; each on its own thread)

    def _update_set(self, **changes) -> None:
        with self.lock:
            self.update.update(changes)
        self._send("state", None)

    def _update_run(self, target) -> None:
        try:
            target()
        except Exception as err:  # the thread's own errors land on the page, never in a traceback
            self._update_set(status="error", notes=None, message=f"Something went wrong: {err}")
            self.say(f"Update: something went wrong ({err}).")

    def check_updates(self, force: bool = False) -> str:
        if self._bg_busy("update"):
            return ""
        if not force and self.update["status"] in ("available", "uptodate", "downloaded") \
                and time.monotonic() - self._update_checked_at < 3600:
            return ""
        self._update_set(status="checking", message="Checking for updates...")
        self._bg_start("update", lambda: self._update_run(self._check_thread))
        return ""

    def _check_thread(self) -> None:
        settings = self.settings()
        installed = core.larp_version(settings["larp_dir"]) or "unknown"
        try:
            info = core.check_latest()
        except ValueError as err:
            self._update_set(status="error", installed=installed, latest="",
                             message=f"Couldn't check for updates. {err}")
            self.say(f"Update check failed: {err}")
            return
        self._update_checked_at = time.monotonic()
        if core.version_newer(info["tag"], installed):
            self._update_set(status="available", latest=info["tag"], installed=installed,
                             asset_name=info["asset_name"], asset_size=info["size"], path="",
                             notes=core.parse_notes(info.get("body", "")),
                             message=f"larp {info['tag']} is available — you have {installed}.")
            self.say(f"Update available: larp {info['tag']} (you have {installed}).")
        else:
            self._update_set(status="uptodate", latest=info["tag"], installed=installed, path="", notes=None,
                             message=f"You're up to date (larp {installed}).")
            self.say(f"Update check: you're up to date (larp {installed}).")

    def download_update(self) -> str:
        if self._bg_busy("update"):
            return "An update step is already running."
        if self.update["status"] != "available":
            return "No update is waiting to download. Check for updates first."
        if not self.can_run:
            return "Preview: the update would download and verify here."
        self._update_set(status="downloading", message="Downloading the update...")
        self._bg_start("update", lambda: self._update_run(self._download_thread))
        return ""

    def _download_thread(self) -> None:
        try:
            info = core.check_latest()
        except ValueError as err:
            self._update_set(status="error", message=f"Couldn't reach GitHub for the download. {err}")
            self.say(f"Update download failed: {err}")
            return
        settings = self.settings()
        try:
            path = core.download_update(info, core.updates_dir(settings["larp_dir"]), self.say)
        except Exception as err:
            self._update_set(status="error", message=f"The download failed: {err}")
            self.say(f"Update download failed: {err}")
            return
        self._update_set(status="downloaded", latest=info["tag"], path=path,
                         message=f"larp {info['tag']} downloaded and verified. Ready to install.")

    def install_update(self) -> str:
        if self._bg_busy("update"):
            return "An update step is already running."
        if self.running():
            return "The game is running. Stop it before installing an update."
        if self.update["status"] != "downloaded" or not self.update.get("path"):
            return "Download and verify the update first."
        if not self.can_run:
            return "Preview: the update would install here (your settings are backed up first)."
        self._update_set(status="installing", message="Installing the update...")
        self._bg_start("update", lambda: self._update_run(self._install_thread))
        return ""

    def _install_thread(self) -> None:
        settings = self.settings()
        try:
            core.install_update(self.update["path"], settings["larp_dir"], self.say)
        except Exception as err:
            self._update_set(status="error", message=f"The install failed: {err}")
            self.say(f"Update install failed: {err}")
            return
        installed = core.larp_version(settings["larp_dir"]) or self.update.get("latest", "")
        self._update_set(status="uptodate", installed=installed, path="", notes=None,
                         message=f"Installed larp {installed}. You're up to date.")

    # ---- finding the game folder (first run: look in the usual places, let the user pick)

    def maybe_scan(self, game_dir: str) -> None:
        """Once per launch, and only while no valid game folder is set, look for the game."""
        if self._searched or self._bg_busy("scan") or core.game_exe_present(game_dir):
            return
        self.find_game()

    def find_game(self) -> str:
        self._bg_start("scan", lambda: self._scan_run("game"))
        return ""

    def _scan_run(self, kind: str) -> None:
        game = kind == "game"
        self.say("Looking for game_scarlett_master.exe in the usual places..." if game
                 else "Looking for an existing CNF install...")
        try:
            found = core.find_game_folders(self.settings()["larp_dir"]) if game \
                else core.find_larp_folders(self.settings()["larp_dir"])
        except Exception as err:
            found = []
            self.say(f"{'Game' if game else 'CNF'} search failed: {err}")
        with self.lock:
            if game:
                self._candidates = found
                self._searched = True
            else:
                self._lcandidates = found
                self._lsearched = True
        if found:
            label = "Found your game folder" if game else "Found CNF install"
            self.say(label + ("s" if len(found) > 1 else "") + ": " + "; ".join(found[:3]))
        else:
            self.say("Didn't find game_scarlett_master.exe in the usual places." if game
                     else "No CNF install found in the usual places.")

    def use_game(self, path: object) -> str:
        if not isinstance(path, str) or not core.game_exe_present(path.strip()):
            return "That folder doesn't hold game_scarlett_master.exe."
        settings = self.settings()
        settings["game_dir"] = os.path.normpath(path.strip())
        core.save_settings(settings, self.settings_path)
        with self.lock:
            self._candidates = []
        self.say(f"Game folder set: {settings['game_dir']}. CNF is pointed at it now.")
        return f"Game folder set — CNF now points at {settings['game_dir']}."

    # ---- finding/installing CNF itself (first run: locate an install, or fetch one)

    def maybe_scan_larp(self, larp_dir: str) -> None:
        """Once per launch, and only while no CNF install is where settings point, look for one."""
        if self._lsearched or self._bg_busy("lscan") or os.path.isfile(core.larp_exe(larp_dir)):
            return
        self.find_larp()

    def find_larp(self) -> str:
        if self._bg_busy("get"):
            return ""
        self._bg_start("lscan", lambda: self._scan_run("larp"))
        return ""

    def use_larp(self, path: object) -> str:
        if not isinstance(path, str) or not os.path.isfile(core.larp_exe(path.strip())):
            return "That folder doesn't hold bin\\larp.exe."
        settings = self.settings()
        settings["larp_dir"] = os.path.normpath(path.strip())
        core.save_settings(settings, self.settings_path)
        with self.lock:
            self._lcandidates = []
            self._searched = False
        self.say(f"CNF folder set: {settings['larp_dir']}.")
        return f"CNF folder set — now pointing at {settings['larp_dir']}."

    def get_cnf(self) -> str:
        """First install: download the FULL zip (hash-verified) and install it at the configured folder."""
        if self._bg_busy("get") or self._bg_busy("update"):
            return "An install step is already running."
        if self._bg_busy("lscan"):
            return "Still looking for an existing install — give it a moment."
        if self.running():
            return "The game is running. Stop it first."
        settings = self.settings()
        target = settings["larp_dir"].strip() or core.default_larp_dir()
        if os.path.isdir(target) and os.listdir(target):
            return f"{target} already has files in it. Point Settings → CNF folder at your install, or empty that folder first."
        if not self.can_run:
            return f"Preview: CNF would download, verify and install into {target}."
        self._bg_start("get", lambda: self._get_cnf_run(target))
        return ""

    def _get_cnf_run(self, target: str) -> None:
        try:
            info = core.check_latest_full()
            path = core.download_update(info, core.updates_dir(target), self.say)
            core.install_update(path, target, self.say)
        except Exception as err:
            self.say(f"CNF install failed: {err}")
            with self.lock:
                self._lsearched = True
            self._send("state", None)
            return
        settings = self.settings()
        settings["larp_dir"] = target
        core.save_settings(settings, self.settings_path)
        with self.lock:
            self._lcandidates = []
            self._lsearched = True
            self._searched = False
        self.say(f"CNF installed into {target}. Now point it at your game folder.")
        self._send("state", None)

    def upload_avatar(self, data: object) -> str:
        """Saves a cropped profile photo (base64 data URL from the page) for the active profile."""
        if not isinstance(data, str) or not data.startswith("data:"):
            return "That photo could not be read."
        try:
            import base64
            raw = base64.b64decode(data.partition(",")[2], validate=True)
        except Exception:
            return "That photo could not be read."
        if not raw or len(raw) > 10 * 1024 * 1024:
            return "That photo is too large."
        kind = sniff(raw[:12])
        if not kind:
            return "That file is not a PNG, JPEG or WebP picture."
        settings = self.settings()
        folder = os.path.join(core.config_dir(), "avatars")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"{settings['active_profile']}-{secrets.token_hex(4)}{EXTENSIONS[kind]}")
        with open(path, "wb") as f:
            f.write(raw)
        settings["avatar"] = path
        core.save_settings(settings, self.settings_path)
        name = next(p["name"] for p in settings["profiles"] if p["id"] == settings["active_profile"])
        self.say(f"Profile picture updated for {name}.")
        return ""

    # ---- save snapshots (timestamped copies of the active profile's saves+storage)

    def archive_save(self, snap_id: object, archived: object) -> str:
        if not isinstance(snap_id, str):
            return "That backup is not here."
        try:
            core.set_archived(self.settings(), snap_id, archived is True)
        except ValueError as err:
            return str(err)
        self.say(f"Backup {snap_id} " + ("archived — it will never be pruned." if archived is True else "unarchived."))
        return ""

    def backup_saves(self) -> str:
        if self.running():
            return "The game is running. Stop it before backing up saves."
        try:
            dest = core.snapshot_save(self.settings(), kind="manual")
        except Exception as err:
            return f"Backup failed: {err}"
        self.say(f"Saves backed up to {dest}.")
        return "Saves backed up."

    def restore_save(self, snap_id: object) -> str:
        if self.running():
            return "The game is running. Stop it before restoring saves."
        if not isinstance(snap_id, str):
            return "That backup is not here."
        try:
            keep = core.restore_snapshot(self.settings(), snap_id)
        except ValueError as err:
            return str(err)
        except Exception as err:
            return f"Restore failed: {err}"
        self.say(f"Restored saves from {snap_id}. Your previous saves were backed up to {keep}.")
        return "Saves restored."

    # ---- the smaller requests

    def folder_of(self, what: str) -> str | None:
        settings = self.settings()
        return {"logs": core.logs_dir(settings), "game": settings["game_dir"],
                "larp": settings["larp_dir"], "settings": core.config_dir()}.get(what)

    def open_folder(self, what: str) -> str:
        path = self.folder_of(what)
        if path is None:
            return "No such folder."
        if not self.can_run:
            return f"Preview: this would open {path}"
        try:
            core.open_folder(path)
        except OSError as err:
            return f"Could not open {path}: {err}"
        return ""

    def browse(self, key: object) -> tuple[str, str]:
        """A folder picker for one of the folder settings, or a file picker for the background picture.
        Returns (message, chosen path)."""
        if key not in ("game_dir", "larp_dir", "background", "avatar", "proton_dir"):
            return "That is not a folder setting.", ""
        if not self.can_run:
            if core.WINDOWS:
                return "Preview: the picker opens when the launcher is started from Launch-CNF.bat.", ""
            return "Preview: the picker opens when the launcher is running normally (not --no-run).", ""
        if key in ("background", "avatar"):
            ask = ("f.askopenfilename(parent=r, initialdir=sys.argv[1] or None, "
                   "filetypes=[('Pictures', '*.png *.jpg *.jpeg *.webp')])")
        else:
            ask = "f.askdirectory(parent=r, initialdir=sys.argv[1] or None, mustexist=True)"
        code = ("import sys, tkinter, tkinter.filedialog as f\n"
                "r = tkinter.Tk(); r.withdraw(); r.attributes('-topmost', True)\n"
                f"sys.stdout.buffer.write(({ask} or '').encode('utf-8'))\n")
        start = self.settings()[key]
        folder = os.path.dirname(start) if key == "background" else start
        try:    # a process of its own: Tk wants the main thread, and this is a request thread
            done = subprocess.run([sys.executable, "-I", "-c", code, folder if os.path.isdir(folder) else ""],
                                  capture_output=True, timeout=600, check=False, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return "No folder picker here: type the path into the box.", ""
        if done.returncode != 0:
            return "No folder picker here (Tkinter is missing): type the path into the box.", ""
        return "", os.path.normpath(done.stdout.decode("utf-8", errors="replace")) if done.stdout else ""


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "CNFLauncher"
    protocol_version = "HTTP/1.1"
    launcher: Launcher
    token = ""

    def log_message(self, *_args) -> None:   # the console stays for the start script's own output
        pass

    # ---- who is asking

    def _refuse(self, code: int, text: str) -> None:
        self._json(code, {"message": text})

    def _local(self) -> bool:
        hosts = self.headers.get_all("Host", [])
        if len(hosts) > 1 or not host_allowed(hosts[0] if hosts else None):
            self._refuse(403, "Open the launcher at http://127.0.0.1 or http://localhost.")
            return False
        origin = self.headers.get("Origin")
        if origin is not None:
            scheme, _sep, rest = origin.partition("://")
            if scheme != "http" or not host_allowed(rest):
                self._refuse(403, "This request came from another page.")
                return False
        return True

    def _has_token(self) -> bool:
        return hmac.compare_digest(self.headers.get("X-CNF-Token", ""), self.token)

    def _has_cookie(self) -> bool:
        for part in self.headers.get("Cookie", "").split(";"):
            name, _eq, value = part.strip().partition("=")
            if name == "cnf" and hmac.compare_digest(value, self.token):
                return True
        return False

    # ---- answers

    def _head(self, code: int, kind: str, length: int | None, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", kind)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()

    def _json(self, code: int, data: dict) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._head(code, "application/json; charset=utf-8", len(body))
        self.wfile.write(body)

    def _page(self) -> None:
        with open(os.path.join(HERE, "index.html"), encoding="utf-8") as f:
            text = f.read()
        body = text.replace('<meta name="cnf-token" content="">',
                            f'<meta name="cnf-token" content="{self.token}">', 1).encode("utf-8")
        self._head(200, "text/html; charset=utf-8", len(body), {
            "Set-Cookie": f"cnf={self.token}; HttpOnly; SameSite=Strict; Path=/",
            "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                                       "img-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
        })
        self.wfile.write(body)

    def _logo(self) -> None:
        """This launcher's own logo (logo.svg beside serve.py), which the page shows in the rail and over PLAY."""
        try:
            with open(os.path.join(HERE, "logo.svg"), "rb") as f:
                body = f.read()
        except OSError:
            self._refuse(404, "No logo.svg here.")
            return
        self._head(200, "image/svg+xml", len(body), {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"})
        self.wfile.write(body)

    def _tile(self) -> None:
        """The rail tile's key art (tile.jpg beside serve.py)."""
        try:
            with open(os.path.join(HERE, "tile.jpg"), "rb") as f:
                body = f.read()
        except OSError:
            self._refuse(404, "No tile.jpg here.")
            return
        self._head(200, "image/jpeg", len(body))
        self.wfile.write(body)

    def _background(self) -> None:
        path = self.launcher.background(self.launcher.settings())
        kind = picture_type(path) if path else None
        try:
            if not kind:
                raise OSError
            with open(path, "rb") as f:
                body = f.read(MAX_PICTURE + 1)
        except OSError:
            self._refuse(404, "No background picture.")
            return
        self._head(200, kind, len(body))
        self.wfile.write(body)

    def _avatar(self) -> None:
        settings = self.launcher.settings()
        pid = dict(pair.split("=", 1) for pair in self.path.partition("?")[2].split("&") if "=" in pair).get("p", "")
        profile = next((p for p in settings["profiles"] if p["id"] == pid), None)
        path = self.launcher.avatar_path(settings, profile)
        kind = picture_type(path) if path else None
        try:
            if not kind:
                raise OSError
            with open(path, "rb") as f:
                body = f.read(MAX_PICTURE + 1)
        except OSError:
            self._refuse(404, "No profile picture.")
            return
        self._head(200, kind, len(body))
        self.wfile.write(body)

    def _preset(self) -> None:
        name = os.path.basename(self.path.split("?", 1)[0])
        if name not in ("avatar-lucia.jpg", "avatar-jason.jpg"):
            self._refuse(404, "No such picture.")
            return
        try:
            with open(os.path.join(HERE, "avatars", name[len("avatar-"):]), "rb") as f:
                body = f.read()
        except OSError:
            self._refuse(404, "No such picture.")
            return
        self._head(200, "image/jpeg", len(body))
        self.wfile.write(body)

    def _events(self) -> None:
        """Server-sent events: the script's output as it comes, and the state when it changes."""
        launcher = self.launcher
        q = launcher.subscribe()
        try:
            self._head(200, "text/event-stream; charset=utf-8", None, {"Connection": "close"})
            self.close_connection = True
            while True:
                try:
                    event, data = q.get(timeout=10)
                except queue.Empty:
                    self.wfile.write(b": still here\n\n")
                    self.wfile.flush()
                    continue
                if event == "log":
                    self._emit("log", data)
                else:
                    self._emit("state", launcher.state(with_log=False))
        except (OSError, ValueError):
            pass    # the page went away
        finally:
            launcher.unsubscribe(q)

    def _emit(self, event: str, data: object) -> None:
        self.wfile.write(f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8"))
        self.wfile.flush()

    # ---- requests

    def do_GET(self) -> None:
        if not self._local():
            return
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._page()
        elif path == "/assets/logo.svg":
            self._logo()
        elif path == "/assets/tile.jpg":
            self._tile()
        elif path in ("/assets/avatar-lucia.jpg", "/assets/avatar-jason.jpg"):
            self._preset()
        elif path == "/api/state":
            if self._has_token():
                self._json(200, self.launcher.state())
            else:
                self._refuse(403, "Reload the launcher's page.")
        elif path == "/api/events":
            if self._has_cookie():
                self._events()
            else:
                self._refuse(403, "Reload the launcher's page.")
        elif path == "/media/background":
            if self._has_cookie():
                self._background()
            else:
                self._refuse(403, "Reload the launcher's page.")
        elif path == "/media/avatar":
            if self._has_cookie():
                self._avatar()
            else:
                self._refuse(403, "Reload the launcher's page.")
        else:
            self._refuse(404, "Nothing here.")

    def do_POST(self) -> None:
        if not self._local():
            return
        if not self._has_token():
            self._refuse(403, "Reload the launcher's page.")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= length <= MAX_BODY:
                raise ValueError
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, UnicodeDecodeError):
            self._refuse(400, "That request could not be read.")
            return
        launcher = self.launcher
        path = self.path.split("?", 1)[0]
        message = ""
        if path == "/api/settings":
            core.save_settings(body, launcher.settings_path)
        elif path == "/api/play":
            message = launcher.play()
        elif path == "/api/stop":
            message = launcher.stop()
        elif path == "/api/open":
            message = launcher.open_folder(str(body.get("what", "")))
        elif path == "/api/browse":
            message, chosen = launcher.browse(body.get("key"))
            if chosen:
                settings = launcher.settings()
                settings[body["key"]] = chosen
                core.save_settings(settings, launcher.settings_path)
        elif path == "/api/update-check":
            message = launcher.check_updates(force=body.get("force") is True)
        elif path == "/api/update-download":
            message = launcher.download_update()
        elif path == "/api/update-install":
            message = launcher.install_update()
        elif path == "/api/nv-profile":
            message = launcher.set_nv_profile()
        elif path == "/api/optimize":
            message = launcher.optimize_settings()
        elif path == "/api/reset":
            message = launcher.reset_settings(str(body.get("mode", "defaults")))
        elif path == "/api/profile-create":
            message = launcher.create_profile(body.get("name"))
        elif path == "/api/profile-switch":
            message = launcher.switch_profile(body.get("id"))
        elif path == "/api/profile-delete":
            message = launcher.delete_profile(body.get("id"))
        elif path == "/api/find-game":
            message = launcher.find_game()
        elif path == "/api/use-game":
            message = launcher.use_game(body.get("path"))
        elif path == "/api/find-larp":
            message = launcher.find_larp()
        elif path == "/api/use-larp":
            message = launcher.use_larp(body.get("path"))
        elif path == "/api/get-cnf":
            message = launcher.get_cnf()
        elif path == "/api/linux-setup":
            message = launcher.linux_setup()
        elif path == "/api/clear-cache":
            message = launcher.clear_cache()
        elif path == "/api/avatar-upload":
            message = launcher.upload_avatar(body.get("data"))
        elif path == "/api/backup-saves":
            message = launcher.backup_saves()
        elif path == "/api/restore-save":
            message = launcher.restore_save(body.get("id"))
        elif path == "/api/archive-save":
            message = launcher.archive_save(body.get("id"), body.get("archived"))
        else:
            self._refuse(404, "Nothing here.")
            return
        launcher.refresh_presence()
        self._json(200, {"message": message, "state": launcher.state()})


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False


def _window_size() -> tuple[int, int]:
    """App-window size for this display: most of the screen on ultrawide, never tiny, never absurd."""
    try:
        import ctypes
        user32 = ctypes.windll.user32
        sw = user32.GetSystemMetrics(0)
        sh = user32.GetSystemMetrics(1)
        if sw <= 0 or sh <= 0:
            raise ValueError
        return (max(1024, min(1760, sw * 3 // 4)), max(700, min(1080, sh * 7 // 8)))
    except Exception:
        return (1280, 840)


def open_window(url: str) -> None:
    """The page in a window of its own (a Chromium browser's --app mode), else in the default browser."""
    names = ["msedge", "chrome", "chromium", "chromium-browser", "google-chrome", "microsoft-edge", "brave"]
    found = [shutil.which(name) for name in names]
    if core.WINDOWS:
        for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"), os.environ.get("LOCALAPPDATA")):
            if base:
                found += [os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"),
                          os.path.join(base, "Google", "Chrome", "Application", "chrome.exe")]
    for exe in found:
        if exe and os.path.isfile(exe):
            try:
                subprocess.Popen([exe, f"--app={url}", f"--window-size={_window_size()[0]},{_window_size()[1]}"], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return
            except OSError:
                continue
    webbrowser.open(url)


def port_number(text: str) -> int:
    port = int(text)
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("a port is 0 to 65535")
    return port


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--port", type=port_number, default=0, help="the port on 127.0.0.1 (default: any free one)")
    ap.add_argument("--no-window", action="store_true", help="do not open the page; the address is printed")
    ap.add_argument("--no-run", action="store_true",
                    help="look only: PLAY and the folder buttons say what they would do and start nothing")
    ap.add_argument("--settings", help="another settings file than the user's launcher.json")
    ap.add_argument("--stay", action="store_true", help="keep serving after the page is closed")
    a = ap.parse_args()

    launcher = Launcher(settings_path=a.settings, can_run=not a.no_run)
    handler = type("LauncherHandler", (Handler,), {"launcher": launcher, "token": secrets.token_urlsafe(24)})
    try:
        server = Server(("127.0.0.1", a.port), handler)
    except OSError as err:
        print(f"cnf-launcher: port {a.port} on 127.0.0.1 is taken ({err}); try --port 0", file=sys.stderr)
        return 1
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"cnf-launcher: {url}" + ("  (preview: nothing is started)" if a.no_run else ""), flush=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    if not a.no_window:
        open_window(url)
    try:
        seen_a_page = False
        while True:
            time.sleep(1.0)
            with launcher.lock:
                connected = bool(launcher.listeners)
                idle = time.monotonic() - launcher.last_seen
                busy = launcher.running()
            seen_a_page = seen_a_page or connected
            if not a.stay and not a.no_window and seen_a_page and not connected and not busy and idle > QUIET_SECONDS:
                break       # the window was closed; a game started here is waited for, never ended
    except KeyboardInterrupt:
        pass
    server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
