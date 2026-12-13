# CNF Launcher

A small app-window launcher for CNF/larp (the GTA VI Xbox→PC runtime), so the
game can be configured and started like a normal PC game — big Play button,
plain-English settings — instead of via `series-s.cmd` / `series-x.cmd` and
hand-edited ini files.

It is a port of the **Mandy/Leonida launcher** (ProjectLeonida/mandy,
GPL-3.0-or-later): the local server, token security, log streaming and page
design come from there; the CNF settings and launch logic are new, in
`cnf_core.py`. Released under GPL-3.0-or-later (see LICENSE); keep the Mandy attribution when contributing.

## New Play experience (v1.2.0)

The new Play surface is the default English-language view. It is based on
Astra's reviewed design and uses the existing launcher API, not the offline
prototype. The active profile, save-backup status, Play/Stop, launch options,
runtime and launcher updates, and Activity are grouped on one screen.

- **Classic view** at the bottom returns to the previous Play screen;
  **New Play** in the classic navigation returns to the redesigned screen.
  Advanced settings, first-run setup, troubleshooting and archive management
  remain available in the original interface. Spanish continues to use the
  translated classic view.
- Launch options are saved defaults, not one-shot overrides. Update install and
  save restore require confirmation. The Updates sheet can force a fresh check.
- The updater matches explicit NVIDIA, AMD Radeon, Intel Arc or Linux package
  suffixes and refuses unknown Windows GPU vendors. Stable releases take
  priority over release candidates, and checksums remain mandatory.
- Reliability changes batch event-stream log packets and browser paints, isolate
  session cookies by port, prevent repeat starts in one server, reject stale
  profile forms and avoid preview-only filesystem preparation. Independent
  launcher processes still require a separate ownership/concurrency review.

The combined launcher passed isolated browser interaction, responsive-layout,
and launcher regression tests. A live game launch was confirmed by the
maintainer; broader hardware and cross-runtime gameplay validation remain open.

## Run it

Grab either release zip: the plain one (~1MB, needs Python 3 installed) or
the `-bundled` one (~14MB, Python included, nothing to install). Linux
users want the plain zip plus their system `python3`.

Double-click **`LarpLauncher.exe`** (custom icon, no console window; it
starts `serve.py` under the bundled Python when you downloaded the
`-bundled` zip (`python\pythonw.exe` included), otherwise your installed
Python, and exits with it). It opens the page in
its own Edge/Chrome app window and exits on its own about 12 s after the
window is closed (a running game is never ended by that). `Launch-CNF.bat`
remains as the transparent fallback and for passing flags like `--no-run`.

Preview without starting anything:

```
python -I serve.py --no-run --no-window --port 8791
```

## What it does

- **Play** launches `bin\larp.exe` directly with the same arguments and
  environment `bin\launch.ps1` uses (that script scrubs inherited `LARP_*`
  variables, so settings can't be passed through it). Output streams into the
  page's log drawer and to `Larp\logs\play.log`, exactly as the .cmd flow does.
  If the game exits with a known error code, the Play screen explains it in
  plain English with the fix steps, including a one-click shader-cache clear.
  Under the Play button, **Picture** settings (upscaler, quality, frame
  generation, MFG Unlocker) apply to the next launch only; the game's F10
  menu still owns its saved choices long-term.
- **Stop** asks first, then ends the game process tree.
- **LarpLauncher.exe** (double-clickable, custom icon, no console window): a tiny stub that starts the server under `pythonw` and waits for it, so closing the launcher window — the server exits by itself shortly after — leaves nothing running behind. The Desktop carries a `CNF Launcher` shortcut to it. `Launch-CNF.bat` remains as the transparent fallback (visible console, same server) and for passing flags like `--no-run`.
- **First-run game search**: while no valid game folder is set, the launcher automatically looks for `game_scarlett_master.exe` in the usual places (home folder, Desktop/Downloads/Documents, each drive's `Games` folder, around the Larp folder — depth-capped and pruned) and lists candidates in the Setup card with **Use this folder** buttons. Nothing is written until the user picks one; the server re-validates the exe is really there. **Find my game** / **Look again** re-runs the search. The same flow locates an existing CNF install (**Find my CNF**, marker `bin\larp.exe`), and **Download CNF** fetches the official FULL zip (hash-verified) into the configured folder when there is none.
- **Input mode button** (beside Play): shows a controller glyph while controller inputs are in use, a keyboard/mouse glyph while they are. The server checks XInput every page poll, so plugging a pad in or out updates the tooltip. Clicking it asks before switching (“A restart will be required…”), then flips `controls.ini` for the next start; it refuses mid-game. Launch env follows the mode: with KB off the launcher passes no mouse-camera variable (exactly like `launch.ps1`) and forces Xbox prompt glyphs when a pad is detected, instead of upstream `auto`'s start-of-day guess.
- **Graphics card**: shows the detected NVIDIA card and VRAM, what its profile should be (upstream's rule: 1024 MB under 12 GB, 2048 MB at 12 GB+), and what it is now — read back with `larp.exe nv-profile`, no admin needed. When it isn't at the recommended value, a **Set NVIDIA profile** button runs the command elevated (Windows asks; click Yes) and re-reads the value afterwards. Already-set cards just say so, no button, no prompt. AMD cards are detected too (name and VRAM shown; the profile setting above is NVIDIA-only) and the updater automatically selects the AMD build on AMD systems.
- **Discord rich presence (optional)**: shows “In CNF Launcher” on your Discord profile while the launcher is open, and “Playing GTA VI” with elapsed time, console profile and frame-rate cap while the game runs. It speaks Discord's local IPC protocol directly (no SDK, no network — the desktop client must be running, and it reconnects quietly when Discord restarts). It ships preconfigured with the CNF Launcher Discord app (toggle on by default); to use your own app instead, create one at discord.com/developers/applications and paste its Application ID into Settings → Launcher → Discord app ID. Clearing the ID or switching the toggle off stops all presence traffic. Presence is text-only by design (no artwork assets to configure).
- **Language (English/Español)**: Settings → Launcher → Language switches the whole launcher UI between English and Spanish (saved with your other launcher choices; the setup checks follow it too). Server log lines and a few rare error messages still come through in English.
- **Profiles**: each profile has its own saves folder (`Larp\profiles\<name>\data`; the built-in “Player 1” keeps using your original `Larp\data`, so nothing moves) and its own profile picture (Settings → Launcher → Profile picture; without one, the tile key art shows in the round button). Create/rename/switch/remove in Settings → Profiles; switching and deleting refuse while the game is running, and the default profile can't be removed (but it can be renamed — renaming only changes the display name, never the saves folder). The active profile's folder is passed to the game as `LARP_DATA_DIR` at launch.
- **Saves**: the game keeps one live save (overwritten in place, version-stamped) plus its `storage\` companion — they must travel together, so the launcher snapshots the pair. **Back up saves now** makes a dated copy under `Larp\save-snapshots\<profile>\`; **Auto-backup before each launch** (default on, newest 20 kept) timestamps one every Play. Any snapshot can be **Restored** (confirm first; your current saves are snapshotted as “Before restore” before the swap, and everything refuses while the game is running). Snapshots are per-profile, following the active profile's data folder. During play, **checkpoint backups** snapshot each autosave the game writes (newest 20 kept), so any mission point can be restored from Saves afterwards — the game itself doesn't log autosaves, so the launcher watches the saves folder for new save versions instead. Archiving a snapshot exempts it from pruning forever (Archived pill; Unarchive reinstates the newest-20 rule for autos). The round button at top right opens a profile switcher (About moved into Settings); the preset row's “+” tile opens a drag/zoom cropper for your own photo. Opening shows a spinner loader that fades into the app once state is ready.
- **Updates**: on open (and via “Check for updates” on the About page) the launcher asks GitHub for the newest stable larp release. When one is waiting, a centered modal shows the parsed patch notes (headed bullet sections plus the shader-cache impact line) with **Download & verify** (the Windows UPDATE zip, SHA-256 checked against GitHub's published digest, staged in the sibling `Larp-updates\` folder) and **Install** (backs up `options.ini`/`controls.ini`/`game-dir.txt`/`BUILD.txt` first, extracts over the Larp folder, leaves saves and cache alone). A shader-rebuild meter (from the release's cache-impact line) sits under the warning. Closing the modal (X / Later / Esc) hides it for that session; the amber Update card on the Play page remains as the persistent affordance. The game can't be installed over while it's running. The launcher also checks GitHub for newer CNF Launcher releases (on startup and via Check for updates) and shows a card on the Play page when one is out; installing it is manual (close the launcher, swap in the new zip).
- **Settings** (saved as you change them):
  - Game folder / CNF folder, with Browse buttons and found/not-found verdicts.
    The game folder is mirrored into `game-dir.txt`, the file `configure.cmd`
    writes and `launch.ps1` reads.
  - **Auto-optimize (experimental)** and **Reset**: optimize detects the graphics
    card's memory and sets the console profile, frame-rate cap and texture cap
    for that tier (upstream's setup table), after saving your current settings
    to `%APPDATA%\CNFLauncher\pre-optimize.json`. The confirm says plainly that
    results vary and better performance isn't guaranteed; controls, folders and
    the picture choice are never touched, and DLSS mode stays in the game's F10
    menu. Reset then offers both “restore my pre-optimize settings” (when a
    snapshot exists) and CNF defaults for the detected card. Both refuse while
    the game is running.
  - Console profile (Series S / Series X), frame-rate cap (30/40/60), and the
    texture-memory cap — these write `options.ini`, the same file
    `series-s.cmd` reads, so both launchers always agree.
  - Mouse & keyboard controls (writes `controls.ini`, the same switch as the
    in-game F10 menu) and mouse camera mode (direct 1:1 vs stick), skip-intro.
  - Optional background picture behind Play (a PNG/JPEG/WebP on this PC).
- The **⋮ menu** beside Play holds three ready setups (Recommended for this
  PC / Lightest / Best picture) plus “Copy the command”.
- The **Setup card** on the Play page shows, in plain words, whether the game
  folder, CNF runtime and saves/cache are in place. Version is read from
  `BUILD.txt`.

The launcher's own choices live in `%APPDATA%\CNFLauncher\launcher.json`;
everything else lives in the Larp folder's existing files, so the .cmd flow
keeps working interchangeably.

## Trust, verification, and SmartScreen

- **Release zip hash**: each GitHub release lists the SHA-256 of its zip
  in the release notes. Verify a download with
  `Get-FileHash .\cnf-launcher-vX.Y.Z.zip` (PowerShell) or
  `sha256sum cnf-launcher-vX.Y.Z.zip` (Linux/macOS) before running it.
- **What hashes do and don't prove**: the launcher verifies update CNF
  zips against the SHA-256 digest published with the upstream release,
  and refuses to download or install any asset that has no usable
  digest. That catches corruption and tampered downloads in transit;
  it cannot protect against a compromised upstream account, because
  the digest and the file come from the same release. The same applies
  to the release-zip hash above — it proves you got the file we
  published, not that the publisher was honest. Judge sources, then
  verify integrity.
- **Unsigned stub**: `LarpLauncher.exe` is not code-signed (no
  certificate), so Windows SmartScreen may show "Windows protected
  your PC" on first run. If you verified the zip hash, choose
  **More info → Run anyway**. Some antivirus heuristics also flag the
  stub because it spawns `pythonw` and waits on it; its full source is
  `Launcher.cs` in this repo if you want to read it. You can always
  skip the stub entirely with `Launch-CNF.bat` (now location-relative:
  it works from the folder you unzipped to, under any name).
- **Antivirus false positives (expected)**: the stub is an unsigned
  .NET program whose whole job is spawning `pythonw`, which is the
  exact shape some ML heuristics flag. Scanned 7 Dec 2026 on Jotti
  (14 engines): `LarpLauncher.exe` is flagged by 3 of 13 —
  BitDefender, eScan and G DATA, all as the generic
  `Gen:Variant.MSILHeracles.274712`
  ([report](https://virusscan.jotti.org/en-US/filescanjob/308xyxlq6m)).
  Both release zips score 4 of 14: the same three via the stub inside,
  plus ZXCore flagging the archive itself as
  `Downloader/ZIP.PyDownloadRun`
  ([slim](https://virusscan.jotti.org/en-US/filescanjob/h6agxlyvze),
  [bundled](https://virusscan.jotti.org/en-US/filescanjob/9khw69nmsw)).
  The bundled `python.exe`/`pythonw.exe` are official binaries from
  python.org. The cited scan results refer to earlier packages, not a
  guarantee about any new release. During v1.2.0 packaging, Defender
  blocked access to an earlier bundled archive; do not disable security
  software or bypass a warning to run the launcher.
  If your antivirus quarantines the stub or zip anyway: verify the
  SHA-256 above, then judge the source — `Launcher.cs` (71 lines) and
  the whole server are in this repo.
- **Elevated steps run upstream code**: **Set NVIDIA profile** runs
  `bin\larp.exe` from your CNF folder elevated (Windows asks via UAC),
  and installing an update extracts the upstream zip over your Larp
  folder (your own files are backed up first). Only do either with a
  CNF folder and release zip you trust — i.e. official upstream ones.
- **Bundled artwork**: `logo.svg`, the key art (`tile.jpg`) and the
  preset profile avatars (`avatars\`) are artwork included with the
  launcher as supplied by the project (see Files below for provenance).
  They are display assets only, not code; if you fork or redistribute,
  review their rights yourself before shipping them onward.

## Linux

The launcher itself is stdlib Python, so it runs on Linux today with
`python3 serve.py` (the `.exe` stub is Windows-only and simply not needed;
the folder picker falls back to typing the path when Tkinter is absent).

To get a desktop icon like on Windows, run `./install-linux.sh` once (or
`bash install-linux.sh`): it adds **CNF Launcher** to your app menu and an
icon on your desktop, both pointing at `Launch-CNF.sh` in this folder.
No sudo and no system changes — everything lands in
`~/.local/share/applications` and `~/Desktop`. On KDE Plasma the desktop
icon may ask once whether to allow launching; click Allow.

There's also an **AppImage** download (`cnf-launcher-<version>-x86_64.AppImage`):
make it executable (`chmod +x`) and double-click or run it — it uses your
system `python3`, so no unpacking or terminal setup is needed first. If it
refuses to start because FUSE is missing (some newer Ubuntu/Mint installs),
either install `libfuse2` or run it with `--appimage-extract-and-run`.

Playing needs upstream's Linux build: the same `bin\larp.exe` (a Windows
binary), launched through Proton by its `linux/run.sh` — so on Linux the
launcher drives `run.sh` instead of `larp.exe` directly, with this
launcher's settings translated into run.sh's pass-through arguments and
`LARP_*` environment.

Linux needs a few host pieces Windows bundles invisibly, and the Play
page's **Linux setup card** names whatever is missing (Proton found or
not, `umu-run`, the setup tools, a Vulkan driver, the one-time Proton
prefix) with the install command for your distro family:

- **Proton**: Proton Experimental via Steam, or GE-Proton unpacked from
  GitHub with its folder chosen in Settings → Proton folder (the card
  also honours `PROTONPATH` and Steam's own folders, like upstream).
- **`umu-run` + `winetricks` + `cabextract`**: with your package manager
  (the card shows the exact command). These are never installed silently
  — no sudo from the launcher.
- **One-click setup**: once Proton and the tools are present, **Run Linux
  setup** runs upstream's `linux/setup.sh` (user-space: Proton prefix +
  Microsoft's `d3dcompiler_47.dll`) with output in the log drawer.
- **Vulkan driver** for your GPU (Mesa for AMD/Intel, your NVIDIA package).

Differences from Windows worth knowing: saves/cache live upstream's way,
outside the install folder — `~/.local/share/larp/data` and
`~/.cache/larp` by default (per-profile bases under the data dir for
non-default profiles, each with its own Proton prefix). Snapshots and
auto-backup follow the same resolver. The NVIDIA profile card is
Windows-only business and stays hidden on Linux. Updates on Linux track
upstream's Linux releases (currently prereleases, so the newest stable
Windows-only release is skipped). First-run CNF search/install likewise
fetches the Linux FULL zip on Linux.

## Files

- `serve.py` — stdlib-only local server + launcher logic (ported from Mandy)
- `cnf_core.py` — CNF settings, checks, launch command
- `index.html` — the page (Mandy's design/art engine, CNF settings)
- `logo.svg` — the GTA VI logo (Wikimedia Commons, “Grand Theft Auto VI logo.svg”, public domain per Commons metadata; © Rockstar Games)
- `tile.jpg` — the rail tile's key art (user-supplied)
- `LarpLauncher.exe` / `Launcher.cs` / `tile.ico` — the windowless stub and its icon (build: `csc /target:winexe /win32icon:tile.ico /out:LarpLauncher.exe Launcher.cs`)
- `avatars\` — preset profile pictures offered in Settings (Lucia, Jason), user-supplied
- `Launch-CNF.bat` — double-click entry point

Requires: Python 3 (stdlib only, nothing to pip install — or none at all
with the `-bundled` download; Tkinter for the
folder pickers, present in the standard Windows build — without it the
picker falls back to typing the path). The launcher itself works offline;
it only touches the network to check for and download upstream CNF/larp
updates (and to download CNF on first run when you ask it to). Discord
presence is local IPC to a running Discord client, never the network.


## Vodka runner (v1.2.0)

Choose **Vodka** from the runtime selector on the redesigned Play screen. Select an existing Windows portable folder or check, download, verify and install an official portable release into a new version directory. For managed installs, the Updates and Setup screens can run the official verified dependency downloader for Direct3D. Existing external installs and optional graphics dependencies still use Vodka’s official setup. The shared game folder is read as before; Vodka uses its own settings, per-profile data, cache, logs and backups under the launcher configuration folder. Existing CNF saves are independent by default; optional experimental story synchronization requires explicit opt-in. Windows NVIDIA is the upstream tested configuration; AMD is experimental, and Linux/Intel support is not claimed. Vodka support is new; broader hardware testing remains outstanding. Credits: https://github.com/skuza-oss/vodka (GPL-3.0).

### Runtime-aware Settings

The Settings page follows the selected runner. Vodka shows its own folder, console profile, FPS and resolution, required Direct3D setup, updates and isolated saves. Shared game folder, profile names, backup preferences and launcher appearance remain shared. CNF-only optimizer, controls and texture cap are not shown for Vodka. The launcher does not edit Vodka runtime graphics configuration. Classic Play remains CNF-only; switching to it from Vodka requires confirmation. Vodka uses the modern Play view (currently English).

The last selected runtime is remembered in a launcher-owned preference file next to launcher.json, independent of the local web server port. CNF is the default on first use; unsupported platforms fall back to CNF without erasing the saved choice. Neither runtime configuration is modified by selecting a runtime.

### Shared progression (experimental)
Per profile, choose Independent (default), Manual or Automatic under Settings > Saves.
The reviewed Windows format pair is CNF v1.3.1 and managed Vodka v0.7.0. Other versions are paused pending format review; use Independent to launch without sync. Automatic checks before launch; different changes on both sides require explicit source selection. Only committed Player and SARC story containers under the known title/user/config tree are copied. Runtime settings, cache, and storage are not transferred. Existing destination save trees are retained as saves-backup-* beside saves. If interrupted, .cnf-sync-journal.json records original, backup and staged paths; sync refuses further transfers until recovered. Close external runtimes too. No claim of gameplay compatibility beyond source-format review and fixture tests.

### Always-on safety backups
Launcher-owned recovery copies live beside the launcher config in safety-backups/<runtime>/<profile>. Saves and storage are copied and content-verified before launch, at settled autosaves, after exit, before transfers/restores, and before CNF updates or profile deletion. Optional launch/checkpoint toggles only control extra runtime-local snapshots. Routine copies retain the latest 20 distinct versions per runtime/profile; protected pre-operation copies are never automatically pruned. A failed required pre-operation backup cancels the operation; failures during/after a session are logged. Open the folder from Settings > Saves. These are manual emergency recovery copies, not an additional cloud backup or a guarantee against drive failure. Close both runtimes before restoring a copy; keep the current saves and storage somewhere safe and restore the matching pair.
