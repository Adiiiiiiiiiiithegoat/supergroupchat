// ponytail: shared light/dark toggle for every mockup. Each page sets --native on :root and
// defines the other mode under :root[data-theme=...]. Choice is kept per browser; ?theme= wins (used for screenshots).
(() => {
  const KEY = 'sgc-mock-theme', root = document.documentElement;
  let saved = null; try { saved = localStorage.getItem(KEY); } catch {}
  const forced = new URLSearchParams(location.search).get('theme');
  if (forced || saved) root.dataset.theme = forced || saved;
  const cur = () => root.dataset.theme || getComputedStyle(root).getPropertyValue('--native').trim() || 'light';
  const css = document.createElement('style');
  css.textContent = `#mockDock{position:fixed;left:10px;bottom:90px;z-index:50;display:flex;flex-direction:column;gap:6px;align-items:flex-start;font:12px/1.4 system-ui,"Segoe UI",sans-serif}
#mockDock button,#mockDock summary{font:600 12px system-ui,"Segoe UI",sans-serif;padding:5px 11px;border-radius:99px;border:1px solid rgb(128 128 128/.45);background:rgb(24 24 27/.88);color:#fff;cursor:pointer;backdrop-filter:blur(6px)}`;
  document.head.append(css);
  addEventListener('DOMContentLoaded', () => {
    const dock = document.createElement('div'); dock.id = 'mockDock';
    const btn = document.createElement('button');
    const paint = () => { btn.textContent = cur() === 'dark' ? '☀ Light' : '☾ Dark'; };
    btn.onclick = () => {
      root.dataset.theme = cur() === 'dark' ? 'light' : 'dark';
      try { localStorage.setItem(KEY, root.dataset.theme); } catch {}
      paint();
    };
    paint(); dock.append(btn); document.body.append(dock);
  });
})();
