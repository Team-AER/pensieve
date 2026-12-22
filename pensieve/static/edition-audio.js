(() => {
  if (window.__pensieveAudio) return; // boosted pages run this file again
  window.__pensieveAudio = true;
  let active;
  const labels = {idle: 'Listen', loading: 'Listen', playing: 'Pause', paused: 'Resume'};

  function show(player, state, message = '') {
    player.state = state;
    player.button.dataset.state = state;
    player.button.title = labels[state];
    player.button.setAttribute('aria-label', labels[state]);
    const label = player.button.querySelector('[data-listen-label]');
    if (label) label.textContent = labels[state];
    player.button.disabled = state === 'loading';
    player.status.textContent = message;
  }

  function stop(player) {
    player.pending?.abort();
    player.pending = null;
    player.audio.pause();
    player.audio.removeAttribute('src');
    if (player.url) URL.revokeObjectURL(player.url);
    player.url = '';
  }

  function reset(player, message) {
    stop(player);
    player.chapter = 0;
    show(player, 'idle', message);
  }

  async function play(player) {
    const url = player.url;
    try {
      await player.audio.play();
      if (player.url === url) show(player, 'playing');
    } catch (error) {
      if (player.url !== url) return;
      if (error.name === 'NotAllowedError') show(player, 'paused');
      else reset(player, 'Audio unavailable. Try again.');
    }
  }

  async function loadChapter(player) {
    stop(player);
    const request = new AbortController();
    player.pending = request;
    show(player, 'loading');
    try {
      const {editionAudio, audioRevision, audioVoice} = player.root.dataset;
      const response = await fetch(editionAudio, {
        method: 'POST',
        signal: request.signal,
        headers: {'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]').content},
        body: new URLSearchParams({chapter: player.chapter, revision: audioRevision, voice: audioVoice}),
      });
      if (response.status === 409) {
        if (player.pending === request) reset(player, 'Reload to listen to the updated edition.');
        return;
      }
      if (!response.ok) throw new Error();
      const blob = await response.blob();
      if (player.pending !== request) return;
      player.pending = null;
      player.url = URL.createObjectURL(blob);
      player.audio.src = player.url;
      await play(player);
    } catch {
      if (player.pending === request) reset(player, 'Audio unavailable. Try again.');
    }
  }

  function initialize(root, button) {
    const player = {
      root, button, status: root.querySelector('[data-listen-status]'),
      audio: new Audio(), chapter: 0, count: Number(root.dataset.audioChapters), state: 'idle',
    };
    player.audio.addEventListener('ended', () => {
      if (++player.chapter < player.count) void loadChapter(player);
      else reset(player);
    });
    return player;
  }

  document.addEventListener('click', event => {
    const button = event.target.closest('[data-listen]');
    if (!button) return;
    const root = button.closest('[data-edition-audio]');
    if (active?.root !== root) {
      if (active) reset(active);
      active = initialize(root, button);
    }
    if (active.state === 'idle') void loadChapter(active);
    else if (active.state === 'loading') return;
    else if (active.state === 'paused') void play(active);
    else {
      active.audio.pause();
      show(active, 'paused');
    }
  });

  document.addEventListener('htmx:beforeSwap', event => {
    if (active && event.detail.target?.contains(active.root)) {
      reset(active);
      active = null;
    }
  });
  window.addEventListener('pagehide', () => { if (active) reset(active); });
})();
