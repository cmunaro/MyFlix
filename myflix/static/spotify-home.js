/* Keep the featured artwork in sync with the focused shortcut. */
(function () {
  function showFeature(card) {
    var type = card && card.getAttribute('data-spotify-kind');
    if (!type) { return; }
    var title = document.getElementById('spotify-feature-title');
    var kind = document.getElementById('spotify-feature-kind');
    var artwork = document.getElementById('spotify-feature-art');
    title.textContent = card.querySelector('strong').textContent;
    kind.textContent = type.charAt(0).toUpperCase() + type.slice(1);
    var source = card.querySelector('img').getAttribute('src');
    artwork.hidden = !source;
    if (source) { artwork.src = source; }
    else { artwork.removeAttribute('src'); }
  }

  document.addEventListener('focusin', function (event) { showFeature(event.target); });
  showFeature(document.activeElement);
}());
