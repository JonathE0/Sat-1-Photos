// The watchlist page: reads data/watchlist.json (written by
// `python -m cts1_gallery watch`, format in docs/DATA.md) and lists each
// event by its next pass that hasn't happened yet. Every time and age is
// worked out against the visitor's clock, so a list made an hour ago still
// drops the passes that are over. Each event is one compact row, a button
// that opens the rest: in place, or from 1680 px wide in a panel beside the
// list (watchlist.css). Maps are drawn only for open rows.
(() => {
  'use strict';

  const DATA_URL = '../data/watchlist.json';
  const ORBIT_URL = '../globe/index.html';
  const TZ = 'Etc/GMT+6'; // Calgary: Alberta Time, UTC-6 all year (assets/calgary-clock.js says why it's fixed)
  const STALE_HOURS = 3; // the list is rebuilt about once an hour

  const CATEGORIES = {
    storm: ['Storm', 'Storms'],
    wildfire: ['Wildfire', 'Wildfires'],
    volcano: ['Volcano', 'Volcanoes'],
    flood: ['Flood', 'Floods'],
    dust: ['Dust and haze', 'Dust and haze'],
    ice: ['Sea and lake ice', 'Ice'],
    water: ['Water colour', 'Water colour'],
    snow: ['Snow', 'Snow'],
    manmade: ['Made by people', 'Made by people'],
    aurora: ['Aurora', 'Aurora'],
  };

  const $ = (id) => document.getElementById(id);
  const el = (tag, props = {}, ...kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(props)) {
      if (v == null || v === false) continue;
      if (k === 'class') n.className = v;
      else if (k === 'text') n.textContent = v;
      else n.setAttribute(k, v === true ? '' : v);
    }
    for (const kid of kids.flat()) if (kid != null && kid !== false) n.append(kid);
    return n;
  };
  const small = (text, cls = '') => el('span', { class: `small ${cls}`.trim(), text });
  const announce = (text) => { $('announce').textContent = text; };

  // Only ?motion=reduced stills the page, as across the site: it keeps its motion whatever the
  // system asks (watchlist.css .motion-reduced).
  const stillMotion = new URLSearchParams(location.search).get('motion') === 'reduced';
  if (stillMotion) document.documentElement.classList.add('motion-reduced');

  // -- formatting -----------------------------------------------------------

  const calgaryFmt = new Intl.DateTimeFormat('en-US', { timeZone: TZ, weekday: 'short', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
  const weekdayFmt = new Intl.DateTimeFormat('en-GB', { timeZone: TZ, weekday: 'short', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
  const utcFmt = new Intl.DateTimeFormat('en-US', { timeZone: 'UTC', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
  const calgary = (ms) => `${calgaryFmt.format(ms)} Calgary time`; // "Sat, Oct 31, 02:33 Calgary time"
  const utc = (ms) => `${utcFmt.format(ms)} UTC`; // "Oct 31, 08:33 UTC"
  // a narrow space between the thousands, as in assets/format.js: a comma is a decimal point across much of Europe
  const num = (x, digits = 0) => x.toLocaleString('en-GB', { maximumFractionDigits: digits, minimumFractionDigits: digits }).replace(/,/g, ' ');

  function span(ms) {
    const m = Math.round(Math.abs(ms) / 60000);
    if (m < 1) return 'under a minute';
    if (m < 60) return `${m} min`;
    if (m < 48 * 60) {
      const h = Math.floor(m / 60), r = m % 60;
      return r ? `${h} h ${r} min` : `${h} h`;
    }
    const d = Math.floor(m / 1440), h = Math.round((m % 1440) / 60);
    return h ? `${d} days ${h} h` : `${d} days`;
  }
  const fromNow = (ms, now) => (ms >= now ? `in ${span(ms - now)}` : `${span(now - ms)} ago`);
  // "in 5 h 12 min" that keeps itself current (see tick); with a window,
  // "happening now" while the window is open and "passed 3 min ago" once it shuts.
  function relative(ms, now, from, to) {
    const s = el('span', { 'data-at': ms, 'data-from': from, 'data-to': to });
    s.textContent = relText(s, now);
    return s;
  }
  function relText(s, now) {
    const from = Number(s.dataset.from), to = Number(s.dataset.to), at = Number(s.dataset.at);
    if (from && now >= from && now <= to) return 'happening now';
    return to && now > to ? `passed ${span(now - at)} ago` : fromNow(at, now);
  }

  function duration(s) {
    const m = Math.floor(s / 60), r = Math.round(s % 60);
    return m ? (r ? `${m} min ${r} s` : `${m} min`) : `${r} s`;
  }

  const place = (lat, lon) =>
    `${num(Math.abs(lat), 3)}° ${lat >= 0 ? 'N' : 'S'}, ${num(Math.abs(lon), 3)}° ${lon >= 0 ? 'E' : 'W'}`;

  function days(age) {
    const d = Math.round(age);
    return age < 1 ? 'under a day' : d === 1 ? 'a day' : `${d} days`;
  }

  function groundLight(o, kind) {
    const e = o.sun_elevation_deg;
    if (kind === 'dark') return `Night, sun ${num(-e)}° below the horizon`;
    return e >= 15 ? `Daylight, sun ${num(e)}° up` : `Low sun, ${num(e)}° up`;
  }
  const shortLight = (o, kind) => (kind === 'dark' ? `Night, sun ${num(-o.sun_elevation_deg)}° below` : groundLight(o, kind));

  const satelliteLight = {
    sunlit: 'Satellite in sunlight',
    terminator: "Satellite at the edge of the Earth's shadow",
    shadow: "Satellite in the Earth's shadow",
  };

  const accuracyNote = {
    good: 'Times good to a few seconds.',
    fair: 'Times may be off by tens of seconds.',
    rough: 'Times may be off by a minute or more: look again once newer elements arrive.',
  };

  // -- data -----------------------------------------------------------------

  let data = null;
  let filter = 'all';
  try { filter = sessionStorage.getItem('watchlist-filter') || 'all'; } catch { /* storage blocked */ }

  // What render() reads from the top of the file; a list without it can't be shown.
  const readable = (d) => d != null && typeof d === 'object' && d.window != null && Array.isArray(d.events) && Array.isArray(d.sources)
    && [d.generated_at, d.tle_epoch, d.window.from, d.window.to].every((s) => !Number.isNaN(Date.parse(s)));

  // The time window ("From ... To ..."): Calgary time, as everything else on the page.
  // A pass is listed when its closest moment falls inside it; an end left empty is open.
  const CALGARY_MS = 6 * 3600e3; // Calgary is UTC-6 all year
  const toInput = (ms) => new Date(ms - CALGARY_MS).toISOString().slice(0, 16); // "2026-11-26T08:30"
  const fromInput = (v) => { const ms = v ? Date.parse(`${v}:00-06:00`) : NaN; return Number.isNaN(ms) ? null : ms; };
  const range = { from: null, to: null };
  try {
    const saved = JSON.parse(sessionStorage.getItem('watchlist-range') || 'null');
    if (saved) { range.from = Number.isFinite(saved.from) ? saved.from : null; range.to = Number.isFinite(saved.to) ? saved.to : null; }
  } catch { /* storage blocked or unreadable */ }
  const ranged = () => range.from != null || range.to != null;
  // the end is the whole minute it names
  const inRange = (o) => { const t = Date.parse(o.closest_at); return (range.from == null || t >= range.from) && (range.to == null || t <= range.to + 59999); };
  const rangeText = () => {
    if (range.from != null && range.to != null) return `between ${calgary(range.from)} and ${calgary(range.to)}`;
    return range.from != null ? `from ${calgary(range.from)} on` : `up to ${calgary(range.to)}`;
  };

  function setupRange() {
    const from = $('when-from'), to = $('when-to');
    from.min = to.min = toInput(Date.parse(data.window.from));
    from.max = to.max = toInput(Date.parse(data.window.to));
    from.value = range.from != null ? toInput(range.from) : '';
    to.value = range.to != null ? toInput(range.to) : '';
    $('when').hidden = false;
  }
  function rangeChanged() {
    range.from = fromInput($('when-from').value);
    range.to = fromInput($('when-to').value);
    try { sessionStorage.setItem('watchlist-range', JSON.stringify(range)); } catch { /* storage blocked */ }
    closedByHand = false;
    if (!data) return;
    render();
    announce(`${ranged() ? `Passes ${rangeText()}.` : 'Showing every pass.'} ${shownCounts()}`);
  }
  for (const id of ['when-from', 'when-to']) $(id).addEventListener('change', rangeChanged);
  $('when-clear').addEventListener('click', () => { $('when-from').value = ''; $('when-to').value = ''; rangeChanged(); });

  const leadAtFirst = [...$('lead').childNodes].map((n) => n.cloneNode(true));

  async function load() {
    $('status').textContent = 'Loading the watchlist.';
    $('notes').replaceChildren();
    try {
      const res = await fetch(DATA_URL, { cache: 'no-cache' });
      if (!res.ok) throw new Error(`${res.status}`);
      data = await res.json();
      if (!readable(data)) throw new Error('unexpected shape');
      render(); // a list in a shape it doesn't expect throws here, and gets the same line
    } catch (err) {
      data = null;
      showMissing(err);
      return;
    }
    announce(`Watchlist loaded. ${shownCounts()}`);
  }

  function showMissing(err) {
    $('lead').replaceChildren(...leadAtFirst.map((n) => n.cloneNode(true)));
    $('notes').replaceChildren();
    $('status').classList.remove('ink');
    $('status').textContent = '';
    $('filters').hidden = true;
    $('list').replaceChildren();
    $('later').hidden = true;
    $('pane-hint').hidden = true;
    const box = $('empty');
    box.hidden = false;
    const missing = /^404$/.test(err && err.message);
    const text = missing
      ? "There's no watchlist yet. The site's scheduled update makes one about once an hour."
      : "The watchlist didn't load.";
    box.replaceChildren(text, el('br'), el('button', { class: 'btn', type: 'button', text: 'Try again' }));
    box.querySelector('button').addEventListener('click', load);
    announce(text);
  }

  function shownCounts() {
    const passed = $('list').querySelectorAll('.item.passed').length;
    return `${$('list').children.length - passed} with a pass coming, ${passed ? `${passed} just passed, ` : ''}${$('later-list').children.length} without.`;
  }

  // Each event's passes still to come, the next first.
  function upcoming(event, now) {
    return event.opportunities
      .filter((o) => Date.parse(o.window.to) >= now)
      .sort((a, b) => Date.parse(a.closest_at) - Date.parse(b.closest_at));
  }

  // Once they're all over, the last one, so the row says it has passed rather than that there's no pass.
  function lastPass(event, now) {
    const over = event.opportunities.filter((o) => Date.parse(o.window.to) < now);
    return over.length ? over.reduce((a, b) => (Date.parse(b.closest_at) > Date.parse(a.closest_at) ? b : a)) : null;
  }

  function render() {
    const now = Date.now();
    const windowEnd = Date.parse(data.window.to);
    const generated = Date.parse(data.generated_at);
    const tle = Date.parse(data.tle_epoch);

    $('lead').replaceChildren('Things happening on Earth that ', el('span', { class: 'name', text: 'FrontierSat' }),
      ` will pass over in the next ${span(windowEnd - Date.parse(data.window.from))}, in the right light for a picture.`);
    // One line says how old the list is, and when that's old enough to matter, what that means.
    // On a phone the orbit's date gives way (watchlist.css): each event says how old it is by then.
    const stale = now - generated > STALE_HOURS * 3600e3;
    $('status').replaceChildren('Made ', relative(generated, now), `, at ${utc(generated)}`,
      stale ? ', so newer events and passes are missing.' : '.',
      el('span', { class: 'status-orbit', text: ` Passes worked out from its orbit as published ${utc(tle)}.` }));
    $('status').classList.toggle('ink', stale);

    const notes = [];
    for (const s of data.sources) {
      const why = s.error ? ` (${s.error})` : '';
      if (s.status === 'stale' && s.fetched_at) {
        notes.push(el('p', { class: 'ink', text: `${s.name} couldn't be reached at the last update${why}, so its events are as of ${utc(Date.parse(s.fetched_at))}, ${span(now - Date.parse(s.fetched_at))} ago.` }));
      } else if (s.status === 'down') {
        notes.push(el('p', { class: 'ink', text: `${s.name} couldn't be reached${why}, so its events are missing.` }));
      }
    }
    const tleAge = (now - tle) / 86400e3;
    if (tleAge > 7) {
      notes.push(el('p', { class: 'ink', text: `Its published orbit is ${days(tleAge)} old, so pass times may be off by a minute or more.` }));
    }
    $('notes').replaceChildren(...notes);

    setupRange();
    const { withPasses, without } = split(now);
    shape = signature(withPasses);

    renderFilters(withPasses, without);
    const shown = (x) => filter === 'all' || x.e.category === filter;

    // Redrawing the list mustn't throw keyboard users back to the top of the page.
    const focused = document.activeElement && document.activeElement.closest ? document.activeElement.closest('.item') : null;
    const focusedId = focused ? focused.dataset.id : null;

    const list = withPasses.filter(shown);
    $('list').style.setProperty('--rows', String(Math.ceil(list.length / 2)));
    $('list').replaceChildren(...list.map(({ e, ops, passed }) => item(e, ops, now, passed)));
    syncOpen();
    if (focusedId) {
      const back = [...$('list').children].find((li) => li.dataset.id === focusedId);
      if (back) back.querySelector('.row').focus({ preventScroll: true });
    }

    const empty = $('empty');
    empty.hidden = list.length > 0;
    if (!list.length) {
      if (!data.events.length) {
        empty.textContent = "Nothing on the watchlist right now: none of the feeds lists an open event big enough to see from orbit.";
      } else if (now > windowEnd) {
        empty.textContent = `Every pass on this list is over: it was made ${span(now - generated)} ago and hasn't been rebuilt since.`;
      } else if (range.from != null && range.to != null && range.to < range.from) {
        empty.textContent = 'The end of the time window is before its start.';
      } else if (ranged()) {
        empty.textContent = `No ${filter === 'all' ? 'passes' : CATEGORIES[filter][1].toLowerCase() + ' passes'} ${rangeText()}.`;
      } else if (filter === 'all') {
        empty.textContent = `None of these events has a pass close enough, in the right light, before ${calgary(windowEnd)}.`;
      } else {
        empty.textContent = `No ${CATEGORIES[filter] ? CATEGORIES[filter][1].toLowerCase() : 'events'} with a pass before ${calgary(windowEnd)}.`;
      }
    }

    const later = without.filter(shown);
    $('later').hidden = !later.length;
    $('later-lead').textContent = `Open now, but the satellite doesn't come within ${num(data.max_km)} km of them in the right light before ${calgary(windowEnd)}.`;
    $('later-list').replaceChildren(...later.map(({ e }) => el('li', {},
      el('a', { href: e.sources[0] ? e.sources[0].url : null, text: e.title }),
      small(describe(e)),
    )));

    renderHow();
  }

  // An event whose passes are all over keeps its row, at its last pass, while the list's window is open.
  function split(now) {
    const withPasses = [], without = [];
    const open = now <= Date.parse(data.window.to);
    for (const e of data.events) {
      let ops = upcoming(e, now), passed = false;
      const last = !ops.length && open ? lastPass(e, now) : null;
      if (last) { ops = [last]; passed = true; }
      if (ranged()) {
        ops = ops.filter(inRange); // a window narrows the list: events with no pass in it drop out
        if (!ops.length) continue;
      }
      (ops.length ? withPasses : without).push({ e, ops, passed });
    }
    withPasses.sort((a, b) => Date.parse(a.ops[0].closest_at) - Date.parse(b.ops[0].closest_at));
    return { withPasses, without };
  }

  // Which passes are listed: when one slips into the past, the list is redrawn.
  let shape = '';
  const signature = (withPasses) => withPasses.map(({ e, ops, passed }) => `${e.id}@${ops.length}${passed ? ':passed' : ''}`).join(' ');

  function renderFilters(withPasses, without) {
    const counts = new Map();
    for (const { e } of [...withPasses, ...without]) counts.set(e.category, (counts.get(e.category) || 0) + 1);
    const order = Object.keys(CATEGORIES).filter((c) => counts.has(c));
    if (filter !== 'all' && !counts.has(filter)) filter = 'all';
    const box = $('filters');
    box.hidden = order.length < 2;
    const button = (key, label, n) => {
      const b = el('button', { type: 'button', 'data-filter': key, 'aria-pressed': String(filter === key) }, label, el('span', { class: 'n', text: String(n) }));
      b.addEventListener('click', () => {
        filter = key;
        closedByHand = false;
        try { sessionStorage.setItem('watchlist-filter', key); } catch { /* storage blocked */ }
        render();
        announce(`Showing ${key === 'all' ? 'all events' : label}. ${shownCounts()}`);
        // Picked from far down the list, start the new list at its top.
        if ($('list').getBoundingClientRect().top < box.getBoundingClientRect().bottom) $('list').scrollIntoView({ block: 'start' });
      });
      return b;
    };
    const focusKey = document.activeElement && document.activeElement.dataset ? document.activeElement.dataset.filter : null;
    box.replaceChildren(
      button('all', 'All', withPasses.length + without.length),
      ...order.map((c) => button(c, CATEGORIES[c][1], counts.get(c))),
    );
    if (focusKey) {
      const back = box.querySelector(`[data-filter="${focusKey}"]`) || box.querySelector('button');
      if (back) back.focus({ preventScroll: true });
    }
  }

  // -- which rows are open ----------------------------------------------------
  // In place, as many as you like. Side by side (watchlist.css) the panel
  // holds one, the first to begin with, so the space is never blank.

  const sideBySide = window.matchMedia('(min-width: 1680px)');
  const openIds = new Set();
  let closedByHand = false; // side by side: the visitor closed it, so don't reopen the first

  function syncOpen() {
    const items = [...$('list').children];
    if (sideBySide.matches) {
      const first = items.find((li) => !li.classList.contains('passed')) || items[0]; // the next pass, not one that's over
      const current = items.find((li) => openIds.has(li.dataset.id)) || (closedByHand ? null : first);
      openIds.clear();
      if (current) openIds.add(current.dataset.id);
    }
    for (const li of items) {
      const on = openIds.has(li.dataset.id);
      const was = li.classList.contains('open');
      li.classList.toggle('open', on);
      li.querySelector('.row').setAttribute('aria-expanded', String(on));
      li.querySelector('.detail').hidden = !on;
      if (on && !was) draw(li.querySelector('canvas'));
    }
    $('pane-hint').hidden = !(sideBySide.matches && items.length && !openIds.size);
  }

  function toggle(li) {
    const id = li.dataset.id;
    const opening = !openIds.has(id);
    if (sideBySide.matches) {
      openIds.clear();
      closedByHand = !opening;
    }
    if (opening) openIds.add(id); else openIds.delete(id);
    syncOpen();
    if (opening && !sideBySide.matches) reveal(li);
  }

  // What a row opens grows down from it. The page scrolls only when that would start off the
  // screen, or so near its foot that little of it shows, or when the row's top is under the
  // sticky bars; then in a short glide, to put the row's top just under them. (By hand: a
  // browser makes behavior: 'smooth' a jump when the system asks for less motion.)
  let glide = 0;
  function reveal(li) {
    const row = li.querySelector('.row-line').getBoundingClientRect();
    // the nav, and under it the filter bar where it sticks (as it will once the page has scrolled)
    const filters = $('filters');
    const sticks = !filters.hidden && getComputedStyle(filters).position === 'sticky';
    const bars = document.querySelector('.top').getBoundingClientRect().bottom + (sticks ? filters.offsetHeight : 0);
    const room = window.innerHeight - row.bottom; // what of the opened part can show
    if (row.top >= bars && room >= Math.min(160, window.innerHeight / 4)) return;
    const from = window.scrollY;
    const by = row.top - bars;
    cancelAnimationFrame(glide);
    if (stillMotion) {
      window.scrollTo(0, from + by);
      return;
    }
    const start = performance.now();
    const step = (now) => {
      const t = Math.min(1, (now - start) / 320);
      window.scrollTo(0, from + by * (1 - Math.pow(1 - t, 3)));
      if (t < 1) glide = requestAnimationFrame(step);
    };
    glide = requestAnimationFrame(step);
  }
  // a finger or a wheel takes over from the glide
  for (const type of ['wheel', 'touchstart', 'keydown']) {
    window.addEventListener(type, () => cancelAnimationFrame(glide), { passive: true });
  }

  sideBySide.addEventListener('change', () => {
    closedByHand = false;
    if (data) syncOpen();
    redrawOpen();
  });

  function describe(e) {
    const kind = CATEGORIES[e.category] ? CATEGORIES[e.category][0] : 'Event';
    if (e.category === 'aurora') return `${e.where}.`;
    const where = e.where || (e.lat != null ? (e.moving ? `last reported at ${place(e.lat, e.lon)}` : place(e.lat, e.lon)) : '');
    return where ? `${kind}, ${where}` : kind;
  }

  // -- one event --------------------------------------------------------------

  // A cell of the compact row: its value and a quieter note under it. The
  // hidden commas and stops make the button read as sentences.
  const cell = (name, main, note) => el('span', { class: `cell ${name}` },
    el('span', { class: 'main', text: main }),
    note && el('span', { class: 'vh', text: ', ' }),
    note && (typeof note === 'string' ? small(note) : note),
    el('span', { class: 'vh', text: '. ' }));

  // A better pass to come is always shown; "this is the best" only where there's room.
  function bestNote(next, best, ops) {
    if (best !== next) {
      const what = best.distance_km == null ? `Kp ${num(best.kp, 1)}` : `${num(best.distance_km)} km`;
      return small(`Best: ${what}, ${weekdayFmt.format(Date.parse(best.closest_at))}`);
    }
    return small(ops.length > 1 ? `Best of ${ops.length} passes` : 'Only pass', 'spare');
  }

  // passed: ops is the one pass that's over (split)
  function item(e, ops, now, passed = false) {
    const aurora = e.category === 'aurora';
    const next = ops[0];
    const best = ops.reduce((a, b) => (b.quality > a.quality ? b : a), next);
    const t = Date.parse(next.closest_at);
    const from = Date.parse(next.window.from), to = Date.parse(next.window.to);
    const panelId = `detail-${e.id}`;

    const row = el('button', { class: 'row', type: 'button', 'aria-expanded': 'false', 'aria-controls': panelId },
      el('span', { class: 'icon', 'aria-hidden': 'true' }),
      cell('what', e.title, aurora ? 'Aurora' : describe(e)),
      cell('when', calgary(t), el('span', { class: 'small' }, el('span', { class: 'utc', text: `${utc(t)}, ` }), relative(t, now, from, to))),
      cell('close', aurora ? 'Over the oval' : `${num(next.distance_km)} km away`, passed ? null : bestNote(next, best, ops)),
      cell('light', shortLight(next, e.light)));

    // One link, beside the row where there's room, else first in what opens.
    const orbit = el('a', { class: 'orbit', href: `${ORBIT_URL}#t=${next.closest_at}`, 'aria-label': `Show ${e.title} on the Orbit page, at its ${passed ? 'last' : 'next'} pass` },
      el('span', {}, el('span', { class: 'long', text: 'Show on the ' }), 'Orbit', el('span', { class: 'long', text: ' page' })));

    const meta = el('div', { class: 'meta' }, small(describe(e), aurora ? '' : 'pane-only'));
    const sizeLine = [e.size, e.alert && e.alert !== 'Green' ? `${e.alert} alert from GDACS` : null].filter(Boolean).join('. ');
    if (sizeLine) meta.append(small(sizeLine));
    if (e.updated_at) meta.append(small(`${aurora ? 'NOAA data as of' : 'Last reported'} ${utc(Date.parse(e.updated_at))}`));

    const facts = el('dl', { class: 'facts' });
    const nextLabel = passed ? 'Last pass' : 'Next pass';
    const fact = (label, value, ...notes) => facts.append(
      el('div', { class: label === nextLabel ? 'fact fact-next' : 'fact' }, el('dt', { text: label }), el('dd', {}, value, ...notes)));

    // Where the row above shows all of this, the stylesheet hides it.
    const whenLine = small(`${utc(t)}, `);
    whenLine.append(relative(t, now, from, to));
    fact(nextLabel, calgary(t), whenLine);
    if (aurora) {
      fact('Where', `Over the oval at ${num(Math.abs(next.magnetic_latitude_deg))}° magnetic latitude`,
        small(`${place(next.target.lat, next.target.lon)}, for ${duration((to - from) / 1000)}`));
      fact('Activity', `Kp ${num(next.kp, 1)} forecast for then`, small(`The list waits for Kp ${num(data.rules.aurora_kp, 1)} or more.`));
    } else {
      fact('How close', `${num(next.distance_km)} km from the point below the satellite`,
        small(`${num(next.off_nadir_deg)}° off straight down, within ${num(data.max_km)} km for ${duration((to - from) / 1000)}`));
      if (next.target.projected_h) {
        const h = next.target.projected_h;
        const around = `Around ${place(next.target.lat, next.target.lon)}.`;
        if (next.target.basis === 'forecast') {
          fact('Position', `On its forecast track, ${num(h)} h after the last report`, small(around));
        } else {
          fact('Position', `Where its recent track points, ${num(h)} h after the last report`,
            small(h > 24 ? `${around} That is a long way past the last report: check the source before planning.` : around, h > 24 ? 'ink' : ''));
        }
      }
    }
    if (e.category === 'wildfire') {
      fireAge(e, t, fact);
      fireVisibility(e, next, t, fact);
    }
    fact('Light', groundLight(next, e.light), small(satelliteLight[next.satellite.light] || ''));
    fact('Accuracy', `Orbital elements ${days(next.tle_age_days)} old by then`, small(accuracyNote[next.accuracy] || '', next.accuracy === 'rough' ? 'ink' : ''));
    if (best !== next) {
      const bt = Date.parse(best.closest_at);
      fact('Best pass', calgary(bt), small(passSummary(best, e)));
    }

    const links = el('div', { class: 'links' });
    const seen = new Map();
    for (const s of e.sources) {
      const n = (seen.get(s.name) || 0) + 1;
      seen.set(s.name, n);
      links.append(el('a', { href: s.url, rel: 'noopener', text: n > 1 ? `${s.name}, report ${n}` : s.name }));
    }

    const body = el('div', { class: 'body' }, meta, facts, links);

    if (ops.length > 1) {
      const rest = ops.slice(1);
      body.append(el('div', { class: 'more' },
        el('h3', { text: rest.length === 1 ? 'One more pass' : `${rest.length} more passes` }),
        el('ol', { class: 'passes' }, rest.map((o) => {
          const ot = Date.parse(o.closest_at);
          const line = small(`${utc(ot)}, `);
          line.append(relative(ot, now));
          return el('li', {},
            el('span', { text: calgary(ot) }),
            el('span', { text: passSummary(o, e) }),
            line);
        }))));
    }

    const canvas = el('canvas', { role: 'img', 'aria-label': mapLabel(e, next) });
    const map = el('div', { class: 'map' }, canvas);
    canvas._map = { e, o: next };
    const detail = el('div', { class: 'detail', id: panelId, hidden: true },
      el('h3', { class: 'detail-title pane-only', text: e.title }), map, body);

    const li = el('li', { class: passed ? 'item passed' : 'item', 'data-id': e.id },
      el('div', { class: 'row-line' },
        el('div', { class: 'row-grid' }, el('h2', { class: 'row-h' }, row), orbit)),
      detail);
    row.addEventListener('click', () => toggle(li));
    return li;
  }

  // Whether a fire is likely still burning at the pass: how old it will be then, and how long
  // before the pass anyone last reported it. A listed fire can be out well before it's closed.
  const FIRE_QUIET_MS = 48 * 3600e3;
  function fireAge(e, at, fact) {
    const started = Date.parse(e.started_at);
    if (Number.isNaN(started)) return;
    const reported = Date.parse(e.reported_at);
    const quiet = at - reported > FIRE_QUIET_MS; // false when there's no report time
    const notes = [small(`Started ${utc(started)}.`)];
    if (!Number.isNaN(reported)) {
      const gap = at > reported ? `, ${span(at - reported)} before this pass` : '';
      notes.push(small(`Last reported ${utc(reported)}${gap}.${quiet ? ' It may be out by then: check the source.' : ''}`, quiet ? 'ink' : ''));
    }
    fact('Fire age', at >= started ? `${span(at - started)} old at this pass` : 'Starts after this pass', ...notes);
  }

  // An educated guess at whether a fire would show in the main camera's picture. A pixel covers
  // about 0.72 km, so flames don't; a large smoke plume might. The frame is about 460 by 350 km,
  // and the camera has pointed up to about 20 degrees off straight down, so far passes may miss.
  // Never better than "Possible": no fire has yet been picked out in one of its pictures.
  const PIXEL_KM = 0.72;
  const FRAME_NEAR_KM = 175, FRAME_EDGE_KM = 260;
  function fireVisibility(e, o, at, fact) {
    const quiet = at - Date.parse(e.reported_at) > FIRE_QUIET_MS;
    const old = at - Date.parse(e.started_at) > 14 * 86400e3;
    const big = e.area_ha >= 20000;
    let level = 2; // 0 unlikely, 1 slim, 2 possible
    const why = [];
    if (o.distance_km > FRAME_EDGE_KM) { level = 0; why.push('probably outside the picture'); }
    else if (o.distance_km > FRAME_NEAR_KM) { level -= 1; why.push('may fall off the edge of the picture'); }
    if (quiet) { level = 0; why.push('no recent report, so it may be out'); }
    else if (old) { level -= 1; why.push('burning for over two weeks, so it may be dying down'); }
    if (!big) { level -= 1; why.push(e.area_ha ? 'a small fire for this camera' : 'size not reported'); }
    if (o.sun_elevation_deg < 15) { level -= 1; why.push('low sun'); }
    const notes = [small(why.length ? `${why.join('; ').replace(/^./, (c) => c.toUpperCase())}.` : 'Large, recently reported and well inside the picture.')];
    if (e.area_ha) {
      const km2 = e.area_ha / 100;
      notes.push(small(`Total area burnt ${num(km2)} km², about ${num(km2 / PIXEL_KM ** 2)} pixels; only part burns at once.`));
    }
    notes.push(small('A guess: only smoke would show, not flames, and cloud or haze can hide it.'));
    fact('Seen on camera?', ['Unlikely', 'Slim chance', 'Possible'][Math.max(0, level)], ...notes);
  }

  function passSummary(o, e) {
    const light = e.light === 'dark' ? `sun ${num(-o.sun_elevation_deg)}° below` : `sun ${num(o.sun_elevation_deg)}° up`;
    return o.distance_km == null ? `Kp ${num(o.kp, 1)}, ${light}` : `${num(o.distance_km)} km away, ${light}`;
  }

  function mapLabel(e, o) {
    if (e.category === 'aurora') return `Map: the satellite's ground track across the auroral oval near ${place(o.target.lat, o.target.lon)}.`;
    return `Map: the satellite's ground track passing ${num(o.distance_km)} km from ${e.title} at ${place(o.target.lat, o.target.lon)}.`;
  }

  // -- maps -------------------------------------------------------------------
  // An equirectangular crop of NASA's Blue Marble (Black Marble for night
  // events), the ground track in the team blue and the event as a square.
  // Drawn when a row opens, so the textures only load once one does.

  const textures = {};
  function texture(kind) {
    if (!textures[kind]) {
      const img = new Image();
      img.decoding = 'async';
      img.src = kind === 'dark' ? 'earth-night.jpg' : 'earth-day.jpg';
      textures[kind] = new Promise((resolve) => {
        img.onload = () => resolve(img);
        img.onerror = () => resolve(null);
      });
    }
    return textures[kind];
  }

  function redrawOpen() {
    for (const c of document.querySelectorAll('.item.open canvas')) draw(c);
  }

  async function draw(canvas) {
    const { e, o } = canvas._map;
    const img = await texture(e.light);
    const w = canvas.clientWidth, h = canvas.clientHeight;
    if (!w || !h) return;
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
    const ctx = canvas.getContext('2d');
    ctx.scale(dpr, dpr);
    ctx.fillStyle = '#05070A';
    ctx.fillRect(0, 0, w, h);

    const lat0 = Math.max(-78, Math.min(78, o.target.lat));
    const lon0 = o.target.lon;
    const latSpan = 22;
    const lonSpan = Math.min(360, (latSpan * w) / h / Math.max(Math.cos((lat0 * Math.PI) / 180), 0.2));
    const x = (lon) => ((wrap(lon - lon0) + lonSpan / 2) / lonSpan) * w;
    const y = (lat) => ((lat0 + latSpan / 2 - lat) / latSpan) * h;

    if (img) {
      const worldW = (360 / lonSpan) * w, worldH = (180 / latSpan) * h;
      const left = ((-180 - lon0 + lonSpan / 2) / lonSpan) * w;
      const top = y(90);
      ctx.imageSmoothingQuality = 'high';
      for (const k of [-1, 0, 1]) ctx.drawImage(img, left + k * worldW, top, worldW + 1, worldH); // +1: no seam at 180°
    }

    // the ground track: one 2px line, broken where it wraps round the map
    ctx.strokeStyle = '#3C9DF5';
    ctx.lineWidth = 2;
    ctx.lineJoin = 'round';
    ctx.beginPath();
    let prev = null;
    for (const [la, lo] of o.ground_track) {
      const px = x(lo), py = y(la);
      if (prev && Math.abs(px - prev) < w) ctx.lineTo(px, py); else ctx.moveTo(px, py);
      prev = px;
    }
    ctx.stroke();

    if (e.category !== 'aurora') {
      const px = Math.round(x(o.target.lon)), py = Math.round(y(o.target.lat));
      ctx.lineWidth = 4;
      ctx.strokeStyle = '#05070A';
      ctx.strokeRect(px - 6, py - 6, 12, 12);
      ctx.lineWidth = 2;
      ctx.strokeStyle = '#E6EBF0';
      ctx.strokeRect(px - 6, py - 6, 12, 12);
    }
  }

  const wrap = (d) => ((((d + 180) % 360) + 360) % 360) - 180;

  let resizeTimer = 0;
  window.addEventListener('resize', () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(redrawOpen, 150);
  });

  // The sticky filter bar's height, for what scrolls into view under it (watchlist.css).
  if ('ResizeObserver' in window) {
    new ResizeObserver(() => {
      document.documentElement.style.setProperty('--filters-measured', `${$('filters').offsetHeight}px`);
    }).observe($('filters'));
  }

  // -- the method, from the file's own numbers --------------------------------

  function renderHow() {
    const r = data.rules;
    const aurora = data.aurora;
    const paras = [
      'A scheduled job, with no person or AI in the loop, collects open events from public feeds about once an hour and works out from the satellite\'s published orbit when the ground below it next comes close to each one.',
      `A pass counts when the point directly below FrontierSat comes within ${num(data.max_km)} km of the event. The camera's footprint isn't documented, so that distance is a guess: a lens like the Raspberry Pi camera's would see about 300 km either side of straight down from 500 km up.`,
      `The light has to be right too: for most events the sun at least ${num(r.day_sun_min_deg)}° up where the event is, and for aurora the ground at least ${num(-r.dark_sun_max_deg)}° past sunset. Aurora is listed when NOAA forecasts Kp ${num(r.aurora_kp, 1)} or more, and a pass counts when the satellite crosses the oval in the dark while it lasts.`,
      `Wildfires smaller than ${num(r.min_fire_ha)} hectares and prescribed burns are left out, and so are earthquakes and droughts, which can't be seen from orbit. Storms move: they're placed along their forecast track where GDACS publishes one, or carried on along their recent track for up to a day, and no further.`,
      'Times come from the newest published orbit. The older that is by the time of a pass, the less exact its time: a day or two old is good to a few seconds, a week old can be off by a minute or more.',
    ];
    if (aurora && aurora.max_kp != null && aurora.max_kp < aurora.threshold_kp) {
      paras.splice(3, 0, `No aurora on the list at the moment: NOAA's highest Kp forecast in this window is ${num(aurora.max_kp, 1)}, under the ${num(aurora.threshold_kp, 1)} the list waits for.`);
    }
    $('how').replaceChildren(...paras.map((t) => el('p', { text: t })));
  }

  // Passes slip into the past while the page is open: keep the "in 5 h"
  // times current, and redraw the list only when a pass drops off it.
  function tick() {
    if (!data) return;
    const now = Date.now();
    if (signature(split(now).withPasses) !== shape) { render(); return; }
    for (const s of document.querySelectorAll('[data-at]')) s.textContent = relText(s, now);
  }
  setInterval(tick, 30e3);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) tick(); });

  if (location.protocol === 'file:') {
    $('status').textContent = 'Open this page through a web server (python -m http.server in the site folder); browsers block data files on file:// pages.';
  } else {
    load();
  }
})();
