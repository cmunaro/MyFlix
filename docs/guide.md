# MyFlix guide

[← README](../README.md)

Everything you need to install, run, and use MyFlix. One service runs the TV app, Admin, your videos, and the bundled VibraVid download engine. SQLite stores the catalog and watch progress.

**Install:** [Docker Compose](#docker-compose) · [Portainer](#portainer) · [Raspberry Pi](#raspberry-pi) · [From source](#from-source)
**Use:** [Spotify sign-in](#spotify-sign-in) · [TV app](#on-the-tv) · [Admin](#admin) · [Spotify](#spotify)
**Run:** [Storage](#storage) · [Updates and backup](#updates-and-backup) · [Troubleshooting](#troubleshooting)

> **Keep MyFlix on a trusted home network.** Admin has no password. Never port-forward it; use a VPN for remote access.

## Install

### Docker Compose

```sh
docker compose up
```

Open `http://<server-LAN-IP>:8090` on the TV and `/admin` on any device. HTTPS runs on port `8443`; the startup log prints its address.

Copy a video into the library with `docker compose cp "My Film.mp4" myflix:/var/lib/myflix/library/`, then use **Library → Scan** or wait about a minute.

To use your own folders, see [Storage](#storage).

### Portainer

Works with Community and Business Edition on a **Docker Standalone** environment.

1. **Stacks → Add stack**, name it `myflix`, choose **Git repository**.
2. Repository `https://github.com/cmunaro/MyFlix.git`, reference `refs/heads/master`, Compose path `compose.yaml`.
3. Under **Environment variables → Advanced mode**, set `MYFLIX_HTTPS_HOST` to the host's LAN IP, e.g. `MYFLIX_HTTPS_HOST=192.168.1.116`. Add [storage variables](#storage) if you want host folders.
4. **Deploy the stack.** When the container is healthy, open `http://192.168.1.116:8090` on the TV.

Coming from a stack that used Caddy? Remove the leftover `https` container, keep the data volume, and trust the new MyFlix CA once on your devices.

### Raspberry Pi

Needs 64-bit Raspberry Pi OS with Git. From a clean clone:

```sh
./install.sh
```

The installer sets up a `myflix` systemd service in `/opt/myflix`, keeps data in `/var/lib/myflix`, and creates `/srv/media/library`. Then open Admin → **Settings** and choose `/srv/media/library`.

- **Settings:** edit `/etc/myflix.env` (`MYFLIX_HOST`, `MYFLIX_PORT`, `MYFLIX_HTTPS_HOST`), then `sudo systemctl restart myflix`.
- **Another drive:** keep media under `/srv` or `/mnt` (not `/home`). Add a `sudo systemctl edit myflix` drop-in that sets `RequiresMountsFor` and `ReadWritePaths` to the mount, and give `myflix` write access.
- **Logs:** `sudo journalctl -u myflix -f` · **Health:** `curl http://127.0.0.1:8090/health`

### From source

Install [mise](https://mise.jdx.dev/), then:

```sh
mise trust
mise install
mise run setup
mise run dev
```

MyFlix runs on `http://localhost:8090` and `https://127.0.0.1:8443`. Data lives in `./data`; trust `data/https/root.crt` for HTTPS. Set `MYFLIX_HTTPS_HOST` in `.env` to serve HTTPS on your LAN address.

## Spotify sign-in

You scan a QR code with your phone, and Spotify sends the phone back to MyFlix. So MyFlix needs an HTTPS address the phone can reach and trust. Examples below use `192.168.1.116:8443`; use your own address.

**1. Register an app.** In the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard), create an app with **Web API**. Copy its **Client ID** and add this redirect URI:

```text
https://192.168.1.116:8443/spotify/callback
```

Use the LAN IP, never `localhost` or `127.0.0.1`: the phone follows the link.

**2. Configure MyFlix.**

| Install | Where | Then |
|---|---|---|
| Portainer | Stack **Environment variables** | Redeploy |
| Docker Compose | `.env` next to `compose.yaml` | `docker compose up -d` |
| Raspberry Pi | `/etc/myflix.env`, plus `sudo apt install qrencode` | `sudo systemctl restart myflix` |
| Source | `.env`, plus `qrencode` | `mise run dev` |

```dotenv
MYFLIX_HTTPS_HOST=192.168.1.116
SPOTIFY_CLIENT_ID=your_client_id
```

MyFlix builds the callback from these values. Set `SPOTIFY_REDIRECT_URI` only if you registered a different one.

**3. Get the CA certificate.** It's `https/root.crt` in the data directory:

- Portainer: container **Console** → `/bin/sh` → `cat /var/lib/myflix/https/root.crt`, and save the text as `myflix-ca.crt`.
- Compose: `docker compose cp myflix:/var/lib/myflix/https/root.crt ./myflix-ca.crt`
- Raspberry Pi: `/var/lib/myflix/https/root.crt`

**4. Trust it and pair.**

1. Install `myflix-ca.crt` as a trusted CA on your phone. On iPhone, also enable it under **Settings → General → About → Certificate Trust Settings**.
2. On the phone, open `https://192.168.1.116:8443/health`. You should see `{"status":"ok"}` with no warning.
3. On the TV, open `https://192.168.1.116:8443/spotify`, choose **Sign in**, and scan the code.

The VIDAA TV loads MyFlix over HTTPS without installing the CA.

## On the TV

Open `http://<server-LAN-IP>:8090` and bookmark it, or [install MyFlix as an app](#vidaa-app). Use the HTTPS address if you use Spotify.

**Home** features one title, then **Continue watching**, **Not watched**, **Series**, and **Film**, plus SIMKL and StreamingCommunity discovery shelves with trailer previews. Discovery cards open details with **Find in Downloads**.

| Remote | Action |
|---|---|
| Arrows | Move through shelves, episodes, and controls |
| OK | Select, or play/pause the video |
| Left / Right on the video | Seek 10 seconds |
| Up / Down while playing | Show the player controls |
| Back | Close menus, exit fullscreen, then go back |

- Controls hide after three seconds of playback. Pause keeps them on screen.
- Progress saves automatically, and titles count as watched at 95%.
- Near the credits, a prompt offers the next episode. At the end it starts automatically, staying fullscreen.
- **Audio and subtitles** appears when the TV exposes more than one track. Subtitles start off.
- Artwork comes from your library (`poster.jpg`, `fanart.jpg`) or the download provider, with no account or API key.

### VIDAA app

Launch MyFlix from **My Apps**, without the browser bar or pointer:

1. In the TV's **Internet Browser**, open `hisense://debug`.
2. Set **App Name** to `MyFlix` and **App URL** to your MyFlix address. Choose **1080** if asked for a resolution.
3. Select **Install**, then launch **MyFlix** from **My Apps**.

Verified on a Hisense 58A7140F (P0220 firmware). If the debug page is missing on that model, see [HackTv](https://github.com/cmunaro/HackTv). Flashing firmware is at your own risk.

### Video formats

The TV decodes video itself; MyFlix never transcodes. **MP4 with H.264 and AAC** plays everywhere. MKV and other formats depend on your TV's model and firmware.

## Admin

Open `/admin` from a phone, computer, or the TV remote.

- **Downloads:** search a title and download a film, or **Choose episodes** for a series. **Only new episodes** follows a series without downloading its back catalog. Use **Retry all** or **Cancel all** on the queue.
- **Library:** browse, edit titles, hide items, mark episodes watched or unwatched, and delete files. **Clean up** frees space from watched titles. Watch history survives deletion.
- **Settings:** choose the library folder and download limits.

Followed series check for new episodes every four hours and download them automatically. The bell on Home lists finished downloads and warns when the disk is nearly full.

You can also copy videos straight into the library folder. MyFlix scans every minute and imports MP4, M4V, MKV, WebM, and MOV. Name episodes like `Show.S01E02.mp4` or `Show.1x02.mp4`.

## Spotify

Select the green Spotify icon beside the MyFlix logo, then **Sign in** ([setup](#spotify-sign-in)).

- **Search** songs, artists, albums, playlists, and podcasts in one list.
- **Home** shows Quick picks, Recently played, Made for you, mixes, stations, followed artists, and your playlists.
- **Play** opens a fullscreen player with seek, previous/next, repeat, and a button to save to Liked Songs.

Full tracks need Spotify Premium. One sign-in covers every device and lasts up to 30 days. **Sign out everywhere** on the account page removes it.

**Relay for VIDAA.** VIDAA can't play protected Spotify audio, so MyFlix plays it on the server in headless Chromium and streams it to the TV. ARM64 Docker images include everything; the host must allow unprivileged user namespaces. On a Raspberry Pi install, run `sudo apt install chromium libwidevinecdm0 pulseaudio pulseaudio-utils lame libnss3-tools` and restart MyFlix.

**Custom Home.** Put `spotify-home.json` next to the database to curate shelves. Its keys are `quick_picks`, `recent`, `made_for_you`, `favourite_mixes`, and `suggested_stations`. Each holds a list of `{title, link, artwork}` cards.

## Storage

Docker keeps everything in the `myflix_data` volume by default. To use host folders, set either or both of these in the Portainer stack or `.env`, then redeploy:

```dotenv
MYFLIX_DATA_DIR=/srv/myflix/data
MYFLIX_VIDEO_DIR=/srv/media/library
```

Use absolute paths, create the folders first, and make them writable by UID/GID `1000:1000`, or set `MYFLIX_UID` and `MYFLIX_GID` to match their owner. Changing a path doesn't move files: stop MyFlix and copy them first.

| Data directory | Contents |
|---|---|
| `myflix.sqlite3` | Catalog, settings, watch progress, secrets |
| `library/` | Default library folder |
| `artwork/` | Cached posters and backdrops |
| `https/` | CA and server certificate |
| `vibravid/` | Download engine, staging downloads, settings |

Downloads are copied into the library only once complete, and existing videos are never overwritten.

## Updates and backup

| Install | Update |
|---|---|
| Portainer | **Pull and redeploy** the stack |
| Docker Compose | `git pull && docker compose up -d --build --wait` |
| Raspberry Pi | `./update.sh` from your clone (rolls back if startup fails) |

VibraVid updates itself to compatible stable releases when no download is running. Set `MYFLIX_VIBRAVID_AUTO_UPDATE=0` to stop updates.

**Backup:** stop MyFlix and copy the whole data directory, including `-wal` and `-shm` files. Back up media separately. Backups contain provider logins and secrets, so keep them private. `docker compose down -v` deletes everything.

## Troubleshooting

- **`unable to open database file`:** the data folder isn't writable. In Portainer, check the container's **Inspect → Mounts** and **Config → User**, then fix ownership or set `MYFLIX_UID`/`MYFLIX_GID`.
- **No QR code:** check `SPOTIFY_CLIENT_ID` and `MYFLIX_HTTPS_HOST`. Native installs also need `qrencode`.
- **Spotify rejects the redirect:** the Dashboard entry must match exactly, including port and `/spotify/callback`.
- **Search says it can't load the provider catalogs:** the provider's domain may be blocked by your network's DNS. The container uses `1.1.1.1` and `8.8.8.8` (see `compose.yaml`); if your network blocks those too, use a VPN.
- **Video won't play:** try MP4/H.264/AAC. The player shows the TV's error.

## Development

```sh
mise run test
mise run test-tv
```

Read [AGENTS.md](../AGENTS.md) before contributing. Fixture tests don't replace checks on a real TV or Raspberry Pi.
