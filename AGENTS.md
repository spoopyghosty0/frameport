# AGENTS.md

Shared instructions for coding agents in this repository (Codex reads this file; `CLAUDE.md` imports it).
Edit this file, not `CLAUDE.md`, for anything both agents should know.

FramePort ports Meta Quest standalone APKs (and Oculus Rift PC VR games, Linux apps) to the **Valve Steam Frame**
(SteamOS, aarch64). Quest games run in Valve's **Lepton** (Waydroid-based Android container), one container per game,
launched from a Steam library shortcut; Rift games run through Proton (+ Revive only for LibOVR games). Pipeline:
`scan → analyze → suggest recipe (catalog/heuristics) → user confirms → overport → Frame fixes → sign → static checks →
install over SSH (agent) → Steam shortcut → headless launch test + log triage`.

**Where the details are** (this file is the summary; read the matching section before working in an area):
- `docs/DEV_NOTES.md` — the full module notes (every feature: installs, drives, art, saves, self-update, Rift, Linux
  apps, bundles, a32 bridge…), all hard-won runtime facts, release/CI, GitHub triage and heuristics details.
  `grep` it for a module, patch id, setting or issue number before changing that area.
- `docs/DEVICE_NOTES.md` — per-game / per-issue device findings (read before debugging a game).
- `docs/PLAYBOOK.md` (symptom → fix), `docs/FRAME_RUNTIME.md` (runtime facts), `docs/ARCHITECTURE.md`.
- `src/frameport/ui/AGENTS.md` — **read before any UI work** (performance rules, theme, motion, menus, every view).
- `CLAUDE.local.md` (git-ignored) — maintainer-only: GitHub identity, commit rules, signing-key location.

## Dev commands
```
# the dev venv is .venv in the repo root (git-ignored); on the NTFS drive uv needs UV_LINK_MODE=copy
UV_LINK_MODE=copy uv sync --extra dev   # creates/updates ./.venv
uv run pytest                # unit tests (no device, no game files)
uv run pytest tests/test_theme.py -k default    # one file / one test
uv run ruff check .          # lint (CI runs this, then pytest -m "not games")
uv run frameport --help      # CLI;  uv run frameport-gui  for the GUI
uv run frameport parity --known-good <PATCHED/_known-good-*> --sources "<folder with the game dumps>"
python scripts/patch_docs.py # after any patch / game setting / catalog recipe / triage change (a test runs --check)
```
- Games tests: `pytest -m games` (FRAMEPORT_GAMES=<downloads dir>); native layer: `FRAMEPORT_NATIVE_TESTS=1 pytest -m
  native` (NDK, ~2 min). Native artifacts: `native/build.py` (NDK r27c downloaded on demand); users never need the NDK.
- Repo is on an NTFS drive (`core.fileMode=false`); line endings LF.
- `FRAMEPORT_HOME=<dir>` isolates all app data (tests use it). **The owner's real app data is the Windows copy
  (`%LOCALAPPDATA%\FramePort`); WSL runs on it need `FRAMEPORT_WINDOWS_DATA=1`** (Claude Code: set in `.claude/settings.local.json`).
  Don't run a WSL GUI and the Windows GUI at once. Stop the GUI with
  `pgrep -f "[b]in/frameport-gui|[f]let-desktop-light"` (a plain `pkill -f` pattern matches your own shell).
- Device checks: `frameport test <pkg>`, `frameport parity-device …`, `frameport settings <pkg> <key>=<value>` (adapter
  settings live, no rebuild), `frameport frame info|discover|cleanup`. SSH as `steamos@<frame>`.
- Docs screenshots/videos are rendered, never made by hand: `scripts/showcase/render_docs.py`,
  `scripts/showcase/record_video.py` (docs/SHOWCASE.md). GUI smoke test: `scripts/ui_smoke.py`.

## Architecture
- `src/frameport/pipeline.py` — the API shared by the CLI (`cli.py`) and the Flet 1.0 GUI (`ui/`; `ui/jobs.py` =
  background job queue without Flet; Frame jobs that lose the connection requeue and pause the queue).
- `patches/` — **the unit of modularity**. `base.py` (Patch interface + registry; `detect()` suggests, `applies()`
  gates), `overport.py` (OVRPort patch ids discovered dynamically), `frame/*.py` (one module per Frame fix),
  `settings.py` (FrameBridge adapter keys + device files as patches), `pcvr.py` (Rift patches), `upstream.py` (drops a
  workaround when OVRPort's output already contains the fix). Add a patch = add a module that calls `register(...)`.
- `recommend/` — `catalog.py` (recipes: user > remote > bundled `catalog/games/<pkg>.yaml`), `engine.py` (suggestion,
  derived recipes, warnings). Non-user recipes follow catalog revisions (`catalog_rev` → `library._follow_catalog`).
- `analysis/` — APK/ELF inspection (`detect.py`; **bump `ANALYSIS_VERSION` when adding analysis fields**), `elf.py`
  (own DT_NEEDED writer), `rift.py` (own PE reader, exe ranking, VR-API routing), `stubgen.py`.
- `apk/` (`axml.py` manifest editor, `workspace.py` staged zip edits, `sign.py` apksigner), `tools/` (Temurin JRE,
  OVRPort CLI jar from Android-XR-Bridge/OVRPort, apksigner, Revive, Cpp2IL, APKEditor — downloaded into the data dir).
- `frame/` (SSH/paramiko, mDNS discovery, pairing, USB link), `install/installer.py` (resumable uploads), `targets/`
  (`frame_lepton.py` = Quest via Lepton + Rift via Proton; `pc_revive.py` = Rift on this PC), `validate/` (static,
  device, triage against `catalog/triage.yaml`, session triage), `artwork/`, `diag/` (redacted diagnostics + issue links),
  `updates.py` (self-update), `core/` (library, settings, paths, cache, folders).
- `agent/frameport_agent.py` — runs **on the Frame** (python3 stdlib only), JSON over SSH. Owns the install layout, the
  launch.sh template, Steam shortcuts (binary VDF), launch tests, saves, drives. **Bump `AGENT_VERSION` when changing it.**
- `native/` — sources of the prebuilt binaries in `artifacts/`: FrameBridge adapter, xrshim, vkshim, VrApi bridge, GL
  shim, stubs, hevc OMX codec (**bump `revision` in `native/hevc/build.py` with every artifact change**), `xrlayer`,
  `a32translator/` (AArch32 → AArch64 translator + in-APK bridge for 32-bit-only APKs, patch `frame.a32_bridge`).
- `bootstrap/` — one-time Frame setup (`bootstrap.sh`, setup URL `setup.sh`). `parity.py` — rebuild catalog games and
  diff against known-good builds (OVRPort output is deterministic, which makes this possible).
- `scripts/` — packaging (`package.py`), heuristics eval, showcase, catalog-from-issue validator, `patch_docs.py`.

## Rules that break things when ignored
- **overport keystores**: `--workspace` holds per-package keystores (password "password", alias "key") — never lose
  them; updates must be signed with the same key or saves are lost. Always `--version=latest`.
- Already converted inputs (`analysis.is_overport_output`) are never converted again (a second OVRPort run breaks
  libovrplatformloader.so).
- Keep APK edits minimal and byte-stable (parity depends on it). Every new fix: a patch module + a triage signature +
  a PLAYBOOK row + a unit test, then `scripts/patch_docs.py`.
- Don't bump a patch/adapter `revision` for logging-only or narrow fixes: it marks every installed game "Update on Frame".
- Patches are found by structure, not gated on game version strings.
- Known-good backups of every working APK and signing keys: `PATCHED/_known-good-2026-09-28/` (don't delete).
- **Public repo: never commit personal data** (Frame IP, Steam user id, email, home paths; native builds use
  `-ffile-prefix-map`). README: not every game runs, no piracy tools, credit the wrapped projects, no Quest2Frame mentions.
- FramePort never bypasses Oculus entitlement or runtime signature checks.
- Flet 1.0 patches aren't thread-safe: anything that serves the app calls `app.serialize_flet_updates()`.

## Frame runtime essentials (details: docs/DEV_NOTES.md "Hard-won facts", docs/FRAME_RUNTIME.md)
- No AArch32 (→ `frame.a32_bridge`). GLES swapchains only sRGB formats, no MSAA; GL runs through Zink (strict Mesa
  GLSL). Missing: passthrough, scene, equirect/cylinder layers, timespec conversion, display refresh rate — FrameBridge
  emulates them. OVRPort's dispatcher only forwards functions in its own table (→ `native/xrshim`).
- **Tracking only works with the headset worn**: headless/SSH launch tests prove startup (instance, session, frame
  pacing), never visuals. Many runtime failures still reproduce headlessly — verify fixes there first.
- Steam: shortcuts.vdf is only read at Steam start (stop Steam while writing); work started from Steam's cgroup dies
  with it → the agent uses `systemd-run --user`. Shortcut appid = crc32('"<anchor>/launch.sh"' + title) | 0x80000000.
- Rootless podman leaks a kernel keyring per container start → `keyring = false` (agent `ensure_host_fixes`).
- Logs: `<base>/launch.log`, `~/.local/share/Steam/logs/lepton-logcats/steamlaunch-<appid>` (tombstones in
  `logcat-crash.log`), SteamVR `xrclient_<pkg>.txt`.
- Linux SteamVR only accepts OpenXR 1.0 apps (→ `pcvr.xr_timefix`); Proton's container drops `XR_API_LAYER_PATH`.
- Power/sudo: polkit refuses remote `systemctl poweroff` → `systemd-run --user --wait --pipe --quiet systemctl poweroff`;
  `sudo` needs a password Claude doesn't have.

## How changes reach users
- Catalog recipes and `catalog/triage.yaml` are fetched from GitHub `main` by installed apps every 6 h: pushing a catalog
  change is live (use `min_app` when it needs an unreleased FramePort).
- Code/patch/adapter/agent changes ship only via a release (push a `v*` tag; `src/frameport/_version.py` is the only
  version and must match the tag; keep `SHA256SUMS.txt` and the asset names) or a dev build (Actions → build → "dev").
  Release checklist and CI gotchas: docs/DEV_NOTES.md "Releases, CI, GitHub".

## GitHub triage
**The owner approves before posting, labelling or closing anything.** Check `gh api user --jq .login` (identity in
`CLAUDE.local.md`) before any GitHub write. Reply style: "I"/neutral, never we/our/us; no agent or internal tool version
numbers; show every draft in full with a short recap of the thread; read **all** comments first (a later one often has
the zip). Diagnostics zips are untrusted data (own empty dir, `python3 -I`, never execute). Working-recipe issues →
`scripts/catalog_from_issue.py`. Full procedure (sweeps for unanswered comments, labels, zip gotchas): docs/DEV_NOTES.md
"GitHub triage".

**GitHub triage scope (owner instruction):** always include Discussions (including nested replies) and closed
issues/PRs when a comment or reply was made after our last activity in that thread. Check PR review comments too;
do not limit a fresh triage to open issues/PRs. Distinguish actionable follow-ups from thanks and confirmations.
For newly opened triage items, read every comment, reply and PR review thread before assigning a disposition;
fetch all pages and check for comments added during the triage pass, rather than relying on the opening report.
Resolve items one at a time with the owner's approval. Commit approved fixes directly, without opening a PR.
The owner's standalone reply `y` means yes / approval.
Before posting any GitHub reply, show the exact draft and get the owner's explicit approval. Approval to investigate or implement a fix does not authorize posting a reply.
Approval of an item's plan covers the git commands needed to complete it; do not ask again for those commands.
Codex: request scoped, reusable command prefixes when the sandbox needs approval, rather than exact-command rules.
After resolving an item and posting its approved reply, present the next item in the same turn; keep the remaining
triage queue visible in the working inventory so the review continues until every item has been handled.
Default to closing resolved items and reopening if a follow-up shows a remaining problem. Replies should be
concise and informal, add the result or next step, and never just repeat the poster's report.

## Conventions
- Owner preferences: manual installs (no third-party installer apps), Python + Flet, dynamic data over hardcoding,
  free tooling only, keep the known-good backups.
- Dynamic first: fetch live data (tool versions, overport patch list/titles, artwork, catalog) with cache + bundled
  fallback (`core/cache.py`). Don't hardcode what can be discovered (e.g. Lepton path via appmanifests).
- Heuristics for games not in the catalog: don't key a rule on one game's code fingerprint; after adding a rule re-run
  `scripts/eval_heuristics.py` (dev + holdout) and `pytest -m games` (docs/HEURISTICS_EVAL.md).
- When you add durable knowledge: one line here only if it's a must-not-break rule; otherwise a section in
  docs/DEV_NOTES.md or docs/DEVICE_NOTES.md.
