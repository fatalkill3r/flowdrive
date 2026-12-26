(() => {
  const setup = document.getElementById('rs-setup');
  if (setup) {
    const counts = {automatic: '3', manual: '1'};
    let creation = setup.elements.creation.value;
    function creationFields() {
      const next = setup.elements.creation.value;
      if (next !== creation) {
        counts[creation] = setup.elements.count.value;
        setup.elements.count.value = counts[next];
        creation = next;
      }
      const isManual = creation === 'manual';
      const long = isManual && setup.elements.output.value === 'long';
      for (const radio of setup.elements.output) radio.disabled = !isManual;
      const format = setup.elements.format;
      document.getElementById('setup-format').hidden = format.disabled = !long;
      document.getElementById('setup-count').textContent = long ? 'Number of videos' : 'Number of reels';
      const template = setup.elements.template;
      template.closest('label').hidden = template.disabled = long && format.value !== 'vertical';
      setup.elements.topic.disabled = document.getElementById('setup-topic').hidden = creation === 'manual';
      setup.querySelectorAll('[data-creation]').forEach(el => { el.hidden = el.dataset.creation !== creation; });
    }
    function sourceFields() {
      const mode = setup.elements.mode.value;
      const scope = mode === 'file' ? setup.elements.source.selectedOptions[0]?.dataset.scope : '';
      const dest = setup.elements.destination;
      const file = mode === 'file' ? setup.elements.source.selectedOptions[0] : null;
      for (const option of dest.options) {
        if (option.value === 'shared' || option.value === 'personal') {
          option.disabled = Boolean(file?.value && file.dataset.team !== 'true' && (option.value === 'shared' || scope));
          option.hidden = false;
          continue;
        }
        option.hidden = Boolean(scope && option.value && !(option.dataset.ancestors || '').split(' ').includes(scope));
        option.disabled = option.hidden;
      }
      if (dest.selectedOptions[0]?.disabled) dest.selectedIndex = Array.from(dest.options).findIndex(option => !option.disabled);
      setup.querySelectorAll('[data-source]').forEach(label => {
        const control = label.querySelector('input,select');
        label.hidden = label.dataset.source !== mode;
        control.disabled = label.hidden;
        control.required = !label.hidden;
      });
    }
    sourceFields();
    creationFields();
    setup.querySelectorAll('[name="creation"], [name="output"], [name="format"]').forEach(input => input.addEventListener('change', creationFields));
    setup.addEventListener('change', sourceFields);
  }
  const feed = document.querySelector('[data-batch-feed]');
  if (!feed) return;
  const detail = feed.id === 'rs-batch';
  const nodes = detail ? [feed] : [...feed.querySelectorAll('[data-batch]')];
  if (!nodes.length) return;
  let pending = false;
  function notice(text, missing) {
    const box = feed.querySelector('[data-batch-change]');
    box.hidden = false;
    box.querySelector('span').textContent = text;
    if (missing) {
      const link = box.querySelector('a');
      link.href = feed.querySelector('.rs-crumb').href;
      link.textContent = 'Back to Reel Studio';
    }
  }
  function update(el, row) {
    if (!row || (!detail && String(row.archived) !== feed.dataset.archived)) {
      if (detail) notice('This batch was removed.', true);
      else el.hidden = true;
      return;
    }
    el.hidden = false;
    const menu = el.querySelector('[data-batch-menu]');
    menu.hidden = !row.actions.length;
    menu.querySelector('[name="state"]').value = row.state;
    menu.querySelectorAll('[data-action]').forEach(control => {
      control.hidden = !row.actions.includes(control.dataset.action);
    });
    if (!detail) {
      el.querySelector('[data-label]').textContent = row.label;
      el.querySelector('[data-title]').textContent = row.title;
      el.querySelector('[data-open]').textContent = row.state === 'topics' ? 'Choose topics' : row.state === 'review' ? 'Open editor' : 'View batch';
    } else if (el.dataset.state === 'review') {
      if (row.state !== 'review' || row.revision !== Number(el.dataset.revision)) {
        notice('This batch changed in another tab. Your edits are still on this page.', false);
      }
      return;
    } else {
      const waiting = ['queued', 'preparing', 'approved', 'rendering', 'cancelling'];
      if (row.state !== el.dataset.state && !(waiting.includes(row.state) && waiting.includes(el.dataset.state))) {
        location.reload();
        return;
      }
      const progress = el.querySelector('[data-progress]');
      if (progress && waiting.includes(row.state)) {
        progress.textContent = row.detail || row.label;
        el.querySelector('h1').textContent = row.label;
      }
    }
    el.dataset.state = row.state;
  }
  async function poll() {
    if (pending || document.hidden) return;
    pending = true;
    try {
      const url = new URL(feed.dataset.batchFeed, location.href);
      nodes.forEach(el => url.searchParams.append('id', el.dataset.batch));
      const response = await fetch(url, {cache: 'no-store'});
      if (!response.ok || !response.headers.get('Content-Type')?.includes('application/json')) return;
      const {batches} = await response.json();
      const rows = new Map(batches.map(row => [row.id, row]));
      nodes.forEach(el => update(el, rows.get(el.dataset.batch)));
    } catch {
      // Keep the last visible status while offline; the next poll retries.
    } finally {
      pending = false;
    }
  }
  document.addEventListener('visibilitychange', poll);
  window.addEventListener('focus', poll);
  poll();
  setInterval(poll, 5000);
})();
