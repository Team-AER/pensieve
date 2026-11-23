(() => {
  const player = document.querySelector('[data-brief-player]');
  if (!player || player.dataset.ready) return;
  player.dataset.ready = 'true';

  const status = document.querySelector('[data-brief-status]');
  const chapters = [...document.querySelectorAll('[data-brief-chapter]')].map((story) => ({
    title: story.querySelector('h3').textContent.trim(),
    text: [...story.querySelectorAll('h3, .wb-summary, .wb-why')].map(node => node.textContent.trim()).join('. '),
  }));
  const play = player.querySelector('[data-brief-play]');
  const previous = player.querySelector('[data-brief-prev]');
  const next = player.querySelector('[data-brief-next]');
  const rate = player.querySelector('[data-brief-speed]');
  const voice = player.querySelector('[data-brief-voice]');
  const speechURL = player.dataset.speechUrl;
  const synth = window.speechSynthesis;
  const audio = speechURL ? new Audio() : null;
  let index = 0;
  let voices = [];
  let utterance = null;
  let pending = null;
  let audioURL = '';
  let state = 'idle';

  function render(message) {
    status.textContent = message || `Chapter ${index + 1} of ${chapters.length} · ${chapters[index].title}`;
    previous.disabled = index === 0;
    next.disabled = index === chapters.length - 1;
    play.textContent = {idle: 'Play', loading: 'Cancel', playing: 'Pause', paused: 'Resume'}[state];
  }

  function refreshVoices() {
    const selected = voice.value;
    voices = synth.getVoices().filter(entry => entry.localService && /^en\b/i.test(entry.lang));
    voice.replaceChildren(...voices.map(entry => new Option(entry.name, entry.voiceURI)));
    if (voices.some(entry => entry.voiceURI === selected)) voice.value = selected;
    player.hidden = !voices.length;
    render(voices.length ? '' : 'No local English voice is available. The transcript is below.');
  }

  function cancel() {
    state = 'idle';
    if (pending) pending.abort();
    pending = null;
    if (audio) {
      audio.pause();
      audio.removeAttribute('src');
      if (audioURL) URL.revokeObjectURL(audioURL);
      audioURL = '';
    } else if (utterance) {
      utterance = null;
      synth.cancel();
    }
  }

  function ended() {
    cancel();
    if (index < chapters.length - 1) {
      index += 1;
      void start();
    } else render();
  }

  function fail(message) {
    cancel();
    render(message || 'Playback stopped. The transcript is below.');
  }

  async function startServer() {
    const request = new AbortController();
    let requestURL = '';
    pending = request;
    state = 'loading';
    render('Preparing this chapter with the self-hosted voice.');
    try {
      const response = await fetch(speechURL, {
        method: 'POST',
        signal: request.signal,
        headers: {'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]').content},
        body: new URLSearchParams({chapter: index, voice: voice.value, revision: player.dataset.speechRevision}),
      });
      if (response.status === 409) {
        if (pending === request) fail('This edition changed. Reload it to hear the updated audio.');
        return;
      }
      if (!response.ok) throw new Error();
      const blob = await response.blob();
      if (pending !== request) return;
      pending = null;
      requestURL = URL.createObjectURL(blob);
      audioURL = requestURL;
      audio.src = requestURL;
      audio.playbackRate = Number(rate.value);
      try {
        await audio.play();
        if (audioURL !== requestURL) return;
        state = 'playing';
        render();
      } catch (error) {
        if (error.name !== 'NotAllowedError') throw error;
        if (audioURL !== requestURL) return;
        state = 'paused';
        render('Audio is ready. Tap Resume to play.');
      }
    } catch (error) {
      if (error.name !== 'AbortError' && (pending === request || (requestURL && audioURL === requestURL))) {
        fail('The self-hosted voice is unavailable. Try again or read the transcript.');
      }
    }
  }

  function startLocal() {
    const entry = voices.find(voiceOption => voiceOption.voiceURI === voice.value);
    if (!entry) return;
    const chapter = new SpeechSynthesisUtterance(chapters[index].text);
    utterance = chapter;
    chapter.voice = entry;
    chapter.rate = Number(rate.value);
    chapter.onend = () => { if (utterance === chapter) ended(); };
    chapter.onerror = () => { if (utterance === chapter) fail(); };
    synth.speak(chapter);
    state = 'playing';
    render();
  }

  function start() {
    cancel();
    return audio ? startServer() : startLocal();
  }

  function move(offset) {
    const shouldPlay = state === 'playing' || state === 'loading';
    cancel();
    index += offset;
    if (shouldPlay) void start();
    else render();
  }

  play.addEventListener('click', async () => {
    if (state === 'idle') await start();
    else if (state === 'loading') { cancel(); render(); }
    else if (state === 'playing') {
      if (audio) audio.pause();
      else synth.pause();
      state = 'paused';
      render();
    } else {
      try {
        if (audio) await audio.play();
        else synth.resume();
        state = 'playing';
        render();
      } catch { fail(); }
    }
  });
  previous.addEventListener('click', () => move(-1));
  next.addEventListener('click', () => move(1));
  rate.addEventListener('change', () => {
    if (audio) audio.playbackRate = Number(rate.value);
    else if (state === 'playing') void start();
    else if (state === 'paused') { cancel(); render(); }
  });
  voice.addEventListener('change', () => {
    if (state === 'playing' || state === 'loading') void start();
    else if (state === 'paused') { cancel(); render(); }
  });
  if (audio) {
    player.hidden = false;
    audio.addEventListener('ended', ended);
    render();
  } else if (synth) {
    synth.addEventListener('voiceschanged', refreshVoices);
    refreshVoices();
  } else {
    render('Audio is unavailable in this browser. The transcript is below.');
  }

  function cleanup() {
    cancel();
    synth?.removeEventListener('voiceschanged', refreshVoices);
    document.body.removeEventListener('htmx:beforeSwap', beforeSwap);
  }
  function beforeSwap(event) {
    if (event.detail.target?.contains(player)) cleanup();
  }
  window.addEventListener('pagehide', cleanup, {once: true});
  document.body.addEventListener('htmx:beforeSwap', beforeSwap);
})();
