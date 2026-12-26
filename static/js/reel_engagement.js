(() => {
  const config = document.getElementById('reel-telemetry');
  const player = document.querySelector('video');
  if (!config || !player) return;
  const csrf = config.querySelector('input').value;
  let previous = '', sentAt = 0, acknowledged = '', disabled = false;
  function send(force = false) {
    if (disabled || !player.played.length) return;
    const ranges = [];
    for (let i=0; i<player.played.length; i++)
      ranges.push([Math.round(player.played.start(i)*1000), Math.round(player.played.end(i)*1000)]);
    const payload = JSON.stringify({ticket: config.dataset.token, ranges});
    if (payload === acknowledged || (payload === previous && Date.now()-sentAt < 1200)) return;
    if (!force && Date.now()-sentAt < 5000) return;
    previous = payload;
    sentAt = Date.now();
    fetch(config.dataset.url, {method: 'POST', credentials: 'same-origin', keepalive: true,
      headers: {'Content-Type':'application/json', 'X-CSRFToken':csrf}, body: payload})
      .then(r => {if (r.ok) acknowledged = payload; else if ([403,404].includes(r.status)) disabled=true;})
      .catch(() => {});
  }
  player.addEventListener('timeupdate', () => send());
  for (const event of ['ended','pause','seeked']) player.addEventListener(event, () => send(true));
  document.addEventListener('visibilitychange', () => {if (document.hidden) send(true);});
  window.addEventListener('pagehide', () => send(true));
})();
