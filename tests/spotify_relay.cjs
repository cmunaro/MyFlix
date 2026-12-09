const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const timers = [];
const events = {};
const commands = [];
let state;
const window = {setTimeout(callback) { timers.push(callback); }, addEventListener() {}};
const audio = {
  currentTime: 0,
  src: '',
  addEventListener(name, callback) { events[name] = callback; },
  getAttribute() { return this.src; },
  removeAttribute() { this.src = ''; },
  load() { this.currentTime = 0; },
  pause() {},
  play() { return Promise.resolve(); }
};
const screen = {getAttribute: () => '/spotify/player/relay-audio/test/0.mp3'};
const document = {
  getElementById: name => name === 'spotify-relay-audio' ? audio : screen,
  querySelector: () => ({getAttribute: () => 'csrf'})
};
class XMLHttpRequest {
  open(method) { this.method = method; }
  setRequestHeader() {}
  send(body) {
    if (this.method === 'POST') {
      commands.push(JSON.parse(body));
      this.status = 204;
    } else {
      this.status = 200;
      this.responseText = JSON.stringify(state);
    }
    this.onloadend();
  }
}
vm.runInNewContext(fs.readFileSync('myflix/static/spotify-relay.js', 'utf8'), {window, document, XMLHttpRequest});
const player = window.MyFlixSpotifyRelay('/control', () => {}, () => {});
assert.equal(commands.at(-1).action, 'prepare');

const track = 'spotify:track:0VjIjW4GlUZAMYd2vXMi3b';
function receive(epoch, position) {
  state = {ready: true, epoch, state: {paused: false, position, duration: 180000,
    track_window: {current_track: {uri: track}}}};
  timers.shift()();
}

player.play(track);
receive(1, 10000);
assert.equal(player.position(), 0, 'The track must stay at zero while the TV is buffering');
audio.currentTime = 1.1;
events.playing();
assert.equal(player.position(), 1100);
receive(1, 11000);
audio.currentTime = 1.05;
assert.equal(player.position(), 1100, 'A stale position must not move the playhead backwards');
audio.currentTime = 2;
assert.equal(player.position(), 2000);
player.pause();
assert.equal(player.position(), 2000);
player.resume();
assert.deepEqual(commands.at(-1), {action: 'resume', value: 2000, epoch: 3, audio: true, resume_uri: track});
assert.equal(player.position(), 2000);
audio.currentTime = .5;
assert.equal(player.position(), 2500);
player.seek(900);
assert.equal(player.position(), 900, 'A deliberate seek can move the playhead backwards');
assert.equal(audio.src, '/spotify/player/relay-audio/test/4.mp3');
player.close();
assert.equal(audio.src, '');

async function checkPCM() {
  const nodes = [];
  const callbacks = [];
  const frames = new Int16Array(4410 * 2).fill(16384);
  const bytes = new Uint8Array(frames.buffer);
  // Split a stereo frame across two fetch chunks.
  const packets = [bytes.slice(0, 3), bytes.slice(3)];
  let context;
  let ended = false;
  let cancelled = false;
  const playbackEvents = [];
  class AudioContext {
    constructor() { context = this; this.currentTime = 0; this.state = 'suspended'; }
    resume() { this.state = 'running'; return Promise.resolve(); }
    createBuffer(channels, count, rate) {
      assert.equal(channels, 2);
      assert.equal(count, 4410);
      assert.equal(rate, 44100);
      const sample = [new Float32Array(count), new Float32Array(count)];
      return {getChannelData: index => sample[index]};
    }
    createBufferSource() {
      const node = {connect() {}, disconnect() {}, start(at) { this.at = at; }, stop() { ended = true; }};
      nodes.push(node);
      return node;
    }
  }
  const window = {
    AudioContext, ReadableStream: function () {},
    AbortController: class { abort() { cancelled = true; } },
    setTimeout(callback) { callbacks.push(callback); },
    fetch: async () => ({ok: true, body: {getReader: () => ({read() {
      return packets.length ? Promise.resolve({value: packets.shift()}) : new Promise(() => {});
    }})}})
  };
  vm.runInNewContext(fs.readFileSync('myflix/static/spotify-pcm.js', 'utf8'), {window});
  const pcm = window.MyFlixSpotifyPCM(() => playbackEvents.push('playing'), () => playbackEvents.push('waiting'), assert.fail);
  pcm.play('/relay.pcm');
  await new Promise(setImmediate);
  assert.equal(nodes.length, 1);
  assert.equal(nodes[0].at, .095);
  assert.equal(nodes[0].buffer.getChannelData(0)[0], .5);
  assert.equal(pcm.time(), 0);
  callbacks.shift()();
  assert.deepEqual(playbackEvents, ['playing']);
  context.currentTime = .145;
  assert.ok(Math.abs(pcm.time() - .05) < .001);
  pcm.stop();
  assert.ok(cancelled && ended);
  assert.equal(pcm.time(), 0);
}

checkPCM().then(() => {
  console.log('Spotify relay passed: TV audio clock, resume position, explicit seek, and low-latency PCM.');
}).catch(error => { console.error(error); process.exitCode = 1; });
