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
    document.addEventListener('keydown', function (e) { if (e.key === 'Escape' && bar.classList.contains('is-open')) { setOpen(false); toggle.focus(); } });
    bar.addEventListener('click', function (e) { if (e.target.closest('nav a')) { setOpen(false); } });
  }

  // A scrolling tab strip opens with the current tab in view (QA-02: at 320 px
  // the chosen category could start off-screen).
  document.querySelectorAll('.tabs').forEach(function (strip) {
    var current = strip.querySelector('[aria-current]');
    if (current && strip.scrollWidth > strip.clientWidth) {
      strip.scrollLeft = current.offsetLeft - strip.offsetLeft - 16;
    }
  });

  // My account: one section at a time. Without this script every section shows.
  var accountTabs = document.querySelector('[data-account-tabs]');
  if (accountTabs) {
    var panels = Array.prototype.slice.call(document.querySelectorAll('[data-account-panel]'));
    var showPanel = function () {
      var target = location.hash && document.getElementById(location.hash.slice(1));
      var panel = (target && target.closest('[data-account-panel]')) || panels[0];
      panels.forEach(function (p) { p.hidden = p !== panel; });
      accountTabs.querySelectorAll('a').forEach(function (a) {
        if (a.getAttribute('href') === '#' + panel.id) a.setAttribute('aria-current', 'page');
        else a.removeAttribute('aria-current');
      });
      if (target && target !== panel) target.scrollIntoView();
    };
    showPanel();
    window.addEventListener('hashchange', showPanel);
  }

  const drawerBreakpoint = window.matchMedia('(max-width: 860px)');
  const responsivePanels = document.querySelectorAll('.workspace-menu, .filter-panel');
  function sizePanels() {
    responsivePanels.forEach(panel => { panel.open = !drawerBreakpoint.matches; });
  }
  sizePanels();
  drawerBreakpoint.addEventListener('change', sizePanels);

  document.querySelectorAll('[data-admin-nav-group]').forEach(group => {
    const key = 'campus-atlas:admin-nav:' + group.dataset.adminNavGroup;
    try {
      const saved = sessionStorage.getItem(key);
      if (saved !== null) group.open = saved === 'open';
    } catch {
      // The native disclosure still works when browser storage is unavailable.
      return;
    }
    group.addEventListener('toggle', () => {
      try {
        sessionStorage.setItem(key, group.open ? 'open' : 'closed');
      } catch {
        // Leave the current page's state intact if storage is unavailable.
      }
    });
  });

  const dialog = document.querySelector('.confirm-dialog');
  document.querySelectorAll('[data-dismiss-flash]').forEach(button => {
    button.addEventListener('click', () => button.closest('.flash').remove());
  });
  let pendingAction = null;
  if (dialog) dialog.addEventListener('close', () => {
    const pending = pendingAction;
    pendingAction = null;
    if (dialog.returnValue === 'confirm' && pending) {
      pending.form.dataset.confirmed = '1';
      pending.form.requestSubmit(pending.submitter || undefined);
    }
  });

  document.addEventListener('submit', function (event) {
    var form = event.target;
    var message = event.submitter?.getAttribute('data-confirm') || form.getAttribute('data-confirm');
    if (message && !form.dataset.confirmed) {
      if (dialog && typeof dialog.showModal === 'function') {
        event.preventDefault();
        pendingAction = {form, submitter:event.submitter};
        dialog.querySelector('[data-confirm-message]').textContent = message;
        dialog.returnValue = 'cancel';
        dialog.showModal();
        return;
      }
      if (!window.confirm(message)) { event.preventDefault(); return; }
    }
    delete form.dataset.confirmed;
    // Stop double submissions: disable the buttons once the form is sent.
    if ((form.method || '').toLowerCase() === 'post') {
      if (form.dataset.submitted === '1') { event.preventDefault(); return; }
      form.dataset.submitted = '1';
      form.setAttribute('aria-busy', 'true');
      Array.prototype.forEach.call(form.querySelectorAll('button[type=submit], button:not([type])'),
        function (button) {
          // A named submitter carries the selected decision in the POST.
          if (button.disabled) return;
          button.dataset.beforeSubmit = button.textContent;
          if (!button.name) button.disabled = true;
          if (button.dataset.busyText) { button.textContent = button.dataset.busyText; }
        });
    }
  });

  window.addEventListener('pageshow', event => {
    if (!event.persisted) return;
    document.querySelectorAll('form[data-submitted]').forEach(form => {
      delete form.dataset.submitted;
      form.removeAttribute('aria-busy');
      form.querySelectorAll('[data-before-submit]').forEach(button => {
        button.disabled = false;
        button.textContent = button.dataset.beforeSubmit;
        delete button.dataset.beforeSubmit;
      });
    });
  });

  // Restore a filter's position after its normal server-rendered GET.
  const searchForm = document.getElementById('search');
  const viewKey = 'campus-atlas-search-view';
  function rememberFilter(control) {
    try {
      sessionStorage.setItem(viewKey, JSON.stringify({y:window.scrollY, name:control?.name || '', path:location.pathname}));
    } catch { /* Storage can be disabled. */ }
  }
  if (searchForm) searchForm.addEventListener('submit', event => rememberFilter(event.submitter));
  try {
    const saved = JSON.parse(sessionStorage.getItem(viewKey) || 'null');
    sessionStorage.removeItem(viewKey);
    if (location.hash === '#results-h') {
      const heading = document.getElementById('results-h');
      if (heading) heading.focus();
    } else if (saved && searchForm && location.pathname === saved.path) {
      const target = searchForm.elements.namedItem(saved.name) || searchForm.querySelector('button[type=submit]');
      target?.focus({preventScroll:true});
      requestAnimationFrame(() => window.scrollTo(0, saved.y));
    }
  } catch { /* Native navigation remains available. */ }

  var bookingForm = document.querySelector('[data-booking-form]');
  var syncBookingForm = function () {
    if (!bookingForm) return;
    var selected = bookingForm.querySelector('[data-resource-selection]:checked');
    var submit = bookingForm.querySelector('[data-booking-submit]');
    const drawer = bookingForm.querySelector('[data-booking-drawer]');
    if (drawer) {
      drawer.hidden = !selected;
      const name = selected?.closest('label').querySelector('.result-name');
      drawer.querySelector('[data-chosen-name]').textContent = name ? ' · ' + name.textContent : '';
    }
    var awaitingApproval = selected && selected.hasAttribute('data-approval');
    submit.textContent = awaitingApproval ? 'Request approval' : 'Confirm booking';
    submit.dataset.busyText = awaitingApproval ? 'Sending…' : 'Booking…';
    var kind = bookingForm.querySelector('[data-booking-kind]');
    if (!kind) return;
    var isLab = selected && selected.dataset.category === 'lab_classroom';
    kind.hidden = !isLab;
    kind.disabled = !isLab;
    if (!isLab) kind.querySelector('input[name=booking_type][value=""]').checked = true;
        var eventFields = kind.querySelector('[data-event-fields]');
        var isEvent = isLab && kind.querySelector('input[value=staff_event]').checked;

        eventFields.hidden = !isEvent;

        eventFields.querySelectorAll('input, select, textarea').forEach(function (field) {
          field.disabled = !isEvent;
    });
  };
  syncBookingForm();

  document.addEventListener('change', function (event) {
    var el = event.target;
    if (el.matches('[data-resource-selection]')) {
      var url = new URL(window.location.href);
      url.searchParams.set('resource_id', el.value);
      history.replaceState(history.state, '', url);
      var choice = document.querySelector('#search input[name=resource_id]');
      if (choice) choice.value = el.value;
      document.querySelectorAll('[data-booking-categories] a').forEach(function (link) {
        var target = new URL(link.href);
        target.searchParams.set('resource_id', el.value);
        link.href = target.href;
      });
      syncBookingForm();
    }
    if (el.name === 'booking_type') syncBookingForm();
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
      rememberFilter(el);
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
