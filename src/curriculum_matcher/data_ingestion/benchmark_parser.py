"""
src/curriculum_matcher/data_ingestion/benchmark_parser.py

Reads the compiled benchmark PDF (MIT_CS_6-3.pdf) and writes
data/processed/benchmark_<pdf stem>.json in the SAME shape as the
curriculum_*.json that pdf_parser.py produces, so both can be compared.

Why a separate parser: pdf_parser.py splits courses by BE_CSE-style codes
(MA25C01); this PDF uses MIT codes (6.1210) and a different layout:

    6.1210 Introduction to Algorithms
    Units (lecture-lab-prep): ...  |  Prerequisites: ...
    Description: ...
    Topics:
    - topic
    Source: ...
    ...
    Additional subjects (titles only)
    - 6.3700 Introduction to Probability

Run (project root, venv active):
    python -m curriculum_matcher.data_ingestion.benchmark_parser data/raw/curricula/MIT_CS_6-3.pdf
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # -> src/

import json
import logging
import re
from collections import Counter
from datetime import datetime, timezone

import pymupdf

from curriculum_matcher.nlp.skill_extractor import extract_skills_from_text

logger = logging.getLogger("curriculum_matcher.benchmark_parser")
if not logger.handlers:
    logging.basicConfig(level=logging.INFO)

# src/curriculum_matcher/data_ingestion/benchmark_parser.py -> project root
PROJECT_ROOT = Path(__file__).resolve().parents[3]
OUT_DIR = PROJECT_ROOT / "data" / "processed"

COURSE_HEADER = re.compile(r"^(6\.\d{4}(?:\[J\])?)\s+(\S.*)$")
BULLET = re.compile(r"^[•\-\*]\s*(.+)$")
SECTION_TITLE_ONLY = "additional subjects"
STOP_LINES = ("units (", "description:", "topics:", "source:")


def read_text(pdf_path: Path) -> list[str]:
    with pymupdf.open(pdf_path) as doc:
        text = "\n".join(page.get_text() for page in doc)
    return [ln.strip() for ln in text.splitlines()]


def parse(lines: list[str]) -> list[dict]:
    courses: list[dict] = []
    cur: dict | None = None
    field = None            # "title" | "desc" | "topics" | None
    title_only = False

    def close():
        nonlocal cur
        if cur:
            cur["title"] = " ".join(cur["title"].split())
            cur["description"] = " ".join(cur["description"].split())
            courses.append(cur)
        cur = None

    for ln in lines:
        low = ln.lower()
        if low.startswith(SECTION_TITLE_ONLY):
            close(); title_only = True; field = None
            continue

        if title_only:                       # "- 6.3700 Introduction to Probability"
            m = BULLET.match(ln)
            if m:
                h = COURSE_HEADER.match(m.group(1))
                if h:
                    courses.append({"course_code": h.group(1), "title": h.group(2).strip(),
                                    "description": "", "topics": [], "title_only": True})
            continue

        h = COURSE_HEADER.match(ln)
        if h:
            close()
            cur = {"course_code": h.group(1), "title": h.group(2), "description": "",
                   "topics": [], "title_only": False}
            field = "title"
            continue
        if cur is None:
            continue

        if low.startswith("units ("):
            field = None
        elif low.startswith("description:"):
            cur["description"] = ln.split(":", 1)[1].strip(); field = "desc"
        elif low.startswith("topics:"):
            field = "topics"
        elif low.startswith("source:"):
            field = None
        elif field == "title":               # header wrapped onto a second line
            cur["title"] += " " + ln
        elif field == "desc" and ln:
            cur["description"] += " " + ln
        elif field == "topics":
            b = BULLET.match(ln)
            if b:
                cur["topics"].append(b.group(1).strip())
    close()
    return courses


def build(pdf_path: Path) -> dict:
    raw = parse(read_text(pdf_path))
    courses, program_counts = [], Counter()
    for c in raw:
        text = " ".join([c["title"], c["description"], " ".join(c["topics"])])
        skills = extract_skills_from_text(text)
        program_counts.update(skills)
        courses.append({
            "course_code": c["course_code"], "title": c["title"],
            "content_chars": len(text), "skills": skills, "topics": c["topics"],
            "title_only": c["title_only"],
        })
    return {
        "source_file": pdf_path.name,
        "benchmark": True,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "course_count": len(courses),
        "courses": courses,
        "program_skills": sorted(program_counts),
        "skill_course_counts": dict(program_counts.most_common()),
    }


def save(result: dict, pdf_path: Path) -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"benchmark_{pdf_path.stem}.json"
    with open(out, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)
    return out


def _resolve_pdf(argv: list[str]) -> Path:
    if len(argv) > 1:
        p = Path(argv[1])
        return p if p.is_absolute() else Path.cwd() / p
    found = sorted((PROJECT_ROOT / "data" / "raw" / "curricula").glob("MIT*.pdf"))
    if not found:
        raise SystemExit("Pass the PDF path, e.g. data/raw/curricula/MIT_CS_6-3.pdf")
    return found[0]


if __name__ == "__main__":
    pdf = _resolve_pdf(sys.argv)
    result = build(pdf)
    out = save(result, pdf)
    with_skills = sum(1 for c in result["courses"] if c["skills"])
    print(f"{result['course_count']} subjects parsed ({with_skills} with skills), "
          f"{len(result['program_skills'])} benchmark skills")
    print(f"Saved: {out}")
