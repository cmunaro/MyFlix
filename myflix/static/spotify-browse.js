/* Keep playback mounted while the TV browses another Spotify list. */
(function () {
  if (!window.DOMParser || !window.history || !history.pushState) { return; }
  var pending;
  var main = document.querySelector('main');

  function browse(url, push, link) {
    var target = document.createElement('a');
    target.href = url;
    if (target.pathname !== '/spotify' || target.host !== location.host || target.protocol !== location.protocol) {
      return false;
    }
    if (pending) {
      pending.onload = pending.onerror = pending.ontimeout = null;
      pending.abort();
    }
    var request = new XMLHttpRequest();
    pending = request;
    request.open('GET', target.href);
    request.timeout = 20000;
    request.onerror = request.ontimeout = function () { location.href = target.href; };
    request.onload = function () {
      pending = null;
      var page = new DOMParser().parseFromString(request.responseText, 'text/html');
      var content = page.querySelector('main .spotify-content');
      if (request.status !== 200 || !content) { location.href = target.href; return; }
      var player = page.getElementById('spotify-player-screen');
      var embed = player && player.getAttribute('data-start-embed');
      if (embed) {
        if (link && window.MyFlixSpotifyOpen) {
          window.MyFlixSpotifyOpen(link, embed, player.getAttribute('data-start-details'));
        } else {
          location.href = request.responseURL || target.href;
        }
        return;
      }
      if (push) { history.pushState(null, '', (request.responseURL || target.href).split('#')[0] + target.hash); }
      main.innerHTML = '';
      main.appendChild(document.importNode(content, true));
      ['.spotify-tab', '.spotify-search-form', '.spotify-account-link'].forEach(function (selector) {
        var old = document.querySelector(selector);
        var replacement = page.querySelector(selector);
        if (old && replacement) { old.parentNode.replaceChild(document.importNode(replacement, true), old); }
      });
      window.scrollTo(0, 0);
      var event = document.createEvent('Event');
      event.initEvent('spotifybrowse', false, false);
      document.dispatchEvent(event);
      window.MyFlixTV.refreshShelves();
      window.MyFlixTV.restoreBrowseFocus();
    };
    request.send();
    return true;
  }

  window.MyFlixSpotifyBrowse = function (url) { return browse(url, true); };
  window.addEventListener('popstate', function () {
    if (window.MyFlixSpotifyPlayerBack) { window.MyFlixSpotifyPlayerBack(); }
    browse(location.href, false);
  });
  document.addEventListener('submit', function (event) {
    var form = event.target;
    if (!form.classList.contains('spotify-search-form')) { return; }
    var url = form.action + '?q=' + encodeURIComponent(form.elements.q.value);
    var kind = form.elements.kind;
    if (kind && kind.value) { url += '&kind=' + encodeURIComponent(kind.value); }
    if (browse(url, true)) { event.preventDefault(); }
  });
  document.addEventListener('click', function (event) {
    if (event.defaultPrevented || event.button > 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) { return; }
    var link = event.target;
    while (link && link.tagName !== 'A') { link = link.parentNode; }
    if (link && !link.target && browse(link.href, true, link)) { event.preventDefault(); }
  });
}());
