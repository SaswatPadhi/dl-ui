"use strict";
// The run's way out, and what it stops: the file itself, and pages that others open over the
// host's. RUN (run.js, written for each run) has the run's two sockets and its host's plugin.
/* global RUN */

const DRIVER = "http://driver.invalid/"; // (a made-up host, which the driver's socket is)
const SELF = browser.runtime.getURL("");
// What Firefox shows as a page of its own; anything else it would save. (It'd play a video or a sound
// too: for a host, that's the file, but not in a frame of its page, an ad's say.)
const SHOWN = /^(text\/|image\/|application\/(xhtml\+xml|xml|json|javascript|pdf)\b)/i;
const PLAYED = /^(video|audio)\//i;
const ALL = { urls: ["<all_urls>"] };

let ours = null; // the run's tab (once it's the user's: the one in view)
let first = null; // the request for the run's link
const tabs = new Set(); // all of its tabs (but a profile's browser's, which are all the user's)
const fresh = new Map(); // of these, those just opened, which may be for an ad yet: from which one, and when
let files = []; // the addresses of files, as the plugin tells them
let pages = null; // and of the host's pages
const sites = new Set(); // the domains whose pages it has been at
let status = null; // the page's, as its host sent it
let taken = RUN.taken; // the plugin got stuck, or there's none: the run's the user's (its pages ask)
const sent = new Map(); // the headers of the pages asked for, by their requests
const forms = new Map(); // and the fields sent with them, if any

// --- the way out ------------------------------------------------------------------------------

browser.proxy.onRequest.addListener(
  ({ url, originUrl }) => ({
    type: "socks",
    // (a page that asks for the driver's name gets no further than for any other made-up one)
    host: url.startsWith(DRIVER) && originUrl?.startsWith(SELF) ? RUN.driver : RUN.relay,
    port: 1080, // (one has to be named, which a file has no use for)
    proxyDNS: true,
  }),
  ALL,
);

// --- the driver -------------------------------------------------------------------------------

let line = Promise.resolve();

async function send(body) {
  for (;;) {
    try {
      return await fetch(DRIVER, { method: "POST", body });
    } catch {
      // The first may come before the way out is in place (above), and get nowhere
      await new Promise((resolve) => setTimeout(resolve, 50));
    }
  }
}

/** Tells the driver, one thing after another. */
function tell(what) {
  line = line.then(() => send(JSON.stringify(what)));
}

browser.runtime.onMessage.addListener((what, sender) => {
  if (RUN.taken && "taken" in what) return Promise.resolve(true); // (whichever tab's)
  if ("seen" in what) return void see({ ...what.seen, tab: sender.tab?.id });
  const tabId = sender.tab?.id;
  if ("page" in what && fresh.has(tabId) && (taken || tabId !== ours)) came({ tabId, url: sender.url }); // (a worker's)
  if (tabId !== ours || sender.frameId !== 0) return undefined;
  if ("taken" in what) return Promise.resolve(taken); // (a page asks, as it comes)
  // (Not now: another of its host's pages is on its way in a new tab, the run's next, unless it's an ad)
  const next = !taken && [...fresh.keys()].some((id) => id !== ours);
  if (next && ["press", "ended", "stuck"].some((key) => key in what)) return Promise.resolve(false);
  if (what.captcha) stay();
  if ("stuck" in what) {
    taken = true;
    obey();
  }
  tell("page" in what ? { page: { ...what.page, status } } : what);
  return undefined;
});

// --- the file ---------------------------------------------------------------------------------

const isFile = (url) => files.some((file) => file.test(url));

/** The domain an address is on, as dl-ui has it (domains.py): "bbc.co.uk" of "www.bbc.co.uk". */
function domain(url) {
  const { hostname } = new URL(url);
  const labels = hostname.split(".");
  if (/^\d+$/.test(labels.at(-1)) || hostname.includes(":")) return hostname;
  const second = /^(ac|co|com|edu|go|gob|gov|ne|net|or|org)$/.test(labels.at(-2));
  return labels.slice(labels.length > 2 && labels.at(-1).length === 2 && second ? -3 : -2).join(".");
}
/** Whether a page is the host's own: by its plugin, or, as the user goes on without one, by where
 * the run has been. */
const own = (url) => pages?.test(url) || (taken && sites.has(domain(url)));
/** Whether it's another site's: not the host's own, nor from where the run has been. */
const strange = (url) => !own(url) && !sites.has(domain(url));

const documents = { ...ALL, types: ["main_frame", "sub_frame", "other"] }; // (other: saved links)

/** A form's fields as they're sent, by a POST; none, if that isn't as long as Firefox has it (with a
 * file among them, say, or in another encoding than UTF-8): such can't be made again. */
function fields(requestId, headers) {
  const given = Object.entries(forms.get(requestId)?.formData ?? {});
  const body = `${new URLSearchParams(given.flatMap(([name, values]) => values.map((v) => [name, v])))}`;
  const size = headers.find(([name]) => name.toLowerCase() === "content-length")?.[1];
  return body.length === Number(size) ? body : undefined;
}

function hand({ requestId, url, method, type }, given, asked) {
  const headers = given.map(({ name, value }) => [name, value]);
  const more = method === "POST" ? { body: fields(requestId, headers) } : {};
  // Firefox adds one more, last, once extensions have seen them all
  if (!headers.some(([name]) => name.toLowerCase() === "priority")) {
    headers.push(["Priority", type === "sub_frame" ? "u=4" : "u=0, i"]);
  }
  tell({ link: { url, method, asked, headers, ...more } });
}

// The file itself is never asked for here, as many a link works once: its request is stopped as
// its headers are ready, and handed over as it is, for dl-ui's curl to make.
browser.webRequest.onBeforeSendHeaders.addListener(
  (request) => {
    if (!isFile(request.url)) return {};
    hand(request, request.requestHeaders, false);
    return { cancel: true };
  },
  documents,
  ["blocking", "requestHeaders"],
);

// One the plugin doesn't know by its address shows as it's answered: too late for a link that
// works once, which is said (`asked`). Only the host's own pages lead to one, or the link itself (or
// one that's typed, which comes from no page), wherever it's sent on to.
browser.webRequest.onBeforeRequest.addListener(
  ({ requestId, method, requestBody }) => {
    if (method === "POST" && requestBody) forms.set(requestId, requestBody);
  },
  documents,
  ["requestBody"],
);
browser.webRequest.onSendHeaders.addListener(
  ({ requestId, requestHeaders }) => sent.set(requestId, requestHeaders),
  documents,
  ["requestHeaders"],
);
browser.webRequest.onHeadersReceived.addListener(
  (request) => {
    const header = (name) =>
      request.responseHeaders.find((h) => h.name.toLowerCase() === name)?.value ?? "";
    const { originUrl, requestId, statusCode } = request;
    const type = header("content-type");
    const saved = /^\s*attachment/i.test(header("content-disposition"));
    const shown = SHOWN.test(type) || (request.type !== "main_frame" && PLAYED.test(type));
    if (![200, 206].includes(statusCode) || !(saved || (type && !shown))) {
      const on = [301, 302, 303, 307, 308].includes(statusCode) && header("location");
      const once = request.method === "POST" && /no-store/i.test(header("cache-control"));
      return request.type === "main_frame" && !on ? came({ ...request, once }) : {};
    }
    if (requestId === first || (originUrl === undefined ? request.tabId === ours : own(originUrl))) {
      hand(request, sent.get(requestId) ?? [], true);
    }
    return { cancel: true };
  },
  documents,
  ["blocking", "responseHeaders"],
);
function forget(requestId) {
  sent.delete(requestId);
  forms.delete(requestId);
}
browser.webRequest.onCompleted.addListener(({ requestId }) => forget(requestId), documents);
browser.webRequest.onErrorOccurred.addListener(({ requestId, tabId, type, url, error }) => {
  forget(requestId);
  if (type !== "main_frame" || !tabs.has(tabId) || isFile(url)) return;
  if (error === "NS_BINDING_ABORTED") return; // (another page came first)
  if (fresh.has(tabId) && strange(url)) close(tabId, url);
  else if (tabId !== ours || !astray(url)) tell({ lost: error });
}, documents);

// --- other tabs -------------------------------------------------------------------------------

// Hosts' pages open others over themselves, for ads, as one presses a button. They're closed, as a
// person would close them, but before they're asked for. One that opens an address of the host's own
// is the run's once a page comes there (asked for as it was: by a form, from where it came), and the
// one it came from is closed; or it stays, once the run's the user's, who goes from one to another
// as they like, and may open one that was closed. If it's led on to another site's page, it was for an
// ad too: it's closed, and the run goes on where it was. A profile's browser is the user's, and so is
// each of its tabs: none is closed, whatever it's for.
function leave(id) {
  setTimeout(() => {
    if (tabs.has(id)) return;
    for (const [tab, { from }] of fresh) if (from === id) fresh.delete(tab); // (it stays, whatever comes)
    browser.tabs.remove(id).catch(() => {});
  }, 5000);
}
function show(id) {
  browser.tabs.update(id, { active: true }).catch(() => {});
}
/** The run goes on in another of its tabs. */
function go(id) {
  stay();
  show((ours = id));
}
/** A tab is gone. If it's one just opened, the run's where it was before. */
function drop(id) {
  const { from } = fresh.get(id) ?? {};
  fresh.delete(id);
  tabs.delete(id);
  if (id !== ours || from === undefined) return;
  tabs.add(from);
  go(from);
  browser.tabs.sendMessage(from, { again: true }).catch(() => {});
}
/** Closes a new tab, which is for an ad. */
function close(id, url) {
  see({ k: "ad", url, ...(fresh.has(id) && { t: fresh.get(id).t }) });
  drop(id);
  browser.tabs.remove(id).catch(() => {});
}
browser.tabs.onRemoved.addListener(drop); // (closed by its page, or by the user)

/** A page comes to a tab: whether it's let in. (One that a site's own service worker answers with isn't
 * told of by its headers, but by its script, page.js.) `once`: it can't be gone back to. */
function came({ tabId, url, statusCode = status, once = false }) {
  if (fresh.has(tabId)) {
    if (strange(url)) {
      close(tabId, url);
      return { cancel: true };
    }
    if (taken) fresh.delete(tabId);
    else if (tabId !== ours) {
      tabs.delete(ours);
      leave(ours);
      go(tabId);
    }
  }
  if (tabId !== ours) return {}; // (one left behind often goes to an ad)
  status = statusCode;
  if (astray(url)) return {};
  if (!strange(url)) stays = !once;
  sites.add(domain(url));
  return {};
}

// A page of the host's may lead the run's own tab to an ad, too. It's gone back from, as a person
// would, unless it leads on by itself in a while, or has a captcha.
const AWAY = 15_000; // ms that it has for that
let backs = 3; // times that a run goes back
let stays = false; // the host's last page can be gone back to
let away = null; // the timer
function astray(url) {
  if (taken || !backs || !stays || !strange(url)) return false;
  away ??= setTimeout(() => {
    away = null;
    if (taken) return;
    backs--;
    tell({ back: true });
  }, AWAY); // (from the first of them on: an ad may lead to the next, or come again and again)
  return true;
}
/** It isn't gone back: the run's at the host's again, or the other site's page has something to do. */
function stay() {
  clearTimeout(away);
  away = null;
}
browser.tabs.onActivated.addListener(({ tabId }) => {
  if (!RUN.browse && !(taken && tabs.has(tabId))) return;
  ours = tabId;
  for (const those of ["fields", "marks"]) tell({ [those]: [] }); // (the last one's; its own, it's asked for)
  browser.tabs.sendMessage(tabId, { again: true }).catch(() => {}); // (a blank page has none)
});
browser.tabs.onCreated.addListener(({ id }) => {
  if (RUN.browse || ours === null || id === ours) return;
  show(ours);
  leave(id); // (one that stays empty)
});
browser.webRequest.onBeforeRequest.addListener(
  ({ requestId, tabId, type, url }) => {
    if (type === "main_frame" && (tabId === ours || fresh.has(tabId))) {
      if (tabId === ours) {
        first ??= requestId;
        if (!strange(url)) stay();
      }
      tell({ loading: true }); // (it's not stuck)
    }
    if (RUN.browse || ours === null || tabs.has(tabId) || tabId < 0) return {};
    if (type === "main_frame") {
      if (isFile(url)) return {}; // (stopped above)
      if (own(url)) {
        see({ k: "tab", id: tabId, from: ours });
        tabs.add(tabId);
        fresh.set(tabId, { from: ours, t: Date.now() });
        if (taken) go(tabId);
        tell({ loading: true });
        return {};
      }
      close(tabId, url);
    }
    return { cancel: true };
  },
  ALL,
  ["blocking"],
);

// --- the recording ----------------------------------------------------------------------------

// What happens in a run, for dl-ui to make a plugin of, and to try others on: what its pages say
// (record.js), and each request; and while it's the user's, with what it was sent and answered, as a
// HAR has them.
const KEPT = /^(text\/|image\/|application\/(xhtml\+xml|xml|json|(x-)?javascript|ld\+json)\b)/i;
const MOST = 3 << 20; // bytes of an answer that are kept, at most: none of a longer one
let room = 30 << 20; // and of all of them

function see(what) {
  if (!RUN.browse) tell({ seen: { t: Date.now(), ...what } });
}

/** An answer's body, read as it passes on to the page. */
function keep(requestId) {
  const filter = browser.webRequest.filterResponseData(requestId);
  const parts = [];
  let size = 0;
  filter.ondata = ({ data }) => {
    filter.write(data);
    if ((size += data.byteLength) <= Math.min(MOST, room)) parts.push(data);
  };
  filter.onstop = async () => {
    filter.close();
    if (size > Math.min(MOST, room)) return;
    room -= size;
    see({ k: "body", id: requestId, body: new Uint8Array(await new Blob(parts).arrayBuffer()).toBase64() });
  };
  filter.onerror = () => {}; // (the page went first)
}

function record() {
  const { webRequest } = browser;
  const listed = (headers) => (taken ? headers ?? [] : []).map(({ name, value }) => [name, value ?? ""]);
  const hear = (event, what, ...more) =>
    event.addListener((r) => void (tabs.has(r.tabId) && see({ id: r.requestId, ...what(r) })), ALL, ...more);
  hear(webRequest.onBeforeRequest, ({ tabId, type, method, url, originUrl, requestBody }) => {
    const [bytes] = (requestBody?.raw ?? []).map((part) => part.bytes);
    const raw = bytes && new TextDecoder().decode(bytes.slice(0, 1 << 20));
    return { k: "ask", tab: tabId, type, method, url, from: originUrl, form: requestBody?.formData, raw };
  }, ["requestBody"]);
  hear(webRequest.onSendHeaders, ({ requestHeaders }) => ({ k: "sent", headers: listed(requestHeaders) }), ["requestHeaders"]);
  hear(webRequest.onHeadersReceived, ({ requestId, statusCode, responseHeaders }) => {
    const type = responseHeaders.find(({ name }) => name.toLowerCase() === "content-type")?.value;
    if (taken && KEPT.test(type) && (statusCode < 300 || statusCode >= 400)) keep(requestId);
    return { k: "answer", status: statusCode, headers: listed(responseHeaders) };
  }, ["blocking", "responseHeaders"]);
  hear(webRequest.onCompleted, () => ({ k: "done" }));
  hear(webRequest.onErrorOccurred, ({ error }) => ({ k: "failed", error }));
}

/** What the driver has for the extension to do: it's asked for, and answered once there's something. */
async function obey() {
  for (;;) {
    const answer = await fetch(DRIVER, { cache: "no-store" }).catch(() => null);
    const { open, read, mark } = answer?.status === 200 ? await answer.json() : {};
    if (open) {
      sites.add(domain(open)); // (it was closed as another site's: it's the user's now)
      browser.tabs.create({ url: open }).catch(() => {});
    }
    if (read) tell({ read: await browser.tabs.sendMessage(ours, { read }).catch(() => null) });
    if (mark) browser.tabs.sendMessage(ours, { mark }).catch(() => {});
    if (!answer) await new Promise((resolve) => setTimeout(resolve, 1000));
  }
}

// --- the start --------------------------------------------------------------------------------

browser.tabs.query({}).then(([tab]) => {
  ours = tab.id;
  tabs.add(ours);
  if (!RUN.browse) record();
  if (taken && !RUN.browse) obey();
  try {
    files = RUN.plugin.file.map((pattern) => new RegExp(pattern, "i"));
    pages = new RegExp(RUN.plugin.pages, "i");
    for (const step of RUN.plugin.steps) {
      for (const key of RUN.patterns) new RegExp(step[key] ?? "", "i");
    }
    tell({ ready: true });
  } catch (error) {
    tell({ broken: `the plugin has an invalid pattern: ${error.message}` });
  }
});
