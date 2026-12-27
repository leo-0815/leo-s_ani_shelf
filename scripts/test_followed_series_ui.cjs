const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.join(__dirname, '..');

function makeNode(id = '') {
  const classes = new Set();
  const attrs = {};
  return {
    id,
    textContent: '',
    innerHTML: '',
    value: '',
    open: false,
    disabled: false,
    dataset: {},
    events: {},
    attrs,
    classList: {
      add: x => classes.add(x),
      remove: x => classes.delete(x),
      toggle: (x, on) => (on === undefined ? (classes.has(x) ? classes.delete(x) : classes.add(x)) : (on ? classes.add(x) : classes.delete(x))),
      contains: x => classes.has(x),
    },
    addEventListener(event, fn) { this.events[event] = fn; },
    setAttribute(name, value) { attrs[name] = String(value); },
    getAttribute(name) { return attrs[name]; },
    focus() { this.focused = true; },
    appendChild(child) { child.parentElement = this; },
    scrollIntoView() {},
    getBoundingClientRect() { return { top: 0, bottom: 30, height: 30 }; },
    querySelectorAll() { return []; },
    close() { this.open = false; },
    showModal() { this.open = true; },
  };
}

(async () => {
  const html = fs.readFileSync(path.join(root, 'web/index.html'), 'utf8');
  const homeCounts = html.slice(html.indexOf('class="home-counts"'), html.indexOf('class="home-section-title"'));
  assert.match(homeCounts, /href="#series\/followed"[^>]*>[\s\S]*追蹤系列/);
  const homeShortcuts = html.slice(html.indexOf('class="home-shortcuts"'), html.indexOf('class="home-releases"'));
  assert.match(homeShortcuts, /href="#series"[^>]*>[\s\S]*系列書架/);
  assert.match(html, /id="seriesFilterAll"[^>]*>全部<\/button>/);
  assert.match(html, /id="seriesFilterFollowed"[^>]*>已追蹤<\/button>/);

  const nodes = new Map();
  const get = id => {
    if (!nodes.has(id)) nodes.set(id, makeNode(id));
    return nodes.get(id);
  };
  const events = {};
  const views = ['home', 'library', 'series', 'upcoming', 'wishlist', 'collection', 'recommendations', 'notifications', 'preferences', 'quality', 'sources'];
  const nav = views.map(view => Object.assign(makeNode(`nav-${view}`), { dataset: { view }, textContent: view }));
  const sections = views.filter(x => !['wishlist', 'collection'].includes(x)).map(x => get(x + 'View'));
  const document = {
    getElementById: get,
    querySelector: s => (s === 'dialog[open]' ? null : get(s.replace(/^#/, ''))),
    querySelectorAll: s => (s === '.nav-item' ? nav : s === '.view-section' ? sections : []),
    addEventListener: (e, f) => { events[e] = f; },
  };
  const location = { hash: '#series/followed' };
  const history = {
    pushState(_a, _b, url) { location.hash = url; },
    replaceState(_a, _b, url) { location.hash = url; },
  };

  let followedData = [
    { publisher_code: 'kadokawa', publisher_name: '台灣角川', series_title: '同名作', series_key: 'same', media_type: 'manga', book_count: 2, volume_count: 2, scheduled_count: 1, is_following: 1, follow_scope: 'future', cover_url: null },
    { publisher_code: 'tongli', publisher_name: '東立出版社', series_title: '同名作', series_key: 'same', media_type: 'manga', book_count: 3, volume_count: 3, scheduled_count: 0, is_following: 1, follow_scope: 'all', cover_url: null },
  ];
  const allCatalog = [
    ...followedData,
    { publisher_code: 'kadokawa', publisher_name: '台灣角川', series_title: '同名作', series_key: 'same', media_type: 'novel', book_count: 1, volume_count: 1, scheduled_count: 0, is_following: 0, follow_scope: '', cover_url: null },
  ];
  const calls = [];
  const fetch = async (url, options = {}) => {
    const method = (options.method || 'GET').toUpperCase();
    calls.push([method, url, options.body ? JSON.parse(options.body) : null]);
    const parsed = new URL(url, 'https://test.invalid');
    if (parsed.pathname === '/api/auth/me') {
      return { status: 200, ok: true, json: async () => ({ authenticated: true, user: { id: 42, display_name: '測試帳號', is_admin: false, content_mode: 'general', general_audience: true, csrf_token: 'csrf' } }) };
    }
    if (parsed.pathname === '/api/publishers') return { status: 200, ok: true, json: async () => ({ items: [] }) };
    if (parsed.pathname === '/api/stats') {
      return { status: 200, ok: true, json: async () => ({ total: 6, scheduled: 1, available: 5, unknown: 0, scheduled_undated: 0, wishlist: 2, followed_series: followedData.length, purchased: 1, purchased_paper: 1, purchased_digital: 0, purchased_series: 1, purchased_spend: 100 }) };
    }
    if (parsed.pathname === '/api/home') {
      return { status: 200, ok: true, json: async () => ({ counts: { wishlist: 2, collection: 1, followed_series: followedData.length }, items: [], date: '2026-10-20' }) };
    }
    if (parsed.pathname === '/api/series' && method === 'GET') {
      const onlyFollowed = parsed.searchParams.get('followed') === '1';
      const offset = Number(parsed.searchParams.get('offset') || 0);
      const limit = Number(parsed.searchParams.get('limit') || 60);
      const source = onlyFollowed ? followedData : allCatalog;
      return { status: 200, ok: true, json: async () => ({ items: source.slice(offset, offset + limit), total: source.length, offset, limit }) };
    }
    if (parsed.pathname === '/api/series/follow' && method === 'POST') {
      const body = JSON.parse(options.body);
      if (body.following === false) {
        followedData = followedData.filter(item => !(item.publisher_code === body.publisher && item.series_title === body.series_title && item.media_type === body.media_type));
      }
      return { status: 200, ok: true, json: async () => ({ ok: true }) };
    }
    throw new Error('Unexpected fetch: ' + method + ' ' + url);
  };

  const ctx = vm.createContext({
    document,
    window: {
      addEventListener: (e, f) => { events[e] = f; },
      scrollTo() {},
      AniShelfGuest: { read: async () => ({ entered: false }) },
      AniShelfGuestUi: { init() {}, offer: async () => {} },
    },
    location,
    history,
    fetch,
    console,
    Intl,
    Date,
    URL,
    URLSearchParams,
    Set,
    Map,
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
  });
  vm.runInContext(fs.readFileSync(path.join(root, 'web/home.js'), 'utf8'), ctx);
  vm.runInContext(fs.readFileSync(path.join(root, 'web/content-filters.js'), 'utf8'), ctx);
  vm.runInContext(fs.readFileSync(path.join(root, 'web/search-navigation.js'), 'utf8'), ctx);
  vm.runInContext(fs.readFileSync(path.join(root, 'web/read-cache.js'), 'utf8'), ctx);
  let source = fs.readFileSync(path.join(root, 'web/app.js'), 'utf8');
  source = source.slice(0, source.lastIndexOf('\nloadAll()'));
  vm.runInContext(source, ctx);

  // 1. Direct entry via Home's #series/followed enters followed tab and renders scopes.
  await ctx.loadAll();
  assert.equal(location.hash, '#series/followed');
  assert.equal(get('seriesFilterFollowed').classList.contains('active'), true);
  assert.equal(get('seriesFilterFollowed').getAttribute('aria-pressed'), 'true');
  assert.equal(get('seriesFilterAll').classList.contains('active'), false);
  assert.equal(get('seriesEmpty').classList.contains('hidden'), true);
  assert.match(get('seriesGrid').innerHTML, /只追蹤新書/);
  assert.match(get('seriesGrid').innerHTML, /所有書籍/);
  assert.match(get('seriesGrid').innerHTML, /停止追蹤/);
  assert.match(get('seriesCount').textContent, /已追蹤 2 個系列/);

  // 2. Normal series entry (#series) switches to All tab without followed=1.
  await ctx.switchView('series');
  assert.equal(location.hash, '#series');
  assert.equal(get('seriesFilterAll').classList.contains('active'), true);
  assert.equal(get('seriesFilterFollowed').classList.contains('active'), false);
  assert.ok(calls.some(([m, u]) => m === 'GET' && u.startsWith('/api/series?') && !u.includes('followed=1')));
  assert.match(get('seriesCount').textContent, /共 3 個系列/);

  // 3. Home -> #series/followed via hashchange; warm home cache first, then stop following and verify home count refreshes.
  await ctx.switchView('home');
  assert.equal(get('homeFollowed').textContent, '2');
  location.hash = '#series/followed';
  await events.hashchange();
  assert.equal(get('seriesFilterFollowed').classList.contains('active'), true);
  await ctx.toggleSeriesFollow(0); // stop kadokawa/same/manga
  assert.equal(followedData.length, 1);
  assert.match(get('seriesCount').textContent, /已追蹤 1 個系列/);
  assert.doesNotMatch(get('seriesGrid').innerHTML, /只追蹤新書/);
  assert.match(get('seriesGrid').innerHTML, /所有書籍/);
  // Returning to home must see refreshed count = 1 (cache invalidated on follow write).
  await ctx.switchView('home');
  assert.equal(get('homeFollowed').textContent, '1');

  // 4. Stopping the last followed series shows empty state with action to switch to All.
  await ctx.switchView('series/followed');
  await ctx.toggleSeriesFollow(0);
  assert.equal(followedData.length, 0);
  assert.equal(get('seriesEmpty').classList.contains('hidden'), false);
  assert.equal(get('seriesEmptyTitle').textContent, '目前沒有已追蹤的系列');
  assert.equal(get('seriesEmptyShowAll').classList.contains('hidden'), false);
  get('seriesEmptyShowAll').events.click();
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(location.hash, '#series');
  assert.equal(get('seriesFilterAll').classList.contains('active'), true);

  // 5. Stopping the only item on page 2 clamps back to page 1 automatically.
  followedData = Array.from({ length: 61 }, (_, i) => ({
    publisher_code: 'kadokawa',
    publisher_name: '台灣角川',
    series_title: `分頁系列 ${i + 1}`,
    series_key: `p${i + 1}`,
    media_type: 'manga',
    book_count: 1,
    volume_count: 1,
    scheduled_count: 0,
    is_following: 1,
    follow_scope: 'future',
    cover_url: null,
  }));
  await ctx.switchView('series/followed');
  vm.runInContext('state.seriesOffset = 60;', ctx);
  await ctx.loadSeries(false);
  assert.equal(get('seriesPageIndicator').textContent, '第 2 / 2 頁');
  await ctx.toggleSeriesFollow(0);
  assert.equal(followedData.length, 60);
  assert.equal(vm.runInContext('state.seriesOffset', ctx), 0);
  assert.equal(get('seriesPageIndicator').textContent, '第 1 / 1 頁');
  assert.match(get('seriesCount').textContent, /已追蹤 60 個系列 · 顯示 1–60/);

  console.log('Followed-series UI routing, toggle, scopes, empty state, stop-follow refresh and page clamp OK');
})().catch(error => {
  console.error(error);
  process.exit(1);
});
