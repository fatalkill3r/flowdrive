window.reelTranscriptEditor = function ({url, time, playhead, playing, seek, audition, stop, duration, apply, undo}) {
  const by = id => document.getElementById(id);
  const panel = by('transcript-panel'), list = by('transcript-lines');
  const mark = by('transcript-mark'), status = by('transcript-status');
  const selectionTime = by('transcript-selection-time');
  const layout = by('transcript-layout');
  const paragraphs = () => layout.value === 'paragraphs';
  let data = {}, fullTranscript = null, version = 0, anchor = null, selected = null;
  let retry, retryParams = {};
  let ranges = [], number, hasUndo = false, lastTime = 0;
  let dragClick = false, followingPage = false;
  let selectionPointer = null, dragStart = null;
  let lines = [], parts = [], speaking = null;
  let preferenceWrite = Promise.resolve();

  function showDuration(range) {
    const value = time(range ? range[1] - range[0] : 0);
    if (selectionTime.textContent !== value) selectionTime.textContent = value;
  }

  function update() {
    showDuration(selected);
    let message = 'No text selected';
    if (selected) {
      message = paragraphs() ? 'Text selected' : 'Selected ' + time(selected[0]) + '–' + time(selected[1]);
      if (anchor) message += ' · Choose an end or use this selection.';
    }
    mark.textContent = message;
    panel.querySelectorAll('[data-edit]').forEach(b => b.disabled = !selected);
    by('transcript-undo').disabled = !hasUndo;
    for (const el of parts) {
      const a = Number(el.dataset.start), b = Number(el.dataset.end);
      el.classList.toggle('in-reel', ranges.some(([lo, hi]) => lo < b && hi > a));
      el.setAttribute('aria-pressed', Boolean(selected && a < selected[1] && b > selected[0]));
    }
    position(lastTime);
  }

  // Find the current or preceding caption without walking a long recording on every video frame.
  function timeIndex(t) {
    let lo = 0, hi = lines.length;
    while (lo < hi) {
      const mid = Math.floor((lo + hi) / 2);
      if (data.rows[mid].start <= t) lo = mid + 1;
      else hi = mid;
    }
    return Math.max(0, lo - 1);
  }

  function reveal(line, follow = false) {
    if (!line) return;
    const box = line.getBoundingClientRect(), bounds = list.getBoundingClientRect();
    if (!follow || box.top < bounds.top || box.bottom > bounds.bottom)
      list.scrollTop += box.top - bounds.top;
  }

  function position(t) {
    lastTime = t;
    if (!panel.open || !lines.length) return;
    const i = timeIndex(t), row = data.rows[i];
    const active = row.start <= t && t < row.end ? lines[i] : null;
    const following = playing() && by('transcript-follow').checked;
    if (speaking !== active) {
      speaking?.classList.remove('speaking');
      speaking = active;
      speaking?.classList.add('speaking');
      if (following) reveal(speaking, true);
    }
    if (following && !followingPage && !paragraphs() &&
        ((t >= data.rows.at(-1).end && data.next != null) || (t < data.rows[0].start && data.previous != null))) {
      followingPage = true;
      load({at:t}).finally(()=>{followingPage=false;});
    }
  }

  function choose(part) {
    const a = Number(part.dataset.start), b = Number(part.dataset.end);
    selected = anchor ? [Math.min(anchor[0], a), Math.max(anchor[1], b)] : [a,b];
    anchor = anchor ? null : [a,b];
    seek(a); update();
  }
  function timedPart(a,b,text) {
    const part = document.createElement('span');
    part.className = 'transcript-part';
    part.dataset.start = a; part.dataset.end = b;
    part.tabIndex = 0; part.setAttribute('role','button'); part.textContent = text;
    return part;
  }
  list.addEventListener('click', e => {
    const part = e.target.closest('[data-start]');
    if (part && !dragClick) choose(part);
  });
  list.addEventListener('keydown', e => {
    const part = e.target.closest('[data-start]');
    if (part && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); choose(part); }
  });
  function draggedRange() {
    const selection = window.getSelection();
    if (!selection.rangeCount || selection.isCollapsed) return null;
    const range = selection.getRangeAt(0);
    if (!list.contains(range.commonAncestorContainer)) return null;
    const owner = node => (node.nodeType === 1 ? node : node.parentElement)?.closest('[data-start]');
    const start = owner(range.startContainer) || parts.find(el => range.intersectsNode(el));
    const end = owner(range.endContainer) || parts.findLast(el => range.intersectsNode(el));
    return start && end ? [Number(start.dataset.start), Number(end.dataset.end)] : null;
  }
  list.addEventListener('pointerdown', e => {
    if (!e.isPrimary || e.button !== 0) return;
    selectionPointer = e.pointerId;
    dragStart = e.pointerType === 'mouse' ? e.target.closest('.transcript-part') : null;
  });
  document.addEventListener('selectionchange', () => {
    if (selectionPointer !== null) showDuration(draggedRange() || selected);
  });
  document.addEventListener('pointercancel', e => {
    if (e.pointerId !== selectionPointer) return;
    selectionPointer = dragStart = null; showDuration(selected);
  });
  document.addEventListener('pointerup', e => {
    if (e.pointerId !== selectionPointer) return;
    selectionPointer = null;
    let range = draggedRange();
    // Chromium can collapse the native selection when a drag starts on the
    // edge of a highlighted glyph. Use the two timed mouse targets in that case.
    const end = e.target.closest('.transcript-part');
    if (!range && dragStart && end && end !== dragStart && list.contains(end) && list.contains(dragStart)) {
      range = [Math.min(+dragStart.dataset.start, +end.dataset.start),
               Math.max(+dragStart.dataset.end, +end.dataset.end)];
    }
    dragStart = null;
    if (!range) { showDuration(selected); return; }
    dragClick = true; setTimeout(() => {dragClick=false;}, 0);
    selected = range; anchor = null;
    window.getSelection().removeAllRanges(); seek(selected[0]); update();
  });

  function render(result) {
    data = result;
    lines = []; parts = []; speaking = null;
    const fragment = document.createDocumentFragment();
    let paragraph;
    for (const row of data.rows || []) {
      const line = document.createElement(paragraphs() ? 'span' : 'div');
      let text;
      if (paragraphs()) {
        if (!paragraph || row.paragraph_start) {
          paragraph = document.createElement('p'); paragraph.className = 'transcript-paragraph';
          fragment.append(paragraph);
        }
        line.className = 'transcript-phrase';
        paragraph.append(line, ' ');
        text = line;
      } else {
        line.className = 'transcript-line';
        const stamp = document.createElement('button');
        stamp.type='button'; stamp.textContent=time(row.start);
        stamp.setAttribute('aria-label','Listen from '+time(row.start));
        stamp.onclick=()=>audition([[row.start,row.end]]);
        text = document.createElement('div');
        line.append(stamp, text); fragment.append(line);
      }
      lines.push(line);
      for (const [a,b,word] of row.words?.length ? row.words : [[row.start,row.end,row.text]]) {
        const part = timedPart(a,b,word);
        if (text.childNodes.length) text.append(' ');
        text.append(part); parts.push(part);
      }
    }
    list.replaceChildren(fragment);
    list.classList.toggle('paragraphs', paragraphs());
    list.setAttribute('aria-label', paragraphs() ? 'Full transcript in paragraphs' : 'Timed transcript');
    by('transcript-pagination').hidden = paragraphs();
    by('transcript-before').disabled = data.previous == null;
    by('transcript-after').disabled = data.next == null;
    list.scrollTop = 0;
    update();
  }

  const query = by('transcript-query'), exact = by('transcript-exact');
  const results = by('transcript-results'), related = by('transcript-related');
  const hear = by('transcript-hear'), select = by('transcript-select');
  let searchData = null, current = 0, debounce, controller;
  let highlighted = new Map(), active = [], matchRange = null, listening = false;

  // A mark belongs to the original selectable part so keyboard, click and drag
  // selection continue to use the caption's actual (possibly word-level) times.
  function decorate() {
    for (const part of list.querySelectorAll('.has-match')) {
      part.textContent = part.textContent;
      part.classList.remove('has-match');
    }
    highlighted = new Map();
    active = [];
    if (!searchData?.matches.length || !lines.length) return;
    const first = data.rows[0].position;
    const indexes = new Map();
    for (const [id, [pos, offset, length]] of searchData.matches.entries()) {
      if (pos < first || pos >= first + lines.length) continue;
      let i = pos - first, start = offset, remaining = length;
      while (remaining && i < lines.length) {
        const row = data.rows[i];
        const size = (row.text.match(/[\p{L}\p{M}\p{N}]+/gu) || []).length;
        if (start >= size && start) break;
        if (!indexes.has(i)) indexes.set(i, new Map());
        const marked = indexes.get(i);
        for (let n = start; n < size && remaining; n++, remaining--) {
          if (!marked.has(n)) marked.set(n, []);
          marked.get(n).push(id);
        }
        i++; start = 0;
      }
    }
    for (const [i, marked] of indexes) {
      let n = 0;
      for (const part of lines[i].querySelectorAll('.transcript-part')) {
        const text = part.textContent, fragment = document.createDocumentFragment();
        let end = 0;
        for (const match of text.matchAll(/[\p{L}\p{M}\p{N}]+/gu)) {
          const ids = marked.get(n++);
          if (!ids) continue;
          const el = document.createElement('mark');
          el.textContent = match[0];
          fragment.append(text.slice(end, match.index), el);
          end = match.index + match[0].length;
          for (const id of ids) {
            if (!highlighted.has(id)) highlighted.set(id, []);
            highlighted.get(id).push(el);
          }
        }
        if (end) {
          part.classList.add('has-match');
          fragment.append(text.slice(end));
          part.replaceChildren(fragment);
        }
      }
    }
  }

  function showHit(revealMatch) {
    for (const el of active) el.classList.remove('current-hit');
    active = highlighted.get(current) || [];
    const count = searchData?.matches.length || 0;
    const match = searchData?.matches[current];
    results.hidden = !count && !searchData?.related;
    by('transcript-count').textContent = count ? (current + 1)+' of '+count : '0 matches';
    for (const id of ['transcript-next-hit','transcript-previous-hit']) by(id).disabled = count <= 1;
    related.hidden = !searchData?.related;
    if (!related.hidden) related.textContent = 'Also try “'+searchData.related+'”';
    const info = by('transcript-match-info');
    info.textContent = '';
    matchRange = null;
    select.hidden = hear.hidden = !match || active.length !== match[2];
    if (!active.length || !match) return;
    for (const el of active) el.classList.add('current-hit');
    const label = {exact:'Exact', smart:'Matched', similar:'Possible spelling match'}[match[3]];
    info.textContent = label+' “'+active.map(el=>el.textContent).join(' ')+'”';
    const start = active[0].closest('[data-start]'), end = active.at(-1).closest('[data-start]');
    matchRange = [Number(start.dataset.start), Number(end.dataset.end)];
    if (revealMatch) {
      const box = active[0].getBoundingClientRect(), bounds = list.getBoundingClientRect();
      list.scrollTop += box.top - bounds.top - bounds.height * .28;
    }
  }

  const playLabel = hear.cloneNode(true);
  function stopListening() {
    listening = false;
    hear.replaceChildren(...playLabel.cloneNode(true).childNodes);
  }
  by('picture').addEventListener('pause', stopListening);
  hear.onclick = () => {
    if (listening) { stop(); stopListening(); return; }
    if (!matchRange) return;
    audition([[Math.max(0,matchRange[0]-2500), Math.min(duration,matchRange[1]+2500)]]);
    listening = true;
    hear.textContent = 'Stop playback';
  };
  select.onclick = () => {
    if (!matchRange) return;
    anchor = null; selected = matchRange.slice();
    seek(selected[0]); update();
    mark.textContent = 'Passage selected · '+time(selected[1]-selected[0]);
  };
  related.onclick = () => { query.value = searchData.related; search(); };

  async function requestPage(params, signal) {
    const response = await fetch(url+'?'+new URLSearchParams(params), {cache:'no-store', signal});
    if (!response.ok || !response.headers.get('Content-Type')?.includes('application/json'))
      throw Error('Could not load this transcript. Check your connection and try again.');
    return response.json();
  }

  function summary() {
    if (!lines.length) return '';
    return paragraphs() ? 'Full transcript · '+list.childElementCount+(list.childElementCount===1?' paragraph':' paragraphs') :
      'Lines '+(data.rows[0].position+1)+'–'+(data.rows.at(-1).position+1)+' of '+data.total;
  }

  async function load(params) {
    const key = ++version, full = paragraphs();
    controller?.abort();
    controller = new AbortController();
    const {signal} = controller;
    retryParams = params;
    clearTimeout(retry);
    status.textContent = 'Loading transcript…'; by('transcript-retry').hidden = true;
    try {
      let result, found = searchData;
      if (params.q && (!found || params.q !== found.q || exact.checked !== found.exact)) {
        const lookup = await requestPage({q:params.q, exact:exact.checked?'1':'0', layout:'matches'}, signal);
        if (key !== version) return;
        if (lookup.state === 'ready') found = {...lookup, q:params.q, exact:exact.checked};
        else result = lookup;
      }
      const index = params.index ?? current;
      const hit = params.q && found?.matches[index];
      if (!result && full) {
        result = fullTranscript || await requestPage({layout:'paragraphs'}, signal);
        if (result.state === 'ready') fullTranscript = result;
      } else if (!result) {
        const first = hit ? Math.max(0,hit[0]-3) : params.first;
        const page = first != null ? {first} : params.at != null ? {at:params.at} : {};
        if (params.q && data.state==='ready' && !list.classList.contains('paragraphs') &&
            (!hit || first === data.rows[0].position)) result = data;
        else result = await requestPage(page, signal);
      }
      if (key !== version) return;
      const changed = data !== result || found !== searchData;
      if (data !== result) render(result);
      if (data.state !== 'ready') {
        results.hidden = true;
        const messages={silent:'No speech was indexed for this recording.',changed:'The recording has changed since this draft was created.',unavailable:'A transcript is unavailable for this recording.',failed:'Transcript indexing failed.'};
        status.textContent=messages[data.state] || 'The transcript is being indexed. It will appear here when ready.';
        by('transcript-retry').hidden=false;
        if (['queued','indexing'].includes(data.state) && panel.open) retry=setTimeout(()=>load(params),5000);
        return;
      }
      searchData = found; current = index;
      if (changed) decorate();
      showHit(Boolean(hit));
      if (full && params.at != null) reveal(lines[timeIndex(params.at)]);
      let prefix = '';
      if (searchData?.too_long) prefix = 'Search up to 24 words at a time. ';
      else if (searchData && !searchData.matches.length) prefix = 'No matches. ';
      status.textContent = prefix + summary();
    } catch(e) {
      if (key===version && !signal.aborted) {status.textContent=e.message;by('transcript-retry').hidden=false;}
    }
  }

  function search(step = 0) {
    clearTimeout(debounce);
    if (listening) { stop(); stopListening(); }
    by('transcript-follow').checked=false;
    const q = query.value.trim(), n = searchData?.matches.length;
    const index = n && step ? (current + step + n) % n : 0;
    load(q ? {q,index} : {at:playhead()});
  }
  function resetSearch(event) {
    version++; controller?.abort(); clearTimeout(debounce); clearTimeout(retry);
    if (listening) { stop(); stopListening(); }
    searchData = null; current = 0;
    decorate(); showHit(false);
    by('transcript-retry').hidden = true;
    status.textContent = summary();
    if (event?.isComposing) return;
    if (query.value.trim()) debounce = setTimeout(search, 170);
    else if (!lines.length) load({at:playhead()});
  }
  query.oninput = resetSearch;
  query.oncompositionend = resetSearch;
  exact.onchange = resetSearch;
  by('transcript-find').onsubmit=e=>{
    e.preventDefault();
    if (matchMedia('(pointer: coarse)').matches) by('transcript-find').querySelector('button').focus();
    search();
  };
  by('transcript-previous-hit').onclick=()=>search(-1);
  by('transcript-next-hit').onclick=()=>search(1);

  layout.onchange = () => {
    const value = layout.value;
    clearTimeout(debounce);
    const q = query.value.trim();
    render({}); results.hidden = true;
    load(q ? {q,index:current} : {at:selected?.[0] ?? playhead()});
    const feedback = by('transcript-preference-status');
    feedback.textContent = '';
    // Preserve the order of rapid switches even when an earlier request is slow.
    preferenceWrite = preferenceWrite.then(async () => {
      const response = await fetch(layout.dataset.preferenceUrl, {
        method:'POST', body:new URLSearchParams({layout:value}), keepalive:true,
        headers:{'X-CSRFToken':panel.closest('#cut-editor').querySelector('[name=csrfmiddlewaretoken]').value}
      });
      if (!response.ok || (await response.json()).layout !== value) throw Error();
    }).catch(() => {
      if (layout.value === value) feedback.textContent = 'This view is open, but your preference could not be saved.';
    });
  };
  by('transcript-before').onclick=()=>{by('transcript-follow').checked=false;load({first:data.previous});};
  by('transcript-after').onclick=()=>{by('transcript-follow').checked=false;load({first:data.next});};
  by('transcript-playhead').onclick=()=>load({at:playhead()});
  by('transcript-retry').onclick=()=>load(retryParams);
  panel.ontoggle=()=>{if(panel.open && data.state!=='ready')load({at:playhead()});else if(!panel.open)clearTimeout(retry);};

  panel.querySelectorAll('[data-edit]').forEach(b=>b.onclick=()=>{
    if(!selected) return;
    const action=b.dataset.edit;
    if(action==='play') return audition([selected]);
    if(action==='replace' && !window.confirm('Replace all current passages with the selected text?')) return;
    if(action!=='clear' && !apply(action,selected)) return;
    selected=null; anchor=null; update();
    if(action!=='clear') mark.textContent=action==='remove'?'Selected text removed.':'Passages updated.';
  });
  by('transcript-undo').onclick=undo;
  render({}); showHit(false);
  return {position, sync(clip,length,canUndo) {
    if(number!==clip.number){selected=null;anchor=null;}
    number=clip.number; ranges=clip.ranges; hasUndo=canUndo;
    by('transcript-length').textContent='In this '+(by('manual-format')?.value?'video':'reel')+' · '+ranges.length+(ranges.length===1 ? ' passage' : ' passages')+' · '+time(length);
    update();
  }};
};
