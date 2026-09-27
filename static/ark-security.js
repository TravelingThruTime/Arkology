/* Compatibility bridge: only non-secret profile metadata is retained in storage.
   The credential is an HttpOnly cookie; the marker never authenticates on its own. */
(() => {
  'use strict';
  const KEY = 'ark_portal_session';
  const MARKER = '__ARK_SESSION__';
  const originalFetch = window.fetch.bind(window);
  const sanitize = (raw) => {
    const x = typeof raw === 'string' ? JSON.parse(raw) : raw;
    if (!x || typeof x !== 'object') return null;
    return {resId: x.resId || x.residentId, residentId: x.residentId || x.resId,
      name: x.name || '', firstName: x.firstName || '', lastName: x.lastName || '', password: MARKER};
  };
  // Old persisted passwords are deleted, never transmitted or retained.
  for (const store of [localStorage, sessionStorage]) {
    try {
      const old = store.getItem(KEY);
      if (old) {
        const value = JSON.parse(old);
        if (value.password !== MARKER) store.removeItem(KEY);
      }
    } catch (_) { store.removeItem(KEY); }
  }
  window.ArkSession = {
    getItem(key) { return key === KEY ? localStorage.getItem(KEY) : null; },
    setItem(key, raw) {
      if (key !== KEY) return;
      try { localStorage.setItem(KEY, JSON.stringify(sanitize(raw))); } catch (_) { localStorage.removeItem(KEY); }
      // Existing pages hold their current login in a shared lexical SESSION object.
      // Replace its password as soon as the successful login is saved, too.
      try { if (typeof SESSION !== 'undefined' && SESSION) SESSION.password = MARKER; } catch (_) {}
    },
    removeItem(key) {
      if (key !== KEY) return;
      localStorage.removeItem(KEY); sessionStorage.removeItem(KEY);
      return originalFetch('/api/security/logout', {method:'POST', headers:{'X-Ark-Request':'1'}, credentials:'same-origin', keepalive:true});
    }
  };
  window.fetch = (input, init = {}) => {
    const url = new URL(typeof input === 'string' || input instanceof URL ? input : input.url, location.href);
    if (url.origin !== location.origin) return originalFetch(input, init);
    const headers = new Headers(init.headers || (input instanceof Request ? input.headers : undefined));
    headers.set('X-Ark-Request', '1');
    return originalFetch(input, {...init, headers, credentials:'same-origin'});
  };
  window.arkSafeWebUrl = (value) => {
    try {
      const url = new URL(String(value));
      return ['https:', 'http:'].includes(url.protocol) && !url.username && !url.password ? url.href : '#';
    } catch (_) { return '#'; }
  };
  window.arkEscapeHtml = (value) => String(value == null ? '' : value)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  document.addEventListener('DOMContentLoaded', () => {
    const notice = document.createElement('div');
    notice.setAttribute('role', 'status');
    notice.style.cssText = 'padding:10px;text-align:center;background:#231f12;color:#f7e4b2;font:14px sans-serif';
    notice.textContent = location.pathname === '/taxes' || location.pathname.startsWith('/payment_history/') ? 'Community tax payments use exact BCH amounts and are recorded after blockchain confirmation.' : /^\/syndication\/\d+\/?$/.test(location.pathname) ? 'Coin Aurum quarterly BCH payouts are available through Investors List and Dues. Other paused payment features remain paused.' : location.pathname.startsWith('/tribes') ? 'Tribal Treaty · Monthly salaries are records only. Online payments remain paused.' : 'Community tax payments are available at /taxes. Other paused payment features remain paused. City-wide voting is a recorded poll until its governing procedure is approved.';
    document.body.prepend(notice);
  });
})();
