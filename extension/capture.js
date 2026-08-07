/* Runs in the PAGE's own JS context (manifest world: "MAIN") on
   ticket.cineplexbd.com.

   The Cineplex API needs three headers the site mints after you log in:
   authorization, device-key, appsource. They live only inside the site's own
   runtime — not in a cookie or localStorage a separate page could read. So the
   only honest way to reuse *your* session (no password, no server) is to watch
   the site make its own API calls and copy the headers off them as they fly by.

   We hook fetch and XHR, and whenever the real app calls its API with a full
   set of auth headers, we hand them to the extension via postMessage. That's
   all this does — it reads headers off the site's own requests; it sends
   nothing anywhere and changes no behaviour. */
(function () {
  const API = "cineplex-ticket-api.cineplexbd.com/api/v1";

  function relay(raw) {
    const h = {};
    for (const k in raw) h[k.toLowerCase()] = raw[k];
    if (h["authorization"] && h["device-key"]) {
      window.postMessage({
        __cineplexWatch: true,
        headers: {
          "authorization": h["authorization"],
          "device-key": h["device-key"],
          "appsource": h["appsource"] || "web",
          "content-type": "application/json"
        }
      }, window.location.origin);
    }
  }

  function headersToObj(src) {
    const o = {};
    if (!src) return o;
    if (typeof src.forEach === "function") src.forEach((v, k) => { o[k] = v; });
    else for (const k in src) o[k] = src[k];
    return o;
  }

  const origFetch = window.fetch;
  window.fetch = function (input, init) {
    try {
      const url = typeof input === "string" ? input : (input && input.url) || "";
      if (url.indexOf(API) !== -1) {
        const merged = Object.assign(
          headersToObj(input && input.headers),
          headersToObj(init && init.headers));
        relay(merged);
      }
    } catch (e) { /* never let our hook break the site */ }
    return origFetch.apply(this, arguments);
  };

  const origOpen = XMLHttpRequest.prototype.open;
  const origSet = XMLHttpRequest.prototype.setRequestHeader;
  const origSend = XMLHttpRequest.prototype.send;

  XMLHttpRequest.prototype.open = function (method, url) {
    this.__cpwUrl = url; this.__cpwHeaders = {};
    return origOpen.apply(this, arguments);
  };
  XMLHttpRequest.prototype.setRequestHeader = function (k, v) {
    try { if (this.__cpwHeaders) this.__cpwHeaders[k] = v; } catch (e) {}
    return origSet.apply(this, arguments);
  };
  XMLHttpRequest.prototype.send = function () {
    try {
      if (this.__cpwUrl && ("" + this.__cpwUrl).indexOf(API) !== -1) {
        relay(this.__cpwHeaders || {});
      }
    } catch (e) {}
    return origSend.apply(this, arguments);
  };
})();
