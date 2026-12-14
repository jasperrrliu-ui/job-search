"""Line selection v5: classifier scores -> three bands -> middle band judged by the LLM.

Copied from the tested notebooks (Retrain_3_Labels cell 5, Pipeline_Test_v5 cells 1-3 and E).
Behaviour must stay identical to those notebooks, because the benchmark numbers come from them.

Usage:
    import cg_v5 as cg, select_v5 as sel
    models = sel.load_models(["model3label_v5_s1.pt", "model3label_v5_s2.pt", "model3label_v5_s3.pt"])
    lines = cg.prepare(description_text)
    scores = sel.score_lines(models, lines)                    # (n, 3) array, columns G, S, I
    picked, trace = sel.select(lines, scores, ask_llm, guide, title, company)
    # picked: {line n: {"G", "S", "I"} subset}  -> parser_v6.parse(job, lines, picked, ask_llm)

ask_llm(messages) -> dict must send OpenAI-style chat messages to gpt-oss-120b (temperature 0,
default reasoning effort) and return the JSON object found in the reply.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

import numpy as np

import cg_v5 as cg

SELECT_VERSION = "select-v5"
KINDS = "GSI"
HIGH, LOW = 0.9, 0.01        # max score >= HIGH: keep; < LOW: drop; otherwise ask the LLM
CHUNK = 60                   # lines per LLM call; unmarked lines are context only


def simple_features(r):
    letters = len(re.findall("[A-Za-z]", r["text"]))
    return [r["is_heading"], r["had_bullet"], r["ends_with_colon"], r["has_digit"],
            float(np.log1p(r["n_words"])), r["n_words"] <= 2 or letters < 4]


@dataclass
class Models:
    nets: list
    tok: object
    mean: np.ndarray
    std: np.ndarray
    max_len: int
    device: str


def load_models(paths, device=None):
    """Load the 3 seed checkpoints (state_dict, base, max_len, simple_mean, simple_std, kinds)."""
    import torch
    from transformers import AutoModel, AutoTokenizer

    device = device or ("cuda" if torch.cuda.is_available() else "cpu")
    ckpts = [torch.load(p, map_location="cpu") for p in paths]
    base, max_len = ckpts[0]["base"], ckpts[0]["max_len"]
    assert all(c["base"] == base and c["kinds"] == KINDS for c in ckpts)

    class Net(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.encoder = AutoModel.from_pretrained(base)
            self.dropout = torch.nn.Dropout(0.1)
            self.head = torch.nn.Linear(self.encoder.config.hidden_size + 6, len(KINDS))

        def forward(self, simple, **enc):
            return self.head(self.dropout(torch.cat([self.encoder(**enc).last_hidden_state[:, 0], simple], 1)))

    nets = []
    for c in ckpts:
        net = Net()
        net.load_state_dict(c["state_dict"])
        nets.append(net.to(device).eval())
    return Models(nets, AutoTokenizer.from_pretrained(base), np.array(ckpts[0]["simple_mean"], dtype=np.float32),
                  np.array(ckpts[0]["simple_std"], dtype=np.float32), max_len, device)


def score_lines(m: Models, lines, batch=128):
    """Average of the 3 seeds' sigmoid scores. Input text pair: (heading path, line)."""
    import torch

    out = np.zeros((len(lines), len(KINDS)))
    with torch.no_grad():
        for i in range(0, len(lines), batch):
            rs = lines[i:i + batch]
            enc = m.tok([cg.hd(r) for r in rs], [r["text"] for r in rs], truncation="longest_first",
                        max_length=m.max_len, padding=True, return_tensors="pt")
            enc["simple"] = torch.from_numpy(((np.array([simple_features(r) for r in rs], dtype=np.float32) - m.mean) / m.std).astype(np.float32))
            enc = {k: v.to(m.device) for k, v in enc.items()}
            out[i:i + len(rs)] = np.mean([torch.sigmoid(net(**enc)).cpu().numpy() for net in m.nets], 0)
    return out


def ask_lines(title, company, lines, ask, ask_llm, guide):
    """The whole JD in 60-line chunks; lines marked * are judged with the v5 labelling guide.
    Returns {n: {"G": [...], "S": [...], "I": [...]}}; spans not found in the line are discarded."""
    got = {}
    for i in range(0, len(lines), CHUNK):
        chunk = lines[i:i + CHUNK]
        if not any(r["n"] in ask for r in chunk):
            continue
        body = "\n".join(f"{'*' if r['n'] in ask else ' '}{r['n']}: [{cg.hd(r)}] {r['text']}" for r in chunk)
        user = (f"Job title: {title} ({company})\nAnswer only for lines marked with *. The other lines are context.\n\nLines:\n{body}")
        ans = ask_llm([{"role": "system", "content": guide}, {"role": "user", "content": user}])
        text = {r["n"]: cg.norm(r["text"]) for r in chunk}
        for item in ans.get("lines") or []:
            try:
                n = int(str(item.get("n")).strip().lstrip("*Ll"))
            except (TypeError, ValueError):
                continue
            if n not in ask or n not in text:
                continue
            f = {}
            for k in KINDS:
                ok = [v for v in (item.get(k) or []) if isinstance(v, str) and v.strip() and cg.norm(v) in text[n]]
                if ok:
                    f[k] = ok
            if f:
                got[n] = f
    return got


def select(lines, scores, ask_llm, guide, title, company):
    """Returns (picked, trace). picked: {n: set of labels} for every kept line (G, S and/or I)."""
    band = {}
    for r, p in zip(lines, scores):
        band[r["n"]] = "keep" if p.max() >= HIGH else ("drop" if p.max() < LOW else "mid")
    got = ask_lines(title, company, lines, {n for n, b in band.items() if b == "mid"}, ask_llm, guide)
    picked, trace = {}, []
    for r, p in zip(lines, scores):
        n = r["n"]
        if band[n] == "keep":
            cats = {k for k, x in zip(KINDS, p) if x >= .5} or {KINDS[int(np.argmax(p))]}
        elif band[n] == "mid":
            cats = set(got.get(n, {}))
        else:
            cats = set()
        if cats:
            picked[n] = cats
        trace.append(dict(n=n, band=band[n], scores={k: round(float(x), 4) for k, x in zip(KINDS, p)}, picked=sorted(cats)))
    return picked, trace
