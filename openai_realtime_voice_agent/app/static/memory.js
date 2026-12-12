// Her memory, in the room editor's Memory section: the notes she keeps and her diary.
//
// Only she adds to them (with [remember: ...] in her replies, and a diary entry when a
// conversation ends; see the add-on's memory.py). Here you can fix the wording of one
// or delete it. Every change is saved right away, separately from "Save room": each
// sends only that one change (PUT /memory with its id), so notes she wrote while the
// editor was open are never undone by it. The link at the top opens the chat log:
// every turn as it was sent to her.
//
// The page calls createMemoryEditor(container) once and load() each time the editor opens.

const DIARY_SHOWN = 30;   // newest diary entries listed (all of them stay in the file)

function el(tag, props = {}, ...children) {
  const e = Object.assign(document.createElement(tag), props);
  e.append(...children);
  return e;
}

export function createMemoryEditor(container) {
  let data = { notes: [], diary: [], last_talked: null };

  async function load() {
    try {
      data = await (await fetch('/memory', { cache: 'no-store' })).json();
    } catch (e) {
      container.replaceChildren(el('p', { textContent: `Couldn't load her memory: ${e}` }));
      return;
    }
    build();
  }

  // change: { kind: 'notes' or 'diary', id, text } or { kind, id, delete: true }.
  // The answer is her memory as it is now; after a delete the lists are drawn again
  // from it (after an edit they're left alone, so typing elsewhere isn't interrupted).
  async function save(change, redraw = false) {
    const say = text => { container.querySelector('.memStatus').textContent = text; };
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

  // One note or diary entry: its date, its text to edit, and ✕ to delete it.
  function entry(kind, item, stamp) {
    const box = el('div', { className: 'act' });
    const text = el('textarea', { value: item.text, rows: Math.min(6, Math.ceil(item.text.length / 38) || 1) });
    text.onchange = () => {
      if (!text.value.trim()) return;   // emptying it doesn't delete it; ✕ does
      save({ kind, id: item.id, text: text.value.trim() });
    };
    const remove = el('button', { textContent: '✕', className: 'x danger', title: 'Delete' });
    remove.onclick = () => save({ kind, id: item.id, delete: true }, true);
    const date = el('span', { textContent: shortDate(stamp) });
    date.style.cssText = 'color: var(--muted); font-size: 12px; flex: 1';
    box.append(el('div', { className: 'row' }, date, remove), text);
    return box;
  }

  function section(title, kind, list, stampOf, limit) {
    const shown = list.slice(-limit).reverse();   // newest first
    const details = el('details', {}, el('summary', { textContent: `${title} (${list.length})` }));
    details.querySelector('summary').style.cssText = 'cursor: pointer; color: var(--muted); font-size: 12px';
    const items = el('div');
    items.style.cssText = 'display: flex; flex-direction: column; gap: 6px; margin-top: 6px';
    for (const item of shown) items.append(entry(kind, item, stampOf(item)));
    if (!shown.length) items.append(el('p', { textContent: 'Nothing yet.' }));
    details.append(items);
    return details;
  }

  function build() {
    const last = data.last_talked ? `Last talked: ${shortDate(data.last_talked)}.` : 'She hasn\'t talked with you yet.';
    const link = el('a', { href: '/chat', target: '_blank', textContent: 'Open the chat log ↗' });
    link.style.color = 'var(--accent)';
    container.replaceChildren(
      el('div', { className: 'row' }, link),
      el('p', { textContent: last }),
      section('Notes', 'notes', data.notes, n => n.made, Infinity),
      section('Diary', 'diary', data.diary, d => d.at, DIARY_SHOWN),
      el('p', { className: 'memStatus' }),
    );
  }

  return { load };
}
