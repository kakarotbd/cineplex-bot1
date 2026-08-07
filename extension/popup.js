const $ = id => document.getElementById(id);

function send(msg) {
  return new Promise(res => chrome.runtime.sendMessage(msg, res));
}

function fmtDate(d) {
  if (!d) return "any date";
  try {
    return new Date(d + "T00:00:00").toLocaleDateString(undefined,
      { weekday: "short", day: "numeric", month: "short" });
  } catch (e) { return d; }
}

async function render() {
  const s = await send({ type: "getState" });

  // cinemas
  if (!$("cinema").options.length) {
    for (const id in s.locations) {
      const o = document.createElement("option");
      o.value = id; o.textContent = s.locations[id];
      $("cinema").appendChild(o);
    }
  }

  // session status
  const st = $("status");
  if (s.hasSession && !s.sessionStale) {
    st.className = "status ok";
    st.textContent = "✓ Signed in to Cineplex — watching from your account.";
  } else if (s.sessionStale) {
    st.className = "status warn";
    st.textContent = "⚠ Your Cineplex session expired. Open ticket.cineplexbd.com and log in again.";
  } else {
    st.className = "status warn";
    st.textContent = "⚠ Not linked yet. Open ticket.cineplexbd.com, log in, and it links automatically.";
  }

  // watches
  const list = $("list");
  list.innerHTML = "";
  if (!s.watches.length) {
    list.innerHTML = '<div class="empty">No watches yet. Add one above.</div>';
    return;
  }
  for (const w of s.watches) {
    const div = document.createElement("div");
    div.className = "watch";
    const when = w.timeAfter ? "after " + w.timeAfter : "any time";
    div.innerHTML =
      `<div><div class="w">${s.locations[w.locId] || w.locId} · ${w.seats} seat(s)</div>` +
      `<div class="sub">${w.movie || "any movie"} · ${fmtDate(w.date)} · ${when}</div>` +
      (w.fired ? '<div class="fired">✓ found — you were alerted</div>' : "") +
      `</div>`;
    const btn = document.createElement("button");
    btn.className = "mini"; btn.textContent = "✕";
    btn.onclick = async () => { await send({ type: "deleteWatch", id: w.id }); render(); };
    div.appendChild(btn);
    list.appendChild(div);
  }
}

$("add").onclick = async () => {
  const watch = {
    locId: $("cinema").value,
    movie: $("movie").value.trim(),
    date: $("date").value || null,
    timeAfter: $("time").value ? $("time").value + ":00" : null,
    seats: Number($("seats").value)
  };
  await send({ type: "addWatch", watch });
  $("movie").value = "";
  render();
};

render();
