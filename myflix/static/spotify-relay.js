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
    var uri;
    var queue = [];
    var sending = false;

    function stopAudio() {
      audible = false;
      audio.pause();
      audio.removeAttribute('src');
      audio.load();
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
          onStatus(xhr.status === 409 ? 'The Pi Spotify player is busy. Press Play to retry.' :
            'The Pi couldn’t start Spotify. Press Play to retry.', true, lastState);
          established = false;
        }
        dispatch();
      });
    }

    function send(action, value, complete) {
      queue.push({command: {action: action, value: value, epoch: epoch}, complete: complete});
      dispatch();
    }

    function stream(action, value) {
      epoch += 1;
      stopAudio();
      send(action, value);
      if (!playing) { return; }
      onStatus('Starting Spotify on the Pi…');
      var starting = epoch;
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

    audio.addEventListener('playing', function () { audible = playing; });
    audio.addEventListener('waiting', function () { audible = false; });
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
        window.setTimeout(poll, 750);
      });
    }
    poll();
    send('prepare', null);

    return {
      isPlaying: function () { return playing; },
      play: function (selected) {
        uri = selected;
        lastState = null;
        active = playing = true;
        stream('play', uri);
      },
      resume: function () {
        active = playing = true;
        stream(established ? 'resume' : 'play', established ? null : uri);
      },
      pause: function () {
        playing = false;
        stream('pause', null);
        onStatus('', true, lastState);
      },
      seek: function (milliseconds) { stream('seek', milliseconds); },
      skip: function (direction) { playing = true; stream('skip', direction); },
      repeat: function (enabled, complete) { send('repeat', enabled, complete); },
      close: function () {
        active = playing = established = false;
        stream('close', null);
      }
    };
  };
}());
