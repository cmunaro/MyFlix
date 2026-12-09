(function () {
  var receiver = window.location.hash.slice(1);
  if (!/^[a-zA-Z0-9_-]{43}$/.test(receiver)) { return; }
  var csrf = document.querySelector('meta[name=csrf-token]').getAttribute('content');
  var update = {state: null, message: '', halted: false, recovering: false, epoch: 0, generation: 0,
    fatal: false, ready: false};

  function trackData(track) {
    if (!track) { return null; }
    return {id: track.id, name: track.name, uri: track.uri, artists: track.artists || [],
      album: {images: track.album && track.album.images ? track.album.images.slice(0, 1) : []}};
  }

  function stateChanged(state, recovering) {
    var tracks = state.track_window || {};
    update.state = {paused: state.paused, position: state.position, duration: state.duration,
      repeat_mode: state.repeat_mode, loading: state.loading, track_window: {
        current_track: trackData(tracks.current_track),
        previous_tracks: (tracks.previous_tracks || []).slice(0, 1).map(trackData),
        next_tracks: (tracks.next_tracks || []).slice(0, 1).map(trackData)
      }};
    update.recovering = recovering === true;
    if (!state.paused && !update.recovering) {
      update.message = '';
      update.halted = false;
    }
  }

  function status(message, halted) {
    update.message = message;
    update.halted = halted === true;
  }

  function unavailable(message) {
    update.fatal = true;
    update.ready = false;
    status(message, true);
  }

  function reported(event) {
    if (event === 'sdk-device-ready') { update.ready = true; }
    else if (event === 'sdk-device-disconnected') { update.ready = false; }
  }

  var player = window.MyFlixSpotifyFull(document.body.getAttribute('data-token-url'), stateChanged,
    status, unavailable, reported, receiver);
  if (!player) { unavailable('Protected audio could not start on the Pi.'); }

  function run(command) {
    update.generation = command.generation;
    update.epoch = command.epoch;
    if (!player || update.fatal) { return; }
    if (command.action === 'pause') { return player.pause(); }
    else if (command.action === 'repeat') {
      player.repeat(command.value, function (success) {
        if (!success) { status('Spotify couldn’t set repeat.'); }
      });
    } else {
      update.state = null;
      status('');
      player[command.action](command.value, command.position);
    }
  }

  function poll() {
    window.fetch(window.location.pathname, {
      method: 'POST', credentials: 'same-origin',
      headers: {'X-CSRF-Token': csrf, 'X-Spotify-Receiver': receiver, 'Content-Type': 'application/json'},
      body: JSON.stringify(update)
    }).then(function (response) {
      if (response.status === 403 || response.status === 404) { return null; }
      if (!response.ok) { throw new Error('Receiver poll failed'); }
      return response.json();
    }).then(function (result) {
      if (!result) { return; }
      return result.commands.reduce(function (prior, command) {
        return prior.then(function () { return run(command); });
      }, Promise.resolve()).then(function () { window.setTimeout(poll, 250); });
    }).catch(function () { window.setTimeout(poll, 1500); });
  }

  poll();
}());
