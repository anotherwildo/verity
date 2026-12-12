// Runs the Worker against an in-memory SQLite database that behaves like D1.
// node --test server/verity-db/test/worker.test.mjs   (Node 22+)
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import worker from "../src/index.js";

function d1() {
  const db = new DatabaseSync(":memory:");
  db.exec(readFileSync(new URL("../schema.sql", import.meta.url), "utf8"));
  const stmt = (sql, args = []) => ({
    bind: (...a) => stmt(sql, a),
    all: async () => ({ results: db.prepare(sql).all(...args) }),
    run: async () => db.prepare(sql).run(...args),
  });
  return { prepare: (sql) => stmt(sql), batch: async (list) => Promise.all(list.map((s) => s.run())) };
}

const env = { DB: d1(), SALT: "test-salt" };
const DISC = "2718441B43310DE275CC653CA9E1C8F8";
const V = "a".repeat(64), A = "b".repeat(64), A2 = "c".repeat(64);
const call = (method, path, body) =>
  worker.fetch(new Request(`https://db.example${path}`, {
    method, body: body && JSON.stringify(body), headers: { "content-type": "application/json" },
  }), env).then(async (r) => ({ status: r.status, data: await r.json() }));

const rip = (install, audio = A) => ({
  install, disc_hash: DISC,
  titles: [{ key: "00022.mpls|14", duration: 1545.3, backend: "MakeMKV v2.1.0",
             streams: [{ type: "video", codec: "h264", hash: V }, { type: "audio", codec: "pcm", lang: "eng", hash: audio }] }],
});

test("health", async () => {
  assert.deepEqual((await call("GET", "/health")).data, { ok: true });
});

test("submissions are counted per install, and your own don't count for you", async () => {
  assert.equal((await call("POST", "/v1/submissions", rip("install-one-1234"))).data.streams, 2);
  await call("POST", "/v1/submissions", rip("install-one-1234"));          // repeat: no extra vote
  await call("POST", "/v1/submissions", rip("install-two-1234"));
  await call("POST", "/v1/submissions", rip("install-three-12", A2));       // different audio
  const all = (await call("GET", `/v1/discs/${DISC}`)).data.titles["00022.mpls|14"];
  assert.equal(all.streams[V].count, 3);
  assert.equal(all.streams[A].count, 2);
  assert.equal(all.streams[A2].count, 1);
  const mine = (await call("GET", `/v1/discs/${DISC.toLowerCase()}?me=install-one-1234`)).data.titles["00022.mpls|14"];
  assert.equal(mine.streams[V].count, 2);
  assert.equal(mine.streams[A].count, 1);
});

test("unknown discs are empty and bad input is refused", async () => {
  assert.deepEqual((await call("GET", `/v1/discs/${"0".repeat(32)}`)).data.titles, {});
  for (const bad of [
    { ...rip("install-x-12345"), disc_hash: "nope" },
    { ...rip("short") },
    { ...rip("install-x-12345"), titles: [{ key: "x; DROP", streams: [{ type: "video", hash: V }] }] },
    { ...rip("install-x-12345"), titles: [{ key: "1", streams: [{ type: "data", hash: V }] }] },
  ]) {
    const r = await call("POST", "/v1/submissions", bad);
    assert.equal(r.status, 400, JSON.stringify(r.data));
  }
  assert.equal((await call("GET", "/v1/nothing")).status, 404);
});
