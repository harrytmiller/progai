// All page behaviour lives in this one file. Templates never contain inline
// JavaScript (no onclick=, no <script> blocks), so the Content-Security-Policy
// can forbid inline scripts and a name like  x');alert(1);('  is just text.
(function () {
  'use strict';
  document.documentElement.classList.add('js');

  // Mobile menu: one button that says its state; Escape or a link closes it.
  var bar = document.querySelector('[data-nav]');
  var toggle = document.querySelector('[data-nav-toggle]');
  if (bar && toggle) {
    var setOpen = function (open) {
      bar.classList.toggle('is-open', open);
      toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
      toggle.setAttribute('aria-label', open ? 'Close menu' : 'Menu');
    };
    toggle.addEventListener('click', function () { setOpen(!bar.classList.contains('is-open')); });
    document.addEventListener('keydown', function (e) { if (e.key === 'Escape') { setOpen(false); } });
    bar.addEventListener('click', function (e) { if (e.target.closest('nav a')) { setOpen(false); } });
  }

  document.addEventListener('submit', function (event) {
    var form = event.target;
    var message = form.getAttribute('data-confirm');
    if (message && !window.confirm(message)) {
      event.preventDefault();
      return;
    }
    // Stop double submissions: disable the buttons once the form is sent.
    if ((form.method || '').toLowerCase() === 'post') {
      if (form.dataset.submitted === '1') { event.preventDefault(); return; }
      form.dataset.submitted = '1';
      Array.prototype.forEach.call(form.querySelectorAll('button[type=submit], button:not([type])'),
        function (button) {
          button.disabled = true;
          if (button.dataset.busyText) { button.textContent = button.dataset.busyText; }
        });
    }
  });

  document.addEventListener('change', function (event) {
    var el = event.target;
    // Registration: the ID field is a student number or a staff ID, by role
    if (el.hasAttribute && el.hasAttribute('data-id-label') && el.form) {
      var text = el.form.querySelector('[data-id-label-text]');
      if (text) { text.textContent = el.getAttribute('data-id-label'); }
    }
    if (el.hasAttribute && el.hasAttribute('data-autosubmit') && el.form) {
      el.form.submit();
    }
    // Booking search: opening hours differ by day, so reload the start times.
    if (el.id === 'date' && el.form && el.form.id === 'search') {
      var params = new URLSearchParams(new FormData(el.form));
      params.delete('start');
      window.location = '?' + params.toString();
    }
  });

  document.addEventListener('click', function (event) {
    var button = event.target.closest ? event.target.closest('[data-copy]') : null;
    if (!button) { return; }
    var target = document.getElementById(button.getAttribute('data-copy'));
    if (target && navigator.clipboard) {
      navigator.clipboard.writeText(target.textContent.trim()).then(function () {
        button.textContent = 'Copied';
      });
    }
  });
})();
