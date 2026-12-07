/* Keep the featured artwork in sync with the focused shortcut. */
(function () {
  var title = document.getElementById('spotify-feature-title');
  var kind = document.getElementById('spotify-feature-kind');
  var artwork = document.getElementById('spotify-feature-art');

  function showFeature(card) {
    var type = card && card.getAttribute('data-spotify-kind');
    if (!type) { return; }
    title.textContent = card.querySelector('strong').textContent;
    kind.textContent = type.charAt(0).toUpperCase() + type.slice(1);
    artwork.src = card.querySelector('img').src;
  }

  document.addEventListener('focusin', function (event) { showFeature(event.target); });
  showFeature(document.activeElement);
}());
