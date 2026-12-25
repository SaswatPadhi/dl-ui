// What a link is, in text: one with its scheme (http://, https://, ftp:// or ftps://), or one without, a host and a path
// ("example.com/page", "192.168.1.5:8080/files/"), or a host that begins with www. ("www.example.com").
// Without its scheme, it's taken as https://, but as http:// for an IP address or localhost (a server
// at home, most likely). The API takes links so too (api/common.py: with_scheme).

const HOST = String.raw`(?:(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z](?:[a-z0-9-]*[a-z0-9])?|(?:\d{1,3}\.){3}\d{1,3}|localhost)(?::\d{1,5})?`;
const CHARS = String.raw`[^\s<>"'\x60]`; // (what a link in text is made of: no space, no quote)
// (not part of a word, an address, or a link with its scheme)
const BARE = String.raw`(?<![\w@./:%-])(?:${HOST}\/${CHARS}*|www\.${HOST}(?:[/?#]${CHARS}*)?)`;
/** A link's scheme, as dl-ui takes them: the web's, FTP's (not another's end: "sftp://"). */
export const SCHEMES = String.raw`(?<![\w+.-])(?:https?|ftps?):\/\/`;
const SCHEME = `${SCHEMES}${CHARS}+`;

/** Every link in text, with its scheme or without it. */
export const LINK = new RegExp(`${SCHEME}|${BARE}`, "gi");
const ANY = new RegExp(`${SCHEME}|${BARE}`, "i");
const STARTS = new RegExp(`^(?:${SCHEME}|${BARE})`, "i");
const ENDS = new RegExp(`(?:${SCHEME}|${BARE})$`, "i");
const LOCAL = /^(?:(?:\d{1,3}\.){3}\d{1,3}|localhost)(?:[:/?#]|$)/i;

/** Whether text has a link in it, begins with one, or ends with one. */
export const hasLink = (text) => ANY.test(text);
export const startsWithLink = (text) => STARTS.test(text);
export const endsWithLink = (text) => ENDS.test(text);

/** A link with its scheme: https:// where it had none (http:// for an IP address or localhost). */
const SCHEMED = new RegExp(`^${SCHEMES}`, "i");
export const withScheme = (url) => (SCHEMED.test(url) ? url : `${LOCAL.test(url) ? "http" : "https"}://${url}`);
