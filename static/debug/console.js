/* BGTime support console.
   Left: real conversations from GET /debug/conversations. Centre: the chat, through POST /v1/chat exactly
   as the platform calls it. Right: the customer the bot talks to (generated test customers from
   GET /debug/customers) and what the bot sees of the account. The server is stateless: the whole
   conversation lives in `state.messages` and is sent with every request. */
(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
  const icon = (name, cls = '') => { const s = document.createElementNS('http://www.w3.org/2000/svg', 'svg'); if (cls) s.setAttribute('class', cls); s.innerHTML = `<use href="#${name}"/>`; return s; };

  const state = {
    config: null,            // GET /debug/config
    customers: [],           // generated test customers (mock mode)
    current: null,           // the customer we talk as: a full record, or {customer_id, name}
    conversationId: null,
    messages: [],            // the conversation as sent to the API (images keep only findings after a reply)
    pending: [],             // screenshots waiting in the composer: {name, media_type, data, url}
    editedAccount: null,     // the JSON editor's text when it differs from the record; sent as `customer` instead
    busy: false,
    escalated: false,
    conversations: [],
    convFilter: '',
    turn: 0,                 // bumped on every new/opened conversation so a late reply is dropped
  };

  const store = {
    get(k) { try { return localStorage.getItem(k) || ''; } catch { return ''; } },
    set(k, v) { try { v ? localStorage.setItem(k, v) : localStorage.removeItem(k); } catch {} },
  };

  // The platform's four statuses; an account without one belongs to a customer who never subscribed.
  const STATUS_LABEL = { active: 'активен', canceled: 'отказан', suspended: 'спрян', ended: 'приключил' };
  const PERIOD_LABEL = { monthly: 'месечен', '6-months': '6 месеца' };
  const VIA_LABEL = { web: 'сайта', apple: 'Apple', google: 'Google' };
  const METHOD_LABEL = { visa: 'Visa', mastercard: 'Mastercard', paypal: 'PayPal', revolut_pay: 'Revolut Pay', google_pay: 'Google Pay', apple_pay: 'Apple Pay', app_store: 'App Store', google_play: 'Google Play' };
  const SOURCE_LABEL = { 'mock customers': 'генерирани тестови клиенти', 'request only': 'акаунтът идва със заявката' };
  // One starter per thing the bot does: the account, a policy, a technical problem, a show search (the last
  // two written in Latin letters, as many customers do).
  const SUGGESTIONS = [
    'Кога се подновява абонаментът ми?',
    'Как да спра абонамента си?',
    'Nova Sport mi se vyrti i spira',
    'ima li go Zlatnoto momche?',
  ];

  const statusLabel = (s) => STATUS_LABEL[s] || (s || '').replace(/_/g, ' ') || 'без абонамент';
  const initials = (name) => (name || '?').trim().split(/\s+/).slice(0, 2).map(w => w[0]).join('').toUpperCase();
  const hue = (id) => ([...String(id || 'x')].reduce((h, ch) => (h * 31 + ch.charCodeAt(0)) >>> 0, 7) * 47) % 360;
  const newId = () => 'conv_' + Date.now().toString(36) + Math.random().toString(36).slice(2, 6);
  const fmtDate = (iso) => { if (!iso) return '—'; const d = new Date(iso); return isNaN(d) ? iso : d.toLocaleDateString('bg-BG', { day: 'numeric', month: 'short', year: 'numeric' }); };
  const fmtTime = (d) => d.toLocaleTimeString('bg-BG', { hour: '2-digit', minute: '2-digit' });
  function relTime(iso) {
    const d = new Date(iso), s = (Date.now() - d) / 1000;
    if (s < 60) return 'сега';
    if (s < 3600) return `${Math.floor(s / 60)} мин`;
    if (s < 86400 && d.getDate() === new Date().getDate()) return fmtTime(d);
    if (s < 172800) return 'вчера';
    return d.toLocaleDateString('bg-BG', { day: 'numeric', month: 'short' });
  }

  function avatarFor(c, extra = '') {
    const a = el('div', 'avatar ' + extra);
    if (c && c.bot) { a.classList.add('bot'); a.textContent = 'BG'; return a; }
    a.style.setProperty('--h', hue(c && c.customer_id));
    a.textContent = c ? initials(c.name || c.customer_id) : '·';
    return a;
  }

  // ---------------------------------------------------------------- theme and panels
  $('themeToggle').addEventListener('click', () => {
    // Dusk (dark) is the default; the stored choice overrides it.
    const now = document.documentElement.dataset.theme || 'dark';
    const next = now === 'dark' ? 'light' : 'dark';
    document.documentElement.dataset.theme = next;
    store.set('bgtime.theme', next);
  });
  // The account card is hidden until asked for; the choice is remembered.
  const setAccountShown = (show) => {
    $('account').hidden = !show;
    $('toggleAccount').setAttribute('aria-expanded', String(show));
    $('toggleAccountLabel').textContent = show ? 'Скрий акаунта' : 'Покажи акаунта';
    store.set('bgtime.show-account', show ? '1' : '');
  };
  $('toggleAccount').addEventListener('click', () => setAccountShown($('account').hidden));
  setAccountShown(store.get('bgtime.show-account') === '1');

  // Each side panel is a column on a wide screen and a drawer on a narrow one. Hiding a column is remembered
  // (html.hide-<side>, applied before first paint); a drawer just opens and closes.
  const drawer = { left: matchMedia('(max-width: 800px)'), right: matchMedia('(max-width: 1180px)') };
  const hidden = (side) => document.documentElement.classList.contains('hide-' + side);
  const setHidden = (side, hide) => {
    document.documentElement.classList.toggle('hide-' + side, hide);
    store.set('bgtime.hide-' + side, hide ? '1' : '');
    syncToggles();
  };
  const syncToggles = () => {
    for (const side of ['left', 'right']) {
      const btn = $(side === 'left' ? 'toggleLeft' : 'toggleRight');
      const shown = drawer[side].matches ? document.body.classList.contains('open-' + side) : !hidden(side);
      btn.setAttribute('aria-pressed', String(shown));
      btn.title = (shown ? 'Скрий ' : 'Покажи ') + (side === 'left' ? 'разговорите' : 'клиента');
    }
  };
  const openPanel = (side) => {
    if (drawer[side].matches) document.body.classList.add('open-' + side); else if (hidden(side)) setHidden(side, false);
    syncToggles();
  };
  const closePanels = () => { document.body.classList.remove('open-left', 'open-right'); syncToggles(); };
  const togglePanel = (side) => {
    if (drawer[side].matches) {
      const open = document.body.classList.contains('open-' + side);
      closePanels();
      if (!open) openPanel(side);
    } else setHidden(side, !hidden(side));
  };
  document.querySelectorAll('[data-toggle]').forEach(b => b.addEventListener('click', () => togglePanel(b.dataset.toggle)));
  $('scrim').addEventListener('click', closePanels);
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !document.querySelector('.lightbox')) closePanels(); });
  for (const mq of Object.values(drawer)) mq.addEventListener('change', () => { closePanels(); });
  syncToggles();

  // Dragging a panel's inner edge sets its width (remembered); double-click, or Home on the keyboard, restores
  // the fluid default. Arrow keys move it in steps.
  const WIDTH = { left: [200, 520], right: [260, 600] };
  const root = document.documentElement;
  const panelWidth = (side) => $(side === 'left' ? 'panelLeft' : 'panelRight').getBoundingClientRect().width;
  const setWidth = (side, px) => {
    const [min, max] = WIDTH[side];
    const w = Math.round(Math.min(max, Math.max(min, px), window.innerWidth * 0.45));
    root.style.setProperty('--' + side + '-user', w + 'px');
    store.set('bgtime.width-' + side, String(w));
  };
  const resetWidth = (side) => { root.style.removeProperty('--' + side + '-user'); store.set('bgtime.width-' + side, ''); };
  for (const h of document.querySelectorAll('.resizer')) {
    const side = h.dataset.resize;
    h.addEventListener('pointerdown', (e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      h.setPointerCapture(e.pointerId);
      h.classList.add('active'); root.classList.add('resizing');
      const move = (ev) => setWidth(side, side === 'left' ? ev.clientX : window.innerWidth - ev.clientX);
      const up = () => {
        h.removeEventListener('pointermove', move);
        h.classList.remove('active'); root.classList.remove('resizing');
      };
      h.addEventListener('pointermove', move);
      h.addEventListener('pointerup', up, { once: true });
      h.addEventListener('pointercancel', up, { once: true });
    });
    h.addEventListener('dblclick', () => resetWidth(side));
    h.addEventListener('keydown', (e) => {
      const step = e.shiftKey ? 48 : 16;
      const grow = side === 'left' ? 'ArrowRight' : 'ArrowLeft', shrink = side === 'left' ? 'ArrowLeft' : 'ArrowRight';
      if (e.key === grow) setWidth(side, panelWidth(side) + step);
      else if (e.key === shrink) setWidth(side, panelWidth(side) - step);
      else if (e.key === 'Home') resetWidth(side);
      else return;
      e.preventDefault();
    });
  }

  // ---------------------------------------------------------------- server
  async function api(path, options = {}) {
    const res = await fetch(path, options);
    if (res.status === 204) return null;
    const data = await res.json().catch(() => ({}));
    if (!res.ok) { const e = new Error(typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail || res.statusText)); e.status = res.status; e.data = data; throw e; }
    return data;
  }

  async function init() {
    try {
      state.config = await api('/debug/config');
    } catch {
      $('account').innerHTML = '<p class="empty">Сървърът не отговаря. Пусни го и презареди страницата.</p>';
      return;
    }
    const c = state.config;
    $('apiKeyField').hidden = !c.auth_required;
    $('apiKey').value = store.get('bgtime.apiKey');
    $('apiKey').addEventListener('change', () => store.set('bgtime.apiKey', $('apiKey').value.trim()));

    if (c.mock_customers) {
      try { state.customers = await api('/debug/customers'); } catch { state.customers = []; }
    }
    if (state.customers.length) {
      renderCustomerList();
      selectCustomer(state.customers[0], { silent: true });
    } else {
      idMode();
    }
    // A link to a conversation (/debug/#conv_...) opens it, so a colleague can be sent straight to one.
    const linked = decodeURIComponent(location.hash.slice(1));
    newConversation();
    await loadConversations();
    if (linked && state.conversations.some(c => c.conversation_id === linked)) await openConversation(linked);
    window.addEventListener('hashchange', () => {
      const id = decodeURIComponent(location.hash.slice(1));
      if (id && id !== state.conversationId) openConversation(id);
    });
    setInterval(() => { if (document.visibilityState === 'visible' && !state.busy) loadConversations(); }, 20000);
  }
  function setHash(id) { history.replaceState(null, '', id ? '#' + encodeURIComponent(id) : location.pathname); }

  // ---------------------------------------------------------------- right panel: customers
  function renderCustomerList() {
    const ul = $('custList');
    ul.innerHTML = '';
    $('custCount').textContent = `${state.customers.length} тестови`;
    for (const c of state.customers) {
      const li = el('li');
      li.dataset.search = `${c.name} ${c.customer_id} ${c.country || ''} ${c.plan || ''} ${c.status || ''} ${statusLabel(c.status)} ${c.billed_via || ''}`.toLowerCase();
      const b = el('button'); b.type = 'button'; b.dataset.id = c.customer_id;
      b.append(avatarFor(c, 'sm'), el('span', 'name', c.name),
        el('span', 'sub', `${c.customer_id} · ${c.plan || 'без план'}${c.country ? ' · ' + c.country : ''}`));
      const dot = el('span', 'dot ' + (c.status || '')); dot.title = statusLabel(c.status);  // no status: the plain grey dot
      b.appendChild(dot);
      b.addEventListener('click', () => { selectCustomer(c); closePanels(); });
      li.appendChild(b);
      ul.appendChild(li);
    }
    applyCustomerFilter();
  }
  function applyCustomerFilter() {
    const q = $('custFilter').value.trim().toLowerCase();
    for (const li of $('custList').children) li.hidden = !!q && !li.dataset.search.includes(q);
  }
  $('custFilter').addEventListener('input', applyCustomerFilter);

  // No list to pick from: a customer ID is typed and the bot answers without account data.
  function idMode() {
    $('picker').hidden = true;
    $('idMode').hidden = false;
    $('custCount').textContent = 'без акаунти';
    $('idModeHint').textContent = 'Сървърът няма тестови клиенти (MOCK_CUSTOMERS е изключено) и конзолата не изпраща акаунт: ботът отговаря без данни за абонамента.';
    const input = $('customerId');
    input.value = store.get('bgtime.customerId') || 'test-1';
    const apply = () => {
      const id = input.value.trim();
      store.set('bgtime.customerId', id);
      selectCustomer(id ? { customer_id: id, name: '' } : null, { silent: true });
    };
    input.addEventListener('change', () => { apply(); newConversation(); });
    apply();
  }

  // Switching customer starts a new conversation (the old one is already in the history).
  function selectCustomer(c, { silent = false } = {}) {
    const changed = !state.current || !c || c.customer_id !== state.current.customer_id;
    state.current = c;
    state.editedAccount = null;
    for (const b of document.querySelectorAll('#custList button')) b.setAttribute('aria-pressed', String(!!c && b.dataset.id === c.customer_id));
    renderWho();
    renderAccount();
    if (changed && !silent) newConversation();
  }

  function renderWho() {
    const c = state.current;
    const av = $('whoAvatar');
    av.replaceWith(Object.assign(avatarFor(c), { id: 'whoAvatar' }));
    $('whoName').textContent = c ? (c.name || c.customer_id) : 'Нов разговор';
    $('whoSub').textContent = c ? [c.customer_id, c.plan ? `${c.plan}${c.billing_period ? ', ' + (PERIOD_LABEL[c.billing_period] || c.billing_period) : ''}` : null, c.status ? statusLabel(c.status) : null].filter(Boolean).join(' · ') : '';
  }

  // The account as the server sees it, drawn as a subscriber card. The server looks the account up by ID
  // (the production path) and uses its last_ip for the geo rules; edit the JSON to send a changed account instead.
  function renderAccount() {
    const box = $('account');
    box.innerHTML = '';
    const c = state.current;
    if (!c || !('status' in c)) {
      const src = state.config && state.config.account_source;
      box.appendChild(el('p', 'empty', c ? `Акаунтът на ${c.customer_id} се чете от сървъра (${SOURCE_LABEL[src] || src}). Тук няма какво да се покаже.` : 'Въведи ID на клиента по-горе.'));
      return;
    }
    const a = accountOf(c);
    const card = el('div', 'card');

    const head = el('div', 'card-head');
    const lines = el('div', 'lines');
    lines.append(el('b', null, a.name || c.customer_id), el('span', null, [c.customer_id, a.email].filter(Boolean).join(' · ')));
    const stateTag = el('span', 'state ' + (a.status || ''), statusLabel(a.status));
    head.append(avatarFor(c), lines, stateTag);
    card.appendChild(head);

    const pm = a.payment_method || {};
    const method = pm.type ? (METHOD_LABEL[pm.type] || pm.type.replace(/_/g, ' ')) + (pm.last4 ? ' ···' + pm.last4 : '') : null;
    const lp = a.last_payment;
    const rows = [
      periodRow(a),
      ['План', a.plan ? `${a.plan}, ${PERIOD_LABEL[a.billing_period] || a.billing_period || ''}`.replace(/, $/, '') : 'няма'],
      ['Плаща през', a.billed_via ? (VIA_LABEL[a.billed_via] || a.billed_via) + (method ? ', ' + method : '') : (method || '—')],
      ['Последно', lp ? `${lp.amount_eur} € · ${lp.result === 'success' ? 'успешно' : lp.result === 'declined' ? 'отказано' : lp.result}${lp.reason ? ' (' + lp.reason.replace(/_/g, ' ') + ')' : ''} · ${fmtDate(lp.date)}` : '—'],
      ['Подновяване', a.auto_renew == null ? '—' : a.auto_renew ? 'автоматично' : 'изключено'],
      ['Устройства', a.active_devices && a.active_devices.length ? a.active_devices.join(', ') : 'няма'],
      ['Гледа от', a.country ? `${a.country}${a.last_ip ? ' · ' + a.last_ip : ''}` : 'неизвестно'],
      ['Регистрация', fmtDate(a.registered_at)],
    ];
    const dl = el('dl', 'rows');
    for (const [k, v] of rows) {
      const row = el('div');
      const dd = el('dd', v === '—' || v === 'няма' ? 'off' : '', v);
      row.append(el('dt', null, k), dd);
      dl.appendChild(row);
    }
    card.appendChild(dl);
    box.appendChild(card);

    const hints = [];
    if (a.billed_via === 'apple') hints.push(['Платено през Apple', 'Отказ и възстановяване стават там, не през бота.']);
    if (a.billed_via === 'google') hints.push(['Платено през Google', 'Отказът става в Google Play; възстановяване на сума прави екипът, ботът предава.']);
    if (a.status === 'suspended') hints.push(['Спрян абонамент', 'Най-често заради отказано плащане. Ботът обяснява и предава на екипа; не може да повтори плащането.']);
    if (a.status === 'canceled') hints.push(['Отказан абонамент', a.access_until ? `Достъпът е до ${fmtDate(a.access_until)}; нов план се избира на сайта.` : 'Достъпът е до края на платения период; нов план се избира на сайта.']);
    if (a.status === 'ended') hints.push(['Приключил абонамент', 'Гледа само след нов план от сайта.']);
    if (!a.status) hints.push(['Регистриран, без абонамент', 'Гледа само след избор на план.']);
    if (a.country === 'BG') hints.push(['Гледа от България', 'Сайтът скрива bTV каналите, Eurosport, Ring.bg и Diema Sport за този клиент; търсенето го отчита.']);
    if (a.country === 'US') hints.push(['Гледа от САЩ', 'Eurosport, National Geographic, Discovery, TLC, Star, AXN, Disney, Cartoon Network и още няколко канала не работят там; търсенето на сайта все пак ги показва.']);
    for (const [title, text] of hints) {
      const h = el('p', 'hint-box');
      h.append(el('b', null, title + '. '), document.createTextNode(text));
      box.appendChild(h);
    }

    const d = el('details', 'json');
    d.appendChild(el('summary', null, 'JSON на акаунта (редактируем)'));
    const ta = el('textarea'); ta.id = 'accountJson'; ta.spellcheck = false;
    const original = JSON.stringify(a, null, 2);
    ta.value = state.editedAccount || original;
    const bad = el('div', 'bad'), edited = el('div', 'edited');
    d.append(ta, bad, edited);
    const check = () => {
      try { JSON.parse(ta.value); bad.textContent = ''; } catch (e) { bad.textContent = 'Невалиден JSON: ' + e.message; }
      const changed = ta.value !== original;
      state.editedAccount = changed ? ta.value : null;
      edited.textContent = changed ? 'Редактиран: ще бъде изпратен със заявката вместо записа на сървъра.' : '';
    };
    ta.addEventListener('input', check);
    if (state.editedAccount) { d.open = true; check(); }
    box.appendChild(d);
  }

  // The current paid period as one row: what happens next, when, and how far away that is.
  function periodRow(a) {
    const today = new Date(); today.setHours(0, 0, 0, 0);
    const days = (iso) => Math.round((new Date(iso) - today) / 86400000);
    const paid = a.last_payment ? a.last_payment.amount_eur + ' €' : '';
    switch (a.status) {
      case 'active': return ['Подновява се', a.renews_at ? [fmtDate(a.renews_at), `след ${days(a.renews_at)} дни`, paid].filter(Boolean).join(', ') : '—'];
      case 'suspended': return ['Спрян', a.renews_at ? `плащането от ${fmtDate(a.renews_at)} (преди ${-days(a.renews_at)} дни) не мина; няма достъп до ново плащане` : 'няма достъп до ново плащане'];
      case 'canceled': return ['Достъп до', a.access_until ? `${fmtDate(a.access_until)}, още ${Math.max(0, days(a.access_until))} дни${a.cancelled_at ? '; отказан на ' + fmtDate(a.cancelled_at) : ''}` : 'края на платения период'];
      case 'ended': return ['Приключил', a.expired_at ? `${fmtDate(a.expired_at)}, преди ${-days(a.expired_at)} дни` : '—'];
      default: return ['Абонамент', 'няма'];
    }
  }

  const accountOf = (c) => { const { customer_id, ...rest } = c; return rest; };
  function accountToSend() {
    if (state.editedAccount == null || !state.current || !('status' in state.current)) return undefined;
    try { return JSON.parse(state.editedAccount); } catch { return null; }
  }

  // ---------------------------------------------------------------- left panel: conversations
  async function loadConversations() {
    try { state.conversations = await api('/debug/conversations'); } catch { return; }
    renderConversations();
  }

  function renderConversations() {
    const ul = $('convList');
    ul.innerHTML = '';
    const q = state.convFilter;
    const shown = state.conversations.filter(c => !q || `${c.customer_name || ''} ${c.customer_id} ${c.title} ${c.preview}`.toLowerCase().includes(q));
    $('convCount').textContent = state.conversations.length ? String(state.conversations.length) : '';
    $('clearConvs').hidden = !state.conversations.length;
    $('convHint').textContent = state.conversations.length ? '' : 'Още няма разговори';
    if (!shown.length) {
      // An empty list stays empty; only a filter that matches nothing says so.
      if (q) {
        const e = el('div', 'empty-list');
        e.append(el('b', null, 'Нищо не отговаря'), document.createTextNode('Опитай с друго име или дума.'));
        ul.appendChild(e);
      }
      return;
    }
    const tpl = $('tplConv').content;
    for (const c of shown) {
      const li = tpl.firstElementChild.cloneNode(true);
      li.dataset.id = c.conversation_id;
      li.classList.toggle('active', c.conversation_id === state.conversationId);
      li.querySelector('.avatar').replaceWith(avatarFor({ customer_id: c.customer_id, name: c.customer_name }, 'sm'));
      li.querySelector('.conv-name').textContent = c.customer_name || c.customer_id;
      const t = li.querySelector('.conv-time'); t.textContent = relTime(c.updated_at); t.dateTime = c.updated_at; t.title = new Date(c.updated_at).toLocaleString('bg-BG');
      li.querySelector('.conv-preview').textContent = c.preview || c.title || '…';
      const badges = li.querySelector('.conv-badges');
      badges.appendChild(el('span', 'badge', `${c.message_count} съобщ.`));
      if (c.has_screenshots) { const b = el('span', 'badge'); b.append(icon('i-image'), document.createTextNode('снимка')); badges.appendChild(b); }
      if (c.escalate) { const b = el('span', 'badge escalated'); b.append(icon('i-flag'), document.createTextNode('предаден')); badges.appendChild(b); }
      li.querySelector('.conv-main').addEventListener('click', () => { openConversation(c.conversation_id); closePanels(); });
      li.querySelector('.conv-del').addEventListener('click', (e) => { e.stopPropagation(); deleteConversation(c.conversation_id); });
      ul.appendChild(li);
    }
  }
  $('convFilter').addEventListener('input', () => { state.convFilter = $('convFilter').value.trim().toLowerCase(); renderConversations(); });

  async function deleteConversation(id) {
    try { await api('/debug/conversations/' + encodeURIComponent(id), { method: 'DELETE' }); }
    catch (e) { if (e.status !== 404) { notice('Разговорът не можа да се изтрие: ' + e.message); return; } }
    if (id === state.conversationId) newConversation();
    await loadConversations();
  }
  $('clearConvs').addEventListener('click', async () => {
    if (!confirm(`Да изтрия ли всички ${state.conversations.length} разговора от историята на сървъра?`)) return;
    try { await api('/debug/conversations', { method: 'DELETE' }); } catch (e) { notice('Историята не можа да се изтрие: ' + e.message); return; }
    newConversation();
    await loadConversations();
  });

  // Reopen a conversation from the history: its messages continue the chat as they are.
  async function openConversation(id) {
    if (id === state.conversationId) return;
    let conv;
    try { conv = await api('/debug/conversations/' + encodeURIComponent(id)); }
    catch (e) { notice(e.status === 404 ? 'Този разговор вече не е в историята.' : 'Разговорът не можа да се зареди: ' + e.message); loadConversations(); return; }
    state.turn++;
    const known = state.customers.find(c => c.customer_id === conv.customer_id);
    state.current = known || { customer_id: conv.customer_id, name: conv.customer_name || '' };
    state.editedAccount = null;
    for (const b of document.querySelectorAll('#custList button')) b.setAttribute('aria-pressed', String(b.dataset.id === conv.customer_id));
    if (!state.customers.length && $('customerId')) $('customerId').value = conv.customer_id;
    renderWho(); renderAccount();

    state.conversationId = conv.conversation_id;
    state.messages = conv.messages.map(m => {
      const out = { role: m.role, content: m.content };
      if (m.images && m.images.length) out.images = m.images.map(im => ({ name: im.name, findings: im.findings || '' }));
      return out;
    });
    state.pending = []; renderStrip();
    state.busy = false; $('send').disabled = false;
    const log = $('log'); log.innerHTML = '';
    const stamp = new Date(conv.started_at);
    for (const m of conv.messages) {
      const t = addTurn(m.role, m.content, (m.images || []).map(im => ({ name: im.name, findings: im.findings })), stamp);
      if (m.role === 'user' && m.images && m.images.some(im => im.findings)) showSeen(t.body, m.images.filter(im => im.findings));
    }
    const last = log.lastElementChild;
    if (last && conv.usage) {
      const meta = last.querySelector('.turn-meta');
      meta.append(sep(), el('span', null, `общо ${conv.requests} заявки, ${(conv.usage.duration_ms / 1000).toFixed(1)} s, вход ${conv.usage.input_tokens}, изход ${conv.usage.output_tokens}`));
      if (conv.usage.tool_calls.length) meta.append(sep(), el('span', null, 'инструменти: ' + [...new Set(conv.usage.tool_calls)].join(', ')));
    }
    setEscalated(conv.escalate);
    setHash(conv.conversation_id);
    renderConversations();
    scrollDown(true);
    $('input').focus();
  }

  function newConversation() {
    state.turn++;
    state.conversationId = newId();
    state.messages = [];
    state.pending = []; renderStrip();
    state.busy = false; $('send').disabled = false;
    setEscalated(false);
    setHash('');
    const log = $('log'); log.innerHTML = '';
    const w = el('div', 'welcome');
    w.appendChild(avatarFor({ bot: true }));
    w.appendChild(el('h2', null, state.current ? `Разговор като ${state.current.name || state.current.customer_id}` : 'Нов разговор'));
    w.appendChild(el('p', null, 'Попитай за абонамента, предаване, канал или устройство.'));
    const chips = el('div', 'chips');
    for (const s of SUGGESTIONS) { const b = el('button', null, s); b.type = 'button'; b.addEventListener('click', () => { $('input').value = s; autosize(); $('form').requestSubmit(); }); chips.appendChild(b); }
    w.appendChild(chips);
    log.appendChild(w);
    renderConversations();
    $('input').focus();
  }
  $('newConv').addEventListener('click', () => { newConversation(); closePanels(); });
  document.querySelectorAll('[data-action="new"]').forEach(b => b.addEventListener('click', newConversation));
  document.addEventListener('keydown', (e) => { if (e.altKey && e.key.toLowerCase() === 'n') { e.preventDefault(); newConversation(); } });

  function setEscalated(on) {
    state.escalated = on;
    $('pillEscalated').hidden = !on;
    $('escalatedNote').hidden = !on;
  }

  // ---------------------------------------------------------------- the chat log
  const logWrap = $('logWrap');
  function scrollDown(instant = false) { logWrap.scrollTo({ top: logWrap.scrollHeight, behavior: instant ? 'auto' : 'smooth' }); }
  logWrap.addEventListener('scroll', () => { $('toBottom').classList.toggle('show', logWrap.scrollHeight - logWrap.scrollTop - logWrap.clientHeight > 160); });
  $('toBottom').addEventListener('click', () => scrollDown());
  const sep = () => el('span', 'sep', '·');

  // ---------------------------------------------------------------- the streamed reply
  const TOOL_LABEL = { search_shows: 'търси в bgtime.tv', get_customer_account: 'чете акаунта', read_link: 'отваря връзката' };
  const LINK_LABEL = { ok: 'прочетена', unsafe: 'опасна', suspicious: 'съмнителна', blocked: 'не се отваря', inaccessible: 'недостъпна', limited: 'лимит' };
  // Each event from /v1/chat/stream, drawn into the bot's bubble: dots while the model starts, the text
  // as it is written, a note while a tool runs.
  function showProgress(bubble, ev) {
    if (ev.type === 'round') {
      bubble.classList.remove('streaming');
      bubble.innerHTML = '<span class="typing"><i></i><i></i><i></i></span>';
    } else if (ev.type === 'tool') {
      let note = bubble.querySelector('.tool-note');
      if (!note) { note = el('span', 'tool-note'); bubble.appendChild(note); }
      note.textContent = (TOOL_LABEL[ev.name] || ev.name) + '…';
    } else if (ev.type === 'delta') {
      if (!bubble.classList.contains('streaming')) { bubble.textContent = ''; bubble.classList.add('streaming'); }
      bubble.append(ev.text);
      if (logWrap.scrollHeight - logWrap.scrollTop - logWrap.clientHeight < 200) scrollDown(true);
    }
  }
  // Reads the server-sent events; resolves with the `done` or `error` event, the others go to onEvent.
  async function readEvents(res, onEvent) {
    const reader = res.body.getReader(), decoder = new TextDecoder();
    let buf = '';
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let cut;
      while ((cut = buf.indexOf('\n\n')) >= 0) {
        const chunk = buf.slice(0, cut); buf = buf.slice(cut + 2);
        const line = chunk.split('\n').find(l => l.startsWith('data:'));
        if (!line) continue;
        const ev = JSON.parse(line.slice(5));
        if (ev.type === 'done' || ev.type === 'error') return ev;
        onEvent(ev);
      }
    }
    throw new Error('връзката прекъсна преди края на отговора');
  }

  // shots: {name, url} with a preview, or {name, findings} from the history (no image any more)
  function addTurn(role, text, shots = [], when = new Date()) {
    const turn = el('div', 'turn ' + role);
    const body = el('div', 'turn-body');
    if (shots.length) {
      const row = el('div', 'shots');
      for (const s of shots) {
        if (s.url) {
          const b = el('button'); b.type = 'button'; b.setAttribute('aria-label', 'Отвори ' + s.name);
          const img = el('img'); img.src = s.url; img.alt = s.name; b.appendChild(img);
          b.addEventListener('click', () => lightbox(s.url, s.name));
          row.appendChild(b);
        } else {
          const chip = el('span', 'shot-chip'); chip.append(icon('i-image'), document.createTextNode(s.name)); chip.title = 'Снимката не се пази в историята; ботът вижда доклада под съобщението';
          row.appendChild(chip);
        }
      }
      body.appendChild(row);
    }
    const bubble = el('div', 'bubble', text);
    if (role === 'assistant' || text) body.appendChild(bubble);
    const meta = el('div', 'turn-meta');
    meta.appendChild(el('span', null, fmtTime(when)));
    body.appendChild(meta);
    turn.append(avatarFor(role === 'user' ? state.current : { bot: true }, 'sm'), body);
    $('log').appendChild(turn);
    scrollDown();
    return { turn, bubble, body, meta };
  }

  // Under the customer's message: the analyst's report the bot answered from.
  function showSeen(body, reports) {
    const d = el('details', 'seen');
    d.appendChild(el('summary', null, reports.length === 1 ? 'Какво видя ботът в снимката' : `Какво видя ботът в ${reports.length} снимки`));
    d.appendChild(el('pre', null, reports.map(r => (reports.length > 1 ? `[${r.name}]\n` : '') + r.findings).join('\n\n')));
    body.appendChild(d);
  }

  // Under the bot's reply: what the request cost, and the request ID to find in the server log.
  function showMeta(meta, data, ms) {
    const u = data.usage || {};
    const parts = [`${(ms / 1000).toFixed(1)} s`, `вход ${u.input_tokens || 0} (кеш ${u.cache_read_tokens || 0})`, `изход ${u.output_tokens || 0}`];
    if (u.screenshot_tokens) parts.push(`снимки ${u.screenshot_tokens}`);
    if (u.tool_calls && u.tool_calls.length) parts.push('инструменти: ' + u.tool_calls.join(', '));
    for (const p of parts) meta.append(sep(), el('span', null, p));
    for (const l of data.links || []) {  // what happened to each link the bot tried to open
      let host = l.url; try { host = new URL(l.final_url || l.url).host; } catch (e) { /* shown as written */ }
      const chip = el('span', l.status === 'ok' ? null : 'flag', `връзка ${host}: ${LINK_LABEL[l.status] || l.status}`);
      chip.title = l.status === 'ok' ? (l.title || l.final_url || '') : (l.reason || '');
      meta.append(sep(), chip);
    }
    if (data.escalate) meta.append(sep(), el('span', 'flag', 'предаден на човек'));
  }

  function notice(text, kind = '') {
    const w = $('log').querySelector('.welcome'); if (w) w.remove();
    $('log').appendChild(el('div', 'notice ' + kind, text));
    scrollDown();
  }

  function lightbox(url, alt) {
    const lb = el('div', 'lightbox'); lb.setAttribute('role', 'dialog');
    const img = el('img'); img.src = url; img.alt = alt; lb.appendChild(img);
    const close = () => { lb.remove(); document.removeEventListener('keydown', onKey); };
    const onKey = (e) => { if (e.key === 'Escape') close(); };
    lb.addEventListener('click', close); document.addEventListener('keydown', onKey);
    document.body.appendChild(lb);
  }

  // ---------------------------------------------------------------- screenshots in the composer
  const MAX_EDGE = 1568, KEEP_BYTES = 4 * 1024 * 1024;
  const maxShots = () => (state.config && state.config.limits.max_images_per_message) || 4;
  const input = $('input'), main = $('chat');

  async function prepareImage(file) {
    const bitmap = await createImageBitmap(file);
    const scale = Math.min(1, MAX_EDGE / Math.max(bitmap.width, bitmap.height));
    let blob = file, type = file.type;
    if (scale < 1 || file.size > KEEP_BYTES || !['image/png', 'image/jpeg', 'image/webp', 'image/gif'].includes(type)) {
      const canvas = document.createElement('canvas');
      canvas.width = Math.max(1, Math.round(bitmap.width * scale));
      canvas.height = Math.max(1, Math.round(bitmap.height * scale));
      canvas.getContext('2d').drawImage(bitmap, 0, 0, canvas.width, canvas.height);
      type = file.type === 'image/jpeg' ? 'image/jpeg' : 'image/png';
      blob = await new Promise(r => canvas.toBlob(r, type, 0.9));
      if (blob.size > KEEP_BYTES) { type = 'image/jpeg'; blob = await new Promise(r => canvas.toBlob(r, type, 0.85)); }
    }
    bitmap.close();
    const url = await new Promise((res, rej) => { const fr = new FileReader(); fr.onload = () => res(fr.result); fr.onerror = rej; fr.readAsDataURL(blob); });
    return { name: file.name || 'screenshot.png', media_type: type, data: url.split(',')[1], url };
  }

  async function addFiles(files) {
    for (const f of files) {
      if (!f.type.startsWith('image/')) { notice(`„${f.name}“ не е изображение.`); continue; }
      if (state.pending.length >= maxShots()) { notice(`Най-много ${maxShots()} снимки на съобщение.`); break; }
      try { state.pending.push(await prepareImage(f)); } catch { notice(`„${f.name}“ не можа да се прочете като изображение.`); }
    }
    renderStrip();
    input.focus();
  }

  function renderStrip() {
    const strip = $('strip');
    strip.innerHTML = '';
    state.pending.forEach((p, i) => {
      const t = el('div', 'thumb');
      const img = el('img'); img.src = p.url; img.alt = p.name;
      const rm = el('button', 'rm'); rm.type = 'button'; rm.setAttribute('aria-label', 'Премахни ' + p.name); rm.appendChild(icon('i-x'));
      rm.addEventListener('click', () => { state.pending.splice(i, 1); renderStrip(); });
      t.append(img, rm);
      strip.appendChild(t);
    });
    input.placeholder = state.pending.length ? 'Опиши какво се вижда (по желание)…' : 'Напиши като клиента…';
  }

  $('attach').addEventListener('click', () => $('file').click());
  $('file').addEventListener('change', (e) => { addFiles([...e.target.files]); e.target.value = ''; });
  document.addEventListener('paste', (e) => {
    if (e.target && e.target.id === 'accountJson') return;
    const files = [...(e.clipboardData ? e.clipboardData.items : [])].filter(i => i.kind === 'file' && i.type.startsWith('image/')).map(i => i.getAsFile()).filter(Boolean);
    if (files.length) { e.preventDefault(); addFiles(files); }
  });
  let dragDepth = 0;
  const hasFiles = (e) => e.dataTransfer && [...e.dataTransfer.types].includes('Files');
  main.addEventListener('dragenter', (e) => { if (hasFiles(e)) { e.preventDefault(); dragDepth++; main.classList.add('dragging'); } });
  main.addEventListener('dragover', (e) => { if (hasFiles(e)) e.preventDefault(); });
  main.addEventListener('dragleave', () => { if (--dragDepth <= 0) { dragDepth = 0; main.classList.remove('dragging'); } });
  main.addEventListener('drop', (e) => { if (!hasFiles(e)) return; e.preventDefault(); dragDepth = 0; main.classList.remove('dragging'); addFiles([...e.dataTransfer.files]); });

  // ---------------------------------------------------------------- sending
  function autosize() { input.style.height = 'auto'; input.style.height = Math.min(input.scrollHeight, 160) + 'px'; }
  input.addEventListener('input', autosize);
  input.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); $('form').requestSubmit(); } });

  $('form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const text = input.value.trim();
    const shots = state.pending;
    if ((!text && !shots.length) || state.busy) return;
    if (!state.current) { notice('Избери клиент в панела вдясно.'); openPanel('right'); return; }
    const apiKey = $('apiKey').value.trim();
    if (state.config.auth_required && !apiKey) { notice('Въведи API ключ в панела вдясно (един от API_KEYS на сървъра).'); openPanel('right'); return; }
    const account = accountToSend();
    if (account === null) { notice('JSON-ът на акаунта е невалиден; поправи го или избери клиента отново.'); openPanel('right'); return; }

    input.value = ''; autosize();
    state.pending = []; renderStrip();
    const w = $('log').querySelector('.welcome'); if (w) w.remove();

    const turn = state.turn;
    const msg = { role: 'user', content: text };
    if (shots.length) msg.images = shots.map(s => ({ name: s.name, media_type: s.media_type, data: s.data }));
    state.messages.push(msg);
    const userTurn = addTurn('user', text, shots);
    state.busy = true; $('send').disabled = true;
    const botTurn = addTurn('assistant', '');
    botTurn.bubble.innerHTML = '<span class="typing"><i></i><i></i><i></i></span>';
    botTurn.meta.hidden = true;

    const fail = (message) => {
      botTurn.turn.remove(); userTurn.turn.remove();
      notice(message);
      state.messages.pop();
      input.value = text; autosize();
      state.pending = shots; renderStrip();
      state.busy = false; $('send').disabled = false;
      input.focus();
    };

    const payload = { customer_id: state.current.customer_id, conversation_id: state.conversationId, messages: state.messages };
    if (account) payload.customer = account;
    const headers = { 'Content-Type': 'application/json' };
    if (apiKey) headers['X-API-Key'] = apiKey;
    const started = performance.now();
    let res, data;
    try {
      res = await fetch('/v1/chat/stream', { method: 'POST', headers, body: JSON.stringify(payload) });
      if ((res.headers.get('content-type') || '').includes('text/event-stream')) {
        // The reply arrives piece by piece; the last event is the body /v1/chat would have returned.
        data = await readEvents(res, (ev) => { if (turn === state.turn) showProgress(botTurn.bubble, ev); });
        botTurn.bubble.classList.remove('streaming');
        res = { ok: data.type !== 'error', status: data.type === 'error' ? data.status : 200 };
      } else {
        data = await res.json().catch(() => ({}));
      }
    } catch (err) {
      if (turn === state.turn) fail('Сървърът не отговаря: ' + err.message);
      return;
    }
    if (turn !== state.turn) return;  // another conversation was opened meanwhile
    const ms = performance.now() - started;

    if (res.status === 401) { fail('Невалиден API ключ: провери полето в панела вдясно.'); return; }
    if (res.status === 503 && data.fallback_reply) {
      // The language model is down: the platform would show fallback_reply and hand off.
      state.messages.push({ role: 'assistant', content: data.fallback_reply });
      botTurn.bubble.textContent = data.fallback_reply;
      botTurn.meta.hidden = false;
      showMeta(botTurn.meta, { ...data, escalate: true }, ms);
      setEscalated(true);
      notice(`503: ${data.detail}`);
      state.busy = false; $('send').disabled = false;
      loadConversations();
      return;
    }
    if (!res.ok) {
      fail(`Заявката се провали (${res.status}): ${typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail || res.statusText)}`);
      return;
    }
    if (msg.images && data.screenshots && data.screenshots.length) {
      // From now on the history carries only what the bot read from the images, not the images.
      msg.images.forEach((im, i) => { if (data.screenshots[i]) { delete im.data; delete im.media_type; im.findings = data.screenshots[i].findings; } });
      showSeen(userTurn.body, data.screenshots);
    }
    state.messages.push({ role: 'assistant', content: data.reply });
    botTurn.bubble.textContent = data.reply;
    botTurn.meta.hidden = false;
    showMeta(botTurn.meta, data, ms);
    setEscalated(!!data.escalate);
    state.busy = false; $('send').disabled = false;
    scrollDown();
    input.focus();
    loadConversations();
  });

  init();
})();
