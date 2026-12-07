"""The CNF Launcher's core: settings, the launch command, and small process helpers.

Patterned on the Mandy/Leonida launcher core (tools/leonida_launcher.py, GPL-3.0,
ProjectLeonida/mandy), rewritten for CNF/larp. The split of homes is the point:

- this launcher's own choices (folders, profile, mouse camera, intro) live in
  %APPDATA%\\CNFLauncher\\launcher.json;
- frame_rate and stream_budget live in the Larp folder's options.ini, the file
  bin\\launch.ps1 reads, so series-s.cmd and this launcher always agree;
- mouse & keyboard controls live in controls.ini, the file F10 edits in game;
- the game folder is mirrored into game-dir.txt (what configure.cmd writes)
  whenever it points at a folder that really holds the game.

PLAY launches bin\\larp.exe directly with the same environment bin\\launch.ps1
sets (that script scrubs inherited LARP_* variables, so the launcher cannot
pass its own through it), the same arguments, and output streamed to the page
and to logs\\play.log.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile

WINDOWS = os.name == "nt"
EXPECTED_EXE = "game_scarlett_master.exe"
def default_larp_dir() -> str:
    """Where a CNF install is expected when settings don't say: an existing install wins, else ~/Larp."""
    home = os.path.expanduser("~")
    local = os.environ.get("LOCALAPPDATA")
    candidates = [os.path.join(home, "Larp")]
    if local:
        candidates.append(os.path.join(local, "CNF-Larp"))
    for candidate in candidates:
        if os.path.isfile(os.path.join(candidate, "bin", "larp.exe")):
            return candidate
    return candidates[0]
FRAME_RATES = ("30", "40", "60")

DEFAULTS: dict = {
    "larp_dir": "",
    "game_dir": "",
    "profile": "s",            # "s" = Series S profile, "x" = Series X
    "frame_rate": "60",
    "stream_budget": "default",
    "stream_auto": True,
    "stream_mb": 2500,
    "kb_enabled": False,
    "mouse_camera": "direct",  # or "stick"
    "skip_intro": True,
    "auto_backup": True,
    "checkpoint_backups": True,
    "background": "",
    "proton_dir": "",          # Linux only: chosen Proton folder (PROTONPATH); "" = auto-detect
    "discord_enabled": True,
    "discord_client_id": "1579510903324410060",  # public ID of the CNF Launcher Discord app
    "language": "en",          # UI language: "en" or "es"
    "active_profile": "default",
    "avatar": "",              # mirror of the active profile's picture choice (Settings field)
}
CHOICES = {
    "profile": ("s", "x"),
    "mouse_camera": ("direct", "stick"),
    "language": ("en", "es"),
}
# Only these keys are the launcher's own; the rest live in the Larp folder's files.
OWN_KEYS = ("larp_dir", "game_dir", "profile", "mouse_camera", "skip_intro", "background", "auto_backup",
            "checkpoint_backups", "proton_dir",
            "discord_enabled", "discord_client_id", "language")


# ---------------------------------------------------------------- settings

def config_dir() -> str:
    if WINDOWS:
        base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "CNFLauncher")


def config_path() -> str:
    return os.path.join(config_dir(), "launcher.json")


def _pair_from_budget(budget: object, mb: object) -> tuple[bool, int, str] | None:
    """(stream_auto, stream_mb, stream_budget) derived from a budget string alone; None when unusable."""
    if isinstance(budget, str):
        text = budget.strip().lower()
        if text == "default":
            return True, _mb_or(mb), "default"
        if text.isdigit():
            return False, int(text), text
    return None


def _mb_or(value: object) -> int:
    try:
        mb = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 2500
    return mb if 500 <= mb <= 10000 else 2500


def normalise(data: object) -> dict:
    """The defaults with every valid value of `data` laid over them; anything of the wrong type is dropped."""
    settings = dict(DEFAULTS)
    settings["profiles"] = [{"id": "default", "name": "Player 1", "avatar": ""}]
    if not isinstance(data, dict):
        return settings
    for key in ("larp_dir", "game_dir", "background", "proton_dir", "discord_client_id"):
        value = data.get(key)
        if isinstance(value, str):
            settings[key] = value.strip()
    for key, choices in CHOICES.items():
        value = data.get(key)
        if value in choices:
            settings[key] = value
    if data.get("mouse_camera") in ("0", "off"):
        settings["mouse_camera"] = "stick"
    rate = data.get("frame_rate")
    if isinstance(rate, int) and str(rate) in FRAME_RATES:
        rate = str(rate)
    if isinstance(rate, str) and rate.strip() in FRAME_RATES:
        settings["frame_rate"] = rate.strip()
    # The UI's own pair (auto + slider) wins when present; a bare budget (from options.ini) derives the pair.
    auto_in, mb_in = data.get("stream_auto"), data.get("stream_mb")
    if auto_in is True:
        pair = (True, _mb_or(mb_in), "default")
    elif auto_in is False:
        pair = (False, _mb_or(mb_in), str(_mb_or(mb_in)))
    else:
        pair = _pair_from_budget(data.get("stream_budget"), mb_in) or (True, _mb_or(mb_in), "default")
    settings["stream_auto"], settings["stream_mb"], settings["stream_budget"] = pair
    for key in ("kb_enabled", "skip_intro", "auto_backup", "checkpoint_backups", "discord_enabled"):
        if isinstance(data.get(key), bool):
            settings[key] = data[key]
    if not re.fullmatch(r"\d{5,24}", settings.get("discord_client_id", "")):
        settings["discord_client_id"] = ""  # not a Discord snowflake: presence stays off
    profiles = []
    raw = data.get("profiles")
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("name"), str):
                avatar = item.get("avatar") if isinstance(item.get("avatar"), str) else ""
                profiles.append({"id": item["id"], "name": item["name"], "avatar": avatar.strip()})
    if not profiles:
        profiles = [{"id": "default", "name": "Player 1", "avatar": ""}]
    if not any(p["id"] == "default" for p in profiles):
        profiles.insert(0, {"id": "default", "name": "Player 1", "avatar": ""})
    settings["profiles"] = profiles
    wanted = data.get("active_profile")
    settings["active_profile"] = wanted if any(p["id"] == wanted for p in profiles) else profiles[0]["id"]
    active_profile = next(p for p in profiles if p["id"] == settings["active_profile"])
    posted_avatar = data.get("avatar")
    if isinstance(posted_avatar, str):
        active_profile["avatar"] = posted_avatar.strip()
    settings["avatar"] = active_profile["avatar"]
    return settings


# ---------------------------------------------------------------- the Larp folder's own files

def _ini_values(path: str) -> dict:
    """key = value lines of an ini file, `;`/`#` comments stripped, keys lowercased (as launch.ps1 reads them)."""
    values: dict = {}
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return values
    for line in lines:
        cut = len(line)
        for mark in (";", "#"):
            at = line.find(mark)
            if at >= 0:
                cut = min(cut, at)
        text = line[:cut].strip()
        if "=" not in text:
            continue
        key, value = text.split("=", 1)
        values[key.strip().lower()] = value.strip()
    return values


def _write_ini_key(path: str, key: str, value: str) -> None:
    """Sets one key in an ini file, leaving every other line (comments included) alone."""
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        lines = []
    done = False
    for i, line in enumerate(lines):
        cut = len(line)
        for mark in (";", "#"):
            at = line.find(mark)
            if at >= 0:
                cut = min(cut, at)
        head = line[:cut].strip()
        if "=" in head and head.split("=", 1)[0].strip().lower() == key.lower():
            lines[i] = f"{key} = {value}"
            done = True
            break
    if not done:
        lines.append(f"{key} = {value}")
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")


def _game_dir_file(larp_dir: str) -> str:
    return os.path.join(larp_dir, "game-dir.txt")


def read_game_dir(larp_dir: str) -> str:
    try:
        with open(_game_dir_file(larp_dir), encoding="utf-8-sig", errors="replace") as f:
            return f.readline().strip()
    except OSError:
        return ""


def load_settings(path: str | None = None) -> dict:
    try:
        with open(path or config_path(), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        data = None
    settings = normalise(data if isinstance(data, dict) else None)
    larp_dir = settings["larp_dir"]
    if not larp_dir.strip():
        larp_dir = default_larp_dir()
        settings["larp_dir"] = larp_dir
    options = _ini_values(os.path.join(larp_dir, "options.ini"))
    # options.ini is the truth for its two keys (series-s.cmd reads the same file).
    merged = dict(settings)
    merged["frame_rate"] = options.get("frame_rate", settings["frame_rate"])
    merged["stream_budget"] = options.get("stream_budget", settings["stream_budget"])
    merged["stream_auto"] = None   # the ini budget below derives the pair
    merged["stream_mb"] = settings["stream_mb"]
    settings = normalise(merged)
    controls = _ini_values(os.path.join(larp_dir, "controls.ini"))
    if controls.get("enabled") in ("0", "1"):
        settings["kb_enabled"] = controls["enabled"] == "1"
    if not settings["game_dir"]:
        settings["game_dir"] = read_game_dir(larp_dir)
    return settings


def save_settings(settings: dict, path: str | None = None) -> None:
    settings = normalise(settings)
    own = {key: settings[key] for key in OWN_KEYS}
    own["profiles"] = settings.get("profiles", [])
    own["active_profile"] = settings.get("active_profile", "default")
    target = path or config_path()
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w", encoding="utf-8", newline="\n") as f:
        json.dump(own, f, indent=2, ensure_ascii=False)
        f.write("\n")
    larp_dir = settings["larp_dir"]
    if larp_dir:
        _write_ini_key(os.path.join(larp_dir, "options.ini"), "frame_rate", settings["frame_rate"])
        _write_ini_key(os.path.join(larp_dir, "options.ini"), "stream_budget", settings["stream_budget"])
        _write_ini_key(os.path.join(larp_dir, "controls.ini"), "enabled", "1" if settings["kb_enabled"] else "0")
        if settings["game_dir"] and game_exe_present(settings["game_dir"]):
            # Mirror into game-dir.txt, where configure.cmd and launch.ps1 look.
            with open(_game_dir_file(larp_dir), "w", encoding="utf-8", newline="\n") as f:
                f.write(os.path.normpath(settings["game_dir"]) + "\n")


# ---------------------------------------------------------------- folders, version, checks

def game_exe_present(folder: str) -> bool:
    return bool(folder) and os.path.isfile(os.path.join(folder, EXPECTED_EXE))


def larp_exe(larp_dir: str) -> str:
    return os.path.join(larp_dir, "bin", "larp.exe")


def larp_version(larp_dir: str) -> str:
    """The larp version in the folder's BUILD.txt (its first line names it), or ""."""
    try:
        with open(os.path.join(larp_dir, "BUILD.txt"), encoding="utf-8-sig", errors="replace") as f:
            head = f.read(4096)
    except OSError:
        return ""
    match = re.search(r"v\d+\.\d+\.\d+", head)
    return match.group(0) if match else ""


def linux_data_base() -> str:
    """Upstream Linux's data base (its LARP_LINUX_DATA): $LARP_HOME, else $XDG_DATA_HOME/larp.

    A user who set LARP_HOME only inside ~/.config/larp/linux.env is not seen here (the env vars
    above are what run.sh's own defaults fall back from too); snapshots then point at the default.
    """
    home = os.environ.get("LARP_HOME", "").strip()
    if home:
        return home
    xdg = os.environ.get("XDG_DATA_HOME", "").strip() or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(xdg, "larp")


def linux_profile_base(settings: dict) -> str:
    """The LARP_LINUX_DATA for the active profile on Linux: the shared base for the default
    profile, a per-profile base (own data dir and Proton prefix) for any other."""
    base = linux_data_base()
    profile = settings.get("active_profile", "default")
    if profile == "default":
        return base
    return os.path.join(base, "profiles", profile)


def logs_dir(settings: dict) -> str:
    if not WINDOWS:
        return linux_profile_base(settings)
    return os.path.join(settings["larp_dir"], "logs")


def data_dir(settings: dict) -> str:
    """Where this profile's saves and game settings live (the game's LARP_DATA_DIR).

    Windows keeps them in the Larp folder. Linux upstream keeps them outside the install folder
    (~/.local/share/larp/data by default, wine-converted by run.sh), so the resolver mirrors that.
    """
    if not WINDOWS:
        return os.path.join(linux_profile_base(settings), "data")
    if settings.get("active_profile", "default") == "default":
        return os.path.join(settings["larp_dir"], "data")
    return os.path.join(settings["larp_dir"], "profiles", settings["active_profile"], "data")


def profile_slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or "profile"


def add_profile(settings: dict, name: str) -> dict:
    """A copy of settings with a new profile appended and made active. Raises ValueError with a plain sentence."""
    clean = name.strip()
    if not clean:
        raise ValueError("Give the profile a name first.")
    slug = profile_slug(clean)
    if any(p["id"] == slug for p in settings["profiles"]):
        raise ValueError(f"A profile named “{clean}” already exists here.")
    out = dict(settings)
    out["profiles"] = [dict(p) for p in settings["profiles"]] + [{"id": slug, "name": clean, "avatar": ""}]
    out["active_profile"] = slug
    out["avatar"] = ""
    return out


def switch_profile(settings: dict, profile_id: str) -> dict:
    if not any(p["id"] == profile_id for p in settings["profiles"]):
        raise ValueError("That profile is not here any more.")
    out = dict(settings)
    out["profiles"] = [dict(p) for p in settings["profiles"]]
    out["active_profile"] = profile_id
    out["avatar"] = next(p["avatar"] for p in out["profiles"] if p["id"] == profile_id)
    return out


def remove_profile(settings: dict, profile_id: str) -> tuple[dict, str]:
    """(settings without the profile, its data folder to delete). The default profile cannot be removed."""
    if profile_id == "default":
        raise ValueError("The default profile holds your original saves and can't be removed.")
    if not any(p["id"] == profile_id for p in settings["profiles"]):
        raise ValueError("That profile is not here any more.")
    out = dict(settings)
    out["profiles"] = [dict(p) for p in settings["profiles"] if p["id"] != profile_id]
    if out["active_profile"] == profile_id:
        out["active_profile"] = "default"
        out["avatar"] = next(p["avatar"] for p in out["profiles"] if p["id"] == "default")
    doomed = os.path.join(settings["larp_dir"], "profiles", profile_id, "data")
    return out, doomed


def _container_dir(data_root: str) -> str:
    """The title container inside a profile's data folder (the folder holding saves\\ and storage\\)."""
    preferred = os.path.join(data_root, "7952987A")
    if os.path.isdir(os.path.join(preferred, "saves")):
        return preferred
    try:
        for name in sorted(os.listdir(data_root)):
            candidate = os.path.join(data_root, name)
            if os.path.isdir(os.path.join(candidate, "saves")):
                return candidate
    except OSError:
        pass
    return preferred


def snapshots_root(larp_dir: str) -> str:
    return os.path.join(larp_dir, "save-snapshots")


def snapshot_save(settings: dict, kind: str = "manual", keep_auto: int = 20) -> str:
    """Copies the profile's saves+storage pair (which must travel together) into a timestamped snapshot."""
    import shutil
    from datetime import datetime, timedelta
    container = _container_dir(data_dir(settings))
    pid = settings.get("active_profile", "default")
    base = datetime.now()
    dest = ""
    for attempt in range(60):
        stamp = (base + timedelta(seconds=attempt)).strftime("%Y%m%d-%H%M%S")
        dest = os.path.join(snapshots_root(settings["larp_dir"]), pid, f"{kind}-{stamp}")
        if not os.path.exists(dest):
            break
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    for part in ("saves", "storage"):
        source = os.path.join(container, part)
        if os.path.isdir(source):
            shutil.copytree(source, os.path.join(dest, part))
    if kind == "auto":
        autos = [s for s in list_snapshots(settings) if s["kind"] == "auto" and not s["archived"]]
        for old in autos[keep_auto:]:
            shutil.rmtree(os.path.join(snapshots_root(settings["larp_dir"]), pid, old["id"]), ignore_errors=True)
    if kind == "checkpoint":
        checkpoints = [s for s in list_snapshots(settings) if s["kind"] == "checkpoint" and not s["archived"]]
        for old in checkpoints[20:]:
            shutil.rmtree(os.path.join(snapshots_root(settings["larp_dir"]), pid, old["id"]), ignore_errors=True)
    return dest


def list_snapshots(settings: dict) -> list[dict]:
    from datetime import datetime
    pid = settings.get("active_profile", "default")
    root = os.path.join(snapshots_root(settings["larp_dir"]), pid)
    out: list[dict] = []
    if os.path.isdir(root):
        for name in sorted(os.listdir(root), reverse=True):
            path = os.path.join(root, name)
            if not os.path.isdir(path):
                continue
            kind = next((k for k in ("pre-restore", "checkpoint", "auto", "manual") if name.startswith(k + "-")), "saved")
            size = 0
            for dirpath, _dirs, files in os.walk(path):
                for filename in files:
                    try:
                        size += os.path.getsize(os.path.join(dirpath, filename))
                    except OSError:
                        pass
            stamp = name[len(kind) + 1:] if "-" in name else ""
            try:
                when = datetime.strptime(stamp, "%Y%m%d-%H%M%S").timestamp()
            except ValueError:
                when = os.path.getmtime(path)
            out.append({"id": name, "kind": kind if kind in ("auto", "manual", "pre-restore", "checkpoint") else "saved",
                        "time": when, "size": size,
                        "archived": os.path.isfile(os.path.join(path, "ARCHIVED"))})
    out.sort(key=lambda s: (not s["archived"], -s["time"]))
    return out


def restore_snapshot(settings: dict, snap_id: str) -> str:
    """Restores a snapshot's saves+storage over the live ones; the current state is snapshotted first."""
    import shutil
    if not re.fullmatch(r"(auto|manual|pre-restore|checkpoint)-\d{8}-\d{6}", snap_id or ""):
        raise ValueError("That backup is not here any more.")
    pid = settings.get("active_profile", "default")
    source_root = os.path.join(snapshots_root(settings["larp_dir"]), pid, snap_id)
    if not os.path.isdir(source_root):
        raise ValueError("That backup is not here any more.")
    keep = snapshot_save(settings, kind="pre-restore")
    container = _container_dir(data_dir(settings))
    for part in ("saves", "storage"):
        target = os.path.join(container, part)
        if os.path.isdir(target):
            shutil.rmtree(target, ignore_errors=True)
        source = os.path.join(source_root, part)
        if os.path.isdir(source):
            shutil.copytree(source, target)
    return keep


def set_archived(settings: dict, snap_id: str, archived: bool) -> None:
    """Marks/unmarks a snapshot as archived: archived snapshots are exempt from auto-pruning, forever."""
    if not re.fullmatch(r"(auto|manual|pre-restore|checkpoint)-\d{8}-\d{6}", snap_id or ""):
        raise ValueError("That backup is not here any more.")
    folder = os.path.join(snapshots_root(settings["larp_dir"]), settings.get("active_profile", "default"), snap_id)
    if not os.path.isdir(folder):
        raise ValueError("That backup is not here any more.")
    marker = os.path.join(folder, "ARCHIVED")
    if archived:
        open(marker, "w").close()
    elif os.path.isfile(marker):
        os.remove(marker)


def current_save_info(settings: dict) -> dict | None:
    """Newest save-file time and total save size for the active profile, or None when there is no save yet."""
    saves = os.path.join(_container_dir(data_dir(settings)), "saves")
    newest = 0.0
    size = 0
    if os.path.isdir(saves):
        for dirpath, _dirs, files in os.walk(saves):
            for filename in files:
                try:
                    st = os.stat(os.path.join(dirpath, filename))
                except OSError:
                    continue
                size += st.st_size
                newest = max(newest, st.st_mtime)
    return {"time": newest, "size": size} if newest else None


class SaveWatcher:
    """Calls back once per settled autosave while the game runs.

    The game never logs a successful autosave (the layer only warns on
    failure), but every autosave writes a fresh version folder
    (v<N>/manifest + blobs) under saves/<user>/<container>/. We poll that
    subtree's (path, size, mtime) signature: a change starts a settle
    countdown, and when the signature is stable for `settle_polls`
    consecutive polls the callback fires exactly once. The signature at
    start() is the baseline, so only writes during play trigger. Only the
    saves subtree is watched — temp/telemetry churn elsewhere in the data
    folder would false-trigger constantly.
    """

    def __init__(self, saves_dir: str, callback, poll_interval: float = 3.0, settle_polls: int = 2):
        self.saves_dir = saves_dir
        self.callback = callback
        self.poll_interval = poll_interval
        self.settle_polls = settle_polls
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _signature(self) -> tuple:
        sig = []
        if os.path.isdir(self.saves_dir):
            for dirpath, _dirs, files in os.walk(self.saves_dir):
                for filename in files:
                    path = os.path.join(dirpath, filename)
                    try:
                        st = os.stat(path)
                    except OSError:
                        continue
                    sig.append((path, st.st_size, int(st.st_mtime * 1000)))
        sig.sort()
        return tuple(sig)

    def _run(self) -> None:
        baseline = self._signature()
        previous = baseline
        stable_polls = 0
        while not self._stop.wait(self.poll_interval):
            sig = self._signature()
            if sig == baseline:
                stable_polls = 0
                previous = sig
                continue
            if sig == previous:
                stable_polls += 1
                if stable_polls >= self.settle_polls:
                    try:
                        self.callback()
                    except Exception:
                        pass  # a failed checkpoint must never take the watcher (or game) down
                    baseline = sig
                    stable_polls = 0
            else:
                stable_polls = 0
            previous = sig

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="save-watcher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.poll_interval + 2)
            self._thread = None


# ---------------------------------------------------------------- graphics card / NVIDIA profile

def _run_capture(command: list[str], cwd: str, timeout: float = 15.0) -> str:
    kwargs: dict = {"creationflags": subprocess.CREATE_NO_WINDOW} if WINDOWS else {}
    try:
        done = subprocess.run(command, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, check=False, stdin=subprocess.DEVNULL, **kwargs)
    except (OSError, subprocess.SubprocessError):
        return ""
    return (done.stdout or "") + (done.stderr or "")


def recommended_profile_mb(vram_mb: int) -> int:
    """Upstream's rule: 2048 MiB for 12 GB+ cards, 1024 MiB below that."""
    return 2048 if vram_mb >= 12000 else 1024


def profile_mb_now(larp_dir: str) -> int | None:
    """The shader heap (MiB) larp.exe reports for its NVIDIA profile, or None when unset/unreadable.
    Asking needs no admin rights."""
    exe = larp_exe(larp_dir)
    if not os.path.isfile(exe):
        return None
    match = re.search(r"(\d+)\s*MiB", _run_capture([exe, "nv-profile"], cwd=larp_dir))
    return int(match.group(1)) if match else None


def _probe_gpu_windows() -> dict:
    """Best-effort primary-GPU probe on Windows via the display-class registry keys.

    Returns {"vendor", "name", "vram_mb"} for the largest adapter found, or the
    zero dict. Never raises: detection is advisory, picking wrong must not crash.
    """
    empty = {"vendor": "", "name": "", "vram_mb": 0}
    try:
        import winreg
        base = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
        best = None
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base) as root:
            for i in range(64):
                try:
                    key = winreg.OpenKey(root, f"{i:04d}")
                except OSError:
                    break
                with key:
                    def _value(name):
                        try:
                            return winreg.QueryValueEx(key, name)[0]
                        except OSError:
                            return None
                    desc = _value("DriverDesc") or _value("Device Desc") or ""
                    if not desc or "Basic Display" in str(desc):
                        continue
                    raw = _value("HardwareInformation.qwMemorySize")
                    if isinstance(raw, (bytes, bytearray)):
                        vram = int.from_bytes(raw, "little") // 1048576
                    elif isinstance(raw, int):
                        vram = raw // 1048576
                    else:
                        vram = 0
                    low = str(desc).lower()
                    vendor = ("nvidia" if "nvidia" in low else
                              "amd" if ("amd" in low or "radeon" in low) else
                              "intel" if "intel" in low else "")
                    score = (vram, 1 if vendor in ("nvidia", "amd") else 0)
                    if best is None or score > best[0]:
                        best = (score, {"vendor": vendor, "name": str(desc), "vram_mb": vram})
        return best[1] if best else empty
    except Exception:
        return empty


def _probe_gpu_linux() -> dict:
    """Best-effort primary-GPU probe on Linux via DRM sysfs (vendor ids 0x1002/0x10de/0x8086)."""
    import glob
    empty = {"vendor": "", "name": "", "vram_mb": 0}
    try:
        best = None
        for device in sorted(glob.glob("/sys/class/drm/card*/device")):
            def _read(name):
                try:
                    with open(os.path.join(device, name), encoding="utf-8", errors="replace") as f:
                        return f.read().strip()
                except OSError:
                    return ""
            vendor = {"0x10de": "nvidia", "0x1002": "amd", "0x8086": "intel"}.get(_read("vendor").lower(), "")
            if not vendor:
                continue
            name = _read("label") or _read("product_name") or vendor
            try:
                vram = int(_read("mem_info_vram_total") or 0) // 1048576
            except ValueError:
                vram = 0
            score = (vram, 1 if vendor in ("nvidia", "amd") else 0)
            if best is None or score > best[0]:
                best = (score, {"vendor": vendor, "name": name, "vram_mb": vram})
        return best[1] if best else empty
    except Exception:
        return empty


def gpu_vendor() -> str:
    """The primary GPU vendor: "nvidia", "amd", "intel", or "" when unknown.

    CNF_GPU_VENDOR overrides (support/testing on a machine without the card).
    """
    override = os.environ.get("CNF_GPU_VENDOR", "").strip().lower()
    if override in ("nvidia", "amd", "intel"):
        return override
    probe = _probe_gpu_windows() if WINDOWS else _probe_gpu_linux()
    return probe["vendor"]


def gpu_info(larp_dir: str) -> dict:
    """The NVIDIA card (name, VRAM, driver), what its profile should be, and what it is now."""
    info = {"detected": False, "vendor": "", "name": "", "vram_mb": 0, "driver": "",
            "recommended_mb": 0, "profile_mb": None}
    # A missing larp_dir must not hide a present card: subprocess with a bad cwd fails before
    # nvidia-smi even runs. Fall back to "." (the fresh-install/GPU-card-on-a-new-Linux-box case).
    cwd = larp_dir if larp_dir and os.path.isdir(larp_dir) else "."
    out = _run_capture(["nvidia-smi", "--query-gpu=name,memory.total,driver_version",
                        "--format=csv,noheader,nounits"], cwd=cwd, timeout=10)
    first = out.strip().splitlines()[0] if out.strip() else ""
    parts = [part.strip() for part in first.split(",")]
    if len(parts) >= 3 and parts[0]:
        try:
            vram = int(float(parts[1]))
        except ValueError:
            vram = 0
        if vram > 0:
            # On Linux bin/larp.exe is a Windows binary for Proton, not something to exec directly
            # just to ask its profile; the heap question is Windows/NVIDIA-driver business anyway.
            profile = profile_mb_now(larp_dir) if WINDOWS else None
            info.update({"detected": True, "vendor": "nvidia", "name": parts[0], "vram_mb": vram, "driver": parts[2],
                         "recommended_mb": recommended_profile_mb(vram),
                         "profile_mb": profile})
    if not info["detected"]:
        # AMD/Intel (or an NVIDIA card nvidia-smi missed): name/VRAM from the OS probe.
        # recommended/profile stay 0/None — the heap profile setting is NVIDIA-only.
        probe = _probe_gpu_windows() if WINDOWS else _probe_gpu_linux()
        if probe["name"]:
            info.update({"detected": True, "vendor": probe["vendor"], "name": probe["name"],
                         "vram_mb": probe["vram_mb"]})
    return info


def nv_profile_elevated_argv(larp_dir: str, mb: int) -> list[str]:
    """PowerShell argv that runs the profile command through UAC (Start-Process -Verb RunAs -Wait)."""
    def q(text: str) -> str:
        return "'" + text.replace("'", "''") + "'"
    script = (f"Start-Process -FilePath {q(larp_exe(larp_dir))} "
              f"-ArgumentList 'nv-profile','--mb','{int(mb)}' "
              f"-WorkingDirectory {q(larp_dir)} -Verb RunAs -Wait")
    return ["powershell.exe", "-NoProfile", "-Command", script]


def checks(settings: dict) -> list[dict]:
    es = settings.get("language") == "es"

    def t(en: str, es_text: str) -> str:
        return es_text if es else en

    rows = []
    game = settings["game_dir"].strip()
    if game_exe_present(game):
        rows.append({"id": "game", "state": "ok", "title": t("Game folder", "Carpeta del juego"),
                     "detail": EXPECTED_EXE + t(" found", " encontrado")})
    else:
        rows.append({"id": "game", "state": "todo", "title": t("Game folder", "Carpeta del juego"),
                     "go": "#settings", "action": "Choose",
                     "detail": (f"No {EXPECTED_EXE} en esta carpeta" if es else f"No {EXPECTED_EXE} in this folder")
                             if game else t("Not chosen yet", "Aún sin elegir")})
    exe = larp_exe(settings["larp_dir"])
    if os.path.isfile(exe):
        version = larp_version(settings["larp_dir"])
        rows.append({"id": "larp", "state": "ok", "title": "CNF (larp)",
                     "detail": "bin\\larp.exe " + t("found", "encontrado") + (f" · larp {version}" if version else "")})
    else:
        if WINDOWS:
            detail = t("No bin\\larp.exe here: choose the folder with series-s.cmd in it",
                       "No hay bin\\larp.exe aquí: elige la carpeta con series-s.cmd")
        else:
            detail = t("No bin/larp.exe here: choose the folder with linux/run.sh in it",
                       "No hay bin/larp.exe aquí: elige la carpeta con linux/run.sh")
        rows.append({"id": "larp", "state": "todo", "title": "CNF (larp)", "go": "#settings", "action": "Choose",
                     "detail": detail})
    data = data_dir(settings)
    rows.append({"id": "data", "state": "ok", "title": t("Saves and cache", "Partidas guardadas y caché"),
                 "detail": data if os.path.isdir(data) else data + t(" (made at the first start)",
                                                                      " (se crea en el primer inicio)")})
    return rows


# ---------------------------------------------------------------- Linux runtime detection

STEAM_ROOTS = (".local/share/Steam", ".steam/root", ".steam/steam",
               ".var/app/com.valvesoftware.Steam/.local/share/Steam")
SYSTEM_COMPAT_TOOLS = "/usr/share/steam/compatibilitytools.d"


def _steam_roots() -> list[str]:
    """Steam library roots, including secondary libraries from libraryfolders.vdf (as upstream)."""
    home = os.path.expanduser("~")
    roots = [os.path.join(home, rel) for rel in STEAM_ROOTS]
    for root in list(roots):
        vdf = os.path.join(root, "steamapps", "libraryfolders.vdf")
        try:
            with open(vdf, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        for path in re.findall(r'"path"\s+"([^"]+)"', text):
            candidate = path.replace("\\\\", "/")
            if candidate not in roots:
                roots.append(candidate)
    return roots


def _proton_in(folder: str) -> bool:
    return bool(folder) and os.path.isfile(os.path.join(folder, "proton"))


def find_proton(settings: dict | None = None) -> str:
    """The Proton folder upstream's run.sh would use, or "" when there is none.

    Precedence mirrors upstream larp_find_proton: $PROTONPATH, then this launcher's Proton
    folder setting, then compatibilitytools.d under every Steam root (newest name first),
    Steam's built-in Proton - Experimental, then the system-wide tools directory.
    """
    env_proton = os.environ.get("PROTONPATH", "").strip()
    if env_proton:
        return env_proton if _proton_in(env_proton) else ""
    chosen = str((settings or {}).get("proton_dir", "")).strip()
    if chosen and _proton_in(chosen):
        return chosen
    candidates: list[str] = []
    experimental: list[str] = []
    for root in _steam_roots():
        tools = os.path.join(root, "compatibilitytools.d")
        if os.path.isdir(tools):
            candidates.extend(os.path.join(tools, name) for name in sorted(os.listdir(tools), reverse=True))
        experimental.append(os.path.join(root, "steamapps", "common", "Proton - Experimental"))
    if os.path.isdir(SYSTEM_COMPAT_TOOLS):
        candidates.extend(os.path.join(SYSTEM_COMPAT_TOOLS, name)
                          for name in sorted(os.listdir(SYSTEM_COMPAT_TOOLS), reverse=True))
    for candidate in candidates + experimental:
        if _proton_in(candidate):
            return candidate
    return ""


def vulkan_vendors() -> list[str]:
    """GPU vendors with a Vulkan ICD registered in the standard loader directories."""
    dirs = ["/etc/vulkan/icd.d", "/usr/local/share/vulkan/icd.d", "/usr/share/vulkan/icd.d",
            os.path.join(os.environ.get("XDG_DATA_HOME", "").strip() or os.path.join(os.path.expanduser("~"), ".local", "share"),
                         "vulkan", "icd.d")]
    flag = os.environ.get("VK_ICD_FILENAMES", "")
    files: list[str] = []
    for folder in dirs:
        if os.path.isdir(folder):
            files.extend(os.path.join(folder, name) for name in sorted(os.listdir(folder))
                         if name.endswith(".json"))
    files.extend(p for p in flag.split(":") if p.endswith(".json"))
    vendors: set[str] = set()
    for path in files:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                lib = json.load(f).get("ICD", {}).get("library_path", "")
        except Exception:
            lib = path
        low = (lib + " " + path).lower()
        if "nvidia" in low or "nvk" in low or "/libnvidia" in low:
            vendors.add("NVIDIA")
        elif "radeon" in low or "amd" in low:
            vendors.add("AMD")
        elif "intel" in low:
            vendors.add("Intel")
        elif "lvp" in low or "lavapipe" in low or "gfxstream" in low or "virtio" in low:
            pass  # software/emulated ICDs: a manifest says nothing about a real GPU driver
        elif "nouveau" in low:
            vendors.add("Nouveau")
        elif "asahi" in low:
            vendors.add("Asahi")
        else:
            vendors.add(os.path.basename(lib) or "unknown")
    return sorted(vendors)


def distro_family() -> str:
    """The package-manager family for the install commands: arch, debian, fedora, or ""."""
    if WINDOWS:
        return ""
    try:
        with open("/etc/os-release", encoding="utf-8", errors="replace") as f:
            fields = {}
            for line in f:
                if "=" in line:
                    key, value = line.split("=", 1)
                    fields[key.strip()] = value.strip().strip('"')
    except OSError:
        return ""
    ids = set((fields.get("ID", "") + " " + fields.get("ID_LIKE", "")).lower().split())
    if ids & {"arch", "archlinux", "manjaro", "endeavouros", "garuda", "cachyos"}:
        return "arch"
    if ids & {"debian", "ubuntu", "linuxmint", "pop", "elementary", "raspbian"}:
        return "debian"
    if ids & {"fedora", "rhel", "centos", "rocky", "alma"}:
        return "fedora"
    return ""


def linux_run_script(larp_dir: str) -> str:
    """The upstream Linux launcher inside the install folder, or "" when this is not a Linux build."""
    script = os.path.join(larp_dir, "linux", "run.sh") if larp_dir else ""
    return script if os.path.isfile(script) else ""


def linux_prefix_ready(settings: dict) -> bool:
    """Whether upstream setup.sh has already initialized this profile's Proton prefix."""
    base = os.path.join(linux_profile_base(settings), "pfx")
    return (os.path.isfile(os.path.join(base, "pfx", "system.reg"))
            or os.path.isfile(os.path.join(base, "system.reg")))


def linux_setup_info(settings: dict) -> dict:
    """What the Linux setup card needs: install present, Proton/tools found, prefix state.

    Cheap directory/PATH probes only (the page caches this for a minute); upstream's own
    `setup.sh --check` remains the deep check and runs when the user clicks Run setup.
    """
    info = {"install": False, "proton": "", "umu_run": False, "winetricks": False,
            "cabextract": False, "vulkan": [], "distro": "", "prefix_ready": False,
            "ready": False, "setup_needed": False}
    if WINDOWS:
        return info
    info["distro"] = distro_family()
    run_script = linux_run_script(settings.get("larp_dir", ""))
    if not run_script:
        return info
    info["install"] = True
    info["proton"] = find_proton(settings)
    for key, tool in (("umu_run", "umu-run"), ("winetricks", "winetricks"), ("cabextract", "cabextract")):
        info[key] = shutil.which(tool) is not None
    info["vulkan"] = vulkan_vendors()
    info["prefix_ready"] = linux_prefix_ready(settings)
    info["ready"] = bool(info["proton"] and info["umu_run"])
    info["setup_needed"] = not info["prefix_ready"]
    return info


# ---------------------------------------------------------------- starting the game

def _play_command_linux(settings: dict, larp_dir: str, game_dir: str) -> tuple[list[str], dict, str]:
    """(argv, env, cwd) for the Linux build: upstream's linux/run.sh under Proton.

    run.sh owns the Proton prefix, wine-path conversion and play.log; this launcher only
    translates its own settings into run.sh's pass-through larp args and LARP_* env.
    Raises ValueError with a plain sentence when something needed is missing.
    """
    run_script = linux_run_script(larp_dir)
    if not run_script:
        raise ValueError("The CNF folder does not hold linux/run.sh. In Settings, choose the folder "
                         "with the Linux build in it (the one with linux/run.sh).")
    if not game_exe_present(game_dir):
        raise ValueError(f"Choose the game folder in Settings first: the folder with {EXPECTED_EXE} in it.")
    info = linux_setup_info(settings)
    if not info["proton"]:
        raise ValueError("No Proton found. In the Linux setup card on the Play page: install Proton "
                         "Experimental via Steam, or unpack GE-Proton and set its folder here in "
                         "Settings (Proton folder).")
    if not info["umu_run"]:
        raise ValueError("umu-run is missing, so the game cannot start under Proton. Install it "
                         "(see the Linux setup card on the Play page), then try again.")
    argv = ["bash", run_script]
    # First launch (per profile) needs upstream's one-time prefix/DLL setup. run.sh's --setup
    # runs setup.sh, which is idempotent, but only ask for it while the prefix is uninitialized
    # so later launches don't depend on winetricks still being installed.
    if info["setup_needed"] and info["winetricks"]:
        argv.append("--setup")
    argv.append(os.path.join(game_dir, EXPECTED_EXE))
    pass_args: list[str] = []
    if settings["profile"] == "s":
        pass_args += ["--console", "series-s"]
    if settings["stream_budget"] != "default":
        pass_args += ["--stream-budget", settings["stream_budget"]]
    if settings["skip_intro"]:
        pass_args += ["-skipToIIS"]
    if pass_args:
        argv += ["--"] + pass_args
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("LARP_")}
    env.update({
        "LARP_FRAME_RATE": settings["frame_rate"],
        "LARP_DS_TRIGGERS": "1",
        "LARP_TRAINER": "1",
    })
    # No LARP_DATA_DIR/LARP_CACHE_DIR here: run.sh defaults them to its XDG dirs and converts
    # to wine paths itself. A raw Linux path in those vars would reach larp.exe unconverted.
    # Non-default profiles instead get their own LARP_LINUX_DATA base (own data + prefix),
    # which run.sh then derives data/cache/prefix from.
    if settings.get("active_profile", "default") != "default":
        env["LARP_LINUX_DATA"] = linux_profile_base(settings)
    chosen_proton = str(settings.get("proton_dir", "")).strip()
    if chosen_proton and _proton_in(chosen_proton) and "PROTONPATH" not in env:
        env["PROTONPATH"] = chosen_proton
    if settings["kb_enabled"]:
        env["LARP_MOUSE_CAMERA"] = settings["mouse_camera"]
        env["LARP_PROMPTS"] = "auto"
    else:
        # controller_connected() is XInput-only (Windows); on Linux larp's own auto applies.
        env["LARP_PROMPTS"] = "auto"
    os.makedirs(data_dir(settings), exist_ok=True)
    os.makedirs(logs_dir(settings), exist_ok=True)
    return argv, env, larp_dir


def play_command(settings: dict) -> tuple[list[str], dict, str]:
    """(argv, env, cwd) for starting the game, mirroring bin\\launch.ps1 (Windows)
    or upstream's linux/run.sh (Linux).

    Raises ValueError with a plain sentence when something needed is missing.
    """
    larp_dir = settings["larp_dir"].strip()
    game_dir = settings["game_dir"].strip()
    if not WINDOWS:
        return _play_command_linux(settings, larp_dir, game_dir)
    exe = larp_exe(larp_dir)
    if not os.path.isfile(exe):
        raise ValueError("The CNF folder does not hold bin\\larp.exe. In Settings, choose the folder with series-s.cmd in it.")
    if not game_exe_present(game_dir):
        raise ValueError(f"Choose the game folder in Settings first: the folder with {EXPECTED_EXE} in it.")
    argv = [exe, "run", os.path.join(game_dir, EXPECTED_EXE), "--execute"]
    if settings["profile"] == "s":
        argv += ["--console", "series-s"]
    if settings["stream_budget"] != "default":
        argv += ["--stream-budget", settings["stream_budget"]]
    argv += ["--"]
    if settings["skip_intro"]:
        argv += ["-skipToIIS"]
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("LARP_")}
    env.update({
        "LARP_CACHE_DIR": os.path.join(larp_dir, "cache"),
        "LARP_DATA_DIR": data_dir(settings),
        "LARP_FRAME_RATE": settings["frame_rate"],
        "LARP_DLSS_PATH": os.path.join(larp_dir, "bin", "dlss"),
        "LARP_FSR_PATH": os.path.join(larp_dir, "bin", "fsr"),
        "LARP_DS_TRIGGERS": "1",
        "LARP_TRAINER": "1",
    })
    if settings["kb_enabled"]:
        env["LARP_MOUSE_CAMERA"] = settings["mouse_camera"]
        env["LARP_PROMPTS"] = "auto"
    elif controller_connected():
        # Pad present, KB off: force Xbox glyphs rather than auto's start-of-day guess (which picks key
        # caps when the pad has not finished waking by the time larp checks).
        env["LARP_PROMPTS"] = "xbox"
    else:
        env["LARP_PROMPTS"] = "auto"
    for folder in (env["LARP_CACHE_DIR"], env["LARP_DATA_DIR"], os.path.join(larp_dir, "logs")):
        os.makedirs(folder, exist_ok=True)
    return argv, env, larp_dir


def command_display(settings: dict) -> list[str] | None:
    try:
        return play_command(settings)[0]
    except ValueError:
        return None


def state_for_line(state: str, line: str) -> str:
    return "Running" if state == "Starting" and line.strip() else state


def exit_code_note(code: int) -> str:
    """A plain-English gloss for the exit codes this stack actually dies with.

    Windows hands back the raw exception code; the log line would otherwise
    just be a huge number nobody can act on.
    """
    u = code & 0xFFFFFFFF
    known = {
        0xE06D7363: "unhandled C++ exception — a native DLL (often DLSS/FSR/driver) crashed on startup",
        0x887A0005: "DXGI_ERROR_DEVICE_REMOVED — GPU driver reset or out of VRAM; try the Series S profile and a texture cap, and update the GPU driver",
        0xC0000005: "access violation — native code crashed",
        0xC0000409: "fail-fast abort (stack buffer overrun check)",
    }
    note = known.get(u)
    return f"0x{u:08X}" + (f" — {note}" if note else "")


def diagnose_exit(code: int) -> dict | None:
    """Plain-English diagnosis + next steps for a nonzero game exit, or None for a clean exit.

    Actions are keys the page renders as buttons: "clear-cache" (server
    endpoint), "series-s" (client settings change), "driver" (driver
    download link, URL added by the server), "vc-redist" (VC++ runtime
    download link), "open-logs".
    """
    if not code:
        return None
    u = code & 0xFFFFFFFF
    hexcode = f"0x{u:08X}"
    known = {
        0xE06D7363: {
            "title": "The game crashed in native code (unhandled C++ exception)",
            "detail": "A native DLL — often DLSS/FSR or the GPU driver — threw during startup. The launcher and your saves are fine; this is the game process dying.",
            "steps": ["Delete the shader cache and launch again (it rebuilds; the first launch takes longer).",
                      "Update your GPU driver, then try again.",
                      "If it persists, copy the last lines of the log here — they show what it was loading when it died."],
            "actions": ["clear-cache", "driver", "open-logs"]},
        0x887A0005: {
            "title": "The GPU device was removed (driver reset or out of VRAM)",
            "detail": "Windows reset the graphics driver, usually because the card ran out of memory or the driver hung. Your saves are fine.",
            "steps": ["Switch to the Series S profile with a texture-memory cap and launch again.",
                      "Update your GPU driver.",
                      "Close other GPU-heavy apps (browsers, other games) before launching."],
            "actions": ["series-s", "driver", "open-logs"]},
        0xC0000135: {
            "title": "A required DLL was not found",
            "detail": "The game process could not load a system library it needs, most often the Microsoft VC++ runtime. Installing it usually fixes this outright.",
            "steps": ["Install the VC++ runtime from the link below (official Microsoft download), then launch again.",
                      "If it still fails, copy the last lines of the log here."],
            "actions": ["vc-redist", "open-logs"]},
        0xC0000005: {
            "title": "The game crashed (access violation)",
            "detail": "Native code read or wrote invalid memory. Often a stale shader cache or a driver bug.",
            "steps": ["Delete the shader cache and launch again (it rebuilds).",
                      "Update your GPU driver.",
                      "If it persists, copy the last lines of the log here."],
            "actions": ["clear-cache", "driver", "open-logs"]},
    }
    found = known.get(u)
    if found:
        return {"hex": hexcode, "code": code, "title": found["title"], "detail": found["detail"],
                "steps": found["steps"], "actions": found["actions"]}
    return {"hex": hexcode, "code": code,
            "title": f"The game exited with code {code} ({hexcode})",
            "detail": "The game process ended without a recognized error code. The last lines of the log usually show what it was doing.",
            "steps": ["Delete the shader cache and launch again (it rebuilds).",
                      "Copy the last lines of the log here for help."],
            "actions": ["clear-cache", "open-logs"]}


def controller_connected() -> bool:
    """Any Xbox-class controller visible to XInput right now (Windows). DualSense pads are HID, not XInput,
    so they read as absent here and larp's own auto detection still applies to them at launch."""
    if not WINDOWS:
        return False
    try:
        import ctypes
        dll = ctypes.WinDLL("xinput1_4")
        dll.XInputGetState.restype = ctypes.c_uint32
        buffer = ctypes.create_string_buffer(32)
        return any(dll.XInputGetState(idx, buffer) == 0 for idx in range(4))
    except Exception:
        return False


def optimize_plan(vram_mb: int) -> dict:
    """Launcher-owned knobs per VRAM tier (upstream's setup table, in spirit). Controls/folders untouched."""
    if vram_mb >= 16384:
        return {"profile": "x", "frame_rate": "60", "stream_auto": True, "stream_mb": 2500}
    if vram_mb >= 12000:
        return {"profile": "s", "frame_rate": "60", "stream_auto": False, "stream_mb": 3000}
    if vram_mb >= 8000:
        return {"profile": "s", "frame_rate": "60", "stream_auto": False, "stream_mb": 2500}
    if vram_mb >= 6000:
        return {"profile": "s", "frame_rate": "30", "stream_auto": False, "stream_mb": 1500}
    return {"profile": "s", "frame_rate": "30", "stream_auto": False, "stream_mb": 1024}


def default_settings(vram_mb: int) -> dict:
    """CNF defaults for this PC: Series X only on 16 GB+, 60 fps cap, game-decided textures, controller inputs."""
    return {"profile": "x" if vram_mb >= 16384 else "s", "frame_rate": "60",
            "stream_auto": True, "stream_mb": 2500, "kb_enabled": False,
            "mouse_camera": "direct", "skip_intro": True}


def snapshot_path() -> str:
    return os.path.join(config_dir(), "pre-optimize.json")


def save_snapshot(settings: dict) -> None:
    """Keeps the full settings as they were before an optimize, so Reset can bring them back."""
    path = snapshot_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(normalise(settings), f, indent=2, ensure_ascii=False)
        f.write("\n")


def load_snapshot() -> dict | None:
    try:
        with open(snapshot_path(), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return normalise(data) if isinstance(data, dict) else None


_SKIP_DIRS = {"appdata", "program files", "program files (x86)", "windows", "programdata",
              "node_modules", ".git", "$recycle.bin", "system volume information",
              ".cache", ".gradle", ".cargo", ".rustup", ".vscode", ".nuget", "packages",
              "__pycache__", ".venv", "venv"}


def _has_marker(folder: str, marker: str) -> bool:
    return os.path.isfile(os.path.join(folder, *marker.split("/")))


def find_folders_with(larp_dir: str, marker: str, max_depth: int = 3, max_dirs: int = 8000, limit: int = 8) -> list[str]:
    """Folders holding `marker` (a filename, or a slash path like bin/larp.exe), in the usual places.

    Bounded on purpose: depth-capped, junk directories pruned, a visited-dir budget. Local only, no network.
    The caller shows the candidates and the user picks — this never writes any config by itself.
    """
    home = os.path.expanduser("~")
    roots = [larp_dir, home, os.path.join(home, "Desktop"), os.path.join(home, "Downloads"),
             os.path.join(home, "Documents"),
             os.path.dirname(os.path.abspath(larp_dir)) if larp_dir else ""]
    for letter in "DEFGHIJKLMNOPQRSTUVWXYZ":
        games = f"{letter}:\\Games"
        if os.path.isdir(games):
            roots.append(games)
    found: list[str] = []
    seen_dirs: set[str] = set()
    seen_found: set[str] = set()
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        visited = 0
        for dirpath, dirs, files in os.walk(root):
            key = os.path.abspath(dirpath).lower()
            if key in seen_dirs:
                dirs[:] = []
                continue
            seen_dirs.add(key)
            visited += 1
            if visited > max_dirs:
                return found
            rel = os.path.relpath(dirpath, root)
            depth = 0 if rel == "." else rel.count(os.sep) + 1
            if depth > max_depth:
                dirs[:] = []
                continue
            dirs[:] = [d for d in dirs if d.lower() not in _SKIP_DIRS]
            if _has_marker(dirpath, marker):
                folder = os.path.abspath(dirpath)
                if folder.lower() not in seen_found:
                    seen_found.add(folder.lower())
                    found.append(folder)
                    if len(found) >= limit:
                        return found
            if depth >= max_depth:
                dirs[:] = []
    return found


def find_game_folders(larp_dir: str, **kwargs) -> list[str]:
    return find_folders_with(larp_dir, EXPECTED_EXE, **kwargs)


def find_larp_folders(larp_dir: str, **kwargs) -> list[str]:
    return find_folders_with(larp_dir, "bin/larp.exe", **kwargs)


# ---------------------------------------------------------------- upstream updates

LATEST_URL = "https://api.github.com/repos/larpcity/larp/releases/latest"


def _version_tuple(text: str) -> tuple[int, int, int] | None:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(part) for part in match.groups()) if match else None  # type: ignore[return-value]


def version_newer(new: str, installed: str) -> bool:
    new_t, old_t = _version_tuple(new), _version_tuple(installed)
    return new_t is not None and (old_t is None or new_t > old_t)


def updates_dir(larp_dir: str) -> str:
    """The sibling Larp-updates folder the zips are staged in (created on demand)."""
    return os.path.join(os.path.dirname(os.path.abspath(larp_dir)), "Larp-updates")


def _clean_md(text: str) -> str:
    """Markdown reduced to displayable plain text: links keep their text, emphasis/backticks go."""
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"^>\s*", "", text.strip())
    text = re.sub(r"^#+\s*", "", text)
    return text.replace("**", "").replace("`", "").strip()[:300]


def parse_notes(body: str) -> dict:
    """A release body reduced for the update modal: the cache-impact line plus headed bullet sections.

    Tables and prose are dropped on purpose — headings and bullets survive the trip to a plain-text list.
    """
    cache_impact = ""
    sections: list[dict] = []
    current: dict | None = None
    for raw in (body or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        low = line.lower()
        if not cache_impact and (("cache" in low and ("full" in low or "none" in low or "recompile" in low))
                                  or ("rebuild" in low and ("pipeline" in low or "shader" in low))):
            cache_impact = _clean_md(line)
        heading = re.match(r"#{2,4}\s+(.*)", line)
        if heading:
            current = {"title": _clean_md(heading.group(1)), "items": []}
            sections.append(current)
            continue
        if line.startswith(("- ", "* ")) or re.match(r"\d+\.\s", line):
            if current is None:
                current = {"title": "", "items": []}
                sections.append(current)
            item = _clean_md(re.sub(r"^(\d+\.\s+|[-*]\s+)", "", line))
            if item and len(current["items"]) < 8:
                current["items"].append(item[:240])
    sections = [s for s in sections if s["items"]][:6]
    upper = cache_impact.upper()
    if "FULL" in upper:
        level = 3
    elif "PARTIAL" in upper or "REBUILD" in upper:
        level = 2
    elif "NONE" in upper:
        level = 1
    else:
        level = 0
    return {"cache_impact": cache_impact, "impact_level": level, "sections": sections}


def _fetch_github(url: str):
    request = urllib.request.Request(url, headers={
        "User-Agent": "CNFLauncher", "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except Exception as err:  # network, HTTP, JSON: one plain sentence for the page either way
        raise ValueError(f"GitHub could not be reached ({err})") from err


def _latest_release_data() -> dict:
    return _fetch_github(LATEST_URL)


def _pick_platform_asset(release: dict, suffix: str, vendor: str | None = None) -> dict | None:
    """This platform's UPDATE/FULL asset in one release, or None.

    Windows: AMD systems get the windows-amd build, everyone else the generic
    (NVIDIA) build — never the other vendor's. Linux has a single build for
    all vendors (AMD FSR 4 capability comes from the Proton choice upstream),
    preferring the generic asset over an amd-specific one if both ever exist.
    """
    if vendor is None:
        vendor = gpu_vendor()
    token = "windows" if WINDOWS else "linux"

    def _ok(name: str) -> bool:
        low = name.lower()
        if not low.endswith(f"-{suffix}.zip") or token not in low:
            return False
        if WINDOWS:
            return ("amd" in low) if vendor == "amd" else ("amd" not in low)
        return "windows" not in low

    assets = [a for a in release.get("assets", []) if _ok(a.get("name", ""))]
    if WINDOWS:
        return assets[0] if assets else None
    assets.sort(key=lambda a: "amd" in a.get("name", "").lower())
    return assets[0] if assets else None


def _asset_sha256(asset: dict) -> str:
    """The asset's SHA-256 digest, or ValueError. Fail closed: an asset with
    no usable digest is never downloaded or installed unverified."""
    digest = asset.get("digest") or ""
    sha = digest.split(":", 1)[-1] if digest.startswith("sha256:") else ""
    if not re.fullmatch(r"[0-9a-fA-F]{64}", sha):
        raise ValueError("the release asset has no SHA-256 digest; refusing to use it unverified")
    return sha.lower()


def _release_version_key(release: dict) -> tuple:
    """Ordering key for choosing among same-channel releases: base version,
    then channel revision (amd.10 > amd.2; a plain stable tag is revision 0),
    then creation time. List order alone is not trusted — publish order and
    version order can disagree (a hotfix prerelease published later)."""
    tag = str(release.get("tag_name", "") or "").lower()
    match = re.match(r"v?(\d+(?:\.\d+){0,3})(?:-([a-z]+)\.?(\d*))?", tag)
    if not match:
        return ((0, 0, 0, 0), 0, str(release.get("created_at", "") or ""))
    base = tuple(int(part) for part in match.group(1).split("."))
    base = (base + (0, 0, 0, 0))[:4]
    revision = int(match.group(3)) if match.group(3) else 0
    return (base, revision, str(release.get("created_at", "") or ""))


def _platform_release(suffix: str) -> tuple[dict, dict]:
    """(release, asset) for this platform's `suffix` zip (\"update\" or \"full\").

    Generic Windows tracks releases/latest as before. Linux builds and the
    Windows AMD builds are prereleases, which that endpoint never returns,
    so for those scan the recent list for the first matching asset instead.
    """
    label = "Windows" if WINDOWS else "Linux"
    vendor = gpu_vendor()
    if WINDOWS and vendor != "amd":
        data = _latest_release_data()
        asset = _pick_platform_asset(data, suffix, vendor)
        if not asset:
            raise ValueError(f"the latest release has no {label} {suffix.upper()} zip")
        _asset_sha256(asset)  # fail closed before anything is downloaded
        return data, asset
    releases = _fetch_github(LATEST_URL.replace("/releases/latest", "/releases?per_page=20"))
    if isinstance(releases, list):
        candidates = []
        for release in releases:
            asset = _pick_platform_asset(release, suffix, vendor)
            if asset:
                candidates.append((_release_version_key(release), release, asset))
        if candidates:
            # Highest version wins, not whichever the list happens to put first.
            candidates.sort(key=lambda c: c[0], reverse=True)
            _key, release, asset = candidates[0]
            _asset_sha256(asset)  # fail closed before anything is downloaded
            return release, asset
    raise ValueError(f"no recent release has a {label} {suffix.upper()} zip")


def check_latest() -> dict:
    """The newest upstream release for this platform and its UPDATE zip.

    Returns {"tag", "asset_name", "url", "size", "sha256", "body"}; raises ValueError with a plain sentence.
    """
    data, asset = _platform_release("update")
    return {"tag": data.get("tag_name", ""), "asset_name": asset["name"],
            "url": asset["browser_download_url"], "size": asset.get("size", 0),
            "sha256": _asset_sha256(asset),
            "body": data.get("body") or ""}


def check_latest_full() -> dict:
    """Like check_latest but the FULL zip (a first install: the whole Larp folder, nothing to build)."""
    data, asset = _platform_release("full")
    return {"tag": data.get("tag_name", ""), "asset_name": asset["name"],
            "url": asset["browser_download_url"], "size": asset.get("size", 0),
            "sha256": _asset_sha256(asset),
            "body": data.get("body") or ""}


def sha256_of(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_update(asset: dict, dest_dir: str, say) -> str:
    """Downloads the UPDATE zip into dest_dir, verifying size and SHA-256. Returns its path.

    Fail closed: without a well-formed SHA-256 in the asset, nothing is downloaded.
    """
    os.makedirs(dest_dir, exist_ok=True)
    path = os.path.join(dest_dir, asset["asset_name"])
    expected = str(asset.get("sha256", "") or "").lower()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", expected):
        raise ValueError("refusing to download without a SHA-256 checksum; nothing was downloaded")
    if os.path.isfile(path) and sha256_of(path) == expected:
        say(f"Already downloaded and verified: {path}")
        return path
    say("Downloading the update...")
    request = urllib.request.Request(asset["url"], headers={"User-Agent": "CNFLauncher"})
    total = asset.get("size", 0)
    got = 0
    shown = -1
    with urllib.request.urlopen(request, timeout=120) as response, open(path, "wb") as out:
        while True:
            chunk = response.read(256 * 1024)
            if not chunk:
                break
            out.write(chunk)
            got += len(chunk)
            if total:
                pct = got * 100 // total
                if pct >= shown + 10:
                    shown = pct
                    say(f"Downloading... {pct}%")
    if total and got != total:
        os.remove(path)
        raise ValueError("the download ended early; the partial file was deleted")
    say("Downloaded. Checking the file...")
    if sha256_of(path) != expected:
        os.remove(path)
        raise ValueError("checksum mismatch; the file was deleted, nothing was installed")
    say(f"Verified: {path}")
    return path


def install_update(zip_path: str, larp_dir: str, say) -> None:
    """Backs up the Larp folder's own files, then extracts the UPDATE zip over it.

    The zip's entries live under a top-level Larp/ folder; that prefix is stripped so the files land in
    larp_dir itself, whatever the folder is named.
    """
    import shutil
    root = os.path.abspath(larp_dir)
    match = re.search(r"v\d+\.\d+\.\d+", os.path.basename(zip_path))
    tag = match.group(0) if match else "update"
    backup_dir = os.path.join(updates_dir(larp_dir), f"pre-{tag}-backup")
    os.makedirs(backup_dir, exist_ok=True)
    for name in ("options.ini", "controls.ini", "game-dir.txt", "BUILD.txt"):
        source = os.path.join(larp_dir, name)
        if os.path.isfile(source):
            shutil.copy2(source, os.path.join(backup_dir, name))
    say(f"Backed up your settings to {backup_dir}. Installing...")
    with zipfile.ZipFile(zip_path) as zf:
        members = []
        for name in zf.namelist():
            rel = name[len("Larp/"):] if name.startswith("Larp/") else name
            if not rel.strip("/"):
                continue
            target = os.path.abspath(os.path.join(root, rel))
            if os.path.commonpath([root, target]) != root:
                raise ValueError(f"the zip tries to write outside the Larp folder ({name}); nothing was installed")
            members.append((name, target))
        for name, target in members:
            if name.endswith("/"):
                os.makedirs(target, exist_ok=True)
            else:
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with zf.open(name) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
                # zipfile drops permissions on write; restore them so linux/*.sh stay executable.
                if not WINDOWS:
                    mode = (zf.getinfo(name).external_attr >> 16) & 0o777
                    if mode:
                        os.chmod(target, mode)
    note = os.path.join(larp_dir, "INSTALL-UPDATE.txt")
    if os.path.isfile(note):
        os.remove(note)
    first = ""
    try:
        with open(os.path.join(larp_dir, "BUILD.txt"), encoding="utf-8-sig", errors="replace") as f:
            first = f.readline().strip()
    except OSError:
        pass
    say(f"Installed. {first}" if first else "Installed.")


# ---------------------------------------------------------------- Discord Rich Presence
#
# Discord's local IPC protocol (named pipe on Windows, Unix socket elsewhere):
# frames are <opcode u32 LE, length u32 LE, JSON payload>. The client handshakes
# with its developer-app client_id (opcode 0), then sends SET_ACTIVITY commands
# (opcode 1) and answers the server's PINGs (opcode 3) with PONGs (opcode 4).
# No SDK, no network: everything stays on this machine and Discord shows it
# only while the desktop client runs. Text-only presence on purpose — asset
# keys must exist in the developer app, and an unknown key buys nothing.

def _rpc_text(text: str, limit: int = 128) -> str:
    """One presence string, cut to Discord's 128-byte limit on a character boundary."""
    return (text or "").encode("utf-8", "ignore")[:limit].decode("utf-8", "ignore").strip()


def discord_activity(settings: dict, playing: bool = False, started_at: float | None = None) -> dict:
    """The presence payload for the current launcher state (text only, no asset keys)."""
    es = settings.get("language") == "es"
    profiles = settings.get("profiles") or []
    active = next((p for p in profiles if p.get("id") == settings.get("active_profile", "default")),
                  profiles[0] if profiles else {})
    name = str(active.get("name", "")).strip()
    console = "Series X" if settings.get("profile") == "x" else "Series S"
    if playing:
        parts = [console, f"{settings.get('frame_rate', '60')} fps", name]
        activity = {"details": _rpc_text("Jugando GTA VI" if es else "Playing GTA VI"),
                    "state": _rpc_text(" · ".join(p for p in parts if p))}
        if started_at:
            activity["timestamps"] = {"start": int(started_at)}
        return activity
    parts = [name, console]
    return {"details": _rpc_text("En CNF Launcher" if es else "In CNF Launcher"),
            "state": _rpc_text(" · ".join(p for p in parts if p))}


class _IpcReader:
    """Buffered frame reader over a transport (socket or named pipe).

    poll_recv() returning None means "nothing yet" and raises socket.timeout
    here; the buffer keeps any partial frame, so a timeout never loses bytes.
    """

    def __init__(self, transport):
        self.transport = transport
        self.buffer = bytearray()

    def _fill(self, need: int) -> None:
        while len(self.buffer) < need:
            chunk = self.transport.poll_recv(65536)
            if chunk is None:
                raise socket.timeout("Discord IPC: no data yet")
            self.buffer.extend(chunk)

    def read_frame(self) -> tuple[int, dict]:
        self._fill(8)
        opcode, length = struct.unpack_from("<II", self.buffer, 0)
        if length > 1_000_000:
            raise ConnectionError("Discord IPC frame too large")
        self._fill(8 + length)
        payload = bytes(self.buffer[8:8 + length])
        del self.buffer[:8 + length]
        return opcode, (json.loads(payload.decode("utf-8")) if payload else {})


class _SocketTransport:
    """A Unix-socket transport (the POSIX Discord IPC endpoint)."""

    def __init__(self, sock: socket.socket):
        self.sock = sock

    def sendall(self, data: bytes) -> None:
        self.sock.sendall(data)

    def poll_recv(self, limit: int) -> bytes | None:
        try:
            chunk = self.sock.recv(limit)
        except (socket.timeout, BlockingIOError):
            return None
        if not chunk:
            raise ConnectionError("Discord IPC closed")
        return chunk

    def close(self) -> None:
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def _kernel32():
    # use_errno=True so ctypes.get_last_error() reports the Win32 failure after a call
    k32 = ctypes.WinDLL("kernel32", use_errno=True)
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    k32.WriteFile.restype = ctypes.c_int
    k32.WriteFile.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32,
                              ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
    k32.ReadFile.restype = ctypes.c_int
    k32.ReadFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                             ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
    k32.PeekNamedPipe.restype = ctypes.c_int
    k32.PeekNamedPipe.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                                  ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint32),
                                  ctypes.POINTER(ctypes.c_uint32)]
    k32.CloseHandle.restype = ctypes.c_int
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    return k32


class _PipeTransport:
    """A Windows named-pipe transport (Discord IPC is a pipe, not a Winsock socket,
    so this goes through kernel32 file I/O with PeekNamedPipe polling)."""

    _INVALID = ctypes.c_void_p(-1).value
    _BROKEN_PIPE = 109

    def __init__(self, handle: int):
        self.handle = handle
        self.k32 = _kernel32()

    def sendall(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            chunk = bytes(view)
            written = ctypes.c_uint32(0)
            if not self.k32.WriteFile(self.handle, chunk, len(chunk), ctypes.byref(written), None):
                raise OSError(ctypes.get_last_error(), "Discord IPC WriteFile failed")
            view = view[written.value:]

    def poll_recv(self, limit: int) -> bytes | None:
        available = ctypes.c_uint32(0)
        if not self.k32.PeekNamedPipe(self.handle, None, 0, None, ctypes.byref(available), None):
            raise ConnectionError("Discord IPC pipe closed")
        if not available.value:
            time.sleep(0.05)
            return None
        want = min(limit, available.value)
        buffer = ctypes.create_string_buffer(want)
        read = ctypes.c_uint32(0)
        if not self.k32.ReadFile(self.handle, buffer, want, ctypes.byref(read), None):
            raise ConnectionError("Discord IPC pipe closed")
        if not read.value:
            time.sleep(0.05)
            return None
        return buffer.raw[:read.value]

    def close(self) -> None:
        try:
            self.k32.CloseHandle(self.handle)
        except Exception:
            pass


def _open_pipe(path: str) -> _PipeTransport:
    k32 = _kernel32()
    handle = k32.CreateFileW(path, 0x80000000 | 0x40000000, 0, None, 3, 0, None)
    if not handle or handle == _PipeTransport._INVALID:
        raise OSError(ctypes.get_last_error(), f"cannot open Discord IPC pipe {path}")
    return _PipeTransport(handle)


class DiscordPresence:
    """One reconnecting IPC connection to the desktop Discord client.

    Configure with the app's client_id + enabled flag, push the desired
    activity with update(); the worker thread connects, handshakes, sends
    changes only, answers pings, and retries quietly while Discord is
    closed. An empty/invalid client_id or disabled means: no socket at all.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._client_id = ""
        self._enabled = False
        self._desired: dict | None = None
        self._desired_sig: str | None = None
        self._nonce = 0
        self._thread: threading.Thread | None = None
        self._sock: socket.socket | None = None

    # -- configuration from the launcher
    def configure(self, client_id: str, enabled: bool) -> None:
        cid = str(client_id or "").strip()
        if not re.fullmatch(r"\d{5,24}", cid):
            cid = ""
        with self._lock:
            changed = (cid, bool(enabled)) != (self._client_id, self._enabled)
            self._client_id = cid
            self._enabled = bool(enabled) and bool(cid)
            sock = self._sock if changed else None
        if sock is not None:
            self._close_sock(sock)  # worker notices and re-reads the configuration

    def update(self, activity: dict | None) -> None:
        sig = json.dumps(activity, sort_keys=True) if activity else None
        with self._lock:
            self._desired = json.loads(sig) if sig else None
            self._desired_sig = sig

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="discord-presence", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        with self._lock:
            sock = self._sock
        if sock is not None:
            self._close_sock(sock)

    # -- transport
    @staticmethod
    def _close_sock(transport) -> None:
        try:
            transport.close()
        except Exception:
            pass

    @staticmethod
    def _send_frame(sock: socket.socket, opcode: int, payload: dict) -> None:
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        sock.sendall(struct.pack("<II", opcode, len(data)) + data)

    @staticmethod
    def _candidates() -> list[tuple[str, str]]:
        """(kind, address) IPC endpoints in try order.

        CNF_DISCORD_IPC overrides with one explicit endpoint (an alternate
        Discord client's pipe/socket, or a test server); otherwise the
        standard ipc-0..9 scan.
        """
        override = os.environ.get("CNF_DISCORD_IPC", "").strip()
        if WINDOWS:
            if override:
                return [("pipe", override)]
            return [("pipe", rf"\\.\pipe\discord-ipc-{i}") for i in range(10)]
        if override:
            return [("unix", override)]
        base = os.environ.get("XDG_RUNTIME_DIR", "").strip() or "/tmp"
        return [("unix", os.path.join(base, f"discord-ipc-{i}")) for i in range(10)]

    @staticmethod
    def _open(kind: str, address: str):
        if kind == "pipe":
            return _open_pipe(address)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(2)
        try:
            sock.connect(address)
        except OSError:
            sock.close()
            raise
        sock.settimeout(0.5)
        return _SocketTransport(sock)

    def _handshake(self, transport, client_id: str) -> _IpcReader:
        self._send_frame(transport, 0, {"v": 1, "client_id": client_id})
        reader = _IpcReader(transport)
        # Real Discord answers slowly (seconds, not ms) and sends READY as an
        # opcode-1 DISPATCH frame ({cmd: DISPATCH, evt: READY, data: {...}}),
        # not opcode 0 — accept the READY event on either opcode.
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                opcode, payload = reader.read_frame()
            except socket.timeout:
                continue
            if opcode == 3:  # PING before READY: still answer it
                self._send_frame(transport, 4, payload)
                continue
            if opcode == 2:
                raise ConnectionError("Discord closed during handshake")
            if opcode == 0 or (isinstance(payload, dict) and payload.get("evt") == "READY"):
                return reader
        raise TimeoutError("Discord did not answer the handshake")

    def _connect(self, client_id: str):
        last_err: OSError | None = None
        for kind, address in self._candidates():
            if self._stop.is_set():
                break
            transport = None
            try:
                transport = self._open(kind, address)
                reader = self._handshake(transport, client_id)
                return transport, reader
            except OSError as err:
                last_err = err
                if transport is not None:
                    self._close_sock(transport)
        raise last_err or OSError("no Discord IPC endpoint")

    def _run(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                client_id, enabled = self._client_id, self._enabled
            if not enabled or not client_id:
                self._stop.wait(0.5)
                continue
            sock: socket.socket | None = None
            try:
                sock, reader = self._connect(client_id)
                with self._lock:
                    self._sock = sock
                sent_sig: str | None = None
                first_send = True
                while not self._stop.is_set():
                    with self._lock:
                        if not self._enabled or self._client_id != client_id:
                            break  # reconfigured underneath us: drop and reconnect fresh
                        desired, desired_sig = self._desired, self._desired_sig
                    if first_send or desired_sig != sent_sig:
                        self._nonce += 1
                        self._send_frame(sock, 1, {
                            "cmd": "SET_ACTIVITY",
                            "args": {"pid": os.getpid(), "activity": desired},
                            "nonce": str(self._nonce)})
                        sent_sig = desired_sig
                        first_send = False
                    try:
                        opcode, payload = reader.read_frame()
                    except socket.timeout:
                        continue
                    if opcode == 3:  # PING -> PONG with the same payload
                        self._send_frame(sock, 4, payload)
                    elif opcode == 2:  # server CLOSE
                        break
            except (OSError, ValueError):
                pass  # Discord closed/restarting: back off below and retry quietly
            finally:
                with self._lock:
                    if self._sock is sock:
                        self._sock = None
                if sock is not None:
                    self._close_sock(sock)
            self._stop.wait(2)


# ---------------------------------------------------------------- processes

def spawn(command: list[str], cwd: str, env: dict) -> subprocess.Popen:
    kwargs: dict = {}
    if WINDOWS:
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, **kwargs)


def stop_tree(process: subprocess.Popen) -> None:
    """Ends the process and everything it started."""
    if process.poll() is not None:
        return
    if WINDOWS:
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True, check=False)
    else:
        # SIGTERM the whole session first (run.sh, umu-run, Proton/wine children share it);
        # escalate to SIGKILL for anything still alive after a grace period.
        try:
            pgid = os.getpgid(process.pid)
        except OSError:
            process.terminate()
            return
        try:
            os.killpg(pgid, signal.SIGTERM)
        except OSError:
            pass
        deadline = time.monotonic() + 5
        while process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.2)
        if process.poll() is None:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass


def open_folder(path: str) -> None:
    os.makedirs(path, exist_ok=True)
    if WINDOWS:
        os.startfile(path)  # noqa: S606 (a folder the user asked to see)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])
