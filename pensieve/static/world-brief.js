(() => {
  const player = document.querySelector('[data-brief-player]');
  if (!player || player.dataset.ready) return;
  player.dataset.ready = 'true';
  const status = document.querySelector('[data-brief-status]');
  const chapters = Array.from(document.querySelectorAll('[data-brief-chapter]'), (story) => ({
    title: story.querySelector('h3').textContent.trim(),
    text: Array.from(story.querySelectorAll('h3, .wb-summary, .wb-why'), (node) => node.textContent.trim()).join('. '),
  }));
  const synth = window.speechSynthesis;
  if (!synth || !chapters.length) {
    status.textContent = 'Audio is unavailable in this browser. The transcript is below.';
    return;
  }

  const play = player.querySelector('[data-brief-play]');
  const previous = player.querySelector('[data-brief-prev]');
  const next = player.querySelector('[data-brief-next]');
  const rate = player.querySelector('[data-brief-speed]');
  const voice = player.querySelector('[data-brief-voice]');
  let index = 0;
  let voices = [];
  let active = null;
  let paused = false;

  function refreshControls() {
    status.textContent = `Chapter ${index + 1} of ${chapters.length} · ${chapters[index].title}`;
    previous.disabled = index === 0;
    next.disabled = index === chapters.length - 1;
    play.textContent = active && !paused ? 'Pause' : active ? 'Resume' : 'Play';
  }

  function refreshVoices() {
    const selected = voice.value;
    voices = synth.getVoices().filter((entry) => entry.localService && /^en\b/i.test(entry.lang));
    voice.replaceChildren(...voices.map((entry) => new Option(entry.name, entry.voiceURI)));
    if (voices.some((entry) => entry.voiceURI === selected)) voice.value = selected;
    player.hidden = voices.length === 0;
    if (voices.length) refreshControls();
    else status.textContent = 'No local English voice is available. The transcript is below.';
  }

  function cancel() {
    active = null;
    paused = false;
    synth.cancel();
  }

  function start() {
    cancel();
    const selected = voices.find((entry) => entry.voiceURI === voice.value);
    if (!selected) return;
    const utterance = new SpeechSynthesisUtterance(chapters[index].text);
    active = utterance;
    utterance.voice = selected;
    utterance.rate = Number(rate.value);
    utterance.onend = () => {
      if (active !== utterance) return;
      active = null;
      if (index < chapters.length - 1) {
        index += 1;
        start();
      } else refreshControls();
    };
    utterance.onerror = () => {
      if (active !== utterance) return;
      cancel();
      refreshControls();
      status.textContent = 'Playback stopped. The transcript is below.';
    };
    synth.speak(utterance);
    refreshControls();
  }

  function move(offset) {
    const wasPlaying = active && !paused;
    cancel();
    index += offset;
    if (wasPlaying) start();
    else refreshControls();
  }

  play.addEventListener('click', () => {
    if (!active) start();
    else {
      if (paused) synth.resume();
      else synth.pause();
      paused = !paused;
      refreshControls();
    }
  });
  previous.addEventListener('click', () => move(-1));
  next.addEventListener('click', () => move(1));
  for (const setting of [voice, rate]) {
    setting.addEventListener('change', () => {
      if (active && !paused) start();
      else if (active) { cancel(); refreshControls(); }
    });
  }
  synth.addEventListener('voiceschanged', refreshVoices);
  window.addEventListener('pagehide', cancel, { once: true });
  document.body.addEventListener('htmx:beforeSwap', (event) => {
    if (!event.detail.target.contains(player)) return;
    cancel();
    synth.removeEventListener('voiceschanged', refreshVoices);
  });
  refreshVoices();
})();
