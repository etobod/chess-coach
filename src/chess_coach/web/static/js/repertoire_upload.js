/* Settings, repertoire files: one button opens the file picker and the choice is sent
   at once. Without scripts the native file input and its Upload button stay.
   While the upload runs, htmx disables every control of the section (the form's
   hx-disabled-elt), so no second file, Save or Remove can start until it ends. */
(function () {
  document.documentElement.classList.add("has-js");

  /* delegated, so the rows keep working after htmx swaps the section */
  document.addEventListener("click", function (event) {
    var pick = event.target.closest && event.target.closest("[data-repertoire-pick]");
    if (!pick) return;
    var input = document.getElementById(pick.getAttribute("data-repertoire-pick"));
    if (input) input.click();
  });

  document.addEventListener("change", function (event) {
    var input = event.target;
    if (!input.matches || !input.matches("[data-repertoire-input]")) return;
    if (!input.files || !input.files.length) return;
    var form = input.form;
    if (!form) return;
    var pick = form.querySelector("[data-repertoire-pick]");
    if (pick) pick.setAttribute("aria-busy", "true");
    if (form.requestSubmit) form.requestSubmit();
    else form.submit();
  });

  /* a request that ends without a swap (network error, stale CSRF token, server error)
     frees the button, forgets the chosen file so the same one can be picked again,
     and says so in the row */
  document.addEventListener("htmx:afterRequest", function (event) {
    var form = event.detail && event.detail.elt;
    if (!form || !form.matches || !form.matches("form[data-repertoire-error]")) return;
    if (!document.contains(form)) return; /* swapped: the new section is drawn already */
    var pick = form.querySelector("[data-repertoire-pick]");
    if (pick) pick.removeAttribute("aria-busy");
    var input = form.querySelector("[data-repertoire-input]");
    if (input) input.value = "";
    if (event.detail.successful) return;
    var status = form.querySelector(".repertoire-file__status");
    if (status) {
      status.textContent = form.getAttribute("data-repertoire-error");
      status.classList.add("repertoire-file__status--error");
      status.setAttribute("role", "alert");
    }
  });
})();
