import {client, session} from './transport.js';

const $ = id => document.getElementById(id);
const errors = {
  unauthorized: 'Откройте Помник заново кнопкой из личного чата с ботом.',
  forbidden: 'Эта база доступна только владельцу бота.',
  db_mismatch: 'Бот ждёт другую базу. Откройте Помник на прежнем устройстве. Если прервалось первое создание, отмените ожидающий импорт через /jobs и начните заново. После очистки данных сайта одной фразы недостаточно.',
  db_unavailable: 'Не удалось открыть базу. Проверьте фразу и доступ к хранилищу. Закройте другие окна Помника.',
  storage_full: 'Освободите место на устройстве и повторите попытку.',
  db_corrupt: 'Не удалось проверить целостность базы. Сохраните исходные файлы и не очищайте данные сайта.',
  source_unavailable: 'Учебная история недоступна. Попробуйте позже.',
  scope_gone: 'Диалог уже удалён.',
  import_gone: 'Загрузка больше недоступна.',
  import_incomplete: 'Для поиска завершите первую загрузку.',
  result_too_large: 'Результат не помещается. Сузьте период или область поиска.',
  cancelled: 'Подборка отменена.',
  unavailable: 'Связь прервалась. Откройте Помник снова. Завершённые загрузки не продублируются.',
};
const issue = code => errors[code] || 'Не удалось выполнить задание. Откройте Помник заново.';
function notice(text = '', warn = false) {
  $('notice').textContent = text;
  $('notice').hidden = !text;
  $('notice').classList.toggle('warn', warn);
}

function element(type, text, className = '') {
  const node = document.createElement(type);
  node.textContent = text;
  node.className = className;
  return node;
}

function randomHex(length) {
  return Array.from(crypto.getRandomValues(new Uint8Array(length)), b => b.toString(16).padStart(2, '0')).join('');
}

function databaseWorker() {
  const worker = new Worker('/src/storage.worker.js', {type: 'module'});
  const calls = new Map();
  let next = 0;
  function terminate() {
    worker.terminate();
    for (const {reject} of calls.values()) reject(new Error('db_unavailable'));
    calls.clear();
  }
  worker.onerror = event => {
    event.preventDefault();
    terminate();
  };
  worker.onmessage = ({data}) => {
    const call = calls.get(data.id);
    if (!call) return;
    calls.delete(data.id);
    if (data.error) call.reject(new Error(data.error));
    else call.resolve(data.result);
  };
  return {
    call(action, args = {}) {
      return new Promise((resolve, reject) => {
        const id = ++next;
        calls.set(id, {resolve, reject});
        const transfer = args.data?.key ? [args.data.key.buffer] : [];
        worker.postMessage({id, action, ...args}, transfer);
      });
    },
    terminate,
  };
}

let active;
let auth;
let provisional;
function clearSecrets() {
  $('key').value = '';
  $('phrase').textContent = '';
  $('phrase-box').hidden = true;
}

function clearReview() {
  $('review').hidden = true;
  $('messages').replaceChildren();
  $('review-title').textContent = '';
  $('selection').onsubmit = $('selection').onchange = $('discard').onclick = null;
}

async function lock(message = '', immediate = false) {
  const old = active;
  active = undefined;
  old?.stop.abort();
  clearSecrets();
  clearReview();
  $('dialogs').replaceChildren();
  $('database-id').textContent = '';
  $('dashboard').hidden = $('lock').hidden = $('welcome').hidden = true;
  if (message) notice(message, true);
  if (old) {
    if (!immediate) {
      await Promise.race([old.store.call('close').catch(() => {}),
        new Promise(resolve => setTimeout(resolve, 750))]);
    }
    old.store.terminate();
  }
}

async function start(feedback = '') {
  await lock();
  try {
    auth ??= session();
    const stop = new AbortController();
    const current = {stop, api: client(auth.initData, stop.signal), store: databaseWorker()};
    active = current;
    const {exists} = await current.store.call('probe');
    if (current !== active) return;
    $('welcome').hidden = false;
    $('new').hidden = exists;
    $('unlock').hidden = !exists;
    $('welcome-title').textContent = exists ? 'Откройте базу' : 'Диалоги на вашем устройстве';
    $('intro').textContent = exists ? 'Введите фразу, которую вы записали при первом сохранении.' :
      'Здесь будет храниться зашифрованная история. Если у вас уже есть база, откройте Помник на прежнем устройстве.';
    $('submit').textContent = 'Разблокировать';
    $('submit').disabled = false;
    notice(feedback, Boolean(feedback));
  } catch (error) {
    lock(issue(error.message));
  }
}

$('new').onclick = () => {
  $('phrase').textContent = 'p1-' + randomHex(32).match(/.{8}/g).join('-');
  $('phrase-box').hidden = $('unlock').hidden = false;
  $('new').hidden = true;
  $('welcome-title').textContent = 'Сохраните фразу';
  $('intro').textContent = 'Повторите её в поле ниже, чтобы подтвердить сохранение.';
  $('submit').textContent = 'Подтвердить и открыть';
  notice();
};

$('unlock').onsubmit = async event => {
  event.preventDefault();
  const current = active;
  const create = !$('phrase-box').hidden;
  if (create && $('key').value !== $('phrase').textContent) {
    notice('Фразы не совпадают. Проверьте все восемь групп символов.', true);
    return;
  }
  const key = new TextEncoder().encode($('key').value);
  $('submit').disabled = true;
  clearSecrets();
  notice('Проверяю базу и привязку…');
  try {
    const dbId = create ? (provisional ??= 'b_' + randomHex(16)) : undefined;
    let job;
    if (create) {
      // The server can reserve a new ID only for a pending explicit import.
      job = await current.api.claim(dbId);
      if (!job || !['import', 'save_forwards'].includes(job.command)) {
        await start('Сначала запустите импорт в чате с ботом. Если выдача прервалась, повторите через минуту. Новая база пока не создана.');
        return;
      }
    }
    const opened = await current.store.call('open', {data: {
      create, user: auth.user, dbId, key, deadline: job && current.api.deadline(job),
    }});
    provisional = undefined;
    current.dbId = opened.dbId;
    if (!create) job = await current.api.claim(current.dbId);
    if (current !== active) return;
    $('welcome').hidden = true;
    $('lock').hidden = false;
    $('database-id').textContent = current.dbId;
    await loop(current, job);
  } catch (error) {
    if (active !== current) return;
    if (['unauthorized', 'forbidden', 'db_mismatch', 'db_corrupt'].includes(error.message)) {
      lock(issue(error.message));
    } else await start(issue(error.message));
  } finally {
    if (key.byteLength) key.fill(0);
  }
};

async function dashboard(current) {
  let dialogs;
  try {
    ({dialogs} = await current.store.call('dialogs'));
  } catch (error) {
    if (error.message !== 'result_too_large') throw error;
    $('dashboard').hidden = false;
    $('dialogs').replaceChildren(element('p', 'Список диалогов превышает лимит. Другие задания доступны.'));
    return;
  }
  if (active !== current) return;
  const list = $('dialogs');
  list.replaceChildren();
  for (const item of dialogs) {
    const panel = element('article', '', 'paper');
    panel.append(element('h2', item.title));
    if (item.has_forwards) panel.append(element('small', 'Выборочные сообщения'));
    for (const p of item.periods) panel.append(element('p', p.date_from + ' — ' + p.date_to + ' · ' + p.time_zone));
    if (item.interrupted.length) panel.append(element('p', 'Прервано загрузок — ' + item.interrupted.length));
    const last = item.last_import_at ? new Date(item.last_import_at).toLocaleString('ru') : 'пока нет';
    panel.append(element('p', 'Последний импорт · ' + last, 'fine'));
    const control = element('details', '');
    control.append(element('summary', 'Обработка ИИ'), element('p', 'Выключена. Поиск идёт только по тексту и подтверждённым связям.'));
    const revoke = element('button', 'Отозвать согласие', 'link');
    revoke.onclick = async () => {
      try {
        await current.store.call('revoke', {data: {dialog: item.dialog}});
        revoke.textContent = 'Действующих согласий нет';
        revoke.disabled = true;
      } catch (error) {
        if (active === current) notice(issue(error.message), true);
      }
    };
    control.append(revoke);
    panel.append(control);
    list.append(panel);
  }
  if (!dialogs.length) list.append(element('p', 'Начните импорт в чате с ботом.'));
  $('dashboard').hidden = false;
}

function review(current, job, messages) {
  $('dashboard').hidden = true;
  $('review-title').textContent = job.title;
  $('review').hidden = false;
  notice();
  const rows = new Map();
  for (const [i, m] of messages.entries()) {
    const card = element('article', '', 'paper message');
    const label = element('label', '');
    const include = document.createElement('input');
    include.type = 'checkbox';
    include.checked = true;
    const author = m.origin === 'hidden_user' ? 'Скрытый автор' : m.author_id === auth.user ? 'Я' : job.title;
    label.append(include, element('strong', (i + 1) + '. ' + author));
    card.append(label, element('p', new Date(m.at).toLocaleString('ru', {timeZone: 'UTC'}) + ' UTC', 'fine'));
    if (m.duplicate) card.append(element('small', 'Возможный дубль', 'duplicate'));
    card.append(element('p', m.text, 'body'));
    const parent = document.createElement('select');
    parent.setAttribute('aria-label', 'Ответ для сообщения ' + (i + 1));
    parent.add(new Option('Без связи', ''));
    for (const [j, prev] of messages.entries()) {
      if (prev.at < m.at || (prev.at === m.at && prev.bot_message_id < m.bot_message_id)) {
        parent.add(new Option('Ответ на №' + (j + 1) + ' · ' + prev.text.slice(0, 40), String(prev.bot_message_id)));
      }
    }
    if (parent.options.length > 1) card.append(parent);
    rows.set(m.bot_message_id, {include, parent, card});
    $('messages').append(card);
  }
  function selection() {
    const selected = [], links = [];
    for (const [id, {include, parent, card}] of rows) {
      card.classList.toggle('excluded', !include.checked);
      parent.disabled = !include.checked;
      for (const option of parent.options) {
        if (!option.value) continue;
        option.disabled = !rows.get(Number(option.value)).include.checked;
        if (option.disabled && option.selected) parent.value = '';
      }
      if (!include.checked) continue;
      selected.push(id);
      if (parent.value) links.push({child: id, parent: Number(parent.value)});
    }
    $('save').disabled = !selected.length;
    $('save').textContent = 'Сохранить · ' + selected.length + ' из ' + rows.size;
    return {selected, links};
  }
  selection();
  return new Promise(resolve => {
    const cancel = () => resolve(null);
    current.stop.signal.addEventListener('abort', cancel, {once: true});
    $('selection').onchange = selection;
    $('selection').onsubmit = event => {
      event.preventDefault();
      current.stop.signal.removeEventListener('abort', cancel);
      resolve(selection());
    };
    $('discard').onclick = cancel;
  }).finally(clearReview);
}

function envelope(job, fields, status = 'ok') {
  return {v: 1, job_id: job.job_id, attempt: job.attempt, status: fields.error ? 'error' : status, ...fields};
}

async function perform(current, job) {
  const {api, dbId, store} = current;
  let deadline = api.deadline(job);
  let result;
  const report = (fields, status) => api.report(dbId, envelope(job, fields, status), deadline);
  try {
    if (job.command === 'import' || job.command === 'resume') {
      let nextProgress = 0;
      for (;;) {
        if (Date.now() >= deadline) throw new Error('stale_attempt');
        const page = await store.call('page', {job});
        const {saved, skipped} = page.result;
        const percent = page.total ? ' · ' + Math.floor(100 * (saved + skipped) / page.total) + '%' : '';
        notice((page.currentDay || 'Загрузка') + ' · текстов ' + saved + percent);
        if (page.done) {
          result = page.result;
          break;
        }
        if (Date.now() >= nextProgress) {
          const started = Date.now();
          await report(page.result, 'progress');
          deadline = started + 59000;
          nextProgress = Date.now() + 20000;
        }
      }
    } else if (job.command === 'save_forwards') {
      const preview = await store.call('preview', {job});
      if (preview.receipt) result = preview.receipt;
      else {
        const decision = await review(current, job, preview.messages);
        if (current.stop.signal.aborted) throw new Error('cancelled');
        if (Date.now() >= deadline - 3000) {
          await api.delay(Math.max(0, deadline + 1500 - Date.now()));
          const fresh = await api.claim(dbId);
          if (!fresh || fresh.job_id !== job.job_id) return {next: fresh};
          job = fresh;
          deadline = api.deadline(job);
        }
        result = decision ? await store.call('confirm', {job, decision}) : {error: 'cancelled'};
      }
    } else {
      result = await store.call(job.command, {job});
    }
  } catch (error) {
    if (!Object.hasOwn(errors, error.message) ||
        ['unavailable', 'unauthorized', 'forbidden', 'db_mismatch'].includes(error.message)) throw error;
    result = {error: error.message};
  }
  try {
    await report(result);
  } catch (error) {
    if (error.message !== 'result_too_large') throw error;
    result = {error: 'result_too_large'};
    await report(result);
  }
  return {message: result.error ? issue(result.error) : 'Готово. Результат отправлен в чат с ботом.'};
}

async function loop(current, job) {
  let message = 'База открыта. Задайте вопрос в чате с ботом.';
  let changed = true;
  while (!current.stop.signal.aborted) {
    if (job) {
      try {
        const outcome = await perform(current, job);
        message = outcome.message || 'Проверяю задания…';
        job = outcome.next;
      } catch (error) {
        if (!['stale_attempt', 'job_gone'].includes(error.message)) throw error;
        message = 'Задание изменилось. Проверяю очередь…';
        job = undefined;
      }
      changed = true;
      if (job) continue;
    }
    if (changed) {
      notice(message);
      await dashboard(current);
      changed = false;
    }
    if (document.hidden) {
      await current.api.delay(500);
      continue;
    }
    job = await current.api.claim(current.dbId);
    if (!job) await current.api.delay(2000);
  }
}

$('lock').onclick = () => start();
window.addEventListener('pagehide', () => lock('', true));
window.addEventListener('pageshow', event => { if (event.persisted) start(); });
start();
