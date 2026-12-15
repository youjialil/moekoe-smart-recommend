"""M3 recommender: candidate scoring, multi-interest profile, Thompson exploration,
MMR reranking and daily 20-song snapshot (5 familiar + 15 exploration).

Pure Python + numpy; called lazily by host.py so M0-M2 still work without numpy.
"""

import json
import math
import random
import time
from collections import Counter, defaultdict

import numpy as np

ALGORITHM = "m3-v2"
WEIGHTS = {"sim": 0.35, "f": 0.20, "co": 0.15, "pop": 0.10, "ex": 0.10, "sk": 0.05, "rep": 0.05}
MMR_LAMBDA = 0.7
K_MAX = 8
EXPLORE_COUNT = 15
FAMILIAR_COUNT = 5
DAY_S = 86400.0
HALF_LIFE_DAYS = 14.0


def _clean(value):
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _load_db(conn):
    songs = {}
    for row in conn.execute(
        "SELECT hash, title, artist, album, album_id, cover, duration_ms, bpm, language, genre, privilege FROM songs"
    ):
        songs[row["hash"]] = dict(row)

    emb_hashes, emb_vecs = [], []
    for row in conn.execute("SELECT hash, vec FROM embeddings WHERE source = 'clap' AND dim = 512"):
        h = row["hash"]
        if h not in songs or len(row["vec"]) != 2048:
            continue
        emb_hashes.append(h)
        emb_vecs.append(np.frombuffer(row["vec"], dtype="<f4").astype(np.float32))
    vec_by_hash = {}
    if emb_vecs:
        raw = np.stack(emb_vecs, axis=0)
        raw = raw / np.maximum(np.linalg.norm(raw, axis=1, keepdims=True), 1e-12)
        mean = raw.mean(axis=0, keepdims=True)
        centered = raw - mean
        centered = centered / np.maximum(np.linalg.norm(centered, axis=1, keepdims=True), 1e-12)
        for h, vec in zip(emb_hashes, centered):
            vec_by_hash[h] = vec.astype(np.float32)

    liked = [row["hash"] for row in conn.execute("SELECT hash FROM liked_songs ORDER BY position ASC")]
    history = {}
    for row in conn.execute("SELECT hash, play_count, last_played_at FROM history_entries"):
        history[row["hash"]] = dict(row)
    plays = [dict(row) for row in conn.execute(
        "SELECT hash, started_at, ms_played, duration_ms, skipped, completed, repeat_index, source, reason_id "
        "FROM plays ORDER BY started_at ASC"
    )]
    candidates = {}
    for row in conn.execute("SELECT hash, sources, popularity, source_best_rank FROM candidates"):
        candidates[row["hash"]] = {
            "hash": row["hash"],
            "sources": row["sources"],
            "popularity": float(row["popularity"] or 0.0),
            "source_best_rank": row["source_best_rank"],
        }
    groups = defaultdict(list)
    for row in conn.execute("SELECT group_key, hash FROM candidate_groups ORDER BY group_key ASC, position ASC"):
        groups[row["group_key"]].append(row["hash"])
    return songs, vec_by_hash, liked, history, plays, candidates, groups


def _kmeans_cosine(X, k, rng):
    n = X.shape[0]
    centers = [X[rng.randint(0, n - 1)]]
    for _ in range(1, k):
        C = np.stack(centers, axis=0)
        max_sim = (X @ C.T).max(axis=1)
        dist = np.maximum(0.0, 1.0 - max_sim) ** 2 + 1e-12
        probs = dist / dist.sum()
        centers.append(X[int(rng.choice(n, p=probs))])
    C = np.stack(centers, axis=0)
    C = C / np.maximum(np.linalg.norm(C, axis=1, keepdims=True), 1e-12)
    labels = None
    for _ in range(40):
        sims = X @ C.T
        new_labels = np.argmax(sims, axis=1)
        if labels is not None and np.array_equal(labels, new_labels):
            break
        labels = new_labels
        for j in range(k):
            mask = labels == j
            if not mask.any():
                far = int(np.argmin(sims.max(axis=1)))
                C[j] = X[far]
            else:
                v = X[mask].mean(axis=0)
                C[j] = v / max(float(np.linalg.norm(v)), 1e-12)
    return C, labels


def _mmr_select(universe, score, rel_norm, vec_by_hash, songs, cluster_of, limit, cluster_cap=8):
    selected = []
    used = set()
    artist_count = Counter()
    album_count = Counter()
    cluster_count = Counter()

    def album_key(h):
        s = songs.get(h, {})
        return _clean(s.get("album")) or _clean(s.get("album_id"))

    for _ in range(limit):
        best_h = None
        best_val = None
        for h in universe:
            if h in used:
                continue
            s = songs.get(h, {})
            artist = _clean(s.get("artist"))
            if artist and artist_count[artist] >= 2:
                continue
            ak = album_key(h)
            if ak and album_count[ak] >= 1:
                continue
            cid = cluster_of.get(h, -1)
            if cid >= 0 and cluster_count[cid] >= cluster_cap:
                continue
            max_sim = 0.0
            v = vec_by_hash.get(h)
            if selected and v is not None:
                sims = [float(v @ vec_by_hash[x]) for x in selected if x in vec_by_hash]
                if sims:
                    max_sim = max(sims)
            value = MMR_LAMBDA * rel_norm[h] + (1.0 - MMR_LAMBDA) * max_sim
            if best_val is None or value > best_val or (abs(value - best_val) < 1e-12 and score[h] > score[best_h]):
                best_val = value
                best_h = h
        if best_h is None:
            break
        selected.append(best_h)
        used.add(best_h)
        s = songs.get(best_h, {})
        artist = _clean(s.get("artist"))
        if artist:
            artist_count[artist] += 1
        ak = album_key(best_h)
        if ak:
            album_count[ak] += 1
        cid = cluster_of.get(best_h, -1)
        if cid >= 0:
            cluster_count[cid] += 1
    return selected


def build_snapshot(conn, now_ms, seed=None, force=False):
    date = time.strftime("%Y-%m-%d", time.localtime(now_ms / 1000.0))
    if not force:
        row = conn.execute("SELECT payload, algorithm FROM snapshots WHERE date = ?", (date,)).fetchone()
        if row and row["algorithm"] == ALGORITHM:
            try:
                payload = json.loads(row["payload"])
                return {"snapshot": payload, "cached": True, "size_bytes": len(row["payload"].encode("utf-8"))}
            except Exception:
                pass

    if seed is None:
        seed = int(date.replace("-", ""))
    seed = int(seed) % (2 ** 31 - 1)

    songs, vec_by_hash, liked, history, plays, candidates, groups = _load_db(conn)
    liked_set = set(liked)
    history_set = set(history.keys())
    now_s = now_ms / 1000.0
    rng_profile = np.random.RandomState(seed)

    # ---------------- behavior signals ----------------
    def decay(age_s):
        return 2.0 ** (-max(0.0, age_s) / (HALF_LIFE_DAYS * DAY_S))

    f_raw = defaultdict(float)
    recent_30d = set()
    play_count_30 = Counter()
    skip_count_30 = Counter()
    repeat_count_7 = Counter()
    for p in plays:
        h = p["hash"]
        started_s = (p["started_at"] or 0) / 1000.0
        age = now_s - started_s
        if age <= 30 * DAY_S:
            recent_30d.add(h)
            play_count_30[h] += 1
            if p["skipped"]:
                skip_count_30[h] += 1
        if age <= 7 * DAY_S:
            repeat_count_7[h] += 1
        dur = p["duration_ms"] or songs.get(h, {}).get("duration_ms") or 0
        ratio = (p["ms_played"] / dur) if dur else 0.0
        c = 1.0 if p["completed"] else (0.5 if not p["skipped"] else 0.3)
        factor = 1.0 - 1.5 * (1.0 if p["skipped"] else 0.0)
        f_raw[h] += decay(age) * c * factor

    # Cold start: M1 history snapshot (pc / ot) contributes a smaller decayed pseudo-frequency.
    for h, he in history.items():
        ot = he.get("last_played_at") or 0
        age = now_s - ot if ot else 365 * DAY_S
        if ot and age <= 30 * DAY_S:
            recent_30d.add(h)
        pc = max(1, he.get("play_count") or 1)
        f_raw[h] += 0.35 * min(1.0, math.log1p(pc) / math.log1p(20)) * decay(age)

    max_f = max([max(0.0, v) for v in f_raw.values()] or [0.0]) or 1.0
    f_scores = {h: max(0.0, v) / max_f for h, v in f_raw.items()}
    sk_scores = {h: skip_count_30[h] / play_count_30[h] for h in play_count_30}
    rep_scores = {h: 1.0 if repeat_count_7[h] >= 3 else 0.0 for h in repeat_count_7}

    # ---------------- user profile: spherical k-means on centered liked vectors ----------------
    seed_hashes = [h for h in liked if h in vec_by_hash]
    if len(seed_hashes) < 30:
        for h in history_set:
            if h in vec_by_hash and h not in seed_hashes:
                seed_hashes.append(h)
    K = min(K_MAX, max(1, math.ceil(len(seed_hashes) / 30.0))) if seed_hashes else 0
    centroids = np.zeros((0, 512), dtype=np.float32)
    seed_labels = np.zeros((0,), dtype=np.int64)
    if K > 0:
        X_seed = np.stack([vec_by_hash[h] for h in seed_hashes], axis=0)
        k_eff = min(K, len(seed_hashes))
        centroids, seed_labels = _kmeans_cosine(X_seed, k_eff, rng_profile)
        K = k_eff
    raw_pi = np.full(K, 0.05, dtype=np.float64)
    for h, j in zip(seed_hashes, seed_labels):
        raw_pi[int(j)] += f_scores.get(h, 0.0)
    pi = raw_pi / raw_pi.sum() if raw_pi.sum() > 0 else raw_pi
    cluster_labels = []
    cluster_sizes = []
    cluster_lang = []
    cluster_genre = []
    cluster_bpm = []
    all_bpms = sorted([songs[h]["bpm"] for h in seed_hashes if songs.get(h, {}).get("bpm") and songs[h]["bpm"] > 0])
    global_bpm_med = float(all_bpms[len(all_bpms) // 2]) if all_bpms else 100.0
    for j in range(K):
        members = [h for h, lab in zip(seed_hashes, seed_labels) if int(lab) == j]
        cluster_sizes.append(len(members))
        langs = Counter(_clean(songs.get(h, {}).get("language")) or "未知语种" for h in members)
        genres = Counter(songs.get(h, {}).get("genre") for h in members if songs.get(h, {}).get("genre") is not None)
        bpms_j = sorted([songs[h]["bpm"] for h in members if songs.get(h, {}).get("bpm") and songs[h]["bpm"] > 0])
        cluster_lang.append(langs)
        cluster_genre.append(genres)
        cluster_bpm.append(float(bpms_j[len(bpms_j) // 2]) if bpms_j else global_bpm_med)
        artists = Counter(_clean(songs.get(h, {}).get("artist")) for h in members if _clean(songs.get(h, {}).get("artist")))
        lang = langs.most_common(1)[0][0] if langs else "未知语种"
        if artists and members:
            art, cnt = artists.most_common(1)[0]
            label = f"{lang} · {art}" if (cnt >= 3 and cnt / len(members) >= 0.25) else (lang if lang in ("纯音乐",) else f"{lang}系")
        else:
            label = lang if lang in ("纯音乐",) else f"{lang}系"
        cluster_labels.append(label)

    # ---------------- candidate universe + similarity ----------------
    universe = sorted((set(candidates.keys()) | liked_set | history_set) & set(songs.keys()))

    def duration_ok(h):
        d = songs.get(h, {}).get("duration_ms")
        return d is None or 90000 <= d <= 600000

    universe = [h for h in universe if duration_ok(h)]
    if not universe:
        raise RuntimeError("candidate universe is empty; sync candidates first")

    cluster_of = {}
    sim_raw = {}
    embedding_source = {}
    if K > 0:
        with_vec = [h for h in universe if h in vec_by_hash]
        if with_vec:
            X = np.stack([vec_by_hash[h] for h in with_vec], axis=0)
            cos_mat = X @ centroids.T  # (n, K)
            weighted = cos_mat * pi[None, :]
            best_w = weighted.max(axis=1)
            best_c = cos_mat.argmax(axis=1)
            for idx, h in enumerate(with_vec):
                sim_raw[h] = float(best_w[idx])
                cluster_of[h] = int(best_c[idx])
                embedding_source[h] = "clap"

    # metadata fallback for songs without CLAP embedding (DESIGN §5.5 fallback chain)
    def metadata_cluster_score(h, j):
        s = songs.get(h, {})
        lang = _clean(s.get("language"))
        total_lang = max(1, sum(cluster_lang[j].values()))
        lang_s = (cluster_lang[j].get(lang, 0) / total_lang) if lang else 0.0
        genre = s.get("genre")
        total_genre = max(1, sum(cluster_genre[j].values()))
        genre_s = (cluster_genre[j].get(genre, 0) / total_genre) if genre is not None else 0.0
        bpm = s.get("bpm")
        bpm_s = max(0.0, 1.0 - abs(float(bpm) - cluster_bpm[j]) / 60.0) if bpm and bpm > 0 else 0.0
        return 0.55 * lang_s + 0.25 * genre_s + 0.20 * bpm_s

    for h in universe:
        if h not in sim_raw:
            embedding_source[h] = "metadata"
            if K > 0:
                scores = [metadata_cluster_score(h, j) for j in range(K)]
                best_j = int(np.argmax(scores))
                if max(scores) <= 0.0:
                    best_j = int(h[:8], 16) % K if len(h) >= 8 else 0
                cluster_of[h] = best_j
                sim_raw[h] = float(max(scores))
            else:
                cluster_of[h] = -1
                sim_raw[h] = 0.1

    clap_vals = np.array([sim_raw[h] for h in universe if embedding_source.get(h) == "clap"], dtype=np.float64)
    meta_vals = np.array([sim_raw[h] for h in universe if embedding_source.get(h) == "metadata"], dtype=np.float64)
    sim_norm = {}
    if len(clap_vals):
        lo, hi = float(clap_vals.min()), float(clap_vals.max())
        for h in universe:
            if embedding_source.get(h) == "clap":
                sim_norm[h] = float((sim_raw[h] - lo) / (hi - lo)) if hi - lo > 1e-9 else 0.5
    if len(meta_vals):
        lo_m, hi_m = float(meta_vals.min()), float(meta_vals.max())
        for h in universe:
            if embedding_source.get(h) == "metadata":
                # metadata fallback is lower-fidelity: normalize but apply a confidence discount
                norm_m = float((sim_raw[h] - lo_m) / (hi_m - lo_m)) if hi_m - lo_m > 1e-9 else 0.5
                sim_norm[h] = 0.70 * norm_m
    for h in universe:
        sim_norm.setdefault(h, 0.3)

    # ---------------- co-occurrence + popularity ----------------
    co_raw = defaultdict(float)
    all_groups = {g: hs for g, hs in groups.items() if hs}
    if liked:
        all_groups["__liked__"] = liked
    for g, hs in all_groups.items():
        inv = 1.0 / len(hs)
        for h in hs:
            co_raw[h] += inv
    max_co = max([co_raw.get(h, 0.0) for h in universe] or [0.0]) or 1.0
    co_norm = {h: co_raw.get(h, 0.0) / max_co for h in universe}

    pop_raw = {}
    for h in universe:
        p = candidates.get(h, {}).get("popularity", 0.0)
        if h in liked_set or h in history_set:
            p = max(p, 0.3)
        pop_raw[h] = max(0.0, float(p))
    max_pop = max(list(pop_raw.values()) or [1.0]) or 1.0
    pop_norm = {h: pop_raw[h] / max_pop for h in universe}

    base_score = {}
    for h in universe:
        base_score[h] = (
            WEIGHTS["sim"] * sim_norm[h]
            + WEIGHTS["f"] * f_scores.get(h, 0.0)
            + WEIGHTS["co"] * co_norm[h]
            + WEIGHTS["pop"] * pop_norm[h]
            - WEIGHTS["sk"] * sk_scores.get(h, 0.0)
            - WEIGHTS["rep"] * rep_scores.get(h, 0.0)
        )
    score_lo = min(base_score.values())
    score_hi = max(base_score.values())
    if score_hi - score_lo > 1e-9:
        rel_norm = {h: (base_score[h] - score_lo) / (score_hi - score_lo) for h in universe}
    else:
        rel_norm = {h: 0.5 for h in universe}

    # ---------------- 5 familiar via MMR ----------------
    cluster_cap = max(8, math.ceil((FAMILIAR_COUNT + EXPLORE_COUNT) / max(1, K))) if K > 0 else 8
    familiar = _mmr_select(universe, base_score, rel_norm, vec_by_hash, songs, cluster_of, FAMILIAR_COUNT, cluster_cap)
    used = set(familiar)
    artist_count = Counter()
    album_count = Counter()
    cluster_count = Counter()
    for h in familiar:
        s = songs.get(h, {})
        art = _clean(s.get("artist"))
        if art:
            artist_count[art] += 1
        ak = _clean(s.get("album")) or _clean(s.get("album_id"))
        if ak:
            album_count[ak] += 1
        cid = cluster_of.get(h, -1)
        if cid >= 0:
            cluster_count[cid] += 1

    # ---------------- 15 exploration via Thompson sampling over clusters ----------------
    alpha = [1.0] * K
    beta = [1.0] * K
    for p in plays:
        h = p["hash"]
        if K <= 0 or h not in vec_by_hash or h not in cluster_of:
            continue
        cid = cluster_of[h]
        if cid < 0:
            continue
        if p["skipped"]:
            beta[cid] += 1.0
        elif p["completed"]:
            alpha[cid] += 1.0
    rng_explore = random.Random(seed ^ 0x5F3759DF)
    theta = [rng_explore.betavariate(alpha[j], beta[j]) for j in range(K)]
    cluster_order = sorted(range(K), key=lambda j: (-theta[j], j))

    explore_candidates = {j: [] for j in range(K)}
    for h in universe:
        if h in liked_set or h in history_set or h in recent_30d:
            continue
        if h in used:
            continue
        cid = cluster_of.get(h, -1)
        if cid < 0:
            continue
        if h in vec_by_hash:
            sim_center = float(centroids[cid] @ vec_by_hash[h])
        else:
            sim_center = float(sim_raw.get(h, 0.0))
        explore_candidates[cid].append((sim_center, h))
    for j in explore_candidates:
        explore_candidates[j].sort(key=lambda x: (-x[0], x[1]))

    def constraints_ok(h):
        s = songs.get(h, {})
        art = _clean(s.get("artist"))
        if art and artist_count[art] >= 2:
            return False
        ak = _clean(s.get("album")) or _clean(s.get("album_id"))
        if ak and album_count[ak] >= 1:
            return False
        cid = cluster_of.get(h, -1)
        if cid >= 0 and cluster_count[cid] >= cluster_cap:
            return False
        return True

    def take_explore(h, cid):
        used.add(h)
        s = songs.get(h, {})
        art = _clean(s.get("artist"))
        if art:
            artist_count[art] += 1
        ak = _clean(s.get("album")) or _clean(s.get("album_id"))
        if ak:
            album_count[ak] += 1
        if cid >= 0:
            cluster_count[cid] += 1

    explore = []
    explore_cluster = {}
    explore_used_clusters = set()
    for cid in cluster_order:
        if len(explore) >= EXPLORE_COUNT:
            break
        if cid in explore_used_clusters or cluster_count[cid] >= cluster_cap:
            continue
        eligible = [h for _, h in explore_candidates[cid] if h not in used and constraints_ok(h)]
        if not eligible:
            continue
        top = eligible[:3]
        pick = rng_explore.choice(top)
        explore.append(pick)
        explore_cluster[pick] = cid
        explore_used_clusters.add(cid)
        take_explore(pick, cid)

    # safety fill if fewer than 15 exploration picks (e.g. K < 15 or constraints)
    if len(explore) < EXPLORE_COUNT:
        rest = []
        for cid in cluster_order:
            for sim_center, h in explore_candidates[cid]:
                if h not in used:
                    rest.append((theta[cid] * 0.5 + max(0.0, sim_center), h, cid))
        rest.sort(key=lambda x: (-x[0], x[1]))
        for _, h, cid in rest:
            if len(explore) >= EXPLORE_COUNT:
                break
            if h in used or not constraints_ok(h):
                continue
            explore.append(h)
            explore_cluster[h] = cid
            explore_used_clusters.add(cid)
            take_explore(h, cid)

    final_pairs = [(h, False) for h in familiar[:FAMILIAR_COUNT]] + [(h, True) for h in explore[:EXPLORE_COUNT]]
    # safety: if universe is too small to fill 20, fill from remaining scored universe
    if len(final_pairs) < FAMILIAR_COUNT + EXPLORE_COUNT:
        for h in sorted(universe, key=lambda x: (-base_score[x], x)):
            if len(final_pairs) >= FAMILIAR_COUNT + EXPLORE_COUNT:
                break
            if h not in {x[0] for x in final_pairs}:
                final_pairs.append((h, False))

    # ---------------- reasons ----------------
    recent_seed_hashes = sorted(
        [h for h in (liked_set | history_set) if h in vec_by_hash and f_scores.get(h, 0.0) > 0.005],
        key=lambda h: (-f_scores.get(h, 0.0), h),
    )[:30]
    liked_artist_count = Counter(_clean(songs.get(h, {}).get("artist")) for h in liked if _clean(songs.get(h, {}).get("artist")))
    hash_groups = defaultdict(list)
    for g, hs in all_groups.items():
        if g == "__liked__":
            continue
        hs_set = set(hs)
        for h in hs:
            hash_groups[h].append((g, hs_set))
    co_seed_for = {}
    for h in universe:
        best = None
        for g, hs_set in hash_groups.get(h, []):
            if h not in vec_by_hash:
                continue
            members = [x for x in liked if x in hs_set and x in vec_by_hash and x != h]
            if not members:
                continue
            v = vec_by_hash[h]
            seed_h = max(members, key=lambda x: float(v @ vec_by_hash[x]))
            cos = float(v @ vec_by_hash[seed_h])
            if best is None or cos > best[0]:
                best = (cos, seed_h, g)
        if best is not None:
            co_seed_for[h] = best

    def make_reason(h, is_explore):
        s = songs.get(h, {})
        title = s.get("title") or "未知歌曲"
        artist = s.get("artist") or ""
        cid = cluster_of.get(h, -1)
        label = cluster_labels[cid] if 0 <= cid < len(cluster_labels) else "未知风格"
        if is_explore:
            return f"explore:{cid}", f"新风格试探：{label}（可跳过）"
        if h in vec_by_hash:
            v = vec_by_hash[h]
            best = None
            for seed_h in recent_seed_hashes:
                if seed_h == h:
                    continue
                cos = float(v @ vec_by_hash[seed_h])
                if best is None or cos > best[0]:
                    best = (cos, seed_h)
            if best is not None and best[0] >= 0.25:
                seed_title = songs.get(best[1], {}).get("title") or "未知歌曲"
                return f"seed_recent:{best[1]}", f"因为你在循环《{seed_title}》"
        if artist and liked_artist_count.get(artist, 0) > 0:
            return f"artist:{artist}", f"你收藏过 {artist} 的 {liked_artist_count[artist]} 首"
        co = co_seed_for.get(h)
        if co is not None:
            seed_title = songs.get(co[1], {}).get("title") or "未知歌曲"
            return f"cooccur:{co[1]}", f"常和《{seed_title}》出现在同一歌单"
        if cid >= 0:
            return f"cluster:{cid}", f"与你喜欢的「{label}」同味"
        return "profile", "根据你的听歌画像推荐"

    # ---------------- build snapshot payload ----------------
    items = []
    explore_set = set(explore_cluster.keys())
    for idx, (h, is_explore) in enumerate(final_pairs):
        s = songs.get(h, {})
        cid = cluster_of.get(h, -1)
        clip = 0.0
        if cid >= 0:
            clip = float(centroids[cid] @ vec_by_hash[h]) if h in vec_by_hash else float(sim_raw.get(h, 0.0))
        parts = {
            "sim": round(sim_norm[h], 4),
            "f": round(f_scores.get(h, 0.0), 4),
            "co": round(co_norm[h], 4),
            "pop": round(pop_norm[h], 4),
            "ex": 1.0 if is_explore else 0.0,
            "sk": round(sk_scores.get(h, 0.0), 4),
            "rep": round(rep_scores.get(h, 0.0), 4),
        }
        score_final = base_score[h] + (WEIGHTS["ex"] if is_explore else 0.0)
        reason_id, reason = make_reason(h, is_explore)
        items.append({
            "pos": idx + 1,
            "hash": h,
            "title": s.get("title"),
            "artist": s.get("artist"),
            "album": s.get("album"),
            "cover": s.get("cover"),
            "duration_ms": s.get("duration_ms"),
            "language": s.get("language"),
            "bpm": s.get("bpm"),
            "explore": bool(is_explore),
            "src": embedding_source.get(h, "clap"),
            "cluster": cid,
            "cluster_label": cluster_labels[cid] if 0 <= cid < len(cluster_labels) else "元数据",
            "cluster_sim": round(clip, 4),
            "score": round(score_final, 4),
            "parts": parts,
            "reason_id": reason_id,
            "reason": reason,
        })

    # intra-list cosine (centered CLAP vectors) + diversity
    vecs = [vec_by_hash[h] for h, _ in final_pairs if h in vec_by_hash]
    intra = 0.0
    if len(vecs) >= 2:
        V = np.stack(vecs, axis=0)
        S = V @ V.T
        n = len(vecs)
        intra = float((S.sum() - n) / (n * (n - 1)))
    diversity = 1.0 - intra

    payload = {
        "date": date,
        "generated_at": now_ms,
        "algorithm": ALGORITHM,
        "seed": seed,
        "weights": WEIGHTS,
        "profile": {
            "k": K,
            "seed_count": len(seed_hashes),
            "embedding_coverage": round(len(vec_by_hash) / max(1, len(songs)), 4),
            "clusters": [
                {"id": j, "label": cluster_labels[j], "weight": round(float(pi[j]), 4), "size": int(cluster_sizes[j])}
                for j in range(K)
            ],
        },
        "items": items,
        "stats": {
            "familiar": FAMILIAR_COUNT,
            "explore": EXPLORE_COUNT,
            "candidates_scored": len(universe),
            "artists": len({_clean(it["artist"]) for it in items if _clean(it["artist"])}),
            "clusters": len({it["cluster"] for it in items if it["cluster"] >= 0}),
            "intra_list_cosine": round(intra, 4),
            "intra_list_diversity": round(diversity, 4),
            "embedding_sources": dict(Counter(it.get("src", "clap") for it in items)),
        },
    }
    def _dump():
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    text = _dump()
    if len(text.encode("utf-8")) > 12000:
        for it in payload["items"]:
            it.pop("parts", None)
            it.pop("bpm", None)
            it.pop("language", None)
            it.pop("album", None)
            it.pop("cluster_sim", None)
        text = _dump()
    if len(text.encode("utf-8")) > 12000:
        for it in payload["items"]:
            it.pop("cover", None)
        text = _dump()
    if len(text.encode("utf-8")) > 12000:
        payload["weights"] = {}
        payload["profile"].pop("clusters", None)
        text = _dump()
    size_bytes = len(text.encode("utf-8"))

    conn.execute(
        "INSERT INTO snapshots(date, generated_at, algorithm, seed, payload) VALUES(?,?,?,?,?) "
        "ON CONFLICT(date) DO UPDATE SET generated_at=excluded.generated_at, algorithm=excluded.algorithm, "
        "seed=excluded.seed, payload=excluded.payload",
        (date, now_ms, ALGORITHM, seed, text),
    )
    set_meta_sql = "INSERT INTO meta(key, value) VALUES('last_recommend_at', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value"
    conn.execute(set_meta_sql, (str(now_ms),))
    conn.commit()
    return {"snapshot": payload, "cached": False, "size_bytes": size_bytes}
