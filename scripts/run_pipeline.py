"""
scripts/run_pipeline.py  -  runs the whole data pipeline in one command.

    1. the 6 ingestion steps   (GitHub, jobs, industry reports, technology trends,
                                research publications, certifications)
    2. build_skill_database.py (merges them into data/chroma + data/skills.db)
    3. optional: the institution gap report and the benchmark comparison   (--analyze)

Every step runs as its own process, so ONE FAILURE DOES NOT STOP THE REST. After each
ingestion step the script checks that its output file was really (re)written, so a script
that "ran" but saved nothing is reported instead of silently ignored.

Run (project root, venv active):
    python scripts/run_pipeline.py                      # everything up to the skill database
    python scripts/run_pipeline.py --analyze            # ...and then the two gap reports
    python scripts/run_pipeline.py --only github,jobs   # just these steps (then the build)
    python scripts/run_pipeline.py --skip research_publications --no-build

Log + summary of each run:  logs/pipeline_<timestamp>.log  and  logs/pipeline_<timestamp>.json
Exit code: 0 if every step succeeded, 1 otherwise (handy for a scheduler).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PROCESSED = PROJECT_ROOT / "data" / "processed"
LOG_DIR = PROJECT_ROOT / "logs"
INGEST_PKG = "curriculum_matcher.data_ingestion"


@dataclass
class Step:
    name: str
    command: list[str]  # run with the venv's python, from the project root
    outputs: list[str] = field(
        default_factory=list
    )  # globs in data/processed that must be fresh


def _module(name: str) -> list[str]:
    return ["-m", f"{INGEST_PKG}.{name}"]


INGESTION = [
    Step("github", _module("github_scraper"), ["github_trends_*.json"]),
    Step("jobs", _module("job_postings_loader"), ["job_postings_*.json"]),
    Step("industry_reports", _module("industry_reports"), ["industry_reports.json"]),
    Step("technology_trends", _module("technology_trends"), ["technology_trends.json"]),
    Step(
        "research_publications",
        _module("research_publications"),
        ["research_publications.json"],
    ),
    Step("certifications", _module("certifications"), ["certifications.json"]),
]
BUILD = Step("build_skill_database", ["scripts/build_skill_database.py"])
ANALYSIS = [
    Step("institution_gap_report", ["scripts/run_institution_analysis.py"]),
    Step("benchmark_comparison", ["scripts/run_benchmark_comparison.py"]),
]


class Logger:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.file = open(path, "w", encoding="utf-8")

    def __call__(self, text: str = "") -> None:
        print(text, flush=True)
        self.file.write(text + "\n")
        self.file.flush()


def _fresh_output(patterns: list[str], since: float) -> str | None:
    """Newest matching file written at/after `since`, or None."""
    for pattern in patterns:
        for f in sorted(
            PROCESSED.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True
        ):
            if f.stat().st_mtime >= since - 1:
                return f.name
    return None


def run_step(step: Step, retries: int, timeout: int, log: Logger) -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = (
        str(PROJECT_ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    )
    result = {
        "step": step.name,
        "status": "failed",
        "seconds": 0.0,
        "attempts": 0,
        "output_file": None,
        "error": "",
    }
    started_all = time.time()

    for attempt in range(1, retries + 2):
        result["attempts"] = attempt
        started = time.time()
        try:
            proc = subprocess.run(
                [sys.executable, *step.command],
                cwd=PROJECT_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            result.update(status="timeout", error=f"no result after {timeout} seconds")
            continue

        tail = "\n".join((proc.stdout + "\n" + proc.stderr).strip().splitlines()[-8:])
        log(f"--- {step.name} (attempt {attempt}) exit code {proc.returncode}\n{tail}")

        if proc.returncode != 0:
            missing = "No module named" in proc.stderr
            result.update(status="missing_module" if missing else "failed", error=tail)
            if missing:
                break  # retrying cannot fix a missing/misnamed file
            continue

        if step.outputs:
            fresh = _fresh_output(step.outputs, started)
            if fresh is None:
                result.update(
                    status="no_new_output",
                    error=f"ran without error but wrote nothing matching {step.outputs}",
                )
                continue
            result["output_file"] = fresh
        result.update(status="ok", error="")
        break

    result["seconds"] = round(time.time() - started_all, 1)
    return result


def main() -> int:
    names = [s.name for s in INGESTION]
    ap = argparse.ArgumentParser(description="Run the data pipeline.")
    ap.add_argument(
        "--only", help=f"comma-separated ingestion steps to run: {', '.join(names)}"
    )
    ap.add_argument("--skip", help="comma-separated ingestion steps to skip")
    ap.add_argument(
        "--no-build", action="store_true", help="do not rebuild the skill database"
    )
    ap.add_argument(
        "--analyze",
        action="store_true",
        help="also run the institution and benchmark reports",
    )
    ap.add_argument(
        "--retries",
        type=int,
        default=1,
        help="extra attempts per failed step (default 1)",
    )
    ap.add_argument(
        "--timeout",
        type=int,
        default=900,
        help="seconds allowed per step (default 900)",
    )
    a = ap.parse_args()

    chosen = {n.strip() for n in a.only.split(",")} if a.only else set(names)
    skipped = {n.strip() for n in a.skip.split(",")} if a.skip else set()
    unknown = (chosen | skipped) - set(names)
    if unknown:
        sys.exit(
            f"Unknown step(s): {', '.join(sorted(unknown))}. Choose from: {', '.join(names)}"
        )
    ingestion = [s for s in INGESTION if s.name in chosen and s.name not in skipped]

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    log = Logger(LOG_DIR / f"pipeline_{stamp}.log")
    log(
        f"Pipeline started {stamp} UTC  (steps: {', '.join(s.name for s in ingestion) or 'none'})"
    )

    results = [run_step(s, a.retries, a.timeout, log) for s in ingestion]

    if not a.no_build:
        results.append(run_step(BUILD, a.retries, a.timeout, log))
        if a.analyze and results[-1]["status"] == "ok":
            results += [run_step(s, 0, a.timeout, log) for s in ANALYSIS]
        elif a.analyze:
            log("Skipping the reports because the skill database build failed.")

    log("\nSUMMARY")
    log(f"{'step':<24}{'status':<16}{'seconds':<9}output / problem")
    for r in results:
        detail = r["output_file"] or (r["error"].splitlines()[-1] if r["error"] else "")
        log(f"{r['step']:<24}{r['status']:<16}{r['seconds']:<9}{detail}")

    summary_path = LOG_DIR / f"pipeline_{stamp}.json"
    summary_path.write_text(
        json.dumps({"started": stamp, "results": results}, indent=2), encoding="utf-8"
    )
    all_ok = all(r["status"] == "ok" for r in results)
    log(
        f"\n{'All steps succeeded.' if all_ok else 'Some steps need attention (see above).'}  Log: {log.file.name}"
    )
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
