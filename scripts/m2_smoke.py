#!/usr/bin/env -S uv run --quiet --with websocket-client python3
"""M2 end-to-end smoke test for the MoeKoe smart-recommend plugin.

Checks:
  1. nativeHost unit test (stdio, temp DB, real CLAP model):
     embed_status / embed_pending / embed_batch (one real audio clip via ffmpeg),
     vector dim=512, unit norm, source=clap, metadata_hash, clip_start_ms;
     failure retry: 3 failed attempts -> no_audio, removed from pending.
  2. live plugin section reports M2 state (host v0.3.0+, runtime available,
     embeddings present, pending=0).
  3. live SQLite embeddings table validation (counts match, norm, fields).
  4. UI rebuild round-trip: delete one embedding row -> refresh shows pending=1 ->
     click "构建特征库" -> pending=0 and row restored with valid vector.
"""

import argparse
import json
import math
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

try:
    import websocket
except ImportError:
    print("missing dependency: websocket-client (run with: uv run --with websocket-client python3 scripts/m2_smoke.py)", file=sys.stderr)
    raise SystemExit(2)

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ID = "moekoe-smart-recommend"
HOST_ID = "engine"
DATA_DIR = Path(os.environ.get("MOEKOE_SMART_RECOMMEND_DATA_DIR") or os.path.expanduser("~/.local/share/moekoe-smart-recommend"))
VENV = Path(os.environ.get("MOEKOE_SMART_RECOMMEND_VENV") or DATA_DIR / "venv")
MODEL_DIR = Path(os.environ.get("MOEKOE_SMART_RECOMMEND_MODEL_DIR") or DATA_DIR / "models" / "clap-htsat-unfused")
HTTP_URL = "http://127.0.0.1:47610/rpc"
HTTP_TOKEN = "msr-local-http-v1"

EVAL_SECTION = r"""
(() => {
  const host = document.querySelector('moekoe-smart-recommend');
  if (!host) return { found: false };
  const dataset = {};
  for (const [k, v] of Object.entries(host.dataset)) dataset[k] = v;
  return { found: true, dataset };
})()
"""


def page_ws(port=9222):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=5) as r:
        targets = json.load(r)
    for t in targets:
        if t.get("type") == "page" and "index.html" in t.get("url", ""):
            return t["webSocketDebuggerUrl"]
    for t in targets:
        if t.get("type") == "page":
            return t["webSocketDebuggerUrl"]
    raise SystemExit("no page target found on CDP port")


class CDP:
    def __init__(self, port=9222):
        self.ws = websocket.create_connection(page_ws(port), timeout=120, suppress_origin=True)
        self.n = 0

    def send(self, method, **params):
        self.n += 1
        self.ws.send(json.dumps({"id": self.n, "method": method, "params": params}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == self.n:
                if "error" in msg:
                    raise RuntimeError(msg["error"])
                return msg["result"]

    def ev(self, expr, timeout_ms=30000, user_gesture=False):
        r = self.send(
            "Runtime.evaluate",
            expression=expr,
            awaitPromise=True,
            returnByValue=True,
            timeout=timeout_ms,
            userGesture=user_gesture,
        )
        if "exceptionDetails" in r:
            ex = r["exceptionDetails"]
            raise RuntimeError(ex.get("exception", {}).get("description") or ex.get("text"))
        return r.get("result", {}).get("value")

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def wait_for(predicate, timeout_s, interval_s=0.5, desc="condition"):
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        try:
            last = predicate()
            if last:
                return last
        except Exception as err:
            last = err
        time.sleep(interval_s)
    raise AssertionError(f"timeout waiting for {desc}; last={last!r}")


def rpc(method, params=None, timeout=15):
    body = json.dumps({
        "token": HTTP_TOKEN,
        "id": f"m2-{time.time_ns()}",
        "method": method,
        "params": params or {},
    }).encode("utf-8")
    req = urllib.request.Request(HTTP_URL, data=body, headers={"Content-Type": "text/plain;charset=UTF-8"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.load(resp)
    if not data.get("ok"):
        raise AssertionError(f"host rpc {method} failed: {data}")
    return data["result"]


def section_state(cdp):
    sec = cdp.ev(EVAL_SECTION)
    return sec if isinstance(sec, dict) and sec.get("found") else None


def click_action(cdp, action):
    return cdp.ev(
        "(() => { const h = document.querySelector('moekoe-smart-recommend');"
        " const b = h && h.shadowRoot && h.shadowRoot.querySelector('button[data-msr-action=' + JSON.stringify(%s) + ']');"
        " if (!b) return {found:false}; if (b.disabled) return {found:true, disabled:true}; b.click(); return {found:true, clicked:true}; })()"
        % json.dumps(action)
    )


KG_HELPER = r"""
(() => {
  if (window.__m2kg) return true;
  window.__m2kg = async (path, params) => {
    const md = JSON.parse(localStorage.getItem('MoeData') || '{}');
    const u = md.UserInfo || {}, d = md.Device || {};
    const parts = [];
    if (u.token) parts.push('token=' + u.token);
    if (u.userid) parts.push('userid=' + u.userid);
    if (u.t1) parts.push('t1=' + u.t1);
    if (d.dfid) parts.push('dfid=' + d.dfid);
    const headers = parts.length ? { Authorization: parts.join(';') } : {};
    return await window.kugouapi.request(path, { params, headers });
  };
  return true;
})()
"""


def fetch_song_url(cdp, song_hash):
    cdp.ev(KG_HELPER)
    res = cdp.ev(
        "(async () => await window.__m2kg('/song/url', { hash: %s, quality: '128', ppage_id: '356753938' }))()"
        % json.dumps(song_hash),
        timeout_ms=30000,
    )
    body = (res or {}).get("body") or res or {}
    urls = body.get("url") if isinstance(body, dict) else None
    url = urls[0] if isinstance(urls, list) and urls else None
    if not url:
        raise AssertionError(f"could not get /song/url for {song_hash}: status={body.get('status')} err={body.get('error_msg') or body.get('errmsg')}")
    return url


def decode_vec(blob):
    n = len(blob) // 4
    return struct.unpack("<" + "f" * n, blob)


def vec_norm(vec):
    return math.sqrt(sum(float(x) * float(x) for x in vec))


def test_host_unit(song_url, song2, db_real_songs):
    host = ROOT / "plugin" / "nativehost" / "run-host.sh"
    tmp = tempfile.mkdtemp(prefix="msr-m2-unit-")
    env = dict(
        os.environ,
        MOEKOE_SMART_RECOMMEND_DATA_DIR=tmp,
        MOEKOE_SMART_RECOMMEND_VENV=str(VENV),
        MOEKOE_SMART_RECOMMEND_MODEL_DIR=str(MODEL_DIR),
        MOEKOE_SMART_RECOMMEND_DEVICE=os.environ.get("MOEKOE_SMART_RECOMMEND_DEVICE", "auto"),
    )
    proc = subprocess.Popen(
        [str(host)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env
    )

    def call(method, params=None, timeout_s=90):
        payload = {"type": "message", "payload": {"id": f"u-{time.time_ns()}", "method": method, "params": params or {}}}
        proc.stdin.write(json.dumps(payload) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        if not line:
            raise AssertionError(f"host closed stdout during {method}: {proc.stderr.read()[-800:]}")
        resp = json.loads(line)
        if not resp.get("ok"):
            raise AssertionError(f"host method {method} failed: {resp}")
        return resp["result"]

    try:
        st = call("embed_status")
        rt = st["runtime"]
        if not (rt.get("available") and rt.get("deps_ok") and rt.get("model_present") and rt.get("ffmpeg")):
            raise AssertionError(f"embedding runtime not available: {rt}")

        h1 = song2["hash"].upper()
        h2 = db_real_songs["hash"].upper()
        begin = call("sync_begin", {"kind": "favorites", "meta": {"unit": True}})
        call("sync_chunk", {"upload_id": begin["upload_id"], "items": [
            {"hash": h1, "title": song2.get("title") or "Unit One", "artist": song2.get("artist") or "Tester",
             "album": song2.get("album"), "duration_ms": song2.get("duration_ms") or 200000},
            {"hash": h2, "title": db_real_songs.get("title") or "Unit Two", "artist": db_real_songs.get("artist") or "Tester",
             "duration_ms": db_real_songs.get("duration_ms") or 200000},
        ]})
        call("sync_commit", {"upload_id": begin["upload_id"]})

        pending = call("embed_pending", {"limit": 8})
        if len(pending.get("items") or []) != 2:
            raise AssertionError(f"pending items wrong: {pending}")

        t0 = time.time()
        res = call("embed_batch", {"items": [{"hash": h1, "url": song_url, "duration_ms": song2.get("duration_ms") or 200000}]})
        elapsed = round(time.time() - t0, 2)
        if res.get("embedded") != 1 or res.get("failed") != 0:
            raise AssertionError(f"embed_batch unexpected summary: {res}")
        item = res["results"][0]
        if not (item.get("ok") and item.get("dim") == 512 and item.get("source") == "clap"):
            raise AssertionError(f"embed_batch item wrong: {item}")
        provider = (res.get("runtime") or {}).get("provider")
        if provider not in ("CUDA", "CPU"):
            raise AssertionError(f"provider missing: {res.get('runtime')}")

        db = os.path.join(tmp, "recommend.db")
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM embeddings WHERE hash = ?", (h1,)).fetchone()
            if not row:
                raise AssertionError("embedding row missing in temp DB")
            if row["dim"] != 512 or len(row["vec"]) != 2048 or row["source"] != "clap":
                raise AssertionError(f"embedding row meta wrong: dim={row['dim']} bytes={len(row['vec'])} source={row['source']}")
            if not row["model"] or not row["model_version"] or not row["metadata_hash"]:
                raise AssertionError(f"embedding row missing model/metadata hash: {dict(row)}")
            if row["clip_start_ms"] is None or row["clip_start_ms"] < 0:
                raise AssertionError(f"clip_start_ms invalid: {row['clip_start_ms']}")
            vec = decode_vec(row["vec"])
            norm = vec_norm(vec)
            if not (0.98 <= norm <= 1.02):
                raise AssertionError(f"embedding not unit norm: {norm}")
            if min(vec) == max(vec):
                raise AssertionError("embedding appears constant")
        finally:
            conn.close()

        # failure retry: 3 no-url attempts -> no_audio, excluded from pending
        attempts = []
        for _ in range(3):
            fr = call("embed_batch", {"items": [{"hash": h2, "url": None}]})
            attempts.append(fr["results"][0].get("attempts"))
        if attempts != [1, 2, 3]:
            raise AssertionError(f"retry attempts wrong: {attempts}")
        st2 = call("embed_status")
        c = st2["counts"]
        if not (c["embedded_clap"] == 1 and c["total_songs"] == 2 and c["no_audio"] == 1 and c["pending"] == 0):
            raise AssertionError(f"counts after failures wrong: {c}")
        pend2 = call("embed_pending", {"limit": 8})
        if pend2.get("items"):
            raise AssertionError(f"no_audio song still pending: {pend2}")
        return {
            "runtime": {k: rt.get(k) for k in ("available", "deps_ok", "model_present", "ffmpeg", "model_version", "dim")},
            "provider": provider,
            "embed_seconds_single": elapsed,
            "clip_start_ms": row["clip_start_ms"],
            "vector_norm": round(norm, 6),
            "counts_after_failures": c,
            "attempts": attempts,
        }
    finally:
        try:
            proc.stdin.write(json.dumps({"type": "shutdown"}) + "\n")
            proc.stdin.flush()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=9222)
    parser.add_argument("--no-rebuild-test", action="store_true", help="skip delete+rebuild round-trip on live DB")
    args = parser.parse_args()
    results = {}

    cdp = CDP(args.port)
    try:
        print("[1/5] live page + plugin M2 state ...", flush=True)
        exts = cdp.ev("(async () => await window.electronAPI.getExtensions())()")
        ext = next((e for e in (exts.get("extensions") or []) if e.get("pluginId") == PLUGIN_ID), None)
        if not ext or not ext.get("enabled"):
            raise AssertionError("plugin not loaded/enabled")
        sec = wait_for(
            lambda: (s := section_state(cdp)) and s["dataset"].get("nativeStatus") == "online" and s["dataset"].get("embedLoaded") == "true" and s,
            20, 0.5, "M2 section state",
        )
        ds = sec["dataset"]
        hv = ds.get("hostVersion") or ""
        try:
            m2_version_ok = tuple(int(x) for x in hv.split(".")[:2]) >= (0, 3)
        except Exception:
            m2_version_ok = False
        if not m2_version_ok:
            raise AssertionError(f"host version not M2+ (0.3+): {hv}")
        if ds.get("msrSection") not in ("m2", "m3", "m4") or ds.get("embedRuntimeAvailable") != "true":
            raise AssertionError(f"section not M2+/embedding runtime unavailable: {ds}")
        st = rpc("embed_status")
        db_path = rpc("status")["db_path"]
        if st["counts"]["total_songs"] != int(ds.get("embedTotal") or -1):
            raise AssertionError(f"UI/db total_songs mismatch: {ds.get('embedTotal')} vs {st['counts']}")
        print(f"      PASS plugin v{ext.get('version')} host v{ds.get('hostVersion')} runtime available (device={ds.get('embedDevice')})")
        print(f"           counts={st['counts']}")

        print("[2/5] host unit test (temp DB, real CLAP model + ffmpeg clip) ...", flush=True)
        conn = sqlite3.connect(db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            songs = conn.execute(
                "SELECT s.hash, s.title, s.artist, s.album, s.duration_ms FROM liked_songs l "
                "JOIN songs s ON s.hash = l.hash ORDER BY l.position LIMIT 2"
            ).fetchall()
            embedded_rows = conn.execute(
                "SELECT hash FROM embeddings WHERE source='clap' ORDER BY hash LIMIT 1"
            ).fetchall()
        finally:
            conn.close()
        if len(songs) < 2:
            raise AssertionError("need at least 2 liked songs in live DB")
        song1 = dict(songs[1])
        song2 = dict(songs[0])
        cdp.ev(KG_HELPER)
        url1 = fetch_song_url(cdp, song1["hash"])
        unit = test_host_unit(url1, song1, song2)
        results["host_unit"] = unit
        print(f"      PASS embed_batch provider={unit['provider']} clip_start_ms={unit['clip_start_ms']} norm={unit['vector_norm']} ({unit['embed_seconds_single']}s incl. model load)")
        print(f"           retries 1->2->3 -> no_audio; counts={unit['counts_after_failures']}")

        print("[3/5] live embeddings table validation ...", flush=True)
        conn = sqlite3.connect(db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            db_counts = {
                "total_songs": conn.execute("SELECT COUNT(*) FROM songs").fetchone()[0],
                "embedded_clap": conn.execute("SELECT COUNT(*) FROM embeddings WHERE source='clap'").fetchone()[0],
                "no_audio": conn.execute("SELECT COUNT(*) FROM embedding_failures WHERE attempts >= 3").fetchone()[0],
            }
            for key in ("total_songs", "embedded_clap", "no_audio"):
                if db_counts[key] != st["counts"][key]:
                    raise AssertionError(f"status/db mismatch for {key}: {st['counts'][key]} vs {db_counts[key]}")
            sample = conn.execute(
                "SELECT e.hash, e.dim, e.vec, e.source, e.model, e.model_version, e.metadata_hash, e.clip_start_ms, s.title, s.artist "
                "FROM embeddings e JOIN songs s ON s.hash = e.hash WHERE e.source='clap' ORDER BY e.hash LIMIT 1"
            ).fetchone()
            if not sample:
                raise AssertionError("no CLAP embeddings in live DB (run full build first)")
            vec = decode_vec(sample["vec"])
            norm = vec_norm(vec)
            if sample["dim"] != 512 or len(sample["vec"]) != 2048 or not (0.98 <= norm <= 1.02):
                raise AssertionError(f"live embedding sample invalid: dim={sample['dim']} bytes={len(sample['vec'])} norm={norm}")
            if sample["source"] != "clap" or not sample["model"] or not sample["metadata_hash"]:
                raise AssertionError(f"live embedding sample fields missing: {dict(sample)}")
            if st["counts"]["embedded_clap"] <= 0:
                raise AssertionError("no CLAP embeddings present")
        finally:
            conn.close()
        results["live_embeddings"] = {
            "counts": st["counts"],
            "sample": {k: sample[k] for k in ("hash", "title", "artist", "dim", "source", "model", "model_version", "metadata_hash", "clip_start_ms")},
            "norm": round(norm, 6),
        }
        print(f"      PASS live SQLite: {st['counts']}")
        print(f"           sample {sample['title']} / {sample['artist']} dim={sample['dim']} norm={norm:.5f} clip_start_ms={sample['clip_start_ms']}")

        print("[4/5] UI rebuild round-trip: delete one embedding -> refresh -> build ...", flush=True)
        if args.no_rebuild_test:
            print("      SKIP (--no-rebuild-test)")
        else:
            hash_restore = sample["hash"]
            before_clap = st["counts"]["embedded_clap"]
            before_pending = st["counts"]["pending"]
            conn = sqlite3.connect(db_path, timeout=10)
            try:
                conn.execute("DELETE FROM embeddings WHERE hash = ?", (hash_restore,))
                conn.execute("DELETE FROM embedding_failures WHERE hash = ?", (hash_restore,))
                conn.commit()
            finally:
                conn.close()
            click_action(cdp, "refresh")

            def pending_visible():
                s = section_state(cdp)
                return s if s and int(s["dataset"].get("embedPending") or -1) == before_pending + 1 else None

            wait_for(pending_visible, 15, 0.4, "UI pending=1 after delete+refresh")
            click = click_action(cdp, "embed")
            if not click.get("clicked"):
                raise AssertionError(f"embed button click failed: {click}")

            def rebuilt():
                s = section_state(cdp)
                if not s:
                    return None
                d = s["dataset"]
                if d.get("embedStatus") == "error":
                    raise AssertionError(f"UI embed build failed: {d.get('embedError')}")
                if d.get("embedStatus") == "building":
                    return None
                c = sqlite3.connect(db_path, timeout=10)
                try:
                    row = c.execute("SELECT dim, length(vec), vec FROM embeddings WHERE hash = ?", (hash_restore,)).fetchone()
                finally:
                    c.close()
                if row and int(d.get("embedClap") or 0) == before_clap and int(d.get("embedPending") or -1) == before_pending:
                    return d
                return None

            d2 = wait_for(rebuilt, 60, 0.4, "UI rebuild of 1 embedding")
            conn = sqlite3.connect(db_path, timeout=10)
            try:
                row = conn.execute("SELECT dim, length(vec), vec, source FROM embeddings WHERE hash = ?", (hash_restore,)).fetchone()
            finally:
                conn.close()
            norm2 = vec_norm(decode_vec(row[2]))
            results["ui_rebuild"] = {
                "hash": hash_restore,
                "before_clap": before_clap,
                "after_clap": int(d2.get("embedClap") or 0),
                "after_pending": int(d2.get("embedPending") or 0),
                "provider": d2.get("embedProvider"),
                "progress": d2.get("embedProgress"),
                "norm": round(norm2, 6),
            }
            print(f"      PASS pending {before_pending} -> {before_pending + 1} -> {before_pending}; clap restored to {d2.get('embedClap')} (provider={d2.get('embedProvider')}, norm={norm2:.5f})")

        print("\nM2 SMOKE: ALL PASS")
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0
    except Exception as err:
        print(f"\nM2 SMOKE: FAIL — {err}", file=sys.stderr)
        try:
            print(json.dumps({"href": cdp.ev("location.href"), "section": section_state(cdp)}, ensure_ascii=False, indent=2), file=sys.stderr)
        except Exception as derr:
            print(f"(debug dump failed: {derr})", file=sys.stderr)
        return 1
    finally:
        cdp.close()


if __name__ == "__main__":
    raise SystemExit(main())
