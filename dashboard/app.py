"""
dashboard/app.py  -  a tiny web server that connects the web page to your Python code.

A web page (JavaScript) cannot run Python by itself. So:
    browser page  --uploads PDF-->  this Flask server  --calls-->  pdf_parser + gap_analysis
    browser page  <--gets JSON----  this Flask server

Run (project root, venv active, after scripts/build_skill_database.py has been run once):
    python -m pip install flask
    python dashboard/app.py
then open http://127.0.0.1:5000 in your browser.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import traceback
from datetime import datetime
from pathlib import Path

# dashboard/app.py -> project root is one folder up
PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))  # so `curriculum_matcher` imports work

from flask import Flask, jsonify, request, send_from_directory  # noqa: E402
from werkzeug.exceptions import HTTPException  # noqa: E402

from curriculum_matcher.data_ingestion.pdf_parser import parse_syllabus  # noqa: E402
from curriculum_matcher.matching.gap_analysis import (
    analyze_benchmark_gaps,
    analyze_gaps,
)  # noqa: E402
from curriculum_matcher.nlp.skill_extractor import extract_skills_from_text  # noqa: E402

# Non-technical course prefixes to ignore for an institution (same default as the script).
EXCLUDED_PREFIXES = ("UC", "EN")
PROCESSED = PROJECT_ROOT / "data" / "processed"
SKILL_DB = (
    PROJECT_ROOT / "data" / "skills.db"
)  # rewritten by scripts/build_skill_database.py
NOISE_SKILLS = {
    "activities",
    "activity",
    "suggested activities",
    "introduction and course overview",
    "design project",
}

app = Flask(__name__, static_folder=str(Path(__file__).parent / "static"))
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024  # reject uploads over 25 MB


HERE = Path(__file__).parent


@app.errorhandler(Exception)
def handle_error(exc):
    """For /api/ calls always answer with JSON (never an HTML error page), and print the
    full traceback in the terminal so the real cause is visible."""
    if not request.path.startswith("/api/"):
        if isinstance(exc, HTTPException):
            return exc  # normal 404 page for ordinary addresses
        raise exc
    if isinstance(exc, HTTPException):  # e.g. 413 upload too large, 405 wrong method
        message = exc.description
        if exc.code == 413:
            message = "That file is too large (limit 25 MB)."
        return jsonify(error=f"{exc.code} {exc.name}: {message}"), exc.code
    traceback.print_exc()
    return jsonify(error=f"Server error - {type(exc).__name__}: {exc}"), 500


PORT = int(
    os.environ.get("PORT", 5055)
)  # 5000 is often taken (AirPlay on macOS, old servers)


@app.get("/health")
def health():
    """Open /health to confirm you are talking to THIS app (a different server would say 404)."""
    index = HERE / "static" / "index.html"
    return jsonify(
        status="ok",
        app="curriculum-gap-dashboard",
        index_html_found=index.exists(),
        index_html_path=str(index),
        industry_data_updated=_industry_data_updated(),
    )


@app.get("/")
@app.get("/index.html")  # people often type the file name; accept it too
def home():
    # normal place: dashboard/static/index.html. Also accept dashboard/index.html, because
    # the file is easy to drop one folder too high when downloading.
    for folder in (HERE / "static", HERE):
        if (folder / "index.html").exists():
            return send_from_directory(folder, "index.html")

    def listing(folder: Path) -> str:
        if not folder.exists():
            return "  (this folder does not exist)"
        names = sorted(
            repr(p.name) for p in folder.iterdir()
        )  # repr shows hidden spaces / odd names
        return "  " + ", ".join(names) if names else "  (empty)"

    return (
        f"index.html not found.\nIt must be exactly: {HERE / 'static' / 'index.html'}\n\n"
        f"What is in {HERE / 'static'}:\n{listing(HERE / 'static')}\n\n"
        f"What is in {HERE}:\n{listing(HERE)}\n\n"
        "Look for a file with a slightly different name, e.g. 'index (1).html' or 'index.html.txt'.",
        404,
        {"Content-Type": "text/plain"},
    )


def _skills_from_extra_text(text: str) -> list[str]:
    """'python, sql, my workshop on docker' -> known skills + each comma-separated item."""
    items = [p.strip().lower() for p in re.split(r"[,\n;]", text) if p.strip()]
    return sorted(set(items) | set(extract_skills_from_text(text)))


def _industry_data_updated() -> str | None:
    """When the pipeline last rebuilt the industry skill database (shown on the page)."""
    if not SKILL_DB.exists():
        return None
    return datetime.fromtimestamp(SKILL_DB.stat().st_mtime).strftime("%d %b %Y, %H:%M")


def _load_benchmark() -> tuple[str, dict[str, list[str]]]:
    """Newest benchmark_<name>.json (from benchmark_parser) -> (file name, skill -> course codes)."""
    files = sorted(
        (
            f
            for f in PROCESSED.glob("benchmark_*.json")
            if not f.name.startswith("benchmark_report_")
        ),
        key=lambda f: f.stat().st_mtime,
    )
    if not files:
        raise FileNotFoundError(
            "No benchmark file found - run benchmark_parser on the MIT PDF first."
        )
    data = json.loads(files[-1].read_text(encoding="utf-8"))
    index: dict[str, list[str]] = {}
    for c in data["courses"]:
        for s in c.get("skills", []) + [t.lower() for t in c.get("topics", [])]:
            if s not in NOISE_SKILLS and c["course_code"] not in index.setdefault(
                s, []
            ):
                index[s].append(c["course_code"])
    return files[-1].name, index


@app.post("/api/analyze")
def analyze():
    level = request.form.get("level", "institution")
    if level not in ("student", "institution"):
        return jsonify(error="level must be 'student' or 'institution'"), 400

    skill_to_courses: dict[str, list[str]] = {}
    skills: set[str] = set()
    parsed_info = {"courses_found": 0, "parse_mode": None}

    upload = request.files.get("curriculum")
    if upload and upload.filename:
        if not upload.filename.lower().endswith(".pdf"):
            return jsonify(error="Please upload a PDF file."), 400
        # parse_syllabus needs a file on disk, so save the upload temporarily
        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = Path(tmp) / "upload.pdf"
            upload.save(pdf_path)
            try:
                parsed = parse_syllabus(pdf_path)
            except Exception as exc:  # unreadable / corrupt PDF
                return jsonify(error=f"Could not read that PDF: {exc}"), 400

        courses = parsed["courses"]
        if level == "institution":
            courses = [
                c
                for c in courses
                if not c["course_code"].upper().startswith(EXCLUDED_PREFIXES)
            ]
        parsed_info["courses_found"] = len(courses)
        parsed_info["parse_mode"] = parsed.get("parse_mode")
        for c in courses:
            for s in c["skills"] + [t.lower() for t in c["topics"]]:
                skill_to_courses.setdefault(s, []).append(c["course_code"])
                skills.add(s)

    skills.update(_skills_from_extra_text(request.form.get("extra_skills", "")))

    if not skills:
        return jsonify(
            error="No skills found. Upload a syllabus PDF or type some skills."
        ), 400

    try:
        report = analyze_gaps(
            sorted(skills), level=level
        )  # <- the gap_analysis.py call
    except Exception as exc:
        return jsonify(
            error=f"{exc}  (Have you run scripts/build_skill_database.py?)"
        ), 500

    for row in report["gaps"]:
        row["provided_by_courses"] = (
            skill_to_courses.get(row["closest_user_skill"], [])
            if row["status"] != "missing"
            else []
        )
    response = {
        "level": level,
        "courses_found": parsed_info["courses_found"],
        "parse_mode": parsed_info["parse_mode"],
        "skills_found": len(skills),
        "summary": report["summary"],
        "gaps": report["gaps"],
        "industry_data_updated": _industry_data_updated(),
    }

    if request.form.get("benchmark") == "on":  # optional second analysis
        try:
            bench_name, bench_index = _load_benchmark()
            bench = analyze_benchmark_gaps(
                sorted(skills), sorted(bench_index), level=level
            )
            for g in bench["gaps"]:
                g["benchmark_courses"] = bench_index[g["skill"]]
                g["provided_by_courses"] = (
                    skill_to_courses.get(g["closest_user_skill"], [])
                    if g["status"] != "missing"
                    else []
                )
            response["benchmark"] = {
                "name": bench_name,
                "summary": bench["summary"],
                "gaps": bench["gaps"],
            }
        except Exception as exc:  # keep the industry result even if this fails
            response["benchmark_error"] = str(exc)

    return jsonify(response)


if __name__ == "__main__":
    index = HERE / "static" / "index.html"
    print(f"Serving the page from: {index}  (exists: {index.exists()})")
    print(f"Check it is this app:  http://127.0.0.1:{PORT}/health")
    print(f"Open the dashboard:    http://127.0.0.1:{PORT}/")
    app.run(host="127.0.0.1", port=PORT, debug=False)
