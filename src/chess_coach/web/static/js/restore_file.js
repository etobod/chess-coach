/* Restore page, backup file picker: the native input is visually hidden (it stays
   focusable and required), its second label opens the picker, and the name line shows
   the chosen file in place of the browser's own words. Without scripts the native
   input stays as it is and the form posts the same way. */
(function () {
  document.documentElement.classList.add("has-js");

  function show(input) {
    var picker = input.parentNode;
    var name = picker && picker.querySelector("[data-restore-name]");
    if (!name) return;
    var file = input.files && input.files.length ? input.files[0] : null;
    name.textContent = file ? file.name : name.getAttribute("data-empty");
    name.classList.toggle("restore__name--chosen", !!file);
  }

  document.addEventListener("change", function (event) {
    var input = event.target;
    if (input.matches && input.matches("[data-restore-input]")) show(input);
  });

  /* a page brought back by Back may keep the chosen file: draw its name again */
  window.addEventListener("pageshow", function () {
    var inputs = document.querySelectorAll("[data-restore-input]");
    for (var i = 0; i < inputs.length; i++) show(inputs[i]);
  });
})();
