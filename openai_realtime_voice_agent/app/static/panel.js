// What Lola's two pages in Home Assistant share (camera.html and chat_page.html, the tabs of the
// add-on's panel): the way to the add-on through Home Assistant, and making pictures smaller.
// Served by app/cameras.py. Every address is relative, because Home Assistant serves the pages
// under /api/hassio_ingress/<token>/.
"use strict";

const base = new URL("./", location.href.replace(/[?#].*$/, "")).href;   // .../<token>/
const LONGEST = 1568;              // pictures are made this small at most (as the add-on would)
const QUALITY = 0.85;
let renewing = null;               // a session renewal under way

// The panel opens on the tab he used last (camera.html looks at this first thing).
function rememberTab(name) {
  try { localStorage.setItem("lolaTab", name); } catch { /* then it opens on the camera */ }
}

// ---------- Home Assistant's door to these pages ----------
// Home Assistant lets a page through with a session cookie (ingress_session) that its own page
// keeps fresh. In the phone app that can run out while the app sleeps: the Supervisor then says
// "No valid ingress session" and refuses everything (HTTP 401), and the page would retry forever.
// So the page gets a new session itself, the same way Home Assistant's page does.

function refused(response) { return response.status === 401 || response.status === 403; }

function renewSession() {
  if (!renewing) renewing = (async () => {
    try {
      const hass = parent.document.querySelector("home-assistant").hass;
      const reply = await Promise.race([
        hass.callWS({ type: "supervisor/api", endpoint: "/ingress/session", method: "post" }),
        new Promise((_, reject) => setTimeout(() => reject(new Error("timed out")), 10000)),
      ]);
      document.cookie = `ingress_session=${reply.session};path=/api/hassio_ingress/;SameSite=Strict` +
                        (location.protocol === "https:" ? ";Secure" : "");
      return true;
    } catch {
      // Last resort: reload Home Assistant itself, which opens the page with a new session.
      // At most once every 2 minutes, so it can never loop.
      try {
        const last = Number(sessionStorage.getItem("lolaCameraReload")) || 0;
        if (Date.now() - last > 120000) { sessionStorage.setItem("lolaCameraReload", String(Date.now())); top.location.reload(); }
      } catch { /* nothing more to try */ }
      return false;
    }
  })().finally(() => { renewing = null; });
  return renewing;
}

// fetch() for the add-on: if Home Assistant refuses the session, renew it and try once more.
async function call(path, options = {}) {
  let response = await fetch(new URL(path, base), options);
  if (refused(response) && await renewSession()) response = await fetch(new URL(path, base), options);
  return response;
}

// ---------- the line to the add-on ----------
// Keeps a socket open to `path` and gives onMessage everything that comes. A bar (an element
// that's hidden while all is well) says when there's no connection. Returns () => the socket.

function keepConnected(path, bar, { onMessage, onFirst = () => {}, onLost = () => {} }) {
  const lost = "Not connected to Lola's add-on. Trying again…";
  let ws = null;
  const connect = () => {
    const address = new URL(path, base);
    address.protocol = address.protocol === "https:" ? "wss:" : "ws:";
    ws = new WebSocket(address);
    let heard = false;
    // Not onopen: Home Assistant's proxy accepts the socket before it asks the add-on, and drops it a
    // moment later when the session is refused. The add-on's first message says it's really through.
    ws.onmessage = event => {
      if (!heard) {
        heard = true;
        bar.hidden = true;
        bar.textContent = lost;
        onFirst();
      }
      let message;
      try { message = JSON.parse(event.data); } catch { return; }
      onMessage(message);
    };
    ws.onclose = async () => {
      bar.hidden = false;
      onLost();
      // A socket can't say why it was refused, so ask once over plain HTTP.
      if (!document.hidden) {
        try {
          if (refused(await fetch(new URL("status", base), { cache: "no-store" }))) {
            bar.textContent = "Home Assistant's login for this page ran out. Renewing it…";
            await renewSession();
          }
        } catch { /* the add-on or the network is down: just keep trying */ }
      }
      setTimeout(connect, 2000);
    };
  };
  connect();
  return () => ws;
}

// ---------- pictures ----------

async function shrink(file) {
  let picture;
  try {
    picture = await createImageBitmap(file, { imageOrientation: "from-image" });
  } catch {
    picture = await new Promise((resolve, reject) => {
      const img = new Image();
      img.onload = () => resolve(img);
      img.onerror = reject;
      img.src = URL.createObjectURL(file);
    });
  }
  return toJpeg(picture, picture.width, picture.height);
}

function toJpeg(source, width, height) {
  const scale = Math.min(1, LONGEST / Math.max(width, height));
  const canvas = document.createElement("canvas");
  canvas.width = Math.round(width * scale);
  canvas.height = Math.round(height * scale);
  canvas.getContext("2d").drawImage(source, 0, 0, canvas.width, canvas.height);
  return new Promise((resolve, reject) =>
    canvas.toBlob(blob => blob ? resolve(blob) : reject(new Error("no picture")), "image/jpeg", QUALITY));
}
