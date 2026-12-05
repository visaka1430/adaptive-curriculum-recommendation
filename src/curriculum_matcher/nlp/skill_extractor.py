"""
src/curriculum_matcher/nlp/skill_extractor.py

Finds known skill names inside free text (a job description, a paper abstract,
a syllabus). It matches against a vocabulary, so the vocabulary decides how
good the extraction is.

VOCABULARY SOURCES (first match wins; they are merged if several exist):
  1. data/external/skills_taxonomy.json
  2. data/raw/skills_taxonomy/skills_taxonomy.json
  3. any *.json / *.csv inside data/raw/skills_taxonomy/
       - JSON: a flat list of strings
       - CSV : an ESCO "skills_en.csv" works as-is (uses preferredLabel and altLabels);
               other CSVs use a column named skill / name / label, or the first column
  4. a built-in ~120-term fallback list (only used if none of the above exist)

HOW MATCHING WORKS: the text is split into tokens, and every run of 1 to 6
consecutive tokens is looked up in a set. That is one set lookup per phrase, so
it stays fast even with a 14,000-term ESCO vocabulary (the first version looped
over every term for every text, which would crawl at that size).

Matches come back lowercase, deduplicated, in order of first appearance.
"""

from __future__ import annotations

import csv
import json
import logging
import re
from pathlib import Path

logger = logging.getLogger("curriculum_matcher.skill_extractor")
if not logger.handlers:
    logging.basicConfig(level=logging.INFO)

# File lives at src/curriculum_matcher/nlp/skill_extractor.py
PROJECT_ROOT = Path(__file__).resolve().parents[3]

TAXONOMY_JSON_CANDIDATES = [
    PROJECT_ROOT / "data" / "external" / "skills_taxonomy.json",
    PROJECT_ROOT / "data" / "raw" / "skills_taxonomy" / "skills_taxonomy.json",
]
TAXONOMY_DIR = PROJECT_ROOT / "data" / "raw" / "skills_taxonomy"

MAX_WORDS = 6  # longest skill phrase we try to match

# Small bootstrap vocabulary - used ONLY when no taxonomy file is found.
# Deliberately avoids ambiguous words ("go", "r", "c") that appear in normal English.
_FALLBACK_VOCABULARY = [
    # languages
    "python", "java", "javascript", "typescript", "c programming", "c++", "c#", "golang",
    "rust", "kotlin", "swift", "php", "ruby", "scala", "matlab", "bash", "html", "css",
    # data / databases
    "sql", "nosql", "mongodb", "postgresql", "mysql", "sqlite", "redis", "elasticsearch",
    "data science", "data analysis", "data engineering", "big data", "data visualization",
    "pandas", "numpy", "spark", "hadoop", "airflow", "kafka", "tableau", "power bi", "excel",
    # ai / ml
    "machine learning", "deep learning", "natural language processing", "nlp",
    "computer vision", "reinforcement learning", "large language models", "generative ai",
    "prompt engineering", "scikit-learn", "tensorflow", "pytorch", "keras",
    # web / apps
    "react", "angular", "vue", "node.js", "django", "flask", "fastapi", "spring boot",
    "rest api", "graphql", "microservices", "web development", "full stack development",
    "mobile app development", "android", "ios",
    # cloud / devops
    "docker", "kubernetes", "aws", "azure", "gcp", "terraform", "git", "github", "ci/cd",
    "devops", "linux", "cloud computing", "serverless",
    # core CS
    "data structures", "algorithms", "object-oriented programming",
    "object oriented programming", "operating systems", "computer networks",
    "compiler design", "database management", "software engineering",
    "design patterns", "unit testing", "version control", "system design",
    "distributed systems", "computer architecture", "theory of computation",
    # security / emerging
    "cybersecurity", "cryptography", "ethical hacking", "penetration testing",
    "blockchain", "internet of things", "embedded systems", "robotics",
    # process
    "agile", "scrum", "project management", "technical writing",
]

# One token = letters/digits, optionally with + # . / - inside (c++, c#, node.js, ci/cd,
# object-oriented), never ending in punctuation.
_TOKEN = re.compile(r"[a-z0-9](?:[a-z0-9+#./\-]*[a-z0-9+#])?")

_VOCAB: frozenset[str] = frozenset()
_MAX_N = 1


def _clean(term: str) -> str:
    return re.sub(r"\s+", " ", term.lower().strip())


def _read_json(path: Path):
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    for item in data:
        if isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            for key in ("name", "skill", "preferredLabel", "label"):
                if isinstance(item.get(key), str):
                    yield item[key]
                    break


def _read_csv(path: Path):
    csv.field_size_limit(10_000_000)  # ESCO descriptions are long
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        cols = reader.fieldnames or []
        label_col = next((c for c in ("preferredLabel", "skill", "name", "label") if c in cols),
                         cols[0] if cols else None)
        if label_col is None:
            return
        alt_col = "altLabels" if "altLabels" in cols else None
        for row in reader:
            if row.get(label_col):
                yield row[label_col]
            if alt_col and row.get(alt_col):
                for alt in row[alt_col].split("\n"):
                    yield alt


def _taxonomy_files() -> list[Path]:
    files = [p for p in TAXONOMY_JSON_CANDIDATES if p.exists()]
    if TAXONOMY_DIR.exists():
        files += sorted(TAXONOMY_DIR.glob("*.json")) + sorted(TAXONOMY_DIR.glob("*.csv"))
    seen, unique = set(), []
    for p in files:
        if p.resolve() not in seen:
            seen.add(p.resolve())
            unique.append(p)
    return unique


def reload_vocabulary() -> int:
    """(Re)builds the vocabulary from disk. Returns its size."""
    global _VOCAB, _MAX_N

    raw_terms: list[str] = []
    files = _taxonomy_files()
    for path in files:
        reader = _read_csv if path.suffix.lower() == ".csv" else _read_json
        before = len(raw_terms)
        raw_terms.extend(reader(path))
        logger.info("Loaded %d terms from %s", len(raw_terms) - before, path)

    if not files:
        logger.warning(
            "No skills taxonomy found (looked in data/external/ and data/raw/skills_taxonomy/) - "
            "using the %d-term fallback list. Add an ESCO/O*NET export for real coverage.",
            len(_FALLBACK_VOCABULARY),
        )
        raw_terms = list(_FALLBACK_VOCABULARY)

    vocab = set()
    for term in raw_terms:
        t = _clean(term)
        if 2 <= len(t) <= 60 and len(t.split()) <= MAX_WORDS and not t.isdigit():
            vocab.add(t)

    _VOCAB = frozenset(vocab)
    _MAX_N = max((len(t.split()) for t in _VOCAB), default=1)
    return len(_VOCAB)


reload_vocabulary()  # once at import time


def extract_skills_from_text(text: str) -> list[str]:
    """
    Returns the vocabulary skills mentioned in `text`.

    >>> extract_skills_from_text("We use Python, C++ and Node.js with CI/CD.")
    ['python', 'c++', 'node.js', 'ci/cd']
    """
    if not text:
        return []

    tokens = []
    for tok in _TOKEN.findall(text.lower()):
        # "MySQL/PostgreSQL" is two skills, but "ci/cd" is one - split a slash-joined
        # token only when the whole thing is not itself a known skill.
        if "/" in tok and tok not in _VOCAB:
            tokens.extend(part for part in tok.split("/") if part)
        else:
            tokens.append(tok)

    found: list[str] = []
    seen: set[str] = set()
    n_tokens = len(tokens)

    for i in range(n_tokens):
        for n in range(1, min(_MAX_N, n_tokens - i) + 1):
            phrase = " ".join(tokens[i : i + n])
            if phrase in _VOCAB and phrase not in seen:
                seen.add(phrase)
                found.append(phrase)
    return found
