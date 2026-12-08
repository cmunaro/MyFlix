/* Spotify Web Playback SDK runs only on the trusted HTTPS player origin. */
(function () {
  window.MyFlixSpotifyFull = function (tokenUrl, onState, onStatus, unavailable) {
    if (!window.isSecureContext || !window.fetch || !navigator.requestMediaKeySystemAccess) { return null; }
    var csrf = document.querySelector('meta[name=csrf-token]').getAttribute('content');
    var player;
    var device;
    var pending;
    var command = 0;
    var starting = false;
    var pauseAfterStart = false;
    var stopped = false;
    var connectTimer;

    function token() {
      return window.fetch(tokenUrl, {
        method: 'POST', credentials: 'same-origin', headers: {'X-CSRF-Token': csrf}
      }).then(function (response) {
        if (!response.ok) { throw new Error('Reconnect Spotify to enable Premium playback.'); }
        return response.json();
      }).then(function (data) { return data.access_token; });
    }

    function stop(message) {
      if (stopped) { return; }
      stopped = true;
      window.clearTimeout(connectTimer);
      command += 1;
      if (player) { player.disconnect(); }
      unavailable(message);
    }

    function remote(access, action, options, body) {
      var query = '?device_id=' + encodeURIComponent(device) + options;
      return window.fetch('https://api.spotify.com/v1/me/player/' + action + query, {
        method: 'PUT',
        headers: {'Authorization': 'Bearer ' + access, 'Content-Type': 'application/json'},
        body: body && JSON.stringify(body)
      });
    }

    function pause() {
      if (device) { player.pause().catch(function () { onStatus('Spotify couldn’t pause playback.'); }); }
    }

    function playPending() {
      if (stopped || starting || !device || !pending) { return; }
      var uri = pending;
      var generation = ++command;
      pending = '';
      starting = true;
      var body = uri.indexOf('spotify:track:') === 0 ? {uris: [uri]} : {context_uri: uri};
      token().then(function (access) {
        if (generation !== command) { return; }
        return remote(access, 'play', '', body).then(function (response) {
          if (!response.ok) { throw new Error('Spotify couldn’t start full playback. Press Play to retry.'); }
        });
      }).then(function () {
        starting = false;
        if (pauseAfterStart) {
          pauseAfterStart = false;
          pause();
        }
        playPending();
      }, function (error) {
        starting = false;
        pauseAfterStart = false;
        if (generation === command) {
          onStatus(error.message);
          pending = uri;
        } else {
          playPending();
        }
      });
    }

    window.onSpotifyWebPlaybackSDKReady = function () {
      if (stopped) { return; }
      player = new window.Spotify.Player({
        name: 'MyFlix',
        getOAuthToken: function (callback) {
          token().then(callback).catch(function (error) { stop(error.message); });
        }
      });
      player.addListener('ready', function (event) {
        if (stopped) { return; }
        window.clearTimeout(connectTimer);
        device = event.device_id;
        playPending();
      });
      player.addListener('not_ready', function () {
        device = '';
        onStatus('Spotify disconnected from this browser.');
      });
      player.addListener('player_state_changed', function (state) {
        if (!stopped && state) { onState(state); }
      });
      player.addListener('initialization_error', function () { stop('Protected Spotify audio is unavailable in this browser.'); });
      player.addListener('authentication_error', function () { stop('Reconnect Spotify to enable Premium playback.'); });
      player.addListener('account_error', function () { stop('Spotify requires Premium for full playback.'); });
      player.addListener('playback_error', function () { onStatus('Spotify reported a full playback error.'); });
      player.addListener('autoplay_failed', function () { onStatus('Press Play to start full playback.'); });
      player.connect().then(function (connected) {
        if (!connected) { stop('Spotify couldn’t connect to this browser.'); }
      }).catch(function () { stop('Spotify couldn’t connect to this browser.'); });
    };

    var script = document.createElement('script');
    script.src = 'https://sdk.scdn.co/spotify-player.js';
    script.async = true;
    script.onerror = function () { stop('Spotify’s full player couldn’t load.'); };
    connectTimer = window.setTimeout(function () { stop('Spotify’s full player did not connect.'); }, 20000);
    document.head.appendChild(script);

    function activate() {
      if (player && player.activateElement) {
        player.activateElement().catch(function () { onStatus('Press Play to start full playback.'); });
      }
    }

    return {
      play: function (uri) {
        command += 1;
        pauseAfterStart = false;
        pending = uri;
        activate();
        onStatus(device ? 'Starting full playback…' : 'Connecting to Spotify…');
        playPending();
      },
      resume: function () {
        pauseAfterStart = false;
        activate();
        if (pending) { playPending(); }
        else if (device) { player.resume().catch(function () { onStatus('Spotify couldn’t resume playback.'); }); }
      },
      pause: function () {
        command += 1;
        pending = '';
        pauseAfterStart = starting;
        pause();
      },
      seek: function (milliseconds) {
        if (device) { player.seek(milliseconds).catch(function () { onStatus('Spotify couldn’t seek.'); }); }
      },
      skip: function (direction) {
        if (!device) { return; }
        var action = direction < 0 ? player.previousTrack() : player.nextTrack();
        action.catch(function () { onStatus('Spotify couldn’t skip this track.'); });
      },
      repeat: function (enabled, complete) {
        if (!device) { complete(false); return; }
        token().then(function (access) {
          return remote(access, 'repeat', '&state=' + (enabled ? 'track' : 'off'));
        }).then(function (response) { complete(response.ok); }).catch(function () { complete(false); });
      }
    };
  };
}());
