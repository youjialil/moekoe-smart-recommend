#!/usr/bin/env python3
"""M2 validation: CLAP embedding discrimination on 5 curated style playlists.

Matches the Spike 3 protocol (10 s 48 kHz clip from ~40% of each track, CLAP
audio ONNX, raw normalized cosine vs mean-centered normalized cosine, LOO 1-NN)
and adds silhouette (cosine) + neighborhood purity@10.

Run with the host venv (has numpy, onnxruntime-gpu, websocket-client):
  ~/.local/share/moekoe-smart-recommend/venv/bin/python scripts/m2_validate.py

Requires MoeKoeMusic running with --remote-debugging-port=9222 and logged in;
audio URLs are fetched through the page's kugouapi proxy with QPS <= 2.
"""

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import websocket

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "plugin" / "nativehost"))
import embedder  # noqa: E402

DATA_DIR = Path(os.environ.get("MOEKOE_SMART_RECOMMEND_DATA_DIR") or os.path.expanduser("~/.local/share/moekoe-smart-recommend"))
MODEL_DIR = Path(os.environ.get("MOEKOE_SMART_RECOMMEND_MODEL_DIR") or DATA_DIR / "models" / "clap-htsat-unfused")
MODEL_PATH = MODEL_DIR / "audio_model.onnx"
OUT_DEFAULT = ROOT / "spikes" / "m2_validation.json"

# Self-selected 5 style playlists (found via /search?type=special); each has >= 40 tracks.
DEFAULT_GROUPS = [
    {"key": "华语流行", "gid": "collection_3_1650669699_27_0", "title": "华语流行：乐坛神仙打架巅峰十年"},
    {"key": "电子", "gid": "collection_3_2219522463_12_0", "title": "大多电子音乐/亚文化"},
    {"key": "民谣", "gid": "collection_3_520032980_9_0", "title": "民谣酒馆：故事填饱岁月漫长"},
    {"key": "摇滚", "gid": "collection_3_1002717860_24_0", "title": "中国摇滚40年：记录着每一代人的青春与热血"},
    {"key": "说唱", "gid": "collection_1_355034155_546054_0", "title": "中文说唱｜感受rap火力全开的魅力"},
]

KG_MIN_INTERVAL_S = 0.55


def page_ws(port=9222):
    import urllib.request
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

    def ev(self, expr, timeout_ms=60000):
        self.n += 1
        self.ws.send(json.dumps({
            "id": self.n, "method": "Runtime.evaluate",
            "params": {"expression": expr, "returnByValue": True, "awaitPromise": True, "timeout": timeout_ms},
        }))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == self.n:
                if "error" in msg:
                    raise RuntimeError(msg["error"])
                r = msg["result"]
                if "exceptionDetails" in r:
                    raise RuntimeError(r["exceptionDetails"].get("exception", {}).get("description") or r["exceptionDetails"].get("text"))
                return r.get("result", {}).get("value")

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


KG_HELPER = r"""
(() => {
  if (window.__m2val) return true;
  window.__m2val = async (path, params) => {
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


class RateLimitedKg:
    def __init__(self, cdp):
        self.cdp = cdp
        self.last = 0.0
        cdp.ev(KG_HELPER)

    def call(self, path, params):
        wait = self.last + KG_MIN_INTERVAL_S - time.time()
        if wait > 0:
            time.sleep(wait)
        self.last = time.time()
        return self.cdp.ev(
            "(async () => await window.__m2val(%s, %s))()" % (json.dumps(path), json.dumps(params)),
            timeout_ms=60000,
        )


def fetch_group_tracks(kg, group, per_group=40):
    seen = set()
    tracks = []
    page = 1
    while len(tracks) < per_group and page <= 5:
        res = kg.call("/playlist/track/all", {"id": group["gid"], "page": page, "pagesize": 100})
        body = (res or {}).get("body") or {}
        data = body.get("data") or {}
        songs = data.get("songs") or []
        if not songs:
            break
        for s in songs:
            h = str(s.get("hash") or "").strip().upper()
            if not h or h in seen:
                continue
            seen.add(h)
            tracks.append({
                "hash": h,
                "name": s.get("name"),
                "singer": s.get("singername") or "",
                "duration_ms": s.get("timelen"),
            })
            if len(tracks) >= per_group:
                break
        if len(songs) < 100:
            break
        page += 1
    if len(tracks) < per_group:
        raise RuntimeError(f"playlist {group['key']} has only {len(tracks)} tracks (<{per_group})")
    return tracks


def fetch_song_urls(kg, tracks):
    out = []
    for idx, tr in enumerate(tracks):
        url = None
        try:
            res = kg.call("/song/url", {"hash": tr["hash"], "quality": "128", "ppage_id": "356753938"})
            body = (res or {}).get("body") or {}
            if body.get("status") == 1:
                urls = body.get("url") or []
                if urls:
                    url = urls[0]
        except Exception as exc:
            print(f"    url error {tr['hash']}: {exc}", flush=True)
        out.append({**tr, "url": url})
        if (idx + 1) % 20 == 0:
            print(f"    urls {idx + 1}/{len(tracks)}", flush=True)
    return out


def embed_tracks(engine, tracks, batch_size=8):
    good_tracks = []
    embeddings = []

    def dl(entry):
        if not entry.get("url"):
            return entry, None, "no_url"
        try:
            samples, _ = embedder.fetch_clip(entry["url"], entry.get("duration_ms"))
            return entry, samples, None
        except Exception as exc:
            return entry, None, str(exc)

    for start in range(0, len(tracks), batch_size):
        batch = tracks[start : start + batch_size]
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(dl, batch))
        ok_waves = []
        ok_entries = []
        for entry, samples, err in results:
            if err is None:
                ok_entries.append(entry)
                ok_waves.append(samples)
            else:
                print(f"    clip failed {entry['hash']}: {err[:120]}", flush=True)
        if ok_waves:
            vecs = engine.embed_waveforms(ok_waves)
            for entry, vec in zip(ok_entries, vecs):
                good_tracks.append(entry)
                embeddings.append(vec.astype(np.float32))
        print(f"    embedded {len(embeddings)}/{len(tracks)}", flush=True)
    return good_tracks, np.stack(embeddings, axis=0) if embeddings else np.zeros((0, 512), dtype=np.float32)


def pairwise_metrics(E, labels, tag):
    n = E.shape[0]
    S = E @ E.T
    within, cross = [], []
    for i in range(n):
        for j in range(i + 1, n):
            if labels[i] == labels[j]:
                within.append(float(S[i, j]))
            else:
                cross.append(float(S[i, j]))
    within = np.asarray(within)
    cross = np.asarray(cross)
    # LOO 1-NN
    nn_ok = 0
    for i in range(n):
        sim = S[i].copy()
        sim[i] = -9.0
        j = int(np.argmax(sim))
        nn_ok += int(labels[j] == labels[i])
    # cosine silhouette
    D = 1.0 - S
    np.fill_diagonal(D, 0.0)
    groups = sorted(set(labels))
    sil = []
    purities = []
    for i in range(n):
        same = [j for j in range(n) if j != i and labels[j] == labels[i]]
        if not same:
            continue
        a = float(np.mean(D[i, same]))
        b = min(float(np.mean(D[i, [j for j in range(n) if labels[j] == g]])) for g in groups if g != labels[i])
        s = (b - a) / max(a, b) if max(a, b) > 0 else 0.0
        sil.append(s)
        sim = S[i].copy()
        sim[i] = -9.0
        top = np.argsort(-sim)[:10]
        purities.append(float(np.mean([labels[j] == labels[i] for j in top])))
    per_group = {}
    labels_arr = np.asarray(labels)
    for g in groups:
        idx = [i for i, x in enumerate(labels) if x == g]
        w = [S[i, j] for ai, i in enumerate(idx) for j in idx[ai + 1 :]]
        c = [S[i, j] for i in idx for j in range(n) if labels[j] != g]
        per_group[g] = {
            "n": len(idx),
            "within": round(float(np.mean(w)), 4) if w else None,
            "cross": round(float(np.mean(c)), 4) if c else None,
        }
    return {
        "n": n,
        "within_mean": round(float(within.mean()), 4),
        "cross_mean": round(float(cross.mean()), 4),
        "delta": round(float(within.mean() - cross.mean()), 4),
        "loo_1nn_acc": round(nn_ok / n, 4),
        "silhouette_cosine": round(float(np.mean(sil)), 4) if sil else None,
        "neighborhood_purity_10": round(float(np.mean(purities)), 4) if purities else None,
        "per_group": per_group,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=9222)
    parser.add_argument("--per-group", type=int, default=40)
    parser.add_argument("--out", default=str(OUT_DEFAULT))
    parser.add_argument("--device", default=os.environ.get("MOEKOE_SMART_RECOMMEND_DEVICE", "auto"))
    args = parser.parse_args()

    if not MODEL_PATH.exists():
        raise SystemExit(f"model not found: {MODEL_PATH} (run scripts/setup_host_env.sh)")
    print(f"loading CLAP embedder ({MODEL_PATH}) ...", flush=True)
    engine = embedder.ClapEmbedder(str(MODEL_PATH), args.device)
    print(f"provider={engine.provider} active={engine.active_providers}", flush=True)

    cdp = CDP(args.port)
    try:
        kg = RateLimitedKg(cdp)
        all_tracks = []
        labels = []
        group_info = []
        for group in DEFAULT_GROUPS:
            print(f"fetching playlist [{group['key']}] {group['title']} ({group['gid']}) ...", flush=True)
            tracks = fetch_group_tracks(kg, group, args.per_group)
            print(f"  tracks={len(tracks)}; fetching audio urls (QPS<=2) ...", flush=True)
            with_urls = fetch_song_urls(kg, tracks)
            group_info.append({"key": group["key"], "gid": group["gid"], "title": group["title"], "tracks": len(tracks)})
            for tr in with_urls:
                all_tracks.append({**tr, "group": group["key"]})
                labels.append(group["key"])
        print(f"embedding {len(all_tracks)} clips ...", flush=True)
        t0 = time.time()
        good_tracks, E_raw = embed_tracks(engine, all_tracks)
        elapsed = round(time.time() - t0, 1)
        labels = [tr["group"] for tr in good_tracks]
        # raw vectors are already L2-normalized by embedder
        mean = E_raw.mean(axis=0, keepdims=True)
        E_centered = E_raw - mean
        E_centered = E_centered / np.maximum(np.linalg.norm(E_centered, axis=1, keepdims=True), 1e-12)

        raw_metrics = pairwise_metrics(E_raw, labels, "raw")
        centered_metrics = pairwise_metrics(E_centered, labels, "centered")
        result = {
            "model": embedder.MODEL_ID,
            "model_version": embedder.MODEL_VERSION,
            "model_path": str(MODEL_PATH),
            "provider": engine.provider,
            "per_group_requested": args.per_group,
            "groups": group_info,
            "embedded_n": len(good_tracks),
            "embed_elapsed_s": elapsed,
            "dim": int(E_raw.shape[1]),
            "raw": raw_metrics,
            "centered": centered_metrics,
            "gate": {
                "threshold_delta": 0.1,
                "passed": bool(centered_metrics["delta"] >= 0.1),
                "note": "centered delta >= 0.1 passes M2 gate; otherwise upgrade audio tower to MERT",
            },
        }
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        print("RESULT:", "PASS" if result["gate"]["passed"] else "FAIL (<0.1 -> consider MERT)", f"delta={centered_metrics['delta']}")
        return 0 if result["gate"]["passed"] else 1
    finally:
        cdp.close()


if __name__ == "__main__":
    raise SystemExit(main())
