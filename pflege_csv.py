"""
pflege_csv.py - "Run from CSV": Pflegefachmann applications straight from a
company list.

For each company of the CSV: build the Anschreiben, build the application PDF
(Anschreiben, CV, certificates - 6 pages), create the Gmail draft, attach the
PDF with the existing verified attach code and send it.

* The letter text, page layout, fonts, CV, certificates (base.pdf) and the
  signature are those of Bewerbungs_App.html (Desktop\\bewsystem): the app
  reads the files embedded in that page, nothing is redrawn or invented.
* Company choice is BROAD: every company with a usable e-mail address is
  taken, ordered by priority
      A  job ad for Pflegefachmann
      B  training proven on the website
      C  care facility without proof (nursing home, hospital, clinic,
         ambulatory care, rehab) - they usually train
      D  everything else with an e-mail (assisted living, care flat shares,
         day care, only a secondary address ...)
  Left out are only: no e-mail, obviously no care employer (pharmacy,
  doctor's practice, medical supply store), companies already applied to
  (sent list of the HTML app + this app's history + Gmail "Sent" at send
  time) and duplicates (one application per organisation / e-mail domain,
  the best address of it: bewerbung@, ausbildung@, karriere@, personal@ ...).
* The PDF goes to <Bewerbungen>\\sent_pdfs\\ - a subfolder, so the folder
  watcher never picks it up - and is attached by exactly this path.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from firmensatz import FINDER_COLUMNS, SATZ_COLUMNS

log = logging.getLogger(__name__)

JOB_TITLE = "Pflegefachmann"
SUBJECT = f"Bewerbung um einen Ausbildungsplatz zum {JOB_TITLE} (m/w/d)"
SENDER = ["Amine Haouam", "Cité El Zouhour 1", "12017 Tébessa", "Algerien"]
PARAGRAPHS = [
    "mein Name ist Amine Haouam, ich bin 22 Jahre alt und komme aus Algerien. Hiermit bewerbe ich mich um einen "
    "Ausbildungsplatz zum Pflegefachmann in Ihrer Einrichtung. Besonders interessiert mich an der Pflege, dass man "
    "Menschen in unterschiedlichen Lebenssituationen begleitet, sie individuell unterstützt und gemeinsam im Team "
    "für ihr Wohlbefinden sorgt.",
    "Zurzeit engagiere ich mich ehrenamtlich beim Algerischen Roten Halbmond und unterstütze unter anderem "
    "regelmäßig die Betreuung älterer Menschen in einem Altenheim. Dabei habe ich erste Erfahrungen im Umgang mit "
    "älteren Menschen gesammelt und gelernt, wie wichtig Geduld, Aufmerksamkeit und ein respektvoller Umgang sind. "
    "Besonders schätze ich den persönlichen Kontakt und die Möglichkeit, Menschen durch kleine Gesten und "
    "Unterstützung im Alltag eine Hilfe zu sein. Diese Erfahrungen haben meinen Wunsch bestärkt, beruflich in der "
    "Pflege zu arbeiten.",
    "Ich möchte Teil Ihres Pflegeteams werden, meine Kolleginnen und Kollegen im Arbeitsalltag unterstützen und von "
    "ihren Erfahrungen lernen. Dabei ist es mir wichtig, mich zuverlässig einzubringen und den Bewohnerinnen und "
    "Bewohnern beziehungsweise Patientinnen und Patienten mit Respekt, Einfühlungsvermögen und "
    "Verantwortungsbewusstsein zu begegnen.",
    "Um mich im Pflegealltag sicher verständigen zu können, möchte ich in Deutschland einen C1-Deutschkurs an einer "
    "Hochschule besuchen und insbesondere meine medizinischen und pflegerischen Sprachkenntnisse vertiefen. "
    "Außerdem möchte ich mich beruflich weiterentwickeln, an Fortbildungen und Workshops teilnehmen und mich "
    "langfristig auch in Berufsverbänden wie dem Deutschen Berufsverband für Pflegeberufe (DBfK) engagieren.",
    "Mein ÖSD-Zertifikat B2 habe ich bereits bestanden. Um die Einreise und die erforderlichen Unterlagen kümmere "
    "ich mich selbst.",
    "Da ich derzeit noch in Algerien lebe, würde ich mich sehr freuen, wenn wir uns zunächst in einem Videogespräch "
    "kennenlernen könnten.",
]
ANLAGEN = ["Lebenslauf", "ÖSD-Zertifikat B2", "Bachelorzeugnis", "anabin-Auszug (Universität Guelma, Status H+)",
           "Abiturzeugnis mit Notenübersicht"]
MAX_PDF_BYTES = 20 * 1024 * 1024
PAGES = 6

FREE_MAIL = re.compile(r"^(gmail|googlemail|web|gmx|t-online|yahoo|hotmail|outlook|aol|freenet|arcor|online|"
                       r"icloud|posteo|mail)\.")
EMAIL_RE = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[a-z]{2,}$")
NEVER_TO = re.compile(r"@(?:[\w-]+\.)*arbeitsagentur\.de$")     # the Arbeitsagentur/ZAV: never an application


def usable(address: str) -> bool:
    return bool(EMAIL_RE.match(address)) and not NEVER_TO.search(address)
NOT_CARE = re.compile(r"apotheke|sanitätshaus|sanitaetshaus|arztpraxis|zahnarzt|hausarzt|praxis für|optiker|"
                      r"hörgeräte|physiotherapie", re.I)
CORE_TYPES = re.compile(r"pflegeheim|krankenhaus|klinik|ambulant|pflegedienst|reha|sozialstation|altenheim|"
                        r"seniorenzentrum|stellenanzeige", re.I)
_PREFERRED = ("bewerbung", "ausbildung", "azubi", "karriere", "jobs", "job", "personal", "hr", "recruiting",
              "pflegeschule", "schule")
PRIORITIES = ("A", "B", "C", "D")
PRIORITY_TEXT = {"A": "Stellenanzeige", "B": "bildet aus (belegt)", "C": "passender Betrieb",
                 "D": "sonstige mit E-Mail"}


def domain_key(email: str) -> str:
    """Organisation key: the domain, or the whole address for free-mail."""
    email = email.lower().strip()
    domain = email.split("@", 1)[-1]
    return email if FREE_MAIL.match(domain) else domain


_WRONG_DEPARTMENT = re.compile(r"rettsan|rettung|notfall|fsj|bfd|freiwillig|ehrenamt|spende|presse|datenschutz|"
                               r"buchhaltung|rechnung|einkauf|technik|kita|schule\.de$|noreply|no-reply", re.I)


_GENERIC = re.compile(r"^(info|kontakt|contact|mail|e-?mail|office|service|verwaltung|zentrale|post|hallo|hello|"
                      r"empfang|sekretariat|vertrieb|sales|anfrage|anfragen|team|buero|büro)\d*$", re.I)
_APPLY = re.compile(r"bewerbung|ausbildung|azubi|karriere|career|jobs?\b|^job|personal|^hr\b|recruiting", re.I)


def _apply_address(main: str, emails: list[str]) -> str:
    """A general address (info@, kontakt@ ...) is replaced by the company's
    own application address on the same domain (bewerbung@, jobs@ ...).
    Personal addresses (e.g. the contact person of the ad) are kept."""
    if not _GENERIC.match(main.split("@", 1)[0]):
        return main
    for email in sorted(emails, key=_rank_address):
        if email != main and domain_key(email) == domain_key(main) and _APPLY.search(email.split("@", 1)[0]) \
                and _rank_address(email) < 100:
            return email
    return main


def _rank_address(email: str) -> int:
    local = email.split("@", 1)[0].lower()
    if _WRONG_DEPARTMENT.search(local):
        return 100                     # wrong department: only if nothing else exists
    for index, word in enumerate(_PREFERRED):
        if word in local:
            return index
    return len(_PREFERRED) + (1 if local in ("info", "kontakt", "mail", "office", "verwaltung") else 0)


FREE_TEXT = ("notes", "my_notes", "spricht_dagegen", "pruefen", "passt")


def fix_overflow(header: list[str], fields: list[str], delimiter: str = ";") -> list[str]:
    """A row with more cells than the header (a ";" in a text that was not
    quoted, e.g. notes "Zeitarbeit; same email as: ..."): the extra cells go
    back into the first free-text column, so "status" and the columns after it
    stay where they belong."""
    extra = len(fields) - len(header)
    if extra <= 0:
        return fields
    names = [h.strip().lower() for h in header]
    col = next((names.index(n) for n in FREE_TEXT if n in names), len(names) - 1)
    return fields[:col] + [delimiter.join(fields[col:col + extra + 1])] + fields[col + extra + 1:]


def dict_rows(text: str, delimiter: str) -> list[dict[str, str]]:
    """The rows of a list as dicts (lower-case column names), overflow fixed."""
    rows = [r for r in csv.reader(io.StringIO(text), delimiter=delimiter)]
    if not rows:
        return []
    header = [h.strip().lower() for h in rows[0]]
    result = []
    for fields in rows[1:]:
        if not any(f.strip() for f in fields):
            continue                                # blank line: no row
        fields = fix_overflow(header, fields, delimiter)
        result.append({k: (fields[i].strip() if i < len(fields) else "") for i, k in enumerate(header) if k})
    return result


def read_csv(path: Path) -> list[dict[str, str]]:
    raw = Path(path).read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    header = text.split("\n", 1)[0]
    delimiter = max(";,\t", key=header.count)
    result = dict_rows(text, delimiter)
    if result and "firma" in result[0] and "name" not in result[0]:
        result = [from_job_finder(row) for row in result]
    from firmensatz import merge_online_links, merge_side_file
    result = merge_online_links(merge_side_file(result, Path(path)), Path(path))
    for line, row in enumerate(result):
        row["_line"] = str(line)                    # its row in the file (status after sending)
    best = [row for row in result if row.get("beste_stelle", "").strip().lower() == "ja"]
    if best or Path(path).stem.lower().endswith("_stellen"):
        result = best                               # <list>_stellen.csv: only the best opening per company
    if result and is_finder_row(result[0]):
        mark_status_elsewhere(result, Path(path))
    return result


# Folders of the user's lists (the app adds the folders of its saved lists):
# a status set in any of these lists means "never send" (JobFinder lists).
LIST_FOLDERS: set[Path] = set()
_STATUS_CACHE: dict[tuple[str, float, int], list[tuple[str, str, list[str], str]]] = {}


def _status_rows(path: Path) -> list[tuple[str, str, list[str], str]]:
    """(line, name, addresses, status) of every row of *path* whose status is set."""
    try:
        st = path.stat()
        key = (str(path), st.st_mtime, st.st_size)
        if key in _STATUS_CACHE:
            return _STATUS_CACHE[key]
        text = path.read_bytes().decode("utf-8-sig", errors="replace")
    except OSError:
        return []
    delimiter = max(";,\t", key=text.split("\n", 1)[0].count)
    found = []
    for line, row in enumerate(dict_rows(text, delimiter)):
        status = row.get("status", "")
        if status:
            addresses = [a for a in (_one_address(row.get(k, "")) for k in ("email", "ad_email", "email_bewerbung"))
                         if a]
            found.append((str(line), row.get("name", "") or row.get("firma", ""), addresses, status))
    _STATUS_CACHE[key] = found
    return found


def _one_address(value: str) -> str:
    for part in re.split(r"[\s,;|]+", value or ""):
        part = part.strip().strip(".").lower().removeprefix("mailto:")
        if usable(part):
            return part
    return ""


def mark_status_elsewhere(rows: list[dict[str, str]], path: Path) -> None:
    """Sets row["_status_elsewhere"] ("<file>: <status>") when the same
    company (same address, same domain or same name) has a status in this
    or another of the user's lists.  The sentence files (_firmensaetze) are
    left out: their "status" is the sentence status."""
    path = Path(path).resolve()
    folders = {path.parent} | {Path(f).resolve() for f in LIST_FOLDERS if Path(f).is_dir()}
    by_key: dict[str, str] = {}
    for folder in folders:
        for other in sorted(folder.glob("*.csv")):
            if other.stem.lower().endswith("_firmensaetze"):
                continue
            for _line, name, addresses, status in _status_rows(other):
                label = f"{other.name}: {status}"
                for a in addresses:
                    by_key.setdefault(f"@{a}", label)
                    by_key.setdefault(f"d:{domain_key(a)}", label)
                plain = name_key(name)
                if plain and len(plain.split("|")[0].split()) >= 2:
                    by_key.setdefault(f"n:{plain}", label)
    if not by_key:
        return
    for row in rows:
        if (row.get("status") or "").strip():
            continue                                # its own status: handled in select_companies
        keys = []
        for a in (_one_address(row.get(k, "")) for k in ("email", "ad_email")):
            if a:
                keys += [f"@{a}", f"d:{domain_key(a)}"]
        plain = name_key(row.get("name", ""))
        if plain and len(plain.split("|")[0].split()) >= 2:
            keys.append(f"n:{plain}")
        hit = next((by_key[k] for k in keys if k in by_key), "")
        if hit:
            row["_status_elsewhere"] = hit


def from_job_finder(row: dict[str, str]) -> dict[str, str]:
    """A row of the Ausbildung Job Finder export (German columns) in the
    form of the company lists: every row is a job ad (priority A)."""
    found = re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", " ".join(
        row.get(k, "") for k in ("empfohlene e-mail", "e-mail", "e-mails auf website")))
    emails = list(dict.fromkeys(e.strip(".").lower() for e in found))
    person, position = row.get("ansprechpartner", ""), row.get("position", "")
    place = " ".join(x for x in (row.get("plz", ""), row.get("ort", "")) if x)
    year = re.search(r"20\d\d", row.get("beginn", ""))
    return {
        "name": row.get("firma", ""),
        "email": emails[0] if emails else "",
        "other_emails": " | ".join(emails[1:]),
        "contact": f"{person} ({position})" if person and position else person,
        "address": f"{row.get('straße', '')}, {place}" if row.get("straße") and place else place,
        "ad_title": row.get("stellentitel", "") or row.get("ausbildungsberuf", "") or "Stellenanzeige",
        "ad_url": row.get("link zur stelle", ""),
        "ad_start": year.group(0) if year else "",
        "website": row.get("firmenwebsite", ""),
        "specialty": row.get("fachrichtung", ""),
        "evidence_text": row.get("stellenbeschreibung", ""),
        "type": row.get("ausbildungsberuf", ""),
        **{key: row[key] for key in SATZ_COLUMNS + FINDER_COLUMNS if key in row},
    }


# --------------------------------------------------------------------------
# Company choice
# --------------------------------------------------------------------------

@dataclass
class Company:
    name: str
    email: str
    priority: str
    street: str = ""
    city: str = ""
    anrede: str = "Sehr geehrte Damen und Herren,"
    line2: str = "Personalabteilung"
    beginn: str = "2027"
    kind: str = ""
    score: int = 0
    reason: str = ""            # why this priority
    other_emails: list[str] = field(default_factory=list)
    row_index: int = -1         # position in the original list
    fach: str = ""              # Elektroniker specialty (from the job ad)
    ort: str = ""
    raw_name: str = ""          # the name as it is in the list
    unclear: str = ""           # why the name has to be checked on the website ("" = fine)
    website: str = ""
    contact: str = ""           # contact of the list ("Frau Petra Klein (Heimleitung)")
    ad_start: str = ""          # start date of the job ad ("2027-09-01")
    note: str = ""              # what was changed / found (shown in the results)
    # from the Job Finder (all "" in old lists): see firmensatz.py
    firma_im_satz: str = ""     # "beim Seniorenzentrum St. Anna" (only if valid)
    firmensatz: str = ""
    firmensatz_kurz: str = ""
    satz_status: str = ""       # "ok" / "überspringen: <Grund>" / ""
    sicherheit: str = ""        # hoch / mittel / niedrig
    bildet_aus: str = ""        # ja / nein / unklar
    quelle_url: str = ""
    fakt_original: str = ""
    email_bewerbung: str = ""   # application address found by the finder
    ad_email: str = ""          # address of the job ad
    satz_used: str = ""         # what the letter used: "lang" / "kurz" / "" (neutral)
    satz_note: str = ""         # why the sentence was not used (review)
    ad_title: str = ""          # title of the job ad ({stelle} of job letters)
    konkreter_aspekt: str = ""  # job letters: "..., sondern auch ___." (firmensatz.aspekt_ok)
    aspekt_sicherheit: str = ""
    aspekt_quelle_url: str = ""
    aspekt_quelle: str = ""     # the page the aspect came from (review only, never in the letter)
    aspekt_fakt: str = ""       # the fact behind the aspect (review only)
    # newer JobFinder lists (see select_companies; "" / False in older lists)
    finder_list: bool = False   # the list has the prioritaet column
    passung: int = -1           # 0-100 (-1 = unknown)
    stellenbezeichnung: str = ""    # clean job title with (m/w/d) - {stelle} of job letters
    referenznummer: str = ""    # the company's own Kennziffer
    ba_referenznummer: str = ""
    anrede_fixed: bool = False  # the list's anrede column decides - never the website/name guess
    pruefen: str = ""           # notes for the user (never in the letter)
    spricht_dagegen: str = ""
    alle_stellen: str = ""
    file_row: int = -1          # its data row in the list file (for the status after sending)
    alternativen: str = ""      # other_emails of a JobFinder list: only after a bounce (see next_address)
    notes: str = ""             # the finder's notes (info for the user, never in the letter)
    phone: str = ""             # JobFinder rows without e-mail (post / phone)
    address_text: str = ""

    @property
    def aspekt_auto(self) -> bool:
        """The aspect was built by the finder app from keywords (not by Claude): always check it."""
        return (self.aspekt_fakt or "").strip().lower().startswith("automatisch")

    @property
    def own_addresses(self) -> list[str]:
        """The chosen address plus the company's other addresses on the same
        domain (bewerbung@ / info@ / jobs@ ...): "already sent" is checked for
        all of them, so the company never gets a 2nd application through
        another of its addresses.  Free-mail and foreign domains are left out."""
        key = domain_key(self.email)
        own = [self.email] + [e for e in self.other_emails if domain_key(e) == key and e != self.email][:4]
        return own + [e for e in (self.email_bewerbung, self.ad_email) if e and e not in own]


def _emails_of(row: dict[str, str]) -> list[str]:
    found: list[str] = []
    for value in (row.get("email", ""), row.get("other_emails", ""), row.get("osm_email", ""),
                  row.get("email_bewerbung", ""), row.get("ad_email", "")):
        for part in re.split(r"[\s,;|]+", value):
            part = part.strip().strip(".").lower()
            if part.startswith("mailto:"):
                part = part[7:]
            if usable(part) and part not in found:
                found.append(part)
    return found


def _priority(row: dict[str, str], main_email: bool, core: re.Pattern = CORE_TYPES) -> tuple[str, str]:
    if row.get("ad_url") or row.get("ad_title"):
        return "A", "Stellenanzeige: " + (row.get("ad_title") or "")[:80]
    if (row.get("evidence") or "").lower() == "yes":
        return "B", "Ausbildung auf der Website belegt"
    if main_email and core.pattern and core.search((row.get("type") or "") + " " + (row.get("name") or "")):
        return "C", f"{row.get('type') or 'passender Betrieb'} (bildet meist aus)"
    return "D", (row.get("type") or "sonstige") + ("" if main_email else ", nur Nebenadresse")


FINDER_D = "D - passt schlecht (nicht automatisch senden, Liste für dich)"
STATUS_SET = "Status in der Liste schon gesetzt"
STATUS_ELSEWHERE = "Status in einer anderen Liste gesetzt (gleiche Adresse, Domain oder Name)"
ONLINE = "online bewerben (keine E-Mail-Adresse)"
POST = "per Post oder Telefon (keine E-Mail-Adresse)"
DUPLICATE = "doppelt (gleiche Organisation: gleiche E-Mail-Domain oder gleicher Name - eine Bewerbung)"
NO_TRAINING_LIST = "bildet nicht aus"


def address_line(person: Any, contact: str) -> tuple[str, str]:
    """(anrede, "z. Hd." line); the list contact's role is kept in that line
    ("z. Hd. Frau Petra Klein | Heimleitung")."""
    from firmen import fold, greeting, parse_person
    anrede, line2 = greeting(person)
    listed = parse_person(contact)
    role = (re.search(r"\(([^)]+)\)", contact or "") or [None, ""])[1].strip()
    if person is not None and listed is not None and fold(listed.last) == fold(person.last) and role \
            and role != "Ansprechpartner" and len(line2) + len(role) < 70:
        line2 += f" | {role}"
    return anrede, line2


def name_key(name: str, town: str = "") -> str:
    """Organisation by name: 'Diakoneo gGmbH' == 'DIAKONEO' (same town)."""
    from firmen import LEGAL, fold
    plain = re.sub(rf"(?<!\w){LEGAL}(?!\w)|&\s*Co\.?|\bCo\b", " ", name or "")
    plain = re.sub(r"[^a-z0-9]+", " ", fold(plain)).strip()
    return f"{plain}|{fold(town)}" if plain else ""


def contact_warnings(companies: list["Company"]) -> list[str]:
    """The same contact person at two different organisations (past case:
    'Frau Jahnke') - the list probably mixed something up."""
    from firmen import fold, parse_person, person_from_address
    seen: dict[str, list[str]] = {}
    for c in companies:
        person = parse_person(c.contact)
        from_mail = person_from_address(c.email)
        if from_mail is not None and (from_mail.first or from_mail.initial):
            person = from_mail
        if person is None:
            continue
        key = fold(f"{person.first or person.initial} {person.last}".strip())
        if c.name not in seen.setdefault(key, []):
            seen[key].append(c.name)
    return [f"Gleicher Kontakt '{key.title()}' bei {len(names)} Firmen: {', '.join(names[:4])}"
            for key, names in seen.items() if len(names) > 1]


def is_finder_row(row: dict[str, str]) -> bool:
    """A row of the newer JobFinder lists: its prioritaet/passung columns
    (not the app's own curated file, which adds "prioritaet" + "grund")."""
    return "passung" in row or ("prioritaet" in row and "grund" not in row)


def next_address(company: "Company", bounced: Iterable[str] = ()) -> str:
    """After a bounce (JobFinder lists): the best of other_emails - the one
    with the contact's name, then bewerb/karriere/personal/job, then the rest.
    Never a bounced, an Arbeitsagentur or an invented address ("" = none)."""
    gone = {a.lower() for a in bounced} | {company.email}
    found = [a for a in (_one_address(x) for x in (company.alternativen or "").split()) if a and a not in gone]
    from firmen import fold
    words = [fold(w) for w in re.findall(r"[^\W\d_]{3,}", re.sub(r"\(.*?\)", "", company.contact or ""))
             if w.lower() not in ("herr", "frau", "herrn")]

    def rank(address: str) -> int:
        local = fold(address.split("@", 1)[0])
        if any(w and w in local for w in words):
            return 0
        return 1 if re.search(r"bewerb|karriere|personal|job|career", local) else 2
    return min(found, key=lambda a: (rank(a), found.index(a))) if found else ""


def finder_address(row: dict[str, str]) -> str:
    """JobFinder lists: email (already the best application address), else
    ad_email - never other_emails, never a guessed address ("" = none)."""
    return _one_address(row.get("email", "")) or _one_address(row.get("ad_email", ""))


def finder_anrede(row: dict[str, str], contact: str) -> tuple[str, str]:
    """(anrede, z. Hd. line) from the list's anrede column, exactly - the
    neutral greeting if it is empty.  The first name of the line comes from
    the contact only if the last name is the same."""
    from firmen import fold, parse_person
    from firmensatz import NEUTRAL_ANREDE, anrede_of
    anrede = anrede_of(row.get("anrede", "")) or NEUTRAL_ANREDE
    m = re.match(r"^Sehr geehrte(r Herr| Frau)\s+(.+),$", anrede)
    if not m:
        # a known name without a known gender ("Roland Müller (Geschäftsführung)"): the name, no Herr/Frau
        plain = re.sub(r"\([^)]*\)", "", contact or "")
        plain = " ".join(re.sub(r"^\s*(Herrn?|Frau|Hr\.|Fr\.)\s+", "", plain).split())
        if re.fullmatch(r"(?:Dr\. )?[A-ZÄÖÜ][\w'-]+(?: [A-ZÄÖÜ][\w'.-]+){1,3}", plain) and len(plain) < 45:
            return anrede, f"z. Hd. {plain}"
        return anrede, "Personalabteilung"
    name = m.group(2)
    listed = parse_person(contact)
    if listed is not None and listed.first and fold(listed.last) == fold(name.split()[-1]) and \
            listed.first not in name:
        name = name[: -len(name.split()[-1])] + f"{listed.first} {name.split()[-1]}"
    return anrede, ("z. Hd. Herrn " if "Herr" in m.group(1) else "z. Hd. Frau ") + name


def select_companies(rows: Iterable[dict[str, str]], sent: Iterable[str] = (),
                     row_reasons: dict[int, str] | None = None, core_types: str | None = None,
                     exclude: str | None = None, exclude_ad_title: bool = False,
                     one_per_org: bool = False,
                     prefer_apply_address: bool = False,
                     job_mode: bool = False, allow_d: Iterable[str] = (),
                     post: list[Company] | None = None) -> tuple[list[Company], dict[str, list[str]]]:
    """All companies to write to (priority A-D, best first) and the left-out
    ones by reason (row_reasons: original row position -> reason).
    core_types / exclude: the Bereich's rules (default: Pflege).

    Never misses a company with an e-mail address: only the SAME address is
    merged, and "already applied" means this address got an application.
    one_per_org=True: one application per organisation (e-mail domain)
    instead - branches with own addresses are then merged too.
    JobFinder lists: allow_d = names (name_key) of D rows the user approved;
    *post* collects the companies without e-mail and without an online form
    (letter by post / phone) - never dropped."""
    allowed_d = {name_key(n) for n in allow_d if n}
    row_reasons = {} if row_reasons is None else row_reasons
    one_per_org = True                  # one application per organisation, always (domain and name)
    core = re.compile(core_types, re.I) if core_types is not None else CORE_TYPES
    never = re.compile(exclude, re.I) if exclude else (NOT_CARE if exclude is None else None)
    sent_exact = {s.strip().lower() for s in sent if s and "@" in s}
    sent_keys = sent_exact | ({domain_key(s) for s in sent_exact} if one_per_org else set())
    skipped: dict[str, list[str]] = {}
    best: dict[str, Company] = {}

    def skip(reason: str, row: dict[str, str]) -> None:
        skipped.setdefault(reason, []).append(row.get("name", "?"))
        row_reasons[index] = reason

    from firmen import clean_company_name, resolve_greeting
    from firmensatz import ALREADY_APPLIED, NO_TRAINING as FINDER_NO_TRAINING, is_skip, valid_firma_im_satz
    from website import NO_TRAINING
    by_name: dict[str, str] = {}
    alias: dict[str, str] = {}          # e-mail domain -> organisation
    for index, row in enumerate(rows):
        name = re.sub(r"\s+", " ", row.get("name", "")).strip()
        finder = is_finder_row(row)             # newer JobFinder list (Elektroniker)
        emails = _emails_of(row)
        if finder:
            first = finder_address(row)
            emails = [first] if first else []
            if (row.get("status") or "").strip():
                skip(STATUS_SET, row)           # the user's own status: never send again
                row_reasons[index] = f"{STATUS_SET}: {row['status'].strip()}"
                continue
            if row.get("_status_elsewhere"):
                skip(STATUS_ELSEWHERE, row)
                row_reasons[index] = f"{STATUS_ELSEWHERE}: {row['_status_elsewhere']}"
                continue
            if (row.get("prioritaet") or "").strip().upper() == "D" and name_key(name) not in allowed_d:
                skip(FINDER_D, row)
                row_reasons[index] = "; ".join(x for x in (FINDER_D, row.get("spricht_dagegen", "").strip()) if x)
                continue
            if name and not emails and (row.get("bewerbung_online") or "").strip():
                skip(ONLINE, row)
                row_reasons[index] = f"{ONLINE}: {row['bewerbung_online'].strip()}"
                continue
        no_mail = finder and bool(name) and not emails       # JobFinder: letter by post / phone
        status = row.get("satz_status", "")
        if is_skip(status, "schon beworben"):
            skip(AUSBILDUNG_LEAD if job_mode else ALREADY_APPLIED, row)
            continue
        if not no_mail and (not name or not emails or is_skip(status, "keine e-mail")):
            skip("ohne E-Mail", row)
            continue
        if (row.get("bildet_aus") or "").strip().lower() == "nein":
            skip(FINDER_NO_TRAINING, row)
            continue
        checked = f"{row.get('type', '')} {name}" + (f" {row.get('ad_title', '')}" if exclude_ad_title else "")
        if never is not None and never.search(checked):
            skip("passt nicht zum Beruf", row)
            continue
        main = (row.get("email") or "").lower().strip()
        ranked = sorted(emails, key=_rank_address)
        chosen = "" if no_mail else main if main in emails and _rank_address(main) < 100 else ranked[0]
        if prefer_apply_address and not finder:
            chosen = _apply_address(chosen, emails)
        found = (row.get("email_bewerbung") or "").strip().lower()
        if not finder and found in emails and found != chosen and _rank_address(found) < 100 and \
                (not main or _GENERIC.match(chosen.split("@", 1)[0]) or _rank_address(chosen) >= 100):
            chosen = found                  # the finder's application address instead of info@
        if any(e in sent_keys or (one_per_org and domain_key(e) in sent_keys) for e in emails):
            skip(AUSBILDUNG_LEAD if job_mode else "schon beworben", row)     # the sent list: Ausbildung only
            continue
        said = " ".join(row.get(k, "") for k in ("evidence", "evidence_text", "notes", "my_notes", "status"))
        if NO_TRAINING.search(said):
            skip(NO_TRAINING_LIST, row)
            continue
        priority, why = _priority(row, chosen == main, core)
        passung = int(row["passung"]) if (row.get("passung") or "").strip().isdigit() else -1
        if finder:
            priority = (row.get("prioritaet") or "").strip().upper()
            approved = priority == "D"              # a D row the user approved: sent with the B rows
            priority = priority if priority in ("A", "B", "C") else "B" if approved else "C"
            why = f"JobFinder {'D (von dir freigegeben)' if approved else priority}" + \
                (f", Passung {passung}" if passung >= 0 else "") + (" - Initiativbewerbung" if priority == "C" else "")
        address = re.match(r"^(.+?),\s*(\d{5})\s+(.+)$", row.get("address") or "") or \
            re.match(r"^()(\d{5})\s+(.+)$", (row.get("address") or "").strip())      # only "70173 Stuttgart"
        town = address.group(3) if address else ""
        clean = clean_company_name(name, town)
        official = clean_company_name(row.get("firma_offiziell", ""), town) if row.get("firma_offiziell") else None
        if official is not None and (finder or "anrede" in row):
            from firmen import CleanName
            clean = CleanName(" ".join(row["firma_offiziell"].split()), "")     # the finder's name, as it is
        elif clean.unclear and official is not None and not official.unclear:
            clean = official                # the finder read the real name on the website
        contact = row.get("contact", "")
        if not contact.strip() and re.match(r"^(Frau|Herr)\s+\S", (row.get("ansprechpartner") or "").strip()):
            contact = row["ansprechpartner"].strip()        # fallback only: never overrides a listed contact
        fixed = "anrede" in row                 # the list's anrede column: exactly, never a guessed gender
        anrede, line2 = finder_anrede(row, contact) if fixed else address_line(resolve_greeting(chosen, contact),
                                                                              contact)
        start_year = (row.get("ad_start") or "")[:4]
        company = Company(
            name=clean.name, raw_name=name, unclear=clean.unclear, website=row.get("website", ""),
            contact=contact, ad_start=row.get("ad_start", ""), email=chosen, priority=priority, reason=why, kind=row.get("type", ""),
            street=address.group(1) if address else "", city=f"{address.group(2)} {address.group(3)}" if address else "",
            anrede=anrede, line2=line2, beginn=start_year if start_year.isdigit() and start_year >= "2027" else "2027",
            score=passung if finder and passung >= 0 else
            int(row.get("score") or 0) if (row.get("score") or "").lstrip("-").isdigit() else 0,
            finder_list=finder, passung=passung, anrede_fixed=fixed,
            file_row=int(row["_line"]) if (row.get("_line") or "").isdigit() else index,
            alternativen=" ".join(row.get("other_emails", "").split()) if finder else "",
            other_emails=[e for e in emails if e != chosen], row_index=index, fach=fach_of(row),
            ort=address.group(3) if address else "",
            firma_im_satz=valid_firma_im_satz(row.get("firma_im_satz", ""), town),
            **{key: (row.get(key) or "").strip() for key in ("firmensatz", "firmensatz_kurz", "satz_status",
                                                              "sicherheit", "bildet_aus", "quelle_url",
                                                              "fakt_original", "konkreter_aspekt",
                                                              "aspekt_sicherheit", "aspekt_quelle_url",
                                                              "aspekt_quelle", "aspekt_fakt", "stellenbezeichnung",
                                                              "referenznummer", "ba_referenznummer", "pruefen",
                                                              "spricht_dagegen", "alle_stellen", "notes")},
            ad_title=(row.get("ad_title") or "").strip(),
            email_bewerbung=(row.get("email_bewerbung") or "").strip().lower() if
            (row.get("email_bewerbung") or "").strip().lower() in emails else "",
            ad_email=(row.get("ad_email") or "").strip().lower() if
            (row.get("ad_email") or "").strip().lower() in emails else "")
        from firmensatz import decide
        company.satz_note = decide(company)[1]
        if no_mail:
            company.phone = (row.get("phone") or "").strip()
            company.address_text = " ".join((row.get("address") or "").split())
            skip(POST, row)
            row_reasons[index] = "; ".join(x for x in (POST, company.address_text,
                                                      f"Tel. {company.phone}" if company.phone else "") if x)
            if post is not None:
                post.append(company)
            continue
        domain = domain_key(chosen)
        same_name = name_key(clean.name, town)
        key = alias.get(domain) or (by_name.get(same_name) if same_name else None) or domain
        current = best.get(key)
        if current is None or (company.priority, -company.score, _rank_address(chosen)) < \
                (current.priority, -current.score, _rank_address(current.email)):
            if current is not None:
                skipped.setdefault(DUPLICATE, []).append(current.name)
                row_reasons[current.row_index] = DUPLICATE
            best[key] = company
        else:
            skip(DUPLICATE, row)
        alias.setdefault(domain, key)                   # its domain and name now mean this organisation
        if same_name:
            by_name.setdefault(same_name, key)
    chosen_list = sorted(best.values(), key=lambda c: (c.priority, -c.score, c.name))
    return chosen_list, skipped


def bereich_rules(bereich: Any) -> dict[str, Any]:
    """select_companies() rules of a Bereich (none = the Pflege defaults)."""
    if bereich is None:
        return {}
    return {"core_types": bereich.core_types, "exclude": bereich.exclude,
            "exclude_ad_title": bereich.exclude_ad_title,
            # bewerbung@ instead of info@ - not for Pflege and Gastronomie (kept as they are)
            "prefer_apply_address": getattr(bereich, "key", "") not in ("pflege", "gastronomie"),
            "job_mode": bool(getattr(bereich, "job_mode", False))}


@dataclass
class Curation:
    rows: list[dict[str, str]]
    companies: list[Company]
    row_reasons: dict[int, str]
    gmail_checked: bool = False
    show_fach: bool = False         # Elektroniker: detected specialty as a column

    def counts(self) -> dict[str, int]:
        result = {f"{p} - {PRIORITY_TEXT[p]}": sum(1 for c in self.companies if c.priority == p) for p in PRIORITIES}
        for reason in self.row_reasons.values():
            result[f"ausgelassen: {reason}"] = result.get(f"ausgelassen: {reason}", 0) + 1
        return result


GMAIL_SENT = "schon beworben (laut Gmail 'Gesendet')"
# Job runs: companies applied to for an AUSBILDUNG are good leads, but not now -
# skipped until the user says to apply there for a job (direct employment).
AUSBILDUNG_LEAD = "Job-Lead: schon für eine Ausbildung beworben - später als Job"
JOB_SUBJECT_START = "Bewerbung als"            # job applications (direct employment)


def curate(rows: list[dict[str, str]], sent: Iterable[str] = (), sent_check: Callable[[str], bool] | None = None,
           progress: Callable[[int, int], None] | None = None, stop: Callable[[], bool] | None = None,
           bereich: Any = None, one_per_org: bool = False) -> Curation:
    """Smart curation of a raw company list: the broad choice of
    select_companies, plus (if sent_check is given) a search of Gmail "Sent"
    for every chosen organisation - companies already written to outside the
    app come off the list."""
    row_reasons: dict[int, str] = {}
    companies, _skipped = select_companies(rows, sent, row_reasons, one_per_org=one_per_org,
                                           **bereich_rules(bereich))
    checked = False
    if sent_check is not None:
        kept = []
        for n, company in enumerate(companies, 1):
            if stop and stop():
                kept.extend(companies[n - 1:])
                break
            if progress:
                progress(n, len(companies))
            targets = [domain_key(company.email)]       # one application per organisation
            if any(sent_check(t) for t in targets):
                job = bool(getattr(bereich, "job_mode", False))
                row_reasons[company.row_index] = (GMAIL_SENT if not job or any(
                    sent_check(t, subject=JOB_SUBJECT_START) for t in targets) else AUSBILDUNG_LEAD)
            else:
                kept.append(company)
        else:
            checked = True
        companies = kept
    return Curation(rows, companies, row_reasons, checked,
                    show_fach=bool(bereich is not None and bereich.specialty_mode == "elektro"))


def write_workbook(curation: Curation, target: Path) -> None:
    """Excel file: Auswahl (sorted A-D, chosen address, Anrede ... and all
    original columns), Ausgelassen (every other row with its reason),
    Übersicht."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    original = [k for k in curation.rows[0] if not k.startswith("_")] if curation.rows else []
    book = Workbook()
    chosen = book.active
    chosen.title = "Auswahl"
    fach_col = ["fachrichtung (erkannt)"] if curation.show_fach else []
    chosen.append(["prioritaet", "prioritaet_text", "grund", "gewaehlte_email", "anrede", "empfaengerzeile",
                   "beginn", "firmenname_im_brief", "name_pruefen"] + fach_col + ["firma_im_satz"] + SATZ_HEADER
                  + original)
    fills = {"A": "C6EFCE", "B": "DDEBF7", "C": "FFF2CC", "D": "F2F2F2"}
    for c in curation.companies:
        row = curation.rows[c.row_index] if 0 <= c.row_index < len(curation.rows) else {}
        fach = [c.fach or "neutral (unklar)"] if curation.show_fach else []
        chosen.append([c.priority, PRIORITY_TEXT[c.priority], c.reason, c.email, c.anrede, c.line2, c.beginn,
                       c.name, c.unclear and f"{c.unclear} - wird auf der Website gesucht"]
                      + fach + [c.firma_im_satz] + satz_review(c) + [row.get(k, "") for k in original])
        for cell in chosen[chosen.max_row][:7]:
            cell.fill = PatternFill("solid", fgColor=fills[c.priority])
    left_out = book.create_sheet("Ausgelassen")
    left_out.append(["grund"] + original)
    for index in sorted(curation.row_reasons):
        left_out.append([curation.row_reasons[index]] + [curation.rows[index].get(k, "") for k in original])
    overview = book.create_sheet("Übersicht")
    overview.append(["", "Anzahl"])
    for label, number in curation.counts().items():
        overview.append([label, number])
    overview.append(["Ausgewählt gesamt", len(curation.companies)])
    overview.append(["Liste gesamt", len(curation.rows)])
    overview.append(["Gmail 'Gesendet' geprüft", "ja" if curation.gmail_checked else "nein"])
    for warning in contact_warnings(curation.companies):
        overview.append(["Kontakt prüfen", warning])
    for sheet in (chosen, left_out, overview):
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        sheet.freeze_panes = "A2"
        for i, column in enumerate(sheet.columns, 1):
            width = max(len(str(c.value or "")) for c in list(column)[:200]) + 2
            sheet.column_dimensions[get_column_letter(i)].width = min(45, max(10, width))
    chosen.auto_filter.ref = chosen.dimensions
    left_out.auto_filter.ref = left_out.dimensions
    book.save(target)


def write_curated_csv(curation: Curation, target: Path) -> None:
    """The chosen companies in the original format (+ choice columns) -
    usable again as input for "Run from CSV"."""
    original = [k for k in curation.rows[0] if not k.startswith("_")] if curation.rows else []
    with open(target, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh, delimiter=";")
        own = "prioritaet" in original                  # JobFinder list: its prioritaet column stays
        writer.writerow(original + ([] if own else ["prioritaet"]) + ["grund"])
        for c in curation.companies:
            row = dict(curation.rows[c.row_index])
            row["email"] = c.email                     # the chosen best address
            writer.writerow([row.get(k, "") for k in original] + ([] if own else [c.priority]) + [c.reason])


def write_selection(companies: list[Company], target: Path) -> None:
    """The chosen companies as CSV (for checking in Excel)."""
    with open(target, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh, delimiter=";")
        writer.writerow(["prioritaet", "grund", "name", "email", "strasse", "plz_ort", "anrede", "empfaengerzeile",
                         "typ", "beginn", "weitere_emails", "firma_im_satz"] + SATZ_HEADER)
        for c in companies:
            writer.writerow([c.priority, c.reason, c.name, c.email, c.street, c.city, c.anrede, c.line2, c.kind,
                             c.beginn, " ".join(c.other_emails), c.firma_im_satz] + satz_review(c))


# --------------------------------------------------------------------------
# Files of the HTML app and the PDF
# --------------------------------------------------------------------------

class AssetError(Exception):
    pass


def load_assets(html_path: Path) -> dict[str, Any]:
    """Fonts, base.pdf, Pflege CV, signature and sent list embedded in
    Bewerbungs_App.html (const DATA = {...})."""
    import base64
    try:
        text = Path(html_path).read_text(encoding="utf-8")
    except OSError as exc:
        raise AssetError(f"Bewerbungs_App.html nicht lesbar: {exc}") from exc
    marker = text.find("const DATA=")
    if marker < 0:
        raise AssetError("In Bewerbungs_App.html fehlen die eingebetteten Dateien (const DATA).")
    start = text.index("{", marker)
    end = text.index("};", start) + 1
    data = json.loads(text[start:end])
    try:
        return {"font": base64.b64decode(data["font"]), "bold": base64.b64decode(data["bold"]),
                "base": base64.b64decode(data["base"]), "cv": base64.b64decode(data["cvPflege"]),
                "sig": base64.b64decode(data["sig"]), "sent": list(data.get("sent", []))}
    except KeyError as exc:
        raise AssetError(f"In Bewerbungs_App.html fehlt {exc}.") from exc


class LetterTooLong(Exception):
    pass


_UMLAUT = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue", "ß": "ss",
                         "é": "e", "è": "e", "á": "a", "à": "a"})


def safe_name(name: str) -> str:
    """A clean file-name part: no {placeholders}, umlauts as ae/oe/ue, only
    letters, digits, "-" and single "_" ("FBB Elektroanlagen & Bahnstrom
    GmbH" -> "FBB_Elektroanlagen_Bahnstrom_GmbH")."""
    cleaned = re.sub(r"\{[^}]*\}", " ", name or "").translate(_UMLAUT)
    cleaned = re.sub(r"[^A-Za-z0-9-]+", "_", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned).strip("_-")
    return cleaned[:90].rstrip("_-") or "Firma"


def job_file_word(titel: str) -> str:
    """The job (word) of a file name: "Elektroniker für {fach}" -> "Elektroniker"."""
    word = re.split(r"\s+(?:für|fuer|im|in|der|des)\b|\{", titel or "", maxsplit=1)[0]
    return safe_name(word) if word.strip() else "Elektroniker"


def pdf_path(folder: Path, company: Company, file_word: str = JOB_TITLE, kind: str = "Ausbildung") -> Path:
    """Amine_Haouam_Ausbildung_<Beruf>_<Firma>.pdf (jobs: kind "Bewerbung")."""
    base = folder / f"Amine_Haouam_{kind}_{safe_name(file_word)}_{safe_name(company.name)}.pdf"
    path, n = base, 2
    while path.exists():
        path = base.with_name(f"{base.stem}_{n}.pdf")
        n += 1
    return path


def post_letters(path: Path, bereich: Any, out_dir: Path) -> list[Path]:
    """JobFinder rows without e-mail and without an online form: the
    application PDF for sending by post (to `address`).  Nothing is e-mailed."""
    from bereiche import build_application
    post: list[Company] = []
    select_companies(read_csv(path), (), {}, post=post, **bereich_rules(bereich))
    out_dir.mkdir(parents=True, exist_ok=True)
    made = []
    for company in post:
        target = pdf_path(out_dir, company, job_file_word(bereich.titel), kind="Bewerbung") \
            if getattr(bereich, "job_mode", False) else pdf_path(out_dir, company, bereich.file_word)
        target.write_bytes(build_application(bereich, company))
        made.append(target)
    return made


def mail_body(company: Company) -> str:
    """The e-mail text (bereiche.BODY) for a Pflegefachmann application."""
    from bereiche import BODY, fill, start_text, with_reference
    from firmensatz import kurz_ok
    from firmen import sehr_geehrte
    return with_reference(fill(BODY, {"anrede": sehr_geehrte(company.anrede), "beruf": JOB_TITLE,
                                      "startdatum": start_text(company.beginn, company.ad_start),
                                      "firmensatz_kurz": " ".join(company.firmensatz_kurz.split())
                                      if kurz_ok(company) else ""}), company)


def aspekt_note(company: Company) -> str:
    """Why the finder's konkreter_aspekt is not used ("" = it is used)."""
    from firmensatz import SKIP, aspekt_ok, aspekt_problem, norm_status
    if aspekt_ok(company):
        return ""
    if norm_status(company.satz_status).startswith(SKIP):
        return "JobFinder: " + norm_status(company.satz_status)[len(SKIP):].strip()
    if (company.aspekt_sicherheit or "").strip().lower() == "niedrig":
        return "unsicher (niedrig)"
    return aspekt_problem(" ".join(company.konkreter_aspekt.split()).rstrip(" .;,")) or "leer"


def satz_review(company: Company) -> list[str]:
    """Review columns: used, firmensatz, kurz, quelle_url, sicherheit, fakt_original, reason."""
    from firmensatz import decide
    use, why = decide(company)
    used = company.satz_used if company.satz_used else ("ja" if use else "nein")
    return ["ja" if used in ("ja", "lang") else ("ja (kurz)" if used == "kurz" else "nein"),
            company.firmensatz, company.firmensatz_kurz, company.quelle_url, company.sicherheit,
            company.fakt_original, company.satz_note or why]


SATZ_HEADER = ["firmensatz_verwendet", "firmensatz", "firmensatz_kurz", "quelle_url", "sicherheit",
               "fakt_original", "firmensatz_grund"]


def check_pdf(data: bytes, expected_pages: int = PAGES) -> str | None:
    from pypdf import PdfReader
    if len(data) > MAX_PDF_BYTES:
        return f"PDF zu groß ({len(data) // 1024 // 1024} MB)"
    pages = len(PdfReader(io.BytesIO(data)).pages)
    if pages != expected_pages:
        return f"PDF hat {pages} statt {expected_pages} Seiten"
    return None


# --------------------------------------------------------------------------
# Runner (same step interface as bulk_runner.BulkRunner -> Bulk tab)
# --------------------------------------------------------------------------

from bereiche import fach_of  # noqa: E402

from bulk_runner import (DRY, NO_DRAFT, NOT_READY, PENDING, PROBLEM, SENT, STATE_TEXT,  # noqa: E402
                         BulkItem, StepResult)

ALREADY, INVALID, LEAD = "already", "invalid", "lead"
STATE_TEXT.update({ALREADY: "schon beworben", INVALID: "ungültig", LEAD: "Job-Lead (später)"})


def mark_sent_in_list(path: Path, row_index: int, name: str, value: str, day: str = "") -> str:
    """Writes *value* into the "status" column of one row of the user's list
    (after a real send) and *day* (YYYY-MM-DD) into "status_date" (the column
    is added if the list has none).  Only an EMPTY status of the row with that
    name is filled; every other cell stays as it is (BOM, ";", line ends kept).
    Returns "" or why it was not written (e.g. the file is open in Excel)."""
    import os
    import tempfile
    path = Path(path)
    try:
        raw = path.read_bytes()
        bom = raw.startswith(b"\xef\xbb\xbf")
        text = raw.decode("utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        return f"Liste nicht lesbar ({exc})"
    newline = "\r\n" if "\r\n" in text[:2000] else "\n"
    delimiter = max(";,\t", key=text.split("\n", 1)[0].count)
    rows = list(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter))
    if not rows:
        return "Liste leer"
    header = [h.strip().lower() for h in rows[0]]
    if "status" not in header:
        return "Liste ohne Spalte status"
    data = [i for i in range(1, len(rows)) if rows[i]]     # blank lines are no rows (as in read_csv)
    col = header.index("status")
    if row_index < 0 and "name" in header:                  # by name (the original of a curated copy)
        n = header.index("name")
        same = [i for i in data if len(rows[i]) > n and " ".join(rows[i][n].split()) == " ".join(name.split())]
        if len(same) != 1:
            return "Zeile nicht eindeutig gefunden"
        data, row_index = same, 0
    if not 0 <= row_index < len(data):
        return "Zeile nicht gefunden"
    rows[data[row_index]] = fix_overflow(header, rows[data[row_index]], delimiter)
    row = rows[data[row_index]]
    if "name" in header and " ".join((row[header.index("name")] if len(row) > header.index("name") else "")
                                     .split()) != " ".join((name or "").split()):
        return "Liste wurde inzwischen geändert (Name passt nicht zur Zeile)"
    row.extend([""] * (col + 1 - len(row)))
    if row[col].strip():
        return ""                                   # the user's own status: never changed
    row[col] = value
    if day:
        if "status_date" not in header:
            header.append("status_date")
            rows[0].append("status_date")
        when = header.index("status_date")
        row.extend([""] * (when + 1 - len(row)))
        row[when] = day
    out = io.StringIO()
    csv.writer(out, delimiter=delimiter, lineterminator=newline).writerows(rows)
    try:
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.stem + "_", suffix=".tmp")
        with os.fdopen(fd, "wb") as fh:
            fh.write((b"\xef\xbb\xbf" if bom else b"") + out.getvalue().encode("utf-8"))
        os.replace(tmp, path)
    except OSError as exc:
        try:
            os.unlink(tmp)
        except (OSError, UnboundLocalError):
            pass
        return f"Status nicht in die Liste geschrieben - ist sie in Excel offen? ({exc})"
    return ""


@dataclass
class CsvItem(BulkItem):
    data: Company | None = None


class CsvRunner:
    """Builds and sends one application per step."""

    def __init__(self, gmail, db, settings: dict[str, Any], csv_path: Path, bereich: Any,
                 priorities: Iterable[str] = PRIORITIES, clock: Callable[[], float] = time.time,
                 sent: Iterable[str] = (), fach_overrides: dict[str, str] | None = None,
                 one_per_org: bool = True, research: Any = None, allow_d: Iterable[str] = ()):
        from attachment_manager import AttachmentManager
        self.allow_d = list(allow_d)        # D rows of a JobFinder list the user approved (names)
        self.gmail, self.db, self.settings, self.clock = gmail, db, settings, clock
        self.csv_path, self.bereich, self.sent = Path(csv_path), bereich, list(sent)
        self.fach_overrides = dict(fach_overrides or {})      # e-mail -> specialty ("" = neutral)
        self.one_per_org = True             # always one application per organisation
        self.research = research            # website.WebsiteResearch (None: made in scan())
        self.warnings: list[str] = []
        self._contacts: dict[str, str] = {}  # person -> company (same contact at two companies)
        self.priorities = set(priorities)
        self.manager = AttachmentManager(gmail, db)
        self.items: list[CsvItem] = []
        self.position = 0
        self.assets: dict[str, Any] | None = None
        self.skipped_at_start: dict[str, list[str]] = {}
        self.out_dir: Path | None = None
        self._errors_in_row = 0
        self._drafts_by_address: dict[str, Any] = {}

    # the Bulk tab calls these two at the start
    def scan(self, folder: Path) -> int:
        if not self.bereich.ready:
            from bereiche import is_missing
            missing = [k for k, v in self.bereich.status().items() if is_missing(v)]
            raise AssetError(f"Bereich '{self.bereich.name}' ist noch nicht eingerichtet (fehlt: {', '.join(missing)}) "
                             "- im Tab 'Bereiche' ergänzen.")
        self.out_dir = Path(folder) / "sent_pdfs" / self.bereich.file_word
        self.out_dir.mkdir(parents=True, exist_ok=True)
        companies, self.skipped_at_start = select_companies(
            read_csv(self.csv_path), self.sent, one_per_org=self.one_per_org, allow_d=self.allow_d,
            **bereich_rules(self.bereich))
        for company in companies:
            if company.email in self.fach_overrides:
                company.fach = self.fach_overrides[company.email]
        self.items = [CsvItem(path=Path(c.name), company=c.name, recipient=c.email, data=c)
                      for c in companies if c.priority in self.priorities]
        self.warnings = contact_warnings([item.data for item in self.items])
        for warning in self.warnings:
            log.warning("Liste: %s", warning)
        if self.research is None:
            from website import WebsiteResearch
            root = Path(getattr(self.bereich, "path", "") or ".").resolve().parent.parent
            self.research = WebsiteResearch(root / "website_cache.json" if root.is_dir() else None)
        self.position = 0
        return len(self.items)

    def load_drafts(self, progress=None) -> int:
        """Existing drafts by recipient (a draft left by an interrupted run is
        used again instead of creating a second one)."""
        infos, _ = self.gmail.fetch_all_drafts(max_drafts=20000, progress=progress)
        self._drafts_by_address = {}
        for info in infos:
            for _kind, _name, address in info.recipients:
                if info.subject.startswith(("Bewerbung um", "Bewerbung als")):
                    self._drafts_by_address[address.lower()] = info
        return len(infos)

    # same helpers as BulkRunner
    @property
    def delay_seconds(self) -> float:
        return max(0.0, float(self.settings.get("bulk_delay_seconds", 20)))

    @property
    def daily_limit(self) -> int:
        return max(1, int(self.settings.get("bulk_daily_limit", 400)))

    @property
    def done(self) -> bool:
        return self.position >= len(self.items)

    def counts(self) -> dict[str, int]:
        result = {state: 0 for state in STATE_TEXT}
        for item in self.items:
            result[item.state] += 1
        return result

    def retry_skipped(self) -> int:
        again = [i for i in self.items if i.state in (PROBLEM, NOT_READY, NO_DRAFT)]
        for item in again:
            item.state, item.detail = PENDING, ""
        self.items = [i for i in self.items if i.state != PENDING] + again
        self.position = len(self.items) - len(again)
        return len(again)

    def next_delay(self) -> float:
        base = self.delay_seconds
        return base + random.uniform(0, base * 0.3) if base else 0.0

    def limit_wait(self) -> float:
        now = datetime.fromtimestamp(self.clock(), tz=timezone.utc)
        sent = self.db.sent_times_since((now - timedelta(hours=24)).isoformat(timespec="seconds"))
        if len(sent) < self.daily_limit:
            return 0.0
        oldest = datetime.fromisoformat(sent[len(sent) - self.daily_limit])
        return max(60.0, (oldest + timedelta(hours=24) - now).total_seconds() + 60)

    def sent_last_24h(self) -> int:
        now = datetime.fromtimestamp(self.clock(), tz=timezone.utc)
        return len(self.db.sent_times_since((now - timedelta(hours=24)).isoformat(timespec="seconds")))

    def step(self, dry_run: bool) -> StepResult:
        if self.done:
            return StepResult(None)
        item = self.items[self.position]
        result = self._handle(item, dry_run)
        if not result.retry_same:
            self.position += 1
            item.finished_at = datetime.now().strftime("%H:%M:%S")
        return result

    def _skip(self, item: CsvItem, state: str, detail: str) -> StepResult:
        item.state, item.detail = state, detail
        return StepResult(item)

    def _error_pause(self, item: CsvItem, reason: str, base: float) -> StepResult:
        self._errors_in_row += 1
        if self._errors_in_row > 6:
            self._errors_in_row = 0
            return StepResult(item, retry_same=True, stop_reason=f"{reason} - mehrmals hintereinander.")
        wait = min(base * 2 ** (self._errors_in_row - 1), 900)
        item.detail = f"{reason} - neuer Versuch in {int(wait)} s"
        return StepResult(item, retry_same=True, pause_seconds=wait)

    def _handle(self, item: CsvItem, dry_run: bool) -> StepResult:
        from attachment_manager import SEND_UNKNOWN, AttachError, DuplicateAttachmentError
        from database import STATUS_DRY_RUN, STATUS_FAILED, STATUS_SUCCESS
        from file_scanner import PdfFile, sha256_of_file
        from gmail_client import GmailApiError, GmailAuthError, GmailError, GmailNetworkError
        company = item.data
        from bereiche import LetterTooLong as TooLong, build_application, fill, letter_values, mail_text
        assert company is not None and self.out_dir is not None
        # Bounced addresses ("Address not found"): never again; the next own address instead.
        bounced = self.db.bounced() if hasattr(self.db, "bounced") else set()
        if company.email in bounced and company.finder_list:     # JobFinder: other_emails only after a bounce
            other = next_address(company, bounced)
            if not other:
                return self._skip(item, INVALID, f"Adresse unzustellbar (kam zurück): {company.email}" + (
                    f" - andere Adressen zum Prüfen: {company.alternativen}" if company.alternativen else ""))
            company.note = f"{company.email} kam zurück - jetzt an {other}"
            company.other_emails = [company.email] + [e for e in company.other_emails if e != other]
            company.email = other
            item.recipient = other
        if company.email in bounced:
            other = next((a for a in company.own_addresses if a not in bounced), "")
            if not other:
                return self._skip(item, INVALID, f"Adresse unzustellbar (kam zurück): {company.email}")
            company.note = f"{company.email} kam zurück - jetzt an {other}"
            company.email = other
            item.recipient = other
        # Never twice: this app's history, then Gmail "Sent" (whole organisation).
        # Job runs: an earlier Ausbildung application is a lead for later, not "already applied".
        job = bool(getattr(self.bereich, "job_mode", False))
        lead = f"{AUSBILDUNG_LEAD} - "
        for address in company.own_addresses:
            if address not in bounced and self.db.sent_to_address(address):
                if job and not self.db.sent_to_address(address, JOB_SUBJECT_START):
                    return self._skip(item, LEAD, lead + f"laut Verlauf dieser App ({address})")
                return self._skip(item, ALREADY, f"laut Verlauf dieser App schon gesendet ({address})")
        try:
            for target in ([domain_key(company.email)] if self.one_per_org else company.own_addresses):
                ignore = sorted(a for a in bounced if domain_key(a) == target or a == target)
                if self.gmail.sent_to(target, ignore=ignore):
                    if job and not self.gmail.sent_to(target, ignore=ignore, subject=JOB_SUBJECT_START):
                        return self._skip(item, LEAD, lead + f"in Gmail 'Gesendet' an {target}")
                    return self._skip(item, ALREADY, f"in Gmail 'Gesendet' gibt es schon eine Mail an {target}")
        except GmailAuthError as exc:
            return StepResult(item, retry_same=True, stop_reason=f"Gmail-Anmeldung: {exc}", auth_problem=True)
        except GmailNetworkError as exc:
            return self._error_pause(item, f"Verbindungsproblem ({exc})", base=20)
        except GmailApiError as exc:
            return self._stop_or_skip(item, exc)
        problem = self._prepare(company)
        if problem:
            return self._skip(item, LEAD if problem.startswith("Job-Lead") else
                              ALREADY if problem.startswith("schon beworben") else INVALID, problem)
        item.company = company.name
        # Anschreiben + PDF
        try:
            data = build_application(self.bereich, company)
        except TooLong as exc:
            return self._skip(item, INVALID, str(exc))
        problem = check_pdf(data, expected_pages=self._expected_pages())
        if problem:
            return self._skip(item, INVALID, problem)
        path = (pdf_path(self.out_dir, company, job_file_word(self.bereich.titel), kind="Bewerbung")
                if job else pdf_path(self.out_dir, company, self.bereich.file_word))
        path.write_bytes(data)
        item.path = path
        st = path.stat()
        pdf = PdfFile(path=path, size=st.st_size, mtime=st.st_mtime, sha256=sha256_of_file(path))
        values = letter_values(self.bereich, company)
        subject = fill(self.bereich.mail_subject, values).strip() + values["betreff_zusatz"]
        body = mail_text(self.bereich, company, values)
        item.draft_subject = subject
        satz = ("Firmensatz verwendet" + (" (kurz)" if company.satz_used == "kurz" else "")) if company.satz_used \
            else (f"ohne Firmensatz: {company.satz_note}" if company.satz_status else "")
        if getattr(self.bereich, "job_mode", False):
            satz = "; ".join(x for x in (
                ("konkreter Aspekt verwendet" + (" (AUTOMATISCH - prüfen)" if company.aspekt_auto else "")) if company.satz_used == "aspekt" else
                "ohne konkreten Aspekt" + (f" ({aspekt_note(company) or company.satz_note})"
                                           if company.konkreter_aspekt else ""),
                company.satz_note if company.satz_used == "aspekt" else "") if x)
            company.note = "; ".join(x for x in (company.note, satz) if x)
        elif company.satz_used or company.satz_status:
            company.note = "; ".join(x for x in (company.note, satz) if x)
        if dry_run:
            item.state, item.detail = DRY, (f"PDF erstellt ({path.name}); würde an {company.email} gesendet - "
                                            f"{company.anrede}" + (f" - {company.note}" if company.note else ""))
            return StepResult(item)
        # Draft (or the one an interrupted run left), attach this exact file, send.
        try:
            draft = self._drafts_by_address.get(company.email)
            if draft is None:
                draft = self.gmail.get_draft_info(self.gmail.create_draft(company.email, subject, body))
            plan = self.manager.prepare(pdf, company.name, draft)
            outcome = self.manager.execute(plan, dry_run=False, send=True)
        except DuplicateAttachmentError as exc:
            return self._skip(item, PROBLEM, str(exc))
        except GmailAuthError as exc:
            return StepResult(item, retry_same=True, stop_reason=f"Gmail-Anmeldung: {exc}", auth_problem=True)
        except GmailNetworkError as exc:
            return self._error_pause(item, f"Verbindungsproblem ({exc})", base=20)
        except GmailApiError as exc:
            return self._stop_or_skip(item, exc)
        except (AttachError, GmailError) as exc:
            return self._skip(item, PROBLEM, str(exc))
        self._errors_in_row = 0
        self._drafts_by_address.pop(company.email, None)
        if outcome.status == STATUS_DRY_RUN:
            item.state, item.detail = DRY, outcome.message
            return StepResult(item)
        if outcome.status == STATUS_SUCCESS and outcome.sent:
            item.state, item.detail = SENT, f"an {company.email} ({PRIORITY_TEXT[company.priority]})"
            if company.finder_list:                     # JobFinder list: status "beworben" + status_date
                from datetime import date
                value, day = "beworben", f"{date.today():%Y-%m-%d}"
                problem = mark_sent_in_list(self.csv_path, company.file_row, company.raw_name, value, day)
                original = self.csv_path.with_name(re.sub(r"(_[A-Za-z]+)?_kuratiert$|_stellen$", "",
                                                          self.csv_path.stem, flags=re.I) + self.csv_path.suffix)
                if not problem and original != self.csv_path and original.is_file():
                    problem = mark_sent_in_list(original, -1, company.raw_name, value, day)     # your list too
                if problem:
                    item.detail += f" - {problem}"
                    log.warning("%s: %s", company.name, problem)
            return StepResult(item)
        if outcome.status == STATUS_FAILED:
            return self._error_pause(item, f"nicht angehängt: {outcome.message}", base=20)
        item.state, item.detail = PROBLEM, outcome.message
        if outcome.send_status == SEND_UNKNOWN:
            return StepResult(item, stop_reason="Senden mit unklarem Ergebnis - bitte 'Gesendet' prüfen, dann 'Weiter'.")
        return StepResult(item)

    def _prepare(self, company: Company) -> str:
        """Website check: real name (if the list's name is unclear), the
        person to greet, "we do not train".  Returns why to skip ("" = go)."""
        from firmen import clean_company_name, resolve_greeting
        info = None
        if self.research is not None:
            try:
                info = self.research.lookup(company.website, company.email, company.raw_name or company.name)
            except Exception as exc:                    # noqa: BLE001 - a website must never stop the run
                log.info("Website check failed for %s: %s", company.name, exc)
        notes = []
        if info is not None and info.no_training:
            return f"bildet nicht aus (Website: \"{info.no_training}\")"
        if company.unclear:
            better = next((clean_company_name(n).name for n in (info.names if info else [])
                           if not clean_company_name(n).unclear), "")
            if better:
                notes.append(f"Name von der Website: '{company.raw_name}' -> '{better}'")
                company.name, company.unclear = better, ""
            elif company.unclear.startswith("zusammengeschrieben"):
                notes.append(f"Name getrennt: '{company.raw_name}' -> '{company.name}'")
            else:
                return f"Firmenname unklar ({company.unclear}): '{company.raw_name}' - bitte in der Liste korrigieren"
        person = None if company.anrede_fixed else resolve_greeting(
            company.email, company.contact, info.persons() if info else None, info.contact_person() if info else None)
        if not company.anrede_fixed:                    # the list's anrede column is never overridden
            company.anrede, company.line2 = address_line(person, company.contact)
        if person is not None:
            key = f"{person.first[:1] or person.initial} {person.last}".lower()
            other = self._contacts.get(key)
            if other and other != company.name:
                warning = f"Gleicher Kontakt ({person.last}) wie bei {other} - bitte prüfen"
                notes.append(warning)
                log.warning("%s: %s", company.name, warning)
            self._contacts.setdefault(key, company.name)
        if self.db is not None and hasattr(self.db, "sent_company_names"):
            from firmen import LEGAL
            mine = name_key(company.name)
            distinctive = re.search(rf"(?<!\w){LEGAL}(?!\w)", company.name) or len(mine.split()) >= 3
            if mine and distinctive and mine in {name_key(n) for n in self.db.sent_company_names()}:
                if getattr(self.bereich, "job_mode", False) and mine not in {
                        name_key(n) for n in self.db.sent_company_names(JOB_SUBJECT_START)}:
                    return f"{AUSBILDUNG_LEAD} - gleicher Firmenname '{company.name}' im Verlauf"
                return f"schon beworben (gleicher Firmenname '{company.name}' im Verlauf)"
        company.note = "; ".join(([company.note] if company.note else []) + notes)
        return ""

    def _expected_pages(self) -> int:
        from pypdf import PdfReader
        return len(PdfReader(str(self.bereich.file("basis"))).pages) + 1

    def _stop_or_skip(self, item: CsvItem, exc) -> StepResult:
        text = f"{exc} {getattr(exc, 'reason', '')}".lower()
        if exc.status == 429 or "rate" in text or "quota" in text or "limit" in text:
            return StepResult(item, retry_same=True, stop_reason=f"Gmail-Limit/Kontingent: {exc}")
        return self._skip(item, PROBLEM, str(exc))


def main(argv: list[str] | None = None) -> int:
    """python pflege_csv.py <liste.csv> <Bewerbungs_App.html> [auswahl.csv]
    -> writes the chosen companies (no e-mail is sent)."""
    import sys
    args = argv if argv is not None else sys.argv[1:]
    if len(args) < 2:
        print(main.__doc__)
        return 2
    sent = load_assets(Path(args[1]))["sent"]
    companies, skipped = select_companies(read_csv(Path(args[0])), sent)
    if len(args) > 2:
        write_selection(companies, Path(args[2]))
    counts = {p: sum(1 for c in companies if c.priority == p) for p in PRIORITIES}
    print(f"{len(companies)} Firmen: " + ", ".join(f"{p} {n}" for p, n in counts.items()))
    for reason, names in skipped.items():
        print(f"  ausgelassen - {reason}: {len(names)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
