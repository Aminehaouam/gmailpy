"""
firmensatz.py - The company sentences of the Ausbildung Job Finder
(repo maps): when they may be used in the Anschreiben and the e-mail.

The finder writes these columns into its CSV export (or into a side file
"<list>_firmensaetze.csv"):

    firma_offiziell, firma_im_satz, ansprechpartner, email_bewerbung, ad_email,
    bildet_aus (ja/nein/unklar), berufe_ausbildung, firmensatz, firmensatz_kurz,
    fakt_original, quelle_url, sicherheit (hoch/mittel/niedrig), satz_status

For job lists (Elektroniker Job, direct employment) the finder also writes

    konkreter_aspekt, aspekt_quelle_url, aspekt_sicherheit

konkreter_aspekt completes "... da Sie nicht nur hochwertige Technik anbieten,
sondern auch ___." (see aspekt_ok); the Ausbildung firmensatz is not used there.

A sentence is used ONLY when satz_status is "ok", the sentence passes the
checks below and sicherheit is "hoch" or "mittel".  In every other case the
letter and the e-mail are the neutral ones of today.  Lists without these
columns work exactly as before.
"""

from __future__ import annotations

import csv
import io
import re
from pathlib import Path
from typing import Any

SATZ_COLUMNS = ("firma_offiziell", "firma_im_satz", "ansprechpartner", "email_bewerbung", "ad_email",
                "bildet_aus", "berufe_ausbildung", "firmensatz", "firmensatz_kurz", "fakt_original",
                "quelle_url", "sicherheit", "satz_status", "konkreter_aspekt", "aspekt_quelle_url",
                "aspekt_sicherheit", "aspekt_quelle", "aspekt_fakt", "anrede", "stellenbezeichnung",
                "referenznummer", "ba_referenznummer")
# Columns of the newer JobFinder lists (Elektroniker): which companies, which opening.
# prioritaet A/B/C/D and passung 0-100; status is the USER's column (set = never send).
FINDER_COLUMNS = ("prioritaet", "passung", "alle_stellen", "spricht_dagegen", "pruefen")
PRUEFEN_WORDS = re.compile(r"führerschein|fuehrerschein|anerkennung|zab\b|berufserfahrung|schicht", re.I)
JOB_DEFAULT_AUSBILDUNG = "Auszubildender zum Elektroniker (m/w/d)"
NEUTRAL_ANREDE = "Sehr geehrte Damen und Herren,"
# Only "Sehr geehrte ..." - "Guten Tag <Name>," from the list becomes "Sehr geehrte Damen und Herren," (user's rule)
_ANREDE = re.compile(r"^Sehr geehrte(?:r Herr| Frau)\s+\S.*,$|^Sehr geehrte Damen und Herren,$")
MAX_WORDS, MAX_WORDS_KURZ = 35, 18
SKIP = "überspringen:"
ALREADY_APPLIED = "schon beworben (JobFinder)"
NO_TRAINING = "bildet laut Website nicht aus"
UNSURE = "Firmensatz unsicher, nicht verwendet"
_PREPOSITION = re.compile(r"^(bei|beim|bei der|bei dem|bei den|an der|am|im|in der|in dem|in den)\s+(.+)$")


def norm_status(status: str) -> str:
    return re.sub(r"\s+", " ", (status or "").strip()).lower().replace("ueberspringen", "überspringen")


def is_skip(status: str, what: str) -> bool:
    """satz_status "überspringen: <what> ..."."""
    status = norm_status(status)
    return status.startswith(SKIP) and status[len(SKIP):].strip().startswith(what)


def sentence_problem(text: str, max_words: int) -> str:
    """Why *text* cannot go into a letter ("" = fine)."""
    text = (text or "").strip()
    if not text:
        return "leer"
    if "{" in text or "}" in text:
        return "enthält { oder }"
    if not re.search(r"[.!?]$", text):
        return "endet nicht mit . ! oder ?"
    if len(text.split()) > max_words:
        return f"mehr als {max_words} Wörter"
    return ""


MAX_WORDS_ASPEKT = 22
_ASPEKT_START = re.compile(r"^(sondern|auch|da|weil|dass|und|nicht nur)\b", re.I)


def aspekt_problem(text: str) -> str:
    """Why *text* cannot complete "..., sondern auch ___." ("" = fine)."""
    text = (text or "").strip()
    if not text:
        return "leer"
    if re.search(r"[{}@_<>]|https?:", text):
        return "enthält { } @ _ oder einen Link"
    if re.search(r"[.!?]\s+\S", text):
        return "mehr als ein Satz"
    if _ASPEKT_START.match(text):
        return "beginnt mit sondern/auch/da/weil/dass/und"
    words = len(text.split())
    if words < 3 or words > MAX_WORDS_ASPEKT:
        return f"{words} Wörter (3-{MAX_WORDS_ASPEKT})"
    return ""


def aspekt_ok(company: Any) -> str:
    """The finder's konkreter_aspekt, ready for the letter ("" = leave the
    clause out): no skip status, not "niedrig", passes aspekt_problem."""
    if norm_status(getattr(company, "satz_status", "")).startswith(SKIP):
        return ""
    if (getattr(company, "aspekt_sicherheit", "") or "").strip().lower() == "niedrig":
        return ""
    text = " ".join((getattr(company, "konkreter_aspekt", "") or "").split()).rstrip(" .;,")
    return "" if aspekt_problem(text) else text


_NOT_A_JOB = re.compile(r"ausbildung|azubi|auszubildend|praktik|werkstudent|studium|duales|trainee", re.I)
_GENDER = re.compile(r"\s*[(\[]\s*[mwdfix]\s*(?:[/|,]\s*[mwdfix]\s*)+[)\]]", re.I)
JOB_DEFAULT = "Elektroniker (m/w/d)"


_ALTERNATIVE = re.compile(r"(?<!-)\s*/\s*(?=[A-ZÄÖÜ])|\s+(?:oder|bzw\.?)\s+(?=[A-ZÄÖÜ])")


def one_title(title: str) -> str:
    """One job title, never a list: "Elektriker/Elektromonteur/Elektroinstallateur
    (m/w/d)" -> "Elektriker (m/w/d)", "Monteur für Medientechnik / Technischer
    Allrounder (m/w/d)" -> "Monteur für Medientechnik (m/w/d)".  "Elektroniker/in"
    and "Energie-/Gebäudetechnik" are no lists; a title without a list stays as it is."""
    title = " ".join((title or "").split())
    core = _GENDER.sub(" ", title)
    parts = _ALTERNATIVE.split(core)
    if len(parts) < 2 or not parts[0].strip(" ,-"):
        return title
    return f"{' '.join(parts[0].split()).strip(' ,-')} (m/w/d)"


_GENDER_ANY = re.compile(r"\s*[(\[]\s*(?:[mwdfix]\s*(?:[/|,*]\s*[mwdfix]\s*)+|gn\*?|all genders|divers)\s*[)\]]"
                         r"|\s+[mwd]\s*/\s*[mwd]\s*/\s*[mwd]\b", re.I)


def no_gender(title: str) -> str:
    """The title without "(m/w/d)", "(w/m/d)", "(gn*)", "m/w/d" ... (the user does not want it)."""
    return " ".join(_GENDER_ANY.sub(" ", title or "").split()).strip(" ,-")


def stelle_of(title: str) -> str:
    """{stelle}: the job title of the ad, tidied ("Elektroniker (m/w/d) für
    Gebäudetechnik"), with (m/w/d); the default for no title, an
    Ausbildung/Praktikum ad or a title that is too long."""
    title = " ".join((title or "").split())
    title = re.split(r"\s+[|–—]\s+|\s+-\s+(?=(?:in\s+)?(?:Voll|Teil|unbefristet|befristet|ab sofort))",
                     title)[0]
    title = re.sub(r"[,(\s]+(?:in\s+)?(?:Vollzeit|Teilzeit|unbefristet|befristet|ab sofort)\)?\s*$", "", title,
                   flags=re.I).strip(" ,-")
    if not title or title.lower() == "stellenanzeige" or _NOT_A_JOB.search(title) or len(title) > 70:
        return JOB_DEFAULT
    if _GENDER.search(title):
        return _GENDER.sub(" (m/w/d)", title, count=1).strip()
    return f"{title} (m/w/d)"


def anrede_of(text: str) -> str:
    """The list's anrede column, used exactly as it is ("" = not usable,
    e.g. a typo - then the neutral greeting).  Never a guessed gender."""
    text = " ".join((text or "").split())
    if text and not text.endswith(","):
        text += ","
    return text if _ANREDE.match(text) else ""


def pruefen_hits(text: str) -> list[str]:
    """Words of the pruefen note the user wants to see before sending
    (Führerschein, Anerkennung/ZAB, Berufserfahrung, Schicht)."""
    return list(dict.fromkeys(m.group(0).capitalize() for m in PRUEFEN_WORDS.finditer(text or "")))


def reference_of(company: Any) -> tuple[str, str]:
    """(Betreff suffix, sentence for the e-mail) from the company's own
    Kennziffer, else the BA-Referenznummer.  ("", "") = none."""
    own = " ".join((getattr(company, "referenznummer", "") or "").split())
    ba = " ".join((getattr(company, "ba_referenznummer", "") or "").split())
    if own:
        return f" – Kennziffer {own}", f"Ich beziehe mich auf Ihre Stellenanzeige mit der Kennziffer {own}."
    if ba:
        return f" – Referenznummer {ba}", f"Ich beziehe mich auf Ihre Stellenanzeige mit der Referenznummer {ba}."
    return "", ""


def decide(company: Any) -> tuple[bool, str]:
    """(use the firmensatz?, why not).  Never raises."""
    status = norm_status(getattr(company, "satz_status", ""))
    if not status:
        return False, "Firmensatz noch nicht erstellt"
    if status.startswith(SKIP):
        return False, "JobFinder: " + status[len(SKIP):].strip()
    if status.startswith("später"):
        return False, "JobFinder: " + status                # not written yet - letter without firmensatz
    if status != "ok":
        return False, f"satz_status unbekannt: '{getattr(company, 'satz_status', '')}'"
    problem = sentence_problem(getattr(company, "firmensatz", ""), MAX_WORDS)
    if problem:
        return False, f"Firmensatz ungültig ({problem})"
    sicherheit = (getattr(company, "sicherheit", "") or "").strip().lower()
    if sicherheit == "niedrig":
        return False, UNSURE
    if sicherheit not in ("hoch", "mittel"):
        return False, f"Sicherheit fehlt/unbekannt ('{sicherheit}')"
    return True, ""


def kurz_ok(company: Any) -> bool:
    """The short sentence may be used (only together with a usable firmensatz)."""
    return decide(company)[0] and not sentence_problem(getattr(company, "firmensatz_kurz", ""), MAX_WORDS_KURZ)


def valid_firma_im_satz(text: str, town: str = "") -> str:
    """firma_im_satz cleaned ("beim Seniorenzentrum St. Anna") or "" when it
    may not be used: it must start with a preposition (bei / beim / bei der
    ...), have no "_" or CamelCase and not be only a town."""
    from firmen import LEGAL, fold
    text = re.sub(r"\s+", " ", (text or "").strip())
    if not text or len(text) > 90 or "_" in text or "{" in text or "}" in text or "@" in text:
        return ""
    text = text[:1].lower() + text[1:]
    match = _PREPOSITION.match(text)
    if not match:
        return ""
    rest = match.group(2).strip()
    if re.search(r"[a-zäöüß][A-ZÄÖÜ]|[A-ZÄÖÜ]{3,}[a-zäöüß]", re.sub(rf"(?<!\w){LEGAL}(?!\w)", " ", rest)):
        return ""                                    # CamelCase ("StAnna", "AWOKulmbach")
    words = re.sub(r"^(der|die|das|dem|den)\s+", "", rest, flags=re.I)
    if not re.search(r"[A-Za-zÄÖÜäöüß]{2}", words):
        return ""
    if town and fold(words) in {fold(town), fold(town.split(" ", 1)[-1])}:
        return ""                                    # only the town ("bei Bayreuth")
    return text


# -- side file "<list>_firmensaetze.csv" ------------------------------------------------------

def side_file(csv_path: Path) -> Path | None:
    """<list>_firmensaetze.csv next to the list (also for <list>_<Bereich>_kuratiert.csv)."""
    csv_path = Path(csv_path)
    stems = [csv_path.stem, re.sub(r"(_[A-Za-z]+)?_kuratiert$", "", csv_path.stem, flags=re.I)]
    for stem in dict.fromkeys(stems):
        candidate = csv_path.with_name(f"{stem}_firmensaetze.csv")
        if candidate.is_file():
            return candidate
    return None


def _domain(url: str) -> str:
    host = re.sub(r"^[a-z]+://", "", (url or "").strip().lower()).split("/", 1)[0].split(":", 1)[0]
    return host[4:] if host.startswith("www.") else host


def _name(text: str) -> str:
    from pflege_csv import name_key
    return name_key(text)


def merge_side_file(rows: list[dict[str, str]], csv_path: Path) -> list[dict[str, str]]:
    """When the list has no firmensatz columns but the side file exists, add
    them: matched by website domain, else by normalised name.  The side file's
    "status" is the sentence status (satz_status) - never the user's status."""
    if not rows or any(k in rows[0] for k in ("firmensatz", "satz_status")):
        return rows
    path = side_file(csv_path)
    if path is None:
        return rows
    try:
        text = path.read_bytes().decode("utf-8-sig", errors="replace")
    except OSError:
        return rows
    by_domain: dict[str, dict[str, str]] = {}
    by_name: dict[str, dict[str, str]] = {}
    reader = csv.DictReader(io.StringIO(text), delimiter=";")
    columns = {(k or "").strip().lower() for k in (reader.fieldnames or [])} | {"satz_status"}
    for raw in reader:
        side = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items()}
        side.setdefault("satz_status", side.get("status", ""))
        if _domain(side.get("website", "")):
            by_domain.setdefault(_domain(side["website"]), side)
        if _name(side.get("name", "")):
            by_name.setdefault(_name(side["name"]), side)
    merged = []
    for row in rows:
        side = by_domain.get(_domain(row.get("website", ""))) if _domain(row.get("website", "")) else None
        if side is None:
            side = by_name.get(_name(row.get("name", "")))
        row = dict(row)
        for key in SATZ_COLUMNS:
            if key in columns and not row.get(key):            # only what the side file has (anrede!)
                row[key] = (side or {}).get(key, "")
        merged.append(row)
    return merged


# -- "<list>_stellen.csv": one row per opening (read only - never sent from) -------------------

def stellen_file(csv_path: Path) -> Path | None:
    csv_path = Path(csv_path)
    stems = [csv_path.stem, re.sub(r"(_[A-Za-z]+)?_kuratiert$", "", csv_path.stem, flags=re.I)]
    for stem in dict.fromkeys(stems):
        candidate = csv_path.with_name(f"{stem}_stellen.csv")
        if candidate.is_file():
            return candidate
    return None


def _url(text: str) -> str:
    return re.sub(r"^[a-z]+://(www\.)?", "", (text or "").strip().lower()).rstrip("/")


def merge_online_links(rows: list[dict[str, str]], csv_path: Path) -> list[dict[str, str]]:
    """Adds "bewerbung_online" (the online form of the company's opening)
    from <list>_stellen.csv: the row of the same ad_url, else the first row
    of the same company that has a link."""
    path = stellen_file(csv_path)
    if path is None or not rows:
        return rows
    try:
        text = path.read_bytes().decode("utf-8-sig", errors="replace")
    except OSError:
        return rows
    delimiter = max(";,\t", key=text.split("\n", 1)[0].count)
    by_url: dict[str, str] = {}
    by_name: dict[str, str] = {}
    for raw in csv.DictReader(io.StringIO(text), delimiter=delimiter):
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items()}
        link = row.get("bewerbung_online", "")
        if not link:
            continue
        for key in ("ad_url", "url", "link"):
            if _url(row.get(key, "")):
                by_url.setdefault(_url(row[key]), link)
        name = _name(row.get("name", "") or row.get("firma", ""))
        if name:
            by_name.setdefault(name, link)
    merged = []
    for row in rows:
        link = by_url.get(_url(row.get("ad_url", ""))) if _url(row.get("ad_url", "")) else None
        link = link or by_name.get(_name(row.get("name", "")), "")
        merged.append({**row, "bewerbung_online": row.get("bewerbung_online") or link})
    return merged
