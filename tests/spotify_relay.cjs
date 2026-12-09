const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const timers = [];
const events = {};
const commands = [];
const diagnostics = [];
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
const screen = {getAttribute: name => name === 'data-relay-diagnostics' ? '/diagnostics' : '/spotify/player/relay-audio/test/0.mp3'};
const document = {
  getElementById: name => name === 'spotify-relay-audio' ? audio : screen,
  querySelector: () => ({getAttribute: () => 'csrf'})
};
class XMLHttpRequest {
  open(method, url) { this.method = method; this.url = url; }
  setRequestHeader() {}
  send(body) {
    if (this.url === '/diagnostics') {
      diagnostics.push(JSON.parse(body));
      return;
    }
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
assert.match(diagnostics[0][0], /^\d+ relay-audio-playing$/);
events.playing();
assert.equal(diagnostics.length, 1, 'Report only the first playing event of a stream');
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

let source;
let channel;
const appended = [];
class MediaSource {
  static isTypeSupported(type) { return type === 'audio/mpeg'; }
  constructor() { source = this; }
  addEventListener(name, callback) { this[name] = callback; }
  addSourceBuffer() {
    return {addEventListener() {}, appendBuffer(bytes) { appended.push([...bytes]); }};
  }
}
window.MediaSource = MediaSource;
window.URL = {createObjectURL: () => 'blob:relay', revokeObjectURL() {}};
window.EventSource = class {
  constructor(url) { this.url = url; channel = this; }
  close() { this.closed = true; }
};
window.atob = atob;
window.clearTimeout = () => {};
vm.runInNewContext(fs.readFileSync('myflix/static/spotify-relay-media.js', 'utf8'), {window});
const fastPlayer = window.MyFlixSpotifyRelay('/control', () => {}, () => {});
fastPlayer.play(track);
assert.equal(audio.src, 'blob:relay');
source.sourceopen();
assert.equal(channel.url, '/spotify/player/relay-audio/test/1.events');
channel.onmessage({data: 'AQID'});
assert.deepEqual(appended, [[1, 2, 3]]);
events.playing();
assert.match(diagnostics.at(-1)[0], /^\d+ relay-mse-first-chunk$/);
assert.match(diagnostics.at(-1)[1], /^\d+ relay-mse-playing$/);
channel.onerror();
assert.ok(channel.closed);
assert.equal(audio.src, '/spotify/player/relay-audio/test/2.mp3');
assert.equal(commands.at(-1).action, 'resume');
fastPlayer.play(track);
assert.equal(audio.src, 'blob:relay', 'A fallback affects only its own stream');
console.log('Spotify relay passed: TV audio clock, monotonic progress, resume position and explicit seek.');
