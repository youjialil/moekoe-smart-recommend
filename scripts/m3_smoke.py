#!/usr/bin/env -S uv run --quiet --with websocket-client python3
"""M3 end-to-end smoke test for the MoeKoe smart-recommend plugin.

Checks:
  1. Recommender unit test on a temp DB (synthetic 512-d CLAP-like vectors):
     5 familiar + 15 explore, unique items, artist<=2 / album<=1 / cluster<=8,
     snapshot <= 12 KB, intra-list cosine/diversity, daily cache + force/seed.
  2. Live DB/RPC: candidate pool present, today's snapshot valid, stats/constraints
     verified against SQLite (explore songs are unfamiliar / not in liked/history).
  3. Live UI: section M3 dataset + 20 rendered list rows (15 explore) + cached
     regenerate click via "生成推荐".
"""

import argparse
import json
import math
import os
import random
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections import Counter
from pathlib import Path

try:
    import websocket
except ImportError:
    print("missing dependency: websocket-client (run with: uv run --with websocket-client python3 scripts/m3_smoke.py)", file=sys.stderr)
    raise SystemExit(2)

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ID = "moekoe-smart-recommend"
HOST_ID = "engine"
DATA_DIR = Path(os.environ.get("MOEKOE_SMART_RECOMMEND_DATA_DIR") or os.path.expanduser("~/.local/share/moekoe-smart-recommend"))
VENV = Path(os.environ.get("MOEKOE_SMART_RECOMMEND_VENV") or DATA_DIR / "venv")
MODEL_DIR = Path(os.environ.get("MOEKOE_SMART_RECOMMEND_MODEL_DIR") or DATA_DIR / "models" / "clap-htsat-unfused")
HTTP_URL = "http://127.0.0.1:47610/rpc"
HTTP_TOKEN = "msr-local-http-v1"
DIM = 512

EVAL_SECTION = r"""
(() => {
  const host = document.querySelector('moekoe-smart-recommend');
  if (!host) return { found: false };
  const dataset = {};
  for (const [k, v] of Object.entries(host.dataset)) dataset[k] = v;
  const root = host.shadowRoot;
  const rows = root ? [...root.querySelectorAll('.msr-rec-item')] : [];
  const explore = rows.filter(r => r.classList.contains('explore'));
  const badge = root ? (root.querySelector('.msr-badge')?.textContent || '') : '';
  return {
    found: true,
    dataset,
    badge,
    rowCount: rows.length,
    exploreRowCount: explore.length,
    firstTitle: rows[0] ? (rows[0].querySelector('.msr-rec-title')?.textContent || '') : '',
    text: root ? root.textContent.replace(/\s+/g, ' ').trim() : '',
  };
})()
"""


def page_ws(port=9222):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=5) as r:
        targets = json.load(r)
    for t in targets:
        if t.get("type") == "page" and "index.html" in t.get("url", ""):
            return t["webSocketDebuggerUrl"]
    raise SystemExit("main page target not found on CDP port")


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

    def ev(self, expr, timeout_ms=30000):
        r = self.send("Runtime.evaluate", expression=expr, awaitPromise=True, returnByValue=True, timeout=timeout_ms)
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


def rpc(method, params=None, timeout=20):
    body = json.dumps({
        "token": HTTP_TOKEN,
        "id": f"m3-{time.time_ns()}",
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


def validate_snapshot_items(payload, label):
    items = payload.get("items") or []
    stats = payload.get("stats") or {}
    assert len(items) == 20, f"{label}: expected 20 items, got {len(items)}"
    hashes = [it.get("hash") for it in items]
    assert len(set(hashes)) == 20, f"{label}: duplicate hashes in snapshot"
    assert all((it.get("pos") == i + 1) for i, it in enumerate(items)), f"{label}: positions not 1..20"
    assert all(not it.get("explore") for it in items[:5]), f"{label}: positions 1..5 should be familiar"
    assert all(it.get("explore") for it in items[5:]), f"{label}: positions 6..20 should be explore"
    assert stats.get("familiar") == 5 and stats.get("explore") == 15, f"{label}: stats familiar/explore wrong: {stats}"
    artists = Counter(it.get("artist") for it in items if it.get("artist"))
    assert all(c <= 2 for c in artists.values()), f"{label}: artist constraint violated: {artists.most_common(5)}"
    albums = Counter(it.get("album") or it.get("album_id") for it in items if it.get("album") or it.get("album_id"))
    assert all(c <= 1 for c in albums.values()), f"{label}: album constraint violated: {albums.most_common(5)}"
    clusters = Counter(it.get("cluster") for it in items if it.get("cluster") is not None and it.get("cluster") >= 0)
    profile_k = (payload.get("profile") or {}).get("k") or 8
    cluster_cap = max(8, math.ceil(20 / max(1, profile_k)))
    assert all(c <= cluster_cap for c in clusters.values()), f"{label}: cluster constraint violated (cap {cluster_cap}): {clusters}"
    assert all(it.get("reason") and it.get("reason_id") for it in items), f"{label}: missing reason/reason_id"
    assert all(it.get("title") for it in items), f"{label}: missing title"
    assert stats.get("intra_list_cosine") is not None and stats["intra_list_cosine"] < 0.55, f"{label}: intra-list cosine too high: {stats}"
    if stats.get("intra_list_diversity") is not None:
        assert abs(stats["intra_list_diversity"] - (1.0 - stats["intra_list_cosine"])) < 0.01, f"{label}: diversity != 1 - cosine"
        assert stats["intra_list_diversity"] >= 0.45, f"{label}: diversity below 0.45: {stats}"
    profile = payload.get("profile") or {}
    assert "k" in profile, f"{label}: missing profile.k"
    return {
        "n": len(items),
        "hash_set": set(hashes),
        "artists": len(artists),
        "clusters": dict(clusters),
        "explore_hashes": [it["hash"] for it in items[5:]],
        "sources": dict(Counter(it.get("src", "clap") for it in items)),
        "stats": stats,
        "profile_k": profile.get("k"),
    }


def test_recommender_unit():
    tmp = tempfile.mkdtemp(prefix="msr-m3-unit-")
    env = dict(
        os.environ,
        MOEKOE_SMART_RECOMMEND_DATA_DIR=tmp,
        MOEKOE_SMART_RECOMMEND_VENV=str(VENV),
        MOEKOE_SMART_RECOMMEND_MODEL_DIR=str(MODEL_DIR),
    )
    proc = subprocess.Popen(
        [str(ROOT / "plugin" / "nativehost" / "run-host.sh")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
    )

    def call(method, params=None, timeout_s=60):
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
        rng = random.Random(4242)

        def norm(vec):
            length = math.sqrt(sum(x * x for x in vec)) or 1.0
            return [x / length for x in vec]

        centers = [norm([rng.gauss(0, 1) for _ in range(DIM)]) for _ in range(3)]
        songs = []
        for i in range(260):
            cid = i % 3
            vec = norm([centers[cid][d] * 0.78 + rng.gauss(0, 0.32) for d in range(DIM)])
            h = f"{i + 1:032X}"
            songs.append({
                "hash": h,
                "title": f"Song {i:03d}",
                "artist": f"Artist {i:03d}",
                "album": f"Album {i:03d}",
                "duration_ms": 200000,
                "bpm": 90 + (i % 40),
                "language": ["国语", "英语", "纯音乐"][cid],
                "genre": cid,
                "cover": "",
                "vec": vec,
            })
        liked = songs[:40]
        candidates = songs[40:]
        # sync liked + candidates through chunked RPCs (strip synthetic vec before RPC)
        liked_items = [{k: v for k, v in s.items() if k != "vec"} for s in liked]
        b = call("sync_begin", {"kind": "favorites", "meta": {"unit": True}})
        for i in range(0, len(liked_items), 8):
            call("sync_chunk", {"upload_id": b["upload_id"], "items": liked_items[i:i + 8]})
        call("sync_commit", {"upload_id": b["upload_id"]})

        b = call("sync_begin", {"kind": "candidates", "meta": {"unit": True}})
        cand_items = []
        for idx, s in enumerate(candidates):
            cand_items.append({
                "hash": s["hash"], "title": s["title"], "artist": s["artist"], "album": s["album"],
                "duration_ms": s["duration_ms"], "bpm": s["bpm"], "language": s["language"], "genre": s["genre"],
                "sources": ["rank:test"], "groups": [{"key": "rank:test", "pos": idx}], "best_rank": idx + 1,
                "popularity": max(0.2, 0.92 - idx * 0.01),
            })
        for i in range(0, len(cand_items), 8):
            call("sync_chunk", {"upload_id": b["upload_id"], "items": cand_items[i:i + 8]})
        call("sync_commit", {"upload_id": b["upload_id"]})

        # insert synthetic CLAP embeddings directly into temp SQLite
        db = os.path.join(tmp, "recommend.db")
        conn = sqlite3.connect(db, timeout=10)
        now_ms = int(time.time() * 1000)
        for s in songs:
            blob = struct.pack("<" + "f" * DIM, *s["vec"])
            conn.execute(
                "INSERT OR REPLACE INTO embeddings(hash, dim, vec, source, model, model_version, metadata_hash, clip_start_ms, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (s["hash"], DIM, blob, "clap", "unit-test", "v1", "meta", 0, now_ms, now_ms),
            )
        conn.commit()
        conn.close()

        res1 = call("recommend_build", {"force": False, "seed": 12345})
        snap = res1["snapshot"]
        assert res1.get("cached") is False, f"first build should not be cached: {res1.get('cached')}"
        assert res1.get("size_bytes", 0) <= 12000, f"snapshot > 12 KB: {res1.get('size_bytes')}"
        assert snap.get("seed") == 12345, f"seed not preserved: {snap.get('seed')}"
        v1 = validate_snapshot_items(snap, "unit")
        gen1 = snap.get("generated_at")

        time.sleep(0.05)
        res2 = call("recommend_build", {"force": False})
        assert res2.get("cached") is True, "second same-day build should return cached snapshot"
        assert res2["snapshot"].get("generated_at") == gen1, "cached snapshot changed generated_at"

        res3 = call("recommend_build", {"force": True, "seed": 54321})
        assert res3.get("cached") is False, "force build should not be cached"
        assert res3["snapshot"].get("seed") == 54321, f"force seed wrong: {res3['snapshot'].get('seed')}"
        assert res3.get("size_bytes", 0) <= 12000, f"force snapshot > 12 KB: {res3.get('size_bytes')}"
        validate_snapshot_items(res3["snapshot"], "unit-force")
        info = call("recommend_info")
        assert info["counts"]["candidates"] == len(candidates), f"candidate count wrong: {info['counts']}"
        return {
            "unit_candidates": len(candidates),
            "unit_liked": len(liked),
            "k": v1["profile_k"],
            "sources": v1["sources"],
            "intra_list_cosine": v1["stats"].get("intra_list_cosine"),
            "intra_list_diversity": v1["stats"].get("intra_list_diversity"),
            "size_bytes": res1.get("size_bytes"),
            "cached_second_call": res2.get("cached"),
            "force_seed": res3["snapshot"].get("seed"),
            "force_size_bytes": res3.get("size_bytes"),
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
    args = parser.parse_args()
    results = {}

    print("[1/4] recommender unit test (temp DB, synthetic vectors) ...", flush=True)
    unit = test_recommender_unit()
    results["unit"] = unit
    print(f"      PASS 20 items (5+15), constraints ok, cosine={unit['intra_list_cosine']} diversity={unit['intra_list_diversity']} size={unit['size_bytes']}B")
    print(f"           cache hit on 2nd call={unit['cached_second_call']}, force seed={unit['force_seed']} size={unit['force_size_bytes']}B")

    cdp = CDP(args.port)
    try:
        print("[2/4] live candidate pool + snapshot RPC validation ...", flush=True)
        exts = cdp.ev("(async () => await window.electronAPI.getExtensions())()")
        ext = next((e for e in (exts.get("extensions") or []) if e.get("pluginId") == PLUGIN_ID), None)
        if not ext or not ext.get("enabled"):
            raise AssertionError("plugin not loaded/enabled")
        sec = wait_for(
            lambda: (s := section_state(cdp)) and s["dataset"].get("nativeStatus") == "online" and s["dataset"].get("candCount") not in (None, "", "0") and s,
            20, 0.5, "M3 section with candidate pool",
        )
        ds = sec["dataset"]
        hv = ds.get("hostVersion") or ""
        try:
            ver_ok = tuple(int(x) for x in hv.split(".")[:2]) >= (0, 4)
        except Exception:
            ver_ok = False
        if not ver_ok:
            raise AssertionError(f"host version not M3 (0.4+): {hv}")

        status = rpc("status")
        db_path = status["db_path"]
        info = rpc("recommend_info")
        if info["counts"]["candidates"] <= 0 or info["counts"]["candidate_groups"] <= 0:
            raise AssertionError(f"candidate pool empty: {info['counts']}")
        snap_resp = rpc("get_snapshot")
        if not snap_resp.get("snapshot"):
            raise AssertionError("no live snapshot; click 生成推荐 first")
        snap = snap_resp["snapshot"]
        summary = validate_snapshot_items(snap, "live")
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            liked = {r[0] for r in conn.execute("SELECT hash FROM liked_songs")}
            hist = {r[0] for r in conn.execute("SELECT hash FROM history_entries")}
            row = conn.execute("SELECT payload FROM snapshots WHERE date = ?", (snap["date"],)).fetchone()
            if not row:
                raise AssertionError("snapshot row missing in SQLite")
            size_bytes = len(row[0].encode("utf-8"))
            if size_bytes > 12000:
                raise AssertionError(f"live snapshot > 12 KB: {size_bytes}")
            for h in summary["explore_hashes"]:
                if h in liked or h in hist:
                    raise AssertionError(f"explore item is already liked/history: {h}")
        finally:
            conn.close()
        results["live"] = {
            "snapshot_date": snap["date"],
            "seed": snap.get("seed"),
            "algorithm": snap.get("algorithm"),
            "size_bytes": size_bytes,
            "items": summary["n"],
            "artists": summary["artists"],
            "clusters": summary["clusters"],
            "embedding_sources": summary["sources"],
            "stats": summary["stats"],
            "profile_k": summary["profile_k"],
            "candidates": info["counts"]["candidates"],
            "candidate_groups": info["counts"]["candidate_groups"],
        }
        print(f"      PASS snapshot {snap['date']} seed={snap.get('seed')} size={size_bytes}B candidates={info['counts']['candidates']} groups={info['counts']['candidate_groups']}")
        print(f"           artists={summary['artists']} clusters={len(summary['clusters'])} cosine={summary['stats']['intra_list_cosine']} diversity={summary['stats']['intra_list_diversity']} sources={summary['sources']}")

        print("[3/4] live UI snapshot list + cached regenerate click ...", flush=True)
        if sec.get("badge") != "M3":
            raise AssertionError(f"section badge not M3: {sec.get('badge')}")
        if sec.get("rowCount") != 20 or sec.get("exploreRowCount") != 15:
            raise AssertionError(f"UI rows wrong: total={sec.get('rowCount')} explore={sec.get('exploreRowCount')}")
        if sec.get("firstTitle") not in snap["items"][0]["title"] and snap["items"][0]["title"] not in sec.get("firstTitle", ""):
            raise AssertionError(f"UI first title mismatch: {sec.get('firstTitle')} vs {snap['items'][0]['title']}")
        if ds.get("snapItems") != "20" or ds.get("snapFamiliar") != "5" or ds.get("snapExplore") != "15":
            raise AssertionError(f"UI dataset snapshot attrs wrong: {ds.get('snapItems')}/{ds.get('snapFamiliar')}/{ds.get('snapExplore')}")
        gen_before = snap.get("generated_at")
        click = click_action(cdp, "recommend")
        if not click.get("clicked"):
            raise AssertionError(f"recommend button not clickable (busy?): {click}")

        def cached_done():
            s = section_state(cdp)
            if not s:
                return None
            d = s["dataset"]
            if d.get("recommendStatus") == "error":
                raise AssertionError(f"UI recommend failed: {d.get('recommendError')}")
            if d.get("recommendStatus") == "done" and d.get("snapItems") == "20":
                return s
            return None

        wait_for(cached_done, 30, 0.5, "cached recommend done")
        snap2 = rpc("get_snapshot")["snapshot"]
        if snap2.get("generated_at") != gen_before:
            raise AssertionError("cached regenerate changed snapshot generated_at")
        print(f"      PASS UI renders 20 rows (15 explore, badge M3); cached regenerate kept generated_at={gen_before}")

        print("[4/4] result summary ...", flush=True)
        print("\nM3 SMOKE: ALL PASS")
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0
    except Exception as err:
        print(f"\nM3 SMOKE: FAIL — {err}", file=sys.stderr)
        try:
            print(json.dumps({"href": cdp.ev("location.href"), "section": section_state(cdp)}, ensure_ascii=False, indent=2)[:4000], file=sys.stderr)
        except Exception as derr:
            print(f"(debug dump failed: {derr})", file=sys.stderr)
        return 1
    finally:
        cdp.close()


if __name__ == "__main__":
    raise SystemExit(main())
