// Runs the real offline watcher out of app/static/app.js against a stub DOM, a
// stub fetch and a clock this file owns, and prints what it did, as JSON.
//
// Wes, 2026-12-01, on the iPhone home-screen app: "every time I close it and
// put it in the background and come back to it, it says that it's offline and
// shows the offline pop-up, ASCII art, even though I know the server is not
// offline. When I close it out of background and reopen it, it works fine."
//
// Everything that matters here is about TIME - how long the server has been
// unreachable, whether a probe that never answers is ever counted, whether a
// hidden page probes at all - so none of it can be read off the source text.
// The watcher is loaded into a function scope whose Date, timers, fetch and
// document are all stubs, and the scenarios below step the clock by hand.
//
// Called by tests/test_offline_watch.py.
import { readFileSync } from "node:fs";

const appjs = readFileSync(process.argv[2], "utf8");

function slice(from, to, what) {
  const start = appjs.indexOf(from);
  const end = appjs.indexOf(to, start);
  if (start < 0 || end < 0 || end <= start) {
    throw new Error("could not find the " + what + " section in app.js");
  }
  return appjs.slice(start, end);
}

const watcherSrc = slice(
  "// --- Offline / restarting overlay",
  "// --- Live agent activity",
  "offline watcher"
);

// --- the stub world --------------------------------------------------------

let world;

function makeWorld() {
  const w = {
    hidden: false,
    clock: 0,
    timers: new Map(),
    nextTimer: 1,
    fetches: [],
    inflight: 0,
    maxInflight: 0,
    // What the server does for a probe: a function of the probe record.
    // Returns {ok, boot} to answer, {fail: true} to reject at once, or
    // {hang: true} to never settle (until the probe's signal aborts it).
    responder: () => ({ ok: true, boot: "boot-A" }),
    pageBoot: "boot-A",
    reloads: 0,
    detail: { textContent: "" },
    overlayShownEver: false,
    listeners: { visibilitychange: [] },
    windowListeners: { pageshow: [] },
    onLine: true,
  };
  let hidden = true;
  w.overlay = {
    get hidden() {
      return hidden;
    },
    set hidden(v) {
      hidden = v;
      if (!v) w.overlayShownEver = true;
    },
  };
  return w;
}

function stubs() {
  return {
    document: {
      get hidden() {
        return world.hidden;
      },
      getElementById(id) {
        if (id === "offline-overlay") return world.overlay;
        if (id === "offline-detail") return world.detail;
        return null;
      },
      querySelector(sel) {
        if (sel === 'meta[name="portal-boot"]') {
          return world.pageBoot === null
            ? null
            : { getAttribute: () => world.pageBoot };
        }
        return null;
      },
      addEventListener(name, fn) {
        (world.listeners[name] || (world.listeners[name] = [])).push(fn);
      },
    },
    fetch(url, opts) {
      const rec = { url, at: world.clock, aborted: false, settled: false };
      world.fetches.push(rec);
      world.inflight += 1;
      world.maxInflight = Math.max(world.maxInflight, world.inflight);
      const verdict = world.responder(rec);
      return new Promise((resolve, reject) => {
        const done = (fn) => (v) => {
          if (rec.settled) return;
          rec.settled = true;
          world.inflight -= 1;
          fn(v);
        };
        if (opts && opts.signal) {
          opts.signal.addEventListener("abort", () => {
            rec.aborted = true;
            done(reject)(new Error("aborted"));
          });
        }
        if (verdict.hang) return;
        if (verdict.fail) {
          done(reject)(new Error("Load failed"));
          return;
        }
        done(resolve)({
          ok: verdict.ok !== false,
          headers: {
            get: (n) =>
              n === "X-Portal-Boot" && verdict.boot !== undefined ? verdict.boot : null,
          },
        });
      });
    },
    setInterval(fn, ms) {
      const id = world.nextTimer++;
      world.timers.set(id, { fn, ms, due: world.clock + ms, repeat: true });
      return id;
    },
    clearInterval(id) {
      world.timers.delete(id);
    },
    setTimeout(fn, ms) {
      const id = world.nextTimer++;
      world.timers.set(id, { fn, ms, due: world.clock + ms, repeat: false });
      return id;
    },
    clearTimeout(id) {
      world.timers.delete(id);
    },
    Date: { now: () => world.clock },
    window: {
      location: {
        reload() {
          world.reloads += 1;
        },
      },
      addEventListener(name, fn) {
        (world.windowListeners[name] || (world.windowListeners[name] = [])).push(fn);
      },
    },
    navigator: {
      get onLine() {
        return world.onLine;
      },
    },
  };
}

function load() {
  const s = stubs();
  const body = watcherSrc + "\nreturn { watchForOffline: watchForOffline };";
  return new Function(
    "document",
    "fetch",
    "setInterval",
    "clearInterval",
    "setTimeout",
    "clearTimeout",
    "Date",
    "window",
    "navigator",
    body
  )(s.document, s.fetch, s.setInterval, s.clearInterval, s.setTimeout, s.clearTimeout, s.Date, s.window, s.navigator);
}

async function settle() {
  for (let i = 0; i < 8; i++) await Promise.resolve();
}

// Move the clock to `target`, firing every timer that falls due on the way in
// order, and draining promises after each so a probe's .then has run before
// the next timer looks at the state it left.
async function advanceTo(target) {
  for (;;) {
    let next = null;
    for (const [id, t] of world.timers) {
      if (t.due <= target && (next === null || t.due < next.t.due)) next = { id, t };
    }
    if (!next) break;
    world.clock = next.t.due;
    if (next.t.repeat) next.t.due += next.t.ms;
    else world.timers.delete(next.id);
    next.t.fn();
    await settle();
  }
  world.clock = target;
  await settle();
}

async function advance(ms) {
  await advanceTo(world.clock + ms);
}

function armedIntervals() {
  return Array.from(world.timers.values())
    .filter((t) => t.repeat)
    .map((t) => t.ms);
}

async function visibility(hidden) {
  world.hidden = hidden;
  world.listeners.visibilitychange.forEach((fn) => fn());
  await settle();
}

function snap() {
  return {
    clock: world.clock,
    fetches: world.fetches.length,
    overlayHidden: world.overlay.hidden,
    overlayShownEver: world.overlayShownEver,
    detail: world.detail.textContent,
    reloads: world.reloads,
    armed: armedIntervals(),
  };
}

const out = {};

// --- 1. A healthy server: slow probes, no overlay, no reload ---------------
{
  world = makeWorld();
  load().watchForOffline();
  await settle();
  await advance(30000);
  out.steady = snap();
}

// --- 2. Two quick misses are not an outage; five seconds of them are --------
{
  world = makeWorld();
  world.responder = () => ({ fail: true });
  load().watchForOffline();
  await settle();
  await advance(3000); // first probe at 3s fails
  await advance(1200); // 500ms probes: misses at 3.5s, 4.0s, 4.2s...
  const quick = snap();
  await advance(5000);
  out.outage = { afterQuickMisses: quick, afterFiveSeconds: snap() };
}

// --- 3. The server restarted: it answers with a new boot id, so reload -------
{
  world = makeWorld();
  world.responder = () => ({ fail: true });
  load().watchForOffline();
  await settle();
  await advance(12000);
  const whileDown = snap();
  world.responder = () => ({ ok: true, boot: "boot-B" });
  await advance(1000);
  out.restart = { whileDown, afterBack: snap() };
}

// --- 4. The same server comes back (same boot id): hide the art, stay put ---
{
  world = makeWorld();
  world.responder = () => ({ fail: true });
  load().watchForOffline();
  await settle();
  await advance(12000);
  const whileDown = snap();
  world.responder = () => ({ ok: true, boot: "boot-A" });
  await advance(1000);
  const back = snap();
  // And it goes on probing at the idle rate, with the art down for good.
  await advance(10000);
  out.sameBoot = { whileDown, afterBack: back, later: snap() };
}

// --- 5. An older server with no boot header keeps the old rule: reload -----
{
  world = makeWorld();
  world.responder = () => ({ fail: true });
  load().watchForOffline();
  await settle();
  await advance(12000);
  world.responder = () => ({ ok: true });
  await advance(1000);
  out.noHeader = snap();
}

// --- 6. The phone comes back from the background: first probe hangs ---------
{
  world = makeWorld();
  load().watchForOffline();
  await settle();
  await advance(6000);
  await visibility(true);
  const fetchesAtHide = world.fetches.length;
  await advance(60000);
  const fetchesWhileHidden = world.fetches.length - fetchesAtHide;

  // On resume the network is not back for about two seconds: the first probe
  // hangs on a dead connection, anything issued in the next while fails at
  // once, then the server answers as the same process it always was.
  const resumeAt = world.clock;
  world.responder = (rec) => {
    if (rec.at === resumeAt) return { hang: true };
    if (rec.at - resumeAt < 4000) return { fail: true };
    return { ok: true, boot: "boot-A" };
  };
  await visibility(false);
  const justAfterResume = snap();
  await advance(2000);
  const atTwoSeconds = snap();
  await advance(4000);
  const atSixSeconds = snap();
  const first = world.fetches[fetchesAtHide + fetchesWhileHidden];
  out.resume = {
    fetchesWhileHidden,
    justAfterResume,
    atTwoSeconds,
    atSixSeconds,
    firstProbeAborted: first ? first.aborted : null,
    maxInflight: world.maxInflight,
  };
}

// --- 7. Resume with a real outage underneath: the art comes up, but only
// after the resume grace - inside it nothing can tell the two apart ---------
{
  world = makeWorld();
  load().watchForOffline();
  await settle();
  await advance(6000);
  await visibility(true);
  await advance(60000);
  world.responder = () => ({ fail: true });
  await visibility(false);
  await advance(8000);
  const early = snap();
  await advance(25000);
  out.resumeIntoOutage = { early, later: snap() };
}

// --- 8. Misses counted before the page was hidden do not carry over ---------
{
  world = makeWorld();
  world.responder = () => ({ fail: true });
  load().watchForOffline();
  await settle();
  await advance(4000); // a couple of misses, under the threshold
  await visibility(true);
  await advance(60000);
  // Back, and the server (same one) answers after one more quick miss.
  let n = 0;
  world.responder = () => (n++ === 0 ? { fail: true } : { ok: true, boot: "boot-A" });
  await visibility(false);
  await advance(1500);
  out.staleMisses = snap();
}

// --- 9. Every probe hangs for a while: one in flight, never a pile ---------
// This is the HTTP/2 case Wes still hit: the one connection the page shares
// is dead after the resume and Safari keeps queueing on it for a long while.
{
  world = makeWorld();
  load().watchForOffline();
  await settle();
  await advance(6000);
  await visibility(true);
  await advance(60000);
  const resumeAt = world.clock;
  world.responder = (rec) => (rec.at - resumeAt < 20000 ? { hang: true } : { ok: true, boot: "boot-A" });
  await visibility(false);
  await advance(19000);
  const whileHanging = snap();
  await advance(4000);
  out.hangingProbes = {
    whileHanging,
    afterBack: snap(),
    maxInflight: world.maxInflight,
    aborted: world.fetches.filter((f) => f.aborted).length,
  };
}

// --- 10. Frozen with NO visibilitychange: the clock gap is the resume -------
{
  world = makeWorld();
  load().watchForOffline();
  await settle();
  await advance(6000);
  // The OS freezes the page: no event, no timers, the clock just jumps. The
  // server last failed right as it froze.
  world.responder = () => ({ fail: true });
  await advance(3000); // one miss at 9s
  // Jump two minutes with the timers frozen (move them along without firing).
  for (const t of world.timers.values()) t.due += 120000;
  world.clock += 120000;
  const resumeAt = world.clock;
  world.responder = (rec) => (rec.at - resumeAt < 15000 ? { fail: true } : { ok: true, boot: "boot-A" });
  await advance(14000);
  const whileReconnecting = snap();
  await advance(3000);
  out.frozenNoEvent = { whileReconnecting, afterBack: snap() };
}

// --- 11. Restored from the back/forward cache: pageshow is a resume ---------
{
  world = makeWorld();
  load().watchForOffline();
  await settle();
  await advance(6000);
  world.responder = () => ({ fail: true });
  world.windowListeners.pageshow.forEach((fn) => fn({ persisted: true }));
  await settle();
  await advance(12000);
  out.pageshow = snap();
}

// --- 12. The device says it is offline: never the art ----------------------
{
  world = makeWorld();
  world.onLine = false;
  world.responder = () => ({ fail: true });
  load().watchForOffline();
  await settle();
  await advance(60000);
  const offline = snap();
  // And when it comes back on the network but the server is still away,
  // that IS the server, and the art comes up.
  world.onLine = true;
  await advance(2000);
  out.deviceOffline = { offline, onlineAgain: snap() };
}

// --- 13. The portal restarted while the phone slept: reload, art or not -----
{
  world = makeWorld();
  load().watchForOffline();
  await settle();
  await advance(6000);
  await visibility(true);
  await advance(60000);
  let n = 0;
  world.responder = () => (n++ < 2 ? { fail: true } : { ok: true, boot: "boot-B" });
  await visibility(false);
  await advance(3000);
  out.restartedWhileAsleep = snap();
}

process.stdout.write(JSON.stringify(out));
