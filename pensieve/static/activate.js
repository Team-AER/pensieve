(() => {
  const form = document.querySelector('[data-activation-form]');
  if (!form) return;
  const token = form.elements.namedItem('token');
  const fromLink = window.location.hash.slice(1);
  if (/^[A-Za-z0-9_-]{43}$/.test(fromLink)) {
    token.value = fromLink;
    history.replaceState(null, '', window.location.pathname);
  }
  form.hidden = !token.value;
  document.querySelector('[data-activation-missing]').hidden = Boolean(token.value);
})();
