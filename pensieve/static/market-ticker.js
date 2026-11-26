(() => {
  if (customElements.get('market-ticker')) return;

  customElements.define('market-ticker', class extends HTMLElement {
    connectedCallback() {
      const rail = this.querySelector('.wb-quote-strip');
      const controls = this.querySelector('[data-ticker-controls]');
      if (!rail || !controls) return;

      const motion = matchMedia('(prefers-reduced-motion: reduce)');
      const toggle = controls.querySelector('[data-ticker-toggle]');
      let playing = true;

      function updateControls() {
        controls.hidden = rail.scrollWidth <= rail.clientWidth;
        toggle.hidden = motion.matches;
        toggle.toggleAttribute('data-playing', playing);
        toggle.setAttribute('aria-label', playing ? 'Pause ticker' : 'Play ticker');
      }

      function scrollQuote(direction) {
        const end = rail.scrollWidth - rail.clientWidth;
        const start = rail.scrollLeft < 1;
        const atEnd = rail.scrollLeft >= end - 1;
        const step = rail.firstElementChild.getBoundingClientRect().width;
        const left = direction > 0 && atEnd ? 0
          : direction < 0 && start ? end
          : rail.scrollLeft + direction * step;
        rail.scrollTo({left, behavior: motion.matches ? 'instant' : 'smooth'});
      }

      toggle.onclick = () => {
        playing = !playing;
        updateControls();
      };
      controls.querySelector('[data-ticker-back]').onclick = () => {
        playing = false;
        updateControls();
        scrollQuote(-1);
      };
      controls.querySelector('[data-ticker-next]').onclick = () => {
        playing = false;
        updateControls();
        scrollQuote(1);
      };

      this.resize = new ResizeObserver(updateControls);
      this.resize.observe(rail);
      this.motion = motion;
      this.updateControls = updateControls;
      motion.addEventListener('change', updateControls);
      updateControls();
      this.timer = setInterval(() => {
        if (!playing || motion.matches || controls.hidden || document.hidden || rail.matches(':hover, :focus-within')) return;
        const {top, bottom} = rail.getBoundingClientRect();
        if (bottom > 0 && top < innerHeight) scrollQuote(1);
      }, 4500);
    }

    disconnectedCallback() {
      clearInterval(this.timer);
      this.resize?.disconnect();
      this.motion?.removeEventListener('change', this.updateControls);
    }
  });
})();
