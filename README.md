<h1 align="center">MyFlix</h1>

<p align="center"><strong>Your own streaming app, on your own server, built for the TV remote.</strong></p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="docs/guide.md">Guide</a> ·
  <a href="docs/guide.md#spotify-sign-in">Spotify setup</a>
</p>

![MyFlix Home with a featured series and the Continue watching shelf](res/home.png)

<table>
  <tr>
    <td width="50%"><img src="res/manage_download.png" alt="Downloads with provider search and the queue"></td>
    <td width="50%"><img src="res/spotify.webp" alt="Spotify Home inside MyFlix"></td>
  </tr>
  <tr>
    <td><strong>Downloads</strong><br>Find a title, pick episodes, done.</td>
    <td><strong>Spotify</strong><br>Music and podcasts on the big screen.</td>
  </tr>
</table>

- **Feels like a streaming app.** Shelves, fullscreen backdrops, and D-pad navigation.
- **Picks up where you left off.** Progress syncs across devices, and the next episode starts on its own.
- **Fills itself.** Download films and series from Admin, or follow a show and get new episodes automatically.
- **Finds what's next.** Trending shelves with trailer previews.
- **Plays Spotify.** Sign in once with a QR code.

One lightweight service runs it all: the TV app, Admin, and the bundled VibraVid download engine. No transcoding; the TV plays the files itself.

## Quick start

**Docker**

```sh
docker compose up
```

**Raspberry Pi** (64-bit Raspberry Pi OS)

```sh
git clone https://github.com/cmunaro/MyFlix.git && cd MyFlix && ./install.sh
```

Then open `http://<server-LAN-IP>:8090` on the TV and `/admin` on your phone to choose a library folder and add videos.

Using Portainer or running from source? See the [guide](docs/guide.md#install).

> Admin has no password. Keep MyFlix on your home network.

## Contribute

```sh
mise run setup && mise run test && mise run test-tv
```

Read [AGENTS.md](AGENTS.md) first. Bug reports: include the TV model, firmware, and steps to reproduce.

## Credits

Downloads are powered by [VibraVid](https://github.com/AstraeLabs/VibraVid) (GPL-3.0-or-later), bundled and kept up to date automatically.
