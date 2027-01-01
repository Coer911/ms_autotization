/* Окно доставки Ozon + СДЭК для корзины Тильды (блок ST100).
   Настройки: window.ccrDelivery = {api, variants}. Цены, пункты и подпись приходят с сервера tilda-delivery.
   В поле доставки ST100 нужны обычные варианты с названиями из variants. */
(function () {
  'use strict';
  const cfg = Object.assign({
    api: '',
    variants: { ozon: 'Ozon', cdek: 'СДЭК', self: 'Самовывоз Курляндская 49' },
    self: { city: 'Санкт-Петербург', address: 'Курляндская ул., 49' },
    freeFrom: 3000,
    city: { code: 137, name: 'Санкт-Петербург' },
    mapKey: '', // пусто: берём ключ Яндекс Карт из настроек корзины Тильды
  }, window.ccrDelivery);
  const NAMES = { ozon: 'Ozon', cdek: 'СДЭК', self: 'Самовывоз' };
  const TYPES = { pickup: 'Пункт выдачи', postamat: 'Постамат', courier: 'Курьер до двери', self: 'со склада' };
  const STORE = 'ccr_delivery_v2';

  const st = {
    city: cfg.city, selected: null, tab: 'pickup', filter: 'all', cdek: [], ozon: [], ozonOff: '',
    draft: null, error: '', note: '', busy: false, address: '', noMap: false, list: [], query: '',
  };
  let panel, dlg, ui, map, pinLayout, loadSeq = 0, mapSeq = 0, pickSeq = 0, quoteTimer, lastCart = '', applying = false;

  // --- мелочи ---
  function h(tag, props, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
      if (v == null || v === false) continue;
      if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
      else if (k === 'class') el.className = v;
      else el.setAttribute(k, v === true ? '' : v);
    }
    el.append(...kids.flat().filter((x) => x != null && x !== false));
    return el;
  }
  const rub = (n) => (n ? new Intl.NumberFormat('ru-RU').format(n) + ' ₽' : 'Бесплатно');
  const badge = (s) => h('span', { class: 'ccrd-b ccrd-b_' + s }, NAMES[s]);
  async function post(path, body) {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), 25000);
    try {
      const r = await fetch(cfg.api + path, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal: ctl.signal,
      });
      const data = await r.json();
      if (!r.ok) throw Object.assign(new Error(data.error || r.status), { status: r.status });
      return data;
    } finally { clearTimeout(timer); }
  }
  function dates(q) {
    const plural = (n) => (n % 10 === 1 && n % 100 !== 11 ? 'день' : [2, 3, 4].includes(n % 10) && ![12, 13, 14].includes(n % 100) ? 'дня' : 'дней');
    if (q.days_max) return q.days_min === q.days_max ? `${q.days_max} ${plural(q.days_max)}` : `${q.days_min}–${q.days_max} ${plural(q.days_max)}`;
    if (!q.date_from) return '';
    const f = (s) => new Intl.DateTimeFormat('ru-RU', { day: 'numeric', month: 'long' }).format(new Date(s + 'T12:00:00'));
    return q.date_to && q.date_to !== q.date_from ? `${f(q.date_from)} – ${f(q.date_to)}` : f(q.date_from);
  }

  // --- корзина Тильды ---
  const cartItems = () => ((window.tcart && window.tcart.products) || []).filter((p) => p && p.deleted !== 'yes' && Number(p.quantity) > 0);
  const products = () => cartItems().map((p) => ({ sku: String(p.sku || ''), quantity: Number(p.quantity) }));
  const amount = () => {
    const c = window.tcart || {};
    const v = [c.prodamount_withdyndiscount, c.prodamount_withdiscount, c.prodamount].find((x) => Number(x) >= 0 && x !== '' && x != null);
    return Math.floor(Number(v) || 0);
  };
  const signature = () => JSON.stringify([products(), amount()]);
  const norm = (s) => String(s || '').split('=')[0].trim().toLowerCase();
  const inputs = () => [...document.querySelectorAll('.t706 .t-radio__wrapper-delivery input.t-radio_delivery')];
  const services = () => Object.keys(NAMES).filter(inputOf);
  const inputOf = (s) => inputs().find((i) => norm(i.value) === norm(cfg.variants[s]));

  function apply() {
    applying = true;
    try {
      const sel = st.selected && cartItems().length ? st.selected : null;
      for (const s of services()) {
        const i = inputOf(s);
        i.checked = !!sel && sel.service === s;
        if (i.checked) {
          i.setAttribute('data-delivery-price', sel.price);
          i.value = `${cfg.variants[s]} = ${sel.price}`;
        }
      }
      if (window.tcart__updateDelivery) window.tcart__updateDelivery();
    } finally { applying = false; }
  }
  const save = () => { try { localStorage.setItem(STORE, JSON.stringify({ city: st.city, selected: st.selected, at: Date.now() })); } catch (e) { /* хранилище недоступно */ } };
  function restore() {
    try {
      const d = JSON.parse(localStorage.getItem(STORE));
      if (!d || Date.now() - d.at > 7 * 864e5) return;
      if (d.city && d.city.code) st.city = d.city;
      if (d.selected && d.selected.id != null && services().includes(d.selected.service)) st.selected = d.selected;
    } catch (e) { /* повреждённая запись */ }
  }

  // --- расчёт ---
  function ask(v) {
    if (v.service === 'self') return Promise.resolve({ available: true, price: 0, quote: '' });
    const base = { products: products(), amount: amount(), city_code: v.cityCode };
    return v.service === 'ozon'
      ? post('/api/options', { ...base, point_id: v.id })
      : post('/api/cdek/options', { ...base, type: v.type, point_id: v.type === 'courier' ? undefined : v.id });
  }
  const WHY = {
    UNKNOWN_PRODUCT: 'Ozon не везёт часть товаров из корзины', OUT_OF_STOCK: 'Ozon сейчас не везёт часть товаров из корзины',
    TOO_HEAVY: 'Заказ слишком тяжёлый для этого пункта', NO_TARIFF: 'СДЭК не доставляет сюда такой заказ',
    POINT_NOT_FOUND: 'Этот пункт закрылся, выберите другой',
  };
  const why = (r) => WHY[r.reason] || 'Сюда этот заказ доставить нельзя';

  // Прежний пересчёт больше не нужен: снимаем ожидание, иначе кнопка заказа останется выключенной.
  function settle() {
    clearTimeout(quoteTimer);
    if (!st.busy) return;
    st.busy = false;
    if (window.tcart__unblockSubmitButton) window.tcart__unblockSubmitButton();
  }
  function onCartChange() {
    const sig = signature();
    if (sig === lastCart) return;
    lastCart = sig;
    st.ozonOff = '';
    settle();
    if (!st.selected || !cartItems().length) return;
    st.busy = true;
    if (window.tcart__blockSubmitButton) window.tcart__blockSubmitButton();
    quoteTimer = setTimeout(async () => {
      const cur = st.selected;
      let res = null, failed = false;
      try { res = await ask(cur); } catch (e) { failed = true; }
      if (sig !== lastCart || cur !== st.selected) return;
      settle();
      if (res && res.available) { st.selected = { ...cur, price: res.price, days: dates(res), quote: res.quote }; st.error = ''; }
      else { st.selected = null; st.error = failed ? 'Не удалось пересчитать доставку. Выберите её ещё раз.' : why(res) + '. Выберите другой вариант.'; }
      save(); drawPanel(); apply();
    }, 400);
    drawPanel();
  }

  // --- блок в корзине ---
  const full = (s) => [s.city, s.address].filter(Boolean).join(', ');
  function chooseSelf() {
    st.selected = { service: 'self', type: 'self', id: 'self', city: cfg.self.city, address: cfg.self.address, hours: '', days: '', price: 0, quote: '' };
    settle(); st.error = ''; lastCart = signature(); save(); drawPanel(); apply();
  }
  function drawPanel() {
    if (!panel) return;
    const s = st.selected;
    const left = cfg.freeFrom - amount();
    const kids = [h('div', { class: 'ccrd-title' }, 'Доставка')];
    if (st.error) kids.push(h('div', { class: 'ccrd-err', role: 'alert' }, st.error));
    if (s) {
      kids.push(h('div', { class: 'ccrd-card' },
        h('div', { class: 'ccrd-row' }, h('span', {}, badge(s.service), ' ', h('span', { class: 'ccrd-mut' }, TYPES[s.type])),
          h('b', {}, st.busy ? 'Считаем…' : rub(s.price))),
        h('div', { class: 'ccrd-addr' }, full(s)),
        h('div', { class: 'ccrd-mut' }, [s.hours, s.days].filter(Boolean).join(' · ')),
        h('button', { type: 'button', class: 'ccrd-link', onclick: () => { if (s.service === 'self') { st.selected = null; save(); drawPanel(); apply(); } else open(s.type === 'courier' ? 'courier' : 'pickup'); } }, 'Изменить')));
      for (const [k, v] of Object.entries({
        delivery_service: NAMES[s.service], delivery_type: TYPES[s.type], delivery_city: s.city, delivery_address: s.address,
        delivery_point_id: ['courier', 'self'].includes(s.type) ? '' : s.id, delivery_days: s.days, delivery_price: String(s.price), delivery_quote: s.quote,
      })) if (v) kids.push(h('input', { type: 'hidden', name: k, value: v }));
    } else {
      kids.push(h('button', { type: 'button', class: 'ccrd-btn', onclick: () => open('pickup') }, 'Выбрать пункт на карте'),
        h('div', { class: 'ccrd-row ccrd-small' }, h('span', { class: 'ccrd-mut' }, 'Ozon и СДЭК'),
          h('button', { type: 'button', class: 'ccrd-link', onclick: () => open('courier') }, 'Курьером до двери')));
      if (inputOf('self')) kids.push(h('button', { type: 'button', class: 'ccrd-link', onclick: chooseSelf }, `Заберу сам: ${cfg.self.address}, бесплатно`));
    }
    if (cfg.freeFrom && left > 0 && cartItems().length && !(s && s.service === 'self')) kids.push(h('div', { class: 'ccrd-mut ccrd-small' }, `До бесплатной доставки ${rub(left)}, кроме дальних регионов`));
    panel.replaceChildren(...kids);
  }

  // --- окно ---
  function open(tab) {
    if (!dlg) build();
    st.tab = tab; st.error = ''; st.note = ''; dropDraft();
    if (st.selected && st.selected.cityCode) st.city = { code: st.selected.cityCode, name: st.selected.cityName || st.selected.city };
    ui.city.value = st.city.name;
    dlg.showModal();
    draw(); loadCity();
  }
  function build() {
    ui = {
      city: h('input', { class: 'ccrd-in', type: 'text', 'aria-label': 'Город', autocomplete: 'off', placeholder: 'Город', role: 'combobox', 'aria-expanded': 'false', 'aria-controls': 'ccrd-cities' }),
      cities: h('ul', { class: 'ccrd-cities', id: 'ccrd-cities', role: 'listbox', hidden: true }),
      tabs: h('div', { class: 'ccrd-seg' }), filters: h('div', { class: 'ccrd-seg' }),
      map: h('div', { class: 'ccrd-map' }), side: h('div', { class: 'ccrd-side', 'aria-live': 'polite' }),
      courier: h('div', { class: 'ccrd-courier' }), note: h('div', { class: 'ccrd-note', role: 'status' }), list: h('div', { class: 'ccrd-list' }),
    };
    ui.body = h('div', { class: 'ccrd-body' }, h('div', { class: 'ccrd-view' }, ui.map, ui.list, ui.note), ui.courier, ui.side);
    dlg = h('dialog', { class: 'ccrd', 'aria-label': 'Доставка' },
      h('div', { class: 'ccrd-head' },
        h('div', { class: 'ccrd-row' }, h('h2', {}, 'Доставка'), h('button', { type: 'button', class: 'ccrd-x', 'aria-label': 'Закрыть', onclick: () => dlg.close() }, '×')),
        h('div', { class: 'ccrd-bar' }, h('div', { class: 'ccrd-city' }, ui.city, ui.cities), ui.tabs, ui.filters)), ui.body);
    dlg.addEventListener('click', (e) => { if (e.target === dlg) dlg.close(); });
    document.body.append(dlg);
    dlg.style.fontFamily = panel.style.fontFamily;
    citySearch();
  }
  function citySearch() {
    let t, seq = 0;
    const hide = () => { ui.cities.hidden = true; ui.city.setAttribute('aria-expanded', 'false'); };
    const choose = async (c) => {
      hide(); ui.city.value = c.name; st.city = { code: c.code, name: c.name.split(',')[0] }; dropDraft(); st.address = ''; save(); loadCity();
    };
    ui.city.addEventListener('focus', () => ui.city.select());
    ui.city.addEventListener('input', () => {
      clearTimeout(t);
      const q = ui.city.value.trim(), my = ++seq;
      if (q.length < 2) return hide();
      t = setTimeout(async () => {
        let list = [], text = 'Город не найден';
        try { list = (await post('/api/cities', { query: q })).cities; } catch (e) { text = 'Не удалось загрузить города'; }
        if (my !== seq) return;
        ui.cities.replaceChildren(...(list.length ? list.map((c) => h('li', { role: 'option' }, h('button', { type: 'button', onmousedown: (e) => e.preventDefault(), onclick: () => choose(c) }, c.name))) : [h('li', { class: 'ccrd-mut' }, text)]));
        ui.cities.hidden = false; ui.city.setAttribute('aria-expanded', 'true');
      }, 250);
    });
    ui.city.addEventListener('blur', () => setTimeout(() => { if (!ui.cities.contains(document.activeElement)) { hide(); ui.city.value = st.city.name; } }, 150));
    ui.city.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); const b = ui.cities.querySelector('button'); if (b && !ui.cities.hidden) b.click(); }
      if (e.key === 'Escape' && !ui.cities.hidden) { e.preventDefault(); hide(); }
    });
  }
  const dropDraft = () => { pickSeq++; st.draft = null; };
  const chip = (text, on, fn) => h('button', { type: 'button', class: 'ccrd-chip', 'aria-pressed': String(on), onclick: fn }, text);

  function draw() {
    const cour = st.tab === 'courier';
    ui.tabs.replaceChildren(chip('Пункт выдачи', !cour, () => { st.tab = 'pickup'; dropDraft(); draw(); loadMap(); }),
      chip('Курьер', cour, () => { st.tab = 'courier'; dropDraft(); draw(); quoteCourier(); }));
    ui.filters.replaceChildren(...['all', 'ozon', 'cdek'].map((f) => chip(f === 'all' ? 'Все' : NAMES[f], st.filter === f, () => { st.filter = f; draw(); loadMap(); })));
    ui.filters.style.display = cour ? 'none' : '';
    ui.body.firstChild.style.display = cour ? 'none' : '';
    ui.courier.style.display = cour ? '' : 'none';
    const note = st.note || (st.filter !== 'cdek' ? st.ozonOff : '');
    ui.note.textContent = note; ui.note.style.display = note ? '' : 'none';
    if (cour) drawCourier(); else drawSide();
    ui.list.style.display = st.noMap ? '' : 'none';
    drawPins(); drawList();
  }
  function drawSide() {
    const d = st.draft;
    if (!d) return ui.side.replaceChildren(h('div', { class: 'ccrd-mut' }, st.noMap ? 'Нажмите на пункт в списке. Покажем срок и цену.' : 'Нажмите на пункт на карте. Покажем адрес, срок и цену.'));
    ui.side.replaceChildren(
      h('div', {}, badge(d.service), ' ', h('span', { class: 'ccrd-mut' }, TYPES[d.type])),
      h('div', { class: 'ccrd-addr' }, d.address), h('div', { class: 'ccrd-mut' }, d.hours),
      d.error ? h('div', { class: 'ccrd-err', role: 'alert' }, d.error) : h('div', { class: 'ccrd-row ccrd-sum' }, h('span', {}, d.quote ? d.days || 'Срок уточнит менеджер' : 'Считаем цену и срок…'), h('b', {}, d.quote ? rub(d.price) : '')),
      h('button', { type: 'button', class: 'ccrd-btn', disabled: !d.quote, onclick: () => confirm(d) }, 'Выбрать этот пункт'));
  }
  function drawCourier() {
    const d = st.draft;
    ui.side.replaceChildren();
    const err = h('div', { class: 'ccrd-err', role: 'alert' });
    const inp = h('input', { class: 'ccrd-in', type: 'text', maxlength: '200', autocomplete: 'street-address', placeholder: 'Улица, дом, квартира', 'aria-label': 'Адрес', oninput: () => { st.address = inp.value; err.textContent = ''; } });
    inp.value = st.address;
    const old = ui.addr, caret = old && document.activeElement === old ? old.selectionStart : null;
    ui.addr = inp;
    ui.courier.replaceChildren(h('form', {
      novalidate: true, onsubmit: (e) => {
        e.preventDefault();
        const a = inp.value.trim().replace(/\s+/g, ' ');
        if (a.length < 5 || !/\d/.test(a)) { err.textContent = 'Укажите улицу и номер дома'; inp.focus(); return; }
        confirm({ ...d, address: a });
      },
    }, h('div', {}, badge('cdek'), ' ', h('span', { class: 'ccrd-mut' }, 'Курьер до двери')), h('label', {}, `Адрес в городе ${st.city.name}`), inp, err,
    d && d.error ? h('div', { class: 'ccrd-err', role: 'alert' }, d.error) : h('div', { class: 'ccrd-row ccrd-sum' }, h('span', {}, d && d.quote ? d.days : 'Считаем цену и срок…'), h('b', {}, d && d.quote ? rub(d.price) : '')),
    h('button', { type: 'submit', class: 'ccrd-btn', disabled: !(d && d.quote) }, 'Доставить по этому адресу')));
    if (caret !== null) { inp.focus(); inp.setSelectionRange(caret, caret); } // перерисовка не должна сбивать ввод
  }
  function confirm(d) {
    st.selected = { service: d.service, type: d.type, id: d.id, city: d.city == null ? st.city.name : d.city, cityName: st.city.name, cityCode: st.city.code, address: d.address, hours: d.hours, days: d.days, price: d.price, quote: d.quote };
    settle(); st.error = ''; lastCart = signature(); save(); drawPanel(); apply(); dlg.close();
  }
  async function pick(p) {
    const my = ++pickSeq;
    const d = st.draft = { ...p, error: '', quote: '' };
    st.note = ''; draw();
    let res;
    try { res = await ask({ ...p, cityCode: st.city.code }); } catch (e) { res = { error: e.status === 422 ? 'У товара в корзине нет артикула. Позвоните нам, поможем оформить.' : 'Не удалось посчитать доставку. Нажмите на пункт ещё раз.' }; }
    if (my !== pickSeq) return;
    if (res.available) Object.assign(d, { price: res.price, days: dates(res), quote: res.quote });
    else d.error = res.error || why(res);
    draw();
  }
  const quoteCourier = () => pick({ service: 'cdek', type: 'courier', id: 'courier', address: '', hours: '' });

  async function loadCity() {
    const my = ++loadSeq;
    st.cdek = []; st.ozon = []; st.list = []; st.ozonOff = ''; checked = ''; st.note = 'Загружаем пункты…'; draw();
    if (st.tab === 'courier') quoteCourier();
    try {
      const [maps, c, p] = await Promise.all([ymapsReady().then(() => true, () => false), post('/api/city', { code: st.city.code }), post('/api/cdek/points', { city_code: st.city.code }).catch(() => null)]);
      if (my !== loadSeq) return;
      st.cdek = p ? p.points : []; st.note = p ? '' : 'Пункты СДЭК сейчас не загрузились';
      st.noMap = !maps;
      if (!maps) { draw(); return loadList(c, my); }
      makeMap();
      map.container.fitToViewport(); map.setCenter([c.lat, c.lon], 12);
      draw(); loadMap();
    } catch (e) {
      if (my === loadSeq) { st.note = 'Не удалось загрузить пункты. Закройте окно и откройте ещё раз.'; draw(); }
    }
  }
  let lib;
  function ymapsReady() {
    lib = lib || new Promise((ok, no) => {
      const timer = setTimeout(() => no(new Error('ymaps timeout')), 12000);
      const ready = () => window.ymaps.ready(() => { clearTimeout(timer); ok(); }, no);
      if (window.ymaps && window.ymaps.ready) return ready(); // карту уже загрузила Тильда
      const box = document.querySelector('.t706');
      const key = cfg.mapKey || (box && box.getAttribute('data-yandexmap-apikey')) || '';
      document.head.append(h('script', {
        src: 'https://api-maps.yandex.ru/2.1/?lang=ru_RU&apikey=' + encodeURIComponent(key), onload: ready, onerror: () => no(new Error('ymaps')),
      }));
    }).catch((e) => { lib = null; throw e; });
    return lib;
  }
  function makeMap() {
    if (map) return;
    map = new window.ymaps.Map(ui.map, { center: [59.94, 30.31], zoom: 12, controls: ['zoomControl'] },
      { yandexMapDisablePoiInteractivity: true, minZoom: 4 });
    pinLayout = window.ymaps.templateLayoutFactory.createClass(
      '<span class="ccrd-pin ccrd-pin_$[properties.service][if properties.on] ccrd-pin_on[endif]">$[properties.text]</span>');
    let t;
    map.events.add('boundschange', () => { clearTimeout(t); t = setTimeout(() => { drawPins(); loadMap(); }, 200); });
    // Вкладка «Курьер» и панель пункта на телефоне меняют размер карты.
    new ResizeObserver(() => { if (ui.map.offsetWidth) map.container.fitToViewport(); }).observe(ui.map);
  }
  const zoomTo = (lat, lon) => map.setCenter([lat, lon], Math.min(18, map.getZoom() + 2), { duration: 200 });
  // Пиксели на экране для сетки меток: обычный меркатор, точности хватает.
  function pixel(lat, lon, z) {
    const k = 256 * 2 ** z, s = Math.sin((lat * Math.PI) / 180);
    return { x: ((lon + 180) / 360) * k, y: (0.5 - Math.log((1 + s) / (1 - s)) / (4 * Math.PI)) * k };
  }
  async function loadMap() {
    if (!map || st.tab !== 'pickup') return;
    if (st.filter === 'cdek' || st.ozonOff) { st.ozon = []; return drawPins(); }
    const my = ++mapSeq, [lo, hi] = map.getBounds();
    try {
      const r = await post('/api/map', { zoom: Math.round(map.getZoom()), viewport: { left_bottom: { lat: lo[0], long: lo[1] }, right_top: { lat: hi[0], long: hi[1] } } });
      if (my !== mapSeq) return;
      st.ozon = r.clusters;
      await checkOzon(my);
      if (my === mapSeq && st.note === OZON_DOWN) st.note = '';
    } catch (e) { if (my === mapSeq) { st.ozon = []; st.note = OZON_DOWN; } }
    if (my === mapSeq) draw();
  }
  const OZON_DOWN = 'Пункты Ozon сейчас не загрузились';
  let checked = '';
  async function checkOzon(my) {
    // Один пробный расчёт на состав корзины и город: если Ozon не везёт товары, его пункты не показываем.
    const key = signature() + st.city.code, first = st.ozon.find((c) => c.ids.length);
    if (!first || checked === key) return;
    const r = await ask({ service: 'ozon', type: 'pickup', id: first.ids[0], cityCode: st.city.code });
    if (my !== mapSeq || key !== signature() + st.city.code) return;
    checked = key;
    if (!r.available && ['UNKNOWN_PRODUCT', 'OUT_OF_STOCK', 'BANNED', 'BANNED_FOR_AREA'].includes(r.reason)) {
      st.ozonOff = 'Ozon не везёт часть товаров из корзины. Доступен СДЭК.'; st.ozon = [];
    }
  }
  const cdekPoint = (p) => ({ service: 'cdek', type: p.type, id: p.id, address: p.address, hours: p.hours });
  // Пункт может стоять не в том городе, который искали: город берём у самого пункта.
  function ozonPoint(p) {
    const a = p.address.replace(/^Россия,\s*/, ''), i = p.city ? a.indexOf(p.city + ', ') : -1;
    return { service: 'ozon', type: 'pickup', id: p.id, city: i < 0 ? '' : p.city, address: i < 0 ? a : a.slice(i + p.city.length + 2), hours: p.hours };
  }

  // --- запасной вариант без карты ---
  async function loadList(c, my) {
    st.list = st.cdek.map(cdekPoint); draw();
    try {
      const r = await post('/api/map', { zoom: 12, viewport: { left_bottom: { lat: c.lat - 0.1, long: c.lon - 0.2 }, right_top: { lat: c.lat + 0.1, long: c.lon + 0.2 } } });
      const far = (x) => (x.lat - c.lat) ** 2 + ((x.lon - c.lon) / 2) ** 2;
      st.ozon = r.clusters.sort((a, b) => far(a) - far(b));
      const mapNow = ++mapSeq;
      await checkOzon(mapNow);
      const ids = st.ozon.flatMap((x) => x.ids).slice(0, 150);
      for (let i = 0; i < ids.length && my === loadSeq; i += 50) {
        const pts = (await post('/api/points', { ids: ids.slice(i, i + 50) })).points.filter((p) => p.enabled).map(ozonPoint);
        if (my === loadSeq) { st.list = st.list.concat(pts); draw(); }
      }
    } catch (e) { if (my === loadSeq) { st.note = OZON_DOWN; draw(); } }
  }
  function drawList() {
    if (!st.noMap || st.tab !== 'pickup') return;
    if (!ui.query) {
      ui.query = h('input', { class: 'ccrd-in', type: 'search', placeholder: 'Улица', 'aria-label': 'Улица', oninput: () => { st.query = ui.query.value; drawList(); } });
      ui.rows = h('ul', { class: 'ccrd-rows' });
      ui.list.append(h('div', { class: 'ccrd-mut ccrd-small' }, 'Карта сейчас недоступна. Выберите пункт из списка.'), ui.query, ui.rows);
    }
    const q = st.query.trim().toLowerCase();
    const found = st.list.filter((p) => (st.filter === 'all' || p.service === st.filter) && (!q || p.address.toLowerCase().includes(q)));
    ui.rows.replaceChildren(...found.slice(0, 100).map((p) => h('li', {}, h('button', { type: 'button', onclick: () => pick(p) }, badge(p.service), ' ', p.address))),
      ...(found.length ? [] : [h('li', { class: 'ccrd-mut' }, st.note ? '' : 'Ничего не нашли')]));
  }
  function pin(service, lat, lon, text, on, click, title) {
    const half = text.length * 4 + 12, up = service === 'ozon';
    const mark = new window.ymaps.Placemark([lat, lon], { service, text, on: !!on, hintContent: title }, {
      iconLayout: pinLayout, zIndex: on ? 1000 : 650,
      iconShape: { type: 'Rectangle', coordinates: [[-half, up ? -28 : 0], [half, up ? 0 : 28]] },
    });
    mark.events.add('click', click);
    map.geoObjects.add(mark);
  }
  function drawPins() {
    if (!map || !pinLayout) return;
    map.geoObjects.removeAll();
    if (st.tab !== 'pickup') return;
    const d = st.draft, z = Math.round(map.getZoom()), [lo, hi] = map.getBounds();
    const inside = (p) => p.lat >= lo[0] && p.lat <= hi[0] && p.lon >= lo[1] && p.lon <= hi[1];
    // Соседние метки собираем по сетке экрана, иначе в большом городе они налезают друг на друга.
    const cells = (list, w, hgt) => {
      const m = new Map();
      for (const p of list) {
        const xy = pixel(p.lat, p.lon, z), key = z >= 17 ? m.size : `${Math.floor(xy.x / w)}:${Math.floor(xy.y / hgt)}`;
        if (!m.has(key)) m.set(key, []);
        m.get(key).push(p);
      }
      return [...m.values()];
    };
    const mid = (g, k) => g.reduce((a, x) => a + x[k], 0) / g.length;
    if (st.filter !== 'cdek') {
      const cl = cells(st.ozon.filter(inside), 120, 90).map((g) => (g.length === 1 ? g[0] : {
        lat: mid(g, 'lat'), lon: mid(g, 'lon'), ids: g.flatMap((x) => x.ids), count: g.reduce((a, x) => a + x.count, 0), same_building: false,
      }));
      for (const c of cl) {
        const one = c.count <= 1 || c.same_building;
        const on = d && d.service === 'ozon' && c.ids.includes(d.id);
        pin('ozon', c.lat, c.lon, one ? 'Ozon' : `Ozon ${c.count}`, on, async () => {
          if (!one && z < 18) return zoomTo(c.lat, c.lon);
          const my = ++pickSeq;
          try {
            const p = (await post('/api/points', { ids: c.ids.slice(0, 50) })).points.find((x) => x.enabled);
            if (my !== pickSeq) return;
            if (p) pick(ozonPoint(p));
            else { st.note = 'Этот пункт сейчас не принимает заказы'; draw(); }
          } catch (e) { if (my === pickSeq) { st.note = 'Не удалось загрузить пункт, нажмите ещё раз'; draw(); } }
        }, one ? 'Ozon, пункт выдачи' : `Ozon, пунктов: ${c.count}`);
      }
    }
    if (st.filter !== 'ozon') {
      for (const g of cells(st.cdek.filter(inside), 120, 90)) {
        const p = g[0], on = d && d.service === 'cdek' && g.some((x) => x.id === d.id);
        const one = g.length === 1;
        const lat = one ? p.lat : mid(g, 'lat'), lon = one ? p.lon : mid(g, 'lon');
        pin('cdek', lat, lon, one ? 'СДЭК' : `СДЭК ${g.length}`, on,
          () => (one ? pick(cdekPoint(p)) : zoomTo(lat, lon)),
          one ? `СДЭК, ${TYPES[p.type].toLowerCase()}: ${p.address}` : `СДЭК, пунктов: ${g.length}`);
      }
    }
  }

  const CSS = `.ccrd,.ccrd-panel{--ink:#0a0a0a;--mut:#666;--line:#ddd;--oz:#005bff;--cd:#18783a;color:var(--ink);font-size:16px;line-height:1.4;text-align:left}
.ccrd *,.ccrd-panel *{box-sizing:border-box}.ccrd button,.ccrd input,.ccrd-panel button{font:inherit;color:inherit;margin:0}
.ccrd button,.ccrd-panel button{background:none;border:0;padding:0;cursor:pointer}
.ccrd :focus-visible,.ccrd-panel :focus-visible{outline:2px solid var(--oz);outline-offset:2px}
.ccrd-title{font-size:20px;font-weight:600;margin:0 0 12px}.ccrd-b{font-weight:700}.ccrd-b_ozon{color:var(--oz)}.ccrd-b_cdek{color:var(--cd)}.ccrd-mut{color:var(--mut)}.ccrd-small{font-size:14px;margin-top:8px}
.ccrd-row{display:flex;justify-content:space-between;align-items:center;gap:16px}.ccrd-err{color:#b3261e;font-size:14px;margin:6px 0}
.ccrd .ccrd-btn,.ccrd-panel .ccrd-btn{display:block;width:100%;min-height:52px;padding:12px 20px;border-radius:10px;background:#000;color:#fff;font-weight:600;text-align:center}
.ccrd .ccrd-btn:disabled{background:#e4e4e2;color:#666;cursor:default}.ccrd .ccrd-btn:not(:disabled):hover,.ccrd-panel .ccrd-btn:hover{background:#eb8f70;color:#0a0a0a}
.ccrd-panel .ccrd-link{text-decoration:underline;text-underline-offset:3px;min-height:32px}.ccrd-card{border:2px solid #333;border-radius:10px;padding:14px 16px;background:#fff}
.ccrd-addr{font-weight:600;margin:6px 0;overflow-wrap:anywhere}.ccrd-native{position:absolute!important;width:1px!important;height:1px!important;overflow:hidden;clip-path:inset(50%)}
.ccrd{border:0;padding:0;border-radius:16px;width:min(1000px,calc(100vw - 48px));height:min(720px,calc(100dvh - 48px));max-width:none;max-height:none;margin:auto;overflow:hidden;background:#fff}
.ccrd[open]{display:flex;flex-direction:column}.ccrd::backdrop{background:#0009}.ccrd-head{padding:16px 20px;border-bottom:1px solid var(--line)}.ccrd h2{margin:0;font-size:22px;font-weight:600}
.ccrd .ccrd-x{font-size:30px;line-height:1;width:44px;height:44px}.ccrd-bar{display:flex;flex-wrap:wrap;gap:10px;margin-top:8px}.ccrd-city{position:relative;flex:1 1 220px}
.ccrd .ccrd-in{width:100%;height:44px;padding:0 14px;border:1px solid #999;border-radius:10px;background:#fff;font-size:16px}
.ccrd-cities{position:absolute;z-index:1200;top:48px;left:0;right:0;margin:0;padding:6px;list-style:none;background:#fff;border:1px solid var(--line);border-radius:10px;box-shadow:0 8px 24px #0002;max-height:280px;overflow:auto}
.ccrd-cities li{padding:0}.ccrd-cities .ccrd-mut,.ccrd-cities button{padding:10px;width:100%;text-align:left;border-radius:6px}.ccrd-cities button:hover{background:#f3f3f1}
.ccrd-seg{display:flex;gap:4px;padding:4px;background:#f3f3f1;border-radius:10px}.ccrd .ccrd-chip{min-height:36px;padding:0 14px;border-radius:7px}.ccrd .ccrd-chip[aria-pressed=true]{background:#fff;box-shadow:0 1px 3px #0003;font-weight:600}
.ccrd-body{flex:1;min-height:0;display:flex}.ccrd-view{position:relative;flex:1;min-width:0}.ccrd-map{position:absolute;inset:0;z-index:0}
.ccrd-note{position:absolute;z-index:1;left:12px;right:64px;top:12px;padding:10px 14px;border-radius:10px;background:#fff;box-shadow:0 2px 10px #0003;font-size:14px}
.ccrd-list{position:absolute;inset:0;z-index:0;display:flex;flex-direction:column;gap:8px;padding:16px;background:#fff}.ccrd-rows{flex:1;min-height:0;overflow:auto;margin:0;padding:0;list-style:none}.ccrd-rows li{padding:0}.ccrd .ccrd-rows button{width:100%;padding:12px 4px;text-align:left;border-bottom:1px solid var(--line)}
.ccrd-side{width:300px;padding:20px;border-left:1px solid var(--line);overflow:auto}.ccrd-side:empty{display:none}.ccrd-sum{margin:16px 0}.ccrd-courier{flex:1;padding:24px 20px}.ccrd-courier form{max-width:460px;margin:auto}.ccrd-courier label{display:block;margin:16px 0 6px}
.ccrd-pin{position:absolute;transform:translate(-50%,-50%);padding:5px 9px;border-radius:14px;border:2px solid #fff;color:#fff;font:700 12px/1.2 Arial,sans-serif;white-space:nowrap;box-shadow:0 1px 5px #0006}.ccrd-pin_ozon{background:var(--oz);transform:translate(-50%,-100%)}.ccrd-pin_cdek{background:var(--cd);transform:translate(-50%,0)}.ccrd-pin_on{background:#000}
@media(max-width:700px){.ccrd{width:100vw;height:100dvh;border-radius:0}.ccrd-head{padding:8px 14px 12px}.ccrd-body{flex-direction:column}.ccrd-side{width:auto;border-left:0;border-top:1px solid var(--line);padding:14px}.ccrd-sum{margin:8px 0}}`;

  // --- подключение ---
  function init() {
    const wrap = document.querySelector('.t706 .t-radio__wrapper-delivery');
    if (!wrap || !window.tcart__updateDelivery) return false;
    if (!inputOf('ozon') || !inputOf('cdek')) {
      console.warn('[ccr-delivery] в поле доставки ST100 нет вариантов', cfg.variants, '— модуль не включён');
      return true;
    }
    restore();
    document.head.append(h('style', {}, CSS));
    panel = h('div', { class: 'ccrd-panel' });
    const ref = document.querySelector('.t706 .t-name, .t706__cartwin-heading');
    if (ref) panel.style.fontFamily = getComputedStyle(ref).fontFamily;
    wrap.before(panel);
    for (const s of services()) {
      const i = inputOf(s), box = i.closest('label') || i;
      i.tabIndex = -1; box.classList.add('ccrd-native'); box.setAttribute('aria-hidden', 'true');
    }
    const process = window.tcart__processDelivery;
    if (process) {
      window.tcart__processDelivery = function (input) {
        if (!input || !input.checked) { if (window.tcart) delete window.tcart.delivery; return false; }
        const done = process.apply(this, arguments), s = st.selected;
        if (done && s && window.tcart.delivery) {
          Object.assign(window.tcart.delivery, s.type === 'courier'
            ? { city: s.city, onelineaddress: full(s) }
            : { city: s.city || s.cityName, 'pickup-id': s.id, 'pickup-name': s.service === 'self' ? cfg.variants.self : `${NAMES[s.service]}, пункт ${s.id}`, 'pickup-address': full(s) });
        }
        return done;
      };
    }
    const unblock = window.tcart__unblockSubmitButton;
    if (unblock) window.tcart__unblockSubmitButton = function () { return st.busy ? undefined : unblock.apply(this, arguments); };
    const total = window.tcart__reDrawTotal;
    if (total) {
      window.tcart__reDrawTotal = function () {
        const r = total.apply(this, arguments);
        if (!applying) {
          try {
            const want = st.selected && cartItems().length ? inputOf(st.selected.service) : null;
            if (services().some((s) => inputOf(s).checked !== (inputOf(s) === want))) apply();
            onCartChange(); drawPanel();
          } catch (e) { console.error('[ccr-delivery]', e); }
        }
        return r;
      };
    }
    // Поле доставки в ST100 необязательное: без проверки заказ ушёл бы без способа доставки.
    document.addEventListener('click', (e) => {
      if (!e.target.closest || !e.target.closest('.t706 .t-form__submit button, .t706 .t-form__submit .t-submit')) return;
      if (!cartItems().length || (st.selected && !st.busy)) return;
      e.preventDefault(); e.stopImmediatePropagation();
      if (!st.selected) { st.error = 'Выберите, как доставить заказ'; drawPanel(); }
      panel.scrollIntoView({ block: 'center', behavior: 'smooth' });
    }, true);
    drawPanel();
    if (window.tcart && cartItems().length) { apply(); onCartChange(); }
    return true;
  }
  let tries = 0;
  const timer = setInterval(() => { if (init() || ++tries > 100) clearInterval(timer); }, 200);
})();
