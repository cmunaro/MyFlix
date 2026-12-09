/* Play the Pi's 44.1 kHz stereo PCM with a small buffer on the TV. */
(function () {
  window.MyFlixSpotifyPCM = function (onPlaying, onWaiting, onFailure) {
    var AudioContext = window.AudioContext || window.webkitAudioContext;
    if (!AudioContext || !AudioContext.prototype.resume || !window.fetch ||
        !window.ReadableStream || !window.AbortController) { return null; }
    var rate = 44100;
    var context;
    var abort;
    var generation = 0;
    var segments = [];
    var elapsed = 0;
    var scheduled = 0;
    var nextTime = 0;
    var playing = false;
    var remainder;

    function time() {
      if (!context) { return elapsed; }
      var now = context.currentTime;
      while (segments.length && segments[0].end <= now) {
        elapsed = segments[0].position + segments[0].duration;
        segments.shift();
      }
      if (segments.length && segments[0].start <= now) {
        return segments[0].position + now - segments[0].start;
      }
      return elapsed;
    }

    function stop() {
      generation += 1;
      if (abort) { abort.abort(); abort = null; }
      segments.forEach(function (segment) { segment.node.stop(); });
      segments = [];
      elapsed = scheduled = nextTime = 0;
      playing = false;
      remainder = new Uint8Array(0);
    }

    function schedule(chunk, current) {
      if (remainder.length) {
        var merged = new Uint8Array(remainder.length + chunk.length);
        merged.set(remainder);
        merged.set(chunk, remainder.length);
        chunk = merged;
      }
      var frames = Math.floor(chunk.length / 4);
      remainder = chunk.slice(frames * 4);
      if (!frames) { return; }
      var data = new DataView(chunk.buffer, chunk.byteOffset, frames * 4);
      var sample = context.createBuffer(2, frames, rate);
      var left = sample.getChannelData(0);
      var right = sample.getChannelData(1);
      for (var index = 0; index < frames; index += 1) {
        left[index] = data.getInt16(index * 4, true) / 32768;
        right[index] = data.getInt16(index * 4 + 2, true) / 32768;
      }
      var now = context.currentTime;
      time();
      var start = nextTime > now ? nextTime : now + 0.095;
      var span = frames / rate;
      var node = context.createBufferSource();
      node.buffer = sample;
      node.connect(context.destination);
      segments.push({node: node, position: scheduled, start: start, end: start + span, duration: span});
      nextTime = start + span;
      scheduled += span;
      node.onended = function () {
        node.disconnect();
        if (generation !== current) { return; }
        time();
        if (!segments.length && playing) { playing = false; onWaiting(); }
      };
      node.start(start);
      if (!playing) {
        playing = true;
        window.setTimeout(function () {
          if (current === generation && playing) { onPlaying(); }
        }, Math.max(0, (start - now) * 1000));
      }
    }

    function play(url) {
      stop();
      var current = generation;
      function fail(unsupported) {
        if (generation !== current) { return; }
        stop();
        onFailure(unsupported);
      }
      try {
        if (!context) { context = new AudioContext(); }
      } catch (error) { fail(true); return; }
      abort = new window.AbortController();
      context.resume().then(function () {
        if (generation !== current) { return; }
        if (context.state !== 'running') { fail(true); return; }
        return window.fetch(url, {credentials: 'same-origin', signal: abort.signal}).then(function (response) {
          if (generation !== current) { return; }
          if (!response.ok || !response.body) { fail(!response.body); return; }
          var reader = response.body.getReader();
          function read() {
            if (generation !== current) { return; }
            if (nextTime - context.currentTime > 0.45) {
              window.setTimeout(read, 80);
              return;
            }
            reader.read().then(function (packet) {
              if (generation !== current) { return; }
              if (packet.done) { fail(false); return; }
              schedule(packet.value, current);
              read();
            }).catch(function () { fail(false); });
          }
          read();
        });
      }).catch(function () { fail(true); });
    }

    return {play: play, stop: stop, time: time};
  };
}());
