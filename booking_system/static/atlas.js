// Enhance the illustrated explorer. The interval and category are ordinary GET controls.
(() => {
  const hero = document.querySelector('[data-atlas]');
  const form = document.getElementById('atlas-search');
  if (!hero || !form) return;
  const radios = [...hero.querySelectorAll('input[name=category]')];
  const pins = [...hero.querySelectorAll('[data-place]')];
  // device hotspots: positions come from data attributes (inline styles are blocked by the CSP)
  for (const spot of hero.querySelectorAll('[data-spot-x]')) {
    spot.style.setProperty('--spot-x', spot.dataset.spotX + '%');
    spot.style.setProperty('--spot-y', spot.dataset.spotY + '%');
  }
  const equipment = hero.querySelector('.atlas-equipment');
  const action = form.querySelector('[data-find-label]');
  const selected = () => radios.find(input => input.checked).value;
  function preview(key) {
    if (key === 'physical_device' && !equipment.hasAttribute('src')) {
      equipment.addEventListener('load', () => equipment.classList.add('is-ready'), {once:true});
      equipment.srcset = equipment.dataset.small + ' 640w, ' + equipment.dataset.source + ' 1440w';
      equipment.sizes = '(max-width:720px) 95vw, 66vw';
      equipment.src = equipment.dataset.source;
      equipment.hidden = false;
    }
    hero.dataset.view = key;
  }
  function commit(key) {
    radios.find(input => input.value === key).checked = true;
    action.textContent = key === 'physical_device' ? 'Find a device' : 'Find a room';
    preview(key);
  }
  function bindPreview(control, key) {
    control.addEventListener('pointerenter', event => {
      if (event.pointerType === 'mouse') preview(key);
    });
    control.addEventListener('pointerleave', () => preview(selected()));
    control.addEventListener('focus', () => preview(key));
    control.addEventListener('blur', () => preview(selected()));
  }
  for (const input of radios) {
    bindPreview(input, input.value);
    input.addEventListener('change', () => commit(input.value));
    input.addEventListener('keydown', event => {
      if (event.key === 'Enter') { event.preventDefault(); commit(input.value); }
    });
  }
  for (const pin of pins) {
    bindPreview(pin, pin.dataset.place);   // hover or focus previews; a click follows the link
  }
  commit(selected());
  const dateFormat = new Intl.DateTimeFormat('en-GB', {weekday:'short', day:'numeric', month:'short'});
  const fields = [...form.querySelectorAll('input[type="date"],input[type="time"]')];
  function validate() {
    const {start, until} = form.elements;
    until.setCustomValidity(start.value && until.value && until.value <= start.value ? 'Choose an end time after the start time.' : '');
  }
  fields.forEach(input => {
    const value = document.createElement('span');
    value.className = 'instrument-value';
    value.setAttribute('aria-hidden','true');
    input.after(value);
    const refresh = () => {
      value.textContent = input.type === 'date' && input.value ? dateFormat.format(new Date(input.value + 'T12:00:00')) : input.value;
      validate();
    };
    refresh();
    input.addEventListener('input', refresh);
    window.addEventListener('pageshow', refresh);
  });
  window.addEventListener('pageshow', () => commit(selected()));
})();
