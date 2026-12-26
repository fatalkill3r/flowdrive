(() => {
  'use strict';
  const by = id => document.getElementById(id);
  const editor = by('cut-editor');
  if (!editor) return;
  const manual = editor.dataset.topicReel === 'manual';
  const format = () => by('manual-format')?.value || '';
  const pictureSession = globalThis.crypto?.randomUUID?.() || Math.random().toString(36).slice(2);
  const portrait = () => !format() || format() === 'vertical';
  const canTrack = fx => format() !== 'original' || (fx.zoom ?? 100) > 100;
  const clips = JSON.parse(by('rs-edit-data').textContent);
  const duration = Math.round(Number(editor.dataset.duration) * 1000);
  const video = by('picture');
  const token = editor.querySelector('[name=csrfmiddlewaretoken]').value;
  const picture = by('cut-picture'), stage = picture.parentElement;
  let selectedPassage = null, trimMarks = null, intent = 'add';
  let view = [0, duration], detailView = false, pendingSeek = null;
  const excerpts = new Map(), loadingExcerpts = new Set();
  let retryExcerptsAt = 0;
  const marks = () => trimMarks || clip.marks;
  const histories = new Map(),
    generations = new Map(),
    requests = new Map();
  const topicSelections = new Map();
  const extensionExclusions = new Map();
  const extensionRequests = new Set();
  const preferredExtension = new Map();
  const topicAddGenerations = new Map();
  const total = rows => rows.reduce((sum, [a, b]) => sum + b - a, 0);
  const copy = value => JSON.parse(JSON.stringify(value));
  const now = () => Math.min(duration, Math.round(video.currentTime * 1000) || 0);
  const playhead = () => video.readyState ? now() : pendingSeek ?? 0;
  const clamp = (n, a, b) => Math.max(a, Math.min(n, b));
  let clip = clips[0],
    revision = Number(editor.dataset.revision),
    saved = editor.dataset.saved === '1',
    dirty = false;
  let zoom = 1,
    overview = {},
    sprite = null,
    compare = false,
    running = false,
    applyingInitial = false;
  let recordingControl = null, transcriptEditor = null;
  let sequence = null,
    segment = 0,
    timer = 0,
    playToken = 0,
    lastTasks = [],
    shownAI = '',
    initialSeen = 0;
  if (!clip) return;

  function time(ms) {
    const n = Math.max(0, Math.round(ms));
    const fraction = String(n % 1000).padStart(3, '0').replace(/0+$/, '');
    const minutes = Math.floor(n / 60000);
    const prefix = minutes < 60 ? minutes : Math.floor(minutes / 60) + ':' + String(minutes % 60).padStart(2, '0');
    return prefix + ':' + String(Math.floor(n / 1000) % 60).padStart(2, '0') + (fraction ? '.' + fraction : '');
  }

  function parse(value) {
    const m = /^(?:(?:(\d+):)?(\d+):)?(\d+)(?:\.(\d{1,3}))?$/.exec(value.trim());
    if (!m || (m[1] && Number(m[2]) >= 60) || (m[2] && Number(m[3]) >= 60)) return NaN;
    return (Number(m[1] || 0)*3600 + Number(m[2] || 0)*60 + Number(m[3]))*1000 + Number((m[4] || '').padEnd(3, '0'));
  }

  function elapsed(ms) {
    const minutes = Math.floor(ms / 60000);
    const seconds = (ms % 60000) / 1000;
    return (minutes ? minutes + ' min' : '') + (minutes && seconds ? ' ' : '') +
      (seconds || !minutes ? seconds + ' sec' : '');
  }

  function notify(message) {
    by('edit-message').textContent = message;
  }

  function button(label, action) {
    const b = document.createElement('button');
    b.type = 'button';
    b.textContent = label;
    b.addEventListener('click', action);
    return b;
  }

  function status() {
    by('preview-all').disabled = by('play-edit').disabled = !clip.ranges.length;
    by('view-cover').disabled = by('set-cover').disabled = !clip.ranges.length;
    if (manual) {
      const tooLong = clips.find(c => c.included && (total(c.ranges) > 120000 || exportedLength(c.ranges, c.effects) > 120000));
      const blocked = !format() && !!tooLong;
      by('export').disabled = blocked || !clips.some(c => c.included && c.ranges.length);
      by('long-warning').hidden = !blocked;
      if (blocked) by('long-warning').querySelector('span').textContent =
        'Reel ' + tooLong.number + ' exceeds 2 minutes. Trim it or switch the project to long video to keep all your edits.';
      editor.querySelectorAll('[data-switch-long]').forEach(b => b.hidden = !blocked);
    }
    by('save-state').textContent = dirty ? 'Unsaved edits' : saved ? 'Draft saved' : 'New draft';
  }

  function touch() {
    generations.set(clip.number, (generations.get(clip.number) || 0) + 1);
    dirty = true;
    status();
    notify('');
    shownAI = '';
    aiStatus();
  }

  function combine(rows) {
    const out = [];
    for (const [a, b] of rows.sort((x, y) => x[0] - y[0])) {
      const prev = out[out.length - 1];
      if (prev && a <= prev[1]) prev[1] = Math.max(prev[1], b);
      else if (b > a) out.push([a, b]);
    }
    return out;
  }

  function outputClock(rows, effects=clip.effects) {
    let raw=0, previous=0, budget=Math.max(0,Math.round(total(rows)*.03)-30), offset=0;
    const counts=rows.map(([a,b])=>{raw+=b-a;const f=Math.round(raw*.03),n=f-previous;previous=f;return n;});
    return rows.map(([a,b],i)=>{
      const key=i ? rows[i-1][1]+'-'+a : '';
      const requested=effects.joins?.[key] ?? effects.join ?? 0;
      const overlap=i && rows[i-1][1]<a ? Math.min(Math.round(requested*.03),Math.floor(counts[i-1]/2),Math.floor(counts[i]/2),budget) : 0;
      budget-=overlap;offset-=overlap;
      const start=offset;offset+=counts[i];
      return {a,b,start:start*1000/30,end:offset*1000/30,key,overlap};
    });
  }
  const finished=(rows,effects)=>Math.round(outputClock(rows,effects).at(-1)?.end || 0);
  const exportedLength=(rows,effects=clip.effects)=>finished(rows,effects)+(rows.length && effects.speechTail ? Math.round(Math.round((effects.fadeOut || 0)*.03)*1000/30) : 0);
  function sourceAt(rows,offset) {
    const parts=outputClock(rows);
    const part=parts.find(p=>offset>=p.start && offset<p.end) || parts.at(-1);
    return part ? clamp(part.a+offset-part.start,part.a,part.b-1) : 0;
  }
  function reelAt(rows,t) {
    let result=0;
    for(const p of outputClock(rows)){
      if(t<p.a)break;
      result=Math.min(p.end,p.start+t-p.a);
      if(t<p.b)break;
    }
    return Math.round(result);
  }
  function setRanges(next, newMarks) {
    const rows = combine(copy(next));
    if (rows.some(([a, b]) => b - a < 40) || rows.length > 64) {
      by('timeline-message').textContent = 'Keep each passage at least 0.04 seconds long, with up to 64 passages.';
      notify(by('timeline-message').textContent);
      return false;
    }
    const anchor = sourceAt(clip.ranges, clip.cover);
    const history = histories.get(clip.number) || [];
    const before = {
      ranges: copy(clip.ranges),
      cover: clip.cover, marks: [...clip.marks]
    };
    if (manual && Boolean(clip.ranges.length) !== Boolean(rows.length)) {
      before.included = clip.included;
      clip.included = rows.length > 0;
    }
    history.push(before);
    if (history.length > 40) history.shift();
    histories.set(clip.number, history);
    stop();
    closeRange();
    if (newMarks) clip.marks = [...newMarks];
    clip.ranges = rows;
    clip.cover = clip.effects.autoCover ? 0 : clamp(reelAt(rows, anchor), 0, Math.max(0, finished(rows) - 40));
    touch();
    refresh();
    if (rows.length && !rows.some(([a, b]) => a <= anchor && anchor < b)) notify('The cover moved to a kept frame. Choose Show cover to review it.');
    return true;
  }

  function stop() {
    ++playToken;
    clearTimeout(timer);
    sequence = null;
    recordingControl = null;
    video.pause();
    by('play-edit').textContent = format() ? 'Quick preview' : 'Preview full reel';
    by('play-source').textContent = 'Play recording';
    by('play-from-here').textContent = 'Play from here';
    by('preview-range').textContent = 'Preview passage';
  }

  function seek(t) {
    t = clamp(t, 0, duration);
    if (pendingSeek !== null) pendingSeek = t;
    if (video.readyState) video.currentTime = t / 1000;
    else pendingSeek = t;
    position(t);
  }

  function position(t = playhead()) {
    transcriptEditor?.position(t);
    if (pictureKey) applyPicture(t);
    by('position').textContent = 'Recording ' + time(t) + ' · Output ' + time(reelAt(clip.ranges, t)) + ' / ' + time(exportedLength(clip.ranges));
    by('range-position').textContent = 'White bar at ' + time(t);
    by('play-from-here').disabled = t >= duration || video.ended;
    by('play-line').hidden = t < view[0] || t > view[1];
    by('play-line').style.left = percent(t) + '%';
    by('track').setAttribute('aria-valuenow', String(t / 1000));
    by('track').setAttribute('aria-valuetext', time(t));
  }

  function schedule() {
    clearTimeout(timer);
    if (!sequence || video.paused || video.seeking) return;
    const remaining = sequence[segment][1] - now();
    if (remaining > 15) {
      timer = setTimeout(schedule, Math.max(5, remaining - 6));
      return;
    }
    if (++segment >= sequence.length) {
      stop();
      return;
    }
    const t = sequence[segment][0];
    video.pause();
    seek(t);
    resumeAfterSeek(playToken);
  }

  function playbackFailed() {
    const inline = recordingControl === by('play-from-here') || !by('local-picture').hidden;
    stop();
    const message = video.error ? 'The recording could not be loaded.' : 'Playback was interrupted. Tap play to try again.';
    if (inline) {
      by('playhead-error').textContent = message;
      by('playhead-error').hidden = false;
    } else notify(message);
  }

  function resumeAfterSeek(id) {
    if (!video.readyState) {
      video.addEventListener('loadedmetadata', () => { if (id === playToken) resumeAfterSeek(id); }, {once: true});
      return;
    }
    const resume = () => {
      if (id !== playToken) return;
      video.play().then(schedule).catch(() => {
        if (id === playToken) playbackFailed();
      });
    };
    if (video.seeking) video.addEventListener('seeked', resume, {
      once: true
    });
    else resume();
  }

  function placePicture(inEditor) {
    const parent = inEditor ? by('local-picture') : stage;
    if (picture.parentElement !== parent) {
      const anchor = inEditor ? null : stage.querySelector('.cut-play');
      if (parent.moveBefore) parent.moveBefore(picture, anchor);
      else { pendingSeek = playhead(); parent.insertBefore(picture, anchor); }
    }
    by('local-picture').hidden = !inEditor;
  }

  function audition(rows, fromPlayhead = false, inline = false) {
    stop();
    by('playhead-error').hidden = true;
    placePicture(inline);
    if (!rows.length) return notify('Keep at least one passage to play the reel.');
    sequence = copy(rows);
    segment = fromPlayhead ? sequence.findIndex(([a, b]) => now() >= a && now() < b - 40) : -1;
    if (segment < 0) {
      segment = 0;
      seek(sequence[0][0]);
    }

    if (inline) by('preview-range').textContent = 'Stop preview';
    resumeAfterSeek(playToken);
  }
  by('play-edit').onclick = () => {
    if (!format()) return previewFinished();
    if (sequence) return stop();
    if (unfinishedTrim()) return;
    audition(clip.ranges);
    by('play-edit').textContent = 'Stop preview';
  };
  by('preview-all').onclick = () => previewFinished();
  function toggleRecording(inline) {
    const control = by(inline ? 'play-from-here' : 'play-source');
    if (recordingControl === control) return stop();
    stop();
    by('playhead-error').hidden = true;
    placePicture(inline);
    recordingControl = control;
    control.textContent = inline ? 'Pause' : 'Pause recording';
    if (video.error) return playbackFailed();
    resumeAfterSeek(playToken);
  }
  by('play-source').onclick = () => toggleRecording(false);
  by('play-from-here').onclick = () => toggleRecording(true);
  video.addEventListener('error', () => { if (recordingControl || sequence) playbackFailed(); });
  video.addEventListener('timeupdate', () => {
    position();
    schedule();
  });
  video.addEventListener('playing', schedule);
  video.addEventListener('ended', () => {
    if (sequence && segment + 1 < sequence.length) {
      segment++;
      seek(sequence[segment][0]);
      resumeAfterSeek(playToken);
    } else {
      stop();
      position();
    }
  });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) stop();
  });

  const catalog = JSON.parse(by('cut-templates').textContent);
  const matrices = JSON.parse(by('cut-matrices').textContent);
  const templateFor = c => c.templateKey === 'current' ? c.frozen : catalog.find(t => t.key === c.templateKey);
  const silent = {track:'off',level:25,duck:true};
  const soundRoot = editor.querySelector('.reel-sound');
  const sound = window.reelSoundControls(soundRoot,config => {
    clip.soundOverride = config; touch(); soundLabel();
  });
  let previousArt='', artRequest, artTimer, artURL='';
  function soundLabel() {
    by('cut-sound-label').textContent = '· '+soundRoot.querySelector('[data-track]').selectedOptions[0].textContent;
  }
  function showTemplate() {
    const current = templateFor(clip);
    by('cut-template').closest('label').hidden = !portrait();
    by('use-template-sound').closest('label').hidden = !portrait();
    editor.querySelector('.rs-template-note').hidden = !portrait();
    by('cut-template').options[0].textContent = 'Saved · '+clip.frozen.name;
    by('cut-template').value=clip.templateKey;
    by('use-template-sound').checked=!clip.soundOverride;
    sound.set(clip.soundOverride || (portrait() && current.design.sound) || silent, clip.number, portrait() && !clip.soundOverride);
    soundLabel();
  }
  by('cut-template').onchange=e=>{
    stop();sound.stop();clip.templateKey=e.target.value;touch();refresh();
  };
  by('use-template-sound').onchange=e=>{
    clip.soundOverride=e.target.checked?null:{...(templateFor(clip).design.sound||silent)};
    touch();showTemplate();
  };
  video.addEventListener('playing',()=>{
    if(sequence) sound.start(reelAt(sequence,now())/1000,video);
  });
  video.addEventListener('pause',()=>{
    sound.pause();
    if (recordingControl && video.paused && !video.seeking && video.readyState) stop();
  });
  function updateArt(design) {
    const key=JSON.stringify([design.top,design.bottom,design.font,design.layout,clip.title]);
    if(key===previousArt)return;
    previousArt=key;
    clearTimeout(artTimer);
    if(artRequest)artRequest.abort();
    by('cut-art').hidden=true;
    if(design.layout!=='framed' && !['top','bottom'].some(k=>design[k].text || design[k].opacity))return;
    const title=clip.title;
    artTimer=setTimeout(async()=>{
      const request=new AbortController();artRequest=request;
      try{
        const r=await fetch(editor.dataset.graphic,{method:'POST',body:new URLSearchParams({design:JSON.stringify(design),title}),
          headers:{'X-CSRFToken':token},signal:request.signal});
        if(!r.ok)throw Error();
        const blob=await r.blob();if(previousArt!==key)return;
        if(artURL)URL.revokeObjectURL(artURL);
        artURL=URL.createObjectURL(blob);by('cut-art').src=artURL;by('cut-art').hidden=false;
      }catch(e){if(e.name!=='AbortError' && previousArt===key){previousArt='';notify('Template artwork preview is unavailable.');}}
    },90);
  }
  const picturePlans = new Map();
  let pictureKey = '', pictureTimer, lastLift;
  function loadPicturePlan() {
    if (!editor.dataset.picture) return;
    const fx = clip.effects, el = by('picture-status');
    by('auto-light').checked = !!fx.autoLight;
    by('auto-speaker').closest('label').hidden = !canTrack(fx);
    by('auto-speaker').checked = !!fx.autoSpeaker;
    const enabled = fx.autoLight || (fx.autoSpeaker && canTrack(fx));
    const valid = clip.ranges.length && (format() || total(clip.ranges) <= 120000);
    const params = {ranges:clip.ranges, manualFormat:format(), height:portrait() && templateFor(clip).design.layout==='framed'?1360:1920, zoom:fx.zoom??100};
    const key = enabled && valid ? JSON.stringify(params) : '';
    if (!key) el.textContent = enabled ? (format() ? 'Add a passage to preview adjustments.' : 'Select up to two minutes to preview adjustments.') : '';
    if (key === pictureKey) return;
    by('picture-retry').hidden=true;
    pictureKey = key;
    clearTimeout(pictureTimer);
    if (!key) return;
    if (picturePlans.has(key)) {el.textContent = ''; return;}
    el.textContent = 'Checking lighting and speaker position…';
    pictureTimer = setTimeout(async () => {
      try {
        let task = await post(editor.dataset.picture, {...JSON.parse(key), pictureSession});
        while (pictureKey === key && ['queued','running'].includes(task.state)) {
          await new Promise(resolve => setTimeout(resolve, 1000));
          if (pictureKey !== key) return;
          const r = await fetch(editor.dataset.picture+'?id='+task.id, {cache:'no-store'});
          if (!r.ok) throw Error();
          task = await r.json();
        }
        if (pictureKey !== key) return;
        if (task.state !== 'done') throw Error();
        picturePlans.set(key, task.shots);
        el.textContent = '';
        look();
      } catch {
        if (pictureKey === key) {el.textContent = 'Picture analysis unavailable.'; by('picture-retry').hidden=false;}
      }
    }, 350);
  }

  function speakerPoint(points, t) {
    const next = points.findIndex(p => p[0] > t);
    if (next <= 0) return (next === 0 ? points[0] : points.at(-1)).slice(1);
    const [a,x,y] = points[next-1], [b,u,v] = points[next];
    const progress = (t-a)/(b-a);
    const fraction = progress*progress*(3-2*progress);
    return [x+(u-x)*fraction, y+(v-y)*fraction];
  }

  function applyPicture(t=playhead()) {
    const fx = clip.effects, framed = picture.classList.contains('framed');
    const shot = !compare && picturePlans.get(pictureKey)?.find(s => s.start <= t && t < s.end);
    const lift = (fx.autoLight && shot?.lift) || 0;
    if (lift && lastLift !== lift) {
      const table = Array.from({length:65}, (_,i) => {
        const v=i/64; return (v+lift*v*(1-v)**3).toFixed(5);
      }).join(' ');
      by('cut-light').querySelectorAll('feComponentTransfer > *').forEach(f => f.setAttribute('tableValues',table));
    }
    lastLift = lift;
    video.style.filter=(lift?'url(#cut-light) ':'')+'brightness('+Math.pow(2,(compare?0:clip.exposure)/2.2)+') '+
        (framed?'contrast(1.018) saturate(.98) ':'')+'url(#cut-grade)';
    const w=video.videoWidth, h=video.videoHeight;
    const canvasWidth = portrait() ? 1080 : format()==='original' ? w : 1920;
    const height = framed ? 1360 : portrait() ? 1920 : format()==='original' ? h : 1080;
    if (!w || !h) return;
    const ratio = framed ? 9/16 : canvasWidth/height;
    picture.style.aspectRatio = String(ratio);
    picture.classList.toggle('wide-picture',ratio >= 1);
    const track = shot && fx.autoSpeaker && canTrack(fx) && !fx.fit;
    const whole = track && !shot.points.length;
    const scale=((fx.fit || whole) ? Math.min(canvasWidth/w,height/h) : Math.max(canvasWidth/w,height/h)/(framed ? .96 : 1))*(whole?1:(fx.zoom??100)/100)*(track && !whole ? (shot.scale??1) : 1);
    const width=w*scale/canvasWidth, tall=h*scale/height;
    const vertical=fx.vertical ?? (framed && !fx.fit ? 0 : 50);
    let x=(1-width)*clip.center/100, y=(1-tall)*vertical/100;
    if (whole) {x=(1-width)*.5; y=(1-tall)*.5;}
    else if (track) {
      const [sx,sy]=speakerPoint(shot.points,t);
      if(width>1) x=clamp(.5-width*sx,1-width,0);
      if(tall>1) y=clamp(.36-tall*sy,1-tall,0);
    }
    video.style.width=(width*100)+'%'; video.style.height=(tall*100)+'%';
    video.style.left=(x*100)+'%'; video.style.top=(y*100)+'%';
  }

  function look() {
    const design=portrait() ? templateFor(clip).design :
      {layout:'full', filter:'natural',strength:0,top:{},bottom:{}};
    const framed=design.layout==='framed';
    const m=matrices[design.filter].map((v,i)=>matrices.natural[i]+design.strength*(v-matrices.natural[i])/100);
    by('cut-matrix').setAttribute('values',[...m.slice(0,3),0,0,...m.slice(3,6),0,0,...m.slice(6),0,0,0,0,0,1,0].join(' '));
    by('cut-picture').classList.toggle('framed',framed);
    by('cut-picture').style.background=framed?design.bottom.fill:'#151923';
    loadPicturePlan();
    applyPicture();
    const fx=clip.effects, vertical=fx.vertical ?? (framed && !fx.fit ? 0 : 50);
    by('picture-zoom').value=fx.zoom??100;by('picture-zoom-read').textContent=(fx.zoom??100)+'%';
    by('vertical').value=vertical;
    updateArt(design);
    by('ev-read').textContent = (clip.exposure > 0 ? '+' : '') + Number(clip.exposure).toFixed(2) + ' EV';
    by('crop-read').textContent = Math.round(clip.center) + '%';
    by('compare').setAttribute('aria-pressed', String(compare));
    by('compare').textContent=compare ? 'Show adjusted picture' : 'Show original picture';

  }

  function tabs() {
    by('clip-tabs').replaceChildren(...clips.map(c => {
      const b = button((format() ? 'Video ' : 'Reel ') + c.number + ' · ' + time(exportedLength(c.ranges,c.effects)), () => {
        if (unfinishedTrim()) return;
        stop();
        closeRange();
        clip = c;
        compare = false;
        shownAI = '';
        refresh();
        seek(c.ranges[0]?.[0] ?? c.marks[0]);
      });
      b.setAttribute('aria-pressed', String(c === clip));
      b.title = c.title;
      return b;
    }));
  }

  function percent(t) {
    return 100 * (t - view[0]) / Math.max(1, view[1] - view[0]);
  }

  function showTimelineView(detail) {
    detailView = detail;
    const [a, b] = marks();
    const pad = Math.max(80, Math.round((b - a) * .2));
    view = detail ? [Math.max(0, a - pad), Math.min(duration, b + pad)] : [0, duration];
    by('zoom-detail').setAttribute('aria-pressed', String(detail));
    by('zoom-fit').setAttribute('aria-pressed', String(!detail));
    keptBands();
    markView();
    position();
    magnify(1);
  }

  function keptBands() {
    by('kept-bands').replaceChildren(...clip.ranges.filter(([a, b]) => a < view[1] && b > view[0]).map(([a, b]) => {
      const band = document.createElement('div');
      band.className = 'kept-band';
      const left = Math.max(0, percent(a));
      band.style.left = left + '%';
      band.style.width = (Math.min(100, percent(b)) - left) + '%';
      return band;
    }));
  }

  function rangeControls(a, b) {
    const valid = Number.isInteger(a) && Number.isInteger(b) && a >= 0 && a < b && b <= duration;
    const overlap = valid ? clip.ranges.reduce((sum,[start,end]) => sum + Math.max(0, Math.min(b,end) - Math.max(a,start)), 0) : 0;
    const trim = selectedPassage !== null;
    const original = trim && clip.ranges.find(([start]) => start === selectedPassage);
    by('range-length').textContent = valid ? elapsed(b - a) : '—';
    by('preview-range').disabled = !valid;
    by('back-passages').textContent = original && (a !== original[0] || b !== original[1]) ? 'Discard trim and go back' : 'Back to passages';
    by('update-passage').hidden = !trim;
    by('update-passage').disabled = !valid || !original || (a === original[0] && b === original[1]);
    by('range-intent').hidden = by('replace-options').hidden = trim;
    by('choose-add').setAttribute('aria-pressed', String(intent === 'add'));
    by('choose-cut').setAttribute('aria-pressed', String(intent === 'cut'));
    by('add').hidden = trim || intent !== 'add';
    by('remove').hidden = trim || intent !== 'cut';
    by('add').disabled = !valid || overlap === b - a;
    by('remove').disabled = !overlap;
    by('only').disabled = !valid;
    const target = format() ? 'video' : 'reel';
    by('remove').textContent = (overlap ? 'Cut ' + elapsed(overlap) : 'Cut') + ' from ' + target;
    const hint = !valid ? 'Enter a start before the end, within the recording.' :
      !trim && intent === 'cut' && !overlap ? 'This range contains no included footage.' :
      !trim && intent === 'add' && overlap === b - a ? 'This range is already included.' : '';
    by('range-hint').textContent = hint;
    by('range-hint').hidden = !hint;
    return valid;
  }

  function inputMarks() {
    return [parse(by('mark-in').value), parse(by('mark-out').value)];
  }

  function trimChanged() {
    const original = trimMarks && clip.ranges.find(([a]) => a === selectedPassage);
    return original && inputMarks().some((t,i) => t !== original[i]);
  }

  function unfinishedTrim() {
    if (!trimChanged()) return false;
    by('timeline-message').textContent = 'Apply your trim or discard it before leaving this passage.';
    focusHeading('range-heading');
    return true;
  }

  function markView() {
    const [a,b] = marks();
    by('mark-in').value = time(a);
    by('mark-out').value = time(b);
    const left = clamp(percent(a),0,100), right = clamp(percent(b),0,100);
    for (const [id,at] of [['handle-in',left],['handle-out',right]]) {
      // Keep the full touch target inside the track, including at the recording edges.
      by(id).style.left = 'clamp(0px, calc(' + at + '% - 23px), calc(100% - 46px))';
    }
    by('marked-region').style.left = left + '%';
    by('marked-region').style.width = (right - left) + '%';
    rangeControls(a,b);
  }

  function changeMarks(a, b, seekTo) {
    if (!rangeControls(a,b)) return;
    if (trimMarks) trimMarks = [a,b];
    else if (a !== clip.marks[0] || b !== clip.marks[1]) {
      clip.marks = [a,b];
      touch();
    }
    if (detailView && (a < view[0] || b > view[1])) showTimelineView(true);
    else markView();
    if (seekTo !== undefined) { stop(); seek(seekTo); }
  }

  function mark(side, value, move = false) {
    const [a,b] = marks();
    changeMarks(side ? a : value, side ? value : b, move ? value : undefined);
  }

  function closeRange() {
    selectedPassage = trimMarks = null;
    placePicture(false);
    by('range-editor').hidden = true;
    by('passage-list').hidden = false;
    by('passage-feedback').textContent = '';
    by('timeline-message').textContent = '';
    view = [0, duration];
    detailView = false;
  }

  function focusHeading(id) {
    const heading = by(id);
    heading.focus({preventScroll:true});
    heading.scrollIntoView({block:'start'});
  }

  function openRange(row) {
    stop();
    selectedPassage = row ? row[0] : null;
    trimMarks = row ? [...row] : null;
    intent = 'add';
    by('range-heading').textContent = row ? 'Trim passage' : 'Mark a range';
    by('zoom-detail').textContent = row ? 'Passage detail' : 'Range detail';
    by('range-editor').hidden = false;
    by('passage-list').hidden = true;
    by('range-editor').querySelectorAll('details').forEach(el => el.open = false);
    by('timeline-message').textContent = '';
    by('playhead-error').hidden = true;
    updateExcerpts();
    seek(marks()[0]);
    showTimelineView(Boolean(row));
    focusHeading('range-heading');
  }

  function updateExcerpts() {
    for (const el of by('passages').querySelectorAll('[data-excerpt]')) {
      el.textContent = excerpts.get(el.dataset.excerpt) || '';
      el.hidden = !el.textContent;
    }
    const original = clip.ranges.find(([a]) => a === selectedPassage);
    const quote = by('range-excerpt');
    quote.textContent = original ? excerpts.get(original.join('-')) || '' : '';
    quote.hidden = !quote.textContent;
  }

  async function loadExcerpts() {
    updateExcerpts();
    if (Date.now() < retryExcerptsAt) return;
    retryExcerptsAt = 0;
    const missing = clip.ranges.filter(r => !excerpts.has(r.join('-')) && !loadingExcerpts.has(r.join('-')));
    if (!missing.length) return;
    const keys = missing.map(r => r.join('-'));
    keys.forEach(k => loadingExcerpts.add(k));
    try {
      const data = await post(editor.dataset.excerpts, {ranges:missing});
      if (data.indexed) keys.forEach((k,i) => excerpts.set(k, data.excerpts[i] || excerpts.get(k) || ''));
      else retryExcerptsAt = Date.now() + 30000;
      updateExcerpts();
    } catch { retryExcerptsAt = Date.now() + 30000; }
    finally { keys.forEach(k => loadingExcerpts.delete(k)); }
  }

  function passages() {
    const list = by('passages');
    list.replaceChildren();
    if (!clip.ranges.length) list.textContent = 'No passages yet. Mark a range to add footage.';
    for (const [i, {a,b,key,start,end}] of outputClock(clip.ranges).entries()) {
      if (key && !key.startsWith(a+'-')) {
        const details = document.createElement('details');
        details.className = 'passage-transition';
        const summary = document.createElement('summary');
        summary.textContent = 'Transition between passages';
        const join = document.createElement('label');
        join.className='cut-join'; join.append('Crossfade duration (seconds) ');
        const input=document.createElement('input');input.type='number';input.min='0';input.max='1';input.step='.1';
        input.value=(clip.effects.joins?.[key] ?? clip.effects.join ?? 0)/1000;
        input.onchange=()=>{clip.effects.joins ||= {};clip.effects.joins[key]=clamp(Math.round(Number(input.value)*1000),0,1000);touch();refresh();};
        join.append(input);
        details.append(summary,join,button('Preview transition',()=>previewFinished(Math.max(0,start/1000-1))));
        list.append(details);
      }
      const row = document.createElement('div'); row.className='cut-passage';
      const heading = document.createElement('strong');
      heading.textContent = 'Passage ' + (i + 1) + ' · ' + elapsed(b-a);
      const quote = document.createElement('p');
      quote.translate = false; quote.className = 'passage-excerpt'; quote.dataset.excerpt = a + '-' + b; quote.hidden = true;
      const note = document.createElement('small');
      note.textContent = 'Recording ' + time(a) + ' – ' + time(b) + ' · Output ' + time(start) + ' – ' + time(end);
      const actions = document.createElement('div'); actions.className = 'cut-actions';
      actions.append(button('Trim', () => openRange([a,b])),
        button('Remove passage', () => finishChange(clip.ranges.filter(r => r[0] !== a), 'Passage removed.')));
      row.append(heading, quote, note, actions);
      list.append(row);
    }
    loadExcerpts();
  }

  function finishChange(rows, message, newMarks) {
    if (!setRanges(rows, newMarks)) return false;
    by('passage-feedback').textContent = message;
    focusHeading('passage-heading');
    return true;
  }

  let closingRequest = '';
  async function showClosingWords(closing) {
    const quote = by('ending-quote');
    const key = closing ? clip.number+'-'+closing.join('-') : '';
    if (closingRequest === key) return;
    closingRequest = key;
    quote.hidden = true;
    if (!closing) return;
    try {
      const response = await fetch(editor.dataset.transcript+'?at='+(closing[1]-1));
      if (!response.ok) return;
      const {rows} = await response.json();
      if (closingRequest !== key || !rows) return;
      const start = Math.max(closing[0],closing[1]-8000);
      const excerpt = rows.filter(row=>row.start<closing[1] && row.end>start)
        .map(row=>row.words?.length ? row.words.filter(([a,b])=>a<closing[1] && b>start).map(w=>w[2]).join(' ') : row.text)
        .join(' ');
      quote.textContent = excerpt ? 'Transcript around the closing cut · '+excerpt : '';
      quote.hidden = !excerpt;
    } catch { /* Listening to the closing cut also works without an index. */ }
  }
  function voiceControls() {
    by('auto-voice').checked = Boolean(clip.effects.autoVoice);
    by('voice-gain').disabled = Boolean(clip.effects.autoVoice);
    by('voice-gain').value = clip.effects.voiceGain || 0;
    by('voice-level').textContent = clip.effects.autoVoice ? 'Automatic · up to +12 dB' : '+' + (clip.effects.voiceGain || 0) + ' dB';
  }
  by('voice-gain').oninput = e => {clip.effects.voiceGain = Number(e.target.value); touch(); voiceControls();};
  by('auto-voice').onchange = e => {clip.effects.autoVoice = e.target.checked; touch(); voiceControls();};
  function showFormat(length) {
    by('project-format-label').textContent = format() ? 'Project format · Long video' : 'Project format';
    by('whole-recording').hidden = !format() || !!clip.ranges.length;
    const fmt = format(), shortLabel = 'Preview full reel';
    by('play-edit').textContent = fmt ? 'Quick preview' : shortLabel;
    by('preview-all').textContent = fmt ? 'Finished preview' : shortLabel;
    by('full-preview-heading').textContent = fmt ? 'Finished video preview' : 'Full reel preview';
    by('settings-label').textContent = fmt ? 'Video settings' : 'Reel settings';
    by('stage-label').textContent = fmt ? 'Video preview' : 'Reel preview';
    by('stage-shape').textContent = portrait() ? '9:16' : fmt === 'original' ? 'Original' : '16:9';
    by('passage-heading').textContent = fmt ? 'Passages in your video' : 'Passages in your reel';
    by('add').textContent = fmt ? 'Add marked range to video' : 'Add marked range to reel';
    editor.querySelector('[data-edit="add"]').textContent = fmt ? 'Add to video' : 'Add to reel';
    editor.querySelector('[data-edit="remove"]').textContent = fmt ? 'Remove from video' : 'Remove from reel';
    // A full-HD estimate of 4 Mbps, scaled for smaller original recordings.
    const pixels = video.videoWidth * video.videoHeight;
    const factor = fmt === 'original' && pixels ? Math.min(1,pixels / (1920*1080)) : 1;
    const mb = Math.ceil(length * (.16 + 3.84 * factor ** .82) / 8000);
    const size = mb >= 1000 ? (mb / 1000).toFixed(1) + ' GB' : mb + ' MB';
    by('manual-total').textContent = fmt ? 'Finished ' + time(length) + (length ? ' · estimated ' + size : '') : 'Short reel · ' + time(length) + ' / 2:00';
    by('manual-note').textContent = (clips.length > 1 ? 'Format applies to all drafts. ' : '') +
      (fmt ? 'Quick preview plays your cuts. Finished preview includes effects at reduced resolution. Saves to Long Videos.' :
      'Need more time? Switch to a long video without losing your cuts.');
  }
  if (manual) {
    by('whole-recording').onclick = () => {
      if (!clip.ranges.length && !unfinishedTrim()) finishChange([[0,duration]], 'Full recording added.', [0,duration]);
    };
    const select = by('manual-format');
    select.onchange = () => {
      stop(); sound.stop(); touch(); refresh();
    };
    editor.querySelectorAll('[data-switch-long]').forEach(b => b.onclick = () => {
      select.value = 'original';
      select.onchange();
      select.focus();
      select.scrollIntoView({block:'center'});
    });
  }

  function refresh() {
    voiceControls();
    transcriptEditor?.sync(clip, exportedLength(clip.ranges), Boolean(histories.get(clip.number)?.length));
    clip.cover=clamp(clip.cover,0,Math.max(0,Math.min(total(clip.ranges),finished(clip.ranges))-40));
    for(const [id,key] of [['fade-in','fadeIn'],['fade-out','fadeOut'],['join-default','join']])by(id).value=(clip.effects[key]??0)/1000;
    if (by('ending-note')) {
      const suggested=clip.endingAdvice?.suggested;
      by('ending-note').textContent = suggested?.length ? 'Suggested ending in the recording: '+time(suggested.at(-1)[1]) :
        (clip.endingAdvice ? 'A complete conclusion could not be confirmed. Listen to the recording and adjust the cut.' : '');
      by('use-ending').hidden=!suggested?.length || JSON.stringify(suggested)===JSON.stringify(clip.ranges);
      const closing=(suggested?.length ? suggested : clip.ranges).at(-1);
      showClosingWords(closing);
      by('listen-ending').disabled=!closing;
      by('listen-ending').onclick=()=>audition([[Math.max(closing[0],closing[1]-8000),closing[1]]]);
      by('use-ending').onclick=()=>finishChange(copy(suggested),'Suggested closing cut applied.');
    }
    showTemplate();
    by('cut-title').value = clip.title;
    by('starting-excerpt').hidden = !clip.excerpt;
    by('excerpt-text').textContent = clip.excerpt;
    by('include').checked = clip.included;
    if (manual) {
      by('include').disabled = !clip.ranges.length;
      by('open-passages').textContent = clip.ranges.length ? 'Edit passages' : 'Mark first passage';
    }
    by('exposure').value = clip.exposure;
    by('center').value = clip.center;
    by('cover-time').textContent = clip.effects.autoCover ? 'Automatic · clear frame' : time(coverTime()) + ' into video';
    const topicReel = editor.dataset.topicReel === 'topic_reels';
    const length = exportedLength(clip.ranges);
    if (manual) showFormat(length);
    by('cut-length').textContent = format() ? 'Finished video ' + time(length) + ' · ' + time(total(clip.ranges)) + ' selected' : 'Reel length ' + time(length) + (topicReel ? ' · Target 1:30–2:00' : ' · ' + time(total(clip.ranges)) + ' of 2:00 footage used');
    by('cut-length').classList.toggle('over-budget', !format() && (length > 120000 || (topicReel ? finished(clip.ranges) < 90000 : total(clip.ranges) > 120000)));
    by('undo').hidden = !histories.get(clip.number)?.length;
    keptBands();
    markView();
    position();
    look();
    tabs();
    passages();
    status();
    aiStatus();
  }
  by('cut-title').oninput = e => {
    clip.title = e.target.value;
    touch();
    look();
  };
  by('include').onchange = e => {
    clip.included = e.target.checked;
    touch();
  };
  if (by('picture-retry')) by('picture-retry').onclick=()=>{pictureKey='';look();};
  for (const [id,key] of [['auto-light','autoLight'],['auto-speaker','autoSpeaker']]) {
    if (by(id)) by(id).onchange = e => {
      clip.effects[key]=e.target.checked;
      if (key==='autoSpeaker' && e.target.checked) clip.effects.fit=false;
      compare=false; touch(); look();
    };
  }
  by('exposure').oninput = e => {
    clip.exposure = Number(e.target.value);
    compare = false;
    touch();
    look();
  };
  by('center').oninput = e => {
    clip.effects.autoSpeaker=false; compare=false;
    clip.center = Number(e.target.value);
    touch();
    look();
  };
  by('compare').onclick = () => {
    compare = !compare;
    look();
  };
  function coverTime(){
    if(clip.cover>0 || !clip.effects.autoCover)return clip.cover;
    const length=finished(clip.ranges), fi=clip.effects.fadeIn||0, fo=clip.effects.fadeOut||0;
    return Math.min(Math.max(0,length-1000/30),Math.ceil(fi*Math.min(1,Math.max(0,length-1000/30)/Math.max(1,fi+fo))*.03)*1000/30);
  }
  for(const [id,key,max] of [['fade-in','fadeIn',3],['fade-out','fadeOut',3],['join-default','join',1]]){
    by(id).onchange=e=>{clip.effects[key]=Math.round(clamp(Number(e.target.value)||0,0,max)*1000);touch();refresh();};
  }
  by('picture-zoom').oninput=e=>{clip.effects.zoom=Number(e.target.value);touch();look();};
  by('vertical').oninput=e=>{clip.effects.autoSpeaker=false;clip.effects.vertical=Number(e.target.value);touch();look();};
  function resetPicture(fit){Object.assign(clip.effects,{fit,zoom:100,autoSpeaker:false});delete clip.effects.vertical;clip.center=50;touch();refresh();}
  by('fit-picture').onclick=()=>resetPicture(true);by('reset-picture').onclick=()=>resetPicture(false);
  const aperture=video.parentElement;let pictureDrag=null;
  aperture.onpointerdown=e=>{const box=aperture.getBoundingClientRect(),picture=video.getBoundingClientRect();
    pictureDrag={x:e.clientX,y:e.clientY,center:clip.center,vertical:Number(by('vertical').value),dx:box.width-picture.width,dy:box.height-picture.height};
    aperture.setPointerCapture(e.pointerId);};
  aperture.onpointermove=e=>{if(!pictureDrag)return;
    clip.effects.autoSpeaker=false;
    if(Math.abs(pictureDrag.dx)>1)clip.center=clamp(pictureDrag.center+100*(e.clientX-pictureDrag.x)/pictureDrag.dx,0,100);
    if(Math.abs(pictureDrag.dy)>1)clip.effects.vertical=clamp(pictureDrag.vertical+100*(e.clientY-pictureDrag.y)/pictureDrag.dy,0,100);
    by('center').value=clip.center;touch();look();};
  aperture.onlostpointercapture=()=>{pictureDrag=null;};
  let previewToken = 0;
  const dialog = by('finished-dialog'), player = by('finished-player');
  function closeFinished() { dialog.close(); }
  by('close-finished').onclick = closeFinished;
  dialog.onclose = () => { ++previewToken; player.pause(); player.removeAttribute('src'); player.load(); };
  async function previewFinished(offset=0, still=false, proposal=null, original=false) {
    if (unfinishedTrim()) return;
    stop(); placePicture(false);
    const key = ++previewToken, number = clip.number, generation = generations.get(number);
    const requestedRevision = revision;
    const current = () => key === previewToken && dialog.open && number === clip.number &&
      revision === requestedRevision && generations.get(number) === generation &&
      (!proposal || by('extension-preview')?.dataset.selection === proposal.selection);
    const ranges = proposal?.ranges || clip.ranges;
    const cover = proposal && !clip.effects.autoCover ? clamp(reelAt(ranges,sourceAt(clip.ranges,clip.cover)),0,Math.max(0,finished(ranges)-40)) : clip.cover;
    const effects = {...clip.effects};
    if (original) Object.assign(effects, {autoVoice:false, voiceGain:0});
    const row = {...clip, ranges, effects, cover, frozen:undefined,
      selectedDesign:clip.templateKey==='current' ? undefined : templateFor(clip).design};
    const clock = outputClock(ranges, effects);
    const progress = by('preview-progress'), nav = by('preview-navigation');
    player.pause(); player.hidden=true; nav.hidden=true;
    progress.textContent='Preparing the preview with your current edits…';
    if (!dialog.open) dialog.showModal();
    try {
      const {id} = await post(editor.dataset.finished, {number,revision,manualFormat:format(),proposal:row});
      const url = editor.dataset.finished+'?id='+id;
      while (current()) {
        const r = await fetch(url+'&status=1',{cache:'no-store'});
        if (!r.ok) throw Error('Preview expired. Close it and try again.');
        const {state,voiceGain,message} = await r.json();
        if (format() && state === 'queued') progress.textContent = 'Preview queued. You can close this window and reopen it while processing continues.';
        if (message && state === 'running') progress.textContent = message;
        if (!current()) break;
        if (state === 'done') {
          let index=0;
          function updatePassage() {
            index = Math.max(0,clock.findLastIndex(p=>p.start <= player.currentTime*1000));
            const p=clock[index];
            by('preview-passage').textContent='Passage '+(index+1)+' of '+clock.length+' · Recording '+time(p.a)+'–'+time(p.b);
            by('preview-prev').disabled=index===0;
            by('preview-next').disabled=index===clock.length-1;
          }
          by('preview-prev').onclick=()=>{player.currentTime=clock[index-1].start/1000;};
          by('preview-next').onclick=()=>{player.currentTime=clock[index+1].start/1000;};
          by('preview-edit').hidden=Boolean(proposal);
          by('preview-edit').onclick=()=>{closeFinished();openRange(ranges[index]);};
          const ab=by('preview-compare');
          ab.hidden=!(clip.effects.autoVoice || clip.effects.voiceGain);
          ab.textContent=original ? 'Hear with boost' : 'Hear without boost';
          ab.onclick=()=>previewFinished(player.currentTime,player.paused,proposal,!original);
          progress.textContent=ab.hidden ? '' : original ? 'Original audio level' : 'Original audio boost: +'+(voiceGain || 0)+' dB';
          player.ontimeupdate=updatePassage;
          player.onloadedmetadata=()=>{if(current()){player.currentTime=offset;updatePassage();if(!still)player.play().catch(()=>{});}};
          player.hidden=false; nav.hidden=false; player.src=url; updatePassage(); return;
        }
        if (['failed','cancelled'].includes(state)) throw Error(message || 'Preview interrupted. Close it and try again.');
        await new Promise(resolve=>setTimeout(resolve,1200));
      }
      if (key===previewToken && dialog.open) progress.textContent='The draft changed. Close this preview and reopen it.';
    } catch(e) {if(key===previewToken) progress.textContent=e.message;}
  }
  by('reset-ev').onclick = () => {
    clip.exposure = 0;
    compare = false;
    touch();
    refresh();
  };
  by('view-cover').onclick = () => {
    stop();
    previewFinished(coverTime()/1000,true);
  };
  by('auto-cover').onclick=()=>{clip.cover=0;clip.effects.autoCover=true;touch();refresh();};
  by('set-cover').onclick = () => {
    if (!clip.ranges.some(([a, b]) => now() >= a && now() < b)) return notify('Choose a frame in a kept passage.');
    clip.effects.autoCover=false;
    clip.cover = Math.min(reelAt(clip.ranges, now()), Math.max(0, finished(clip.ranges) - 40));
    touch();
    refresh();
  };
  by('open-passages').onclick = () => {
    if (manual && !clip.ranges.length && by('range-editor').hidden) openRange(null);
    else focusHeading(by('range-editor').hidden ? 'passage-heading' : 'range-heading');
  };
  by('open-topic').onclick = () => {
    by('ai-panel').open = true;
    by('ai-panel').querySelector('summary').scrollIntoView({block:'start'});
    by('cut-topic').focus({preventScroll:true});
  };
  by('mark-range').onclick = () => openRange(null);
  by('back-passages').onclick = () => {
    stop(); closeRange(); refresh(); focusHeading('passage-heading');
  };
  by('preview-range').onclick = () => {
    if (sequence && !by('local-picture').hidden) stop();
    else audition([marks()], false, true);
  };
  by('choose-add').onclick = () => { intent = 'add'; rangeControls(...inputMarks()); };
  by('choose-cut').onclick = () => { intent = 'cut'; rangeControls(...inputMarks()); };
  by('in-here').onclick = () => mark(0, playhead());
  by('out-here').onclick = () => mark(1, playhead());
  for (const [i, id] of ['mark-in','mark-out'].entries()) {
    by(id).oninput = () => rangeControls(...inputMarks());
    by(id).onchange = () => {
      const range = inputMarks();
      changeMarks(...range, range[i]);
    };
  }
  by('update-passage').onclick = () => {
    if (trimMarks) finishChange(clip.ranges.map(r => r[0] === selectedPassage ? trimMarks : r), 'Passage timing updated.', trimMarks);
  };
  by('only').onclick = () => finishChange([clip.marks], 'All passages replaced with the marked range.');
  by('add').onclick = () => finishChange([...clip.ranges, clip.marks], 'Marked footage added.');
  by('remove').onclick = () => {
    const [lo, hi] = clip.marks;
    finishChange(clip.ranges.flatMap(([a, b]) => [
      [a, Math.min(b, lo)], [Math.max(a, hi), b]
    ].filter(([x, y]) => y > x)), 'Marked footage removed.');
  };
  function undoPassages(focus=true) {
    const before = histories.get(clip.number)?.pop();
    if (before) {
      stop(); closeRange();
      Object.assign(clip, before);
      touch(); refresh();
      by('passage-feedback').textContent = 'Previous passages restored.';
      if(focus) focusHeading('passage-heading');
    }
  }
  by('undo').onclick=()=>undoPassages();

  function draw() {
    const canvas = by('track-art');
    const viewport = by('track-scroll');
    const width = viewport.clientWidth;
    if (!width) return;
    const fullWidth = Math.max(1, by('track').clientWidth);
    const left = viewport.scrollLeft;
    const span = view[1] - view[0];
    const sourceTime = x => view[0] + x * span / fullWidth;
    by('source-length').textContent = time(sourceTime(left)) + ' – ' + time(sourceTime(Math.min(fullWidth, left+width))) + ' in recording';
    canvas.style.left = left + 'px';
    canvas.style.width = width + 'px';
    canvas.width = width;
    canvas.height = 118;
    const ctx = canvas.getContext('2d');
    ctx.fillStyle = '#27364a';
    ctx.fillRect(0, 0, width, 118);
    if (sprite) {
      for (let tile = Math.floor(left / 96); tile * 96 < left + width; tile++) {
        const frame = Math.min(overview.frames - 1, Math.floor(sourceTime(tile * 96) * overview.frames / duration));
        ctx.drawImage(sprite, frame * 96, 0, 96, 54, tile * 96 - left, 0, 96, 65);
      }
    }
    ctx.fillStyle = '#b8ddd9';
    const peaks = overview.peaks || [];
    for (let x = 0; x < width && peaks.length; x += 2) {
      const bin = Math.min(peaks.length - 1, Math.floor((left + x) / fullWidth * peaks.length));
      const size = Math.max(1, peaks[bin] * .39);
      ctx.fillRect(x, 90 - size / 2, 2, size);
    }
    const rawStep = Math.max(1, 110 * span / fullWidth);
    const magnitude = 10 ** Math.floor(Math.log10(rawStep));
    const step = [1, 2, 5, 10].find(n => n * magnitude >= rawStep) * magnitude;
    const firstTick = Math.ceil(sourceTime(left) / step) * step;
    ctx.font = '11px monospace';
    for (let tick = firstTick; tick < sourceTime(left + width); tick += step) {
      const x = (tick - view[0]) * fullWidth / span - left;
      const label = time(tick);
      ctx.fillStyle = '#172235c9';
      ctx.fillRect(x, 43, ctx.measureText(label).width + 9, 17);
      ctx.fillStyle = '#fff';
      ctx.fillText(label, x + 4, 55);
    }
  }

  function magnify(value) {
    zoom = clamp(value, 1, 64);
    by('track').style.width = (100 * zoom) + '%';
    by('track-scroll').scrollLeft = by('track').clientWidth * percent(now()) / 100 - by('track-scroll').clientWidth / 2;
    by('zoom-level').textContent = zoom + '×';
    by('zoom-out').disabled = zoom === 1;
    by('zoom-in').disabled = zoom === 64;
    by('zoom-fit').setAttribute('aria-pressed', String(!detailView && zoom === 1));
    draw();
  }
  by('zoom-in').onclick = () => magnify(zoom * 2);
  by('zoom-out').onclick = () => magnify(zoom / 2);
  by('zoom-fit').onclick = () => showTimelineView(false);
  by('zoom-detail').onclick = () => showTimelineView(true);
  new ResizeObserver(draw).observe(by('track-scroll'));
  by('track-scroll').addEventListener('scroll', draw, {passive:true});
  const track = by('track');
  track.setAttribute('aria-valuemax', String(duration / 1000));

  function where(e) {
    const r = track.getBoundingClientRect();
    return clamp(Math.round(view[0] + (e.clientX - r.left) / r.width * (view[1] - view[0])), view[0], view[1]);
  }
  let drag = null;
  track.onpointerdown = e => {
    const side = e.target === by('handle-in') ? 0 : e.target === by('handle-out') ? 1 : null;
    stop();
    drag = {side, offset: side === null ? 0 : marks()[side] - where(e)};
    track.setPointerCapture(e.pointerId);
    if (side === null) seek(where(e));
    else e.preventDefault();
  };
  track.onpointermove = e => {
    if (!drag) return;
    if (drag.side === null) seek(where(e));
    else mark(drag.side, clamp(where(e) + drag.offset, drag.side ? marks()[0] + 1 : 0, drag.side ? duration : marks()[1] - 1), true);
  };
  track.onpointerup = track.onpointercancel = () => {
    drag = null;
  };
  document.addEventListener('keydown', e => {
    if (e.ctrlKey || e.altKey || e.metaKey || /INPUT|SELECT|TEXTAREA/.test(e.target.tagName) || editor.inert) return;
    const key = e.key.toLowerCase();
    if (key === ' ' && e.target === track) {
      e.preventDefault();
      if (!e.repeat) by('play-from-here').click();
      return;
    }
    if (!by('range-editor').hidden && (key === 'i' || key === 'o')) {
      e.preventDefault();
      mark(key === 'i' ? 0 : 1, playhead());
    }
    if ((key === 'arrowleft' || key === 'arrowright') && track.contains(e.target)) {
      e.preventDefault();
      const delta = (key === 'arrowleft' ? -1 : 1) * (e.shiftKey ? 1000 : 33);
      if (e.target === by('handle-in') || e.target === by('handle-out')) {
        const side = e.target === by('handle-in') ? 0 : 1;
        mark(side, marks()[side] + delta, true);
      } else {
        stop();
        seek(playhead() + delta);
      }
    }
  });
  async function post(url, data) {
    const r = await fetch(url, {
      method: 'POST',
      headers: {
        'X-CSRFToken': token,
        'Content-Type': 'application/json'
      },
      body: JSON.stringify(data)
    });
    if (!r.headers.get('Content-Type')?.includes('application/json')) throw Error('Could not save this request. Check your connection and access.');
    const result = await r.json();
    if (!r.ok) throw Error(result.error || 'The request failed.');
    return result;
  }
  async function save(action) {
    if (running || unfinishedTrim()) return;
    stop();
    notify('');
    running = true;
    editor.inert = true;
    try {
      const result = await post(editor.dataset.save, {
        action, manualFormat:format(),
        reviewedEnding:by("reviewed-ending")?.checked === true,
        revision,
        clips:clips.map(c=>({...c, frozen:undefined, selectedDesign:c.templateKey==='current'?undefined:templateFor(c).design}))
      });
      clips.forEach(c=>{c.frozen=templateFor(c);c.templateKey='current';});
      showTemplate();
      revision = result.revision;
      document.getElementById("rs-batch").dataset.revision = revision;
      dirty = false;
      saved = true;
      by('initial-status').replaceChildren();
      status();
      shownAI = '';
      aiStatus();
      if (action === 'render') location.reload();
    } catch (e) {
      notify(e.message);
    } finally {
      running = false;
      editor.inert = false;
    }
  }
  by('save-draft').onclick = () => save('draft');
  by('export').onclick = () => save('render');
  window.addEventListener('beforeunload', e => {
    if (dirty || trimChanged()) {
      e.preventDefault();
      e.returnValue = '';
    }
  });
  by('ask-ai').onclick = async () => {
    const topic = by('cut-topic').value.trim(),
      target = Math.round(Number(by('ai-target').value) * 1000);
    if (!topic || !Number.isFinite(target) || target < 1000 || target > 120000) return notify('Enter a topic and a target of 1–120 seconds.');
    const current = clip,
      gen = generations.get(clip.number) || 0;
    by('ask-ai').disabled = true;
    by('ai-progress').textContent = 'Looking in the recording transcript…';
    by('ai-result').replaceChildren();
    try {
      const result = await post(editor.dataset.topic, {
        number: current.number,
        revision,
        topic,
        target,
        baseline: current.ranges,
        scope: by('ai-scope').value === 'source' ? [0, duration] : current.marks
      });
      requests.set(result.id, gen);
      if(result.task) {
        ++pollVersion;
        lastTasks=[result.task,...lastTasks.filter(t=>t.id!==result.id)];
        shownAI='';
        aiStatus();
        if(['queued','running'].includes(result.task.status)) schedulePoll(250);
      } else await poll();
    } catch (e) {
      shownAI='';aiStatus();
      notify(e.message);
    } finally {
      by('ask-ai').disabled = false;
    }
  };

  function aiStatus() {
    const result = by('ai-result');
    const task = lastTasks.find(t => t.kind === 'topic' && t.parameters.number === clip.number);
    const generation = generations.get(clip.number) || 0;
    const stale = task && (task.revision !== revision || (task.parameters.baseline && JSON.stringify(task.parameters.baseline) !== JSON.stringify(clip.ranges)) || generation !== (requests.get(task.id) ?? 0));
    const canAdd = task && (!stale || (task.revision === revision && topicAddGenerations.get(task.id) === generation));
    const extensions = task ? lastTasks.filter(t => t.kind === 'extension' && t.parameters.search === task.id && t.revision === revision) : [];
    const key = JSON.stringify([clip.number, task?.id, task?.status, task?.result, stale, canAdd, generation, extensions]);
    if (shownAI === key) return;
    shownAI = key;
    const sameTask = task && result.dataset.task === String(task.id);
    const scroll = sameTask ? result.querySelector('.topic-matches')?.scrollTop : 0;
    const optionsOpen = sameTask && result.querySelector('details')?.open;
    const focus = sameTask && result.contains(document.activeElement) ? document.activeElement.id : '';
    result.replaceChildren();
    result.dataset.task = task ? String(task.id) : '';
    const progress = by('ai-progress');
    progress.textContent = task ? task.result.message || '' : '';
    if (!task) return;
    const pending=['queued','running'].includes(task.status);
    const rows = task.result.passages || [];
    if (!progress.textContent) progress.textContent = pending ? 'Looking for relevant passages…' : '“' + task.parameters.topic + '” · ' + rows.length + (rows.length === 1 ? ' passage found' : ' passages found');
    const partial=pending || task.status==='failed';
    if(partial && rows.length){
      const label=document.createElement('strong');
      label.textContent=task.result.verified?'Verified cuts available now':'Transcript matches available now';
      result.append(label);
    }
    if (!topicSelections.has(task.id)) topicSelections.set(task.id, new Map());
    const selected = topicSelections.get(task.id);
    if (!rows.length && !selected.size) return;
    const list = showTopicMatches(result, task, selected, stale, canAdd, extensions);
    list.scrollTop = scroll || 0;
    if (optionsOpen) result.querySelector('details').open = true;
    if (focus) by(focus)?.focus({preventScroll: true});
  }

  function showTopicMatches(result, task, selected, stale, canAdd, extensions) {
    const rows = task.result.passages || [];
    const rangeKey = row => row.start + '-' + row.end;
    const matches = new Map(rows.map(row => [rangeKey(row), row]));
    const earlier = [...selected.values()].filter(row => !matches.has(rangeKey(row)));
    const controls = document.createElement('div');
    controls.className = 'cut-actions topic-selection';
    const count = document.createElement('output');
    const checks = new Map();
    const selectedRanges = () => combine([...selected.values()].map(row => [row.start, row.end]));
    const play = button('Play selected', () => audition(selectedRanges()));
    function changePassages(addToReel) {
      if (unfinishedTrim()) return;
      const picked = selectedRanges();
      for (const row of selected.values()) if (row.text) excerpts.set(row.start + '-' + row.end, row.text);
      if (!addToReel) {
        finishChange(picked, 'Reel passages replaced with your selection.');
        return;
      }
      if (finishChange([...clip.ranges, ...picked], 'Selected footage added.')) {
        // Further picks from this search can be added until another edit changes the draft.
        topicAddGenerations.set(task.id, generations.get(clip.number));
        aiStatus();
      }
    }
    const add = button(format() ? 'Add selected to video' : 'Add selected to reel', () => changePassages(true));
    add.className = 'btn btn-primary';
    const extend = button('Extend to 1 minute', () => requestExtension(false));
    extend.id = 'topic-extend';
    const review = document.createElement('section');
    review.id = 'extension-review';
    review.setAttribute('aria-label', 'Review proposed extension');
    async function requestExtension(whole) {
      if (unfinishedTrim() || extensionRequests.has(task.id)) return;
      const generation = generations.get(clip.number) || 0;
      const seeds = selectedRanges();
      extensionRequests.add(task.id);
      extend.disabled = true;
      review.hidden = false;
      review.textContent = 'Requesting an extension…';
      try {
        const data = await post(editor.dataset.extend, {
          search:task.id, seeds, whole, revision,
          baseline:clip.ranges, effects:clip.effects
        });
        requests.set(data.task.id, generation);
        preferredExtension.set(JSON.stringify([task.id,seeds,data.task.revision]), data.task.id);
        ++pollVersion;
        lastTasks = [data.task, ...lastTasks.filter(t => t.id !== data.task.id)];
        if (['queued','running'].includes(data.task.status)) schedulePoll(250);
      } catch (err) {
        extensionRequests.delete(task.id);
        update();
        const message = document.createElement('p');
        message.setAttribute('role','alert'); message.textContent = err.message;
        review.hidden = false; review.append(message);
        return;
      }
      extensionRequests.delete(task.id);
      shownAI = '';
      aiStatus();
    }
    const replace = button('Replace all passages with selected', () => changePassages(false));
    const hint = document.createElement('p');
    hint.setAttribute('role', 'status');
    const all = button('Select all', () => {
      for (const [id, {row}] of checks) selected.set(id, row);
      update();
    });
    const clear = button('Clear selection', () => { selected.clear(); update(); });
    all.id = 'topic-select-all';
    clear.id = 'topic-clear';
    play.id = 'topic-play';
    add.id = 'topic-add';
    replace.id = 'topic-apply';
    controls.append(count, all, clear);

    function update() {
      for (const [id, {input}] of checks) input.checked = selected.has(id);
      const picked = selectedRanges();
      const combined = combine([...clip.ranges, ...picked]);
      const combinedLength = total(combined);
      const extra = combinedLength - total(clip.ranges);
      const seedsKey = JSON.stringify(picked);
      const preferred = preferredExtension.get(JSON.stringify([task.id,picked,revision]));
      const current = extensions.find(e =>
        (preferred ? e.id === preferred : JSON.stringify(e.parameters.scope) === JSON.stringify(task.parameters.scope)) &&
        JSON.stringify(e.parameters.seeds) === seedsKey &&
        JSON.stringify(e.parameters.baseline) === JSON.stringify(clip.ranges) &&
        e.parameters.timing.join === (clip.effects.join ?? 0) &&
        clip.ranges.slice(1).every(([start], i) => {
          const k = clip.ranges[i][1] + '-' + start;
          return e.parameters.timing.joins[k] === clip.effects.joins?.[k];
        }) &&
        (requests.get(e.id) ?? 0) === (generations.get(clip.number) || 0));
      const length = exportedLength(combined);
      extend.disabled = !picked.length || combined.length > 64 || length >= 60000 || combinedLength > 120000 ||
        extensionRequests.has(task.id) || Boolean(current && current.status !== 'failed' && current.status !== 'cancelled');
      review.hidden = !current && (!picked.length || length < 60000);
      review.replaceChildren();
      if (current) showExtensionReview(review, current, combined, requestExtension);
      else if (picked.length && length >= 60000) review.textContent = 'Your reel with these matches already reaches one minute.';
      count.textContent = selected.size + ' selected · ' + time(total(picked)) + ' of footage';
      all.disabled = selected.size === checks.size;
      clear.disabled = play.disabled = !selected.size;
      add.disabled = !canAdd || !extra || combined.length > 64;
      replace.disabled = !selected.size || stale;
      hint.hidden = !selected.size || !canAdd;
      if (combined.length > 64) hint.textContent = 'A reel can have up to 64 passages. Choose fewer to add.';
      else if (!extra) hint.textContent = 'All selected footage is already in this reel.';
      else {
        hint.textContent = 'Adds ' + elapsed(extra) + ' of new footage.';
        if (!format() && combinedLength > 120000) hint.textContent += ' The draft would contain ' + time(combinedLength) + ' of footage. Trim to 2:00 before rendering.';
      }
    }

    const list = document.createElement('div');
    list.className = 'topic-matches';
    function addMatch(row) {
      const id = rangeKey(row);
      const times = time(row.start) + '–' + time(row.end);
      const item = document.createElement('div');
      item.className = 'topic-match';
      const label = document.createElement('label');
      const input = document.createElement('input');
      input.type = 'checkbox';
      input.id = 'topic-pick-' + id;
      input.setAttribute('aria-label', 'Select ' + times + (row.text ? ' · ' + row.text : ''));
      input.addEventListener('change', () => {
        if (input.checked) selected.set(id, row);
        else selected.delete(id);
        update();
      });
      checks.set(id, {input, row});
      if (selected.has(id)) selected.set(id, row);
      const excerpt = document.createElement('span');
      excerpt.translate = false; excerpt.textContent = row.text || times;
      label.append(input, excerpt);
      const audio = document.createElement('div');
      audio.className = 'cut-actions';
      const listen = button(times, () => audition([[row.start, row.end]]));
      listen.setAttribute('aria-label', 'Play ' + times);
      listen.id = 'topic-play-' + id;
      const context = button('Hear in context', () => audition([[
        Math.max(0, row.start - 2500), Math.min(duration, row.end + 2500)
      ]]));
      context.id = 'topic-context-' + id;
      audio.append(listen, context);
      item.append(label, audio);
      list.append(item);
    }
    for (const row of matches.values()) addMatch(row);
    if (earlier.length) {
      const heading = document.createElement('strong');
      heading.textContent = 'Earlier transcript matches';
      list.append(heading);
      for (const row of earlier) addMatch(row);
    }
    const actions = document.createElement('div');
    actions.className = 'cut-actions';
    actions.append(add, extend, play);
    const options = document.createElement('details');
    options.className = 'range-options';
    const summary = document.createElement('summary');
    summary.textContent = 'More options';
    options.append(summary, replace);
    result.append(controls, list, hint, actions, review, options);
    if (stale) {
      const msg = document.createElement('p');
      msg.textContent = canAdd ? 'Run the search again to replace the current passages.' : 'The draft has changed. Run the search again to use these results.';
      (canAdd ? options : result).append(msg);
    }
    update();
    return list;
  }

  function showExtensionReview(review, task, base, requestExtension) {
    const pending = ['queued','running'].includes(task.status);
    const additions = task.result.passages || [];
    const heading = document.createElement('h3');
    heading.textContent = 'Review extension';
    const progress = document.createElement('p');
    progress.setAttribute('role','status');
    const projected = document.createElement('output');
    const list = document.createElement('div');
    if (!extensionExclusions.has(task.id)) extensionExclusions.set(task.id, new Set());
    const excluded = extensionExclusions.get(task.id);
    const key = r => r.start + '-' + r.end;
    const ranges = () => combine([...base, ...additions.filter(r => !excluded.has(key(r))).map(r => [r.start,r.end])]);
    const preview = button('Preview proposed reel', () => previewFinished(0, false, {
      ranges:ranges(), selection:preview.dataset.selection
    }));
    preview.id = 'extension-preview';
    const apply = button('Apply extension', () => {
      if (unfinishedTrim()) return;
      for (const row of additions) if (!excluded.has(key(row))) excerpts.set(key(row), row.text);
      finishChange(ranges(), 'Extension applied. Save draft to keep these passages.');
    });
    apply.className = 'btn btn-primary';
    const actions = document.createElement('div');
    actions.className = 'cut-actions';
    const whole = button('Search the whole recording', () => requestExtension(true));
    const [lo,hi] = task.parameters.scope;
    function recount() {
      const kept = ranges();
      const length = exportedLength(kept);
      preview.disabled = total(kept) < 1000;
      preview.dataset.selection = JSON.stringify([task.id, kept]);
      projected.textContent = 'Finished reel ' + time(length) + ' · Goal 1:00';
      whole.hidden = pending || (lo === 0 && hi === duration) || length >= 60000;
      if (task.status === 'done' && task.result.finished_ms >= 60000) {
        progress.textContent = length >= 60000 ? 'Your one-minute proposal is ready.' : 'Your checked passages are under one minute.';
      }
      apply.disabled = !additions.some(r => !excluded.has(key(r))) ||
        kept.length > 64 || total(kept) > 120000 || length > 120000;
    }
    for (const row of [...additions].sort((a,b) => a.start-b.start)) {
      const label = document.createElement('label');
      label.className = 'extension-choice';
      const input = document.createElement('input');
      input.type = 'checkbox'; input.id = 'extension-pick-' + key(row);
      input.checked = !excluded.has(key(row));
      input.onchange = () => {
        if (input.checked) excluded.delete(key(row)); else excluded.add(key(row));
        recount();
      };
      const description = document.createElement('span'), why = document.createElement('strong');
      why.textContent = time(row.start) + '–' + time(row.end) + ' · ' + row.reason;
      const excerpt = document.createElement('span');
      excerpt.translate = false; excerpt.textContent = row.text;
      description.append(why, document.createElement('br'), excerpt);
      label.append(input, description); list.append(label);
    }
    progress.textContent = task.result.message || (pending ? 'Checking related speech…' :
      task.result.finished_ms >= 60000 ? 'Your one-minute proposal is ready.' :
      'Found ' + elapsed(task.result.finished_ms ?? finished(base)) + ' including your original footage within this search range.');
    actions.append(preview, apply, whole);
    review.append(heading, progress, projected, list, actions);
    recount();
  }

  function initial(task) {
    if (!task || saved || initialSeen === task.id || applyingInitial) return;
    const el = by('initial-status');
    if (task.status === 'failed') {
      el.textContent = 'No automatic picks are available. You can choose passages manually or search by topic.';
      return;
    }
    if (task.status !== 'done') {
      el.textContent = 'Searching the whole recording for clips. The current ranges are placeholders you can edit.';
      return;
    }

    function apply() {
      applyingInitial = true;
      const plans = task.result.clips || [];
      for (const [i, c] of clips.entries()) {
        const row = plans[i];
        if (!row) {
          c.included = false;
          continue;
        }
        const a = Math.round(row.start * 1000),
          b = Math.round(row.end * 1000);
        if (row.excerpt) excerpts.set(a + '-' + b, row.excerpt);
        Object.assign(c, {
          title: row.title,
          center: row.center,
          marks: [a, b],
          ranges: [
            [a, b]
          ],
          cover: 0,
          excerpt: row.excerpt,
          included: true
        });
      }
      el.replaceChildren();
      initialSeen = task.id;
      closeRange();
      refresh();
      seek(clip.marks[0]);
      applyingInitial = false;
    }
    if (!dirty && selectedPassage === null && !dialog.open && !by('transcript-panel').open) {
      apply();
      return;
    }
    el.replaceChildren(button('Replace current cuts with suggested clips', () => {
      apply();
      touch();
    }));
  }
  let pollVersion=0;
  async function poll() {
    const current=++pollVersion;
    try {
      const r = await fetch(editor.dataset.status, {
        cache: 'no-store'
      });
      if (!r.ok) return;
      const data = await r.json();
      if (current!==pollVersion || data.state !== 'review') return;
      lastTasks = data.tasks;
      if (retryExcerptsAt && Date.now() >= retryExcerptsAt) loadExcerpts();
      if (data.overview.frames && !sprite) {
        overview = data.overview;
        const img = new Image();
        img.onload = () => {
          sprite = img;
          draw();
        };
        img.src = editor.dataset.strip;
      }
      initial(lastTasks.find(t => t.kind === 'initial'));
      aiStatus();
    } catch {
      /* Manual editing works while the worker or network is unavailable. */ }
  }
  video.addEventListener('loadedmetadata', () => {
    if (manual) showFormat(exportedLength(clip.ranges));
    look(); seek(pendingSeek ?? clip.ranges[0]?.[0] ?? clip.marks[0]); pendingSeek = null;
  });
  transcriptEditor = window.reelTranscriptEditor({
    url:editor.dataset.transcript, time, playhead, stop, duration, playing:()=>!video.paused, seek:t=>{stop(); seek(t);}, audition,
    undo:()=>undoPassages(false),
    apply(action, [lo,hi]) {
      if(unfinishedTrim()) return false;
      let next = [[lo,hi]];
      if(action==='add') next=[...clip.ranges,...next];
      if(action==='remove') next=clip.ranges.flatMap(([a,b])=>[
        [a,Math.min(b,lo)], [Math.max(a,hi),b]
      ].filter(([start,end])=>end>start));
      if (JSON.stringify(combine(copy(next))) === JSON.stringify(clip.ranges)) {
        by('transcript-mark').textContent = action==='remove' ? 'This selection is already excluded.' : 'This selection is already included.';
        return false;
      }
      const changed = setRanges(next,[lo,hi]);
      if (!changed) by('transcript-mark').textContent=by('timeline-message').textContent;
      return changed;
    }
  });
  refresh();
  magnify(1);
  let pollTimer;
  function schedulePoll(delay){clearTimeout(pollTimer);pollTimer=setTimeout(pollLoop,delay);}
  async function pollLoop(){
    if(!document.hidden && !running) await poll();
    const pending=lastTasks.some(t=>['topic','extension'].includes(t.kind) && ['queued','running'].includes(t.status));
    schedulePoll(pending?900:3500);
  }
  pollLoop();
})();
