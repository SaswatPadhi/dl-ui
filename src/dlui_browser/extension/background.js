"use strict";
// The run's way out, and what it stops: the file itself, and pages that others open over the
// host's. RUN (run.js, written for each run) has the run's two sockets and its host's recipe.
/* global RUN */

const DRIVER = "http://driver.invalid/"; // (a made-up host, which the driver's socket is)
const SELF = browser.runtime.getURL("");
// What Firefox shows as a page of its own; anything else it would save. (It'd play a video or a sound
// too: for a host, that's the file, but not in a frame of its page, an ad's say.)
const SHOWN = /^(text\/|image\/|application\/(xhtml\+xml|xml|json|javascript|pdf)\b)/i;
const PLAYED = /^(video|audio)\//i;
const ALL = { urls: ["<all_urls>"] };
// How a site turns one away, or has it wait while it looks at it (one that's not there, or asks for a
// sign-in, is an answer to anybody)
const TURNS_AWAY = new Set([403, 429, 503]);

let ours = null; // the run's tab (a profile's browser: the one in view)
let files = []; // the addresses of files, as the recipe tells them
let pages = null; // and of the host's pages
let status = null; // the page's, as its host sent it
let taken = RUN.taken; // the recipe got stuck, or there's none: the run's the user's (its pages ask)
let turned = false; // a visit's: the page's answer turned the browser away, or has it checked first
let since = Date.now(); // and since when it's been so, but for the time that the user took over a captcha
let asking = false;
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
  if (sender.tab?.id !== ours || sender.frameId !== 0) return undefined;
  if ("taken" in what) return Promise.resolve(taken); // (a page asks, as it comes)
  if ("turned" in what) return Promise.resolve({ turned, since });
  if ("in" in what) return void letIn(sender.url);
  if ("stuck" in what) taken = true;
  if ("captcha" in what) [asking, since] = [what.captcha != null, Date.now()];
  tell("page" in what ? { page: { ...what.page, status } } : what);
  return undefined;
});

// --- the file ---------------------------------------------------------------------------------

const isFile = (url) => files.some((file) => file.test(url));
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

// One the recipe doesn't know by its address shows as it's answered: too late for a link that
// works once, which is said (`asked`). Only the host's own pages lead to one, or the link itself,
// typed (which comes from no page), wherever it's sent on to.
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
    if (request.type === "main_frame" && request.tabId === ours) {
      status = request.statusCode;
      turned = TURNS_AWAY.has(status) || !!header("x-amzn-waf-action") || header("cf-mitigated") === "challenge";
      if (asking) [asking, since] = [false, Date.now()]; // (answered: it's another page now)
    }
    const type = header("content-type");
    const saved = /^\s*attachment/i.test(header("content-disposition"));
    const shown = SHOWN.test(type) || (request.type !== "main_frame" && PLAYED.test(type));
    if (![200, 206].includes(request.statusCode) || !(saved || (type && !shown))) return {};
    const { originUrl } = request;
    if (RUN.visit) letIn(request.url); // (a file: the site gives it to the browser)
    else if (originUrl === undefined ? request.tabId === ours : pages?.test(originUrl)) {
      hand(request, sent.get(request.requestId) ?? [], true);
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
  if (type !== "main_frame" || tabId !== ours || isFile(url)) return;
  if (error !== "NS_BINDING_ABORTED") tell({ lost: error }); // (another page came first)
}, documents);

// --- a site that checks who comes ---------------------------------------------------------------

/** The browser's in: what it was let in with is told, the cookies that go with what's asked for there
 * (those it keeps apart for each site, too: Cloudflare's are). */
async function letIn(address) {
  const { hostname } = new URL(address);
  const goes = ({ domain, hostOnly }) =>
    hostOnly ? domain === hostname : `.${hostname}`.endsWith(`.${domain.replace(/^\./, "")}`);
  const cookies = (await browser.cookies.getAll({ partitionKey: {} })).filter(goes).map((c) => ({
    name: c.name,
    value: c.value,
    domain: c.domain.replace(/^\./, ""),
    path: c.path,
    alone: c.hostOnly,
    secure: c.secure,
    http: c.httpOnly,
    until: c.expirationDate ?? null,
  }));
  tell({ in: { address, agent: navigator.userAgent, cookies } });
}

// What isn't a page (an API's answer, say) has no script of ours to say so
if (RUN.visit) {
  browser.webRequest.onCompleted.addListener(
    ({ tabId, type, url, statusCode, responseHeaders }) => {
      if (type !== "main_frame" || tabId !== ours || turned || statusCode < 200) return;
      const kind = responseHeaders.find((h) => h.name.toLowerCase() === "content-type")?.value ?? "";
      if (!/^\s*(text\/html|application\/xhtml\+xml)\b/i.test(kind)) letIn(url);
    },
    documents,
    ["responseHeaders"],
  );
}

// --- other tabs -------------------------------------------------------------------------------

// Hosts' pages open others over themselves, for ads, as one presses a button. They're closed, as a
// person would close them, but before they're asked for. One that opens a page of the host's own is
// the run's from then on (that page asked for as it was: by a form, from where it came), and the
// one it came from is closed. A profile's browser is the user's, and so is each of its tabs: none
// is closed, whatever it's for.
function leave(id) {
  setTimeout(() => id !== ours && browser.tabs.remove(id).catch(() => {}), 5000);
}
function show(id) {
  browser.tabs.update(id, { active: true }).catch(() => {});
}
browser.tabs.onActivated.addListener(({ tabId }) => {
  if (!RUN.taken) return;
  ours = tabId;
  tell({ fields: [] }); // (the last one's; its own, it's asked for)
  browser.tabs.sendMessage(tabId, { again: true }).catch(() => {}); // (a blank page has none)
});
browser.tabs.onCreated.addListener(({ id }) => {
  if (RUN.taken || ours === null || id === ours) return;
  show(ours);
  leave(id); // (one that stays empty)
});
browser.webRequest.onBeforeRequest.addListener(
  ({ tabId, type, url }) => {
    if (tabId === ours && type === "main_frame") tell({ loading: true }); // (it's not stuck)
    if (RUN.taken || ours === null || tabId === ours || tabId < 0) return {};
    if (type === "main_frame") {
      if (isFile(url)) return {}; // (stopped above)
      if (pages?.test(url)) {
        leave(ours);
        show((ours = tabId));
        tell({ loading: true });
        return {};
      }
      browser.tabs.remove(tabId).catch(() => {});
    }
    return { cancel: true };
  },
  ALL,
  ["blocking"],
);

// --- the start --------------------------------------------------------------------------------

browser.tabs.query({}).then(([tab]) => {
  ours = tab.id;
  try {
    files = RUN.recipe.file.map((pattern) => new RegExp(pattern, "i"));
    // (a site that checks who comes needs no other tab for it: an ad's, then)
    pages = RUN.visit ? null : new RegExp(RUN.recipe.pages, "i");
    for (const step of RUN.recipe.steps) {
      for (const key of RUN.patterns) new RegExp(step[key] ?? "", "i");
    }
    tell({ ready: true });
  } catch (error) {
    tell({ broken: `the recipe has an invalid pattern: ${error.message}` });
  }
});
