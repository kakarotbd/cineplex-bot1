# Cineplex Ticket Watch — browser extension

A watch-only browser extension for Star Cineplex. Set up a watch for a show —
even one that isn't on sale yet — and get a **browser notification the instant
your seats open**. You then book on Cineplex yourself.

## Why an extension, and not a website or a server

Cineplex sits behind Cloudflare, which **blocks datacenter IPs** — every cloud
server (AWS, Google, Oracle) is served a challenge and can't read the site or
its API at all. Only a normal residential connection gets through.

So the watching has to happen from a real person's browser, on their own
connection. That's exactly what an extension is: it runs in *your* browser, on
*your* IP, reusing the Cineplex session *you're* already logged into. It's also
what makes it multi-user by nature — everyone runs it on their own account.

**Nothing is sent to any server.** There's no backend. The only thing it talks
to is Cineplex's own API, the same one the website already calls. Your login
never leaves your browser, and no password is ever entered into the extension.

## How it links to your account

You don't type credentials anywhere. When you're on `ticket.cineplexbd.com` and
logged in, the site makes its own API calls; the extension reads the session
headers off those calls (`capture.js`) and reuses them to poll in the
background. If you're not logged in, it simply has nothing to use and says so.

## Limits — read these

- **It watches only while your browser is running.** Chrome/Edge keep the
  background worker alive on a timer, but if the computer is off or the browser
  is fully quit, watching pauses until you open it again. For genuinely
  always-on watching you'd need a machine left on — that's what the Raspberry-Pi
  option in the main project is for.
- **Watch-only.** It notifies; it does not book or pay. Booking a stranger's
  seats automatically on a shared tool is a different, riskier thing — this
  deliberately stops at telling you.
- **Sessions expire.** When Cineplex logs you out, polling can't continue; the
  toolbar icon shows a red `!` and the popup asks you to reopen the site. One
  visit re-links it.

## Install (unpacked)

1. Open `chrome://extensions` (or `edge://extensions`).
2. Turn on **Developer mode** (top-right).
3. **Load unpacked** → choose this `extension/` folder.
4. Open <https://ticket.cineplexbd.com> and log in. The popup should switch to
   “✓ Signed in to Cineplex”.
5. Click the extension icon, add a watch, done.

To share it with someone, send them this folder (or a zip of it) and have them
do the same. A Chrome Web Store listing needs a paid developer account and a
review — worth it only if you want one-click installs for lots of people.

## Test the matching logic

The seat-matching is pure and tested without a browser:

```sh
node test/logic.test.js
```

## Files

| File | |
| --- | --- |
| `manifest.json` | MV3 manifest |
| `capture.js` | MAIN-world hook that reads your session headers off the site's own API calls |
| `bridge.js` | relays them to the background worker |
| `background.js` | stores the session, holds watches, polls, notifies |
| `logic.js` | pure seat-matching (shared with the test) |
| `popup.html` / `popup.js` | the UI to add and manage watches |
| `test/logic.test.js` | Node tests for the matching |
