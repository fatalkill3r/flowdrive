(() => {
  const form = document.getElementById('topic-picks');
  if (!form) return;
  const button = form.querySelector('[value="review"]');
  const count = document.getElementById('topic-count');
  const status = document.getElementById('topic-save-status');
  const csrf = form.querySelector('[name="csrfmiddlewaretoken"]').value;
  let pending = Promise.resolve();
  let saving = 0;
  function update() {
    const n = form.querySelectorAll('input[name="topic"]:checked:not(:disabled)').length;
    count.textContent = n + ' selected';
    button.disabled = n === 0;
  }
  update();
  form.addEventListener('change', e => {
    const input = e.target;
    if (!input.matches('[data-save]')) return;
    update();
    const body = new URLSearchParams({selected: input.checked ? 'yes' : 'no'});
    saving++;
    status.textContent = 'Saving selection…';
    pending = pending.then(async () => {
      const response = await fetch(input.dataset.save, {method:'POST', body, headers:{'X-CSRFToken':csrf}});
      if (!response.ok) throw new Error();
      if (saving === 1) status.textContent = 'Selection saved';
    }).catch(() => { status.textContent = 'Could not autosave. Review selection to save these choices.'; })
      .finally(() => { saving--; });
  });
  form.addEventListener('submit', async event => {
    if (!saving) return;
    event.preventDefault();
    await pending;
    if (!button.disabled) form.requestSubmit(button);
  });

  const dialog = document.getElementById('topic-listen');
  if (!dialog) return;
  const video = dialog.querySelector('video');
  const toggle = dialog.querySelector('[data-toggle]');
  const label = dialog.querySelector('[data-position]');
  let cuts = [], index = 0, frame, ended = false;
  function play() {
    video.play().catch(error => {
      if (dialog.open && error.name !== 'AbortError') label.textContent = 'Playback could not start. Tap Play to retry.';
    });
  }
  function seek() {
    video.currentTime = cuts[index][0] / 1000;
    label.textContent = 'Passage ' + (index + 1) + ' of ' + cuts.length;
  }
  function advance() {
    if (!dialog.open || ended || video.seeking || !cuts.length) return;
    if (video.currentTime * 1000 >= cuts[index][1] || video.ended) {
      if (index + 1 < cuts.length) {
        index++;
        seek();
        play();
      } else {
        ended = true;
        video.pause();
        toggle.textContent = 'Replay';
        label.textContent = 'End of preview';
      }
    }
  }
  function tick() { advance(); if (dialog.open && !ended) frame = requestAnimationFrame(tick); }
  form.addEventListener('click', event => {
    const target = event.target.closest('[data-play]');
    if (!target) return;
    cuts = JSON.parse(target.dataset.play);
    index = 0; ended = false;
    document.getElementById('topic-playing-title').textContent = target.closest('article').querySelector('.topic-pick span').textContent;
    dialog.showModal();
    if (!video.src) video.src = video.dataset.source;
    seek(); play(); cancelAnimationFrame(frame); tick();
  });
  video.addEventListener('loadedmetadata', () => { if (dialog.open) seek(); });
  video.addEventListener('ended', advance);
  video.addEventListener('timeupdate', advance);
  video.addEventListener('play', () => { toggle.textContent = 'Pause'; });
  video.addEventListener('pause', () => { toggle.textContent = ended ? 'Replay' : 'Play'; });
  toggle.addEventListener('click', () => {
    if (ended) { index=0; ended=false; seek(); cancelAnimationFrame(frame); tick(); }
    if (video.paused) play(); else video.pause();
  });
  dialog.querySelector('[data-close]').addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => { video.pause(); cancelAnimationFrame(frame); });
})();
