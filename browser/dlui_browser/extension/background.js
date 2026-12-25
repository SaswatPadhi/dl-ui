"use strict";
// The run's way out, and what it stops: the file itself, and pages that others open over the
// host's. RUN (run.js, written for each run) has the run's two sockets and its host's recipe.
/* global RUN */

const DRIVER = "http://driver.invalid/"; // (a made-up host, which the driver's socket is)
const SELF = browser.runtime.getURL("");
// What Firefox shows as a page of its own; anything else it would save
const SHOWN = /^(text\/|image\/|application\/(xhtml\+xml|xml|json|javascript|pdf)\b)/i;
const ALL = { urls: ["<all_urls>"] };

let ours = null; // the run's tab
let files = []; // the addresses of files, as the recipe tells them
let pages = null; // and of the host's pages
let status = null; // the page's, as its host sent it
const sent = new Map(); // the headers of the pages asked for, by their requests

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
  if (sender.tab?.id !== ours || sender.frameId !== 0) return;
  tell("page" in what ? { page: { ...what.page, status } } : what);
});

// --- the file ---------------------------------------------------------------------------------

const isFile = (url) => files.some((file) => file.test(url));
const documents = { ...ALL, types: ["main_frame", "sub_frame", "other"] }; // (other: saved links)

function hand({ url, method, type }, given, asked) {
  const headers = given.map(({ name, value }) => [name, value]);
  // Firefox adds one more, last, once extensions have seen them all
  headers.push(["Priority", type === "sub_frame" ? "u=4" : "u=0, i"]);
  tell({ link: { url, method, asked, headers } });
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
// works once, which is said (`asked`). Only the host's own pages lead to one.
browser.webRequest.onSendHeaders.addListener(
  ({ requestId, requestHeaders }) => sent.set(requestId, requestHeaders),
  documents,
  ["requestHeaders"],
);
browser.webRequest.onHeadersReceived.addListener(
  (request) => {
    const header = (name) =>
      request.responseHeaders.find((h) => h.name.toLowerCase() === name)?.value ?? "";
    if (request.type === "main_frame" && request.tabId === ours) status = request.statusCode;
    const type = header("content-type");
    const saved = /^\s*attachment/i.test(header("content-disposition"));
    if (request.statusCode >= 300 || !(saved || (type && !SHOWN.test(type)))) return {};
    if (pages?.test(request.originUrl ?? request.url)) {
      hand(request, sent.get(request.requestId) ?? [], true);
    }
    return { cancel: true };
  },
  documents,
  ["blocking", "responseHeaders"],
);
browser.webRequest.onCompleted.addListener(({ requestId }) => sent.delete(requestId), documents);
browser.webRequest.onErrorOccurred.addListener(({ requestId, tabId, type, url, error }) => {
  sent.delete(requestId);
  if (type !== "main_frame" || tabId !== ours || isFile(url)) return;
  if (error !== "NS_BINDING_ABORTED") tell({ lost: error }); // (another page came first)
}, documents);

// --- other tabs -------------------------------------------------------------------------------

// Hosts' pages open others over themselves, for ads, as one presses a button. They're closed, as a
// person would close them, but before they're asked for; a page of the host's own comes over here
// instead.
browser.tabs.onCreated.addListener(({ id }) => {
  if (ours === null || id === ours) return;
  browser.tabs.update(ours, { active: true }).catch(() => {});
  setTimeout(() => browser.tabs.remove(id).catch(() => {}), 5000); // (one that stays empty)
});
browser.webRequest.onBeforeRequest.addListener(
  ({ tabId, type, url }) => {
    if (tabId === ours && type === "main_frame") tell({ loading: true }); // (it's not stuck)
    if (ours === null || tabId === ours || tabId < 0) return {};
    if (type === "main_frame") {
      if (isFile(url)) return {}; // (stopped above)
      if (pages?.test(url)) browser.tabs.update(ours, { url }).catch(() => {});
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
    pages = new RegExp(RUN.recipe.pages, "i");
    for (const step of RUN.recipe.steps) {
      for (const key of RUN.patterns) new RegExp(step[key] ?? "", "i");
    }
    tell({ ready: true });
  } catch (error) {
    tell({ broken: `the recipe has a pattern that isn't one: ${error.message}` });
  }
});
