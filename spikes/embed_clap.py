import json, os, numpy as np, soundfile as sf, onnxruntime as ort
from transformers import ClapFeatureExtractor
items = json.load(open('spike3_items.json'))
good = set(json.load(open('clips_ok.json')))
items = [x for x in items if x['hash'] in good]
fe = ClapFeatureExtractor(sampling_rate=48000, feature_size=64, hop_length=480, max_length_s=10, padding="repeatpad", truncation="rand_trunc", fft_window_size=1024, frequency_min=50, frequency_max=14000, nb_frequency_bins=513, n_fft=1024)
sess = ort.InferenceSession('/tmp/spike/clap/audio_model.onnx', providers=['CPUExecutionProvider'])
embs, kept = [], []
B = 8
for i in range(0, len(items), B):
    batch = items[i:i+B]
    xs = []
    for it in batch:
        a, sr = sf.read(f"clips/{it['hash']}.wav", dtype='float32')
        assert sr == 48000
        x = fe(a, sampling_rate=48000, return_tensors="np")["input_features"].astype(np.float32)
        xs.append(x[0])
    inp = np.stack(xs, axis=0)
    e = sess.run(None, {"input_features": inp})[0]
    embs.append(e); kept += batch
    if (i // B) % 5 == 0: print(f"  {len(kept)}/{len(items)}", flush=True)
E = np.concatenate(embs, axis=0)
E = E / np.linalg.norm(E, axis=1, keepdims=True)
groups = [x['src'] for x in kept]
S = E @ E.T
n = len(kept)
within, cross = [], []
for i in range(n):
    for j in range(i+1, n):
        (within if groups[i] == groups[j] else cross).append(float(S[i, j]))
within, cross = np.array(within), np.array(cross)
# leave-one-out 1-NN accuracy
nn_ok = 0
for i in range(n):
    s = S[i].copy(); s[i] = -9
    j = int(np.argmax(s))
    nn_ok += int(groups[j] == groups[i])
# per-group
pg = {}
for g in sorted(set(groups)):
    idx = [i for i, x in enumerate(groups) if x == g]
    w = [S[i, j] for a, i in enumerate(idx) for j in idx[a+1:]]
    c = [S[i, j] for i in idx for j in range(n) if groups[j] != g]
    pg[g] = {"n": len(idx), "within": round(float(np.mean(w)), 4), "cross": round(float(np.mean(c)), 4)}
out = {
    "n": n, "groups": {g: groups.count(g) for g in sorted(set(groups))},
    "within_mean": round(float(within.mean()), 4), "cross_mean": round(float(cross.mean()), 4),
    "delta": round(float(within.mean() - cross.mean()), 4),
    "within_std": round(float(within.std()), 4), "cross_std": round(float(cross.std()), 4),
    "loo_1nn_acc": round(nn_ok / n, 4),
    "per_group": pg,
    "dim": int(E.shape[1]),
}
json.dump(out, open('spike3_results.json', 'w'), ensure_ascii=False, indent=2)
np.save('clap_emb.npy', E)
json.dump([{k: x.get(k) for k in ('hash','name','singer','src')} for x in kept], open('spike3_kept.json','w'), ensure_ascii=False)
print(json.dumps(out, ensure_ascii=False, indent=2))
