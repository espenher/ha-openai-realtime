// Her memory, in the room editor's Memory section.
//
//   What she knows   facts by topic, which she sorts her notes into each night
//   Your story       a few sentences per week, older weeks folded into months
//   Sortings         what each sorting added, changed and let go of ("Put back" returns
//                    a fact she let go of); "Sort now" runs one straight away
//   Notes, Diary     what she wrote herself, newest first
// (See the add-on's long_memory.py and memory.py.)
//
// Only she adds to them. Here you can fix the wording of one or delete it. Every change
// is saved right away, separately from "Save room": each sends only that one change
// (PUT /memory with its id), so what she wrote while the editor was open is never undone
// by it. The link at the top opens the chat log: every turn as it was sent to her.
//
// The page calls createMemoryEditor(container) once and load() each time the editor opens.

const DIARY_SHOWN = 30;   // newest diary entries listed (all of them stay in the file)
const SORTINGS_SHOWN = 7;

function el(tag, props = {}, ...children) {
  const e = Object.assign(document.createElement(tag), props);
  e.append(...children);
  return e;
}

function muted(text) {
  const span = el('span', { textContent: text });
  span.style.cssText = 'color: var(--muted); font-size: 12px';
  return span;
}

export function createMemoryEditor(container) {
  let data = { notes: [], diary: [], last_talked: null, long: null };
  let polling = null;

  async function load() {
    try {
      data = await (await fetch('/memory', { cache: 'no-store' })).json();
    } catch (e) {
      container.replaceChildren(el('p', { textContent: `Couldn't load her memory: ${e}` }));
      return;
    }
    build();
    checkSorting();
  }

  const say = text => { const s = container.querySelector('.memStatus'); if (s) s.textContent = text; };

  // change: { kind, id, text } or { kind, id, delete: true } or { kind: 'facts', id, restore: true }.
  // The answer is her memory as it is now; after a delete or put-back the lists are drawn
  // again from it (after an edit they're left alone, so typing elsewhere isn't interrupted).
  async function save(change, redraw = false) {
    say('Saving…');
    try {
      const r = await fetch('/memory', { method: 'PUT', headers: { 'Content-Type': 'application/json' },
                                         body: JSON.stringify(change) });
      if (!r.ok) throw new Error(await r.text() || r.status);
      data = await r.json();
      if (redraw) build();
      say('Saved.');
    } catch (e) {
      say(`Not saved: ${e.message}`);
    }
  }

  const shortDate = stamp => {
    const d = new Date(stamp);
    return isNaN(d) ? '' : d.toLocaleString(undefined, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
  };
  const dayOnly = stamp => {
    const d = new Date(stamp);
    return isNaN(d) ? '' : d.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
  };

  // One entry: a label, its text to edit, and ✕ to delete it. key: its id (or week/month).
  function entry(kind, key, text, label) {
    const box = el('div', { className: 'act' });
    const area = el('textarea', { value: text, rows: Math.min(8, Math.ceil(text.length / 38) || 1) });
    area.onchange = () => {
      if (!area.value.trim()) return;   // emptying it doesn't delete it; ✕ does
      save({ kind, id: key, text: area.value.trim() });
    };
    const remove = el('button', { textContent: '✕', className: 'x danger', title: 'Delete' });
    remove.onclick = () => save({ kind, id: key, delete: true }, true);
    const top = el('div', { className: 'row' }, muted(label), remove);
    top.firstChild.style.flex = '1';
    box.append(top, area);
    return box;
  }

  function list() {
    const items = el('div');
    items.style.cssText = 'display: flex; flex-direction: column; gap: 6px; margin-top: 6px';
    return items;
  }

  function section(title, ...children) {
    const details = el('details', {}, el('summary', { textContent: title }));
    details.querySelector('summary').style.cssText = 'cursor: pointer; color: var(--muted); font-size: 12px';
    details.append(...children);
    return details;
  }

  function notesSection(title, kind, entries, stampOf, limit) {
    const items = list();
    for (const item of entries.slice(-limit).reverse())   // newest first
      items.append(entry(kind, item.id, item.text, shortDate(stampOf(item))));
    if (!entries.length) items.append(el('p', { textContent: 'Nothing yet.' }));
    return section(`${title} (${entries.length})`, items);
  }

  function knowsSection(long) {
    const items = list();
    const groups = new Map(long.topics.map(t => [t, []]));
    for (const fact of long.facts) {
      const topic = fact.topic || 'Other';
      if (!groups.has(topic)) groups.set(topic, []);
      groups.get(topic).push(fact);
    }
    for (const [topic, facts] of groups) {
      if (!facts.length) continue;
      const head = el('div', { textContent: topic });
      head.style.cssText = 'font-weight: 600; font-size: 13px; margin-top: 6px';
      items.append(head);
      for (const fact of facts)
        items.append(entry('facts', fact.id, fact.text, `since ${dayOnly(fact.since)}`));
    }
    if (!long.facts.length) items.append(el('p', { textContent: 'Nothing yet: she hasn\'t sorted her notes.' }));
    const size = muted(`${long.facts_size} of ${long.facts_limit} characters (she makes room when it's full)`);
    return section(`What she knows (${long.facts.length})`, size, items);
  }

  function storySection(long) {
    const items = list();
    const months = [...long.months].sort((a, b) => b.month.localeCompare(a.month));
    const weeks = [...long.weeks].sort((a, b) => b.start.localeCompare(a.start));
    for (const week of weeks) items.append(entry('weeks', week.start, week.text, `Week of ${dayOnly(week.start)}`));
    for (const month of months) {
      const label = new Date(`${month.month}-01T12:00`).toLocaleDateString(undefined, { month: 'long', year: 'numeric' });
      items.append(entry('months', month.month, month.text, label));
    }
    if (!weeks.length && !months.length) items.append(el('p', { textContent: 'Nothing yet.' }));
    const count = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;
    return section(`Your story (${count(weeks.length, 'week')}, ${count(months.length, 'month')})`, items);
  }

  function sortingsSection(long) {
    const items = list();
    for (const night of [...long.nights].reverse().slice(0, SORTINGS_SHOWN)) {
      const counts = `${night.added.length} added, ${night.changed.length} changed, ${night.dropped.length} let go`;
      const box = el('div', { className: 'act' }, muted(`${shortDate(night.at)} · ${night.why} · ${counts}`));
      const line = (text, button) => {
        const row = el('div', { className: 'row' }, el('span', { textContent: text }));
        row.firstChild.style.cssText = 'flex: 1; font-size: 13px';
        if (button) row.append(button);
        return row;
      };
      for (const f of night.added) box.append(line(`+ ${f.topic}: ${f.text}`));
      for (const c of night.changed) box.append(line(`~ ${c.before} → ${c.after}`));
      for (const f of night.dropped) {
        const back = el('button', { textContent: 'Put back', title: 'She knows this again' });
        back.onclick = () => save({ kind: 'facts', id: f.id, restore: true }, true);
        box.append(line(`− ${f.topic}: ${f.text}${f.why ? ` (${f.why})` : ''}`, back));
      }
      items.append(box);
    }
    if (!long.nights.length) items.append(el('p', { textContent: 'No sortings yet.' }));
    const sortNow = el('button', { textContent: 'Sort now', title: 'She sorts what she wrote since the last sorting' });
    sortNow.className = 'sortNow';
    sortNow.onclick = startSorting;
    const status = el('span', { className: 'sortStatus' });
    status.style.cssText = 'color: var(--muted); font-size: 12px; flex: 1';
    const last = long.sorted_until ? `Sorted up to ${shortDate(long.sorted_until)}.` : 'Not sorted yet.';
    return section(`Sortings (${long.nights.length})`, el('div', { className: 'row' }, status, sortNow),
                   muted(last), items);
  }

  // ----- "Sort now" (POST /memory/sort), and how it's going (GET /memory/sort) -----

  function showSorting(s) {
    const status = container.querySelector('.sortStatus');
    const button = container.querySelector('.sortNow');
    if (button) button.disabled = !!s.running;
    if (!status) return;
    if (s.running) status.textContent = `Sorting… part ${Math.min(s.done + 1, s.parts || 1)} of ${s.parts || 1}`;
    else if (s.error) status.textContent = `The last sorting stopped: ${s.error}`;
    else if (s.finished) status.textContent = `Done: ${s.added} added, ${s.changed} changed, ${s.dropped} let go.`;
    else status.textContent = '';
  }

  async function checkSorting() {
    let s;
    try {
      s = await (await fetch('/memory/sort', { cache: 'no-store' })).json();
    } catch {
      return;
    }
    showSorting(s);
    clearTimeout(polling);
    if (s.running) polling = setTimeout(async () => {
      const before = s;
      await checkSorting();
      if (before.running && !container.querySelector('.sortNow')?.disabled) load();   // finished: show it
    }, 3000);
  }

  async function startSorting() {
    try {
      const r = await fetch('/memory/sort', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
      showSorting(await r.json());
    } catch (e) {
      say(`Couldn't start sorting: ${e.message}`);
    }
    checkSorting();
  }

  function build() {
    const last = data.last_talked ? `Last talked: ${shortDate(data.last_talked)}.` : 'She hasn\'t talked with you yet.';
    const link = el('a', { href: '/chat', target: '_blank', textContent: 'Open the chat log ↗' });
    link.style.color = 'var(--accent)';
    const long = data.long || { facts: [], weeks: [], months: [], nights: [], topics: [], facts_size: 0, facts_limit: 0 };
    container.replaceChildren(
      el('div', { className: 'row' }, link),
      el('p', { textContent: last }),
      knowsSection(long),
      storySection(long),
      sortingsSection(long),
      notesSection('Notes', 'notes', data.notes, n => n.made, Infinity),
      notesSection('Diary', 'diary', data.diary, d => d.at, DIARY_SHOWN),
      el('p', { className: 'memStatus' }),
    );
  }

  return { load };
}
