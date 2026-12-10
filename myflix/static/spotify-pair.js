// Poll from the TV session that requested the QR code.
(function () {
  var panel = document.getElementById('spotify-pair');
  var message = document.getElementById('spotify-pair-status');
  var image = document.getElementById('spotify-pair-qr');
  var steps = panel.querySelector('.spotify-pair-steps');
  var csrf = document.querySelector('meta[name="csrf-token"]').content;
  var messages = {
    expired: 'This code has expired. Get a new code to try again.',
    cancelled: 'Sign-in was cancelled on your phone.',
    failed: 'Spotify couldn’t finish signing in. Get a new code to try again.'
  };

  function retry() { window.setTimeout(poll, 2000); }
  function poll() {
    var xhr = new XMLHttpRequest();
    xhr.open('POST', panel.getAttribute('data-status-url'), true);
    xhr.setRequestHeader('X-CSRF-Token', csrf);
    xhr.timeout = 6000;
    xhr.onerror = xhr.ontimeout = retry;
    xhr.onload = function () {
      if (xhr.status !== 200) { retry(); return; }
      var state;
      try { state = JSON.parse(xhr.responseText).status; }
      catch (error) { retry(); return; }
      if (state === 'ready') {
        window.location.replace(panel.getAttribute('data-return-url'));
      } else if (messages[state]) {
        if (image) { image.hidden = true; image.style.display = 'none'; }
        if (steps) { steps.hidden = true; }
        message.textContent = messages[state];
      } else {
        if (state === 'checking') { message.textContent = 'Completing sign-in…'; }
        retry();
      }
    };
    xhr.send();
  }
  retry();
}());
