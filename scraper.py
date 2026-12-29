"""Automated LinkedIn Public Posts + High-Paying AI/ML Internship Alert Bot."""

from __future__ import annotations

import html
import json
import logging
import os
import re
import smtplib
import time
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import pandas as pd
import requests
from jobspy import scrape_jobs

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)

SEEN_JOBS_PATH = Path(__file__).resolve().parent / "seen_jobs.json"
SERPER_ENDPOINT = "https://google.serper.dev/search"

MIN_MONTHLY_INR_STIPEND = 30000
HOURS_OLD = 24
RESULTS_WANTED = 20
SCRAPE_DELAY_SECONDS = 2

SERPER_QUERIES = [
    (
        'site:linkedin.com/posts ("we are hiring" OR "hiring intern" OR "looking for") '
        '("AI intern" OR "ML intern" OR "machine learning intern" OR "LLM intern" OR "GenAI intern") '
        '("India" OR "Bengaluru" OR "Bangalore" OR "remote")'
    ),
    (
        'site:linkedin.com/posts ("hiring" OR "looking for") '
        '("AI" OR "machine learning" OR "LLM" OR "RAG" OR "data science") '
        '("intern" OR "internship") ("remote" OR "worldwide" OR "global" OR "stipend")'
    ),
    (
        'site:linkedin.com/posts ("AI intern" OR "ML intern" OR "Data Science intern") '
        '("Bengaluru" OR "Bangalore" OR "India" OR "remote") '
        '("30k" OR "40k" OR "50k" OR "30,000" OR "40,000" OR "stipend")'
    ),
]

JOBSPY_QUERIES = [
    "AI Intern",
    "Machine Learning Intern",
    "LLM Intern",
    "Data Science Intern",
    "Generative AI Intern",
]

INDIA_SITES = ["linkedin", "indeed", "glassdoor", "naukri", "google"]
INDIA_LOCATIONS = ["Bengaluru, India", "India"]
REMOTE_GLOBAL_SITES = ["linkedin", "indeed", "google"]

AI_ML_PATTERN = re.compile(
    r"\b("
    r"ai|genai|gen-ai|artificial intelligence|machine learning|ml|"
    r"deep learning|rag|llm|llms|transformers|computer vision|nlp|data science"
    r")\b",
    re.IGNORECASE,
)

INTERN_PATTERN = re.compile(
    r"\b("
    r"intern|internship|internships|trainee|apprentice|fresher|0\s*-\s*1|0\s*years?|entry[\s-]level"
    r")\b",
    re.IGNORECASE,
)

UNPAID_PATTERN = re.compile(r"\b(unpaid|un-paid|no\s+stipend|without\s+stipend)\b", re.IGNORECASE)

TEXT_STIPEND_PATTERN = re.compile(
    r"(?:₹|rs\.?|inr|\$|usd)\s*\d[\d,]*(?:\.\d+)?(?:\s*[kK])?"
    r"(?:\s*(?:-|–|to)\s*(?:₹|rs\.?|inr|\$|usd)?\s*\d[\d,]*(?:\.\d+)?(?:\s*[kK])?)?"
    r"(?:\s*/\s*(?:mo|month|hr|hour|week|yr|year)|\s*per\s+(?:month|hour|week))?",
    re.IGNORECASE,
)


def load_seen_jobs(path: Path = SEEN_JOBS_PATH) -> list[str]:
    """Load previously seen job IDs and URLs from JSON."""
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [str(item) for item in data if item]
    except Exception as exc:
        logger.warning("Failed to read %s (%s); starting fresh.", path, exc)
    return []


def save_seen_jobs(seen_ids: list[str], path: Path = SEEN_JOBS_PATH) -> None:
    """Persist seen job IDs and URLs to JSON without duplicates."""
    unique_ordered = list(dict.fromkeys(seen_ids))
    path.write_text(json.dumps(unique_ordered, indent=2) + "\n", encoding="utf-8")


def normalize_url(raw_url: str) -> str:
    """Normalize URLs (and LinkedIn regional subdomains) for reliable deduplication."""
    url = raw_url.strip()
    if not url:
        return ""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if host.endswith("linkedin.com"):
        host = "www.linkedin.com"

    if "indeed." in host:
        qs = parse_qs(parsed.query)
        keep = {k: v[0] for k, v in qs.items() if k in {"jk", "vjk"}}
        query = urlencode(keep)
    elif "google." in host:
        query = parsed.query
    else:
        query = ""

    clean_path = parsed.path.rstrip("/")
    return urlunparse((parsed.scheme.lower(), host, clean_path, "", query, ""))


def clean_text(value: Any) -> str:
    """Convert scalar/NaN values safely into a stripped string."""
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    return str(value).strip()


def _to_float(value: Any) -> float | None:
    text = clean_text(value)
    if not text:
        return None
    try:
        num = float(text)
        return num if num > 0 else None
    except ValueError:
        return None


def _monthly_inr_estimate(amount: float, interval: str) -> float:
    iv = interval.lower()
    if "year" in iv or "ann" in iv:
        return amount / 12.0
    if "week" in iv:
        return amount * 4.33
    if "day" in iv:
        return amount * 22.0
    if "hour" in iv:
        return amount * 160.0
    return amount


def meets_stipend_threshold(row: pd.Series, default_is_india: bool) -> bool:
    """Keep listings with >= 30k INR/mo, foreign-currency pay, or unlisted numeric pay."""
    currency = clean_text(row.get("currency")).upper()
    interval = clean_text(row.get("interval"))
    min_num = _to_float(row.get("min_amount"))
    max_num = _to_float(row.get("max_amount"))

    check_amount = max_num if max_num is not None else min_num
    if check_amount is None:
        return True

    is_inr = currency == "INR" or (not currency and default_is_india)
    if is_inr:
        return _monthly_inr_estimate(check_amount, interval) >= MIN_MONTHLY_INR_STIPEND
    return True


def format_amount(num: float) -> str:
    if num.is_integer():
        return f"{int(num):,}"
    return f"{num:,.2f}"


def format_compensation(row: pd.Series, description: str) -> str:
    """Format Stipend / Pay from structured fields or snippet fallback."""
    min_num = _to_float(row.get("min_amount"))
    max_num = _to_float(row.get("max_amount"))
    currency = clean_text(row.get("currency"))
    interval = clean_text(row.get("interval"))

    if min_num is not None and max_num is not None:
        amount_str = format_amount(min_num) if min_num == max_num else f"{format_amount(min_num)}–{format_amount(max_num)}"
    elif min_num is not None:
        amount_str = f"{format_amount(min_num)}+"
    elif max_num is not None:
        amount_str = f"Up to {format_amount(max_num)}"
    else:
        match = TEXT_STIPEND_PATTERN.search(description)
        return match.group(0).strip() if match else "Not listed"

    parts = [p for p in (currency, amount_str) if p]
    result = " ".join(parts)
    if interval:
        result = f"{result} / {interval}"
    return result


def is_relevant_posting(title: str, description: str) -> bool:
    """Return True if posting targets AI/ML internships and is not unpaid."""
    combined = f"{title}\n{description}"
    if UNPAID_PATTERN.search(combined):
        return False
    return bool(AI_ML_PATTERN.search(combined) and INTERN_PATTERN.search(combined))


def fetch_linkedin_posts_serper() -> list[dict[str, str]]:
    """Query Serper.dev Google Search API for recent public LinkedIn hiring posts."""
    api_key = os.environ.get("SERPER_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "Missing required environment variable: SERPER_API_KEY. "
            "Create a free key at https://serper.dev and add it to GitHub Secrets."
        )

    headers = {
        "X-API-KEY": api_key,
        "Content-Type": "application/json",
    }

    posts: list[dict[str, str]] = []
    for query in SERPER_QUERIES:
        try:
            resp = requests.post(
                SERPER_ENDPOINT,
                headers=headers,
                json={
                    "q": query,
                    "gl": "in",
                    "hl": "en",
                    "num": 20,
                    "tbs": "qdr:d",
                },
                timeout=20,
            )
            resp.raise_for_status()
            data = resp.json()
            organic = data.get("organic", [])
            logger.info("Serper returned %d raw results for query.", len(organic))

            for item in organic:
                link = clean_text(item.get("link"))
                if "linkedin.com/posts" not in link.lower():
                    continue
                norm_url = normalize_url(link)
                if not norm_url:
                    continue

                title = clean_text(item.get("title"))
                snippet = clean_text(item.get("snippet"))
                if not is_relevant_posting(title, snippet):
                    continue

                stipend_match = TEXT_STIPEND_PATTERN.search(f"{title} {snippet}")
                stipend = stipend_match.group(0).strip() if stipend_match else "See post"
                combined_title = f"{title} — {snippet}" if snippet else title

                posts.append(
                    {
                        "id": "",
                        "url": norm_url,
                        "raw_url": norm_url,
                        "kind": "LinkedIn Post",
                        "company_source": "LinkedIn Post",
                        "title": combined_title[:260],
                        "location": "Remote / India / Global",
                        "stipend": stipend,
                    }
                )
        except Exception as exc:
            logger.warning("Serper LinkedIn post query failed: %s", exc)

        time.sleep(1)

    logger.info("Collected %d relevant LinkedIn post(s) via Serper.", len(posts))
    return posts


def _scrape_jobspy_batch(
    *,
    site_name: list[str],
    search_term: str,
    location: str,
    country_indeed: str,
    is_remote: bool,
    tag: str,
) -> list[dict[str, str]]:
    """Run one JobSpy query and filter results for AI/ML + stipend threshold."""
    results: list[dict[str, str]] = []
    kwargs: dict[str, Any] = {
        "site_name": site_name,
        "search_term": search_term,
        "google_search_term": f"{search_term} jobs in {location}",
        "location": location,
        "results_wanted": RESULTS_WANTED,
        "hours_old": HOURS_OLD,
        "country_indeed": country_indeed,
    }
    if is_remote:
        kwargs["is_remote"] = True

    df = scrape_jobs(**kwargs)
    if df is None or df.empty:
        return results

    default_is_india = country_indeed == "india"
    for _, row in df.iterrows():
        title = clean_text(row.get("title"))
        description = clean_text(row.get("description"))
        if not is_relevant_posting(title, description):
            continue
        if not meets_stipend_threshold(row, default_is_india=default_is_india):
            continue

        raw_url = clean_text(row.get("job_url")) or clean_text(row.get("job_url_direct"))
        norm_url = normalize_url(raw_url)
        job_id = clean_text(row.get("id"))
        if not norm_url and not job_id:
            continue

        company = clean_text(row.get("company")) or "Unknown Company"
        site = clean_text(row.get("site"))
        source_label = f"{company} ({site.capitalize()})" if site else company
        job_location = clean_text(row.get("location")) or location

        results.append(
            {
                "id": job_id,
                "url": norm_url,
                "raw_url": raw_url or norm_url,
                "kind": tag,
                "company_source": source_label,
                "title": title or "Untitled Role",
                "location": job_location,
                "stipend": format_compensation(row, description),
            }
        )
    return results


def scrape_job_boards() -> list[dict[str, str]]:
    """Scrape high-paying / remote / India AI/ML internships via python-jobspy."""
    collected: list[dict[str, str]] = []

    for query in JOBSPY_QUERIES:
        for location in INDIA_LOCATIONS:
            logger.info("JobSpy India: '%s' in '%s'...", query, location)
            try:
                batch = _scrape_jobspy_batch(
                    site_name=INDIA_SITES,
                    search_term=query,
                    location=location,
                    country_indeed="india",
                    is_remote=False,
                    tag="Job Board (India)",
                )
                collected.extend(batch)
            except Exception as exc:
                logger.warning("JobSpy India failed for '%s' in '%s': %s", query, location, exc)
            time.sleep(SCRAPE_DELAY_SECONDS)

        logger.info("JobSpy Global Remote: '%s'...", query)
        try:
            batch = _scrape_jobspy_batch(
                site_name=REMOTE_GLOBAL_SITES,
                search_term=query,
                location="Remote",
                country_indeed="usa",
                is_remote=True,
                tag="Job Board (Global Remote)",
            )
            collected.extend(batch)
        except Exception as exc:
            logger.warning("JobSpy Remote failed for '%s': %s", query, exc)
        time.sleep(SCRAPE_DELAY_SECONDS)

    logger.info("Collected %d relevant job board candidates.", len(collected))
    return collected


def deduplicate_jobs(
    jobs: list[dict[str, str]],
    seen_list: list[str],
) -> tuple[list[dict[str, str]], list[str]]:
    """Filter out already-seen postings and intra-run duplicates."""
    seen_set = set(seen_list)
    new_jobs: list[dict[str, str]] = []
    updated_seen = list(seen_list)

    for job in jobs:
        keys = [k for k in (job.get("url", ""), job.get("id", "")) if k]
        if not keys or any(k in seen_set for k in keys):
            continue
        new_jobs.append(job)
        for k in keys:
            seen_set.add(k)
            updated_seen.append(k)

    return new_jobs, updated_seen


def build_email_html(jobs: list[dict[str, str]]) -> str:
    """Build HTML digest placing LinkedIn public posts first, followed by job boards."""
    rows_html = []
    for job in jobs:
        kind = job.get("kind", "")
        is_post = kind == "LinkedIn Post"
        badge_bg = "#dcfce7" if is_post else "#e0f2fe"
        badge_fg = "#166534" if is_post else "#075985"
        badge_html = (
            f'<span style="display:inline-block;padding:2px 8px;border-radius:12px;'
            f'font-size:11px;font-weight:700;background:{badge_bg};color:{badge_fg};margin-bottom:4px;">'
            f"{html.escape(kind)}</span><br>"
        )

        company_source = html.escape(job["company_source"])
        title = html.escape(job["title"])
        location = html.escape(job["location"])
        stipend = html.escape(job["stipend"])
        link = html.escape(job["raw_url"], quote=True)

        rows_html.append(
            f"""
            <tr>
              <td style="padding:10px;border:1px solid #e5e7eb;vertical-align:top;">
                {badge_html}{company_source}
              </td>
              <td style="padding:10px;border:1px solid #e5e7eb;font-weight:600;vertical-align:top;">
                {title}
              </td>
              <td style="padding:10px;border:1px solid #e5e7eb;vertical-align:top;">{location}</td>
              <td style="padding:10px;border:1px solid #e5e7eb;vertical-align:top;">{stipend}</td>
              <td style="padding:10px;border:1px solid #e5e7eb;text-align:center;vertical-align:top;">
                <a href="{link}" target="_blank" rel="noopener noreferrer"
                   style="display:inline-block;padding:6px 12px;background:#2563eb;color:#ffffff;text-decoration:none;border-radius:4px;font-size:13px;">
                  View / Apply
                </a>
              </td>
            </tr>
            """
        )

    post_count = sum(1 for j in jobs if j.get("kind") == "LinkedIn Post")
    return f"""<!DOCTYPE html>
<html>
  <body style="font-family:Arial,Helvetica,sans-serif;color:#111827;margin:0;padding:16px;">
    <h2 style="margin:0 0 8px 0;color:#1f2937;">
      AI/ML Internship Digest: {len(jobs)} New ({post_count} LinkedIn Post(s))
    </h2>
    <p style="margin:0 0 16px 0;color:#4b5563;font-size:14px;">
      Public LinkedIn hiring posts (via Serper Google Search) + high-paying India &amp; Global Remote internships.
    </p>
    <table style="border-collapse:collapse;width:100%;font-size:14px;">
      <thead>
        <tr style="background:#f3f4f6;text-align:left;">
          <th style="padding:10px;border:1px solid #e5e7eb;">Source</th>
          <th style="padding:10px;border:1px solid #e5e7eb;">Role / Post Snippet</th>
          <th style="padding:10px;border:1px solid #e5e7eb;">Location</th>
          <th style="padding:10px;border:1px solid #e5e7eb;">Stipend / Pay</th>
          <th style="padding:10px;border:1px solid #e5e7eb;text-align:center;">Link</th>
        </tr>
      </thead>
      <tbody>
        {''.join(rows_html)}
      </tbody>
    </table>
  </body>
</html>
"""


def send_email_digest(jobs: list[dict[str, str]]) -> None:
    """Send HTML digest via Gmail SMTP using strictly environment-provided credentials."""
    email_user = os.environ.get("EMAIL_USER", "").strip()
    email_pass = os.environ.get("EMAIL_PASS", "").strip()
    email_to = os.environ.get("EMAIL_TO", "").strip()

    missing = [
        name
        for name, val in (
            ("EMAIL_USER", email_user),
            ("EMAIL_PASS", email_pass),
            ("EMAIL_TO", email_to),
        )
        if not val
    ]
    if missing:
        raise RuntimeError(
            f"Missing required environment variable(s): {', '.join(missing)}. "
            "Set them in GitHub Actions Secrets or your local shell."
        )

    if "@" not in email_user:
        raise RuntimeError("EMAIL_USER must be a full Gmail address.")

    compact_pass = "".join(email_pass.split())
    if len(compact_pass) == 16:
        email_pass = compact_pass

    recipients = [addr.strip() for addr in email_to.split(",") if addr.strip()]
    post_count = sum(1 for j in jobs if j.get("kind") == "LinkedIn Post")

    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"[AI Intern Posts] {len(jobs)} New ({post_count} LinkedIn Post(s))"
    msg["From"] = email_user
    msg["To"] = ", ".join(recipients)
    msg.attach(MIMEText(build_email_html(jobs), "html", "utf-8"))
    raw_message = msg.as_string()

    last_exc: Exception | None = None
    for mode in ("starttls_587", "ssl_465"):
        try:
            if mode == "starttls_587":
                with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as server:
                    server.ehlo()
                    server.starttls()
                    server.ehlo()
                    server.login(email_user, email_pass)
                    server.sendmail(email_user, recipients, raw_message)
            else:
                with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
                    server.ehlo()
                    server.login(email_user, email_pass)
                    server.sendmail(email_user, recipients, raw_message)
            logger.info("Sent email digest with %d item(s) via %s.", len(jobs), mode)
            return
        except smtplib.SMTPAuthenticationError as exc:
            raise RuntimeError(
                "Gmail SMTP authentication failed. Check EMAIL_USER and 16-char App Password EMAIL_PASS."
            ) from exc
        except (smtplib.SMTPException, OSError) as exc:
            logger.warning("Gmail SMTP attempt (%s) failed: %s", mode, exc)
            last_exc = exc

    raise RuntimeError("Could not send email via Gmail SMTP on port 587 or 465.") from last_exc


def main() -> None:
    seen_list = load_seen_jobs()
    logger.info("Loaded %d seen IDs/URLs.", len(seen_list))

    # LinkedIn public posts go first so they appear at the top of the digest.
    linkedin_posts = fetch_linkedin_posts_serper()
    board_jobs = scrape_job_boards()
    all_candidates = linkedin_posts + board_jobs

    new_jobs, updated_seen = deduplicate_jobs(all_candidates, seen_list)
    if not new_jobs:
        logger.info("No new openings or posts found. Skipping email.")
        return

    logger.info("Found %d new item(s). Sending email digest...", len(new_jobs))
    send_email_digest(new_jobs)
    save_seen_jobs(updated_seen)
    logger.info("Updated seen_jobs.json with %d total entries.", len(updated_seen))


if __name__ == "__main__":
    main()
