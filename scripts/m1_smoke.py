#!/usr/bin/env -S uv run --quiet --with websocket-client python3
"""M1 end-to-end smoke test for the MoeKoe smart-recommend plugin.

Checks:
  1. nativeHost unit test over stdio with a temp data dir:
     ping, chunked sync (favorites), ingest_play (skip/complete/repeat/dedupe), status
  2. live plugin is loaded, nativeHost online (v0.2.0+), records the M1 dataset
  3. click "同步数据" in the homepage section -> kugouapi data lands in SQLite:
     playlists, liked songs, history entries, with valid normalized fields
  4. real playback via PlayerControl.addSongToQueue + pause -> a plays row with
     accurate ms_played / skipped / completed is stored, UI counters refresh
"""

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

try:
    import websocket
except ImportError:
    print("missing dependency: websocket-client (run with: uv run --with websocket-client python3 scripts/m1_smoke.py)", file=sys.stderr)
    raise SystemExit(2)

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ID = "moekoe-smart-recommend"
HOST_ID = "engine"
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


def rpc(method, params=None, timeout=10):
    body = json.dumps({
        "token": HTTP_TOKEN,
        "id": f"smoke-{time.time_ns()}",
        "method": method,
        "params": params or {},
    }).encode("utf-8")
    req = urllib.request.Request(HTTP_URL, data=body, headers={"Content-Type": "text/plain;charset=UTF-8"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.load(resp)
    if not data.get("ok"):
        raise AssertionError(f"host rpc {method} failed: {data}")
    return data["result"]


def test_host_unit():
    host = ROOT / "plugin" / "nativehost" / "host.py"
    tmp = tempfile.mkdtemp(prefix="msr-m1-unit-")
    env = dict(os.environ, MOEKOE_SMART_RECOMMEND_DATA_DIR=tmp)
    proc = subprocess.Popen(
        [str(host)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )

    def call(method, params=None):
        payload = {
            "type": "message",
            "payload": {"id": f"u-{time.time_ns()}", "method": method, "params": params or {}},
        }
        proc.stdin.write(json.dumps(payload) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        if not line:
            raise AssertionError(f"host closed stdout during {method}: {proc.stderr.read()[-500:]}")
        resp = json.loads(line)
        if not resp.get("ok"):
            raise AssertionError(f"host method {method} failed: {resp}")
        return resp["result"]

    try:
        pong = call("ping")
        host_version = pong.get("host_version", "")
        try:
            version_ok = tuple(int(x) for x in host_version.split(".")[:2]) >= (0, 2)
        except Exception:
            version_ok = False
        if not (pong.get("pong") is True and version_ok):
            raise AssertionError(f"unexpected ping result: {pong}")

        f1, f2 = "11" * 16, "22" * 16
        begin = call("sync_begin", {"kind": "favorites", "meta": {"unit": True}})
        upload_id = begin["upload_id"]
        chunk = call("sync_chunk", {"upload_id": upload_id, "items": [
            {"hash": f1, "title": "Unit One", "artist": "Tester", "duration_ms": 120000, "collecttime": 1},
        ]})
        if chunk.get("received") != 1:
            raise AssertionError(f"chunk receive mismatch: {chunk}")
        chunk = call("sync_chunk", {"upload_id": upload_id, "items": [
            {"hash": f2, "title": "Unit Two", "artist": "Tester", "duration_ms": 180000},
        ]})
        if chunk.get("received") != 2:
            raise AssertionError(f"chunk receive mismatch: {chunk}")
        commit = call("sync_commit", {"upload_id": upload_id})
        if commit.get("count") != 2:
            raise AssertionError(f"favorites commit count mismatch: {commit}")

        p1 = call("ingest_play", {"play": {
            "event_id": "unit-play-1", "hash": f1, "started_at": 1700000000000,
            "ms_played": 10000, "duration_ms": 120000, "source": "unit",
        }})
        if not (p1["skipped"] is True and p1["completed"] is False and p1["repeat_index"] == 0):
            raise AssertionError(f"skip classification wrong: {p1}")
        p2 = call("ingest_play", {"play": {
            "event_id": "unit-play-2", "hash": f1, "started_at": 1700000100000,
            "ms_played": 110000, "duration_ms": 120000, "source": "unit",
        }})
        if not (p2["skipped"] is False and p2["completed"] is True and p2["repeat_index"] == 1):
            raise AssertionError(f"complete/repeat classification wrong: {p2}")
        dup = call("ingest_play", {"play": {
            "event_id": "unit-play-1", "hash": f1, "started_at": 1700000000000,
            "ms_played": 10000, "duration_ms": 120000,
        }})
        if dup.get("duplicate") is not True:
            raise AssertionError(f"dedupe failed: {dup}")
        st = call("status")
        if st["counts"]["plays"] != 2 or st["counts"]["liked_songs"] != 2 or st["counts"]["songs"] != 2:
            raise AssertionError(f"unit status counts wrong: {st}")
        return {
            "host_version": pong["host_version"],
            "counts": st["counts"],
            "skip": p1,
            "complete": p2,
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


def get_extensions(cdp):
    data = cdp.ev("(async () => { try { return await window.electronAPI.getExtensions(); } catch (e) { return { error: String(e) }; } })()")
    if not isinstance(data, dict) or not data.get("success"):
        raise AssertionError(f"getExtensions failed: {data}")
    return data.get("extensions", [])


def find_plugin(exts):
    for ext in exts:
        if ext.get("pluginId") == PLUGIN_ID or ext.get("directory") == PLUGIN_ID:
            return ext
    return None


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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=9222)
    parser.add_argument("--keep-test-play", action="store_true", help="do not delete the play row produced by the playback test")
    args = parser.parse_args()

    results = {}

    print("[1/5] nativeHost M1 unit test (stdio, temp DB) ...", flush=True)
    unit = test_host_unit()
    results["host_unit"] = {
        "host_version": unit["host_version"],
        "counts": unit["counts"],
        "skip_play": {k: unit["skip"][k] for k in ("skipped", "completed", "repeat_index", "ms_played")},
        "complete_play": {k: unit["complete"][k] for k in ("skipped", "completed", "repeat_index", "ms_played")},
    }
    print(f"      PASS ping/sync/ingest_play/dedupe/status (host v{unit['host_version']})")

    cdp = CDP(args.port)
    try:
        href = cdp.ev("location.href")
        print(f"[2/5] connected page: {href}")

        exts = get_extensions(cdp)
        ext = find_plugin(exts)
        if not ext or not ext.get("enabled"):
            raise AssertionError("plugin not loaded/enabled; run scripts/install.sh and restart MoeKoeMusic")
        host = next((h for h in ext.get("nativeHosts") or [] if h.get("id") == HOST_ID), None)
        if not host or not host.get("valid") or not host.get("supported"):
            raise AssertionError(f"nativeHost declaration invalid: {host}")
        if not host.get("authorized"):
            auth = cdp.ev(f"(async () => await window.electronAPI.setNativeHostAuthorization({json.dumps(ext['id'])}, {json.dumps(HOST_ID)}, true))()")
            if not auth or not auth.get("success"):
                raise AssertionError(f"authorization failed: {auth}")

        sec = wait_for(lambda: (s := section_state(cdp)) and s["dataset"].get("nativeStatus") == "online" and s, 15, 0.5, "homepage section online")
        ds = sec["dataset"]
        hv = ds.get("hostVersion") or ""
        try:
            m1_version_ok = tuple(int(x) for x in hv.split(".")[:2]) >= (0, 2)
        except Exception:
            m1_version_ok = False
        if not m1_version_ok:
            raise AssertionError(f"host version not M1+ (0.2+): {hv}")
        if ds.get("fingerprint") != "matched" or ds.get("gatePlayback") != "true":
            raise AssertionError(f"build gate not matched: {ds.get('fingerprint')} / {ds.get('gatePlayback')}")
        print(f"      PASS plugin v{ext.get('version')} online, host v{ds.get('hostVersion')}, section M1")

        status_before = rpc("status")
        db_path = status_before["db_path"]
        before_at = ((status_before.get("last_sync") or {}).get("favorites") or {}).get("at", 0)

        print("[3/5] trigger manual data sync UI -> kugouapi -> SQLite ...", flush=True)
        wait_for(lambda: (s := section_state(cdp)) and s["dataset"].get("syncStatus") != "syncing", 15, 0.3, "sync idle")
        click = click_action(cdp, "sync")
        if not click.get("clicked"):
            raise AssertionError(f"sync button click failed: {click}")

        def sync_finished():
            st = rpc("status")
            at = ((st.get("last_sync") or {}).get("favorites") or {}).get("at", 0)
            s = section_state(cdp)
            ds2 = s["dataset"] if s else {}
            if ds2.get("syncStatus") == "error":
                raise AssertionError(f"sync failed in UI: {ds2.get('syncError')}")
            return st if at > before_at and ds2.get("syncStatus") == "done" else None

        status_after = wait_for(sync_finished, 60, 0.5, "manual sync commit")
        counts = status_after["counts"]
        if counts.get("liked_songs", 0) <= 0 or counts.get("history_entries", 0) <= 0 or counts.get("playlists", 0) <= 0:
            raise AssertionError(f"synced counts incomplete: {counts}")

        conn = sqlite3.connect(db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            db_counts = {
                "songs": conn.execute("SELECT COUNT(*) FROM songs").fetchone()[0],
                "liked_songs": conn.execute("SELECT COUNT(*) FROM liked_songs").fetchone()[0],
                "history_entries": conn.execute("SELECT COUNT(*) FROM history_entries").fetchone()[0],
                "playlists": conn.execute("SELECT COUNT(*) FROM playlists").fetchone()[0],
                "plays": conn.execute("SELECT COUNT(*) FROM plays").fetchone()[0],
            }
            if db_counts != counts:
                raise AssertionError(f"status counts != sqlite counts: {counts} vs {db_counts}")
            liked_sample = conn.execute(
                "SELECT s.hash, s.title, s.artist, s.album, s.duration_ms, s.bpm, s.language, s.genre "
                "FROM liked_songs l JOIN songs s ON s.hash = l.hash ORDER BY l.position LIMIT 1"
            ).fetchone()
            if not liked_sample or not liked_sample["title"] or not liked_sample["duration_ms"] or liked_sample["duration_ms"] <= 0:
                raise AssertionError(f"bad liked song sample: {dict(liked_sample) if liked_sample else None}")
            hist_sample = conn.execute(
                "SELECT h.mxid, h.hash, h.play_count, h.last_played_at, s.title, s.artist "
                "FROM history_entries h JOIN songs s ON s.hash = h.hash ORDER BY h.last_played_at DESC LIMIT 1"
            ).fetchone()
            if not hist_sample or not hist_sample["title"] or not hist_sample["last_played_at"] or (hist_sample["play_count"] or 0) < 1:
                raise AssertionError(f"bad history sample: {dict(hist_sample) if hist_sample else None}")
            playlist_names = [r["name"] for r in conn.execute("SELECT name FROM playlists ORDER BY listid LIMIT 6")]
            if not any(name and "我喜欢" in name for name in playlist_names):
                raise AssertionError(f"'我喜欢' playlist missing in playlists table: {playlist_names}")
        finally:
            conn.close()

        s = section_state(cdp)["dataset"]
        if int(s.get("likedCount") or 0) != counts["liked_songs"] or int(s.get("historyCount") or 0) != counts["history_entries"]:
            raise AssertionError(f"UI counters mismatch: {s.get('likedCount')}/{s.get('historyCount')} vs {counts}")
        results["sync"] = {
            "counts": counts,
            "db_path": db_path,
            "liked_sample": dict(liked_sample),
            "history_sample": dict(hist_sample),
            "playlists": playlist_names,
        }
        print(f"      PASS SQLite {db_path}")
        print(f"           counts={counts}")
        print(f"           liked[0]={liked_sample['title']} / {liked_sample['artist']} ({liked_sample['duration_ms']} ms, bpm={liked_sample['bpm']})")
        print(f"           history[0]={hist_sample['title']} / {hist_sample['artist']} (pc={hist_sample['play_count']}, ot={hist_sample['last_played_at']})")

        print("[4/5] playback logging end-to-end (play ~2.6s + pause) ...", flush=True)
        conn = sqlite3.connect(db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            song = conn.execute(
                "SELECT s.hash, s.title, s.artist FROM liked_songs l JOIN songs s ON s.hash = l.hash "
                "ORDER BY l.position LIMIT 1"
            ).fetchone()
            max_play_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM plays").fetchone()[0]
            plays_before = conn.execute("SELECT COUNT(*) FROM plays").fetchone()[0]
        finally:
            conn.close()
        target_hash = song["hash"].upper()
        target_title = song["title"] or "未知歌曲"
        target_artist = song["artist"] or ""

        find_pc_play = f"""
        (async () => {{
          const appEl = [...document.querySelectorAll('[id="app"]')].find(el => el.isConnected && el.__vue_app__ && el._vnode);
          let pc = null; const stack = [appEl._vnode], seen = new Set();
          while (stack.length) {{
            const v = stack.pop();
            if (!v || typeof v !== 'object' || seen.has(v)) continue;
            seen.add(v);
            if (Array.isArray(v)) {{ stack.push(...v); continue; }}
            if (v.suspense && v.suspense.activeBranch) {{ stack.push(v.suspense.activeBranch); continue; }}
            if (v.component) {{
              if (v.component.type && v.component.type.__name === 'PlayerControl') pc = v.component.exposed;
              stack.push(v.component.subTree);
            }} else if (Array.isArray(v.children)) stack.push(...v.children);
          }}
          if (!pc) return {{ error: 'no PlayerControl' }};
          window.__msrSmokePc = pc;
          const r = await pc.addSongToQueue({json.dumps(target_hash)}, {json.dumps(target_title)}, '', {json.dumps(target_artist)});
          return {{ ok: !!(r && r.song), playing: !!(pc.playing && (pc.playing.__v_isRef ? pc.playing.value : pc.playing)) }};
        }})()
        """
        started_click = time.time()
        play_res = cdp.ev(find_pc_play, timeout_ms=20000, user_gesture=True)
        if not play_res or not play_res.get("ok"):
            raise AssertionError(f"addSongToQueue failed: {play_res}")
        time.sleep(2.6)
        cdp.ev("(() => { if (window.__msrSmokePc) window.__msrSmokePc.pause(); return true; })()")

        def play_row_written():
            c = sqlite3.connect(db_path, timeout=10)
            c.row_factory = sqlite3.Row
            try:
                row = c.execute("SELECT * FROM plays WHERE id > ? ORDER BY id DESC LIMIT 1", (max_play_id,)).fetchone()
                return dict(row) if row else None
            finally:
                c.close()

        row = wait_for(play_row_written, 10, 0.3, "play row in SQLite")
        if row["hash"] != target_hash:
            raise AssertionError(f"play hash mismatch: {row['hash']} != {target_hash}")
        if not (1200 <= row["ms_played"] <= 8000):
            raise AssertionError(f"ms_played out of expected range: {row['ms_played']}")
        if row["skipped"] != 1 or row["completed"] != 0:
            raise AssertionError(f"expected skipped=1 completed=0 for 2.6s play: {row}")
        if not row["duration_ms"] or row["duration_ms"] <= 0:
            raise AssertionError(f"duration_ms missing: {row}")
        if row["started_at"] < int((started_click - 1) * 1000) or row["started_at"] > int((time.time() + 1) * 1000):
            raise AssertionError(f"started_at looks wrong: {row['started_at']}")
        results["play_log"] = {
            "row": row,
            "song": {"hash": target_hash, "title": target_title, "artist": target_artist},
        }
        print(f"      PASS plays row #{row['id']} ms_played={row['ms_played']} duration={row['duration_ms']} skipped={row['skipped']} completed={row['completed']} repeat_index={row['repeat_index']}")

        print("[5/5] UI counter refresh + cleanup ...", flush=True)

        def ui_play_count_updated():
            s = section_state(cdp)
            return s if s and int(s["dataset"].get("playCount") or 0) >= plays_before + 1 else None

        sec2 = wait_for(ui_play_count_updated, 10, 0.4, "UI play counter refresh")
        results["ui_play_count"] = sec2["dataset"].get("playCount")

        if not args.keep_test_play:
            c = sqlite3.connect(db_path, timeout=10)
            try:
                c.execute("DELETE FROM plays WHERE id = ?", (row["id"],))
                c.commit()
            finally:
                c.close()
            click_action(cdp, "refresh")

            def ui_reverted():
                s = section_state(cdp)
                return s if s and int(s["dataset"].get("playCount") or 0) == plays_before else None

            wait_for(ui_reverted, 10, 0.4, "UI play counter after cleanup")
            print(f"      PASS UI playCount {plays_before} -> {plays_before + 1} -> cleanup back to {plays_before}")

        print("\nM1 SMOKE: ALL PASS")
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0
    except Exception as err:
        print(f"\nM1 SMOKE: FAIL — {err}", file=sys.stderr)
        try:
            debug = {
                "href": cdp.ev("location.href"),
                "section": section_state(cdp),
            }
            print(json.dumps(debug, ensure_ascii=False, indent=2), file=sys.stderr)
        except Exception as derr:
            print(f"(debug dump failed: {derr})", file=sys.stderr)
        return 1
    finally:
        cdp.close()


if __name__ == "__main__":
    raise SystemExit(main())
