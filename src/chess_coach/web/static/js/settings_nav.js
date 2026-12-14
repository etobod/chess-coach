/* Settings: one heading at a time, a nav that follows the reader.
   The hash names a section (#group-ai) or a heading (#heading-ai); the heading holding it opens and the
   others get `hidden`. No hash opens the first heading. A hash outside the headings (the skip link's #main)
   leaves the open heading as it is. An htmx save swaps a section inside its heading, so the heading
   stays open. Without this script every heading shows and the side list is plain anchors. */
(function () {
  "use strict";

  var root = document.querySelector("[data-settings]");
  if (!root) return;
  var headings = Array.prototype.slice.call(root.querySelectorAll("[data-heading]"));
  if (!headings.length) return;
  var headingLinks = Array.prototype.slice.call(root.querySelectorAll("[data-nav-heading]"));
  var sectionLinks = Array.prototype.slice.call(root.querySelectorAll("[data-nav-section]"));
  var nav = root.querySelector(".settings__nav");
  var picker = root.querySelector("[data-settings-picker]");
  var select = picker && picker.querySelector("select");
  var open = null;
  var queued = false;
  var marked = null;
  var refusedId = root.getAttribute("data-refused");

  root.setAttribute("data-nav-ready", "");
  if (picker) picker.hidden = false;

  function targetOf(hash) {
    if (!hash || hash.length < 2) return null;
    var id;
    try { id = decodeURIComponent(hash.slice(1)); } catch (e) { id = hash.slice(1); }
    return document.getElementById(id);
  }

  function headingOf(element) {
    return element && element.closest ? element.closest("[data-heading]") : null;
  }

  function show(heading) {
    open = heading;
    headings.forEach(function (h) { h.hidden = h !== heading; });
    headingLinks.forEach(function (a) {
      if (a.getAttribute("data-nav-heading") === heading.id) a.setAttribute("aria-current", "true");
      else a.removeAttribute("aria-current");
    });
  }

  /* the open heading's sections, in page order */
  function openSections() {
    return open ? Array.prototype.slice.call(open.querySelectorAll(".settings-group")) : [];
  }

  /* the section being read: the last one whose top has passed a third of the window */
  function mark() {
    queued = false;
    var sections = openSections();
    if (!sections.length) return;
    var line = window.innerHeight / 3;
    var atEnd = window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 1;
    var current = sections[0];
    sections.forEach(function (s) {
      if (s.getBoundingClientRect().top <= line) current = s;
    });
    if (atEnd) {
      var hashed = targetOf(location.hash);
      var held = hashed && hashed.closest ? hashed.closest(".settings-group") : null;
      current = held && sections.indexOf(held) >= 0 ? held : sections[sections.length - 1];
    }
    var moved = current !== marked;
    marked = current;
    sectionLinks.forEach(function (a) {
      if (a.hash === "#" + current.id) {
        a.setAttribute("aria-current", "location");
        if (moved) keepInNav(a);
      } else {
        a.removeAttribute("aria-current");
      }
    });
    if (select && select.value !== current.id) select.value = current.id;
  }

  /* the side list scrolls on its own: keep the marked item in it, without moving the page */
  function keepInNav(link) {
    if (!nav || nav.scrollHeight <= nav.clientHeight) return;
    var box = nav.getBoundingClientRect();
    var rect = link.getBoundingClientRect();
    if (rect.top < box.top) nav.scrollTop += rect.top - box.top;
    else if (rect.bottom > box.bottom) nav.scrollTop += rect.bottom - box.bottom;
  }

  function queue() {
    if (!queued) { queued = true; window.requestAnimationFrame(mark); }
  }

  /* open the heading the hash points into and bring the target into view */
  function follow(scroll) {
    var target = targetOf(location.hash);
    if (!location.hash && refusedId) {
      /* a refused save drawn as a whole page has no hash: the page names the refused section once */
      var refused = document.getElementById(refusedId);
      refusedId = null;
      if (refused) { target = refused; scroll = true; }
    }
    var heading = headingOf(target);
    if (!heading) {
      if (!open) show(headings[0]);
      queue();
      return;
    }
    show(heading);
    if (scroll) target.scrollIntoView({ block: "start" });
    queue();
  }

  /* a link or a choice that names the hash already there gets no hashchange: follow it by hand */
  function go(id) {
    if (location.hash === "#" + id) follow(true);
    else location.hash = id;
  }

  headingLinks.concat(sectionLinks).forEach(function (a) {
    a.addEventListener("click", function (event) {
      if (a.hash === location.hash) {
        event.preventDefault();
        follow(true);
      }
    });
  });

  if (select) {
    select.addEventListener("change", function () { go(select.value); });
  }

  window.addEventListener("hashchange", function () { follow(true); });
  window.addEventListener("scroll", queue, { passive: true });
  window.addEventListener("resize", queue);
  document.body.addEventListener("htmx:afterSettle", queue);

  follow(Boolean(location.hash));
})();
