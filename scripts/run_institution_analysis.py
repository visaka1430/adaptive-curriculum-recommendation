"""
scripts/run_institution_analysis.py

Institution branch, end to end:
  curriculum JSON (from data_ingestion/pdf_parser)  ->  gap analysis against the industry
  skill database in Chroma  ->  gap report JSON + a readable summary.

Prerequisites:
  1. python scripts/build_skill_database.py                              (builds data/chroma)
  2. python -m curriculum_matcher.data_ingestion.pdf_parser <syllabus.pdf>

Run from the project root:
  python scripts/run_institution_analysis.py
  python scripts/run_institution_analysis.py data/processed/curriculum_BE_CSE.json
  python scripts/run_institution_analysis.py --exclude-prefixes UC,EN,ME
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))  # so this script runs without `pip install -e .`

from curriculum_matcher.matching.gap_analysis import analyze_gaps  # noqa: E402

# Course-code prefixes with no industry-technical content in the Anna University R2025
# layout: UC = university-wide (Tamil heritage, life skills, PE, foreign languages),
# EN = English. Override with --exclude-prefixes.
DEFAULT_EXCLUDED_PREFIXES = "UC,EN"


def latest_curriculum_file() -> Path:
    files = sorted((PROJECT_ROOT / "data" / "processed").glob("curriculum_*.json"))
    if not files:
        sys.exit("No curriculum_*.json in data/processed - run the pdf_parser first.")
    return files[-1]


def build_skill_index(courses: list[dict]) -> dict[str, list[str]]:
    """skill/topic (lowercase) -> course codes that teach it."""
    index: dict[str, list[str]] = defaultdict(list)
    for c in courses:
        for s in c.get("skills", []) + c.get("topics", []):
            key = s.lower().strip()
            if key and c["course_code"] not in index[key]:
                index[key].append(c["course_code"])
    return index


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("curriculum_json", nargs="?", help="output of pdf_parser (default: newest)")
    ap.add_argument("--exclude-prefixes", default=DEFAULT_EXCLUDED_PREFIXES,
                    help="comma-separated course-code prefixes to ignore (default: %(default)s)")
    ap.add_argument("--top", type=int, default=15, help="rows to print per list")
    args = ap.parse_args()

    path = Path(args.curriculum_json) if args.curriculum_json else latest_curriculum_file()
    curriculum = json.loads(path.read_text(encoding="utf-8"))

    excluded = tuple(p.strip().upper() for p in args.exclude_prefixes.split(",") if p.strip())
    courses = [c for c in curriculum["courses"] if not c["course_code"].upper().startswith(excluded)]
    if not courses:
        sys.exit("All courses were excluded - check --exclude-prefixes.")

    skill_index = build_skill_index(courses)
    program_skills = sorted(skill_index)
    print(f"Analyzing {len(courses)} courses, {len(program_skills)} skills/topics "
          f"(excluded prefixes: {', '.join(excluded) or 'none'})")

    report = analyze_gaps(program_skills, level="institution")

    # Attach WHICH COURSES provide each covered/partial skill, so a committee can see
    # where a topic lives (and where a missing one could be added).
    for row in report["gaps"]:
        row["provided_by_courses"] = (
            skill_index.get(row["closest_user_skill"], []) if row["status"] != "missing" else []
        )

    out = {
        "source_curriculum": path.name,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "excluded_prefixes": list(excluded),
        "courses_analyzed": len(courses),
        "summary": report["summary"],
        "gaps": report["gaps"],
    }
    out_path = PROJECT_ROOT / "data" / "processed" / f"gap_report_{path.stem.replace('curriculum_', '')}.json"
    out_path.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")

    s = report["summary"]
    print(f"\nIndustry skills checked: {sum(s.values())}  ->  covered {s['covered']}, "
          f"partial {s['partial']}, missing {s['missing']}")

    def show(title: str, status: str) -> None:
        rows = [r for r in report["gaps"] if r["status"] == status][: args.top]
        print(f"\n{title}")
        for r in rows:
            extra = f"  <- {', '.join(r['provided_by_courses'])}" if r["provided_by_courses"] else ""
            print(f"  {r['skill']:<32} demand={r['demand_weight']:<6} "
                  f"closest='{r['closest_user_skill']}' sim={r['similarity']}{extra}")

    show("TOP MISSING (highest industry demand not found in curriculum):", "missing")
    show("TOP PARTIAL (weak match - check manually):", "partial")
    show("TOP COVERED:", "covered")
    print(f"\nFull report: {out_path}")


if __name__ == "__main__":
    main()
