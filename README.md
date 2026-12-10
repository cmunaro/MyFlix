<h1 align="center">MyFlix</h1>

<p align="center"><strong>Your home media library, built for the TV remote.</strong></p>

<p align="center">
  Browse films and series, pick up where you left off, and play music or podcasts from Spotify.
  MyFlix runs as one service on a Raspberry Pi.
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#inside-myflix">Screenshots</a> ·
  <a href="docs/guide.md#set-up-spotify-sign-in">Spotify setup</a> ·
  <a href="docs/guide.md">Operating guide</a>
</p>

![MyFlix TV Home with a featured series and the Continue watching shelf](res/home.png)

## Inside MyFlix

<table>
  <tr>
    <td width="50%"><a href="res/manage_download.png"><img src="res/manage_download.png" alt="MyFlix Downloads screen with provider search and the download queue"></a></td>
    <td width="50%"><a href="res/spotify.webp"><img src="res/spotify.webp" alt="Spotify Home inside MyFlix with a centered search field, Quick picks, and playlist covers"></a></td>
  </tr>
  <tr>
    <td><strong>Downloads</strong><br>Find a title, choose episodes, and follow the queue from your browser.</td>
    <td><strong>Spotify</strong><br>Search music and podcasts from the TV using your Spotify account.</td>
  </tr>
</table>

- **Watch from the sofa.** Use the D-pad to move through shelves and seasons. The fullscreen player hides its controls while you watch.
- **Resume across devices.** MyFlix saves household watch progress, shows unfinished titles in **Continue watching**, and starts the next available episode in the same player.
- **Keep the library current.** Import your own files or queue downloads from Admin. **Only new episodes** follows a series from its current listing, and MyFlix adds completed downloads to your chosen library.
- **Discover what’s next.** Browse SIMKL and StreamingCommunity shelves with fullscreen backdrop artwork up to 1080p where available and YouTube trailer previews when the browser permits playback.

The Pi serves the library, Admin, and the bundled VibraVid download engine. SQLite keeps catalog data and watch progress, and the TV decodes the video.

## Quick start

On **64-bit Raspberry Pi OS**, run the installer from a clean checkout with Git, sudo, and network access.

```sh
git clone https://github.com/cmunaro/MyFlix.git
cd MyFlix
./install.sh
```

1. On the TV, open `http://<server-LAN-IP>:8090` in the browser and bookmark it. Replace `<server-LAN-IP>` with your Pi’s local address.
2. On a device on the same network, open `http://<server-LAN-IP>:8090/admin`. Under **Settings**, choose `/srv/media/library` or your configured media mount.
3. Copy completed videos into the library, or find a title under **Downloads**. Use **Library → Scan** to import local files now, or wait for the background scan.

**Use a trusted home network.** Admin is password-free. For remote access, use a VPN or an authenticated TLS reverse proxy. [Service setup and security](docs/guide.md#raspberry-pi-service)

### Run with Docker Compose

Run this from the project directory.

```sh
docker compose up
```

The startup log shows the HTTPS URL. By default, open `https://127.0.0.1:8443` on the Docker host after trusting the generated local CA. For TV playback over HTTP, open `http://<server-LAN-IP>:8090`. Docker creates the data and TLS volumes automatically. If you already built an older Compose image, run `docker compose up --build` once to refresh it. [LAN HTTPS, Spotify sign-in, and media drives](docs/guide.md#docker-compose)

To use your own folders, set `MYFLIX_DATA_DIR` and `MYFLIX_VIDEO_DIR` in the Portainer stack or in Compose's `.env`. [Storage directory setup](docs/guide.md#storage-directories-in-portainer)

For Portainer Community or Business Edition, deploy directly from Git on a Docker Standalone environment. [Portainer installation](docs/guide.md#install-with-portainer)

<details>
<summary><strong>Run from source with mise</strong></summary>

Install mise and Caddy, then run these commands from the project root. [mise installation](https://mise.jdx.dev/) · [Caddy installation](https://caddyserver.com/docs/install)

```sh
git clone https://github.com/cmunaro/MyFlix.git
cd MyFlix
mise trust
mise install
mise run setup
mise run dev
```

Open `https://127.0.0.1:8443` after trusting the local CA, or use `http://localhost:8090` for HTTP. Set `MYFLIX_HTTPS_HOST` in `.env` to use your LAN address for HTTPS. Setup fetches the pinned VibraVid source and installs the locked Python dependencies. [Local setup](docs/guide.md#run-locally)

</details>

## Spotify

Spotify QR sign-in requires a Spotify Client ID and a trusted HTTPS callback that your phone can reach on the LAN. The setup guide covers Portainer, Docker Compose, Raspberry Pi, and source installs. [Set up Spotify sign-in](docs/guide.md#set-up-spotify-sign-in)

Select the green Spotify icon beside the MyFlix logo. When QR sign-in is configured, select **Sign in** and scan the code with your phone. The centered search field puts songs, artists, albums, playlists, and podcasts in one ranked list. Use the result-type selector to narrow a search.

- **Open an album** to see its track list, then select a song or use **Play album**.
- **Open a podcast** to browse episodes. More load as you approach the bottom, and the selected episode plays inside MyFlix.
- **Open a Daily Mix** to play and skip tracks. Spotify can withhold the full song list for these personalized playlists.

The operating guide covers personal shelves, browser playback, and the optional Pi audio relay for VIDAA. [Spotify playback](docs/guide.md#spotify)

## More about MyFlix

| I want to… | Read |
| --- | --- |
| Set up a media drive, update MyFlix, or configure HTTPS | [Raspberry Pi service](docs/guide.md#raspberry-pi-service) |
| Run MyFlix in a container | [Docker Compose](docs/guide.md#docker-compose) |
| Manage the catalog, download notices, and queue | [Manage your collection](docs/guide.md#manage-your-collection) |
| Follow a series or download individual episodes | [Series downloads and watch history](docs/guide.md#series-downloads-and-watch-history) |
| Check TV controls, codec support, and playback behavior | [TV compatibility](docs/guide.md#tv-compatibility) · [TV controls](docs/guide.md#tv-controls-and-episode-transitions) |
| Launch MyFlix from VIDAA My Apps without the browser cursor | [Install MyFlix as a VIDAA app](docs/guide.md#install-myflix-as-a-vidaa-app) |
| Back up the library catalog and run the test suites | [Tests and backup](docs/guide.md#tests-and-backup) |

## Contribute

Read the contributor instructions before making changes. MyFlix uses native browser playback, visible remote focus, and ES5-compatible JavaScript for the TV. [Contributor instructions](AGENTS.md)

```sh
mise run setup
mise run test
mise run test-tv
```

For bug reports, include the server OS, TV model and firmware, and steps to reproduce. For playback issues, include the container and audio/video codecs. Remove credentials and internal tokens before sharing logs.

## Credits

MyFlix bundles a pinned VibraVid release and automatically applies compatible stable releases when downloads are idle. VibraVid retains its upstream **GPL-3.0-or-later** license. [VibraVid updates](docs/guide.md#vibravid-integration) · [VibraVid](https://github.com/AstraeLabs/VibraVid)
