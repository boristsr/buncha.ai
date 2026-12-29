// #1229: the channel form's app-token field belongs to Gotify alone. A Discord webhook URL *is*
// the credential — anyone who can read the URL can post to it — so a Discord add carries no token,
// and `notify/channels.prepare_channel` refuses one ("a Discord webhook needs no token"). Showing
// the box for the provider that is the form's first option only invited filling in something the
// server would refuse.
//
// Enhancement only, and deliberately so: the markup renders the field **visible** — the state a
// browser running no script sees — and this only hides it while the selection says Discord. The
// server rule does not change, so a form submitted without this script is still refused with the
// same sentence, and the hint beside the form stays true in both states. Hiding on `discord`
// rather than showing on `gotify` is the future-safe direction: a provider added later that needs
// a token shows the field by default, where the reverse would hide a field it depends on.
//
// Moved out of `profile.html` as a file rather than an inline `<script>` because the strict
// `script-src 'self'` (security_headers.py) allows no inline code — the same move #281 made for
// signup.js.
(function () {
  "use strict";
  var form = document.querySelector('form[action="/profile/channels"]');
  if (!form) return;
  var provider = form.querySelector('select[name="provider"]');
  var tokenField = form.querySelector('label[for="channel-token"]');
  if (!provider || !tokenField) return;
  function sync() {
    tokenField.hidden = provider.value === "discord";
  }
  provider.addEventListener("change", sync);
  sync();
})();
