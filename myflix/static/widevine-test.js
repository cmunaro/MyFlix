(function () {
  var video = document.getElementById('widevine-video');
  var result = document.getElementById('widevine-result');
  var start = document.getElementById('widevine-start');
  var csrf = document.querySelector('meta[name=csrf-token]').getAttribute('content');
  var manifest = 'https://storage.googleapis.com/shaka-demo-assets/angel-one-widevine/dash.mpd';
  var license = 'https://cwip-shaka-proxy.appspot.com/no_auth';
  var widevine = 'com.widevine.alpha';
  var player;
  var loaded = false;
  var finished = false;
  var timer;

  function finish(outcome, message) {
    if (finished) { return; }
    finished = true;
    window.clearTimeout(timer);
    start.disabled = true;
    var seconds = Math.floor(video.currentTime || 0);
    result.textContent = message + ' Position: ' + seconds + ' seconds.';
    var request = new XMLHttpRequest();
    request.open('POST', window.location.pathname);
    request.setRequestHeader('Content-Type', 'application/json');
    request.setRequestHeader('X-CSRF-Token', csrf);
    request.send(JSON.stringify(outcome + ' at ' + seconds + 's'));
  }

  function shakaError(error) {
    var code = error && error.code;
    var requestError = code === 6007 && error.data ? error.data[0] : error;
    var http = requestError && requestError.code === 1001 && requestError.data && requestError.data[1];
    var message = {
      6001: 'The browser rejected the Widevine configuration.',
      6006: 'The browser could not generate a license request.',
      6007: 'The test license request failed.',
      6008: 'Widevine rejected the test license response.'
    }[code] || 'Shaka could not play the test stream.';
    finish('shaka-error' + (code ? ' ' + code : '') + (http ? ' http ' + http : ''),
      message + (code ? ' Shaka code ' + code + '.' : '') + (http ? ' HTTP ' + http + '.' : ''));
  }

  function startTimeout() {
    timer = window.setTimeout(function () {
      finish('timeout', 'The test did not reach 20 seconds within 45 seconds.');
      video.pause();
    }, 45000);
  }

  function play() {
    result.textContent = 'Playing the encrypted sample…';
    var playback = video.play();
    if (playback) {
      playback.catch(function (error) {
        if (error.name === 'NotAllowedError') {
          window.clearTimeout(timer);
          start.disabled = false;
          start.focus();
          result.textContent = 'The sample is ready. Press Play test again to start playback.';
        } else {
          finish('media-error', 'The browser could not start the video.');
        }
      });
    }
  }

  video.addEventListener('timeupdate', function () {
    if (loaded && video.currentTime >= 20) {
      finish('passed', 'Passed. The TV can decrypt this public Widevine stream.');
    }
  });
  video.addEventListener('error', function () {
    var code = video.error && video.error.code;
    finish('media-error' + (code ? ' ' + code : ''),
      'The browser reported a media error' + (code ? ' (' + code + ').' : '.'));
  });

  start.addEventListener('click', function () {
    start.disabled = true;
    if (!window.isSecureContext || !navigator.requestMediaKeySystemAccess) {
      finish('no-eme', 'Widevine needs trusted HTTPS and the browser’s encrypted media API.');
      return;
    }
    if (!window.shaka) {
      finish('shaka-unavailable', 'The Shaka test player could not load.');
      return;
    }
    if (loaded) {
      startTimeout();
      play();
      return;
    }
    var shaka = window.shaka;
    shaka.polyfill.installAll();
    if (!shaka.Player.isBrowserSupported()) {
      finish('unsupported-browser', 'The browser does not support the media APIs Shaka needs.');
      return;
    }
    result.textContent = 'Loading the encrypted stream and requesting the test license…';
    startTimeout();
    player = new shaka.Player(video);
    player.addEventListener('error', function (event) {
      if (event.detail.severity === shaka.util.Error.Severity.CRITICAL) { shakaError(event.detail); }
    });
    player.configure({
      drm: {servers: {'com.widevine.alpha': license}, preferredKeySystems: [widevine]},
      restrictions: {maxHeight: 360},
      preferredAudioChannelCount: 2
    });
    player.load(manifest).then(function () {
      if (finished) { return; }
      if (player.keySystem() !== widevine) {
        finish('wrong-key-system', 'The test stream did not select Widevine.');
        return;
      }
      loaded = true;
      play();
    }).catch(shakaError);
  });
}());
