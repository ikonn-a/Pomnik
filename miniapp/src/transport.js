const limit = 262144;
const backoff = [1, 2, 4, 8, 16];
const wait = (ms, signal) => new Promise((resolve, reject) => {
  if (signal.aborted) return reject(new Error('cancelled'));
  const cancel = () => {
    clearTimeout(id);
    reject(new Error('cancelled'));
  };
  const id = setTimeout(() => {
    signal.removeEventListener('abort', cancel);
    resolve();
  }, ms);
  signal.addEventListener('abort', cancel, {once: true});
});

export function session() {
  const app = window.Telegram?.WebApp;
  const launch = new URLSearchParams(location.hash.slice(1));
  const initData = app?.initData || launch.get('tgWebAppData');
  if (location.hash) history.replaceState(null, '', location.pathname);
  if (!initData) throw new Error('unauthorized');
  let user;
  try {
    user = JSON.parse(new URLSearchParams(initData).get('user'));
  } catch {
    throw new Error('unauthorized');
  }
  if (!Number.isSafeInteger(user?.id) || user.id < 1) throw new Error('unauthorized');
  // UI identity is provisional. The server verifies the signed raw string every time.
  if (app) app.ready();
  else window.TelegramWebviewProxy?.postEvent('web_app_ready', '{}');
  return {initData, user: user.id};
}

export function client(initData, signal) {
  const leases = new WeakMap();
  async function post(name, payload, deadline = Infinity) {
    const body = JSON.stringify(payload);
    if (new TextEncoder().encode(body).length > limit) throw new Error('result_too_large');
    for (let attempt = 0; ; attempt++) {
      if (Date.now() >= deadline) throw new Error('stale_attempt');
      let response, data;
      const abort = new AbortController();
      const cancel = () => abort.abort();
      if (signal.aborted) throw new Error('cancelled');
      signal.addEventListener('abort', cancel, {once: true});
      const start = Date.now();
      let timeout = setTimeout(cancel, Math.min(5000, deadline - start));
      try {
        response = await fetch('/v1/jobs/' + name, {
          method: 'POST', credentials: 'omit', cache: 'no-store', redirect: 'error',
          signal: abort.signal, body,
          headers: {'Content-Type': 'application/json', 'X-Telegram-Init-Data': initData},
        });
        clearTimeout(timeout);
        timeout = setTimeout(cancel, Math.min(10000 - (Date.now() - start), deadline - Date.now()));
        if (response.status !== 204) {
          const raw = await response.arrayBuffer();
          if (raw.byteLength > limit) throw new Error('too_large');
          data = JSON.parse(new TextDecoder('utf-8', {fatal: true}).decode(raw));
        }
      } catch (error) {
        if (signal.aborted) throw new Error('cancelled');
        if (error.message === 'too_large') throw error;
        if (response && ![429, 503].includes(response.status) && !response.ok) {
          throw new Error('invalid_payload');
        }
        response = undefined;
      } finally {
        clearTimeout(timeout);
        signal.removeEventListener('abort', cancel);
      }
      if (response?.ok) {
        if (name === 'claim' && data) leases.set(data, start + 59000);
        return data;
      }
      if (response && ![429, 503].includes(response.status)) throw new Error(data?.error || 'invalid_payload');
      if (attempt === backoff.length) throw new Error('unavailable');
      const retry = Math.max(Number(response?.headers.get('Retry-After')) || 0, backoff[attempt]);
      if (Date.now() + retry * 1000 >= deadline) throw new Error('stale_attempt');
      await wait(retry * 1000, signal);
    }
  }

  return {
    claim: db_id => post('claim', {v: 1, db_id}),
    deadline: job => leases.get(job),
    report: (db_id, result, deadline) => post('report', {v: 1, db_id, result}, deadline),
    delay: ms => wait(ms, signal),
  };
}
