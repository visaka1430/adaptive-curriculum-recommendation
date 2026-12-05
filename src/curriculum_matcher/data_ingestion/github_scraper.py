from __future__ import annotations

"""
src/curriculum_matcher/data_ingestion/github_scraper.py

Pulls a "trending languages/topics" signal from GitHub's Search API.
GitHub has no official trending endpoint, so this approximates trends by
querying recently-created, highly-starred repositories and aggregating
their languages and topics.

Changes from the first version:
- Paths are anchored to the project root (PROJECT_ROOT), so output lands in
    <project>/data/processed no matter where you run the script from. (The first
    version used relative paths - that is what created the stray
    src/curriculum_matcher/data_ingestion/data/ folder.)
- Topics are read straight from the search results (GitHub includes each
    repo's "topics" there), so the per-repo extra API call only happens for a
    repo that came back without them. That removes ~100 requests per run.
- GITHUB_TOKEN is loaded from <project>/.env automatically if python-dotenv is installed.

Run from the project root:
    python -m curriculum_matcher.data_ingestion.github_scraper
"""

from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import time
from typing import Optional

import requests
import yaml

logger = logging.getLogger("curriculum_matcher.github_scraper")
if not logger.handlers:
    logging.basicConfig(level=logging.INFO)

# File lives at src/curriculum_matcher/data_ingestion/github_scraper.py
PROJECT_ROOT = Path(__file__).resolve().parents[3]

try:  # optional: read GITHUB_TOKEN from <project>/.env
    from dotenv import load_dotenv

    load_dotenv(PROJECT_ROOT / ".env")
except ImportError:
    pass

GITHUB_API_URL = "https://api.github.com/search/repositories"
GITHUB_REPO_URL = "https://api.github.com/repos/{full_name}"


class GitHubAPIError(RuntimeError):
    """Raised when the GitHub API returns an unrecoverable error."""


def _load_config(config_path: str = "config/config.yaml") -> dict:
    """Loads the github section of config.yaml, falling back to defaults."""
    defaults = {
        "days_back": 30,
        "per_page": 100,
        "max_pages": 3,
        "min_stars": 10,
        "request_delay_seconds": 1.5,
        "output_dir": "data/processed",
    }
    path = PROJECT_ROOT / config_path
    if not path.exists():
        logger.warning("Config file %s not found, using defaults", config_path)
        return defaults

    with open(path, "r") as f:
        full_config = yaml.safe_load(f) or {}

    github_config = full_config.get("github", {})
    return {**defaults, **github_config}


def _get_headers() -> dict:
    """Builds auth headers. The token is read from the environment, never hardcoded."""
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        logger.warning(
            "GITHUB_TOKEN not set - requests will be rate-limited to 60/hour. "
            "Put it in <project>/.env (see .env.example)."
        )
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _respect_rate_limit(response: requests.Response, min_delay: float) -> None:
    """Sleeps until the limit resets if we're nearly out, else a short courtesy pause."""
    remaining = response.headers.get("X-RateLimit-Remaining")
    reset_ts = response.headers.get("X-RateLimit-Reset")

    if remaining is not None and int(remaining) <= 1 and reset_ts is not None:
        wait_seconds = max(0, int(reset_ts) - int(time.time())) + 1
        logger.info("Rate limit nearly exhausted, sleeping %ss", wait_seconds)
        time.sleep(wait_seconds)
    else:
        time.sleep(min_delay)


def fetch_trending_repos(
    days_back: int = 30,
    per_page: int = 100,
    max_pages: int = 3,
    min_stars: int = 10,
    language: Optional[str] = None,
    request_delay_seconds: float = 1.5,
) -> list[dict]:
    """Recently created repos sorted by stars (our stand-in for "trending")."""
    since = (datetime.now(timezone.utc) - timedelta(days=days_back)).strftime(
        "%Y-%m-%d"
    )
    query = f"created:>{since} stars:>={min_stars}"
    if language:
        query += f" language:{language}"

    headers = _get_headers()
    all_repos: list[dict] = []

    for page in range(1, max_pages + 1):
        params = {
            "q": query,
            "sort": "stars",
            "order": "desc",
            "per_page": per_page,
            "page": page,
        }
        response = requests.get(
            GITHUB_API_URL, headers=headers, params=params, timeout=30
        )

        if response.status_code == 403:
            raise GitHubAPIError(
                "GitHub API returned 403 - likely rate-limited or missing/invalid token. "
                f"Response: {response.text[:200]}"
            )
        if response.status_code != 200:
            raise GitHubAPIError(
                f"GitHub API error {response.status_code}: {response.text[:200]}"
            )

        items = response.json().get("items", [])
        if not items:
            break

        all_repos.extend(items)
        _respect_rate_limit(response, request_delay_seconds)

        if len(items) < per_page:
            break  # last page reached

    logger.info("Fetched %d repos (query: %s)", len(all_repos), query)
    return all_repos


def fetch_repo_topics(full_name: str, request_delay_seconds: float = 1.5) -> list[str]:
    """Fallback: one API call for one repo's topic tags."""
    response = requests.get(
        GITHUB_REPO_URL.format(full_name=full_name),
        headers=_get_headers(),
        timeout=30,
    )
    if response.status_code != 200:
        logger.warning(
            "Could not fetch topics for %s: %s", full_name, response.status_code
        )
        return []
    _respect_rate_limit(response, request_delay_seconds)
    return response.json().get("topics", [])


def aggregate_language_counts(repos: list[dict]) -> Counter:
    return Counter(repo["language"] for repo in repos if repo.get("language"))


def aggregate_topic_counts(
    repos: list[dict],
    request_delay_seconds: float = 1.5,
    max_fallback_calls: int = 100,
) -> Counter:
    """Counts topic tags. Uses the topics already in each search result; only a repo
    that came back WITHOUT a topics field costs an extra API call (capped)."""
    counter: Counter = Counter()
    fallback_calls = 0
    for repo in repos:
        topics = repo.get("topics")
        if topics is None:
            if fallback_calls >= max_fallback_calls:
                continue
            topics = fetch_repo_topics(repo["full_name"], request_delay_seconds)
            fallback_calls += 1
        counter.update(topics)
    if fallback_calls:
        logger.info("Used %d fallback API calls for topics", fallback_calls)
    return counter


def build_github_trend_snapshot(config_path: str = "config/config.yaml") -> dict:
    """Main entry point: fetch, aggregate, save, return the snapshot dict."""
    config = _load_config(config_path)

    repos = fetch_trending_repos(
        days_back=config["days_back"],
        per_page=config["per_page"],
        max_pages=config["max_pages"],
        min_stars=config["min_stars"],
        request_delay_seconds=config["request_delay_seconds"],
    )

    language_counts = aggregate_language_counts(repos)
    topic_counts = aggregate_topic_counts(
        repos,
        request_delay_seconds=config["request_delay_seconds"],
    )

    snapshot = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "repo_count": len(repos),
        "top_languages": language_counts.most_common(30),
        "top_topics": topic_counts.most_common(50),
    }

    _save_snapshot(snapshot, config["output_dir"])
    return snapshot


def _save_snapshot(snapshot: dict, output_dir: str) -> Path:
    out_path = PROJECT_ROOT / output_dir
    out_path.mkdir(parents=True, exist_ok=True)

    full_path = (
        out_path / f"github_trends_{datetime.now(timezone.utc).strftime('%Y%m%d')}.json"
    )
    with open(full_path, "w") as f:
        json.dump(snapshot, f, indent=2)

    logger.info("Saved GitHub trend snapshot to %s", full_path)

    return full_path


if __name__ == "__main__":
    result = build_github_trend_snapshot()
    print(f"Top languages: {result['top_languages'][:10]}")
    print(f"Top topics: {result['top_topics'][:10]}")
