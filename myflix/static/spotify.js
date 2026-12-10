/* ES5: the Spotify iframe plays audio while MyFlix owns remote focus. */
(function () {
  var origin = 'https://open.spotify.com';
  var platform = window.MyFlixTV;
  var screen = document.getElementById('spotify-player-screen');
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
  var playbackMode = document.getElementById('spotify-playback-mode');
  var previous = document.getElementById('spotify-previous');
  var next = document.getElementById('spotify-next');
  var repeat = document.getElementById('spotify-repeat');
  var favourite = document.getElementById('spotify-favourite');
  var likedConnect = document.getElementById('spotify-liked-connect');
  var csrf = document.querySelector('meta[name=csrf-token]').getAttribute('content');
  var traceUrl = screen.getAttribute('data-diagnostics-url');
  var traceStarted = Date.now();
  var traceCount = 0;
  var tracedState = false;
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
  var playRequested = false;
  var full;
  var fullStarted = false;
  var loadingSelection = 0;
  var tokenUrl = screen.getAttribute('data-streaming-token');
  var fullError = '';
  var source;
  var returnFocus;
  var groupWindow;
  var repeating = false;
  var repeatPending = false;
  var trackId;
  var saved;
  var favouriteVersion = 0;
  var favouriteBusy = false;

  function report(event) {
    if (!traceUrl || traceCount >= 18) { return; }
    traceCount += 1;
    try {
      var request = new XMLHttpRequest();
      request.open('POST', traceUrl);
      request.setRequestHeader('Content-Type', 'application/json');
      request.setRequestHeader('X-CSRF-Token', csrf);
      request.send(JSON.stringify([(Date.now() - traceStarted) + ' ' + event]));
    } catch (error) { traceUrl = ''; }
  }

  if (traceUrl) {
    report('page-loaded');
    window.addEventListener('error', function (event) {
      if (event.lineno && /\/static\/spotify(?:-full)?\.js/.test(event.filename || '')) {
        report('browser-error-line-' + event.lineno);
      }
    });
  }

  function send(command, seconds) {
    var message = {command: command};
    if (typeof seconds === 'number') { message.timestamp = seconds; }
    iframe.contentWindow.postMessage(message, origin);
  }

  function spotifyUri(embed) {
    var match = /^https:\/\/open\.spotify\.com\/embed\/(track|album|artist|playlist|episode)\/([a-zA-Z0-9]{22})/.exec(embed);
    return 'spotify:' + match[1] + ':' + match[2];
  }

  function timeLabel(milliseconds) {
    var seconds = Math.floor(milliseconds / 1000);
    var remainder = seconds % 60;
    return Math.floor(seconds / 60) + ':' + (remainder < 10 ? '0' : '') + remainder;
  }

  function updateProgress() {
    if (!duration || scrubbing) { return; }
    var elapsedSinceUpdate = Date.now() - updatedAt;
    if (full) { elapsedSinceUpdate = Math.min(elapsedSinceUpdate, 2000); }
    var current = Math.min(duration, full && full.position ? full.position() :
      position + (playing && !buffering ? elapsedSinceUpdate : 0));
    range.value = Math.floor(current / 1000);
    elapsed.textContent = timeLabel(current);
    range.setAttribute('aria-valuetext', elapsed.textContent + ' of ' + durationLabel.textContent);
    return current;
  }

  function advanceAtEnd() {
    if (!playRequested || screen.hidden || !selected || scrubbing || repeatPending) { return; }
    if (repeating) {
      if (!full) {
        send('seek', 0);
        playback(true);
      }
      return;
    }
    // Spotify owns transitions within albums, playlists and artist playback.
    if (spotifyUri(selected).indexOf('spotify:track:') !== 0) { return; }
    playRequested = false;
    if (moveTrack(1)) { return; }
    if (full) {
      if (isPlaying()) { full.pause(); }
      fullStarted = false;
    }
  }

  function playerState(state) {
    var stoppedAtEnd = !(full && full.position) && playing && !buffering && state.isPaused === true &&
      duration && position + Date.now() - updatedAt >= duration - 1200 &&
      (state.position === 0 || state.position >= duration - 1200);
    updatePlayback(state);
    if (stoppedAtEnd) { advanceAtEnd(); }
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
      if (/^(Starting|Connecting to Spotify)/.test(status.textContent)) { status.textContent = fullError; }
    }
  }

  function playerUnavailable(message, halted, state) {
    if (halted || state) {
      updatePlayback({
        isPaused: halted || state.paused,
        isBuffering: !halted,
        position: state && state.position,
        duration: state && state.duration
      });
    }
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
      if (playOnReady) {
        playOnReady = false;
        playback(true);
      }
    } else if ((event.data.type === 'playback_update' || event.data.type === 'playback_started') && event.data.payload) {
      playerState(event.data.payload);
    } else if (event.data.type === 'error') {
      window.clearTimeout(loadTimer);
      window.clearTimeout(playTimer);
      playerUnavailable('Spotify reported a playback error.');
    }
  });

  function playback(shouldPlay) {
    playRequested = shouldPlay;
    if (full && selected) {
      if (!shouldPlay) { full.pause(); }
      else if (fullStarted) { full.resume(); }
      else {
        report('premium-play-command');
        fullStarted = true;
        full.play(spotifyUri(selected));
      }
      return;
    }
    if (!ready) {
      playOnReady = shouldPlay;
      return;
    }
    window.clearTimeout(playTimer);
    if (shouldPlay) {
      send('resume');
      status.textContent = 'Starting playback…';
      playTimer = window.setTimeout(function () {
        playerUnavailable(spotifyUri(selected).indexOf('spotify:episode:') === 0 ?
          'Press Play to start the episode.' : 'Press Play to start the preview.');
      }, 10000);
    } else {
      send('pause');
      status.textContent = '';
    }
  }

  function isPlaying() { return full && full.isPlaying ? full.isPlaying() : playing; }

  button.addEventListener('click', function () { playback(!isPlaying()); });
  range.addEventListener('input', function () {
    scrubbing = true;
    elapsed.textContent = timeLabel(Number(range.value) * 1000);
    range.setAttribute('aria-valuetext', elapsed.textContent + ' of ' + durationLabel.textContent);
  });
  range.addEventListener('change', function () {
    scrubbing = false;
    if ((!ready && !full) || !duration) { return; }
    var seconds = Number(range.value);
    position = seconds * 1000;
    updatedAt = Date.now();
    if (full) { full.seek(position); }
    else { send('seek', seconds); }
    updateProgress();
  });
  range.addEventListener('blur', function () { scrubbing = false; });
  range.addEventListener('keydown', function (event) {
    var code = platform ? platform.keyCode(event) : event.keyCode;
    if (code === 40 || code === 38) {
      event.preventDefault();
      event.stopPropagation();
      button.focus();
    }
  });
  document.addEventListener('keydown', function (event) {
    var code = event.keyCode;
    if (code !== 179 && code !== 415 && code !== 19 && code !== 413) { return; }
    event.preventDefault();
    if (!event.repeat) { playback(code === 415 || (code === 179 && !isPlaying())); }
  });

  function loadPreview(embed) {
    status.textContent = fullError || (spotifyUri(embed).indexOf('spotify:episode:') === 0 ?
      'Loading episode…' : 'Loading preview…');
    loadTimer = window.setTimeout(function () { playerUnavailable('Spotify did not load.'); }, 20000);
    // A replacement context keeps delayed events from an old song out of the player.
    var frame = iframe.cloneNode(false);
    frame.src = embed;
    iframe.parentNode.replaceChild(frame, iframe);
    iframe = frame;
  }

  function showTrack(name, artists, image) {
    if (name) { title.textContent = name; }
    if (artists) {
      artist.textContent = artists;
      artist.hidden = false;
    }
    if (image && artwork.getAttribute('src') !== image) {
      artwork.onload = function () { artwork.hidden = false; };
      artwork.src = image;
    }
  }

  function setFavourite(value) {
    saved = value;
    favourite.disabled = typeof value !== 'boolean';
    favourite.setAttribute('aria-pressed', value === true ? 'true' : 'false');
    favourite.setAttribute('aria-label', value === true ? 'Remove from Liked Songs' : 'Add to Liked Songs');
    favourite.querySelector('span').textContent = value === true ? '\u2713' : '+';
  }

  function favouriteRequest(value) {
    var version = ++favouriteVersion;
    var request = new XMLHttpRequest();
    var writing = typeof value === 'boolean';
    request.open(writing ? 'POST' : 'GET', screen.getAttribute('data-saved-url').replace('TRACK_ID', trackId));
    if (writing) {
      request.setRequestHeader('Content-Type', 'application/json');
      request.setRequestHeader('X-CSRF-Token', csrf);
    }
    favouriteBusy = true;
    favourite.setAttribute('aria-busy', 'true');
    if (!writing) { favourite.disabled = true; }
    request.onloadend = function () {
      if (version !== favouriteVersion) { return; }
      favouriteBusy = false;
      favourite.removeAttribute('aria-busy');
      if (request.status === 200) {
        setFavourite(JSON.parse(request.responseText).saved);
        likedConnect.hidden = true;
        if (writing) { status.textContent = saved ? 'Added to Liked Songs.' : 'Removed from Liked Songs.'; }
      } else {
        likedConnect.hidden = request.status !== 401 && request.status !== 403;
        if (writing) {
          setFavourite(saved);
          status.textContent = likedConnect.hidden ? 'Couldn’t update Liked Songs.' : 'Reconnect Spotify to manage Liked Songs.';
          if (likedConnect.hidden) { favouriteRequest(); }
        }
      }
    };
    request.send(writing ? JSON.stringify({saved: value}) : null);
  }

  function currentTrack(identity) {
    if (trackId === identity) { return; }
    trackId = identity;
    favouriteVersion += 1;
    favouriteBusy = false;
    favourite.removeAttribute('aria-busy');
    likedConnect.hidden = true;
    setFavourite(null);
    if (identity) { favouriteRequest(); }
  }

  function adjacent(direction) {
    var rail = source && source.parentNode;
    if (!rail || !rail.hasAttribute('data-rail') || spotifyUri(selected).indexOf('spotify:track:') !== 0) { return null; }
    var tracks = rail.querySelectorAll('a[data-spotify-embed*="/embed/track/"]');
    var index = Array.prototype.indexOf.call(tracks, source);
    return index < 0 ? null : tracks[index + direction];
  }

  function updateSkips() {
    previous.disabled = !adjacent(-1) && !(groupWindow && groupWindow.previous_tracks && groupWindow.previous_tracks.length);
    next.disabled = !adjacent(1) && !(groupWindow && groupWindow.next_tracks && groupWindow.next_tracks.length);
  }

  function setRepeat(value) {
    repeating = value;
    repeat.setAttribute('aria-pressed', value ? 'true' : 'false');
  }

  function start(embed, detailsUrl, label, play, link) {
    report((play ? 'select-' : 'open-') + (full ? 'premium' : 'preview') + '-screen');
    var sameSelection = embed === selected && (!link || link === source);
    if (screen.hidden || !selected) {
      returnFocus = link || document.activeElement;
      screen.hidden = false;
      document.body.classList.add('spotify-player-open');
      button.focus();
    }
    source = link || null;
    groupWindow = null;
    if (sameSelection) {
      updateSkips();
      if (!playing && play) { playback(true); }
      return;
    }
    selected = embed;
    playRequested = false;
    tracedState = false;
    updateSkips();
    var uri = spotifyUri(embed).split(':');
    currentTrack(uri[1] === 'track' ? uri[2] : '');
    var selection = ++loadingSelection;
    fullStarted = false;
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
    artist.hidden = true;
    artwork.hidden = true;
    artwork.removeAttribute('src');
    status.textContent = '';
    window.clearTimeout(playTimer);
    window.clearTimeout(loadTimer);
    if (full) {
      if (play) { playback(true); }
    } else {
      loadPreview(embed);
    }

    var details = new XMLHttpRequest();
    details.open('GET', detailsUrl);
    details.onload = function () {
      if (details.status !== 200 || loadingSelection !== selection || (full && playing)) { return; }
      var metadata = JSON.parse(details.responseText);
      showTrack(metadata.title, metadata.artists, metadata.artwork);
    };
    details.send();
  }

  function selectLink(link, embed, details) {
    var titleText = link.querySelector('strong');
    start(embed || link.getAttribute('data-spotify-embed'), details || link.getAttribute('data-spotify-details'),
      titleText ? titleText.textContent : link.textContent.trim(), true, link);
  }
  window.MyFlixSpotifyOpen = selectLink;

  function moveTrack(direction) {
    var link = adjacent(direction);
    if (!link) { return false; }
    selectLink(link);
    return true;
  }

  previous.addEventListener('click', function () {
    if (!moveTrack(-1) && full && groupWindow) { full.skip(-1); }
    if (previous.disabled) { button.focus(); }
  });
  next.addEventListener('click', function () {
    if (!moveTrack(1) && full && groupWindow) { full.skip(1); }
    if (next.disabled) { button.focus(); }
  });
  repeat.addEventListener('click', function () {
    if (repeatPending) { return; }
    var enabled = !repeating;
    if (!full) { setRepeat(enabled); return; }
    repeatPending = true;
    full.repeat(enabled, function (success) {
      repeatPending = false;
      if (success) { setRepeat(enabled); }
      else { status.textContent = 'Spotify couldn’t set repeat. Start playback and try again.'; }
    });
  });
  favourite.addEventListener('click', function () {
    if (!favouriteBusy && typeof saved === 'boolean') { favouriteRequest(!saved); }
  });

  function closePlayer() {
    if (screen.hidden) { return false; }
    playOnReady = false;
    playRequested = false;
    if (full && full.close) { full.close(); }
    else { playback(false); }
    playing = false;
    screen.hidden = true;
    document.body.classList.remove('spotify-player-open');
    if (source && document.body.contains(source)) { source.focus(); }
    else if (returnFocus && document.body.contains(returnFocus)) { returnFocus.focus(); }
    else { window.MyFlixTV.restoreBrowseFocus(); }
    return true;
  }

  document.getElementById('spotify-close').addEventListener('click', closePlayer);
  window.MyFlixSpotifyPlayerBack = closePlayer;

  if (platform && platform.isTV) {
    // Older TV browsers can move focus into the preview frame despite tabindex=-1.
    window.addEventListener('blur', function () {
      window.setTimeout(function () {
        if (document.activeElement !== iframe) { return; }
        if (screen.hidden) { platform.restoreBrowseFocus(); }
        else { button.focus(); }
      }, 0);
    });
  }

  document.addEventListener('keydown', function (event) {
    if (!window.MyFlixTV || !window.MyFlixTV.isTV || event.keyCode !== 13 || event.defaultPrevented) { return; }
    var link = document.activeElement;
    if (!link || !link.hasAttribute('data-spotify-embed')) { return; }
    event.preventDefault();
    if (!event.repeat) { selectLink(link); }
  });

  document.addEventListener('click', function (event) {
    if (event.defaultPrevented || event.button > 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) { return; }
    var link = event.target;
    while (link && link.tagName !== 'A') { link = link.parentNode; }
    if (!link || !link.hasAttribute('data-spotify-embed')) { return; }
    event.preventDefault();
    selectLink(link);
  });

  window.setInterval(function () {
    var current = updateProgress();
    // The Pi can finish decoding while the TV still has queued audio.
    if (full && current === duration && isPlaying()) { advanceAtEnd(); }
  }, 500);
  var relayUrl = screen.getAttribute('data-relay-control');
  var makePlayer = relayUrl ? window.MyFlixSpotifyRelay : window.MyFlixSpotifyFull;
  if ((relayUrl || tokenUrl) && makePlayer) {
    full = makePlayer(relayUrl || tokenUrl, function (state, recovering) {
      if (!selected || !fullStarted) { return; }
      if (!tracedState) {
        tracedState = true;
        report(state.paused ? 'first-sdk-state-paused' : 'first-sdk-state-playing');
      }
      var track = state.track_window && state.track_window.current_track;
      var uri = spotifyUri(selected);
      if (track) {
        if (!state.paused) {
          var names = track.artists || [];
          var images = track.album && track.album.images || [];
          showTrack(track.name, names.map(function (item) { return item.name; }).join(', '),
            images.length ? images[0].url : '');
        }
        currentTrack(track.id || '');
      }
      groupWindow = uri.indexOf('spotify:track:') === 0 ? null : state.track_window;
      updateSkips();
      if (!repeatPending && typeof state.repeat_mode === 'number') { setRepeat(state.repeat_mode === 2); }
      playerState({isPaused: state.paused, position: state.position, duration: state.duration,
        isBuffering: recovering || state.loading === true});
    }, playerUnavailable, function (message) {
      report('fallback-to-preview');
      full = null;
      groupWindow = null;
      if (selected) { updateSkips(); }
      fullError = message;
      if (playbackMode) { playbackMode.hidden = false; }
      if (selected) {
        playOnReady = false;
        loadPreview(selected);
      }
    }, report);
    if (full) {
      report('sdk-initializing');
    } else {
      report('sdk-browser-unavailable');
      fullError = 'Protected audio is unavailable in this browser.';
    }
  } else if (traceUrl) {
    report('sdk-script-missing');
  }
  if (playbackMode) { playbackMode.hidden = Boolean(full); }
  var initial = screen.getAttribute('data-start-embed');
  if (initial) {
    var initialCardId = screen.getAttribute('data-start-card');
    var initialCard = initialCardId && document.getElementById(initialCardId);
    var initialTitle = initialCard && initialCard.querySelector('strong');
    start(initial, screen.getAttribute('data-start-details'), initialTitle ? initialTitle.textContent : '',
      screen.getAttribute('data-start-autoplay') === '1', initialCard);
    if (window.history && history.replaceState) { history.replaceState(null, '', screen.getAttribute('data-return-url')); }
  }
}());
