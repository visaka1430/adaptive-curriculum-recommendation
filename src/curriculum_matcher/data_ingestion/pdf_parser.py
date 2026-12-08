"""
src/curriculum_matcher/data_ingestion/pdf_parser.py

Turns a university syllabus PDF (written for the Anna University R2025 BE CSE
format, but the approach works for most "one course per section" syllabi) into
a per-course list of skills and topics.

Pipeline:
  1. Extract text page by page (pdfplumber).
  2. Clean it: drop Tamil / CJK characters, page footers, hyphenation.
  3. Split the document into courses by course-code header lines (CS25C01 ...).
  4. Keep only the parts that describe WHAT IS TAUGHT (objectives + unit
     content), dropping references, e-resources, CO/PO tables, assessment.
  5. Run extract_skills_from_text() on each course, and collect the unit
     headings ("CPU Scheduling:", "Control Structures:") as topics.

Output: data/processed/curriculum_<pdf name>.json, the input for
scripts/run_institution_analysis.py.

Run (any of these, from the project root):
  python -m curriculum_matcher.data_ingestion.pdf_parser data/raw/curricula/BE_CSE.pdf
  python src/curriculum_matcher/data_ingestion/pdf_parser.py data/raw/curricula/BE_CSE.pdf
  ...or press "Run File" in VS Code. With no argument it uses the only PDF found in
  data/raw/curricula/.
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):  # run as a plain script, e.g. VS Code "Run File"
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # -> src/

import json
import logging
import re
from collections import Counter
from datetime import datetime, timezone

import pdfplumber

from curriculum_matcher.nlp.skill_extractor import extract_skills_from_text

logger = logging.getLogger("curriculum_matcher.pdf_parser")
if not logger.handlers:
    logging.basicConfig(level=logging.INFO)

# File lives at src/curriculum_matcher/data_ingestion/pdf_parser.py
PROJECT_ROOT = Path(__file__).resolve().parents[3]

# Scripts we never want in the skill text: Tamil, CJK, Hangul. In the Anna University
# PDF the Tamil is also mis-encoded on extraction (broken vowel signs), so it cannot be
# repaired anyway - and those pages are Tamil-heritage content with no technical skills.
_NON_LATIN = re.compile(r"[஀-௿　-鿿가-힯]")

_FOOTER = re.compile(r"^\s*Page\s+\d+\s+of\s+\d+\s*$", re.I)

# A course header looks like:  CS25C01   Computer Programming: C      L  T  P  C
# The "L T P C" can sit on the same line, one line above, or one line below. Courses
# with no printed code are skipped (we only split on lines that DO have a code).
_CODE = re.compile(r"^\s*([A-Z]{2}25[A-Z]?\d{2})\b\s*(.*)$")
_LTPC = re.compile(r"\bL\s+T\s+P\s+C\b")

# Sections that describe the course content (keep) vs. bookkeeping (drop).
_STOP_MARKERS = re.compile(
    r"^\s*(References?\s*:|E-?\s*Resources?\s*:|Text\s*Books?\s*:|"
    r"Weightage\s*:|Assessment\s+Methodology\s*:|CO\s+Description\s+of\s+CO|"
    r"Description\s+of\s+CO)",
    re.I,
)

# Line-start headings such as "Control Structures:" or "CPU Scheduling:" are the
# unit/topic names. They are far better skill candidates than raw words, and they
# cover subjects (pointers, scheduling, normalization) a keyword vocabulary lacks.
_HEADING = re.compile(r"^([A-Z][A-Za-z0-9 &/,\-\(\)\.']{2,70}?)\s*:")
_ADMIN_HEADINGS = re.compile(
    r"^(practical|course obj|weightage|assessment|continuous|examination|"
    r"internal|mandated|references?|e-?\s*resources?|text\s*books?|list of|"
    r"total|honours|minor|note|unit)",
    re.I,
)


def extract_pages(pdf_path: str | Path) -> list[str]:
    """Raw text of every page (empty string if a page has no text layer)."""
    pages = []
    with pdfplumber.open(str(pdf_path)) as pdf:
        for page in pdf.pages:
            pages.append(page.extract_text() or "")
    return pages


def clean_page(text: str) -> list[str]:
    """Drops footers and non-Latin characters; returns non-empty lines."""
    lines = []
    for raw in text.splitlines():
        if _FOOTER.match(raw):
            continue
        line = _NON_LATIN.sub("", raw)
        line = re.sub(r"\s+", " ", line).strip()
        if line:
            lines.append(line)
    return lines


def split_into_courses(pages: list[str]) -> list[dict]:
    """Walks all lines in order and starts a new course at each header line."""
    courses: list[dict] = []
    current: dict | None = None

    all_lines: list[str] = []
    for page_text in pages:
        all_lines.extend(clean_page(page_text))

    for i, line in enumerate(all_lines):
        m = _CODE.match(line)
        looks_like_header = False
        if m:
            nearby = " ".join(all_lines[max(0, i - 1) : i + 3])
            looks_like_header = bool(_LTPC.search(nearby))
        if m and looks_like_header:
            title = _LTPC.sub("", m.group(2)).strip(" -|")
            # Some headers put the title on the next line ("MA25C13 L T P C" /
            # "Probability and Statistics"); the Tamil-titled courses have no Latin
            # title at all, so they fall back to their code.
            if not title and i + 1 < len(all_lines):
                nxt = all_lines[i + 1]
                if not re.fullmatch(r"[\d\s]+", nxt) and not nxt.lower().startswith(
                    "course obj"
                ):
                    title = nxt
            existing = next(
                (c for c in courses if c["course_code"] == m.group(1)), None
            )
            if existing is not None:  # same header seen twice (e.g. split across pages)
                if title and existing["title"] == existing["course_code"]:
                    existing["title"] = title
                current = existing
            else:
                current = {
                    "course_code": m.group(1),
                    "title": title or m.group(1),
                    "lines": [],
                }
                courses.append(current)
            continue
        if current is not None:
            current["lines"].append(line)

    return courses


def extract_topics(lines: list[str]) -> list[str]:
    """Unit/topic headings of a course, in order, admin headings removed."""
    topics: list[str] = []
    lowered: set[str] = set()
    for line in lines:
        if _STOP_MARKERS.match(line):
            break
        m = _HEADING.match(line)
        if m:
            name = m.group(1).strip(" ,.-")
            if name and not _ADMIN_HEADINGS.match(name) and name.lower() not in lowered:
                topics.append(name)
                lowered.add(name.lower())
    return topics


def course_content_text(lines: list[str]) -> str:
    """Keeps objectives + unit content; cuts at the first bookkeeping section.
    (References / e-resources / CO tables come AFTER the content, and on some courses
    the content continues on the next page, so we cut at a stop marker, not a page.)"""
    kept = []
    for line in lines:
        if _STOP_MARKERS.match(line):
            break
        if re.fullmatch(r"[\d\s]{3,}", line):  # stray "2 0 2 3" L/T/P/C rows
            continue
        kept.append(line)
    text = " ".join(kept)
    return re.sub(r"(\w)- (\w)", r"\1\2", text)  # re-join hyphenated line breaks


def _whole_document_fallback(pages: list[str]) -> list[dict]:
    """Used when no course headers are recognised (a PDF laid out differently from BE_CSE).
    Reads the whole document as ONE block, so skills are still found - but we cannot say
    which course teaches what."""
    lines = [ln for page in pages for ln in clean_page(page)]
    text = re.sub(r"(\w)- (\w)", r"\1\2", " ".join(lines))
    if len(text.strip()) < 100:
        raise ValueError(
            "this PDF has almost no readable text - it is probably a scan (an image). "
            "It needs OCR first, or upload a PDF with selectable text."
        )
    topics: list[str] = []
    for page in pages:  # per page, because extract_topics stops at 'References:'
        for t in extract_topics(clean_page(page)):
            if t.lower() not in {x.lower() for x in topics}:
                topics.append(t)
    return [
        {
            "course_code": "ALL",
            "title": "Whole document (no course headers recognised)",
            "content_chars": len(text),
            "skills": extract_skills_from_text(text),
            "topics": topics,
        }
    ]


def parse_syllabus(pdf_path: str | Path) -> dict:
    pages = extract_pages(pdf_path)
    courses_raw = split_into_courses(pages)
    parse_mode = "course_headers"
    if not courses_raw:
        parse_mode = "whole_document"
        logger.warning(
            "No course headers recognised in %s - reading it as one document.", pdf_path
        )

    courses = [] if parse_mode == "course_headers" else _whole_document_fallback(pages)
    for c in courses_raw:
        text = course_content_text(c["lines"])
        courses.append(
            {
                "course_code": c["course_code"],
                "title": c["title"],
                "content_chars": len(text),
                "skills": extract_skills_from_text(
                    text
                ),  # matched against the vocabulary
                "topics": extract_topics(c["lines"]),  # unit headings from the syllabus
            }
        )

    all_skills = Counter(
        s for c in courses for s in c["skills"] + [t.lower() for t in c["topics"]]
    )
    return {
        "source_file": Path(pdf_path).name,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "page_count": len(pages),
        "parse_mode": parse_mode,  # "course_headers" or "whole_document"
        "course_count": len(courses),
        "courses": courses,
        # Flat, deduplicated skills + topics: this is what the gap analysis consumes.
        "program_skills": sorted(all_skills),
        "skill_course_counts": dict(all_skills.most_common()),
    }


def save(result: dict, out_name: str | None = None) -> Path:
    out_dir = PROJECT_ROOT / "data" / "processed"
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = out_name or Path(result["source_file"]).stem
    out_path = out_dir / f"curriculum_{stem}.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)
    logger.info("Saved %s", out_path)
    return out_path


def _resolve_pdf(argv: list[str]) -> Path:
    """PDF from the command line, else the only PDF in data/raw/curricula/."""
    for arg in argv[1:]:
        if arg.lower().endswith(".pdf"):
            p = Path(arg)
            if not p.exists() and (PROJECT_ROOT / arg).exists():
                p = PROJECT_ROOT / arg
            if not p.exists():
                sys.exit(f"PDF not found: {arg}")
            return p

    folder = PROJECT_ROOT / "data" / "raw" / "curricula"
    pdfs = sorted(folder.glob("*.pdf")) if folder.exists() else []
    if len(pdfs) == 1:
        return pdfs[0]
    if not pdfs:
        sys.exit(
            f"No PDF given and none found in {folder}. Pass the path: "
            f"python -m curriculum_matcher.data_ingestion.pdf_parser path/to/syllabus.pdf"
        )
    sys.exit(
        "Several PDFs in data/raw/curricula/ - pass one explicitly:\n  "
        + "\n  ".join(map(str, pdfs))
    )


if __name__ == "__main__":
    pdf = _resolve_pdf(sys.argv)
    result = parse_syllabus(pdf)
    save(result)
    print(
        f"{result['course_count']} courses, {len(result['program_skills'])} distinct skills/topics"
    )
    for c in result["courses"]:
        print(
            f"  {c['course_code']:<9} {c['title'][:45]:<45} {len(c['skills']):>2} skills  {len(c['topics']):>2} topics"
        )
