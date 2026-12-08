"""
scripts/build_skill_database.py

Consolidates the 6 ingestion outputs into one unified skill database:
  - GitHub trends       data/processed/github_trends_<date>.json     (newest is used)
  - Job postings        data/processed/job_postings_<date>.json      (newest is used)
  - Industry reports    data/processed/industry_reports.json
  - Technology trends   data/processed/technology_trends.json
  - Research pubs       data/processed/research_publications.json
  - Certifications      data/processed/certifications.json

Every source has a different shape, so each is turned into (skill, weight) pairs, then:

  1. WEIGHTS ARE NORMALISED PER SOURCE (each source's strongest skill = 1.0).
     Without this, Stack Overflow usage counts (~12,000) drown out everything else
     (a GitHub topic count of ~100, a job-tag count of ~1). A skill's final
     total_weight is the sum of its per-source scores, so it ranges from 0 up to the
     number of sources, and rewards skills that show up in SEVERAL independent sources.
  2. Skills are embedded (curriculum_matcher.nlp.embeddings) and stored in Chroma.
  3. The same table goes into SQLite for the dashboard.

The database is REBUILT FROM SCRATCH each run, because the JSON snapshots are the
source of truth. That means a skill that stops appearing disappears, instead of
lingering with stale weights.

Run from the project root:   python scripts/build_skill_database.py
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(
    0, str(PROJECT_ROOT / "src")
)  # so this script runs without `pip install -e .`

import yaml  # noqa: E402

from curriculum_matcher.nlp.embeddings import embed_texts  # noqa: E402
from curriculum_matcher.nlp.skill_extractor import extract_skills_from_text  # noqa: E402

logger = logging.getLogger("curriculum_matcher.build_skill_database")
if not logger.handlers:
    logging.basicConfig(level=logging.INFO)

# Where the first versions of the GitHub/jobs scrapers accidentally wrote their output
# (relative-path bug). We still look here as a fallback, and warn.
STRAY_PROCESSED_DIR = (
    PROJECT_ROOT
    / "src"
    / "curriculum_matcher"
    / "data_ingestion"
    / "data"
    / "processed"
)


# ---------------------------------------------------------------------------
# Config + file helpers
# ---------------------------------------------------------------------------


def _load_config(config_path: str = "config/config.yaml") -> dict:
    defaults = {
        "processed_dir": "data/processed",
        "chroma_persist_dir": "data/chroma",
        "chroma_collection_name": "industry_skills",
        "sqlite_path": "data/skills.db",
        "embedding_model": "all-MiniLM-L6-v2",
    }
    path = PROJECT_ROOT / config_path
    if not path.exists():
        logger.warning("Config file %s not found, using defaults", path)
        return defaults
    with open(path, "r") as f:
        full_config = yaml.safe_load(f) or {}
    return {**defaults, **full_config.get("skill_database", {})}


def _find_file(processed_dir: Path, name_or_pattern: str) -> Path | None:
    """Newest match in data/processed, falling back to the stray scraper folder."""
    for folder in (processed_dir, STRAY_PROCESSED_DIR):
        matches = sorted(folder.glob(name_or_pattern)) if folder.exists() else []
        if matches:
            if folder == STRAY_PROCESSED_DIR:
                logger.warning(
                    "%s found in the stray folder %s - move it to %s",
                    matches[-1].name,
                    folder,
                    processed_dir,
                )
            return matches[-1]
    logger.warning("No file matching %s found in %s", name_or_pattern, processed_dir)
    return None


def _load_json(path: Path | None):
    if path is None or not path.exists():
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _clean(skill: str) -> str:
    return re.sub(r"\s+", " ", str(skill).lower().strip())


# ---------------------------------------------------------------------------
# Per-source extraction: each returns a list of (skill, raw_weight)
# ---------------------------------------------------------------------------


def extract_from_github(data) -> list[tuple[str, float]]:
    if not data:
        return []
    entries = [(name, float(count)) for name, count in data.get("top_languages", [])]
    entries += [(name, float(count)) for name, count in data.get("top_topics", [])]
    return entries


def extract_from_job_postings(data) -> list[tuple[str, float]]:
    """RemoteOK has pre-tagged skills; Adzuna only has text, so it goes through the extractor."""
    if not data:
        return []
    entries = []
    for job in data.get("jobs", []):
        if job.get("tags"):
            entries += [(tag, 1.0) for tag in job["tags"]]
        else:
            text = f"{job.get('title', '')} {job.get('description', '')}"
            entries += [(skill, 1.0) for skill in extract_skills_from_text(text)]
    return entries


def extract_from_industry_reports(data) -> list[tuple[str, float]]:
    if not data:
        return []
    return [
        (t["name"], float(t.get("mentions", 1)))
        for r in data
        for t in r.get("technologies", [])
    ]


def extract_from_technology_trends(data) -> list[tuple[str, float]]:
    if not data:
        return []
    return [
        (row["technology"], float(row.get("stackoverflow_usage_count", 0) or 0))
        for row in data
    ]


def extract_from_research_publications(data) -> list[tuple[str, float]]:
    if not data:
        return []
    entries = []
    for paper in data:
        text = f"{paper.get('title', '')} {paper.get('abstract', '')}"
        entries += [(skill, 1.0) for skill in extract_skills_from_text(text)]
    return entries


def extract_from_certifications(data) -> list[tuple[str, float]]:
    """trend_score is null until Google Trends scoring is re-enabled, so weight defaults to 1."""
    if not data:
        return []
    return [(cert["name"], float(cert.get("trend_score") or 1.0)) for cert in data]


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


def aggregate_skills(source_entries: dict[str, list[tuple[str, float]]]) -> dict:
    """
    Returns {skill: {"total_weight": float, "sources": {src: raw}, "source_scores": {src: 0-1}}}

    total_weight = sum over sources of (that source's raw weight / that source's max).
    """
    per_source: dict[str, dict[str, float]] = {}
    for source, entries in source_entries.items():
        totals: dict[str, float] = defaultdict(float)
        for skill, weight in entries:
            key = _clean(skill)
            if key:
                totals[key] += weight
        if totals:
            per_source[source] = dict(totals)

    aggregated: dict[str, dict] = {}
    for source, totals in per_source.items():
        peak = max(totals.values()) or 1.0
        for skill, raw in totals.items():
            rec = aggregated.setdefault(
                skill, {"total_weight": 0.0, "sources": {}, "source_scores": {}}
            )
            score = raw / peak
            rec["sources"][source] = raw
            rec["source_scores"][source] = round(score, 4)
            rec["total_weight"] += score

    for rec in aggregated.values():
        rec["total_weight"] = round(rec["total_weight"], 4)
    return aggregated


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


def store_in_chroma(aggregated: dict, config: dict) -> None:
    import chromadb

    persist_dir = PROJECT_ROOT / config["chroma_persist_dir"]
    persist_dir.mkdir(parents=True, exist_ok=True)
    client = chromadb.PersistentClient(path=str(persist_dir))

    # Embed FIRST. If this fails (model download, memory...), the old collection is still
    # in place and the app keeps working with last week's data.
    names = list(aggregated)
    logger.info(
        "Embedding %d unique skills with %s", len(names), config["embedding_model"]
    )
    embeddings = embed_texts(names, config["embedding_model"])

    try:  # then rebuild from scratch (see module docstring)
        client.delete_collection(config["chroma_collection_name"])
    except Exception:
        pass
    collection = client.create_collection(name=config["chroma_collection_name"])

    now = datetime.now(timezone.utc).isoformat()
    batch = 2000  # Chroma limits how many items one call may carry
    for start in range(0, len(names), batch):
        chunk = names[start : start + batch]
        collection.add(
            ids=chunk,  # the skill name itself is the id: no slug collisions
            embeddings=embeddings[start : start + batch].tolist(),
            documents=chunk,
            metadatas=[
                {
                    "total_weight": aggregated[n]["total_weight"],
                    "sources": json.dumps(aggregated[n]["sources"]),
                    "source_scores": json.dumps(aggregated[n]["source_scores"]),
                    "updated_at": now,
                }
                for n in chunk
            ],
        )
    logger.info(
        "Stored %d skills in Chroma collection '%s'",
        len(names),
        config["chroma_collection_name"],
    )


def store_in_sqlite(aggregated: dict, config: dict) -> None:
    db_path = PROJECT_ROOT / config["sqlite_path"]
    db_path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("DROP TABLE IF EXISTS skills")
    cur.execute(
        """
        CREATE TABLE skills (
            skill_name TEXT PRIMARY KEY,
            total_weight REAL NOT NULL,
            source_breakdown TEXT NOT NULL,
            source_scores TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    now = datetime.now(timezone.utc).isoformat()
    cur.executemany(
        "INSERT INTO skills VALUES (?, ?, ?, ?, ?)",
        [
            (
                name,
                rec["total_weight"],
                json.dumps(rec["sources"]),
                json.dumps(rec["source_scores"]),
                now,
            )
            for name, rec in aggregated.items()
        ],
    )
    conn.commit()
    conn.close()
    logger.info("Stored %d skills in SQLite at %s", len(aggregated), db_path)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def build_skill_database(config_path: str = "config/config.yaml") -> dict:
    config = _load_config(config_path)
    processed = PROJECT_ROOT / config["processed_dir"]

    source_entries = {
        "github": extract_from_github(
            _load_json(_find_file(processed, "github_trends_*.json"))
        ),
        "job_postings": extract_from_job_postings(
            _load_json(_find_file(processed, "job_postings_*.json"))
        ),
        "industry_reports": extract_from_industry_reports(
            _load_json(_find_file(processed, "industry_reports.json"))
        ),
        "technology_trends": extract_from_technology_trends(
            _load_json(_find_file(processed, "technology_trends.json"))
        ),
        "research_publications": extract_from_research_publications(
            _load_json(_find_file(processed, "research_publications.json"))
        ),
        "certifications": extract_from_certifications(
            _load_json(_find_file(processed, "certifications.json"))
        ),
    }

    for name, entries in source_entries.items():
        logger.info("%-22s %d skill mentions", name, len(entries))

    aggregated = aggregate_skills(source_entries)
    if not aggregated:
        sys.exit(
            "No skills extracted from any source - check that the JSON files are in "
            + str(processed)
        )
    logger.info("Aggregated into %d unique skills", len(aggregated))

    store_in_chroma(aggregated, config)
    store_in_sqlite(aggregated, config)
    return aggregated


if __name__ == "__main__":
    result = build_skill_database()
    top = sorted(result.items(), key=lambda kv: kv[1]["total_weight"], reverse=True)[
        :10
    ]
    print("\nTop 10 skills by combined score (max possible = number of sources):")
    for skill, info in top:
        print(f"  {skill:<30} {info['total_weight']:<6} from {sorted(info['sources'])}")
