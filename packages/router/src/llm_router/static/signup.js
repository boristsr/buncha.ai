// Live password feedback on the sign-up form, moved out of `signup.html`'s inline `<script>` by #281
// so a strict `script-src 'self'` needs no `'unsafe-inline'`.
//
// The minimum length is no longer interpolated into the script: the input carries it as
// `data-min-password-len` beside the `minlength` the browser enforces, and both are written from the
// same template variable, so the message this script prints cannot drift from the constraint the form
// actually applies. That is the reason for the attribute rather than a second number in a JS file —
// the length is a setting (`MIN_PASSWORD_LEN` in `llm_router.security`), and a script written once
// would freeze it.
//
// Enhancement only: the form has `minlength` and a server-side check, so a browser without this
// script is refused at submit with the same wording, and this only moves that explanation from the
// submit response to the moment the operator types.
(function () {
  "use strict";
  var pw = document.querySelector('input[name="password"]');
  var live = document.querySelector(".pw-live");
  if (!pw || !live) return;
  var min = parseInt(pw.getAttribute("data-min-password-len") || "0", 10);
  if (!min) return;
  function check() {
    var ok = pw.value.length >= min;
    pw.setAttribute("aria-invalid", ok ? "false" : "true");
    live.textContent = ok ? "" : "Password must be at least " + min + " characters.";
  }
  pw.addEventListener("input", check);
  pw.addEventListener("blur", check);
})();
