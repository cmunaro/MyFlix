/* Keep the artist song rail in the same page as new releases are read. */
(function () {
  var dispose;
  function init() {
    if (dispose) { dispose(); dispose = null; }
    var rail = document.getElementById('spotify-artist-songs');
    var button = document.getElementById('spotify-songs-next');
    var status = document.getElementById('spotify-songs-status');
    if (!rail || !button || !status) { return; }
    var next = button.getAttribute('data-song-page');
    var restore = /^#spotify-song-[a-zA-Z0-9]{22}$/.test(location.hash) ? location.hash.slice(1) : '';
    var loading = false;
    var failed = false;
    var request;

    function notice(message) {
      status.textContent = message;
      status.hidden = !message;
    }

    function maybeLoad() {
      if (!failed && !loading && next &&
          (restore || document.activeElement === button || button.getBoundingClientRect().top < window.innerHeight + 240)) {
        load();
      }
    }

    function load() {
      if (loading || !next) { return; }
      loading = true;
      failed = false;
      button.textContent = 'Load more songs';
      notice('Loading songs…');
      request = new XMLHttpRequest();
      request.open('GET', next);
      request.timeout = 25000;
      request.onreadystatechange = function () {
        if (request.readyState !== 4) { return; }
        loading = false;
        if (request.status !== 200) {
          failed = true;
          button.textContent = 'Retry loading songs';
          notice(request.status === 401 ? 'Sign in again to load songs.' : 'Songs couldn’t load.');
          return;
        }

        var page = document.createElement('div');
        page.innerHTML = request.responseText;
        var cursor = page.querySelector('[data-next-song-page]');
        next = cursor ? cursor.getAttribute('data-next-song-page') : '';
        var rows = page.querySelectorAll('[data-card]');
        var first;
        for (var index = 0; index < rows.length; index += 1) {
          var row = rows[index];
          if (document.getElementById(row.id)) { continue; }
          row.querySelector('.spotify-track-number').textContent = rail.children.length + 1;
          rail.appendChild(row);
          first = first || row;
        }

        var selected = restore && document.getElementById(restore);
        restore = '';
        notice('');
        if (selected) { selected.focus(); }
        else if (document.activeElement === button && first) { first.focus(); }
        if (!next) {
          if (document.activeElement === button) {
            var fallback = rail.lastElementChild || document.querySelector('[data-initial-focus]');
            if (fallback) { fallback.focus(); }
          }
          button.hidden = true;
          if (!rail.firstElementChild) { notice('Spotify returned no songs.'); }
        }
        maybeLoad();
      };
      request.send();
    }

    button.addEventListener('focus', maybeLoad);
    button.addEventListener('click', load);
    window.addEventListener('scroll', maybeLoad);
    window.addEventListener('resize', maybeLoad);
    maybeLoad();
    dispose = function () {
      window.removeEventListener('scroll', maybeLoad);
      window.removeEventListener('resize', maybeLoad);
      if (loading) {
        request.onreadystatechange = null;
        request.abort();
      }
    };
  }
  document.addEventListener('spotifybrowse', init);
  init();
}());
