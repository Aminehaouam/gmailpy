"""
contact_check.py - Check a job's contact against the company's own website.

For every job the company website (homepage link of the BA listing, or the
domain of the BA e-mail address) is read: the start page and at most four
pages linked from it whose address or link text mentions Impressum, Kontakt,
Karriere, Ausbildung, Jobs, Stellen or Bewerbung.  Plain HTTP requests, no
browser, short timeouts - a few seconds per company, several in parallel.

Result per job:
* check_status   "bestätigt"            BA e-mail is on the company website
                 "abweichend"           website names other addresses
                 "von Website"          BA has no e-mail, the website has one
                 "keine E-Mail auf Website" / "keine Website" /
                 "Website nicht erreichbar"
* recommended_email  the address to use (BA address if confirmed, else the
                     website's application address: bewerbung@, ausbildung@,
                     karriere@, jobs@, personal@ ... before info@)
* website_emails     all addresses found on the website
* check_note         readable summary incl. whether the Ansprechpartner of the
                     BA listing is named on the website
"""

from __future__ import annotations

import html as html_lib
import logging
import re
import threading
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from ba_parser import Job
from email_finder import extract_emails

log = logging.getLogger(__name__)

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/130.0 Safari/537.36")
_PREFERRED = ("bewerbung", "ausbildung", "azubi", "karriere", "jobs", "job", "personal", "hr", "recruiting")
_LINK_WORDS = ("impressum", "kontakt", "karriere", "ausbildung", "jobs", "stellen", "bewerb")
_FREE_MAIL = {"gmail.com", "googlemail.com", "web.de", "gmx.de", "gmx.net", "t-online.de", "yahoo.de",
              "yahoo.com", "outlook.com", "outlook.de", "hotmail.com", "hotmail.de", "freenet.de",
              "aol.com", "icloud.com", "online.de", "arcor.de", "posteo.de", "mail.de"}
_HREF_RE = re.compile(r"<a\b[^>]*?href\s*=\s*[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", re.I | re.S)
_TAG_RE = re.compile(r"<(script|style)\b.*?</\1>|<[^>]+>", re.I | re.S)
MAX_PAGES = 5


def fetch(url: str, timeout: float = 8.0) -> str | None:
    """Page text (HTML) or None."""
    try:
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "de"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if "html" not in (response.headers.get("Content-Type") or "html"):
                return None
            data = response.read(1_500_000)
            charset = response.headers.get_content_charset() or "utf-8"
        return data.decode(charset, errors="replace")
    except Exception as exc:          # unreachable, TLS, 404 ... -> just no page
        log.debug("Could not read %s: %s", url, exc)
        return None


def domain_of(value: str) -> str:
    value = (value or "").strip().lower()
    if "@" in value and "/" not in value:
        host = value.rsplit("@", 1)[1]
    else:
        host = urllib.parse.urlparse(value if "//" in value else "http://" + value).hostname or ""
    return host[4:] if host.startswith("www.") else host


def website_of(job: Job) -> str:
    """The company website: BA homepage link, else the domain of the BA
    e-mail address (not for free-mail providers)."""
    if job.homepage:
        return job.homepage if "//" in job.homepage else "https://" + job.homepage
    for email in job.emails:
        domain = domain_of(email)
        if domain and domain not in _FREE_MAIL:
            return f"https://{domain}"
    return ""


def page_text(page: str) -> str:
    return " ".join(html_lib.unescape(_TAG_RE.sub(" ", page)).split())


def relevant_links(base_url: str, page: str, limit: int = MAX_PAGES - 1) -> list[str]:
    site = domain_of(base_url)
    found: list[str] = []
    for href, label in _HREF_RE.findall(page):
        hay = (href + " " + page_text(label)).lower()
        if not any(word in hay for word in _LINK_WORDS):
            continue
        url = urllib.parse.urljoin(base_url, html_lib.unescape(href.strip()))
        if not url.startswith("http") or domain_of(url) != site or url in found:
            continue
        if re.search(r"\.(pdf|jpe?g|png|gif|zip|docx?)$", url, re.I):
            continue
        found.append(url)
        if len(found) >= limit:
            break
    return found


def _rank(email: str) -> tuple[int, str]:
    local = email.split("@", 1)[0].lower()
    for index, word in enumerate(_PREFERRED):
        if word in local:
            return index, email
    return len(_PREFERRED) + (0 if local in ("info", "kontakt", "mail", "office") else 1), email


def _surname(person: str) -> str:
    words = [w for w in re.findall(r"[A-Za-zÄÖÜäöüß-]{3,}", person or "")
             if w.lower() not in ("frau", "herr", "herrn", "dr", "prof")]
    return words[-1] if words else ""


def check_job(job: Job, fetch_page: Callable[[str], str | None] = fetch) -> Job:
    """Fill job.check_status / check_note / website_emails / recommended_email."""
    ba_emails = [e.lower() for e in job.emails]
    website = website_of(job)
    job.website_emails, job.recommended_email = [], ba_emails[0] if ba_emails else ""
    if not website:
        job.check_status, job.check_note = "keine Website", "Keine Firmenwebsite bekannt - nur BA-Angaben."
        return job
    start = fetch_page(website)
    if start is None:
        job.check_status, job.check_note = "Website nicht erreichbar", f"{website} konnte nicht gelesen werden."
        return job
    pages = [start] + [p for p in (fetch_page(u) for u in relevant_links(website, start)) if p]
    emails: list[str] = []
    text_parts = []
    for page in pages:
        text_parts.append(page_text(page))
        for email in extract_emails(page):
            if email.lower() not in emails:
                emails.append(email.lower())
    site = domain_of(website)
    own = [e for e in emails if domain_of(e) == site or domain_of(e).endswith("." + site)]
    ranked = sorted(own or emails, key=_rank)
    job.website_emails = emails
    notes = []
    confirmed = [e for e in ba_emails if e in emails]
    if confirmed:
        job.check_status, job.recommended_email = "bestätigt", confirmed[0]
        notes.append(f"E-Mail {confirmed[0]} steht auf der Website.")
        better = [e for e in ranked if e not in confirmed and _rank(e)[0] < _rank(confirmed[0])[0]]
        if better:
            notes.append(f"Website nennt für Bewerbungen auch {better[0]}.")
    elif ba_emails and ranked:
        job.check_status, job.recommended_email = "abweichend", ranked[0]
        same_domain = any(domain_of(e) == site for e in ba_emails)
        notes.append(f"BA: {', '.join(ba_emails)} - Website: {', '.join(ranked[:3])}"
                     + (" (gleiche Domain)." if same_domain else "."))
    elif ranked:
        job.check_status, job.recommended_email = "von Website", ranked[0]
        notes.append(f"BA ohne E-Mail - Website: {', '.join(ranked[:3])}.")
    else:
        job.check_status = "keine E-Mail auf Website"
        notes.append("Auf Startseite/Impressum/Kontakt/Karriere keine E-Mail-Adresse gefunden.")
    surname = _surname(job.contact_person)
    if surname:
        on_site = surname.lower() in " ".join(text_parts).lower()
        notes.append(f"Ansprechpartner {job.contact_person} "
                     + ("auf der Website gefunden." if on_site else "NICHT auf der Website gefunden."))
    job.check_note = " ".join(notes)
    return job


def check_jobs(jobs: list[Job], save: Callable[[Job], None], *, progress: Callable[[int, int, Job], None],
               stop: threading.Event, workers: int = 6,
               fetch_page: Callable[[str], str | None] = fetch) -> int:
    """Check several jobs in parallel; returns how many were checked."""
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(lambda j=j: None if stop.is_set() else check_job(j, fetch_page)) for j in jobs]
        for job, future in zip(jobs, futures):
            if future.result() is None:
                continue
            done += 1
            save(job)
            progress(done, len(jobs), job)
    return done
