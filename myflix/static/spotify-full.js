/* Spotify Web Playback SDK runs only on the trusted HTTPS player origin. */
(function () {
  window.MyFlixSpotifyFull = function (tokenUrl, onState, onStatus, unavailable, report, receiver) {
    if (!window.isSecureContext || !window.fetch || !navigator.requestMediaKeySystemAccess) { return null; }
    var csrf = document.querySelector('meta[name=csrf-token]').getAttribute('content');
    var player;
    var device;
    var pending;
    var pendingPosition;
    var command = 0;
    var starting = false;
    var pauseAfterStart = false;
    var stopped = false;
    var connectTimer;
    var monitoring = false;
    var interrupted = false;
    var sampleStarted = 0;
    var sampleGeneration = 0;
    var stateVersion = 0;
    var lastState;
    var lastAdvance = 0;
    var recovered = false;
    var recovering = false;
    var expectedTrack = '';
    var replacingTrack;
    var diagnostics = /(?:^|[?&])diagnose=1(?:&|$)/.test(window.location.search);
    var logErrors = diagnostics || /\bVIDAA\b/i.test(navigator.userAgent);
    var diagnosticsUrl = tokenUrl.replace(/\/token$/, '/diagnostics');
    var trace;
    var traceStart;
    var traceTimer;

    function record(event, state) {
      if (report && /^(?:device-ready|device-disconnected|start-http-|error-|recovery-seek|interrupted)/.test(event)) { report('sdk-' + event); }
      if (!trace || trace.length >= 24) { return; }
      var line = (Date.now() - traceStart) + ' ' + event;
      if (state) {
        var track = state.track_window && state.track_window.current_track;
        line += ' ' + (state.paused ? 'paused' : 'playing') + ','
          + (typeof state.position === 'number' ? Math.floor(state.position) : -1) + ','
          + (typeof state.duration === 'number' ? Math.floor(state.duration) : -1) + ','
          + (state.loading === true ? 'loading' : 'ready') + ','
          + (!track || !track.uri ? 'no-track' : expectedTrack && track.uri !== expectedTrack ? 'other-track' : 'track');
      }
      trace.push(line);
    }

    function flushTrace() {
      if (!trace || !trace.length) { return; }
      var events = trace;
      trace = null;
      var headers = {'Content-Type': 'application/json', 'X-CSRF-Token': csrf};
      if (receiver) { headers['X-Spotify-Receiver'] = receiver; }
      window.fetch(diagnosticsUrl, {
        method: 'POST', credentials: 'same-origin',
        headers: headers,
        body: JSON.stringify(events)
      }).catch(function () {});
    }

    function logSDKError(event, error) {
      if (!logErrors) { return; }
      var seen = [];
      var body;
      try {
        body = JSON.stringify({sdk_event: event, error: error === undefined ? null : error}, function (key, value) {
          if (/authorization|cookie|password|token|secret|credential/i.test(key)) { return '[Redacted]'; }
          if (typeof value === 'string') {
            return value.replace(/\bBearer\s+[^\s,;"']+/gi, 'Bearer [Redacted]')
              .replace(/([?&](?:access_token|refresh_token|client_secret|code)=)[^&\s]+/gi, '$1[Redacted]');
          }
          if (!value || typeof value !== 'object') { return value; }
          if (seen.indexOf(value) !== -1) { return '[Repeated reference]'; }
          seen.push(value);
          if (Array.isArray(value)) { return value; }
          var fields = Object.create(null);
          Object.getOwnPropertyNames(value).forEach(function (name) {
            var property = Object.getOwnPropertyDescriptor(value, name);
            if ('value' in property) { fields[name] = property.value; }
            else if (name === 'stack' && value instanceof Error) { fields[name] = value.stack; }
            else { fields[name] = '[Accessor]'; }
          });
          if (value instanceof Error && !('name' in fields)) { fields.name = value.name; }
          return fields;
        });
        if (body.length > 5000) {
          body = JSON.stringify({sdk_event: event, error: {truncated: true, snapshot: body.slice(0, 2000)}});
        }
      } catch (failure) {
        body = JSON.stringify({sdk_event: event, error: {serialization_failed: true}});
      }
      try {
        var request = new XMLHttpRequest();
        request.open('POST', diagnosticsUrl);
        request.setRequestHeader('Content-Type', 'application/json');
        request.setRequestHeader('X-CSRF-Token', csrf);
        request.send(body);
      } catch (failure) { /* Diagnostics must not interrupt playback. */ }
    }

    function startTrace(event) {
      if (!diagnostics && !receiver) { return; }
      window.clearTimeout(traceTimer);
      flushTrace();
      trace = [];
      traceStart = Date.now();
      record(event);
      traceTimer = window.setTimeout(flushTrace, 18000);
    }

    function token() {
      var headers = {'X-CSRF-Token': csrf};
      if (receiver) { headers['X-Spotify-Receiver'] = receiver; }
      return window.fetch(tokenUrl, {
        method: 'POST', credentials: 'same-origin', headers: headers
      }).then(function (response) {
        if (!response.ok) { throw new Error('Reconnect Spotify to enable Premium playback.'); }
        return response.json();
      }).then(function (data) { return data.access_token; });
    }

    function stop(message) {
      if (stopped) { return; }
      stopped = true;
      window.clearInterval(monitorTimer);
      window.clearTimeout(connectTimer);
      command += 1;
      if (player) { player.disconnect(); }
      unavailable(message);
    }

    function monitor() {
      monitoring = true;
      interrupted = false;
      sampleStarted = 0;
      sampleGeneration += 1;
      lastAdvance = Date.now();
      recovered = false;
      recovering = false;
    }

    function interrupt(message) {
      monitoring = false;
      interrupted = true;
      sampleStarted = 0;
      sampleGeneration += 1;
      record('interrupted', lastState);
      onStatus(message, true, lastState);
    }

    function checkPlayback(state) {
      if (!state) { return; }
      var track = state.track_window && state.track_window.current_track;
      if (!lastState && expectedTrack && track && track.uri === replacingTrack && track.uri !== expectedTrack &&
          Date.now() - lastAdvance < 2000) { return; }
      var previous = lastState;
      lastState = state;
      var priorTrack = previous && previous.track_window && previous.track_window.current_track;
      var now = Date.now();
      if (!previous || state.paused || previous.paused || !track || !priorTrack || priorTrack.uri !== track.uri ||
          Math.abs(state.position - previous.position) >= 250) {
        lastAdvance = now;
        if (recovering) {
          recovering = false;
          if (!state.paused) { onStatus(''); }
        }
      }
      onState(state, recovering);
      if (state.paused || !track || typeof state.position !== 'number' || typeof state.duration !== 'number' ||
          state.position >= state.duration - 1500 || now - lastAdvance < 5000) { return; }
      if (recovered) {
        interrupt('Spotify audio stalled. Press Play to retry.');
        return;
      }
      recovered = true;
      recovering = true;
      lastAdvance = now;
      record('recovery-seek', state);
      onStatus('Restoring Spotify audio…', false, state);
      var generation = sampleGeneration;
      player.seek(state.position).catch(function () {
        if (sampleGeneration === generation && monitoring) { interrupt('Spotify audio stalled. Press Play to retry.'); }
      });
    }

    function samplePlayback() {
      if (!monitoring || !device || starting || pending || !player.getCurrentState) { return; }
      if (sampleStarted) {
        if (Date.now() - sampleStarted > 6000) { interrupt('Spotify stopped reporting playback. Press Play to retry.'); }
        return;
      }
      sampleStarted = Date.now();
      var generation = sampleGeneration;
      var events = stateVersion;
      player.getCurrentState().then(function (state) {
        if (generation !== sampleGeneration) { return; }
        sampleStarted = 0;
        record(state ? 'poll' : 'poll-null', state);
        if (events !== stateVersion) { return; }
        if (state) { checkPlayback(state); }
        else if (Date.now() - lastAdvance >= 5000) { interrupt('Spotify is no longer playing here. Press Play to retry.'); }
      }).catch(function () {
        record('poll-error');
        if (generation === sampleGeneration) { interrupt('Spotify stopped reporting playback. Press Play to retry.'); }
      });
    }

    var monitorTimer = window.setInterval(samplePlayback, 2000);

    function remote(access, action, options, body) {
      var query = '?device_id=' + encodeURIComponent(device) + options;
      return window.fetch('https://api.spotify.com/v1/me/player/' + action + query, {
        method: 'PUT',
        headers: {'Authorization': 'Bearer ' + access, 'Content-Type': 'application/json'},
        body: body && JSON.stringify(body)
      });
    }

    function pause() {
      if (device) { return player.pause().catch(function () { onStatus('Spotify couldn’t pause playback.'); }); }
    }

    function playPending() {
      if (stopped || starting || !device || !pending) { return; }
      var uri = pending;
      var position = pendingPosition;
      var generation = ++command;
      pending = '';
      starting = true;
      var body = uri.indexOf('spotify:track:') === 0 ? {uris: [uri]} : {context_uri: uri};
      if (typeof position === 'number' && position > 0) { body.position_ms = position; }
      token().then(function (access) {
        if (generation !== command) { return; }
        record('start-request');
        return remote(access, 'play', '', body).then(function (response) {
          record('start-http-' + response.status);
          if (!response.ok) { throw new Error('Spotify couldn’t start full playback. Press Play to retry.'); }
        });
      }).then(function () {
        starting = false;
        if (pauseAfterStart) {
          pauseAfterStart = false;
          pause();
        }
        playPending();
        samplePlayback();
      }, function (error) {
        starting = false;
        pauseAfterStart = false;
        if (generation === command) {
          onStatus(error.message);
          pending = uri;
          pendingPosition = position;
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
        record('device-ready');
        playPending();
      });
      player.addListener('not_ready', function () {
        record('device-disconnected');
        device = '';
        if (monitoring) { interrupt('Spotify disconnected from this browser. Press Play to retry.'); }
      });
      player.addListener('player_state_changed', function (state) {
        if (!trace || trace.length < 14) { record(state ? 'event' : 'event-null', state); }
        if (stopped || interrupted || !state) { return; }
        stateVersion += 1;
        if (starting || pending) { return; }
        if (monitoring) { checkPlayback(state); }
        else { onState(state); }
      });
      player.addListener('initialization_error', function (error) {
        logSDKError('initialization_error', error);
        record('error-initialization');
        stop('Protected Spotify audio is unavailable in this browser.');
      });
      player.addListener('authentication_error', function (error) {
        logSDKError('authentication_error', error);
        record('error-authentication');
        stop('Reconnect Spotify to enable Premium playback.');
      });
      player.addListener('account_error', function (error) {
        logSDKError('account_error', error);
        record('error-account');
        stop('Spotify requires Premium for full playback.');
      });
      player.addListener('playback_error', function (error) {
        logSDKError('playback_error', error);
        var message = error && error.message || '';
        record(/widevine|drm|license|encrypt/i.test(message) ? 'error-protected-audio' :
          /network|connect/i.test(message) ? 'error-network' : 'error-playback');
        if (monitoring) {
          // The SDK can still report advancing playback after this generic error.
          // Keep the controls in sync and let polling detect and recover a stall.
          samplePlayback();
        }
      });
      player.addListener('autoplay_failed', function (error) {
        logSDKError('autoplay_failed', error);
        record('error-autoplay');
        if (monitoring) { interrupt('Press Play to start full playback.'); }
      });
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
      play: function (uri, position) {
        startTrace(device ? 'select-ready' : 'select-connecting');
        expectedTrack = uri.indexOf('spotify:track:') === 0 ? uri : '';
        replacingTrack = lastState && lastState.track_window && lastState.track_window.current_track;
        replacingTrack = replacingTrack && replacingTrack.uri;
        lastState = null;
        monitor();
        command += 1;
        pauseAfterStart = false;
        pending = uri;
        pendingPosition = position;
        activate();
        onStatus(device ? 'Starting full playback…' : 'Connecting to Spotify…');
        playPending();
      },
      resume: function (milliseconds) {
        startTrace('resume');
        var retry = interrupted;
        monitor();
        pauseAfterStart = false;
        activate();
        if (pending) { playPending(); }
        else if (device) {
          var resume = function () { return player.resume(); };
          var offset = typeof milliseconds === 'number' ? milliseconds : retry && lastState ? lastState.position : null;
          var operation = offset !== null ? player.seek(offset).then(resume) : resume();
          operation.catch(function () { interrupt('Spotify couldn’t resume playback.'); });
        } else {
          interrupt('Spotify is disconnected. Reload Spotify to reconnect.');
        }
      },
      pause: function () {
        record('pause');
        flushTrace();
        monitoring = false;
        sampleStarted = 0;
        sampleGeneration += 1;
        command += 1;
        pending = '';
        pauseAfterStart = starting;
        return pause();
      },
      seek: function (milliseconds) {
        lastAdvance = Date.now();
        if (device) { player.seek(milliseconds).catch(function () { onStatus('Spotify couldn’t seek.'); }); }
      },
      skip: function (direction) {
        if (!device) { return; }
        lastState = null;
        monitor();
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
