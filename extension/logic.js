/* Pure matching logic, no chrome.* — loaded by the service worker via
   importScripts() and exercised directly by test/logic.test.js so it can be
   verified without a browser. Keep it free of any extension API. */

function asList(d) { return Array.isArray(d) ? d : []; }
function asObj(d) { return (d && typeof d === "object" && !Array.isArray(d)) ? d : {}; }

function freeSeats(seatJson) {
  const out = [];
  for (const t of ((seatJson && seatJson.seatTypes) || [])) {
    for (const s of (t.seatStatus || [])) {
      if (s.seatStatus === 1) out.push(s);
    }
  }
  return out;
}

// Best block of `count` seats in one row with consecutive columns; returns the
// seat titles (nearest the middle), or [] if no row can seat the group.
function bestBlock(seatJson, count) {
  const seats = freeSeats(seatJson);
  if (seats.length < count) return [];
  const rows = {};
  for (const s of seats) (rows[s.rowPosition] = rows[s.rowPosition] || []).push(s);

  const allRows = ((seatJson && seatJson.seatTypes) || [])
    .flatMap(t => (t.seatStatus || []).map(s => s.rowPosition));
  const midRow = allRows.length ? (Math.min(...allRows) + Math.max(...allRows)) / 2 : 0;

  let best = null, bestScore = Infinity;
  for (const rp in rows) {
    const row = rows[rp].sort((a, b) => a.colPosition - b.colPosition);
    for (let i = 0; i + count <= row.length; i++) {
      const win = row.slice(i, i + count);
      if (win[win.length - 1].colPosition - win[0].colPosition === count - 1) {
        const cols = win.map(s => s.colPosition);
        const midCol = (Math.min(...cols) + Math.max(...cols)) / 2;
        const centre = cols.reduce((a, c) => a + c, 0) / count;
        const score = 2 * Math.abs(Number(rp) - midRow) + Math.abs(centre - midCol);
        if (score < bestScore) { bestScore = score; best = win.map(s => s.seatTitle); }
      }
    }
  }
  return best || [];
}

function movieMatches(watch, title) {
  if (!watch.movie) return true;
  return (title || "").toLowerCase().includes(watch.movie.toLowerCase());
}
function timeOk(watch, showTime) {
  return !watch.timeAfter || (showTime || "") >= watch.timeAfter;
}

// Exposed for Node tests; ignored in the service worker.
if (typeof module !== "undefined" && module.exports) {
  module.exports = { asList, asObj, freeSeats, bestBlock, movieMatches, timeOk };
}
