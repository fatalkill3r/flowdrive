/* Sound preview shared by the template designer and the reel timeline. */
window.reelSoundControls = function (root, onChange) {
  const tracks = ['keys', 'flute', 'bells', 'pad', 'chimes'];
  const track = root.querySelector('[data-track]'), level = root.querySelector('[data-level]');
  const duck = root.querySelector('[data-duck]'), audition = root.querySelector('[data-audition]');
  const music = new Audio();
  music.preload = 'none';
  let number = 1, mode = '', locked = false;
  let context, analyser, samples, frame, voiceLevel = 0.1;
  function value() { return {track: track.value, level: Number(level.value), duck: duck.checked}; }
  function stop() {
    music.pause(); mode = ''; cancelAnimationFrame(frame);
    audition.textContent = 'Audition sound';
  }
  function update() {
    const index = track.value === 'rotate' ? (number - 1) % tracks.length : tracks.indexOf(track.value);
    const url = index < 0 ? '' : track.querySelector('option[value="'+tracks[index]+'"]').dataset.src;
    if (url !== (music.getAttribute('src') || '')) {
      stop();
      if (url) music.src = url;
      else {music.removeAttribute('src'); music.load();}
    }
    if (!Number(level.value)) stop();
    track.disabled = locked;
    level.disabled = duck.disabled = locked || !url;
    audition.disabled = !url || !Number(level.value);
    root.querySelector('[data-level-read]').textContent = level.value + '%';
    music.volume = Math.min(1, Number(level.value) / 100 * (mode === 'reel' ? 0.28 : 2));
  }
  function play(kind, time) {
    if (audition.disabled) return;
    mode = kind; update();
    music.currentTime = Math.min(119.9, Math.max(0,time));
    music.play().catch(() => {stop(); root.querySelector('[data-audio-status]').textContent = 'Sound preview unavailable.';});
  }
  function followVoice(video) {
    if (!window.AudioContext || !video) return;
    try {
      if (!context) {
        context = new AudioContext();
        const source = context.createMediaElementSource(video);
        analyser = context.createAnalyser(); analyser.fftSize = 1024;
        source.connect(analyser); analyser.connect(context.destination);
        samples = new Float32Array(analyser.fftSize);
      }
      context.resume().catch(()=>{});
      const tick = () => {
        if (mode !== 'reel') return;
        analyser.getFloatTimeDomainData(samples);
        let sum=0;
        for(const x of samples) sum += x*x;
        const rms=Math.sqrt(sum/samples.length);
        if (rms>.012) voiceLevel = .97*voiceLevel + .03*rms;
        const gain = voiceLevel * .708 * Number(level.value)/25 * (duck.checked && rms>.05 ? .72 : 1);
        music.volume = Math.min(1, Math.max(0,gain));
        frame = requestAnimationFrame(tick);
      };
      cancelAnimationFrame(frame);tick();
    } catch { /* Native video playback also works without a Web Audio analyser. */ }
  }
  audition.onclick = () => {
    if(mode==='sample') return stop();
    play('sample',4);audition.textContent='Stop audition';
  };
  music.addEventListener('timeupdate',()=>{if(mode==='sample' && music.currentTime>=16) stop();});
  music.addEventListener('ended',stop);
  for(const el of [track,level,duck]) el.addEventListener('input',()=>{update();onChange(value());});
  return {
    set(config, reelNumber=1, readOnly=false) {
      const sound=config || {track:'off',level:25,duck:true};
      number=reelNumber;locked=readOnly;
      track.value=sound.track;level.value=sound.level;duck.checked=sound.duck;
      update();
    },
    start(time, video){play('reel',time);if(mode==='reel') followVoice(video);},
    pause(){if(mode==='reel')stop();},stop
  };
};
