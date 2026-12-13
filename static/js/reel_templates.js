(() => {
  const byId = id => document.getElementById('rt-'+id);
  const form = byId('form');
  if (!form) return;
  const json = id => JSON.parse(byId(id).textContent);
  const catalog = json('catalog');
  const matrices = json('matrices');
  const source = byId('source');
  const picture = byId('picture');
  const ctx = picture.getContext('2d');
  const isVideo = source.tagName === 'VIDEO';
  let design = json('design');
  const originalLook = {name:form.elements.name.value, design:JSON.parse(JSON.stringify(design))};
  let automaticName = originalLook.name;
  let timer, pending, sequence=0, previousGraphic='', artworkURL='';
  const sound=window.reelSoundControls(form.querySelector('.reel-sound'),value=>{design.sound=value;refresh();});
  const title = byId('title'), classic = form.dataset.classic === 'true';

  function drawFrame() {
    const sw = isVideo ? source.videoWidth : source.naturalWidth;
    const sh = isVideo ? source.videoHeight : source.naturalHeight;
    if (!sw || !sh || (isVideo && source.readyState < 2)) return;
    const w = picture.width, h = picture.height;
    ctx.clearRect(0,0,w,h);
    if(design.layout==='framed'){
      ctx.fillStyle=design.bottom.fill; ctx.fillRect(0,0,w,h);
      const cropY=classic?sh*270/1920:0, visible=classic?sh*1250/1920:sh;
      const ch=Math.min(visible,sw*1360/1080),cw=ch*1080/1360;
      ctx.drawImage(source,(sw-cw)/2,cropY+(visible-ch)/2,cw,ch,0,h*270/1920,w,h*1360/1920);
    } else if (classic) {
      const y = sh*270/1920, central = sh*1250/1920;
      const cw = central*9/16;
      ctx.save();
      ctx.filter='blur(10px)';
      ctx.drawImage(source,(sw-cw)/2,y,cw,central,-9,-9,w+18,h+18);
      ctx.restore();
      ctx.drawImage(source,0,y,sw,central,0,h*270/1920,w,h*1250/1920);
    } else {
      ctx.drawImage(source,0,0,w,h);
    }
  }

  function changeFilter() {
    const amount = design.strength/100;
    const m = matrices[design.filter].map((v,i) => matrices.natural[i]+amount*(v-matrices.natural[i]));
    byId('matrix').setAttribute('values',[...m.slice(0,3),0,0,...m.slice(3,6),0,0,...m.slice(6),0,0,0,0,0,1,0].join(' '));
    byId('strength-read').textContent=design.strength+'%';
  }

  function refresh() {
    form.elements.design.value=JSON.stringify(design);
    changeFilter();drawFrame();
    const key=JSON.stringify([design.layout,design.font,design.top,design.bottom,title.value]);
    if (key===previousGraphic) return;
    previousGraphic=key;
    const version=++sequence;
    clearTimeout(timer);
    if (pending) pending.abort();
    timer=setTimeout(async()=>{
      const controller=new AbortController();
      pending=controller;
      try {
        const payload=new URLSearchParams({design:JSON.stringify(design),title:title.value});
        const res=await fetch(form.dataset.preview,{method:'POST',body:payload,
          headers:{'X-CSRFToken':form.elements.csrfmiddlewaretoken.value},signal:controller.signal});
        if (!res.ok) {
          const error=await res.json();
          throw new Error(error.error || 'Preview unavailable.');
        }
        const blob=await res.blob();
        if(version!==sequence) return;
        const next=URL.createObjectURL(blob);
        const img=byId('art');
        img.src=next;
        img.hidden=false;
        if(artworkURL) URL.revokeObjectURL(artworkURL);
        artworkURL=next;
        byId('status').textContent='';
      } catch(error) {
        if(error.name!=='AbortError' && version===sequence) {
          byId('status').textContent=error.message || 'Preview unavailable.';
          previousGraphic='';
        }
      }
    },100);
  }

  function readout(group, key) {
    const output=group.querySelector('[data-read="'+key+'"]');
    if (output) output.textContent=design[group.dataset.group][key]+(key==='size'?' px':'%');
  }
  function populate() {
    form.querySelectorAll('[data-field]').forEach(input=>{
      const group=input.closest('[data-group]'),key=input.dataset.field;
      input.value=design[group.dataset.group][key];
      readout(group,key);
    });
    byId('layout').value=design.layout || 'full';
    sound.set(design.sound || {track:'off',level:25,duck:true});
    byId('filter').value=design.filter;
    byId('strength').value=design.strength;
    byId('font').value=design.font;
    refresh();
  }
  form.querySelectorAll('[data-panel]').forEach(button=>button.addEventListener('click',()=>{
    const panel=button.dataset.panel;
    form.querySelectorAll('[data-panel]').forEach(b=>b.setAttribute('aria-pressed',String(b===button)));
    form.querySelectorAll('[data-group]').forEach(g=>{g.hidden=g.dataset.group!==panel;});
  }));
  byId('looks').addEventListener('change',event=>{
    const selected=catalog.find(t=>t.key===event.target.value) || originalLook;
    design=JSON.parse(JSON.stringify(selected.design));
    if (form.dataset.editing!=='true' && (!form.elements.name.value || form.elements.name.value===automaticName)) {
      form.elements.name.value=selected.name;
    }
    automaticName=selected.name;
    populate();
  });
  form.querySelectorAll('[data-insert]').forEach(b=>b.addEventListener('click',()=>{
    const input=form.querySelector('[data-group="'+b.dataset.insert+'"] [data-field=text]');
    if(input.value.length-(input.selectionEnd-input.selectionStart)+7>180) return;
    input.setRangeText('{title}',input.selectionStart,input.selectionEnd,'end');
    input.focus();
    input.dispatchEvent(new Event('input',{bubbles:true}));
  }));
  form.addEventListener('input',event=>{
    const el=event.target, key=el.dataset.field;
    if (key) {
      const group=el.closest('[data-group]');
      design[group.dataset.group][key]=el.type==='range'?Number(el.value):el.value;
      readout(group,key);
    } else if(el===byId('layout')) design.layout=el.value;
    else if(el===byId('filter')) design.filter=el.value;
    else if(el===byId('strength')) design.strength=Number(el.value);
    else if(el===byId('font')) design.font=el.value;
    else if(el!==title) return;
    refresh();
  });
  if (isVideo) {
    const button=byId('play'),seek=byId('seek');
    source.addEventListener('loadedmetadata',()=>{seek.max=source.duration;});
    for(const event of ['loadeddata','seeked','timeupdate']) source.addEventListener(event,drawFrame);
    source.addEventListener('timeupdate',()=>{
      seek.value=source.currentTime;
      byId('time').textContent=Math.floor(source.currentTime/60)+':'+String(Math.floor(source.currentTime%60)).padStart(2,'0');
    });
    function playback() {
      if(source.paused || source.ended) return;
      drawFrame();
      if(source.requestVideoFrameCallback) source.requestVideoFrameCallback(playback);
      else requestAnimationFrame(playback);
    }
    source.addEventListener('play',()=>{button.textContent='Pause';if(form.dataset.mixed!=='true')sound.start(source.currentTime,source);playback();});
    source.addEventListener('pause',()=>{button.textContent='Play reel';sound.pause();});
    button.addEventListener('click',()=>{if(source.paused)source.play().catch(()=>{byId('status').textContent='Unable to play this reel.';});else source.pause();});
    seek.addEventListener('input',()=>{source.currentTime=Number(seek.value);});
  } else {
    source.addEventListener('load',drawFrame);
  }
  drawFrame();populate();
})();
