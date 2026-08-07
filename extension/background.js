/* Background service worker: stores the captured session, holds the watch list,
   and every couple of minutes asks Cineplex — from YOUR browser, on YOUR IP,
   with YOUR session — whether any watched show now has seats. On the first
   match it fires a browser notification and stops nagging about that watch.

   Nothing here talks to any server but Cineplex's own API. There is no backend.

   The matching logic (bestBlock etc.) lives in logic.js so it can be tested
   without a browser (test/logic.test.js). */

importScripts("logic.js");

const API = "https://cineplex-ticket-api.cineplexbd.com/api/v1";
const POLL_MINUTES = 2;
const SEAT_LOOKUPS_PER_CYCLE = 40;   // ceiling per poll, to stay gentle

const LOCATIONS = {
  1: "Bashundhara Shopping Mall", 2: "Shimanto Shambhar", 3: "SKS Tower",
  4: "Sony Square", 5: "Military Museum", 6: "Bali Arcade",
  8: "Centrepoint, Uttara", 9: "Shimanto Tower", 10: "Finlay Square"
};
const BOOK_URL = "https://ticket.cineplexbd.com/home";

// ------------------------------------------------------------------ storage
async function get(keys) { return chrome.storage.local.get(keys); }
async function set(obj) { return chrome.storage.local.set(obj); }

async function getWatches() { return (await get("watches")).watches || []; }
async function setWatches(w) { return set({ watches: w }); }

// ------------------------------------------------------------------ session
chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg.type === "session") {
    set({ session: { headers: msg.headers, at: Date.now() }, sessionStale: false });
    chrome.action.setBadgeText({ text: "" });
    return;
  }
  if (msg.type === "getState") {
    (async () => {
      const s = await get(["session", "watches", "sessionStale"]);
      sendResponse({
        locations: LOCATIONS,
        hasSession: !!(s.session && s.session.headers),
        sessionAt: s.session ? s.session.at : null,
        sessionStale: !!s.sessionStale,
        watches: s.watches || []
      });
    })();
    return true;   // async response
  }
  if (msg.type === "addWatch") {
    (async () => {
      const w = await getWatches();
      w.push(Object.assign({
        id: (Date.now().toString(36) + Math.random().toString(36).slice(2, 6)),
        created: Date.now(), fired: false
      }, msg.watch));
      await setWatches(w);
      sendResponse({ ok: true, watches: w });
      poll();   // check immediately, don't wait for the alarm
    })();
    return true;
  }
  if (msg.type === "deleteWatch") {
    (async () => {
      const w = (await getWatches()).filter(x => x.id !== msg.id);
      await setWatches(w);
      sendResponse({ ok: true, watches: w });
    })();
    return true;
  }
});

// ------------------------------------------------------------------ API
async function apiPost(path, body, headers) {
  const r = await fetch(`${API}/${path}`, {
    method: "POST",
    headers,
    body: JSON.stringify(body)
  });
  const text = await r.text();
  let json = null;
  try { json = JSON.parse(text); } catch (e) { /* HTML challenge etc. */ }
  if (!json || json.status === "error") {
    // 401/419/expired session, or Cloudflare — signal the popup to re-auth.
    if (r.status === 401 || r.status === 419 ||
        (json && /unauth|token|expire/i.test(JSON.stringify(json.message || "")))) {
      await set({ sessionStale: true });
      chrome.action.setBadgeText({ text: "!" });
      chrome.action.setBadgeBackgroundColor({ color: "#c0392b" });
    }
    return null;
  }
  return json.data;
}
// asList / asObj / freeSeats / bestBlock / movieMatches / timeOk come from
// logic.js (importScripts above).

// ------------------------------------------------------------------ poll
let polling = false;
async function poll() {
  if (polling) return;
  polling = true;
  try {
    const st = await get(["session", "watches"]);
    const headers = st.session && st.session.headers;
    let watches = st.watches || [];
    const active = watches.filter(w => !w.fired);
    if (!headers || active.length === 0) return;

    let budget = SEAT_LOOKUPS_PER_CYCLE;
    const scheduleCache = {};   // loc -> get-showdate
    const showsCache = {};      // loc|movie|date -> get-shows
    let changed = false;

    for (const w of active) {
      const loc = Number(w.locId);
      if (!(loc in scheduleCache)) {
        scheduleCache[loc] = asList(await apiPost("get-showdate", { location: loc }, headers));
      }
      let days = scheduleCache[loc];
      if (w.date) days = days.filter(d => d.showDate === w.date);
      if (!days.length) continue;

      let hit = null;
      outer:
      for (const day of days) {
        const movies = (day.availableMovies || []).filter(m => movieMatches(w, m.movie_title));
        for (const mv of movies) {
          const key = `${loc}|${mv.movie_id}|${day.showDate}`;
          if (!(key in showsCache)) {
            showsCache[key] = asList(await apiPost("get-shows",
              { location: loc, movieId: mv.movie_id, showDate: day.showDate }, headers));
          }
          for (const screen of showsCache[key]) {
            for (const stime of (screen.showTimes || [])) {
              if (!stime.programId || !timeOk(w, stime.showTime)) continue;
              if (budget <= 0) break outer;
              budget--;
              const seatJson = asObj(await apiPost("get-seat",
                { location: loc, programId: stime.programId }, headers));
              const block = bestBlock(seatJson, Number(w.seats) || 1);
              if (block.length) {
                hit = { movie: mv.movie_title, screen, stime, date: day.showDate, block };
                break outer;
              }
            }
          }
        }
      }

      if (hit) {
        w.fired = true;
        w.firedAt = Date.now();
        changed = true;
        notify(w, hit);
      }
    }
    if (changed) await setWatches(watches);
  } catch (e) {
    console.warn("poll failed", e);
  } finally {
    polling = false;
  }
}

function notify(watch, hit) {
  const where = LOCATIONS[watch.locId] || watch.locId;
  const t = hit.stime.showTime || "";
  chrome.notifications.create("cpw-" + watch.id + "-" + Date.now(), {
    type: "basic",
    iconUrl: "icons/128.png",
    title: "🎟️ Tickets are live — " + hit.movie,
    message: `${where} · ${hit.date} ${t}\n` +
             `${watch.seats} seat(s) free (e.g. ${hit.block.join(", ")}). ` +
             `Click to book on Cineplex now.`,
    priority: 2,
    requireInteraction: true
  });
}

chrome.notifications.onClicked.addListener(() => {
  chrome.tabs.create({ url: BOOK_URL });
});

// ------------------------------------------------------------------ schedule
chrome.runtime.onInstalled.addListener(() => {
  chrome.alarms.create("poll", { periodInMinutes: POLL_MINUTES });
});
chrome.runtime.onStartup.addListener(() => {
  chrome.alarms.create("poll", { periodInMinutes: POLL_MINUTES });
});
chrome.alarms.onAlarm.addListener((a) => { if (a.name === "poll") poll(); });
