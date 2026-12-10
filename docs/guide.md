# MyFlix setup and operating guide

[← Back to the project README](../README.md)

A small household video library for a Raspberry Pi and a VIDAA TV browser. One MyFlix system service serves the TV interface, admin interface, and video files, and supervises its bundled VibraVid download engine. SQLite stores catalog metadata, settings, and shared household watch progress. No Node build, containers, Redis, cloud account, or transcoding service.

[Run locally](#run-locally) · [Set up Spotify sign-in](#set-up-spotify-sign-in) · [Install with Portainer](#install-with-portainer) · [Install on Raspberry Pi](#raspberry-pi-service)

## Run locally

Install [mise](https://mise.jdx.dev/) and [Caddy](https://caddyserver.com/docs/install), then from this directory:

```sh
mise trust
mise install
mise run setup
mise run dev
```

`mise run dev` starts MyFlix on HTTP port 8090 and Caddy on HTTPS port 8443. Open `https://127.0.0.1:8443` after trusting the public CA at `data/dev-https/caddy/pki/authorities/local/root.crt`, or use `http://localhost:8090` for HTTP. For LAN HTTPS, set `MYFLIX_HTTPS_HOST` in `.env` to the server's LAN address and use that address in the URL. On the TV, you can also open `http://<server-LAN-IP>:8090`. Downloads are ready from the admin page after startup. A default library is created under the data directory. Choose another **existing absolute video folder** in admin to use your media drive. MyFlix manages the download engine automatically.

Python and uv are pinned in `mise.toml`; `.python-version` keeps uv aligned with mise. `uv.lock` locks all Python dependencies, including VibraVid and Django. The exact engine Git revision is pinned in `pyproject.toml`; setup fetches that checkout into the ignored `.vibravid/` directory before installing dependencies. Git and network access are required during setup. Mise supplies Python; uv is configured not to download a different interpreter.

## Set up Spotify sign-in

Spotify's QR flow opens a browser on your phone. After sign-in, Spotify sends that browser back to MyFlix. The phone needs a reachable HTTPS address and must trust its certificate. For Spotify playback in the MyFlix browser, open MyFlix on that same HTTPS address.

1. [Choose a LAN HTTPS address](#lan-https-and-spotify).
2. [Get a Spotify Client ID and register the callback](#register-myflix-in-spotify).
3. Configure [Portainer](#spotify-sign-in-in-portainer), [Docker Compose](#spotify-with-docker-compose), or [Raspberry Pi and source installs](#spotify-on-raspberry-pi-or-from-source).
4. [Trust the certificate and scan the QR code](#trust-the-certificate-and-pair).

### LAN HTTPS and Spotify

Use the MyFlix host's LAN IP or a DNS name that resolves to it from the phone and TV. This guide uses `192.168.1.116` and HTTPS port `8443`. Substitute your own address and port in every step. Connect the phone to the same LAN as MyFlix. The Spotify callback stays on your LAN.

| What | Example |
|---|---|
| MyFlix HTTPS address | `https://192.168.1.116:8443` |
| Spotify redirect URI | `https://192.168.1.116:8443/spotify/callback` |
| Address to test on your phone | `https://192.168.1.116:8443/health` |

`127.0.0.1`, `localhost`, and `[::1]` refer to the phone itself when it follows the callback. Use the server's LAN address instead.

### Register MyFlix in Spotify

1. Sign in to the Spotify Developer Dashboard. Open your MyFlix app or choose **Create app** and select **Web API**. [Spotify Developer Dashboard](https://developer.spotify.com/dashboard)
2. Open the app settings and copy the **Client ID** from **Basic Information**. That is the value for `SPOTIFY_CLIENT_ID`.
3. Add the redirect URI under **Redirect URIs** and save. Use the exact scheme, address, port, and `/spotify/callback` path configured in MyFlix. [Spotify redirect URI rules](https://developer.spotify.com/documentation/web-api/concepts/redirect_uri)

### Spotify sign-in in Portainer

In **Stacks → myflix → Environment variables → Advanced mode**, add the settings below and redeploy the stack. Keep your existing storage variables.

```dotenv
MYFLIX_HTTPS_HOST=192.168.1.116
SPOTIFY_CLIENT_ID=your_client_id
SPOTIFY_REDIRECT_URI=https://192.168.1.116:8443/spotify/callback
```

In the **`https`** container's **Console**, choose `/bin/sh` and run:

```sh
cat /data/caddy/pki/authorities/local/root.crt
```

Copy the entire certificate, including the `BEGIN CERTIFICATE` and `END CERTIFICATE` lines, into `myflix-ca.crt`. Continue with [trusting the certificate and pairing](#trust-the-certificate-and-pair).

### Spotify with Docker Compose

Put the same three settings shown for [Portainer](#spotify-sign-in-in-portainer) in `.env` next to `compose.yaml`. Restart the stack and copy out its public CA certificate:

```sh
docker compose up -d --wait
docker compose cp https:/data/caddy/pki/authorities/local/root.crt ./myflix-ca.crt
```

With either Compose or Portainer, `SPOTIFY_REDIRECT_URI` can be omitted. Compose then builds it from `MYFLIX_HTTPS_HOST` and `MYFLIX_HTTPS_PORT`, which defaults to 8443. Register the resulting URL in Spotify. `MYFLIX_BIND_IP` must allow connections on the server's LAN address. Continue with [trusting the certificate and pairing](#trust-the-certificate-and-pair).

### Spotify on Raspberry Pi or from source

Install `qrencode` for the sign-in image. On Raspberry Pi OS or Debian, install it with `sudo apt install qrencode`. On other systems, use your package manager.

**Source install.** Add `MYFLIX_HTTPS_HOST` and `SPOTIFY_CLIENT_ID` to `.env`, then run `mise run dev`. Register `https://<MYFLIX_HTTPS_HOST>:8443/spotify/callback` in the Spotify dashboard. Set `SPOTIFY_REDIRECT_URI` in `.env` if you need to supply a different registered callback. Use the CA from [local setup](#run-locally), then continue with [trusting the certificate and pairing](#trust-the-certificate-and-pair).

**Raspberry Pi systemd service.** MyFlix serves HTTP on port 8090. Run an HTTPS reverse proxy on the same host and point it at `127.0.0.1:8090`. If you need a reverse proxy, use the Caddy example below. On Raspberry Pi OS or Debian, install it with `sudo apt install caddy`. Put these settings in `/etc/myflix.env`.

```dotenv
MYFLIX_HOST=127.0.0.1
MYFLIX_PORT=8090
SPOTIFY_CLIENT_ID=your_client_id
SPOTIFY_REDIRECT_URI=https://192.168.1.116:8443/spotify/callback
```

Apply the settings with `sudo systemctl restart myflix`.

For a fresh Caddy installation, use this complete `Caddyfile` and substitute your LAN address:

```caddyfile
{
	auto_https disable_redirects
	default_sni 192.168.1.116
}

https://192.168.1.116:8443 {
	tls internal
	reverse_proxy 127.0.0.1:8090 {
		header_up Forwarded "proto=https"
	}
}
```

- **Caddy as a system service:** Save the file as `/etc/caddy/Caddyfile` and run `sudo systemctl restart caddy`. On the standard Debian package, the public CA certificate is at `/var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt`. Use `sudo cp` to copy it out as `myflix-ca.crt`. If Caddy uses a custom data directory, find `caddy.AppDataDir` with `sudo -H -u caddy caddy environ` and look under its `pki/authorities/local/` folder.
- **Caddy from a terminal:** Save the file as `Caddyfile` and run `caddy run --config ./Caddyfile` in a separate terminal. In another shell as the same user, run `caddy environ` to find `caddy.AppDataDir`. Copy `pki/authorities/local/root.crt` from that directory as `myflix-ca.crt`.
- **An existing reverse proxy:** Add a site for the LAN HTTPS address. Proxy all paths to `http://127.0.0.1:8090`, preserve the incoming Host header with its port, and set `Forwarded: proto=https`. Use a certificate trusted by your devices or export the public CA certificate if your proxy uses a private CA.

Continue with [trusting the certificate and pairing](#trust-the-certificate-and-pair).

### Trust the certificate and pair

1. If your proxy uses a private CA, install its public `myflix-ca.crt` as a trusted certificate authority on the phone and on the device displaying the QR code. On an iPhone or iPad, install the certificate profile and enable full trust in **Settings → General → About → Certificate Trust Settings**. On Android, look for **Install a CA certificate** in the device's security settings. On a desktop browser or TV, use its certificate authority settings. For a TV that cannot import a CA, use an HTTPS hostname with a certificate that the TV already trusts.
2. On the phone, open `https://192.168.1.116:8443/health`. It should return `{"status":"ok"}` without a certificate prompt. If it times out, check LAN access and the proxy's listening port. If you see a certificate warning, check the device's trust settings and that the certificate covers the address you opened.
3. On the TV or browser, open `https://192.168.1.116:8443/spotify`, choose **Sign in**, and scan the QR code. If Spotify rejects the redirect URI, compare the Dashboard entry with the MyFlix configuration, including the port and `/spotify/callback` path.

If the QR code is missing, check that MyFlix received the Client ID and a valid LAN HTTPS callback after the restart or redeploy. On a native install, also check that `qrencode` is installed on the MyFlix host.

## What works

- A Netflix-style TV interface: featured title and horizontal shelves in order: Continue watching, Not watched, Series, and Film. Continue watching shows only the most recently watched unfinished episode per series, with recent activity first; each episode retains its own saved progress. Not watched includes unfinished films and series with unfinished episodes, excluding series already shown in Continue watching. Empty shelves are hidden. Library thumbnails show playback progress, and Continue watching cards also show resume badges. The header provides search and library management without category tabs. Series have one tile each and season/episode screens. Local JPEG artwork is served from the library; titles without art use a typography-based fallback. The player fills the screen and hides its overlay during playback.
- Arrow-key / D-pad navigation with visible focus. Left/right moves along shelves, including off-screen cards; up/down moves between shelves. Browsing focus is restored when returning. The player has one transient overlay with an icon row, seek timeline, remaining time, mute, and fullscreen. Controls and cursor hide after three idle seconds during playback, including when a control had focus. Pointer/touch or remote input reveals controls; pause keeps them available. OK/Space toggles playback, left/right on the video seeks 10 seconds, and up/down accesses the controls. Back exits fullscreen, dismisses visible playback controls, then returns to the library. Native controls remain a no-JavaScript fallback.
- An **Audio and subtitles** button appears in the player when the browser exposes multiple audio tracks or subtitle/caption tracks. Subtitles default to Off for each video and episode, including tracks discovered after playback starts. Select a language or enable subtitles without reloading, seeking, or leaving fullscreen. Remote arrows move between choices, OK selects, and Back closes the chooser before exiting fullscreen. Pointer controls and keyboard Tab work too. The chooser hides with idle playback controls, and available tracks refresh for each episode. Audio/subtitle selection uses the browser’s native track APIs; embedded tracks that the TV/browser does not expose cannot be selected. External subtitle files are not imported or converted.
- HTTP byte ranges for seeking; resume saved every ten seconds, on pause, and on navigation when the browser supports Beacon. Watched status is recorded automatically at 95% playback and on completion; the player has no manual watched button.
- A next-episode prompt appears near the detected credits, independently of the fading controls. The fallback is the last 30 seconds (or last 10% for short clips). Select it to advance immediately, or let the next available episode start automatically at the end. Transitions reuse the same video element to preserve fullscreen, update the address and title, and save progress against the correct episode. Hidden/missing episodes are excluded; films and final episodes stop normally. Failed transitions offer a manual retry instead of looping.
- Password-free `/admin` with TV-friendly Downloads, Library, and Settings views, large controls, visible remote focus, and an explicit return to watching. Search providers, choose episodes, and manage current downloads. Open a series to manage its seasons and episodes, edit details, hide items, remove video files while retaining history, scan, or change the library folder.
- Library and series lists check catalog membership every 15 seconds while visible. New imports update in place without navigation, preserving focus, scroll position, and expanded seasons. Updates defer while a field is focused, a form has unsaved edits, or an episode action is pending.
- Managed downloads publish and enter the catalog before reporting success. Verified publications bypass the scan age buffer; rescans retain that readiness only while the file size and modification timestamp still match. Import failures stay visible as failed downloads with the staging file retained.
- Background scans every 60 seconds. Imports MP4, M4V, MKV, WebM, and MOV; skips hidden paths, symlinks, empty files, and files modified in the last 60 seconds.
- Episode names such as `The.Show.S01E02.Title.mp4` and `The.Show.1x02.Title.mp4` are inferred. Edit unusual naming in admin. Edits, visibility, and progress survive rescans. Missing files retain records and history and disappear from the TV until restored.

Progress belongs to one household, shared across devices. Concurrent devices use the last received update. A returning or moved video reuses its missing catalog record when the inferred original series/season/episode (or film title) has exactly one missing match. This preserves edits, visibility, and watch progress even when the new filename has a different episode title. Ambiguous matches retain separate records; changing the inferred film title or episode identity cannot be matched automatically. Changing the configured root hides the previous root's catalog without deleting it.

## Manage your collection

The home notification bell opens a scrollable list of download notices, with unseen notices first.
Movie and episode notices appear after successful library publication. Season notices
require every episode in the saved provider list to be available and visible. The list refreshes when opened,
and its unseen count refreshes every minute while closed. MyFlix marks visible rows as seen and keeps offscreen rows unseen. Scrolling preserves the list order. Seen state is shared across
household devices. Clear all dismisses the list, including unseen notices, without removing
media. A storage warning appears when the library disk has 10% or less free space.
Clearing dismisses that warning until space recovers and becomes low again. Select a notice to open its title
or manage storage. Use Up and Down to browse and Back to close.

The admin interface works with a desktop pointer or TV remote. Use **Downloads** to find titles and manage the queue, **Library** to edit your collection, and **Settings** to select storage and download limits. Library shows total and free space on the selected library drive, plus downloaded file sizes and series or season totals in decimal GB and MB. Use **Delete** on a downloaded title or **Remove all** within a season, then confirm. Use **Clean up** in Library to delete watched episodes, watched movies, or both. The popup previews the space each choice can free across the whole library, including while search is active. Library retains episode details and watch history after video files are removed.

In **Library**, expand a series, then a season to see its episodes. **Mark as watched** fills the episode’s red progress bar on the TV. **Mark as unwatched** clears it and starts the episode from the beginning next time.

## Series downloads and watch history

Series search entries offer **Choose episodes**. The picker loads the provider's actual season and episode numbers, selects all missing episodes by default, and supports **All seasons**, season checkboxes, and expandable individual episode lists. Downloaded episodes are checked and disabled; fully downloaded seasons are disabled too. Parent checkboxes never toggle locked episodes. Pending or unconfirmed requests are locked as well, preventing duplicate requests.

**Download** atomically saves the selected missing episodes as durable queued work and enables automatic checks. **Only new episodes** establishes the current provider listing as a baseline and enables checks without queuing that listing. Unselected existing episodes stay skipped. Both actions clear search results only after acknowledgement. A failed or uncertain response keeps the result visible and prevents automatic resubmission. Film entries retain their existing action.

Selected episodes appear immediately in Current downloads and wait for a free engine slot. They remain durable across restarts and can be cancelled while waiting. The worker submits exact episode requests, using the normal concurrency, publication, and recovery paths. An entry leaves the active queue only after the published file is committed to the catalog and available for playback. Failed downloads and provider checks remain visible in Downloads.

Every managed series checks the provider's season list every four hours and fetches episodes only for the highest-numbered season. New seasons become the checked season automatically. Older seasons retain their saved listings and history; their later additions are not fetched. The manual picker still loads all seasons. Opening an existing managed series does not queue older gaps, while newly discovered episodes in its latest season remain eligible. Provider errors preserve previous discoveries and back off for four hours. Provider listings describe availability, not broadcast schedules or guaranteed playable streams.

The Following page and its pause/notification controls are removed. Existing saved source identities and library-name mappings are retained internally. Former paused/notification series resume automatic checks after upgrade, with their old unsent backlog skipped and acknowledged or uncertain requests preserved. Earlier manual MyFlix downloads with a stable saved provider identity receive a baseline check and then automatic future-episode checks. Manually copied files without a known source are not guessed: find the series in Downloads and choose either action to establish its source.

Library merges saved provider episodes with actual catalog files by series, season, and episode, without creating fake media records. It shows downloaded counts and distinct **Downloaded**, **Not downloaded**, **Queued / downloading**, and **Unavailable from provider** labels. A missing episode has a **Download** action using its saved source; unavailable or reserved episodes show a disabled action. If a manually copied series has no saved provider source, Download opens provider search instead. Library views use cached metadata, and visible lists refresh when provider episodes, download state, or season controls change.

**Mark all as watched** records history for currently known episodes, including missing episodes, and **Mark all as unwatched** clears it. Each missing episode also has a watched/unwatched toggle. This history survives later file imports; future episodes start unwatched. These actions do not change download exclusions. **Download all** explicitly queues all available missing episodes in that season, skipping existing files, pending work, and unconfirmed requests. **Download new episodes** appears only in the latest known season and is checked by default. Its saved preference follows the series into future seasons. While unchecked, checks still discover episodes, but newly discovered episodes are skipped. Re-enabling does not queue the skipped backlog; use Download all for that. Existing queued work continues, and explicit downloads work with the checkbox off without re-enabling it. Automatic downloads skip watched/excluded episodes and existing files; explicit missing-episode downloads may override watched/excluded status. File removal retains catalog details and progress. Unavailable mounts preserve the catalog and block automatic submission.

**Retry all failed downloads** uses a durable priority queue ahead of ordinary waiting jobs. Running jobs are not interrupted. Repeated requests cannot duplicate the same retry, and a failed retry reappears with its new error. Eligible acknowledged interrupted requests and confirmed failures recover once at startup, after an initial scan and a verified engine queue. Completed/cancelled requests remain terminal, and unconfirmed engine mutations are never retried automatically. A saved exact film or episode identity is required; ambiguous legacy ranges need queue review. Originals remain in staging until separately cleaned up.

**Cancel download** clears a failed attempt durably, including its automatic restart retry. **Cancel all downloads**, beside Retry all, cancels the current active jobs, queued selections, waiting priority retries, and failed attempts. Cancellation includes related series episodes. Requests run one at a time and stop on an error so you can refresh and review the remaining queue. Unconfirmed retry submissions still require queue review. Automatic checks for future episodes continue.

## Automatic covers

Covers come directly from the same providers VibraVid uses to download films and series. No account, API key, or separate metadata service is needed. MyFlix first reuses artwork URLs from active downloads, the queue, and saved download history. Missing older titles use VibraVid provider search, matching catalog title, film or series type, and release year when present. Episodes share their series cover. Ambiguous or unavailable titles keep their title-card fallback.

A single background worker checks every 60 seconds and handles up to ten missing titles per pass. Existing library artwork always takes priority. Provider JPEG, PNG, and WebP images are resized and cached as JPEG under the data directory's `artwork/` folder for TV compatibility and offline use. Pillow is already bundled with VibraVid and is declared directly for this conversion. Local fanart still supplies backgrounds. Rendering pages and serving covers never trigger a network request. Refresh the TV library to see new covers.

The admin page reports failures. Missing covers are checked again after seven days; provider or disk errors pause lookups for an hour. No media files or watch history are changed. The worker uses the restricted server-side engine API and downloads images only from public HTTP(S) addresses, with size limits and no redirects.

## VibraVid integration

The bundled startup version is VibraVid **1.5.0**. Provider access still depends on upstream availability and requirements.

`mise run setup` installs the pinned [AstraeLabs/VibraVid](https://github.com/AstraeLabs/VibraVid) source and its locked dependencies. `mise run dev` and the systemd unit start both MyFlix and the engine. **No separate engine installation, URL, port, or shared-secret configuration is required.** Old `MYFLIX_VIBRAVID_ADDRESS` / `MYFLIX_VIBRAVID_SECRET` environment variables are no longer used and can be removed.

MyFlix generates an internal token, stores it privately in SQLite, and passes it to its engine child through the environment. The engine binds a free loopback port; MyFlix waits for migrations and startup before accepting browser traffic. Shutdown terminates the engine and its download subprocesses. An engine failure stops MyFlix so systemd can restart the complete service. Only one instance can use a data directory at a time.

MyFlix checks GitHub for the latest stable VibraVid release after startup and daily. It stages compatible source releases in the persistent data directory, waits for the download queue to be idle, and restarts the engine inside the running MyFlix service. The release starts against a copy of the previous engine's settings and database. MyFlix switches to it after the engine starts and passes its API checks. If the check or upgrade fails, the previous release stays available. Releases that require different locked Python dependencies need a MyFlix update.

The startup log shows the active VibraVid version. To pause future updates, set `MYFLIX_VIBRAVID_AUTO_UPDATE=0` in the Portainer stack variables, Compose's `.env`, or `/etc/myflix.env` for systemd. The installed release stays selected across restarts. When a release is active, `vibravid/active-release` names its folder under `vibravid/releases/`. Its engine settings are under that release's `state/Conf/`. The bootstrap engine uses `vibravid/Conf/`.

Search, season selection, film/episode downloads, and cancellation run in admin's Downloads view. Use the series picker to select seasons and episodes, or download a missing episode directly from Library. Active and queued downloads show progress and cancellation. Recent failed jobs appear with season, episode, and error details; completed and cancelled history stays hidden. Active series downloads also show season and episode numbers when supplied by the engine; completed history stays internal for artwork recovery. The queue refreshes every 15 seconds while Downloads is visible, preserving the focused action. If its job finishes, focus moves to Refresh. Cancellation also stops related episodes of the same series, including priority retries still waiting in SQLite. Requests that time out are never automatically retried: check the queue before retrying a download.

On a TV remote, arrows move between management controls, including provider and season selectors. OK selects an action or starts editing a field; Back finishes editing, closes an expanded catalog item, returns to the current navigation item, then leaves management. Native TV keyboards and dropdowns handle input while editing. Desktop inputs retain normal typing and arrow behavior. Folder changes stay in Settings; scans and catalog edits return to Library. Physical TV keyboard behavior still needs device validation.

The bundled engine has its own Django SQLite database alongside MyFlix's catalog database. Under the MyFlix data directory:

```text
myflix.sqlite3             # Catalog, settings, watch progress, internal secrets
library/                   # Default completed library; configurable in admin
artwork/                   # Cached automatic covers, shared by title
vibravid/Conf/             # Bootstrap engine preferences and provider login settings
vibravid/downloads/        # Active/staged downloads, never indexed as the library
vibravid/db.sqlite3        # Bootstrap engine history and internal state
vibravid/binary/           # Engine-managed helper tools
vibravid/<revision>/       # Runtime GUI source and logs
vibravid/releases/         # Staged and installed releases with their state snapshots
```

MyFlix installs a completion adapter automatically, before the engine records success. Successful downloads are published into the **current folder selected in admin**, read from SQLite at completion. The completion stage copies independent files through a hidden temporary name, runs credits detection for episodes, saves the result in SQLite for the final file path, and publishes with an atomic no-replace rename on Linux. Partial copies never appear in the library, and opening a new episode does not need to wait for analysis. Failed or inconclusive detection uses the normal playback fallback without failing a valid download. Cancellation removes the hidden copy. Staging originals remain in place. Existing library videos are never overwritten; conflicting files require administrator review. The service user needs write access to the selected library. Keep the library outside the engine's staging folder.

Known JPEG sidecars are published too: `<video>-poster.jpg`, `<video>-fanart.jpg`, `<video>-thumb.jpg`, and show-folder `poster.jpg` / `fanart.jpg`. Existing artwork is retained. NFO metadata is not imported. Manual completed videos can also be copied into the library. Files must be at least 60 seconds old before the scanner imports them.

Defaults are four simultaneous jobs, with at most one processing at a time, two segment workers per download, 1080p selection, automatic track selection, and sidecars enabled. In **Settings → Download and processing limits**, set either concurrency limit from 1 to 10. Values persist in MyFlix SQLite and apply on the next restart; saving does not interrupt active jobs. The engine has a bounded worker pool, so these limits are upper bounds rather than guaranteed simultaneous activity. More concurrency uses more RAM, network bandwidth, and temporary disk space; Raspberry Pi throughput still requires device testing. MyFlix owns these settings and the completion adapter. While the service is stopped, edit `config.toml` and `login.toml` in the active release's `Conf/` directory for other audio and provider preferences. Provider-specific accounts or optional external modules are still required where upstream requires them; series subscriptions run inside MyFlix, using the same providers and queue. VibraVid retains its upstream GPL-3.0-or-later license; its source and license are included in the pinned checkout.

The simultaneous job limit covers downloading, waiting for processing, processing, and publication together. Each scheduler worker keeps one job slot until its task finishes, including a season task with multiple episodes. Processing has a separate limit within that total; it never adds extra job slots. Finished downloads show **Waiting for processing** or **Processing**, and credits detection and publication finish before the job is reported completed. They reuse the processing slot during finalization, and a shared lock prevents simultaneous credits analysis during background backfill. The legacy MyFlix post-download hook is removed automatically to avoid publishing the same file twice. In-flight muxing is disabled, including provider overrides, so FFmpeg does not occupy a processing slot for the duration of a network download. FFmpeg, mkvmerge/mkvpropedit, and Dolby Vision helper executables also share a crash-safe process limit, covering conversions outside the main merge stage and FFmpeg invoked by yt-dlp. yt-dlp receives the guarded FFmpeg path; its combined external download/processing invocation retains its job slot until it returns. Conversion here means the provider engine's existing muxing and compatibility work; MyFlix adds no playback transcoding. Runtime adapters and small executable launchers live outside the pinned source checkout. Launchers preserve executable shim paths and command names, including mise-managed FFmpeg, rather than invoking the shim dispatcher directly. Normal cancellation keeps the same process PID, and process exit or termination releases the tool permit automatically.

The [pinned upstream API](https://github.com/AstraeLabs/VibraVid/blob/10f075261258e41369780cc7822e8642b033037a/GUI/searchapp/api_bot.py) is exercised by real-engine startup, provider-list, status, queue, and shutdown tests. Live third-party search/download success still depends on the provider and credentials; no live media download was performed here. The engine's own binary resolver obtains required muxing/downloader helpers on demand, so the first download may need network access for those helpers too. Their availability on Raspberry Pi must be verified on the target.

## Library title details

Select a film to open its detail page, then choose **Play** or **Resume**. Series pages include available title information, season descriptions, and episode titles/descriptions. Continue watching and the featured Play action still open playback directly.

A background worker retrieves metadata from the download provider and saves it in SQLite. Saved download requests and managed series identify the original source; for other library files, MyFlix accepts only a single provider search result matching the title, media type, and filename year when present. Ambiguous results remain without provider details. No external metadata service, account, or API key is added. StreamingCommunity title pages and providers exposing the bundled engine's common series scraper are supported; other providers contribute explicit metadata already present in their search payload. Availability/pricing notices are never used as synopses. Field coverage varies by provider, and unsupported fields are omitted.

Metadata refreshes every seven days, or when a new library season or saved source is found. Provider failures retain saved details and retry after an hour. FFprobe reads each local video's actual runtime at low priority with a 15-second timeout; unavailable tools or unreadable files leave runtime blank and retry after an hour. Changes to the file path, size, or modification time invalidate the cached runtime. Neither providers nor FFprobe are called while serving web pages. Refresh the page after background processing to see new details.

Catalog titles and watch history are never overwritten by this worker. Provider episode names supplement filename-inferred titles on series shelves; manually edited titles take precedence. Cached details survive restarts, rescans, removed files, and engine download-history cleanup. SQLite backups include these details.

## Discovery and trailers

StreamingCommunity backdrops are cached at up to 1920 × 1080 when the source has enough detail. Existing backdrops upgrade during the next successful feed refresh. The home screen uses backdrops for featured titles and selected discovery cards. Titles with only a poster use a plain background. YouTube automatically selects the quality of the trailer video.

Discovery uses public SIMKL JSON feeds without an account or API-key entry. Rankings refresh daily; the TV calendar refreshes every six hours. Refresh the home page to see updates. Failed requests retain the last successful results and retry after an hour. These credential-free endpoints work currently; upstream access requirements can change. Rankings reflect SIMKL viewers, not worldwide streaming totals. The most-watched film shelf requires an existing home-release date, which may include physical releases and does not guarantee Italian streaming availability. Upcoming series includes season premieres; there is no upcoming home-release shelf.

StreamingCommunity shelves refresh daily through the bundled engine's configured provider, using its Italian home, movies, and TV-shows pages. Provider order is preserved: ten films, ten series, and up to twenty current titles. Movies and Series views filter these shelves by media type. Title details supply available YouTube trailers; missing or failed trailer lookups retain the artwork fallback. Provider-specific VixCloud previews are not embedded. Artwork is downloaded in the background through the existing public-address checks and cached locally as JPEG for older TVs. Home and detail requests only read saved data; failed feed refreshes preserve previous results and retry after an hour. StreamingCommunity detail links and card identities remain separate from SIMKL, even when numeric IDs coincide. No account, API key, new service, or dependency is required.

Discovery cards open details with a **Find in Downloads** search; they do not add catalog entries or start downloads. Selected rows center their full height, including headings and captions. Artwork loads from SIMKL. The home page includes the first available trailer iframe directly in its initial HTML with eager loading, outside the hidden preview panel. The browser starts loading it while parsing the page, before deferred scripts execute; the YouTube API attaches to that same iframe without navigating it again. This initializes the player but does not prebuffer a video stream, so YouTube buffering still contributes to startup time. After 250 ms of hover or remote focus, that same player attempts playback with sound; switching titles reuses the iframe instead of loading YouTube again. If the browser blocks sound, MyFlix retries muted and enables sound on the next key press, click, or touch when permitted. The browsing UI stays visible for three seconds after the last input or selection, then fades out over two seconds only while the selected trailer is playing. Trailer startup does not reset that deadline. Movement and interactions bring the UI back quickly and restart the three-second countdown. Focus stays on the selected card. Changing selection, leaving the page, or hiding the tab stops the preview. Reduced-motion preferences disable autoplay. Missing, blocked, or unplayable trailers retain artwork with a status message. YouTube receives requests while the home page warms the player, even before a card is selected, and may show its own branding. Reduced-motion preferences prevent API startup and remove the preloaded iframe when JavaScript initializes; the browser may already have begun fetching that iframe from the initial HTML. Automatic previews are for discovery cards; library playback and watch progress remain separate.

## Docker Compose

Compose runs MyFlix and its bundled VibraVid engine alongside a Caddy TLS proxy. The startup log prints `Open MyFlix at https://127.0.0.1:8443` by default, using your configured HTTPS hostname and published port if you change them. Caddy forwards requests to Waitress over the container's loopback interface. Browser access over HTTP remains available on port 8090 for devices that cannot trust a private CA. Keep access on a trusted LAN because admin is password-free.

Start with `docker compose up`. Compose builds the MyFlix and HTTPS images and creates a named volume for MyFlix data. Admin → Settings defaults to `/var/lib/myflix/library` inside that volume. To import a local video, run `docker compose cp "My Film.mp4" myflix:/var/lib/myflix/library/`, then use **Library → Scan** in Admin or wait for the background scan.

### Install with Portainer

1. Select a **Docker Standalone** environment, then open **Stacks → Add stack**. Name the stack `myflix` and select **Git repository**.
2. Select or create a source for `https://github.com/cmunaro/MyFlix.git`. Enter `refs/heads/master` as the **Repository reference** and `compose.yaml` as the **Compose path**. Leave **Additional paths** empty.
3. Under **Environment variables → Advanced mode**, set `MYFLIX_HTTPS_HOST=192.168.1.116`, using your Docker host's LAN IP or a hostname your devices can resolve. If you want to use existing host folders, add the [storage variables](#storage-directories-in-portainer). Otherwise Docker creates the `myflix_data` and `myflix_tls` volumes.
4. Click **Deploy the stack**. Once both containers are healthy, open `http://192.168.1.116:8090` on your TV or `http://192.168.1.116:8090/admin` for Admin. Substitute your Docker host's LAN IP in these URLs.

The Git stack works with Community and Business Edition. The HTTPS image includes its Caddy config. Both published ports, 8090 for HTTP and 8443 for HTTPS, appear on the `myflix` container. [Portainer Git stack documentation](https://docs.portainer.io/user/docker/stacks/add#option-3-git-repository)

For QR sign-in and certificate trust, follow the [Portainer Spotify setup](#spotify-sign-in-in-portainer).

### Storage directories in Portainer

On a Docker Standalone stack in Portainer, add the following values under **Environment variables** and redeploy the stack. For command-line Compose, put the same settings in `.env` next to `compose.yaml`.

```dotenv
MYFLIX_DATA_DIR=/srv/myflix/data
MYFLIX_VIDEO_DIR=/srv/media/library
```

Use absolute paths on the Docker host. Mount any external drive and create the folders before redeploying. Both folders must be writable by the MyFlix container. The Docker-managed data volume uses UID and GID `1000:1000`. When both folders are on the host, you can set `MYFLIX_UID` and `MYFLIX_GID` to match their owner.

Each setting is optional. With both unset, Docker stores everything in the existing named volume. With only `MYFLIX_VIDEO_DIR` set, SQLite, settings, watch progress, and staged downloads stay in that volume. With only `MYFLIX_DATA_DIR` set, the library lives in its `library/` subfolder. In Admin → Settings, the video folder stays `/var/lib/myflix/library` when you move it to a new host path.

To keep existing data when changing a storage path, stop MyFlix and copy the current files to the new location before redeploying. Changing a variable switches mounts. The old files remain in their original location. [Updates and backup](#updates-and-backup)

#### SQLite cannot open the database

If MyFlix exits with `unable to open database file`, open the **myflix** container's **Inspect** view in Portainer. Under **Mounts**, find the entry with destination `/var/lib/myflix`. Under **Config**, check **User** for the UID and GID MyFlix runs as.

- For a bind mount, use the mount's **Source** path on the Docker host. The service user needs write access to that directory and any existing `myflix.sqlite3-wal` and `myflix.sqlite3-shm` files. It also needs to own an existing `myflix.sqlite3` file because MyFlix sets its permissions to `0600`. Check the directory and file ownership on the host before changing `MYFLIX_UID` and `MYFLIX_GID` or granting access to the configured user.
- For a named data volume, use the default UID and GID `1000:1000`, unless you already prepared the volume for a different account. Clear any accidental UID or GID overrides in the stack's environment variables.

Redeploy after correcting access. Keep the existing volume and database files so MyFlix can reuse its catalog and watch progress.

### Updates and backup

To update, pull the new source and run `docker compose up -d --build --wait`. Recreating the containers or running `docker compose down` keeps the volumes. Running `docker compose down -v` deletes the library, state, and TLS identity.

To back up, stop MyFlix with `docker compose stop` and copy the contents with `docker compose cp myflix:/var/lib/myflix ./myflix-backup`. If you mount a media drive, back up that host folder separately. Keep the TLS volume across upgrades so devices retain trust in the same local CA.

If you already use host folders through a storage override, set the Portainer storage variables to those same host paths and remove the old storage entries from the override before redeploying. For a systemd migration, stop the old service first and preserve its configured library path inside the container.

## Raspberry Pi service

For an always-on installation, use the scripts below instead of the development setup at the start of this guide.

Use Raspberry Pi OS **64-bit** with systemd. Install Git if necessary (`sudo apt-get install git`), clone this repository anywhere as your normal user, and run:

```sh
./install.sh
```

The script elevates with sudo, installs Debian OS prerequisites, and bootstraps a private [mise installation](https://mise.jdx.dev/installing-mise.html) under `/opt/myflix/.mise`. Pinned Python and uv live in `/opt/myflix/.mise-data`, outside the service's home-directory sandbox. It deploys committed files into a new `/opt/myflix/releases/` folder, runs the existing setup task to fetch the pinned engine and sync the frozen lock, and switches `/opt/myflix/current` only after setup succeeds. The checkout must be clean. The service never runs from your clone, so it can be under your home directory. No global tool versions or Git settings are changed.

The installer creates the `myflix` service account and `media` group. It creates `/srv/media/library` if missing, without changing an existing folder's ownership or permissions. `/etc/myflix.env` is created only once; edit it to adjust `MYFLIX_HOST` and `MYFLIX_PORT`, then restart MyFlix. The systemd unit is refreshed during deployment; keep customizations in `sudo systemctl edit myflix` drop-ins so updates preserve them.

The service starts `/opt/myflix/current/.venv/bin/python` directly and is enabled at boot. All state, internal engine configuration, staging downloads, and SQLite databases live under `/var/lib/myflix`. The service can write there and publish completed downloads to `/srv/media/library`. Open admin Settings and choose `/srv/media/library` after installation. Until then, the default library is `/var/lib/myflix/library`.

For a different mount/folder, override `RequiresMountsFor` and `ReadWritePaths` in the unit **as well as** the admin setting. Give `myflix` read/write access to that folder and restart the service. Media under `/home` is blocked by `ProtectHome`; use `/srv` or `/mnt`. `RequiresMountsFor` must reference the real external mount so the service waits for it. An unavailable folder or unreadable subtree preserves the last successful catalog and reports a scan error; an accessible empty folder is treated as an empty library.

To update, from your original clone:

```sh
./update.sh
```

The script refuses a dirty checkout and uses `git pull --ff-only` with the configured upstream. It then runs the installer from the updated checkout. Preparation happens while the old release runs; the service stops before the active release changes, then starts and gets an HTTP health check using your configured host/port. Concurrent deployments are locked out. Playback and running downloads are interrupted by the restart. A failed preparation leaves the active release running. A failed startup restores the previous release symlink and attempts to start it; check the journal if recovery fails. This restores code, not database schemas: back up data before an upgrade.

Old and failed releases are kept for diagnosis and can consume substantial space. After a successful update, remove unused release directories manually, retaining the target of `/opt/myflix/current` and the previous working release. Do not move releases or their virtual environments. `./install.sh` can be rerun to deploy the checkout's current commit without pulling.

These scripts refuse the older layout with application code directly in `/opt/myflix`. To migrate, stop the old service, preserve `/etc/myflix.env` and `/var/lib/myflix`, move the old application directory aside, and run `install.sh` from a separate clean clone. Keep the old directory until the new deployment works. Custom media mount overrides should be moved to a systemd drop-in. Physical Raspberry Pi installation and engine helper availability still need target validation.

```sh
sudo journalctl -u myflix -f
curl http://127.0.0.1:8090/health
```

Use on a trusted home LAN. TV browsing/playback and progress updates are available to LAN clients; admin management and download operations are password-free for anyone who can reach the service. All writes require CSRF tokens. No admin password environment variable is needed; existing `MYFLIX_ADMIN_PASSWORD` values are ignored and can be removed. Do not port-forward the service. Remote access needs a VPN or an authenticated TLS reverse proxy. MyFlix does not provide multi-user profiles. Removing a video in admin deletes the selected library file while retaining catalog details and watch history; staging originals and sidecars remain.

For LAN HTTPS, follow the [native reverse proxy instructions](#spotify-on-raspberry-pi-or-from-source). To keep old HTTP bookmarks working, your proxy can listen on the old LAN port and return a 308 redirect to the HTTPS origin with the original path and query string. MyFlix sets separate Secure session cookies on HTTPS.

Stream `/media/` responses as the backend sends them. TVs can ask for an open-ended byte range and wait for the first bytes before decoding. In Lighttpd, set `server.stream-response-body = 2` inside the HTTPS listener's `$HTTP["url"] =~ "^/media/"` condition to keep buffering bounded on the Pi.

## Spotify

Select **Spotify** beside the MyFlix logo. Home shows quick picks and public playlists, albums, and songs. Move across the quick picks to update the featured title and artwork. To connect your account, select **Sign in**, scan the QR code with your phone, and approve access on Spotify.

### Search and browse

Use the centered search field in the top bar to find songs, artists, albums, playlists, and podcasts. Exact title matches appear first in one list, and each row shows its result type. Use the type selector to narrow the results.

- **Albums** open a track list. Choose a song or select **Play album** to play the whole release.
- **Artists** open popular songs and a **Discography** shelf. Select a release to see its songs, or use **More releases** to browse the next set of covers. The **Songs** list below the discography loads more tracks as you approach the bottom.
- **Podcasts** open an episode list that loads more as you approach the bottom. Select an episode to open the MyFlix fullscreen player with Spotify audio. **Back** returns focus to the selected episode.
- **Playlists** show their tracks and a **Play playlist** button when Spotify grants track-list access. When Spotify withholds the track list, MyFlix opens the player directly. Recommendations in **Made for you**, **Your favourite mixes**, and **Suggested stations** also open the player directly.

Use Up and Down to move through a list and OK to select a row. A song opens the fullscreen player with artwork, track details, a seek bar, Play/Pause, Previous, Next, and Repeat. Back returns focus to the song list. Use the plus button to save the current song to **Liked Songs** and the green check to remove it. Embedded playback can be limited to previews.

### Personal shelves

Once connected, Quick picks can include **Liked Songs**, playlists, and recently played artists. **Recently played** shows playlist and artist cards. **Made for you**, **Your favourite mixes**, and **Suggested stations** use Spotify-owned playlists returned through your library, recent activity, or playlist search. Discover Weekly and Daily Mix may appear when Spotify includes them in those results.

**Following artists** and **Your playlists** use the connected account. If prompted, reconnect to share followed artists or choose **Allow Liked Songs** and scan the QR code again. The TV session lasts up to 30 days. Signing out removes the saved Spotify credentials.

To curate Spotify Home manually, place `spotify-home.json` beside the MyFlix database. Use `quick_picks`, `recent`, `made_for_you`, `favourite_mixes`, and `suggested_stations` as keys. Each key takes a list of cards with `title`, `link`, and optional `artwork`. Use standard Spotify links. MyFlix reads the file when signed-in users open Spotify Home.

### Set up sign-in and playback

Start with the [Spotify sign-in guide](#set-up-spotify-sign-in) for your installation. For full tracks, use Spotify Premium and a browser that supports protected audio. Open `/spotify` on the same HTTPS origin as the registered redirect URI. If you paired from the HTTP address earlier, pair again on HTTPS to approve playback permissions. MyFlix sends the Spotify Web Playback SDK a short-lived access token over HTTPS and keeps the refresh token on the server. [Spotify Web Playback SDK requirements](https://developer.spotify.com/documentation/web-playback-sdk)

On the TV, open **Spotify → account name or Sign in → Widevine test** to check whether the browser can play a public encrypted sample. The test uses Shaka’s public demo stream and license server and reports the result in the MyFlix service journal. A pass establishes decryption for that sample.

For VIDAA browsers that lose Spotify audio during full playback, Raspberry Pi OS can run the Spotify receiver on the Pi and relay its audio to the fullscreen TV player. Install `chromium`, `libwidevinecdm0`, `pulseaudio`, `pulseaudio-utils`, `lame`, and `libnss3-tools`, set `SPOTIFY_PI_RELAY=1` and `SPOTIFY_LAN_CA_FILE` in `/etc/myflix.env`, and configure the HTTPS proxy to stream `/spotify/player/relay-audio/`. For lighttpd, include that prefix in the rule with `server.stream-response-body = 2`. Restart MyFlix and use the normal Spotify button on the TV. MyFlix remembers the TV’s Premium grant, starts one headless Chromium receiver alongside the bundled download engine, and keeps it ready between songs. MyFlix feeds small MP3 chunks to the TV’s native decoder through Media Source Extensions when supported. The TV can fall back to a direct MP3 stream. When a song ends, the fullscreen player continues with the next song on the current shelf or track list. Repeat replays the current song. Signing out releases the receiver.

#### Spotify relay with Docker on ARM64

The `spotify-relay` runtime includes Chromium, the Raspberry Pi Widevine package, and the audio tools. It runs the same receiver as Raspberry Pi OS. The host must allow unprivileged user namespaces for Chromium’s sandbox.

1. Deploy the stack with HTTPS first. Copy Caddy’s public `root.crt` into the MyFlix data directory as `spotify-lan-ca.crt`. The MyFlix container user needs read access to that file.

   ```sh
   docker compose cp https:/data/caddy/pki/authorities/local/root.crt ./spotify-lan-ca.crt
   chmod 644 ./spotify-lan-ca.crt
   docker compose cp ./spotify-lan-ca.crt myflix:/var/lib/myflix/spotify-lan-ca.crt
   ```

2. Generate the ARM64 seccomp profile. It starts with Docker’s default filter and allows Chromium’s user, PID, and network namespace calls.

   ```sh
   python3 deploy/spotify_seccomp.py > spotify-seccomp.json
   ```

3. Add these values to `.env` or the Portainer stack environment, then rebuild and redeploy. For Portainer, put the JSON where the Portainer Compose process can read it and set `MYFLIX_SECCOMP_PROFILE` to that path.

   ```dotenv
   MYFLIX_DOCKER_RUNTIME=spotify-relay
   MYFLIX_SECCOMP_PROFILE=./spotify-seccomp.json
   SPOTIFY_PI_RELAY=1
   ```

   The receiver connects to the stack’s shared Caddy listener through loopback and keeps the configured HTTPS callback origin for certificate validation. Open the stack’s HTTPS address on VIDAA, sign in with Spotify Premium, and open the Spotify screen to warm the receiver.

## TV compatibility

On VIDAA/Hisense TV user agents, MyFlix enables remote mode: page cursors are hidden and virtual-pointer movement does not reveal the playback overlay. A remote key or click requests fullscreen with `navigationUI: "hide"`; older WebKit fullscreen APIs are supported too. Fullscreen requests need a user gesture and can be rejected by firmware. Back and the fullscreen button still exit normally. Desktop cursor behavior is unchanged.

The built-in VIDAA Internet Browser controls its own address bar and mouse pointer. To launch MyFlix with the TV's normal app controls, install it as a tile in **My Apps**.

### Install MyFlix as a VIDAA app

1. Start MyFlix and connect the TV to the same LAN. Confirm that the TV can reach your MyFlix address, for example `http://192.168.1.116:8090`. For Spotify, use your trusted LAN HTTPS address. [Spotify HTTPS setup](#set-up-spotify-sign-in)
2. On the TV, open **Internet Browser** and enter `hisense://debug` in the address bar. In the installation form, set **App Name** to `MyFlix` and **App URL** to your MyFlix address. Select **1080** if the form has a **Resolution** field. You can leave the artwork fields blank.
3. Select **Install** and wait for **Installation COMPLETED!**. Press **Home**, open **My Apps**, and launch **MyFlix** from its new tile. [Microimpuls VIDAA installation guide](https://microimpuls.com/en/docs/smarty/extra/hisense-vidaa-debug-guide)

The installed tile launched without the browser tab bar or mouse pointer on a **Hisense 58A7140F** with the **MSD6886EUU4** chipset and **P0220** firmware. [HackTv MyFlix installation record](https://github.com/cmunaro/HackTv/blob/HEAD/P0220-custom-app/PROVEN-P0220-MYFLIX.md)

#### If the debug page is unavailable

HackTv contains modified firmware and notes about enabling the debug tools on the **Hisense 58A7140F**. Owners of the same model can use the notes as a reference or follow the project's flashing instructions for an image documented for their exact hardware and firmware variant. Flashing can render the TV unusable. The firmware is provided as is, without warranty. Anyone flashing it does so at their own risk, and the project author assumes no responsibility for damage or data loss. [HackTv firmware and recovery notes](https://github.com/cmunaro/HackTv)

### Media playback

The UI uses plain HTML/CSS, ES5 JavaScript, and native HTML5 video, consistent with the [VIDAA web app platform](https://www.vidaa.com/wp-content/uploads/2020/12/WebApp_Development_Guide_for_VIDAA.pdf). Start with **MP4, H.264 video, AAC audio**, ideally 720p/1080p. Container/codec support varies by TV model and firmware; recognizing an MKV in the library does not guarantee the browser can decode it. Native player errors are shown in the UI. No DRM handling, server transcoding, automatic codec conversion, or external subtitle file selection is included. Native audio/subtitle switching depends on the tracks exposed by each TV/browser; physical VIDAA track switching still needs device validation. Convert incompatible media elsewhere; real-time transcoding is unsuitable for this target.

Verify remote keys, fullscreen, audio, seek, and resume on your TV. The installation record above covers launching the tile and the absence of the browser pointer. Raspberry Pi deployment still needs hardware validation.

For MKV/WebM files whose seek index is referenced only by a second Matroska seek header, MyFlix exposes that index in the first header during delivery. This lets Firefox request unbuffered positions directly. Library files, media offsets, and encoded audio/video remain unchanged; no conversion or extra tool is required.

## TV controls and episode transitions

The home page opens at the top with the featured **Play** or **Resume** button selected. Series pages retain the last selected episode when you return.

On desktop, hover a thumbnail shelf to reveal arrows that move one page of titles at a time. The arrows also support keyboard focus. During desktop playback, double-click the video to enter or exit fullscreen. Move the mouse to reveal the controls, then click the progress bar or drag the seek handle. If you seek beyond the buffered range, the browser requests that part of the file immediately and shows **Loading** until the frame is ready. Paused playback stays paused after seeking.

| Input | Action |
| --- | --- |
| Arrow keys / D-pad | Move through shelves, episodes, and controls |
| OK / Enter | Select or toggle playback when the video has focus |
| Left / Right with video focused | Seek backward / forward 10 seconds |
| Up / Down during playback | Access player controls |
| Back during playback | Close the track chooser, exit fullscreen, dismiss controls, then return to the library as applicable |
| OK / Back in an admin field | Start / finish editing |

Playback controls hide after three idle seconds while playing, even if a button had focus. Pausing keeps them visible. On desktop, hovering over the progress bar previews the timestamp at the pointer. The next-episode prompt appears near the end. MyFlix automatically starts the next available episode at completion. Partially watched titles show a red progress bar on their thumbnails, and watched titles show a full bar. **Continue watching** adds resume badges. A series in **Continue watching** stays out of **Not watched**.

### Automatic credits detection

MyFlix automatically checks episode endings using text presence. A low-priority worker extracts a frame one minute before the end and checks for letter-sized shapes using adaptive contrast; a single line of names counts, including gold or dim lettering and dark text on a light background. If text is present, it searches earlier, starting 30 seconds back and expanding that distance until it finds a frame without text. If absent, it searches closer to the end. Once it brackets a transition from no text to text, it bisects until the interval is at most three seconds wide and uses the later edge as the timestamp. There is no word recognition, language requirement, extra confirmation frame, or three-minute search cutoff. Only individual frames are extracted, and credits over animation are supported.

Results, including inconclusive results, are cached in SQLite and invalidated when the file's path, size, modification time or detector version changes. For new downloads, detection is part of final processing: MyFlix analyzes the hidden completed copy and commits its final-path timestamp before publishing the video. The job remains in **Processing** and retains its job and processing slots until publication finishes. Films skip episode-credits analysis. A single analysis lock also covers background backfill of existing files, where recently played episodes take priority. Scanning reuses the precomputed timestamp without another analysis. No frames leave the Pi and original videos are never modified. Seek speed and video encoding affect analysis time. The timestamp is loaded when opening or advancing to an episode. Missing tools, failed extraction, or inability to bracket a text transition retain the final-30-seconds prompt (final 10% for short videos). Inconclusive detection is logged and does not fail a valid download. Automatic advancement still waits for the file to finish, preserving any extra scenes during credits.

Detection uses Pillow and installed FFmpeg/FFprobe executables or the bundled engine's downloaded tools. No OCR engine, API keys or extra service are needed. Bisection assumes text remains present after credits begin. Subtitles, signs, gaps between credits cards and extra scenes can break that assumption; the three-second interval is a sampling tolerance, not a guaranteed error relative to the true credits start. Stylized text can also be missed by the image check.

## Data and storage

Local runs store state under `./data` by default. Set `MYFLIX_DATA` to use another location. `MYFLIX_HOST` and `MYFLIX_PORT` control the listening address and port, defaulting to `0.0.0.0:8090`.

SQLite stores catalog edits, settings, series download sources, exclusions, and household watch history. Completed media is copied into the library folder chosen in admin as independent files, without hard links or symbolic links to staging. Successful downloads are published atomically; existing videos are never overwritten. Staging originals remain and can continue to occupy disk space.

On Linux, library drives using exFAT are supported through an atomic no-replace rename after copying the completed file. Local macOS runs use the native exclusive rename for the same no-overwrite guarantee. The library drive must be mounted read/write. If it becomes read-only, check the filesystem and mount before retrying publication; completed downloads remain in staging.

## Tests and backup

```sh
mise run test
mise run test-tv
```

Deployment orchestration can be checked without root or a systemd host using `mise exec -- python -m unittest discover -s tests -p test_deployment.py -v`. These tests mock OS commands and cover release switching, preparation failures, startup rollback, preserved configuration, and update guards.

Run setup first for the full suite. Tests include starting the actual bundled engine with an automatically generated secret, querying providers/status/queue, verifying duplicate-instance protection and shutdown, preserving configuration, and publishing to the latest UI-selected folder. Other tests cover import, inferred episode ordering, HTTP ranges, progress/resume, watched transitions, rescans, missing media, folder changes, series/artwork access, password-free admin access, CSRF, input validation, symlink confinement, atomic hook publication, and HTTP integration for provider search, seasons, downloads, queue/status, and cancellation.

The optional `test-tv` task pins Node only for the development test; the service requires no Node runtime. It exercises admin input navigation, queue focus restoration, download mutation guards, remote shelf navigation, off-screen selection, shorter shelves, restored browsing focus, player auto-hide with focused buttons, hidden-control tab order, remote media keys, pointer/remote seek buttons, cached metadata, fullscreen, resume saves, next-episode prompts, manual/automatic episode transitions, failed transitions, final episodes, blocked autoplay, native audio/subtitle selection, subtitle Off, dynamic track changes, failed switches, track-menu focus and idle hiding with small DOM fixtures. It does not replace visual/browser or physical TV testing.

Back up media separately. For a consistent SQLite backup, stop MyFlix and copy the entire data directory (including any `-wal` and `-shm` files), then restart. Restore it only while stopped. The data directory contains provider login files and internal secrets as well as catalog/settings/history; keep backups private. Before upgrading, back it up, restart the service after the backup, then run `./update.sh` from your clone; deployment handles tool pins, setup, and the service restart. This initial schema is version 1; future incompatible changes require an explicit migration.
