"""
scripts/run_benchmark_comparison.py

Compares an institution's curriculum skills against a benchmark university's.
For every benchmark skill it finds the closest skill in the institution's
curriculum (cosine similarity) and labels it covered / partial / missing, using
the same thresholds as gap_analysis (config/config.yaml). It also lists skills the
institution teaches that the benchmark does not.

Inputs  (data/processed/):  curriculum_<name>.json   from pdf_parser
                            benchmark_<name>.json    from benchmark_parser
Output  (data/processed/):  benchmark_report_<curriculum>_vs_<benchmark>.json  (+ the same table as .csv)

Run (project root, venv active):
    python scripts/run_benchmark_comparison.py
    python scripts/run_benchmark_comparison.py --curriculum curriculum_BE_CSE.json --benchmark benchmark_MIT_CS_6-3.json
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))  # run without `pip install -e .`

import numpy as np  # noqa: E402
import yaml  # noqa: E402

from curriculum_matcher.nlp.embeddings import embed_texts  # noqa: E402

PROCESSED = PROJECT_ROOT / "data" / "processed"
# Words that come from unit headings in the syllabus, not real skills.
NOISE_SKILLS = {
    "activities",
    "activity",
    "suggested activities",
    "introduction and course overview",
    "design project",
}


def load_thresholds() -> tuple[float, float, str]:
    cfg = {}
    path = PROJECT_ROOT / "config" / "config.yaml"
    if path.exists():
        cfg = yaml.safe_load(path.read_text()) or {}
    ga, sd = cfg.get("gap_analysis", {}), cfg.get("skill_database", {})
    return (
        ga.get("covered_threshold", 0.75),
        ga.get("partial_threshold", 0.55),
        sd.get("embedding_model", "all-MiniLM-L6-v2"),
    )


def newest(pattern: str) -> Path:
    # skip our own output: benchmark_report_*.json also matches benchmark_*.json
    files = sorted(
        (
            f
            for f in PROCESSED.glob(pattern)
            if not f.name.startswith("benchmark_report_")
        ),
        key=lambda p: p.stat().st_mtime,
    )
    if not files:
        raise SystemExit(f"No {pattern} in {PROCESSED} - run the parser first.")
    return files[-1]


def skill_index(courses: list[dict], exclude: tuple[str, ...]) -> dict[str, list[str]]:
    idx: dict[str, list[str]] = defaultdict(list)
    for c in courses:
        if c["course_code"].startswith(exclude):
            continue
        for s in c.get("skills", []) + [t.lower() for t in c.get("topics", [])]:
            if s not in NOISE_SKILLS and c["course_code"] not in idx[s]:
                idx[s].append(c["course_code"])
    return idx


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--curriculum")
    ap.add_argument("--benchmark")
    ap.add_argument(
        "--exclude-prefixes",
        default="UC,EN",
        help="course-code prefixes to ignore in the institution (non-technical)",
    )
    ap.add_argument("--top", type=int, default=15)
    a = ap.parse_args()

    cur_path = PROCESSED / a.curriculum if a.curriculum else newest("curriculum_*.json")
    ben_path = PROCESSED / a.benchmark if a.benchmark else newest("benchmark_*.json")
    cur = json.loads(cur_path.read_text(encoding="utf-8"))
    ben = json.loads(ben_path.read_text(encoding="utf-8"))
    exclude = tuple(p.strip() for p in a.exclude_prefixes.split(",") if p.strip())

    inst_idx = skill_index(cur["courses"], exclude)
    bench_idx = skill_index(ben["courses"], ())
    inst_skills, bench_skills = sorted(inst_idx), sorted(bench_idx)
    if not inst_skills or not bench_skills:
        raise SystemExit("One side has no skills - check the parsed JSON files.")

    covered_t, partial_t, model = load_thresholds()
    inst_vecs = embed_texts(inst_skills, model)
    bench_vecs = embed_texts(bench_skills, model)
    sims = bench_vecs @ inst_vecs.T  # vectors are L2-normalised -> cosine

    rank = {"missing": 0, "partial": 1, "covered": 2}
    gaps = []
    for i, skill in enumerate(bench_skills):
        j = int(np.argmax(sims[i]))
        s = float(sims[i, j])
        status = (
            "covered" if s >= covered_t else "partial" if s >= partial_t else "missing"
        )
        gaps.append(
            {
                "skill": skill,
                "status": status,
                "similarity": round(s, 3),
                "closest_institution_skill": inst_skills[j],
                "benchmark_courses": bench_idx[skill],
                "institution_courses": inst_idx[inst_skills[j]]
                if status != "missing"
                else [],
            }
        )
    gaps.sort(key=lambda g: (rank[g["status"]], -len(g["benchmark_courses"])))

    reverse = sims.max(axis=0)  # best benchmark match per institution skill
    extra = [
        {
            "skill": inst_skills[k],
            "similarity_to_benchmark": round(float(reverse[k]), 3),
            "institution_courses": inst_idx[inst_skills[k]],
        }
        for k in range(len(inst_skills))
        if reverse[k] < partial_t
    ]
    extra.sort(key=lambda e: -len(e["institution_courses"]))

    summary = {k: sum(g["status"] == k for g in gaps) for k in rank}
    report = {
        "curriculum": cur_path.name,
        "benchmark": ben_path.name,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "thresholds": {"covered": covered_t, "partial": partial_t},
        "benchmark_skill_count": len(bench_skills),
        "institution_skill_count": len(inst_skills),
        "summary": summary,
        "benchmark_skills": gaps,
        "institution_only_skills": extra,
    }
    out = (
        PROCESSED
        / f"benchmark_report_{cur_path.stem.removeprefix('curriculum_')}_vs_{ben_path.stem.removeprefix('benchmark_')}.json"
    )
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    csv_out = out.with_suffix(".csv")  # opens directly in Excel / Sheets
    with open(csv_out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "skill",
                "status",
                "similarity",
                "closest_institution_skill",
                "benchmark_courses",
                "institution_courses",
            ]
        )
        for g in gaps:
            w.writerow(
                [
                    g["skill"],
                    g["status"],
                    g["similarity"],
                    g["closest_institution_skill"],
                    "; ".join(g["benchmark_courses"]),
                    "; ".join(g["institution_courses"]),
                ]
            )

    print(f"{cur_path.name}  vs  {ben_path.name}")
    print(
        f"Benchmark skills: {len(bench_skills)}  ->  covered {summary['covered']}, "
        f"partial {summary['partial']}, missing {summary['missing']}\n"
    )
    for label in ("missing", "partial"):
        rows = [g for g in gaps if g["status"] == label][: a.top]
        print(f"TOP {label.upper()} (benchmark teaches, institution does not):")
        for g in rows:
            print(
                f"  {g['skill']:<32} sim={g['similarity']:<6} closest='{g['closest_institution_skill']}'"
                f"  <- {', '.join(g['benchmark_courses'][:3])}"
            )
        print()
    print(f"Taught at the institution but not in the benchmark: {len(extra)} skills")
    print(f"Full report: {out}")
    print(f"Spreadsheet: {csv_out}")


if __name__ == "__main__":
    main()
