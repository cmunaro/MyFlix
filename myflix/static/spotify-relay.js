(function () {
  window.MyFlixSpotifyRelay = function (controlUrl, onState, onStatus) {
    var screen = document.getElementById('spotify-player-screen');
    var audio = document.getElementById('spotify-relay-audio');
    var audioUrl = screen.getAttribute('data-relay-audio');
    var csrf = document.querySelector('meta[name=csrf-token]').getAttribute('content');
    var epoch = 0;
    var active = false;
    var playing = false;
    var audible = false;
    var established = false;
    var lastState;
    var playhead = 0;
    var offset = 0;
    var startedAt = 0;
    var trackUri;
    var uri;
    var queue = [];
    var sending = false;
    var pcmActive = false;
    var pcm = window.MyFlixSpotifyPCM && window.MyFlixSpotifyPCM(audioStarted, audioWaiting, pcmFailure);

    function stopAudio() {
      audible = false;
      pcmActive = false;
      if (pcm) { pcm.stop(); }
      audio.pause();
      audio.removeAttribute('src');
      audio.load();
    }

    function clock() { return pcmActive ? pcm.time() : audio.currentTime; }

    function position() {
      var seconds = clock();
      if (!playing || (!pcmActive && !audio.getAttribute('src')) || !isFinite(seconds)) { return playhead; }
      var current = offset + Math.max(0, seconds * 1000 - startedAt);
      if (lastState && lastState.repeat_mode === 2 && lastState.duration > 0 && current >= lastState.duration) {
        startedAt += lastState.duration - offset;
        offset = playhead = 0;
        current = Math.max(0, seconds * 1000 - startedAt);
      }
      playhead = Math.max(playhead, current);
      return playhead;
    }

    function resetPosition(milliseconds, clock) {
      offset = playhead = milliseconds;
      startedAt = clock || 0;
    }

    function request(method, value, callback) {
      var xhr = new XMLHttpRequest();
      xhr.open(method, controlUrl);
      xhr.timeout = 12000;
      if (value) {
        xhr.setRequestHeader('Content-Type', 'application/json');
        xhr.setRequestHeader('X-CSRF-Token', csrf);
      }
      xhr.onloadend = function () { callback(xhr); };
      xhr.send(value ? JSON.stringify(value) : null);
    }

    function dispatch() {
      if (sending || !queue.length) { return; }
      sending = true;
      var item = queue.shift();
      request('POST', item.command, function (xhr) {
        sending = false;
        var success = xhr.status === 204;
        if (success && item.command.action === 'play' && active) { established = true; }
        if (item.complete) { item.complete(success); }
        if (!success && item.command.action !== 'repeat' && item.command.epoch === epoch && active) {
          playing = false;
          stopAudio();
          var message = 'The Pi couldn’t start Spotify. Press Play to retry.';
          if (xhr.status === 409) { message = 'The Pi Spotify player is busy. Press Play to retry.'; }
          if (xhr.status === 401 || xhr.status === 403) { message = 'Reopen Spotify to refresh this TV’s session.'; }
          onStatus(message, true, lastState);
          established = false;
        }
        dispatch();
      });
    }

    function send(action, value, complete, needAudio) {
      var command = {action: action, value: value, epoch: epoch, audio: needAudio === true};
      if (action === 'resume') { command.resume_uri = trackUri || uri; }
      queue.push({command: command, complete: complete});
      dispatch();
    }

    function stream(action, value) {
      epoch += 1;
      stopAudio();
      send(action, value, null, playing);
      if (!playing) { return; }
      onStatus('Waiting for Spotify audio…');
      var starting = epoch;
      if (pcm) {
        pcmActive = true;
        pcm.play(audioUrl.replace(/\/0\.mp3$/, '/' + epoch + '.pcm'));
        return;
      }
      audio.src = audioUrl.replace(/\/0\.mp3$/, '/' + epoch + '.mp3');
      var promise = audio.play();
      if (promise) {
        promise.catch(function () {
          if (epoch === starting && playing) {
            playing = false;
            onStatus('Couldn’t open the Pi audio stream. Press Play to retry.', true, lastState);
          }
        });
      }
    }

    function audioStarted() {
      audible = playing;
      if (audible) { onStatus(''); }
    }
    function audioWaiting() { audible = false; }
    function pcmFailure(unsupported) {
      if (!pcmActive || !playing) { return; }
      stopAudio();
      playing = false;
      if (unsupported) { pcm = null; }
      onStatus('Couldn’t open the Pi audio stream. Press Play to retry.', true, lastState);
    }

    audio.addEventListener('playing', function () { if (!pcmActive) { audioStarted(); } });
    audio.addEventListener('waiting', function () { if (!pcmActive) { audioWaiting(); } });
    audio.addEventListener('error', function () {
      if (playing && audio.getAttribute('src')) {
        playing = false;
        onStatus('The TV lost the audio stream. Press Play to retry.', true, lastState);
      }
    });

    function poll() {
      if (!active) { window.setTimeout(poll, 750); return; }
      var requested = epoch;
      request('GET', null, function (xhr) {
        var status = null;
        try { if (xhr.status === 200) { status = JSON.parse(xhr.responseText); } } catch (error) {}
        if (active && requested === epoch && status && status.epoch === epoch) {
          if (status.fatal) {
            active = playing = established = false;
            stopAudio();
            send('close', null);
            onStatus(status.message || 'The Pi Spotify receiver stopped. Press Play to retry.', true, lastState);
          }
          if (active && status.state) {
            var track = status.state.track_window && status.state.track_window.current_track;
            if (track && track.uri) {
              if (trackUri && trackUri !== track.uri) { resetPosition(0, clock() * 1000); }
              trackUri = track.uri;
            }
            lastState = status.state;
            onState(lastState, status.recovering || (playing && !audible));
          }
          if (active && status.message) {
            if (playing && status.halted) {
              playing = false;
              stopAudio();
            }
            onStatus(status.message, status.halted, null);
          }
        } else if (active && requested === epoch && established && !status && !sending) {
          established = false;
          playing = false;
          stopAudio();
          onStatus('The Pi Spotify player disconnected. Press Play to retry.', true, lastState);
        }
        if (active && playing && !audible && requested === epoch && !(status && status.halted)) {
          var message = !status || !status.ready ? 'Starting Spotify on the Pi…' : 'Waiting for Spotify audio…';
          if (status && status.stream_epoch === epoch) { message = 'Buffering audio on the TV…'; }
          onStatus(message);
        }
        window.setTimeout(poll, 750);
      });
    }
    poll();
    send('prepare', null);
    window.addEventListener('pagehide', function () {
      if (!active || !window.fetch) { return; }
      window.fetch(controlUrl, {
        method: 'POST', credentials: 'same-origin', keepalive: true,
        headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
        body: JSON.stringify({action: 'close', value: null, epoch: epoch})
      }).catch(function () {});
    });

    return {
      isPlaying: function () { return playing; },
      position: position,
      play: function (selected) {
        uri = selected;
        lastState = null;
        trackUri = '';
        resetPosition(0);
        active = playing = true;
        stream('play', uri);
      },
      resume: function () {
        resetPosition(position());
        active = playing = true;
        stream(established ? 'resume' : 'play', established ? Math.floor(playhead) : uri);
      },
      pause: function () {
        resetPosition(position());
        playing = false;
        stream('pause', null);
        onStatus('', true, lastState);
      },
      seek: function (milliseconds) { resetPosition(milliseconds); stream('seek', milliseconds); },
      skip: function (direction) {
        trackUri = '';
        resetPosition(0);
        playing = true;
        stream('skip', direction);
      },
      repeat: function (enabled, complete) { send('repeat', enabled, complete); },
      close: function () {
        active = playing = established = false;
        stream('close', null);
      }
    };
  };
}());
