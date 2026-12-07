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

import hashlib
import json
import os
import re
import signal
import subprocess
import sys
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
    "background": "",
    "active_profile": "default",
    "avatar": "",              # mirror of the active profile's picture choice (Settings field)
}
CHOICES = {
    "profile": ("s", "x"),
    "mouse_camera": ("direct", "stick"),
}
# Only these keys are the launcher's own; the rest live in the Larp folder's files.
OWN_KEYS = ("larp_dir", "game_dir", "profile", "mouse_camera", "skip_intro", "background", "auto_backup")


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
    for key in ("larp_dir", "game_dir", "background"):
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
    for key in ("kb_enabled", "skip_intro", "auto_backup"):
        if isinstance(data.get(key), bool):
            settings[key] = data[key]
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


def logs_dir(settings: dict) -> str:
    return os.path.join(settings["larp_dir"], "logs")


def data_dir(settings: dict) -> str:
    """Where this profile's saves and game settings live (the game's LARP_DATA_DIR)."""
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
            kind = next((k for k in ("pre-restore", "auto", "manual") if name.startswith(k + "-")), "saved")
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
            out.append({"id": name, "kind": kind if kind in ("auto", "manual", "pre-restore") else "saved",
                        "time": when, "size": size,
                        "archived": os.path.isfile(os.path.join(path, "ARCHIVED"))})
    out.sort(key=lambda s: (not s["archived"], -s["time"]))
    return out


def restore_snapshot(settings: dict, snap_id: str) -> str:
    """Restores a snapshot's saves+storage over the live ones; the current state is snapshotted first."""
    import shutil
    if not re.fullmatch(r"(auto|manual|pre-restore)-\d{8}-\d{6}", snap_id or ""):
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
    if not re.fullmatch(r"(auto|manual|pre-restore)-\d{8}-\d{6}", snap_id or ""):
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


def gpu_info(larp_dir: str) -> dict:
    """The NVIDIA card (name, VRAM, driver), what its profile should be, and what it is now."""
    info = {"detected": False, "name": "", "vram_mb": 0, "driver": "",
            "recommended_mb": 0, "profile_mb": None}
    out = _run_capture(["nvidia-smi", "--query-gpu=name,memory.total,driver_version",
                        "--format=csv,noheader,nounits"], cwd=larp_dir or ".", timeout=10)
    first = out.strip().splitlines()[0] if out.strip() else ""
    parts = [part.strip() for part in first.split(",")]
    if len(parts) >= 3 and parts[0]:
        try:
            vram = int(float(parts[1]))
        except ValueError:
            vram = 0
        if vram > 0:
            info.update({"detected": True, "name": parts[0], "vram_mb": vram, "driver": parts[2],
                         "recommended_mb": recommended_profile_mb(vram),
                         "profile_mb": profile_mb_now(larp_dir)})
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
    rows = []
    game = settings["game_dir"].strip()
    if game_exe_present(game):
        rows.append({"id": "game", "state": "ok", "title": "Game folder", "detail": EXPECTED_EXE + " found"})
    else:
        rows.append({"id": "game", "state": "todo", "title": "Game folder", "go": "#settings", "action": "Choose",
                     "detail": f"No {EXPECTED_EXE} in this folder" if game else "Not chosen yet"})
    exe = larp_exe(settings["larp_dir"])
    if os.path.isfile(exe):
        version = larp_version(settings["larp_dir"])
        rows.append({"id": "larp", "state": "ok", "title": "CNF (larp)",
                     "detail": "bin\\larp.exe found" + (f" · larp {version}" if version else "")})
    else:
        rows.append({"id": "larp", "state": "todo", "title": "CNF (larp)", "go": "#settings", "action": "Choose",
                     "detail": "No bin\\larp.exe here: choose the folder with series-s.cmd in it"})
    data = data_dir(settings)
    rows.append({"id": "data", "state": "ok", "title": "Saves and cache",
                 "detail": data if os.path.isdir(data) else data + " (made at the first start)"})
    return rows


# ---------------------------------------------------------------- starting the game

def play_command(settings: dict) -> tuple[list[str], dict, str]:
    """(argv, env, cwd) for starting the game, mirroring bin\\launch.ps1.

    Raises ValueError with a plain sentence when something needed is missing.
    """
    larp_dir = settings["larp_dir"].strip()
    game_dir = settings["game_dir"].strip()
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

LATEST_URL = "https://api.github.com/repos/gamingwithhomie/larp/releases/latest"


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
        if not cache_impact and "cache" in low and ("full" in low or "none" in low or "recompile" in low):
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
    return {"cache_impact": cache_impact, "sections": sections}


def _latest_release_data() -> dict:
    request = urllib.request.Request(LATEST_URL, headers={
        "User-Agent": "CNFLauncher", "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except Exception as err:  # network, HTTP, JSON: one plain sentence for the page either way
        raise ValueError(f"GitHub could not be reached ({err})") from err


def check_latest() -> dict:
    """The newest stable upstream release and its Windows UPDATE zip.

    Returns {"tag", "asset_name", "url", "size", "sha256", "body"}; raises ValueError with a plain sentence.
    """
    data = _latest_release_data()
    def _is_windows_update(name: str) -> bool:
        low = name.lower()
        return low.endswith("-update.zip") and "windows" in low and "amd" not in low
    asset = next((a for a in data.get("assets", []) if _is_windows_update(a["name"])), None)
    if not asset:
        raise ValueError("the latest release has no Windows UPDATE zip")
    digest = asset.get("digest") or ""
    return {"tag": data.get("tag_name", ""), "asset_name": asset["name"],
            "url": asset["browser_download_url"], "size": asset.get("size", 0),
            "sha256": digest.split(":", 1)[-1] if digest.startswith("sha256:") else "",
            "body": data.get("body") or ""}


def check_latest_full() -> dict:
    """Like check_latest but the FULL zip (a first install: the whole Larp folder, nothing to build)."""
    data = _latest_release_data()

    def _is_windows_full(name: str) -> bool:
        low = name.lower()
        return low.endswith("-full.zip") and "windows" in low and "amd" not in low

    asset = next((a for a in data.get("assets", []) if _is_windows_full(a["name"])), None)
    if not asset:
        raise ValueError("the latest release has no Windows FULL zip")
    digest = asset.get("digest") or ""
    return {"tag": data.get("tag_name", ""), "asset_name": asset["name"],
            "url": asset["browser_download_url"], "size": asset.get("size", 0),
            "sha256": digest.split(":", 1)[-1] if digest.startswith("sha256:") else "",
            "body": data.get("body") or ""}


def sha256_of(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_update(asset: dict, dest_dir: str, say) -> str:
    """Downloads the UPDATE zip into dest_dir, verifying size and SHA-256. Returns its path."""
    os.makedirs(dest_dir, exist_ok=True)
    path = os.path.join(dest_dir, asset["asset_name"])
    expected = asset.get("sha256", "")
    if expected and os.path.isfile(path) and sha256_of(path) == expected:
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
    if expected and sha256_of(path) != expected:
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
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        except OSError:
            process.terminate()


def open_folder(path: str) -> None:
    os.makedirs(path, exist_ok=True)
    if WINDOWS:
        os.startfile(path)  # noqa: S606 (a folder the user asked to see)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])
