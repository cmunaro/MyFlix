const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const script = fs.readFileSync('myflix/static/spotify.js', 'utf8');
const origin = 'https://open.spotify.com';

function playerFixture(embedOnly = false, initial = {}, remote = false) {
  const elements = new Map();
  const listeners = {};
  const actions = [];
  let stateChanged;
  let tick;
  let current = 0;
  let playing = false;
  let focused;
  let embed;
  let previewFrame;
  let browseFocusRestored = false;
  const messages = [];

  function element(attributes = {}) {
    const handlers = {};
    return {
      hidden: true,
      textContent: '',
      addEventListener(name, callback) { handlers[name] = callback; },
      click() { handlers.click(); },
      focus() { focused = this; },
      querySelector() { return {textContent: 'Song'}; },
      getAttribute(name) { return attributes[name] || null; },
      hasAttribute(name) { return Object.hasOwn(attributes, name); },
      setAttribute(name, value) { attributes[name] = value; },
      removeAttribute(name) { delete attributes[name]; }
    };
  }
  const trackIds = ['A', 'B', 'C'].map(letter => letter.repeat(22));
  const rail = element({'data-rail': ''});
  const tracks = trackIds.map(id => Object.assign(element({
    'data-spotify-embed': origin + '/embed/track/' + id,
    'data-spotify-details': '/details'
  }), {tagName: 'A', parentNode: rail}));
  rail.querySelectorAll = () => tracks;
  const album = Object.assign(element({
    'data-spotify-embed': origin + '/embed/album/' + trackIds[0],
    'data-spotify-details': '/details'
  }), {tagName: 'A'});
  const episode = Object.assign(element({
    'data-spotify-embed': origin + '/embed/episode/' + 'E'.repeat(22),
    'data-spotify-details': '/episode-details'
  }), {tagName: 'A'});
  const screen = element({...initial, ...(embedOnly ? {} : {
    'data-relay-control': '/relay', 'data-saved-url': '/track/TRACK_ID/saved'
  })});
  elements.set('spotify-player-screen', screen);
  const embedWindow = {postMessage(message) { messages.push(message.command); }};
  elements.set('spotify-embed', {
    cloneNode() { previewFrame = {contentWindow: embedWindow}; return previewFrame; },
    parentNode: {replaceChild(frame) { embed = frame.src; }}
  });
  const document = {
    body: {classList: {add() {}, remove() {}}, contains: () => true},
    getElementById(name) {
      if (!elements.has(name)) { elements.set(name, element()); }
      return elements.get(name);
    },
    querySelector() { return element({content: 'csrf'}); },
    addEventListener(name, callback) { listeners[name] = callback; }
  };
  const window = {
    addEventListener(name, callback) { listeners[name] = callback; },
    clearTimeout() {},
    setTimeout(callback, delay) { if (delay === 0) { callback(); } },
    setInterval(callback) { tick = callback; },
    MyFlixSpotifyRelay(url, onState) {
      stateChanged = onState;
      return {
        play(uri) { actions.push(uri); current = 0; playing = true; },
        pause() { actions.push('pause'); playing = false; },
        resume() { playing = true; },
        close() { playing = false; },
        isPlaying() { return playing; },
        position() { return current; },
        repeat(enabled, complete) { complete(true); }
      };
    }
  };
  if (remote) {
    window.MyFlixTV = {
      isTV: true,
      restoreBrowseFocus() { browseFocusRestored = true; }
    };
  }
  class XMLHttpRequest { open() {} send() {} }
  vm.runInNewContext(script, {window, document, XMLHttpRequest});

  return {
    trackIds, actions,
    select(index) {
      const target = index === 'episode' ? episode : index === 'album' ? album : tracks[index];
      listeners.click({target, preventDefault() {}});
    },
    click(name) { document.getElementById('spotify-' + name).click(); },
    ready() { listeners.message({origin, source: embedWindow, data: {type: 'ready'}}); },
    get embed() { return embed; },
    get hidden() { return screen.hidden; },
    get episodeFocused() { return focused === episode; },
    get playbackFocused() { return focused === document.getElementById('spotify-playback'); },
    get browseFocusRestored() { return browseFocusRestored; },
    focusPreview() {
      focused = document.activeElement = previewFrame;
      listeners.blur();
    },
    messages,
    state(position, repeat = 0) { stateChanged({paused: !playing, position, duration: 10000, repeat_mode: repeat}); },
    clock(position) { current = position; tick(); }
  };
}

const player = playerFixture();
const [first, second, third] = player.trackIds.map(id => 'spotify:track:' + id);
player.select(0);
player.state(10000);
player.clock(9800);
assert.deepEqual(player.actions, [first], 'Wait for the TV to finish the buffered audio');
player.clock(10000);
player.clock(10000);
assert.deepEqual(player.actions, [first, second], 'Advance once, using the next song on the same rail');

player.state(9800);
player.click('playback');
player.clock(10000);
assert.deepEqual(player.actions, [first, second, 'pause'], 'Pausing near the end must not advance');
player.click('playback');
player.clock(10000);
assert.equal(player.actions.at(-1), third);
player.state(10000);
player.click('repeat');
player.clock(10000);
assert.equal(player.actions.at(-1), third, 'Repeat takes precedence');
player.click('repeat');
player.clock(10000);
assert.equal(player.actions.at(-1), 'pause', 'Stop at the end of the rail');

const album = playerFixture();
album.select('album');
album.state(10000);
album.clock(10000);
assert.equal(album.actions.length, 1, 'Spotify advances its own album playback');
console.log('Spotify autoplay passed: TV audio clock, queue order, pause, repeat and album playback.');

const podcast = playerFixture(true);
podcast.select('episode');
assert.equal(podcast.hidden, false);
assert.equal(podcast.embed, origin + '/embed/episode/' + 'E'.repeat(22));
podcast.ready();
assert.deepEqual(podcast.messages, ['load_complete_ack', 'resume']);
podcast.click('close');
assert.equal(podcast.messages.at(-1), 'pause');
assert.equal(podcast.hidden, true);
assert.equal(podcast.episodeFocused, true);

const signedOutPreview = playerFixture(true, {'data-saved-url': '/track/TRACK_ID/saved'}, true);
signedOutPreview.select(0);
signedOutPreview.focusPreview();
assert(signedOutPreview.playbackFocused, 'Preview iframe cannot keep the remote focus');
signedOutPreview.click('close');
signedOutPreview.focusPreview();
assert(signedOutPreview.browseFocusRestored, 'A hidden preview cannot keep focus off the shelves');

const browseScript = fs.readFileSync('myflix/static/spotify-browse.js', 'utf8');
const browseListeners = {};
const playlistLink = {tagName: 'A', href: 'https://myflix.test/spotify?playlist=' + 'P'.repeat(22)};
const playlistEmbed = origin + '/embed/playlist/' + 'P'.repeat(22);
const directPlaylist = {
  'data-start-embed': origin + '/embed/playlist/37i9dQZF1DXcBWIGoYBM5M',
  'data-start-details': '/playlist-details'
};
const direct = playerFixture(true, {...directPlaylist, 'data-start-autoplay': '1'});
assert.deepEqual(direct.messages, [], 'Wait for the embedded player to be ready');
direct.ready();
assert.deepEqual(direct.messages, ['load_complete_ack', 'resume']);
direct.ready();
assert.deepEqual(direct.messages, ['load_complete_ack', 'resume', 'load_complete_ack']);

const manual = playerFixture(true, directPlaylist);
manual.click('playback');
manual.ready();
assert.deepEqual(manual.messages, ['load_complete_ack', 'resume'], 'Keep a Play press made before the iframe is ready');
const fullDirect = playerFixture(false, {...directPlaylist, 'data-start-autoplay': '1'});
assert.deepEqual(fullDirect.actions, ['spotify:playlist:37i9dQZF1DXcBWIGoYBM5M']);

const opened = [];
let prevented = false;
const browseDocument = {
  querySelector() { return {}; },
  createElement() { return new URL('https://myflix.test/spotify'); },
  addEventListener(name, callback) { browseListeners[name] = callback; }
};
class BrowseRequest {
  open() {}
  send() { this.status = 200; this.onload(); }
}
class BrowseParser {
  parseFromString() {
    return {
      querySelector() { return {}; },
      getElementById() {
        return {getAttribute: name => name === 'data-start-embed' ? playlistEmbed : '/playlist-details'};
      }
    };
  }
}
const browseHistory = {pushState() { assert.fail('Keep the original page and URL under the player'); }};
vm.runInNewContext(browseScript, {
  window: {addEventListener() {}, history: browseHistory, DOMParser: BrowseParser,
    MyFlixSpotifyOpen(...args) { opened.push(args); }},
  document: browseDocument, history: browseHistory, location: new URL('https://myflix.test/spotify'),
  XMLHttpRequest: BrowseRequest, DOMParser: BrowseParser
});
browseListeners.click({target: playlistLink, button: 0, preventDefault() { prevented = true; }});
assert.equal(prevented, true);
assert.deepEqual(opened, [[playlistLink, playlistEmbed, '/playlist-details']]);

const pagination = fs.readFileSync('myflix/static/spotify-artist.js', 'utf8');
const requests = [];
const paginationEvents = {};
const attributes = {'data-spotify-page': '/episodes?offset=25'};
let nearBottom = false;
const episodeLoader = {
  getAttribute: name => attributes[name],
  setAttribute(name, value) { attributes[name] = value; },
  removeAttribute(name) { delete attributes[name]; },
  getBoundingClientRect: () => ({top: nearBottom ? 650 : 1600}),
  addEventListener(name, callback) { paginationEvents[name] = callback; }
};
const episodeStatus = {};
const episodeRail = {
  children: [],
  getAttribute: () => 'episodes',
  appendChild(row) { this.children.push(row); }
};
const paginationDocument = {
  activeElement: null,
  getElementById: () => null,
  addEventListener() {},
  querySelector(selector) {
    return {'[data-spotify-list]': episodeRail, '[data-spotify-page]': episodeLoader,
      '[data-spotify-list-status]': episodeStatus}[selector];
  },
  createElement() { return {querySelector: () => null, querySelectorAll: () => [episodeRow]}; }
};
const episodeRow = {
  id: 'spotify-episode-' + 'E'.repeat(22),
  querySelector: () => null,
  focus() { paginationDocument.activeElement = this; }
};
class PageRequest {
  open(method, url) { this.url = url; }
  send() { requests.push(this); }
  finish(status) { this.status = status; this.readyState = 4; this.onreadystatechange(); }
}
vm.runInNewContext(pagination, {document: paginationDocument, location: {hash: ''}, XMLHttpRequest: PageRequest,
  window: {innerHeight: 720, addEventListener(name, callback) { paginationEvents[name] = callback; }}});
assert.equal(requests.length, 0, 'Wait until the bottom is close');
nearBottom = true;
paginationEvents.scroll();
paginationEvents.scroll();
assert.equal(requests.length, 1, 'Load automatically and avoid duplicate requests');
assert.equal(requests[0].url, '/episodes?offset=25');
requests[0].finish(502);
assert.equal(episodeLoader.textContent, 'Retry loading episodes');
paginationEvents.scroll();
assert.equal(requests.length, 1, 'Require an explicit retry after an error');
paginationDocument.activeElement = episodeLoader;
paginationEvents.click();
requests[1].finish(200);
assert.deepEqual(episodeRail.children, [episodeRow]);
assert.equal(paginationDocument.activeElement, episodeRow, 'Move TV focus to the first newly loaded episode');
assert.equal(episodeLoader.hidden, true, 'Stop loading at the end of the catalog');
