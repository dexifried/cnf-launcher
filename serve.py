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

    _starting = False

    def __init__(self, settings_path: str | None = None, can_run: bool = True):
        self.settings_path = settings_path
        self.can_run = can_run
        self.lock = threading.RLock()
        self._gpu_lock = threading.Lock()
        self._linux_lock = threading.Lock()
        self.process: subprocess.Popen | None = None
        self.kind = ""
        self.job_state = "Ready"
        self.log: collections.deque = collections.deque(["The launcher is ready."], maxlen=2000)
        self.listeners: list[queue.Queue] = []
        self.last_seen = time.monotonic()
        self.update: dict = {"status": "idle", "message": "", "latest": "", "installed": "",
                             "asset_name": "", "asset_size": 0, "path": "", "notes": None}
        self.self_update: dict = {"status": "idle", "message": "", "latest": "",
                                  "current": core.LAUNCHER_VERSION, "url": "", "asset_name": ""}
        self.vodka_update = {"status":"idle","message":"","latest":"","asset_size":0,"notes":None}
        self._vodka_asset = None
        self._vodka_zip = ""
        self._self_checked_at = 0.0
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
        self._save_finishing = False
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

    def _start_save_watcher(self, run_settings=None) -> None:
        """Watches the live saves folder for autosaves while the game runs (see SaveWatcher)."""
        self._stop_save_watcher()
        settings = run_settings or self.settings()
        saves_dir = os.path.join(core._container_dir(core.data_dir(settings)), "saves")
        runtime = "vodka" if self.kind == "vodka" else "cnf"
        watcher = core.SaveWatcher(saves_dir, lambda: self._checkpoint_saved(settings, runtime))
        self._save_watcher = watcher
        watcher.start()

    def _stop_save_watcher(self) -> None:
        if self._save_watcher is not None:
            self._save_watcher.stop()
            self._save_watcher = None

    def _checkpoint_saved(self, run_settings=None, runtime="cnf") -> None:
        """Always keep a verified safety copy; optional checkpoints remain visible in Saves."""
        settings=run_settings or self.settings()
        try:
            core.safety_backup(settings,self.settings_path,runtime,"checkpoint")
        except Exception as err:
            self.say(f"Safety checkpoint failed ({err}); will retry at a later save or exit.")
        if not settings.get("checkpoint_backups",True):return
        try:
            core.snapshot_save(settings, kind="checkpoint")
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

    @staticmethod
    def _cnf_build_changed(update, version):
        """A release result is meaningful only for the installed build it was checked against."""
        return bool(update.get("installed") and update["installed"] != version)

    def version(self, settings: dict) -> str:
        return core.larp_version(settings["larp_dir"]) or "not detected"

    def state(self, with_log: bool = True) -> dict:
        settings = self.settings()
        self.maybe_scan(settings["game_dir"])
        self.maybe_scan_larp(settings["larp_dir"])
        command = core.command_display(settings)
        version = self.version(settings)
        vodka = self.vodka_state(settings)
        record = core.sync_record(settings, self.settings_path)
        # Eligibility is a format hint only. Real checks still run in the sync engine.
        reviewed = (vodka["supported"] and version in core.SYNC_CNF_TAGS
                    and vodka["config"]["tag"] in core.SYNC_VODKA_TAGS)
        with self.lock:
            job = {"running": self.running(), "starting": self._starting, "state": self.job_state, "kind": self.kind,
                   "diagnosis": dict(self._diagnosis) if self._diagnosis else None}
            log = list(self.log) if with_log else []
            update = dict(self.update)
            self_update = dict(self.self_update)
        if update["status"] in ("available", "uptodate", "downloaded") and self._cnf_build_changed(update, version):
            update.update(status="idle", installed=version, latest="", asset_name="", asset_size=0,
                          path="", notes=None, message="The CNF build changed. Check for updates again.")
        return {
            "sample": False, "can_run": self.can_run, "platform": "windows" if core.WINDOWS else "linux",
            "version": version, "settings": settings, "checks": core.checks(settings),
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
            "launcher_version": core.LAUNCHER_VERSION, "self_update": self_update,
            "vodka": vodka,
            "selected_runtime": core.selected_runtime(self.settings_path),
            "save_sync": {"mode": record["mode"], "reviewed": reviewed, "error": record.get("error", ""),
                          "formats": {"cnf": core.SYNC_CNF_TAGS, "vodka": core.SYNC_VODKA_TAGS}},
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
        return getattr(self,"_save_finishing",False) or (self.process is not None and self.process.poll() is None)

    def start(self, kind: str, argv: list[str], env: dict, cwd: str, *, run_settings=None) -> str:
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
            self._save_finishing = kind in ("play","vodka")
            self.job_state = "Starting"
            self._play_started_at = time.time() if kind in ("play","vodka") else 0.0
            if kind in ("play","vodka"):
                self._diagnosis = None
        captured = run_settings or self.settings() if kind in ("play","vodka") else None
        log_path = os.path.join(core.logs_dir(captured), "play.log") if captured is not None else None
        if kind in ("play","vodka"):
            self.refresh_presence()
            self._start_save_watcher(captured)
        self.say("> " + shown)
        self._send("state", None)
        threading.Thread(target=self._follow, args=(process, kind, log_path, captured), daemon=True).start()
        return ""

    def _follow(self, process: subprocess.Popen, kind: str, log_path: str | None, captured=None) -> None:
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
            if kind in ("play","vodka"):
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
            self.job_state = "Saving recovery copy" if kind in ("play","vodka") else ("Ready" if code == 0 else f"Exited with code {code}")
        self._send("state",None)
        if kind == "play" and code:
            diagnosis = core.diagnose_exit(code)
            if diagnosis:
                urls = {"nvidia": "https://www.nvidia.com/en-us/drivers/",
                        "amd": "https://www.amd.com/en/support/download/drivers.html",
                        "intel": "https://www.intel.com/content/www/us/en/download-center/detect.html"}
                diagnosis["driver_url"] = urls.get(self.gpu().get("vendor", ""), "")
                with self.lock:
                    self._diagnosis = diagnosis
        if kind in ("play","vodka"):
            try:
                self._stop_save_watcher()
                core.safety_backup(captured or self.settings(),self.settings_path,"vodka" if kind=="vodka" else "cnf","exit")
            except Exception as err:
                self.say(f"Final safety backup failed ({err}). Earlier recovery copies retained.")
            finally:
                with self.lock:
                    self._save_finishing=False
                    self.kind=""
                    self.job_state="Ready" if code==0 else f"Exited with code {code}"
                self._play_started_at=0.0
            _focus_launcher_window()
            self.refresh_presence()
        else:
            with self.lock:self.kind=""
        self._send("state", None)

    def play(self) -> str:
        with self.lock:
            if self._starting:
                return "A start is already in progress."
            self._starting = True
        try:
            return self._play_once()
        finally:
            with self.lock:
                self._starting = False

    def _play_once(self) -> str:
        if self.running():
            return "The game is already running. Stop it first, or wait for it."
        if self.update.get("status") == "installing" or self._bg_busy("vodka"):
            return "An update is being installed. Wait for it to finish."
        try:
            settings = self.settings()
            argv, env, cwd = core.play_command(settings, prepare=self.can_run)
            self._sync_for_launch(settings,"cnf")
            if self.can_run:
                core.safety_backup(settings,self.settings_path,"cnf","launch")
        except (ValueError,OSError) as err:
            return str(err)
        if self.can_run and settings.get("auto_backup", True):
            try:
                core.snapshot_save(settings, kind="auto")
                self.say("Backed up your saves before launch.")
            except Exception as err:
                self.say(f"Save backup before launch failed ({err}); launching anyway.")
        return self.start("play", argv, env, cwd, run_settings=settings)

    def stop(self) -> str:
        with self.lock:
            process = self.process if self.process is not None and self.process.poll() is None else None
        if process is None:
            return "Nothing is running."
        self.say("Stopping ...")
        core.stop_tree(process)
        return ""

    # ---- Independent Vodka runner
    def vodka_state(self, settings):
        cfg = core.vodka_config(self.settings_path)
        result = {"supported":core.WINDOWS,"config":cfg,"ready":False,"reason":"","snapshots":[],"data":"","current_save":None,"command":None,"update":dict(self.vodka_update)}
        if not core.WINDOWS:
            result["setup"] = "unsupported"
            result["reason"]="Vodka integration is Windows-only for now."
            return result
        try:
            isolated=core.vodka_data_settings(settings,self.settings_path)
            result["data"]=core.data_dir(isolated)
            result["snapshots"]=core.list_snapshots(isolated)
            result["current_save"]=core.current_save_info(isolated)
            argv,_,_=core.vodka_command(settings,self.settings_path)
            result["command"]=argv
            result["ready"] = True
            result["setup"] = "ready"
        except ValueError as err:
            result["setup"] = err.step if isinstance(err, core.VodkaSetupError) else "folder"
            result["reason"] = str(err)
        return result

    def save_sync_action(self, body):
        if not self.can_run:
            return "Preview: no saves changed."
        with self.lock:
            if self.running() or self._starting or self._bg_busy("vodka") or self.update.get("status") in ("downloading","verifying","installing"):
                return "Close the game and wait for updates before syncing."
            settings=self.settings()
            if body.get("profile_id")!=settings["active_profile"]:
                return "Profile changed. Reopen the save sync controls."
            try:
                action=body.get("action")
                if action=="mode":
                    core.sync_set_mode(settings,self.settings_path,body.get("mode"))
                    return "Save sync preference saved."
                core.sync_require_idle_processes()
                if action=="inspect":
                    return ""
                if action=="transfer":
                    if core.sync_record(settings,self.settings_path)["mode"]=="independent":
                        return "Select Manual or Automatic sync first."
                    message=core.sync_transfer(settings,self.settings_path,body.get("source"),body.get("hashes"))
                    self.say(message)
                    return message
                return "Unknown save sync action."
            except (ValueError,OSError) as err:
                return str(err)

    def _sync_for_launch(self, settings, target):
        if not self.can_run:return
        core.sync_guard_recovery(settings,self.settings_path,target)
        record=core.sync_record(settings,self.settings_path)
        if record.get("error"):raise ValueError(record["error"])
        if record["mode"]=="auto":
            core.sync_require_idle_processes()
            note=core.sync_before_launch(settings,self.settings_path,target)
            if note:self.say(note)

    def select_runtime(self, choice):
        if not self.can_run:
            return "Preview: runtime preference not saved."
        with self.lock:
            if self.running() or self._starting or self._bg_busy("vodka") or self.update.get("status") in ("downloading","verifying","installing"):
                return "Stop the game or wait for the update first."
            try:
                core.save_runtime_preference(choice,self.settings_path)
            except (ValueError,OSError) as err:
                return str(err)
        self._send("state",None)
        return ""

    def shared_settings(self, body):
        if not self.can_run:
            return "Preview: no settings changed."
        with self.lock:
            if self.running() or self._starting or self._bg_busy("vodka"):
                return "Stop the game or wait for the update first."
            try:
                core.save_shared_settings(self.settings(),body,self.settings_path)
            except (ValueError,OSError) as err:
                return str(err)
        return ""

    def vodka_configure(self, body):
        if not self.can_run:
            return "Preview: no configuration changed."
        with self.lock:
            if self.running() or self._starting or self._bg_busy("vodka"):
                return "Stop the game or wait for the Vodka update first."
            try:
                previous = core.vodka_config(self.settings_path)["folder"]
                cfg = core.vodka_configure(body, self.settings(), self.settings_path)
                if cfg["folder"] != previous:
                    # Release state belongs to the previously selected installation.
                    # Invalidate the in-memory association, never delete the archive.
                    self._vodka_asset = None
                    self._vodka_zip = ""
                    self._vodka_set(status="idle", latest="", asset_size=0, notes=None,
                                    message="Folder changed. Check the official Vodka release.")
            except (ValueError, OSError) as err:
                return str(err)
        return ""

    def vodka_play(self):
        with self.lock:
            if self.running() or self._starting or self._bg_busy("vodka") or self.update.get("status")=="installing":
                return "A game or update is already running."
            self._starting=True
        try:
            settings=self.settings()
            argv,env,cwd=core.vodka_command(settings,self.settings_path,prepare=self.can_run)
            isolated=core.vodka_data_settings(settings,self.settings_path)
            self._sync_for_launch(settings,"vodka")
            if self.can_run:
                core.safety_backup(isolated,self.settings_path,"vodka","launch")
            if self.can_run and settings.get("auto_backup",True):
                try:
                    core.snapshot_save(isolated,kind="auto")
                except Exception as err:
                    self.say(f"Vodka backup failed: {err}")
                    return "Vodka backup failed; launch cancelled to protect saves."
            return self.start("vodka",argv,env,cwd,run_settings=isolated)
        except (ValueError,OSError) as err:
            return str(err)
        finally:
            with self.lock:
                self._starting=False

    def vodka_save_action(self, action, body):
        if not self.can_run:
            return "Preview: no Vodka saves changed."
        with self.lock:
            if self.running() or self._starting or self._bg_busy("vodka"):
                return "Stop the game or wait for the update first."
            try:
                cfg=self.settings()
                if body.get("profile_id")!=cfg["active_profile"]:
                    return "Profile changed. Reopen the Vodka save list."
                isolated=core.vodka_data_settings(cfg,self.settings_path)
                if action=="backup":
                    core.snapshot_save(isolated,kind="manual")
                elif action=="restore":
                    core.sync_guard_recovery(cfg,self.settings_path,"vodka")
                    core.safety_backup(isolated,self.settings_path,"vodka","restore")
                    core.restore_snapshot(isolated,body.get("id"))
                elif action=="archive":
                    core.set_archived(isolated,body.get("id"),body.get("archived") is True)
                else:
                    return "Unknown save action."
            except (ValueError,OSError,TypeError) as err:
                return str(err)
        return "Vodka save operation complete."

    def _vodka_set(self, **changes):
        with self.lock:
            self.vodka_update.update(changes)
        self._send("state",None)

    def vodka_check(self):
        with self.lock:
            if not core.WINDOWS or not self.can_run:
                return "Vodka updates require Windows and a live launcher."
            if self._bg_busy("vodka"):
                return "A Vodka update task is already running."
            self._vodka_set(status="checking",message="Checking official Vodka releases…")
            self._bg_start("vodka",lambda:self._vodka_task("check"))
        return ""

    def vodka_download(self):
        with self.lock:
            if not core.WINDOWS or not self.can_run or self.running() or self._starting or self._bg_busy("vodka") or self._bg_busy("update"):
                return "Vodka download requires an idle Windows launcher."
            if self.vodka_update["status"]!="available":
                return "Check for a Vodka update first."
            self._vodka_set(status="downloading",message="Downloading and verifying Vodka…")
            self._bg_start("vodka",lambda:self._vodka_task("download"))
        return ""

    def vodka_install(self):
        with self.lock:
            if not core.WINDOWS or not self.can_run or self.running() or self._starting or self._bg_busy("vodka") or self._bg_busy("update"):
                return "Stop the game before installing Vodka."
            if self.vodka_update["status"]!="downloaded" or not self._vodka_asset or not self._vodka_zip:
                return "Download and verify Vodka first."
            self._vodka_set(status="installing",message="Installing Vodka into a separate version folder…")
            self._bg_start("vodka",lambda:self._vodka_task("install"))
        return ""

    def vodka_dependencies(self):
        with self.lock:
            if not self.can_run or self.running() or self._starting or self._bg_busy("vodka") or self._bg_busy("update"):
                return "Dependency setup requires an idle launcher."
            try:
                argv,folder=core.vodka_dependency_command(self.settings(),self.settings_path)
            except ValueError as err:
                return str(err)
            release = dict(self.vodka_update)
            self._vodka_set(status="dependencies",message="Installing the required Direct3D runtime…")
            self._bg_start("vodka",lambda:self._vodka_task("dependencies", (argv, folder, release)))
        return ""

    def _vodka_task(self, action, prepared=None):
        try:
            if action=="check":
                info=core.vodka_latest()
                cfg=core.vodka_config(self.settings_path)
                self._vodka_asset=info
                self._vodka_zip=""
                available=not os.path.isfile(os.path.join(cfg["folder"],"vodka.exe")) or not cfg["tag"] or core.version_newer(info["tag"],cfg["tag"])
                self._vodka_set(status="available" if available else "uptodate",latest=info["tag"],asset_size=info["size"],notes=core.parse_notes(info["body"]),message=("Vodka "+info["tag"]+" is available." if available else "Vodka is up to date."))
            elif action=="download":
                info=self._vodka_asset
                if not info:
                    raise ValueError("Check releases first.")
                folder=os.path.join(core.vodka_root(self.settings_path),"downloads",info["tag"])
                self._vodka_zip=core.download_update(info,folder,self.say)
                self._vodka_set(status="downloaded",message="Vodka ZIP verified. Review installation.")
            elif action=="dependencies":
                argv, folder, release = prepared
                result=subprocess.run(argv,cwd=folder,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=240,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
                if result.stdout:
                    for line in result.stdout.decode("utf-8",errors="replace").splitlines()[-100:]:
                        self.say(line)
                if result.returncode or not os.path.isfile(os.path.join(folder,"D3D12","D3D12Core.dll")):
                    raise ValueError("Direct3D setup failed. See Activity, or use Vodka's official launcher.")
                # Installing a dependency is not a release check. Keep any verified package.
                self._vodka_set(**release)
                self.say("Required Direct3D runtime installed.")
            elif action=="install":
                dest=core.vodka_install_verified(self._vodka_asset,self._vodka_zip,self.settings(),self.settings_path)
                self._vodka_set(status="uptodate",message="Vodka installed. Install the required Direct3D runtime before playing.")
                self.say("Installed Vodka in "+dest)
        except Exception as err:
            self._vodka_set(status="error",message=str(err))
            self.say("Vodka: "+str(err))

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
        with self._gpu_lock:
            if force or not self._gpu_cache or time.monotonic() - self._gpu_at > 60:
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
        with self._linux_lock:
            if force or not self._linux_cache or time.monotonic() - self._linux_at > 60:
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
        plan = core.optimize_plan(gpu["vram_mb"], gpu.get("vendor", "") or "nvidia")
        settings.update(plan)
        core.save_settings(settings, self.settings_path)
        profile = "Series X" if plan["profile"] == "x" else "Series S"
        budget = "game-decided textures" if plan["stream_auto"] else f"textures capped at {plan['stream_mb']} MB"
        pic = (f"{plan['upscaler'].upper()} {plan['upscaler_scale'] or 'auto'}, "
               f"frame gen {plan['frame_generation']}" if plan.get("upscaler") else "picture left on auto")
        self.say(f"Optimized for {gpu['name']} ({gpu['vram_mb']} MiB): {profile}, {plan['frame_rate']} fps cap, {budget}, {pic}. "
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

    def create_profile(self, name: object, runtime="cnf") -> str:
        if self.running() or self._starting:
            return "The game is running. Stop it before creating a profile."
        if not isinstance(name, str):
            return "Give the profile a name first."
        try:
            settings = core.add_profile(self.settings(), name)
        except ValueError as err:
            return str(err)
        try:
            target=core.vodka_data_settings(settings,self.settings_path) if runtime=="vodka" else settings
            os.makedirs(core.data_dir(target),exist_ok=True)
        except (ValueError,OSError) as err:
            return str(err)
        core.save_settings(settings,self.settings_path,write_runtime=False)
        self.say(f"Profile “{settings['profiles'][-1]['name']}” created and active. Its saves start fresh.")
        return ""

    def switch_profile(self, profile_id: object) -> str:
        if not isinstance(profile_id, str):
            return "That profile is not here."
        if self.running() or self._starting:
            return "The game is running. Stop it before switching profiles."
        try:
            settings = core.switch_profile(self.settings(), profile_id)
        except ValueError as err:
            return str(err)
        core.save_settings(settings,self.settings_path,write_runtime=False)
        name = next(p["name"] for p in settings["profiles"] if p["id"] == profile_id)
        self.say(f"Active profile: {name}. It takes effect at the next launch.")
        return ""

    def rename_profile(self, profile_id: object, name: object) -> str:
        if not isinstance(profile_id, str) or not isinstance(name, str):
            return "Give the profile a name first."
        try:
            settings = core.rename_profile(self.settings(), profile_id, name)
        except ValueError as err:
            return str(err)
        core.save_settings(settings,self.settings_path,write_runtime=False)
        clean = next(p["name"] for p in settings["profiles"] if p["id"] == profile_id)
        self.say(f"Profile renamed to “{clean}”.")
        return ""

    def delete_profile(self, profile_id: object) -> str:
        if not isinstance(profile_id, str):
            return "That profile is not here."
        if self.running() or self._starting:
            return "The game is running. Stop it before deleting a profile."
        try:
            settings, doomed = core.remove_profile(self.settings(), profile_id)
        except ValueError as err:
            return str(err)
        # Only ever delete the folder this launcher created for that profile, inside the Larp folder.
        # Assert the target's parent really is <larp>/profiles: deriving both sides of the
        # comparison from profile_id itself would make the check pass for any traversal id.
        profiles_root = os.path.abspath(os.path.join(settings["larp_dir"], "profiles"))
        root = os.path.abspath(os.path.join(profiles_root, profile_id))
        target = os.path.abspath(doomed)
        if os.path.dirname(root) != profiles_root or os.path.dirname(target) != root:
            return "Refusing: that folder is outside the profiles folder."
        if core.WINDOWS and os.path.isdir(os.path.join(core.vodka_root(self.settings_path),"userdata")):
            try:
                isolated=core.vodka_data_settings({**settings,"active_profile":profile_id},self.settings_path)
                if os.path.exists(core.data_dir(isolated)) or core.list_snapshots(isolated):
                    return "This shared profile has Vodka data or backups. Removing it is disabled to protect them."
            except ValueError as err:
                return str(err)
        if os.path.isdir(root):
            try:
                if getattr(self,"can_run",False):
                    core.safety_backup({**settings,"active_profile":profile_id},self.settings_path,"cnf","delete")
            except (ValueError,OSError) as err:
                return "Profile deletion cancelled: safety backup failed. "+str(err)
            shutil.rmtree(root, ignore_errors=True)
        core.save_settings(settings,self.settings_path,write_runtime=False)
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
        self.check_self_update(force=force)
        if self._bg_busy("update"):
            return ""
        if not force and self.update["status"] in ("available", "uptodate", "downloaded") \
                and time.monotonic() - self._update_checked_at < 3600 \
                and not self._cnf_build_changed(self.update, self.version(self.settings())):
            return ""
        self._update_set(status="checking", message="Checking for updates...")
        self._bg_start("update", lambda: self._update_run(self._check_thread))
        return ""

    def _check_thread(self) -> None:
        settings = self.settings()
        detected = core.larp_version(settings["larp_dir"])
        installed = detected or "not detected"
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
                             message=(f"larp {info['tag']} is available — you have {detected}."
                                      if detected else
                                      f"larp {info['tag']} is available — your installed version couldn't be detected."))
            self.say(f"Update available: larp {info['tag']} (you have {installed}).")
        else:
            self._update_set(status="uptodate", latest=info["tag"], installed=installed, path="", notes=None,
                             message=f"You're up to date (larp {installed}).")
            self.say(f"Update check: you're up to date (larp {installed}).")

    def _self_set(self, **changes) -> None:
        with self.lock:
            self.self_update.update(changes)
        self._send("state", None)

    def _self_update_run(self, target) -> None:
        try:
            target()
        except Exception as err:  # the thread's own errors land on the page, never in a traceback
            self._self_set(status="error", message=f"Something went wrong: {err}")
            self.say(f"Launcher update check: something went wrong ({err}).")

    def check_self_update(self, force: bool = False) -> str:
        """Checks GitHub for a newer CNF Launcher release (startup + manual check)."""
        if self._bg_busy("selfupdate"):
            return ""
        if not force and self.self_update["status"] in ("available", "uptodate") \
                and time.monotonic() - self._self_checked_at < 3600:
            return ""
        self._self_set(status="checking", message="Checking for a new CNF Launcher version...")
        self._bg_start("selfupdate", lambda: self._self_update_run(self._self_check_thread))
        return ""

    def _self_check_thread(self) -> None:
        try:
            info = core.check_self_update()
        except ValueError as err:
            self._self_set(status="error", latest="",
                           message=f"Couldn't check for launcher updates. {err}")
            self.say(f"Launcher update check failed: {err}")
            return
        self._self_checked_at = time.monotonic()
        if info["available"]:
            self._self_set(status="available", latest=info["tag"], current=info["current"],
                           url=info["page_url"], asset_name=info["asset_name"],
                           message=f"CNF Launcher {info['tag']} is available — you have v{info['current']}.")
            self.say(f"Launcher update available: CNF Launcher {info['tag']} (you have v{info['current']}).")
        else:
            self._self_set(status="uptodate", latest=info["tag"], current=info["current"], url="",
                           asset_name="",
                           message=f"You're up to date (CNF Launcher v{info['current']}).")
            self.say(f"Launcher update check: you're up to date (CNF Launcher v{info['current']}).")

    def download_update(self) -> str:
        if self._bg_busy("update"):
            return "An update step is already running."
        if self.update["status"] != "available":
            return "No update is waiting to download. Check for updates first."
        if self._cnf_build_changed(self.update, self.version(self.settings())):
            return "The CNF build changed. Check for updates again."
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
                         asset_name=info["asset_name"], asset_size=info["size"], notes=core.parse_notes(info.get("body", "")),
                         message=f"larp {info['tag']} downloaded and verified. Ready to install.")

    def install_update(self) -> str:
        if self._bg_busy("vodka"):
            return "Wait for the Vodka update task to finish."
        if self._bg_busy("update"):
            return "An update step is already running."
        if self.running() or self._starting:
            return "The game is running. Stop it before installing an update."
        if self.update["status"] != "downloaded" or not self.update.get("path"):
            return "Download and verify the update first."
        if self._cnf_build_changed(self.update, self.version(self.settings())):
            return "The CNF build changed. Check for updates again."
        if not self.can_run:
            return "Preview: the update would install here (your settings are backed up first)."
        self._update_set(status="installing", message="Installing the update...")
        self._bg_start("update", lambda: self._update_run(self._install_thread))
        return ""

    def _install_thread(self) -> None:
        settings = self.settings()
        if self._cnf_build_changed(self.update, self.version(settings)):
            self._update_set(status="error", message="The CNF build changed. Check for updates again.")
            return
        try:
            if self.can_run:
                for p in settings["profiles"]:
                    core.safety_backup({**settings,"active_profile":p["id"]},self.settings_path,"cnf","update")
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
        core.save_settings(settings,self.settings_path,write_runtime=False)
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
        if self.running() or self._starting:
            return "The game is running. Stop it before backing up saves."
        try:
            dest = core.snapshot_save(self.settings(), kind="manual")
        except Exception as err:
            return f"Backup failed: {err}"
        self.say(f"Saves backed up to {dest}.")
        return "Saves backed up."

    def restore_save(self, snap_id: object, expected_profile_id: object = None) -> str:
        if self.running() or self._starting:
            return "The game is running. Stop it before restoring saves."
        if not isinstance(snap_id, str):
            return "That backup is not here."
        try:
            settings = self.settings()
            if expected_profile_id is not None and expected_profile_id != settings["active_profile"]:
                return "The active profile changed. Reopen the save list before restoring."
            core.sync_guard_recovery(settings,self.settings_path,"cnf")
            if self.can_run:core.safety_backup(settings,self.settings_path,"cnf","restore")
            keep = core.restore_snapshot(settings, snap_id)
        except ValueError as err:
            return str(err)
        except Exception as err:
            return f"Restore failed: {err}"
        self.say(f"Restored saves from {snap_id}. Your previous saves were backed up to {keep}.")
        return "Saves restored."

    # ---- the smaller requests

    def folder_of(self, what: str) -> str | None:
        settings = self.settings()
        if what == "vodka-logs" and core.WINDOWS:
            try:
                return core.logs_dir(core.vodka_data_settings(settings, self.settings_path))
            except ValueError:
                return None
        return {"logs": core.logs_dir(settings), "game": settings["game_dir"],
                "larp": settings["larp_dir"], "settings": core.config_dir(), "safety-backups":core.safety_root(self.settings_path)}.get(what)

    def open_folder(self, what: str) -> str:
        path = self.folder_of(what)
        if path is None:
            return "No such folder."
        if not self.can_run:
            return f"Preview: this would open {path}"
        try:
            if what=="safety-backups":os.makedirs(path,exist_ok=True)
            core.open_folder(path)
        except OSError as err:
            return f"Could not open {path}: {err}"
        return ""

    def browse(self, key: object) -> tuple[str, str]:
        """A folder picker for one of the folder settings, or a file picker for the background picture.
        Returns (message, chosen path)."""
        if key not in ("game_dir", "larp_dir", "background", "avatar", "proton_dir", "vodka_dir"):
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
        start = core.vodka_config(self.settings_path)["folder"] if key=="vodka_dir" else self.settings()[key]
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
            if name == f"cnf-{self.server.server_port}" and hmac.compare_digest(value, self.token):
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
            "Set-Cookie": f"cnf-{self.server.server_port}={self.token}; HttpOnly; SameSite=Strict; Path=/",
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
                    lines = list(data)  # do not mutate the list shared with other listeners
                    while len(lines) < 128:
                        try:
                            event, data = q.get_nowait()
                        except queue.Empty:
                            break
                        if event != "log":
                            break
                        lines.extend(data)
                    self._emit("log", lines)
                if event != "log":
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
            current = launcher.settings()
            if any(key in body and body[key] != current[key] for key in ("profiles", "active_profile")):
                self._refuse(409, "Profiles changed in another window. Reload before saving settings.")
                return
            core.save_settings({**current, **body}, launcher.settings_path)
        elif path == "/api/save-sync":
            if body.get("action")=="inspect":
                with launcher.lock:
                    message=launcher.save_sync_action(body)
                    report=None
                    if not message:
                        try:report=core.sync_inspect(launcher.settings(),launcher.settings_path)
                        except (ValueError,OSError) as err:message=str(err)
                self._json(200,{"message":message,"sync":report,"state":launcher.state()})
                return
            message=launcher.save_sync_action(body)
        elif path == "/api/runtime-select":
            message = launcher.select_runtime(body.get("runtime"))
        elif path == "/api/shared-settings":
            message = launcher.shared_settings(body)
        elif path == "/api/vodka-browse":
            key=body.get("key")
            if key not in ("game_dir","vodka_dir","background","avatar"):
                self._refuse(400,"Not a shared folder setting.")
                return
            message,chosen=launcher.browse(key)
            if chosen:
                message=launcher.vodka_configure({"folder":chosen}) if key=="vodka_dir" else launcher.shared_settings({key:chosen})
        elif path == "/api/vodka-config":
            message = launcher.vodka_configure(body)
        elif path == "/api/vodka-play":
            message = launcher.vodka_play()
        elif path == "/api/vodka-check":
            message = launcher.vodka_check()
        elif path == "/api/vodka-download":
            message = launcher.vodka_download()
        elif path == "/api/vodka-install":
            message = launcher.vodka_install()
        elif path == "/api/vodka-dependencies":
            message = launcher.vodka_dependencies()
        elif path == "/api/vodka-save":
            message = launcher.vodka_save_action(body.get("action"),body)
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
        elif path == "/api/launcher-check":
            message = (launcher.check_self_update(force=True) if launcher.can_run
                       else "Preview: no releases checked.")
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
            message = launcher.create_profile(body.get("name"),body.get("runtime","cnf"))
        elif path == "/api/profile-switch":
            message = launcher.switch_profile(body.get("id"))
        elif path == "/api/profile-rename":
            message = launcher.rename_profile(body.get("id"), body.get("name"))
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
        elif path in ("/api/backup-saves", "/api/restore-save", "/api/archive-save"):
            with launcher.lock:
                expected = body.get("profile_id")
                if expected is not None and expected != launcher.settings()["active_profile"]:
                    self._refuse(409, "The active profile changed. Reopen the save list.")
                    return
                if not launcher.can_run:
                    message = "Preview: no saves changed."
                elif path == "/api/backup-saves":
                    message = launcher.backup_saves()
                elif path == "/api/restore-save":
                    message = launcher.restore_save(body.get("id"), expected)
                else:
                    message = launcher.archive_save(body.get("id"), body.get("archived"))
        else:
            self._refuse(404, "Nothing here.")
            return
        launcher.refresh_presence()
        self._json(200, {"message": message, "state": launcher.state()})


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False


def _focus_launcher_window() -> bool:
    """Brings the launcher's browser window back to the front (restoring it if minimized).

    Best-effort and silent: when the game closes the user is usually looking at the
    desktop, so the launcher surfacing itself is the cue that the session ended.
    """
    try:
        if core.WINDOWS:
            return _focus_window_windows()
        if sys.platform == "darwin":
            return False
        for args in (["wmctrl", "-a", "CNF Launcher"],
                     ["xdotool", "search", "--name", "CNF Launcher", "windowactivate"]):
            if shutil.which(args[0]):
                return subprocess.run(args, timeout=5, capture_output=True).returncode == 0
    except Exception:
        pass
    return False


def _focus_window_windows() -> bool:
    import ctypes
    user32 = ctypes.windll.user32
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    user32.EnumWindows.argtypes = [WNDENUMPROC, ctypes.c_void_p]
    user32.EnumWindows.restype = ctypes.c_bool
    user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    found = []

    def cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, buf, 512)
        if "CNF Launcher" in buf.value:
            found.append(hwnd)
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    if not found:
        return False
    hwnd = found[0]
    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)
    return user32.GetForegroundWindow() == hwnd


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
