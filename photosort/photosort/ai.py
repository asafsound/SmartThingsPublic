"""Stage 4 (optional): CLIP-based aesthetic score and topic tags, fully local.

* Aesthetic score: the LAION "improved aesthetic predictor" (a small MLP on top of
  OpenAI CLIP ViT-L/14 image embeddings, trained on human ratings). Output ~1..10.
* Topic tags: zero-shot classification with the same CLIP model.
* The CLIP embedding is stored, so burst detection can also use visual similarity.

Runs on the Apple Silicon GPU (MPS) when available. Needs `pip install -e ".[ai]"`.
The first run downloads ~900 MB of CLIP weights (cached under ~/.cache).
"""
from __future__ import annotations

import json
import urllib.request
from pathlib import Path
from typing import Callable

import numpy as np

from .db import Catalog

AESTHETIC_URL = ("https://github.com/christophschuhmann/improved-aesthetic-predictor/raw/main/"
                 "sac+logos+ava1-l14-linearMSE.pth")

# key: (Hebrew label shown in the review page, English prompts for CLIP)
TOPICS: dict[str, tuple[str, list[str]]] = {
    "landscape": ("נוף", ["a scenic landscape photo of nature", "a wide view of a valley"]),
    "mountains": ("הרים וטיולים", ["mountains", "a hiking trail in the mountains"]),
    "sea": ("ים וחוף", ["a beach", "the sea and ocean waves", "a lake"]),
    "city": ("עיר ורחוב", ["a city street", "street photography in a city"]),
    "architecture": ("אדריכלות", ["architecture of a building", "the interior of a building"]),
    "portrait": ("פורטרט", ["a portrait photo of one person", "a close-up of a face"]),
    "people": ("אנשים וקבוצות", ["a group of people", "friends or family together"]),
    "kids": ("ילדים", ["a child", "kids playing"]),
    "pets": ("חיות מחמד", ["a dog", "a cat"]),
    "wildlife": ("חיות בר וציפורים", ["a wild animal in nature", "a bird"]),
    "food": ("אוכל", ["food on a plate", "a meal on a table"]),
    "sunset": ("שקיעה וזריחה", ["a sunset", "a sunrise with a colorful sky"]),
    "night": ("לילה", ["a photo taken at night", "city lights at night", "stars in the night sky"]),
    "flowers": ("פרחים ומאקרו", ["flowers", "a macro close-up photo of a small object"]),
    "event": ("אירועים והופעות", ["a wedding", "a party", "a concert on stage"]),
    "sport": ("ספורט", ["people playing sports", "an athlete in action"]),
    "vehicles": ("רכבים", ["a car", "a motorcycle", "an airplane", "a train"]),
    "documents": ("מסמכים ושלטים", ["a photo of a document", "a sign with text",
                                     "a whiteboard or a screen"]),
}


def pick_device():
    import torch
    if torch.backends.mps.is_available():
        return "mps"
    if torch.cuda.is_available():
        return "cuda"
    return "cpu"


def _aesthetic_head(cache_dir: Path, device):
    import torch
    from torch import nn

    class MLP(nn.Module):
        def __init__(self, d=768):
            super().__init__()
            self.layers = nn.Sequential(
                nn.Linear(d, 1024), nn.Dropout(0.2), nn.Linear(1024, 128), nn.Dropout(0.2),
                nn.Linear(128, 64), nn.Dropout(0.1), nn.Linear(64, 16), nn.Linear(16, 1))

        def forward(self, x):
            return self.layers(x)

    path = cache_dir / "models" / "sac+logos+ava1-l14-linearMSE.pth"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".part")
        urllib.request.urlretrieve(AESTHETIC_URL, tmp)
        tmp.rename(path)
    m = MLP()
    m.load_state_dict(torch.load(path, map_location="cpu"))
    return m.to(device).eval()


class Scorer:
    def __init__(self, cache_dir: Path, device: str | None = None):
        import open_clip
        import torch
        self.torch = torch
        self.device = device or pick_device()
        self.model, _, self.preprocess = open_clip.create_model_and_transforms(
            "ViT-L-14", pretrained="openai", device=self.device)
        self.model.eval()
        self.tokenizer = open_clip.get_tokenizer("ViT-L-14")
        try:
            self.head = _aesthetic_head(Path(cache_dir), self.device)
        except Exception as e:  # no network etc.: tags + similarity still work
            print(f"  ! aesthetic model unavailable ({e}); continuing with tags only")
            self.head = None
        self.topic_keys = list(TOPICS)
        prompts, owners = [], []
        for i, k in enumerate(self.topic_keys):
            for p in TOPICS[k][1]:
                prompts.append(f"a photo of {p}" if not p.startswith("a photo") else p)
                owners.append(i)
        with torch.no_grad():
            t = self.model.encode_text(self.tokenizer(prompts).to(self.device)).float()
            t = t / t.norm(dim=-1, keepdim=True)
        self.text = t
        self.owners = torch.tensor(owners, device=self.device)

    def score(self, images) -> list[dict]:
        torch = self.torch
        batch = torch.stack([self.preprocess(im) for im in images]).to(self.device)
        with torch.no_grad():
            emb = self.model.encode_image(batch).float()
            emb = emb / emb.norm(dim=-1, keepdim=True)
            aest = self.head(emb).squeeze(-1) if self.head is not None else None
            sims = emb @ self.text.T  # (B, prompts)
            n = len(self.topic_keys)
            cat_sims = torch.full((emb.shape[0], n), -1.0, device=self.device)
            for j in range(n):
                cat_sims[:, j] = sims[:, self.owners == j].max(dim=1).values
            probs = (cat_sims * 100.0).softmax(dim=1)
        out = []
        for b in range(emb.shape[0]):
            p = probs[b].cpu().numpy()
            order = np.argsort(-p)
            tags = [self.topic_keys[i] for i in order[:3] if p[i] >= 0.25]
            if not tags and p[order[0]] >= 0.12:
                tags = [self.topic_keys[order[0]]]
            out.append({"aesthetic": float(aest[b].item()) if aest is not None else None,
                        "tags": tags,
                        "embedding": emb[b].cpu().numpy().astype(np.float16).tobytes()})
        return out


def run_ai(cat: Catalog, cache_dir: Path, batch_size: int = 16,
           progress: Callable[[str, int, int], None] | None = None) -> dict:
    from PIL import Image
    rows = cat.q("SELECT id, thumb FROM shots WHERE analysis_done=1 AND thumb IS NOT NULL"
                 " AND ai_done=0 ORDER BY taken_ts")
    if not rows:
        return {"scored": 0}
    scorer = Scorer(cache_dir)
    done = 0
    for i in range(0, len(rows), batch_size):
        chunk = rows[i:i + batch_size]
        ims, ids = [], []
        for r in chunk:
            try:
                ims.append(Image.open(Path(cache_dir) / r["thumb"]).convert("RGB"))
                ids.append(r["id"])
            except OSError:
                cat.update_shot(r["id"], ai_done=1)
        if ims:
            for sid, res in zip(ids, scorer.score(ims)):
                cat.update_shot(sid, ai_done=1, aesthetic=res["aesthetic"],
                                tags=json.dumps(res["tags"]), embedding=res["embedding"])
                done += 1
        cat.commit()
        if progress:
            progress("ai", min(i + batch_size, len(rows)), len(rows))
    cat.set("ai_device", scorer.device)
    return {"scored": done, "device": scorer.device}


def ai_available() -> tuple[bool, str]:
    try:
        import open_clip  # noqa: F401
        import torch  # noqa: F401
        return True, ""
    except ImportError as e:
        return False, str(e)
