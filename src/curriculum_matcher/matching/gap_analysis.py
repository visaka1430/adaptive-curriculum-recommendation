"""
src/curriculum_matcher/matching/gap_analysis.py

The shared core for BOTH dashboard branches.

Takes a list of skills (from a student's documents OR an institution's
curriculum), compares them against the industry skill database stored in
Chroma, and classifies every sufficiently-demanded industry skill as
covered / partial / missing.

The only difference between the branches is the `level` label you pass in
("student" or "institution"); the matching logic is identical.

Run a demo (needs data/chroma built by scripts/build_skill_database.py):
    python -m curriculum_matcher.matching.gap_analysis
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):  # run as a plain script, e.g. VS Code "Run File"
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # -> src/

import json
import logging

import numpy as np
import yaml

from curriculum_matcher.nlp.embeddings import embed_texts, normalize_rows

logger = logging.getLogger("curriculum_matcher.gap_analysis")
if not logger.handlers:
    logging.basicConfig(level=logging.INFO)

# File lives at src/curriculum_matcher/matching/gap_analysis.py
PROJECT_ROOT = Path(__file__).resolve().parents[3]

_DEFAULTS = {
    "chroma_persist_dir": "data/chroma",
    "chroma_collection_name": "industry_skills",
    "embedding_model": "all-MiniLM-L6-v2",
    "covered_threshold": 0.75,  # similarity >= this  -> covered
    "partial_threshold": 0.55,  # similarity >= this  -> partial, else missing
    # total_weight is now the SUM of each source's 0-1 normalised score, so it lies
    # between 0 and the number of sources (6). Skills below this are noise.
    "min_industry_weight": 0.05,
}


def _load_config(config_path: str = "config/config.yaml") -> dict:
    path = PROJECT_ROOT / config_path
    if not path.exists():
        return dict(_DEFAULTS)
    with open(path, "r") as f:
        full = yaml.safe_load(f) or {}
    return {
        **_DEFAULTS,
        **full.get("skill_database", {}),
        **full.get("gap_analysis", {}),
    }


def _load_industry_skills(config: dict) -> dict:
    """Pulls every industry skill (name, embedding, weight, sources) out of Chroma."""
    import chromadb

    client = chromadb.PersistentClient(
        path=str(PROJECT_ROOT / config["chroma_persist_dir"])
    )
    collection = client.get_collection(name=config["chroma_collection_name"])
    data = collection.get(include=["embeddings", "documents", "metadatas"])

    names, weights, sources, vectors = [], [], [], []
    for name, emb, meta in zip(
        data["documents"], data["embeddings"], data["metadatas"]
    ):
        weight = float(meta.get("total_weight", 0))
        if weight < config["min_industry_weight"]:
            continue
        names.append(name)
        vectors.append(emb)
        weights.append(weight)
        sources.append(json.loads(meta.get("sources", "{}")))

    if not names:
        raise RuntimeError(
            "No industry skills found in Chroma - run scripts/build_skill_database.py first "
            "(or lower min_industry_weight in config.yaml)."
        )

    return {
        "names": names,
        "weights": np.array(weights),
        "sources": sources,
        "vectors": normalize_rows(np.array(vectors, dtype=float)),
    }


def analyze_gaps(
    user_skills: list[str],
    level: str = "student",
    config_path: str = "config/config.yaml",
) -> dict:
    """
    Compares user_skills against industry demand.

    Args:
        user_skills: skill strings extracted from a student's documents or a curriculum.
        level: "student" or "institution" (labels the output; logic is shared).

    Returns:
        {"level": ..., "summary": {...counts...}, "gaps": [ {skill, status, ...}, ... ]}
        sorted so the highest-demand problems come first.
    """
    config = _load_config(config_path)
    industry = _load_industry_skills(config)

    user_skills = sorted({s.lower().strip() for s in user_skills if s and s.strip()})
    if not user_skills:
        raise ValueError("No skills provided to analyze.")

    user_vectors = embed_texts(user_skills, config["embedding_model"])

    # (industry_skills x user_skills) cosine similarity matrix
    similarity = industry["vectors"] @ user_vectors.T
    best_idx = similarity.argmax(axis=1)
    best_sim = similarity.max(axis=1)

    results = []
    for i, name in enumerate(industry["names"]):
        sim = float(best_sim[i])
        if sim >= config["covered_threshold"]:
            status = "covered"
        elif sim >= config["partial_threshold"]:
            status = "partial"
        else:
            status = "missing"

        results.append(
            {
                "skill": name,
                "status": status,
                "similarity": round(sim, 3),
                "closest_user_skill": user_skills[int(best_idx[i])],
                "demand_weight": round(float(industry["weights"][i]), 3),
                "sources": industry["sources"][i],
            }
        )

    status_rank = {"missing": 0, "partial": 1, "covered": 2}
    results.sort(key=lambda r: (status_rank[r["status"]], -r["demand_weight"]))

    summary = {s: sum(1 for r in results if r["status"] == s) for s in status_rank}
    return {"level": level, "summary": summary, "gaps": results}


if __name__ == "__main__":
    # Tiny demo: a pretend student who knows a few things.
    demo_skills = [
        "python",
        "data structures",
        "sql",
        "html",
        "machine learning basics",
    ]
    report = analyze_gaps(demo_skills, level="student")
    print("Summary:", report["summary"])
    print("\nTop 10 gaps (highest-demand problems first):")
    for row in report["gaps"][:10]:
        print(
            f"  [{row['status']:<7}] {row['skill']:<30} demand={row['demand_weight']:<6} "
            f"closest='{row['closest_user_skill']}' sim={row['similarity']}"
        )
