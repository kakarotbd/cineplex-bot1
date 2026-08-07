/* Runs in the extension's ISOLATED world on ticket.cineplexbd.com. Its only
   job is to carry the captured headers from the page (which can postMessage but
   can't touch chrome.*) across to the background service worker (which can). */
window.addEventListener("message", (event) => {
  if (event.source !== window) return;
  const d = event.data;
  if (d && d.__cineplexWatch && d.headers) {
    chrome.runtime.sendMessage({ type: "session", headers: d.headers });
  }
});
