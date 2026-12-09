(function () {
  window.MyFlixSpotifyRelayMedia = function (audio, url, failed) {
    var MediaSource = window.MediaSource;
    var URL = window.URL;
    if (!MediaSource || !MediaSource.isTypeSupported || !MediaSource.isTypeSupported('audio/mpeg') ||
        !URL || !URL.createObjectURL || !window.EventSource || !window.atob) { return null; }

    var source = new MediaSource();
    var localUrl = URL.createObjectURL(source);
    var events;
    var buffer;
    var pending = [];
    var stopped = false;
    var pruneAt = 30;
    var startupTimer;
    var firstChunkAt = null;
    var playing = false;

    function stop() {
      if (stopped) { return; }
      stopped = true;
      window.clearTimeout(startupTimer);
      if (events) { events.close(); }
      URL.revokeObjectURL(localUrl);
      pending = [];
    }

    function fail() {
      if (stopped) { return; }
      stop();
      failed();
    }

    function expectAudio() {
      if (!playing && !startupTimer) { startupTimer = window.setTimeout(fail, 3500); }
    }

    function append() {
      if (stopped || buffer.updating) { return; }
      try {
        if (audio.currentTime >= pruneAt) {
          pruneAt = audio.currentTime + 20;
          buffer.remove(0, audio.currentTime - 10);
        } else if (pending.length) {
          buffer.appendBuffer(pending.shift());
        }
      } catch (error) { fail(); }
    }

    startupTimer = window.setTimeout(fail, 1800);
    source.addEventListener('sourceopen', function () {
      if (stopped || buffer) { return; }
      window.clearTimeout(startupTimer);
      startupTimer = null;
      try {
        buffer = source.addSourceBuffer('audio/mpeg');
        buffer.addEventListener('updateend', append);
        buffer.addEventListener('error', fail);
        events = new window.EventSource(url);
        events.onmessage = function (event) {
          if (stopped) { return; }
          if (firstChunkAt === null) { firstChunkAt = Date.now(); }
          expectAudio();
          var data = window.atob(event.data);
          var bytes = new Uint8Array(data.length);
          for (var index = 0; index < data.length; index += 1) { bytes[index] = data.charCodeAt(index); }
          pending.push(bytes);
          // A stopped decoder must not hold an unbounded queue.
          if (pending.length > 100) { fail(); }
          else { append(); }
        };
        events.onerror = fail;
      } catch (error) { fail(); }
    });

    return {
      url: localUrl,
      stop: stop,
      expectAudio: expectAudio,
      started: function () {
        playing = true;
        window.clearTimeout(startupTimer);
        return firstChunkAt;
      }
    };
  };
}());
