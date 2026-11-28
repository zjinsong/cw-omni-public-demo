/* Fit the template's design canvas without changing slide composition. */
(() => {
  const deck = document.querySelector('.deck');
  function fit() {
    const scale = Math.min(innerWidth / 1920, innerHeight / 1080);
    deck.style.transform = `scale(${scale})`;
    deck.style.left = `${(innerWidth - 1920 * scale) / 2}px`;
    deck.style.top = `${(innerHeight - 1080 * scale) / 2}px`;
  }
  addEventListener('resize', fit);
  fit();
  document.querySelectorAll('[data-key]').forEach(button => {
    button.addEventListener('click', () => {
      document.dispatchEvent(new KeyboardEvent('keydown', { key: button.dataset.key, bubbles: true }));
    });
  });
})();
