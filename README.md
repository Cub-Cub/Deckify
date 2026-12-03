<p align="center">
  <img src="assets/logo.png" width="128" alt="Deckify Logo">
</p>

<h1 align="center">Deckify</h1>

<p align="center">A Spotify music manager for Steam Deck, built as a <a href="https://github.com/SteamDeckHomebrew/decky-loader">Decky Loader</a> plugin.</p>

<p align="center">English | <a href="README_ZH.md">中文</a> | <a href="README_JP.md">日本語</a></p>

> [!IMPORTANT]
> **This is an experimental fork** ([Cub-Cub/Deckify](https://github.com/Cub-Cub/Deckify), branch `experiment/soloist`) of [adv-inn/Deckify](https://github.com/adv-inn/Deckify).
> It replaces librespot with **Spotify Soloist**, Spotify's official headless Spotify Connect client, to work around [adv-inn/Deckify#14](https://github.com/adv-inn/Deckify/issues/14), where no audio plays and every track is skipped.
> The Chinese and Japanese READMEs have not been updated and still describe the upstream librespot version.

## Why this fork exists

Upstream Deckify plays audio through [librespot](https://github.com/librespot-org/librespot). Spotify has stopped giving librespot the keys it needs to decrypt tracks. Each track fails with:

```
ERROR librespot_core::audio_key] error audio key 0 1
ERROR librespot_playback::player] Skipping to next track, unable to load track ...
```

librespot then skips to the next track, which fails the same way. The result is the endless skipping and silence reported in issue #14. This affects every librespot version, and the librespot maintainers say no workaround is known ([librespot-org/librespot#1649](https://github.com/librespot-org/librespot/issues/1649)). The librespot maintainers quote a response from Spotify saying these devices "are being phased out for security reasons."

[Spotify Soloist](https://developer.spotify.com/documentation/soloist) is Spotify's officially supported replacement. This fork swaps librespot for Soloist and leaves the rest of Deckify (Web API control, dashboard, OAuth login) unchanged.

## Features

- **Spotify Connect:** the Steam Deck appears as a Spotify Connect device through [Spotify Soloist](https://developer.spotify.com/documentation/soloist)
- **Playback controls:** play/pause, skip, previous and volume from the Quick Access panel
- **Device management:** view and transfer playback between Spotify Connect devices. The Deck is listed even before it has played anything since a restart.
- **Custom device name:** set the Spotify Connect display name or use the system hostname
- **Web dashboard:** full Now Playing UI with library browsing in the Steam browser
- **OAuth (PKCE):** secure Spotify login via QR code, no server required

## Screenshots

| Quick Access Panel | Playback Controls |
|:--:|:--:|
| ![Plugin Panel](assets/deckyInit.jpg) | ![Now Playing](assets/deckypanel.jpg) |

| QR Code Login | Dashboard Library |
|:--:|:--:|
| ![QR Login](assets/deckyQRcode.jpg) | ![Library](assets/dashboard-library.jpg) |

| Web Dashboard |
|:--:|
| ![Dashboard](assets/dashboard.jpg) |

Screenshots are from upstream Deckify. This fork adds Soloist setup rows under **Settings** and removes **Audio Quality**.

## Requirements

- A Steam Deck with [Decky Loader](https://github.com/SteamDeckHomebrew/decky-loader) installed. Soloist needs glibc 2.38 or newer (check with `ldd --version`).
- A **Spotify Premium** account to generate the Soloist API key. Once Soloist is set up, Spotify says both Free and Premium accounts can connect to it.
- A Spotify developer app for Deckify's Web API login (see [Spotify Account Setup](#spotify-account-setup)).

## Install / Update

Do **not** use the upstream `install.sh` command (`deckify.advinn.co`). It installs the upstream librespot release.

Install a test release from this fork in Desktop Mode → Konsole. Replace the tag with the newest one on the [releases page](https://github.com/Cub-Cub/Deckify/releases):

```bash
TAG=v0.2.2-soloist3
curl -fSL -o /tmp/Deckify.tar.gz "https://github.com/Cub-Cub/Deckify/releases/download/$TAG/Deckify.tar.gz" \
  && sudo rm -rf ~/homebrew/plugins/Deckify \
  && sudo tar -xzf /tmp/Deckify.tar.gz -C ~/homebrew/plugins \
  && sudo chown -R "$USER:$USER" ~/homebrew/plugins/Deckify \
  && sudo systemctl restart plugin_loader
```

Settings, your Spotify login, the downloaded Soloist binary and its saved session are kept in `~/homebrew/settings/Deckify` and `~/homebrew/data/Deckify`. They survive reinstalls.

To go back to upstream Deckify, run `curl -fsSL https://deckify.advinn.co/install.sh | sh`.

## First-time setup

1. **Log in to Spotify (Web API).** In Deckify → **Spotify Account**, select **Connect** and scan the QR code. See [Spotify Account Setup](#spotify-account-setup). This lets Deckify control playback and list devices.
2. **Download Soloist.** In Deckify → **Settings**, select **Download Soloist**. Deckify fetches the official build from `https://soloist-builds.spotifycdn.com/soloist_release_x86_64.tar.gz`. By downloading it you accept [Spotify's Terms of Use](https://www.spotify.com/legal/end-user-agreement/).
3. **Get a Soloist API key.** Sign in to the [Spotify for Developers dashboard](https://developer.spotify.com/dashboard) with a **Premium** account, open the Soloist API key page and generate a key. The [Soloist getting-started guide](https://developer.spotify.com/documentation/soloist/tutorials/getting-started) has the details.
4. **Save the key.** Paste it into **Settings → Soloist API key** and select **Save**.
5. **Turn on Spotify Connect.** Toggle **Spotify Connect** on at the top of the panel.
6. **Pair once.** On your phone, on the same Wi-Fi as the Deck, open the Spotify app's device picker, choose the Deck and play something. Soloist saves this session, and later Deckify can activate the Deck itself, even after a reboot.

## Updating Soloist (every 90 days)

Soloist builds **expire 90 days after their build date**, and an expired build exits with code `10`. When that happens, Deckify shows *"This Soloist build has expired"*. Select **Settings → Update Soloist** to download the current build. A failed download keeps the existing binary.

## Uninstall

```bash
curl -fsSL https://deckify.advinn.co/uninstall.sh | sh               # keep settings and data
curl -fsSL https://deckify.advinn.co/uninstall.sh | sh -s -- --purge # also delete data
```

`--purge` also removes the downloaded Soloist binary, its saved session and its cache, because they live in `~/homebrew/data/Deckify`. Both uninstall modes briefly stop and restart Decky Loader.

## Device Name

In Deckify's **Settings → Device name**, enter a custom Spotify Connect name and select **Save**. If Spotify Connect is running, select **Restart Now** to apply it. Leave the field empty and save to use the system hostname.

## Spotify Account Setup

Each user must register a Spotify App at [developer.spotify.com](https://developer.spotify.com) for Deckify's Web API login. This is separate from the Soloist API key.

1. Create a new app with the following settings:
   - **App name:** `Deckify`
   - **App description:** `Deckify`
   - **Redirect URI:** Copy the exact URI shown on Deckify's Spotify Login page (for a lowercase `steamdeck` hostname: `https://steamdeck.local:39281/callback`)
   - Check **Web API**

   ![Create App](assets/createApp.png)

2. Copy the **Client ID** and enter it in the plugin's Spotify Login flow
3. When scanning the QR code, your browser may show a certificate security warning. This is expected (self-signed cert for local HTTPS); proceed to continue.
4. The redirect URI must match exactly, including hostname capitalization. Use the URI shown on the login page even if you did not change your hostname.

## How the Soloist integration works

| Topic | Behavior |
|---|---|
| **Getting Soloist** | Spotify forbids redistributing Soloist, so it is **not** in the release package. `install_soloist` downloads the official x86_64 archive on the Deck (size-capped at 200 MB), extracts only the `soloist` executable, checks it runs with `soloist --version`, and atomically replaces `~/homebrew/data/Deckify/soloist/soloist`. |
| **Starting** | `soloist --device-name <name> --api-key <key> --data-dir ~/homebrew/data/Deckify/soloist-data --cache-dir ~/homebrew/data/Deckify/cache --ws 127.0.0.1:0`. The plugin runs as root, so `PULSE_SERVER=unix:/run/user/1000/pulse/native` and `XDG_RUNTIME_DIR=/run/user/1000` point Soloist at the deck user's PulseAudio/PipeWire. |
| **API key** | Stored in Deckify's settings file and passed on the command line. It is replaced with `<redacted>` in Deckify's logs and never returned to the frontend, which only sees `soloist_api_key_set`. |
| **Waiting for the network** | Soloist restores its saved login **once, at startup, and does not retry**. Started before Wi-Fi is up, it logs `login failed: make sure the API key is valid` (even with a valid key) and stays logged out. Deckify therefore waits up to 60 s for `apresolve.spotify.com:443` to be reachable before starting Soloist at boot (in the background) and after waking from sleep. |
| **Showing the Deck in the device list** | Spotify's Web API leaves a logged-in Soloist out of `GET /me/player/devices` until it has been the active device. When the Deck is missing, Deckify adds it to the list under the placeholder id `deckify-local`. Choosing it, or pressing play with it selected, runs `soloist ctl activate --data-dir …` through Soloist's local WebSocket API (`127.0.0.1` only), then targets the Deck's real Spotify id once it appears. Playing from the dashboard with no active device does the same and retries once. |
| **Recovering a logged-out Soloist** | If `soloist ctl activate` fails with `not logged in`, Deckify restarts Soloist, waits up to 20 s for `logged in as` or `login failed` in `soloist.log`, and retries activation once. |
| **Expiry and crashes** | Exit code `10` (expired build) is reported, and Soloist is not restarted. Other crashes are restarted with backoff, at most 5 times in 10 minutes, as upstream does for librespot. |
| **Logs** | Soloist's output goes to `~/homebrew/logs/Deckify/soloist.log`. Deckify empties it each time Soloist starts. There is currently **no size cap** while Soloist runs. |

## Changes from upstream

Upstream base: [`59817b2`](https://github.com/adv-inn/Deckify/commit/59817b2) (v0.2.1). Commits on `experiment/soloist`:

1. `39f3dd5`: **Pin librespot to a dev commit and save librespot output to a log file.** The pin aimed at a CDN-fallback bug and turned out **not** to be the cause of #14. The log file is what revealed the real cause; this commit is superseded by the next one.
2. `bcd94f5`: **Replace librespot with Spotify Soloist.**
   - `main.py`: Soloist download/install (`install_soloist`, `_download_soloist`, `_soloist_version`), new `soloist_api_key` setting with validation and redaction, Soloist start command and environment, expired-build handling (exit code 10), `soloist.log`, frontend-safe `_public_settings()`. The callable names `start_librespot`/`stop_librespot` and the `librespot_status`/`librespot_event` channels were kept so the frontend contract is unchanged.
   - `src/index.tsx`: setup notice, **Download/Update Soloist** button, **Spotify Terms of Use** link, **Soloist API key** field (password) with Save, **How to get an API key** link. **Audio Quality** (bitrate) was removed because Soloist has no bitrate option.
   - `.github/workflows/release.yml`: the librespot build job was removed, and the package no longer contains `bin/`.
   - `install.sh`: only `chmod`s `bin/librespot` if it exists.
   - Tests: `tests/test_soloist.py` (replaces `tests/test_librespot_log.py`), `tests/test_device_name.py` updated for `--device-name`.
3. `6eaae1e`: **Offer the Deck before it has played after a restart.** Adds `--ws 127.0.0.1:0`, the `deckify-local` placeholder device, `soloist ctl activate` on selection or play, and the retry in `play_tracks`.
4. `3e0006e`: **Start Soloist once online and recover when it is logged out.** Adds the network wait at boot and wake, and the restart-and-retry when activation reports `not logged in`.

Known gaps: no `soloist.log` size cap; Soloist's output devices (`--audio-device`), `--initial-volume` and the WebSocket event stream (which could replace Web API polling) are not used yet; only x86_64 is supported, which covers the Steam Deck.

## Troubleshooting

| Symptom | Check |
|---|---|
| Tracks skip, no audio | You are running upstream librespot Deckify. Install this fork's release (above). |
| "Soloist Setup Required" | Download Soloist and save an API key under **Settings**. |
| Download fails mentioning `GLIBC` | SteamOS is too old for Soloist. Check `ldd --version` (needs 2.38+). |
| Deck missing from the phone's device list | Phone and Deck must be on the same network; check that Soloist is running: `pgrep -a soloist`. |
| "Could not activate this Deck" / "could not log in" | `grep -iE "session\|logged\|login" ~/homebrew/logs/Deckify/soloist.log`. `login failed` right after boot means it started offline; with a working network, check the API key. |
| "This Soloist build has expired" | **Settings → Update Soloist**. |

Logs: Deckify's own log is in `~/homebrew/logs/Deckify/<date>.log`; Soloist's is `~/homebrew/logs/Deckify/soloist.log`.

## Development

### Prerequisites

- Node.js 20.19+ on the 20.x line (matching CI), 22.13+ on the 22.x line, or 24+
- pnpm v9
- Python 3.11+ to run the backend tests

Node and pnpm must be on `PATH` for `git commit` too: the Husky pre-commit hook runs lint-staged (ESLint) and the typecheck.

### Build

```bash
pnpm i
pnpm run build    # builds plugin frontend + dashboard
```

### Checks

```bash
python -m unittest discover -s tests -v
pnpm run typecheck
pnpm run lint
```

The tests mock Soloist, the network and privileged commands. They do not download Soloist, contact Spotify or touch the installed plugin. Soloist itself can only run on a system with glibc 2.38+, so test on a Steam Deck.

### Deploy to Steam Deck

```bash
./deploy.sh               # uses .vscode/settings.json defaults
./deploy.sh --build        # build before deploying
./deploy.sh deck@10.0.0.5  # override target
```

### Publishing a release from a fork

The **Release** workflow (`.github/workflows/release.yml`) runs on any pushed tag matching `v*`. It builds the frontend and dashboard and attaches `Deckify.tar.gz` to a GitHub release.

1. Fork the repository and **enable GitHub Actions** in the fork (Actions tab, or `gh api -X PUT repos/<you>/Deckify/actions/permissions -F enabled=true -f allowed_actions=all`). Forks start with workflows disabled.
2. Check out `experiment/soloist`, make sure the checks pass, and commit.
3. Tag the commit and push the branch and tag:
   ```bash
   git tag v0.2.2-soloist4
   git push <fork-remote> experiment/soloist
   git push <fork-remote> v0.2.2-soloist4
   ```
4. When the run finishes (about a minute), install with the command under [Install / Update](#install--update) using the new tag.

Make sure the tag points at the commit you meant (`git rev-parse <tag>^{commit}`) before pushing. A failed commit leaves the tag on the previous commit.

## Acknowledgments

- [Spotify Soloist](https://developer.spotify.com/documentation/soloist): Spotify's official headless Spotify Connect client (downloaded from Spotify, not redistributed)
- [librespot](https://github.com/librespot-org/librespot) (MIT): open-source Spotify client library used by upstream Deckify
- [Decky Loader](https://github.com/SteamDeckHomebrew/decky-loader): plugin framework for Steam Deck
- [@decky/ui](https://github.com/SteamDeckHomebrew/decky-frontend-lib): Steam-native React components

## License

GPL-3.0. Soloist is not covered by this license; its use is governed by Spotify's terms.
