(() => {
  const one = (s) => document.querySelector('.gi ' + s);
  const all = (s) => document.querySelectorAll('.gi ' + s);
  if (one('[data-refresh]')) setTimeout(() => {
    if (!document.hidden && !one('form:focus-within')) window.location.reload();
    else document.addEventListener('visibilitychange', () => { if (!document.hidden) window.location.reload(); });
  }, 4500);
  all('[data-confirm]').forEach(el => el.addEventListener('click',ev=>{
    if(!window.confirm(el.dataset.confirm)) ev.preventDefault();
  }));
  one('[data-print]')?.addEventListener('click',()=>window.print());
  all('.g-upload').forEach(form=>form.addEventListener('submit',ev=>{
    if (form.dataset.busy) { ev.preventDefault(); return; }
    form.dataset.busy='1';
    form.querySelector('.upload-status').textContent='Preparing your entry…';
  }));
  all('.photos input[type=file]').forEach(input=>{
    const panel=input.closest('.g-drop'), image=panel.querySelector('img');
    input.addEventListener('change',()=>{
      if (image.src) URL.revokeObjectURL(image.src);
      image.hidden=!input.files.length;
      if(input.files.length) image.src=URL.createObjectURL(input.files[0]);
    });
    image.onerror=()=>image.hidden=true;
    if (navigator.maxTouchPoints || window.matchMedia('(pointer:coarse)').matches) {
      const camera=document.createElement('input'),button=document.createElement('button');
      camera.type='file'; camera.hidden=true; camera.accept='image/*'; camera.capture='environment';
      button.type='button'; button.className='gbtn'; button.textContent='Take photo';
      button.addEventListener('click',()=>camera.click());
      camera.addEventListener('change',()=>{
        if(camera.files.length){input.files=camera.files;input.dispatchEvent(new Event('change'));}
      });
      panel.append(camera,button);
    }
  });
  one('[data-manual]')?.addEventListener('click',()=>all('.photos input').forEach(el=>el.value=''));
  one('[name=folder]')?.addEventListener('change',ev=>{one('#pdf-options').hidden=!!ev.target.value;});
  const mode=one('#id_mode'),match=one('#id_match');
  if(mode) {
    const update=()=>{
      const hints={
        catalogue:'Save details and references without changing physical stock.',
        count:'Enter the total on this shelf, including damaged, binding and reserved copies. This replaces the previous count.',
        receive:'Add incoming copies to this shelf. Include any damaged, binding and reserved copies in the quantity.',
        issue:'Remove available copies from this shelf.',
        transfer:'Move available copies between two shelves. The total stays the same.'
      };
      one('#mode-hint').textContent=hints[mode.value];
      one('#destination').hidden=mode.value!=='transfer';
      one('#shelf-fields').hidden=mode.value==='catalogue';
      const conditions=['count','receive'].includes(mode.value);
      all('.condition').forEach(el=>el.hidden=!conditions);
      one('#stock-balance').hidden=!conditions;
      const qty=Number(one('#id_quantity').value);
      const free=qty-Array.from(all('.condition input')).reduce((s,el)=>s+Number(el.value),0);
      one('#stock-balance').textContent=free<0?'Condition counts exceed quantity.':free+' available in this count';
    };
    const apply=()=>{
      one('#book-fields').hidden=!!match.value.trim();
      one('#matching').hidden=!match.value.trim();
    };
    all('[data-match]').forEach(el=>el.addEventListener('click',()=>{match.value=el.dataset.match;apply();match.focus();}));
    match.addEventListener('input',apply); apply();
    mode.addEventListener('change',update);
    all('#shelf-fields input').forEach(el=>el.addEventListener('input',update)); update();
  }
  one('#report-type')?.addEventListener('change',ev=>ev.target.form.requestSubmit());
  all('input[name=fmt]').forEach(el=>el.addEventListener('change',()=>{
    if(one('#include-photos'))one('#include-photos').hidden=el.value!=='xlsx';
  }));
  all('[data-columns]').forEach(el=>el.addEventListener('click',()=>all('[name=column]').forEach(c=>c.checked=el.dataset.columns==='all')));
  all('[name=selected]').forEach(el=>el.addEventListener('change',()=>{
    const n=all('[name=selected]:checked').length;
    one('#export-selected').textContent=n?'Export selected ('+n+')':'Export results';
  }));
})();

(() => {
  const picker = document.querySelector('#g-picker');
  if (picker) {
    const boxes = Array.from(picker.querySelectorAll('input[name=pick]'));
    function updateSelection() {
      const count = boxes.filter(box => box.checked).length;
      picker.querySelector('#g-selected').textContent = count + ' of 4 selected';
      picker.querySelector('button').disabled = count < 2 || count > 4;
      boxes.forEach(box => { box.disabled = !box.checked && count >= 4; });
    }
    picker.addEventListener('change', updateSelection);
    window.addEventListener('pageshow', updateSelection);
    updateSelection();
  }
  document.querySelectorAll('.gi [data-fill]').forEach(button => {
    button.addEventListener('click', () => {
      const field = document.getElementById(button.dataset.fill);
      field.value = button.value;
      field.focus();
      button.closest('details').open = false;
    });
  });
})();
