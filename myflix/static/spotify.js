/* ES5: the Spotify iframe plays audio while MyFlix owns remote focus. */
(function () {
  var origin = 'https://open.spotify.com';
  var bar = document.getElementById('spotify-bottom-player');
  var iframe = document.getElementById('spotify-embed');
  var button = document.getElementById('spotify-playback');
  var symbol = document.getElementById('spotify-play-symbol');
  var range = document.getElementById('spotify-progress');
  var elapsed = document.getElementById('spotify-elapsed');
  var durationLabel = document.getElementById('spotify-duration');
  var status = document.getElementById('spotify-status');
  var title = document.getElementById('spotify-now-title');
  var artist = document.getElementById('spotify-now-artist');
  var artwork = document.getElementById('spotify-now-artwork');
  var openTrack = document.getElementById('spotify-open-track');
  var ready = false;
  var playing = false;
  var buffering = false;
  var position = 0;
  var duration = 0;
  var updatedAt = Date.now();
  var scrubbing = false;
  var playTimer;
  var loadTimer;
  var selected;
  var playOnReady = false;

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
  }

  // The Spotify v1 loader calls eval. Use its iframe messages so vendor code
  // runs only in the cross-origin player and MyFlix can keep its script policy.
  window.addEventListener('message', function (event) {
    if (event.origin !== origin || event.source !== iframe.contentWindow || !event.data) { return; }
    if (event.data.type === 'ready') {
      send('load_complete_ack');
      ready = true;
      window.clearTimeout(loadTimer);
      status.textContent = '';
      if (playOnReady) { playback(true); }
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
        playerUnavailable('Press Play to start the preview.');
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

  function start(embed, detailsUrl, label, play) {
    if (embed === selected) {
      if (!playing && play) { playback(true); }
      return;
    }
    selected = embed;
    ready = false;
    playOnReady = play;
    scrubbing = false;
    duration = 0;
    range.disabled = true;
    range.value = 0;
    elapsed.textContent = '0:00';
    durationLabel.textContent = '\u2013:\u2013';
    updatePlayback({isPaused: true, position: 0});
    title.textContent = label || 'Spotify';
    openTrack.href = embed.replace('/embed/', '/').split('?')[0];
    artist.hidden = true;
    artwork.hidden = true;
    artwork.removeAttribute('src');
    status.textContent = 'Loading preview…';
    bar.hidden = false;
    document.body.classList.add('spotify-playing');
    window.clearTimeout(playTimer);
    window.clearTimeout(loadTimer);
    loadTimer = window.setTimeout(function () { playerUnavailable('Spotify did not load.'); }, 20000);

    // A replacement browsing context keeps delayed events from an old song out of the player.
    var frame = iframe.cloneNode(false);
    frame.src = embed;
    iframe.parentNode.replaceChild(frame, iframe);
    iframe = frame;

    var details = new XMLHttpRequest();
    details.open('GET', detailsUrl);
    details.onload = function () {
      if (details.status !== 200 || iframe !== frame) { return; }
      var metadata = JSON.parse(details.responseText);
      if (metadata.title) { title.textContent = metadata.title; }
      if (metadata.artists) {
        artist.textContent = metadata.artists;
        artist.hidden = false;
      }
      if (metadata.artwork) {
        artwork.onload = function () { artwork.hidden = false; };
        artwork.src = metadata.artwork;
      }
    };
    details.send();
  }

  document.addEventListener('click', function (event) {
    if (event.defaultPrevented || event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) { return; }
    var link = event.target;
    while (link && link.tagName !== 'A') { link = link.parentNode; }
    if (!link || !link.hasAttribute('data-spotify-embed')) { return; }
    event.preventDefault();
    var titleText = link.querySelector('strong');
    start(link.getAttribute('data-spotify-embed'), link.getAttribute('data-spotify-details'),
      titleText ? titleText.textContent : link.textContent.trim(), true);
  });

  window.setInterval(updateProgress, 500);
  var initial = bar.getAttribute('data-start-embed');
  if (initial) {
    start(initial, bar.getAttribute('data-start-details'), '', false);
    if (window.history && history.replaceState) { history.replaceState(null, '', bar.getAttribute('data-return-url')); }
  }
}());
