/* ES5: the Spotify iframe plays audio while MyFlix owns remote focus. */
(function () {
  var origin = 'https://open.spotify.com';
  var iframe = document.getElementById('spotify-embed');
  var button = document.getElementById('spotify-playback');
  var symbol = document.getElementById('spotify-play-symbol');
  var range = document.getElementById('spotify-progress');
  var elapsed = document.getElementById('spotify-elapsed');
  var durationLabel = document.getElementById('spotify-duration');
  var status = document.getElementById('spotify-status');
  var ready = false;
  var playing = false;
  var buffering = false;
  var position = 0;
  var duration = 0;
  var updatedAt = Date.now();
  var scrubbing = false;
  var playTimer;

  function send(command, seconds) {
    var message = {command: command};
    if (typeof seconds === 'number') { message.timestamp = seconds; }
    iframe.contentWindow.postMessage(message, origin);
  }

  function timeLabel(milliseconds) {
    var seconds = Math.floor(milliseconds / 1000);
    var remainder = seconds % 60;
    return Math.floor(seconds / 60) + ':' + (remainder < 10 ? '0' : '') + remainder;
  }

  function updateProgress() {
    if (!duration || scrubbing) { return; }
    var current = Math.min(duration, position + (playing && !buffering ? Date.now() - updatedAt : 0));
    range.value = Math.floor(current / 1000);
    elapsed.textContent = timeLabel(current);
    range.setAttribute('aria-valuetext', elapsed.textContent + ' of ' + durationLabel.textContent);
  }

  function updatePlayback(state) {
    if (typeof state.isPaused === 'boolean') { playing = !state.isPaused; }
    buffering = state.isBuffering === true;
    button.setAttribute('aria-label', playing ? 'Pause' : 'Play');
    symbol.textContent = playing ? '\u275A\u275A' : '\u25B6';
    if (typeof state.duration === 'number' && isFinite(state.duration) && state.duration >= 1000) {
      duration = state.duration;
      range.max = Math.floor(duration / 1000);
      range.disabled = false;
      durationLabel.textContent = timeLabel(duration);
    }
    if (typeof state.position === 'number' && isFinite(state.position)) {
      position = Math.max(0, state.position);
      updatedAt = Date.now();
    }
    updateProgress();
    if (playing && !buffering) {
      window.clearTimeout(playTimer);
      status.textContent = '';
    }
  }

  function playerUnavailable(message) {
    status.textContent = message;
    iframe.parentNode.setAttribute('open', '');
  }

  var loadTimer = window.setTimeout(function () {
    playerUnavailable('Spotify did not load. Reload the page or try the Spotify controls below.');
  }, 20000);

  // The Spotify v1 loader calls eval. Use its iframe messages so vendor code
  // runs only in the cross-origin player and MyFlix can keep its script policy.
  window.addEventListener('message', function (event) {
    if (event.origin !== origin || event.source !== iframe.contentWindow || !event.data) { return; }
    if (event.data.type === 'ready') {
      send('load_complete_ack');
      ready = true;
      window.clearTimeout(loadTimer);
      status.textContent = '';
    } else if ((event.data.type === 'playback_update' || event.data.type === 'playback_started') && event.data.payload) {
      updatePlayback(event.data.payload);
    } else if (event.data.type === 'error') {
      window.clearTimeout(loadTimer);
      window.clearTimeout(playTimer);
      playerUnavailable('Spotify reported a playback error.');
    }
  });

  function playback(shouldPlay) {
    if (!ready) { return; }
    window.clearTimeout(playTimer);
    if (shouldPlay) {
      send('resume');
      status.textContent = 'Starting playback…';
      playTimer = window.setTimeout(function () {
        playerUnavailable('Spotify did not start playing. Try the Spotify controls below.');
      }, 10000);
    } else {
      send('pause');
      status.textContent = '';
    }
  }

  button.addEventListener('click', function () { playback(!playing); });
  range.addEventListener('input', function () {
    scrubbing = true;
    elapsed.textContent = timeLabel(Number(range.value) * 1000);
    range.setAttribute('aria-valuetext', elapsed.textContent + ' of ' + durationLabel.textContent);
  });
  range.addEventListener('change', function () {
    scrubbing = false;
    if (!ready || !duration) { return; }
    var seconds = Number(range.value);
    position = seconds * 1000;
    updatedAt = Date.now();
    send('seek', seconds);
    updateProgress();
  });
  range.addEventListener('blur', function () { scrubbing = false; });
  range.addEventListener('keydown', function (event) {
    if (event.keyCode === 40 || event.keyCode === 38) {
      event.preventDefault();
      event.stopPropagation();
      button.focus();
    }
  });
  document.addEventListener('keydown', function (event) {
    var code = event.keyCode;
    if (code !== 179 && code !== 415 && code !== 19 && code !== 413) { return; }
    event.preventDefault();
    if (!event.repeat) { playback(code === 415 || (code === 179 && !playing)); }
  });

  var details = new XMLHttpRequest();
  details.open('GET', document.querySelector('[data-details-url]').getAttribute('data-details-url'));
  details.onload = function () {
    if (details.status !== 200) { return; }
    var metadata = JSON.parse(details.responseText);
    if (metadata.title) { document.getElementById('spotify-now-title').textContent = metadata.title; }
    if (metadata.artists) {
      var artist = document.getElementById('spotify-now-artist');
      artist.textContent = metadata.artists;
      artist.hidden = false;
    }
    if (metadata.artwork) {
      var artwork = document.getElementById('spotify-now-artwork');
      artwork.onload = function () { artwork.hidden = false; };
      artwork.src = metadata.artwork;
    }
  };
  details.send();

  window.setInterval(updateProgress, 500);
  iframe.src = iframe.getAttribute('data-src');
}());
