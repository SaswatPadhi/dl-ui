// What a proxy profile's check found, in a few words.

/** Emoji flag for a two-letter country code, e.g. "DE". */
export const flag = (code) => (/^[A-Z]{2}$/i.test(code || "")
  ? String.fromCodePoint(...[...code.toUpperCase()].map((c) => 0x1f1a5 + c.charCodeAt(0))) : "");

/** "320 ms", or "1.4 s". */
export const took = (s) => (s < 1 ? `${Math.max(1, Math.round(s * 1000))} ms` : `${s.toFixed(1)} s`);
