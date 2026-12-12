// Verity rip database — Cloudflare Worker with a D1 database bound as DB.
//
//   GET  /v1/discs/:hash[?me=<install id>]  checksums known for a disc, with how many
//                                           different installs submitted each (the
//                                           caller's own submissions are not counted)
//   POST /v1/submissions                    add checksums from a finished rip
//   GET  /health
//
// Secrets / vars: SALT (secret, any long random string).

const HEX32 = /^[0-9A-F]{32}$/;
const HEX64 = /^[0-9a-f]{64}$/;
const KEY = /^[0-9A-Za-z._|,\-]{1,64}$/;
const TYPES = new Set(["video", "audio", "subtitle"]);
const MAX_TITLES = 200;
const MAX_STREAMS = 64;
const MAX_BODY = 256 * 1024;

const json = (data, status = 200) =>
  new Response(JSON.stringify(data), {
    status,
    headers: { "content-type": "application/json", "access-control-allow-origin": "*" },
  });

async function sha256hex(text) {
  const buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

async function submitterId(env, install) {
  return sha256hex(`${env.SALT || "verity"}:${install}`);
}

function clean(s, max = 32) {
  return String(s ?? "").replace(/[^\w .+\-/]/g, "").slice(0, max);
}

export async function lookup(env, discHash, install) {
  const me = install ? await submitterId(env, install) : "";
  const { results } = await env.DB.prepare(
    `SELECT s.title_key, s.stream_hash, s.type, s.codec, s.lang, s.duration,
            COUNT(v.submitter) AS count
       FROM streams s
       LEFT JOIN votes v ON v.disc_hash = s.disc_hash AND v.title_key = s.title_key
                        AND v.stream_hash = s.stream_hash AND v.submitter != ?2
      WHERE s.disc_hash = ?1
      GROUP BY s.title_key, s.stream_hash`
  ).bind(discHash, me).all();
  const titles = {};
  for (const r of results) {
    if (!r.count) continue;
    const t = (titles[r.title_key] ??= { duration: r.duration, streams: {} });
    t.streams[r.stream_hash] = { type: r.type, codec: r.codec, lang: r.lang, count: r.count };
  }
  return { disc_hash: discHash, titles };
}

export function validate(body) {
  if (!body || typeof body !== "object") return "body must be a JSON object";
  if (typeof body.install !== "string" || body.install.length < 8 || body.install.length > 64)
    return "install must be an id of 8-64 characters";
  if (!HEX32.test(body.disc_hash || "")) return "disc_hash must be 32 upper-case hex digits";
  if (!Array.isArray(body.titles) || !body.titles.length || body.titles.length > MAX_TITLES)
    return `titles must be a list of 1-${MAX_TITLES}`;
  for (const t of body.titles) {
    if (!KEY.test(t.key || "")) return "bad title key";
    if (!Array.isArray(t.streams) || !t.streams.length || t.streams.length > MAX_STREAMS)
      return `each title needs 1-${MAX_STREAMS} streams`;
    for (const s of t.streams) {
      if (!HEX64.test(s.hash || "")) return "stream hash must be 64 lower-case hex digits";
      if (!TYPES.has(s.type)) return "stream type must be video, audio or subtitle";
    }
  }
  return "";
}

export async function submit(env, body) {
  const err = validate(body);
  if (err) return { error: err, status: 400 };
  const who = await submitterId(env, body.install);
  const now = Math.floor(Date.now() / 1000);
  const stmts = [];
  let streams = 0;
  for (const t of body.titles) {
    const dur = Number(t.duration) || 0;
    for (const s of t.streams) {
      streams++;
      stmts.push(env.DB.prepare(
        `INSERT OR IGNORE INTO streams (disc_hash, title_key, stream_hash, type, codec, lang, duration, first_seen)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)`
      ).bind(body.disc_hash, t.key, s.hash, s.type, clean(s.codec), clean(s.lang, 8), dur, now));
      stmts.push(env.DB.prepare(
        `INSERT OR IGNORE INTO votes (disc_hash, title_key, stream_hash, submitter, backend, created)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6)`
      ).bind(body.disc_hash, t.key, s.hash, who, clean(t.backend, 48), now));
    }
  }
  await env.DB.batch(stmts);
  return { ok: true, titles: body.titles.length, streams };
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (request.method === "OPTIONS")
      return new Response(null, { headers: { "access-control-allow-origin": "*",
        "access-control-allow-methods": "GET, POST", "access-control-allow-headers": "content-type" } });
    if (url.pathname === "/health") return json({ ok: true });
    const m = url.pathname.match(/^\/v1\/discs\/([0-9A-Fa-f]{32})$/);
    if (m && request.method === "GET") {
      return json(await lookup(env, m[1].toUpperCase(), url.searchParams.get("me") || ""));
    }
    if (url.pathname === "/v1/submissions" && request.method === "POST") {
      const len = Number(request.headers.get("content-length") || 0);
      if (len > MAX_BODY) return json({ error: "too large" }, 413);
      let body;
      try {
        const text = await request.text();
        if (text.length > MAX_BODY) return json({ error: "too large" }, 413);
        body = JSON.parse(text);
      } catch {
        return json({ error: "invalid JSON" }, 400);
      }
      const { status = 200, ...res } = await submit(env, body);
      return json(res, status);
    }
    return json({ error: "not found" }, 404);
  },
};
