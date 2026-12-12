"""Reads a few pages of a company's website (start page, Impressum,
Ausbildung/Karriere, Kontakt/Team) for:

* the real company name (when the list only has a town, an ID, CamelCase ...),
* the people named there (spelling and Frau/Herr of the person in a
  vorname.nachname@ address),
* the one Ausbildung/HR contact (for info@ / bewerbung@ addresses),
* a clear "we do not train" notice.

Nothing is sent anywhere; pages are only downloaded (like a browser).  The
results are cached per domain in the data folder (website_cache.json), so a
site is read once, not on every run.  Set BEWERBUNG_OFFLINE=1 to switch it off.
"""
from __future__ import annotations

import html
import json
import logging
import os
import re
import threading
import time
import urllib.request
from dataclasses import asdict, dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin, urlparse

from firmen import LEGAL, Person, clean_company_name, fold, parse_person
from vornamen import gender_of, is_first_name

log = logging.getLogger(__name__)

CACHE_DAYS = 60
MAX_BYTES = 1_500_000
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
_LINK_KINDS = [
    ("impressum", re.compile(r"impressum|imprint|legal-notice|anbieterkennzeichnung", re.I)),
    ("ausbildung", re.compile(r"ausbildung|azubi|nachwuchs|schueler|schüler|berufseinstieg|duales", re.I)),
    ("karriere", re.compile(r"karriere|career|jobs|stellen|bewerb|arbeiten-bei|personal", re.I)),
    ("kontakt", re.compile(r"kontakt|contact|ansprechpartner|team|ueber-uns|über-uns|about", re.I)),
]
NO_TRAINING = re.compile(
    r"(bilden\s+(derzeit|zurzeit|aktuell|leider)?\s*(nicht|keine\s+\w+)\s+aus|"
    r"(derzeit|zurzeit|aktuell|leider)\s+(keine|nicht)\s+(ausbildungspl[aä]tze|ausbildungsstellen|auszubildenden)|"
    r"keine\s+ausbildungspl[aä]tze\s+(an|zu\s+vergeben)|kein\s+ausbildungsbetrieb)", re.I)
HR_ROLE = re.compile(r"ansprechpartner(in)?|ihr\s+kontakt|ausbildungsleit\w*|ausbildungsbeauftragt\w*|"
                     r"ausbilder(in)?\b|leitung\s+ausbildung|personal(referent|leit|abteilung|wesen|entwicklung|"
                     r"management|sachbearbeit)\w*|human\s+resources|\bhr\b|recruit\w*|talent\s?\w*|"
                     r"bewerbermanagement|bewerbungen\s+an", re.I)
HEADING = re.compile(r"ansprechpartner(in)?|ihr\s+kontakt|kontakt\s+zur\s+ausbildung|fragen\s+zur\s+ausbildung", re.I)
NOT_CONTACT = re.compile(r"auszubildende?r?\b|azubi\b|lehrjahr|student|studierend|praktikant|trainee|"
                         r"geschäftsführ|geschaeftsfuehr|inhaber|vorstand|datenschutz|redaktion|webdesign|"
                         r"verantwortlich\s+für\s+den\s+inhalt|foto", re.I)


@dataclass
class SiteInfo:
    domain: str
    fetched_at: float = 0.0
    ok: bool = False
    names: list[str] = field(default_factory=list)        # name candidates (best first)
    people: list[dict] = field(default_factory=list)      # Person fields
    contact: dict | None = None                           # the Ausbildung/HR contact (Person fields)
    no_training: str = ""                                 # sentence of the site, "" = nothing found

    def persons(self) -> list[Person]:
        return [Person(**p) for p in self.people]

    def contact_person(self) -> Person | None:
        return Person(**self.contact) if self.contact else None


# --------------------------------------------------------------------------
# Downloading
# --------------------------------------------------------------------------

class _Text(HTMLParser):
    """Visible text (block tags -> new lines) plus links and meta data."""
    BLOCK = {"p", "div", "br", "li", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article",
             "header", "footer", "address", "dd", "dt", "ul", "ol", "table", "span"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.links: list[tuple[str, str]] = []
        self.meta: dict[str, str] = {}
        self.title = ""
        self.ld_json: list[str] = []
        self._skip = 0
        self._in_title = False
        self._in_ld = False
        self._link: str | None = None
        self._link_text: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("script", "style", "noscript", "svg"):
            if tag == "script" and (a.get("type") or "").lower() == "application/ld+json":
                self._in_ld = True
            else:
                self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key in ("og:site_name", "og:title", "application-name", "author", "description"):
                self.meta[key] = a.get("content") or ""
        elif tag == "a" and a.get("href"):
            self._link, self._link_text = a["href"], []
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg"):
            if self._in_ld and tag == "script":
                self._in_ld = False
            elif self._skip:
                self._skip -= 1
        elif tag == "title":
            self._in_title = False
        elif tag == "a" and self._link is not None:
            self.links.append((self._link, " ".join(self._link_text)))
            self._link = None
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._in_ld:
            self.ld_json.append(data)
            return
        if self._skip:
            return
        if self._in_title:
            self.title += data
            return
        self.parts.append(data)
        if self._link is not None:
            self._link_text.append(data.strip())

    def text(self) -> str:
        text = "".join(self.parts).replace("\xa0", " ").replace("­", "")
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
        return "\n".join(line for line in lines if line)


def _fetch(url: str, timeout: float = 10.0) -> tuple[str, str]:
    """(final url, html) or raises."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "de-DE,de;q=0.9"})
    with urllib.request.urlopen(request, timeout=timeout) as res:
        ctype = res.headers.get("Content-Type", "")
        if "html" not in ctype and "xml" not in ctype and ctype:
            raise ValueError(f"no web page ({ctype})")
        raw = res.read(MAX_BYTES)
        charset = res.headers.get_content_charset() or "utf-8"
        final = res.geturl()
    try:
        return final, raw.decode(charset, errors="replace")
    except LookupError:
        return final, raw.decode("utf-8", errors="replace")


def _site_root(website: str, email: str) -> str:
    website = (website or "").strip()
    if website and not website.startswith(("http://", "https://")):
        website = "https://" + website
    if website and urlparse(website).hostname:
        host = urlparse(website).hostname or ""
        if not re.search(r"facebook|instagram|google|linkedin|xing|youtube|arbeitsagentur|indeed|stepstone|"
                         r"ausbildung\.de|azubiyo|gelbeseiten|11880|wlw\.de|yelp|kununu", host):
            return f"{urlparse(website).scheme}://{host}/"
    domain = (email or "").split("@", 1)[-1].lower()
    if domain and not re.search(r"gmail|gmx|web\.de|t-online|yahoo|hotmail|outlook|freenet|aol|icloud|posteo|"
                                r"mail\.de|arcor|online\.de", domain):
        return f"https://www.{domain}/"
    return ""


def _same_site(url: str, root: str) -> bool:
    def base(host: str) -> str:
        return ".".join((host or "").lower().removeprefix("www.").split(".")[-2:])
    return base(urlparse(url).hostname or "") == base(urlparse(root).hostname or "")


# --------------------------------------------------------------------------
# Reading the pages
# --------------------------------------------------------------------------

_NAME_RE = r"[A-ZÄÖÜ][a-zäöüßéèáàíóúçñ]+(?:-[A-ZÄÖÜ][a-zäöüßéèáàíóúçñ]+)?"
_TITLE_RE = r"(?:(?:Dr|Prof|Dipl|Ing|M\.\s?Sc|B\.\s?Sc|M\.\s?Eng|B\.\s?Eng|M\.\s?A|B\.\s?A|Mag)[.\w-]*\.?\s+)*"
_PERSON = re.compile(rf"\b(Frau|Herrn?)\s+{_TITLE_RE}((?:{_NAME_RE}\s+)?{_NAME_RE})\b")
_PLAIN = re.compile(rf"\b({_NAME_RE})\s+({_NAME_RE})\b")


def _people(text: str) -> list[tuple[Person, int]]:
    """Every person named with Frau/Herr, plus 'Vorname Nachname' with a known
    first name; with the position in the text."""
    found: list[tuple[Person, int]] = []
    for match in _PERSON.finditer(text):
        person = parse_person(f"{match.group(1)} {match.group(2)}")
        if person is not None:
            found.append((person, match.start()))
    for match in _PLAIN.finditer(text):
        first, last = match.groups()
        if gender_of(first) and not is_first_name(last) and not re.search(r"stra(ss|ß)e|weg|platz|allee|gasse$",
                                                                          last, re.I):
            person = parse_person(f"{first} {last}")
            if person is not None and person.first:
                found.append((person, match.start()))
    return found


def _hr_contact(text: str) -> Person | None:
    """The one person named close to Ausbildung / Ansprechpartner / Personal
    (None if there is none or several different ones)."""
    candidates: dict[str, Person] = {}
    for person, pos in _people(text):
        start = text.rfind("\n", 0, pos) + 1                    # the name's line ...
        before = text.rfind("\n", 0, max(0, start - 1)) + 1     # ... the line above (heading) ...
        end = text.find("\n", text.find("\n", pos) + 1)        # ... and the next one (role)
        own = text[start:(end if end > 0 else len(text))][:240]
        above = text[before:start]
        heading = HEADING.search(above) and not _people(above)  # "Ihre Ansprechpartnerin" above the name
        if (HR_ROLE.search(own) or heading) and not NOT_CONTACT.search(own):
            key = fold(person.last)
            known = candidates.get(key)
            if known is None or (not known.gender and person.gender) or (not known.first and person.first):
                candidates[key] = Person(person.first or (known.first if known else ""), person.last,
                                         person.gender or (known.gender if known else ""))
    return next(iter(candidates.values())) if len(candidates) == 1 else None


def _name_candidates(pages: dict[str, _Text], raw_name: str, domain: str) -> list[str]:
    found: list[str] = []
    for kind in ("impressum", "home"):
        page = pages.get(kind)
        if page is None:
            continue
        for blob in page.ld_json:
            for key in ("legalName", "name"):
                for value in re.findall(rf'"{key}"\s*:\s*"([^"]{{3,80}})"', blob):
                    found.append(html.unescape(value))
        if kind == "impressum":
            lines = page.text().split("\n")
            for i, line in enumerate(lines[:80]):
                if re.search(rf"(?<!\w){LEGAL}(?!\w)|\b(Stiftung|Klinikum|Gemeinde|Stadt|Universität|Verein|Verband)\b",
                             line) and len(line) <= 90 and not re.search(r"registergericht|handelsregister|"
                                                                          r"amtsgericht|steuer|ust|vertreten|"
                                                                          r"geschäftsführ|sitz|@|www\.|http|"
                                                                          r"tel|fax|\d{5}", line, re.I):
                    found.append(line)
        for key in ("og:site_name", "application-name"):
            if page.meta.get(key):
                found.append(page.meta[key])
        if page.title:
            found.extend(part for part in re.split(r"\s+[|–—-]\s+|\s*\|\s*", page.title) if part)
    stem = fold(domain.split(".")[0]) if domain else ""
    raw_words = {fold(w) for w in re.findall(r"[A-Za-zÄÖÜäöüß]{3,}", re.sub(r"(?<=[a-z])(?=[A-Z])", " ", raw_name))}
    scored: list[tuple[int, str]] = []
    pieces: list[str] = []
    for candidate in found:
        candidate = re.sub(r"\s+", " ", html.unescape(candidate))
        pieces.extend(re.split(r"\s+[|–—-]\s+|\s*[|:]\s+", candidate))
    for candidate in pieces:
        candidate = candidate.strip(" :|-–")
        if re.search(r"\(pdf\)|\b(und|von|der|die|das|mit|bei|für|zur|zum|im|in|auf|aus)\b", candidate) and \
                not re.match(r"^(Stiftung|Verein|Verband|Gemeinde|Stadt|Universität|Hochschule|Kliniken|Klinikum)\b",
                             candidate):
            continue                                    # a sentence, not a name
        if len(candidate.split()) > 7:
            continue
        if not 3 <= len(candidate) <= 80 or re.search(r"startseite|home\b|willkommen|welcome|impressum|"
                                                      r"kontakt|datenschutz|cookie|404|seite nicht", candidate, re.I):
            continue
        words = {fold(w) for w in re.findall(r"[A-Za-zÄÖÜäöüß]{3,}", candidate)}
        score = 0
        if words & raw_words:
            score += 3
        if stem and any(stem.startswith(w[:5]) or w.startswith(stem[:5]) for w in words if len(w) >= 4):
            score += 2
        if re.search(rf"(?<!\w){LEGAL}(?!\w)", candidate):
            score += 2
        if clean_company_name(candidate).unclear:
            score -= 4
        if score >= 3:
            scored.append((score, candidate))
    seen: list[str] = []
    for _, candidate in sorted(scored, key=lambda x: -x[0]):
        if candidate not in seen:
            seen.append(candidate)
    return seen[:5]


def read_site(website: str, email: str, raw_name: str = "",
              fetch: Callable[[str], tuple[str, str]] = _fetch) -> SiteInfo:
    root = _site_root(website, email)
    domain = (urlparse(root).hostname or "").removeprefix("www.") if root else ""
    info = SiteInfo(domain=domain, fetched_at=time.time())
    if not root:
        return info
    pages: dict[str, _Text] = {}
    try:
        final, page_html = fetch(root)
    except Exception as exc:                            # noqa: BLE001 - site down, no www., ...
        if root.startswith("https://www."):
            try:
                final, page_html = fetch(root.replace("https://www.", "https://", 1))
            except Exception:                           # noqa: BLE001
                log.info("Website %s not reachable: %s", root, exc)
                return info
        else:
            log.info("Website %s not reachable: %s", root, exc)
            return info
    home = _Text()
    home.feed(page_html)
    pages["home"] = home
    wanted: dict[str, str] = {}
    for href, label in home.links:
        url = urljoin(final, href)
        if not url.startswith("http") or not _same_site(url, final) or re.search(r"\.(pdf|jpg|png|zip)$", url, re.I):
            continue
        for kind, pattern in _LINK_KINDS:
            if kind not in wanted and (pattern.search(href) or pattern.search(label or "")):
                wanted[kind] = url
                break
    for kind, url in wanted.items():
        try:
            _, page_html = fetch(url)
        except Exception:                               # noqa: BLE001
            continue
        page = _Text()
        page.feed(page_html)
        pages[kind] = page
    info.ok = True
    texts = {kind: page.text() for kind, page in pages.items()}
    people: dict[str, Person] = {}
    for text in texts.values():
        for person, _ in _people(text):
            key = person.key()
            if key not in people or (person.gender and not people[key].gender):
                people[key] = person
    info.people = [asdict(p) for p in people.values()][:60]
    hr_text = "\n".join(texts.get(k, "") for k in ("ausbildung", "karriere"))
    contact = _hr_contact(hr_text) if hr_text else None
    info.contact = asdict(contact) if contact else None
    for kind in ("ausbildung", "karriere", "home"):
        match = NO_TRAINING.search(texts.get(kind, ""))
        if match:
            start = texts[kind].rfind("\n", 0, match.start()) + 1
            end = texts[kind].find("\n", match.end())
            info.no_training = texts[kind][start:end if end > 0 else None][:160]
            break
    info.names = _name_candidates(pages, raw_name, domain)
    return info


# --------------------------------------------------------------------------
# Cache
# --------------------------------------------------------------------------

class WebsiteResearch:
    """read_site() with a cache per domain (data folder/website_cache.json)."""

    def __init__(self, cache_file: Path | None, fetch: Callable[[str], tuple[str, str]] = _fetch,
                 enabled: bool | None = None):
        self.cache_file = cache_file
        self.fetch = fetch
        self.enabled = os.environ.get("BEWERBUNG_OFFLINE") != "1" if enabled is None else enabled
        self._lock = threading.Lock()
        self._cache: dict[str, dict] = {}
        if cache_file is not None and cache_file.exists():
            try:
                self._cache = json.loads(cache_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self._cache = {}

    def lookup(self, website: str, email: str, raw_name: str = "") -> SiteInfo | None:
        if not self.enabled:
            return None
        root = _site_root(website, email)
        if not root:
            return None
        key = urlparse(root).hostname or ""
        with self._lock:
            cached = self._cache.get(key)
        if cached and time.time() - cached.get("fetched_at", 0) < CACHE_DAYS * 86400:
            try:
                return SiteInfo(**cached)
            except TypeError:
                pass
        info = read_site(website, email, raw_name, fetch=self.fetch)
        with self._lock:
            self._cache[key] = asdict(info)
            if self.cache_file is not None:
                try:
                    self.cache_file.write_text(json.dumps(self._cache, ensure_ascii=False), encoding="utf-8")
                except OSError:
                    pass
        return info
