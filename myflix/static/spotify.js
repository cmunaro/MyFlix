/* ES5: the Spotify iframe plays audio while MyFlix owns remote focus. */
(function () {
  var origin = 'https://open.spotify.com';
  var iframe = document.getElementById('spotify-embed');
  var button = document.getElementById('spotify-playback');
  var status = document.getElementById('spotify-status');
  var ready = false;
  var playing = false;
  var playTimer;

  function send(command) {
    iframe.contentWindow.postMessage({command: command}, origin);
  }

  var loadTimer = window.setTimeout(function () {
    status.textContent = 'Spotify did not load on this browser. Reload the page to try again.';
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
    } else if (event.data.type === 'playback_update' && event.data.payload) {
      var state = event.data.payload;
      playing = state.isPaused === false;
      button.textContent = playing ? 'Pause' : 'Play';
      if (playing && !state.isBuffering) {
        window.clearTimeout(playTimer);
        status.textContent = '';
      }
    } else if (event.data.type === 'error') {
      window.clearTimeout(loadTimer);
      window.clearTimeout(playTimer);
      status.textContent = 'Spotify reported a playback error.';
    }
  });

  button.addEventListener('click', function () {
    if (!ready) { return; }
    window.clearTimeout(playTimer);
    if (playing) {
      send('pause');
      status.textContent = '';
    } else {
      send('resume');
      status.textContent = 'Starting playback…';
      playTimer = window.setTimeout(function () {
        status.textContent = 'Spotify did not start playing. Try again or check playback on another browser.';
      }, 10000);
    }
  });

  iframe.src = iframe.getAttribute('data-src');
}());
