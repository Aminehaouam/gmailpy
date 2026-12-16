"""
bereiche.py - Application areas ("Bereiche"): Pflege, Elektroniker,
Gastronomie ... each with its OWN letter and base files.

Every Bereich lives in the app's data folder:

    <data>\\bereiche\\<key>\\bereich.json     job title, subject, letter text,
                                             Anlagen, company rules
    <data>\\bereiche\\<key>\\basis.pdf        the Bereich's own base file: the whole
                                             application WITHOUT the Anschreiben
                                             (CV, certificates ... in its order)
    <data>\\bereiche\\<key>\\unterschrift.png signature (with transparency)

The Anschreiben is built for each company and inserted at the Bereich's
position (default: page 1).

The app manages these files itself (tab "Bereiche": buttons to replace them,
text fields for the letter).  On first start it imports your files
automatically - from Bewerbungs_App.html or from a "Bewerbungs_Bereiche*.zip"
package - when it finds one on the Desktop, in Desktop\\bewsystem, Downloads
or Documents.  Personal files are never part of the program itself.

The fonts (Carlito, SIL Open Font License) ship with the app in assets\\fonts.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import re
import shutil
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parent
FONT_DIR = APP_DIR / "assets" / "fonts"
SENDER = ["Amine Haouam", "Cité El Zouhour 1", "12017 Tébessa", "Algerien"]
BODY = ("{anrede}\n\nanbei sende ich Ihnen meine Bewerbung um einen Ausbildungsplatz als {beruf} ab {startdatum}. {firmensatz_kurz}\n\n"
        "Über eine Rückmeldung freue ich mich.\n\n"
        "Mit freundlichen Grüßen\nAmine Haouam\n+213 778 690 960")
# Direct employment (Elektroniker Job): own e-mail text, no Ausbildung wording.
JOB_BODY = ("{anrede}\n\ngerne möchte ich mich um eine Stelle als {stelle} {bei_firma} bewerben.\n\n"
            "Im Anhang finden Sie meine vollständigen Bewerbungsunterlagen als PDF-Datei.\n\n"
            "Ich freue mich auf die Möglichkeit, mich Ihnen in einem Online-Vorstellungsgespräch "
            "persönlich vorzustellen.\n\n"
            "Mit freundlichen Grüßen\nAmine Haouam")              # the user's text (1.25.5)


def body_template(bereich: Any) -> str:
    """The e-mail text of a Bereich (BODY, or JOB_BODY for jobs)."""
    return JOB_BODY if getattr(bereich, "job_mode", False) else BODY


def with_reference(body: str, company: Any, sentence: str | None = None) -> str:
    """The Kennziffer / Referenznummer sentence once in the e-mail: at the
    {referenz} placeholder, else at the end of the first paragraph after the
    greeting.  Double spaces of empty placeholders are removed."""
    from firmensatz import reference_of
    sentence = reference_of(company)[1] if sentence is None else sentence
    if "{referenz}" in body:
        body = body.replace("{referenz}", sentence)
    elif sentence and sentence not in body:
        parts = body.split("\n\n")
        if len(parts) > 1:
            parts[1] = parts[1].rstrip() + " " + sentence
            body = "\n\n".join(parts)
    return "\n".join(re.sub(r" {2,}", " ", line).rstrip() for line in body.split("\n"))


def mail_text(bereich: Any, company: Any, values: dict[str, str] | None = None) -> str:
    """The finished e-mail text of one company."""
    values = letter_values(bereich, company) if values is None else values
    # jobs (1.25.3, the user's wish): the first, short e-mail again - the Kennziffer/Referenznummer only in the Betreff
    sentence = "" if getattr(bereich, "job_mode", False) else values.get("referenz", "")
    from firmen import sehr_geehrte
    return with_reference(fill(body_template(bereich), {**values, "anrede": sehr_geehrte(company.anrede)}), company,
                          sentence)


MONTHS = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober",
          "November", "Dezember"]


def start_text(beginn: str, ad_start: str = "") -> str:
    """{startdatum}: "1. September 2027" / "September 2027" from the job ad,
    otherwise the year ("2027")."""
    match = re.match(r"^(20\d\d)-(\d\d)(?:-(\d\d))?", ad_start or "")
    if match and match.group(1) == beginn and 1 <= int(match.group(2)) <= 12:
        month = MONTHS[int(match.group(2)) - 1]
        return f"{int(match.group(3))}. {month} {beginn}" if match.group(3) else f"{month} {beginn}"
    return beginn
FILES = {"basis": "basis.pdf", "unterschrift": "unterschrift.png"}


def is_missing(status_value: str) -> bool:
    return status_value.startswith("fehlt") or status_value == "nicht lesbar"

MIGRATION_MARK = ".elektroniker_v3_ok"
MIGRATION_ERROR = ".elektroniker_v3_fehler.txt"
PREVIOUS_MARK = ".elektroniker_v2_ok"     # 1.8: documents already from Bewerbungs_App_neu.html
NEW_APP = "Bewerbungs_App_neu.html"
CV_FILE = "Lebenslauf_Elektroniker_NEU.pdf"   # the Elektroniker CV; wins over DATA.cvElektro
CV_NOTE = ".lebenslauf_hinweis.txt"


def short_cv_note(note: str) -> str:
    """'Lebenslauf aus C:\\...\\X.pdf verwendet. ACHTUNG: ...' -> 'CV: X.pdf is used ...' (one short line)."""
    note = (note or "").strip()
    if not note:
        return ""
    match = re.search(r"Lebenslauf aus (.+?\.pdf) verwendet", note, re.IGNORECASE)
    if not match:
        return "CV: replaced during the Elektroniker update."
    name = re.split(r"[\\/]", match.group(1))[-1]
    if "unterscheiden sich" in note or "ersetzt" in note:
        return f"CV: {name} is used (it replaces the older CV from the old app)."
    return f"CV: {name} is used."


ELEKTRO_FACH = ["Energie- und Gebäudetechnik", "Betriebstechnik", "Automatisierungstechnik",
                "Automatisierungs- und Systemtechnik", "Geräte und Systeme", "Maschinen und Antriebstechnik",
                "Gebäudesystemintegration", "Gebäude- und Infrastruktursysteme", "Informations- und Systemtechnik"]


@dataclass
class Bereich:
    key: str
    name: str                                  # shown in the app
    file_word: str                             # Amine_Haouam_Ausbildung_<file_word>_<Firma>.pdf
    titel: str                                 # "Pflegefachmann", "Elektroniker für {fach}"
    subject: str = "Bewerbung um einen Ausbildungsplatz zum {titel} (m/w/d) {beginn}"
    mail_subject: str = "Bewerbung um einen Ausbildungsplatz zum {titel} (m/w/d)"
    paragraphs: list[str] = field(default_factory=list)   # after the salutation; may use {fach} {firma} {ort}
    anlagen: list[str] = field(default_factory=list)
    date_prefix: str = ""                      # not used any more (1.21.3: only the date)
    shift: float = 30.0                        # letter layout (as in Bewerbungs_App.html)
    gap: float = 8.0
    subject_size: float = 12.5
    core_types: str = ""                       # regex: companies of this kind get priority C
    exclude: str = ""                          # regex: companies that never fit
    letter_position: int = 1                   # page of the Anschreiben in the PDF (1 = first)
    specialty_mode: str = ""                   # "elektro": letter matches each company's specialty
    exclude_ad_title: bool = False             # exclude rule also looks at the job ad title
    version: int = 1
    anlagen_inline: bool = False               # Anlagen in one line (Elektroniker) instead of a list
    job_mode: bool = False                     # direct employment: {stelle}, {konkreter_aspekt}, job e-mail
    job_version: int = 0                       # 1 = the user's job letter (Dec 2026)
    anlagen_rev: int = 0                       # 2 = Bachelor/anabin only for Job + Pflege (1.20.1)
    folder: str = ""                           # set when loaded

    # -- files ------------------------------------------------------------
    @property
    def path(self) -> Path:
        return Path(self.folder)

    def file(self, kind: str) -> Path:
        return self.path / FILES[kind]

    def status(self) -> dict[str, str]:
        """What is there and what is missing (for the Bereiche tab)."""
        from pypdf import PdfReader
        result = {}
        for kind in FILES:
            path = self.file(kind)
            if not path.exists():
                result[kind] = "fehlt"
            elif kind == "basis":
                try:
                    result[kind] = f"{len(PdfReader(str(path)).pages)} Seiten"
                except Exception:
                    result[kind] = "nicht lesbar"
            else:
                result[kind] = "ok"
        result["text"] = f"{len(self.paragraphs)} Absätze" if self.paragraphs else "fehlt"
        if self.specialty_mode == "elektro" or self.key == "elektroniker":
            if not (self.path / MIGRATION_MARK).exists():
                problem = (self.path / MIGRATION_ERROR)
                result["update"] = "fehlt" + (f" ({problem.read_text(encoding='utf-8')[:120]})" if problem.exists()
                                              else " (Bewerbungs_App_neu.html nicht gefunden)")
            else:
                result["update"] = "ok"
            note = self.path / CV_NOTE
            if note.exists():
                result["lebenslauf"] = note.read_text(encoding="utf-8")[:300]
        return result

    def cv_note(self) -> str:
        """The CV message of the Elektroniker update, short enough for one line ('' = none)."""
        return short_cv_note(self.status().get("lebenslauf", ""))

    @property
    def ready(self) -> bool:
        return not any(is_missing(v) for v in self.status().values())

    def save(self) -> None:
        self.path.mkdir(parents=True, exist_ok=True)
        data = {k: v for k, v in asdict(self).items() if k != "folder"}
        (self.path / "bereich.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def set_file(self, kind: str, source: Path) -> None:
        """Copy a chosen file into the Bereich (PNG/JPG for the signature)."""
        self.path.mkdir(parents=True, exist_ok=True)
        if kind == "unterschrift" and Path(source).suffix.lower() != ".png":
            from PIL import Image
            Image.open(source).convert("RGBA").save(self.file(kind), "PNG")
        else:
            shutil.copyfile(source, self.file(kind))

    def add_pages(self, source: Path) -> int:
        """Append the pages of a PDF (e.g. the anabin printout) to the end of
        the base PDF.  Empty pages are left out; the previous base PDF is kept
        as basis_vorher_<time>.pdf.  Returns the number of pages added."""
        from datetime import datetime as _dt
        from pypdf import PdfReader
        if not self.file("basis").exists():
            raise ValueError("Erst das Basis-PDF wählen")
        reader = PdfReader(str(source))
        keep = [i for i, page in enumerate(reader.pages) if not _blank_page(page)]
        if not keep:
            raise ValueError("Die Datei hat keine Seite mit Inhalt")
        added = _pdf_pages(Path(source).read_bytes(), keep)
        old = self.file("basis").read_bytes()
        (self.path / f"basis_vorher_{_dt.now():%Y%m%d_%H%M%S}.pdf").write_bytes(old)
        self.file("basis").write_bytes(_pdf_join(old, added))
        return len(keep)


def _blank_page(page) -> bool:
    """No text and no images (e.g. the empty 2nd page of a browser printout)."""
    try:
        if (page.extract_text() or "").strip():
            return False
        return not list(page.images)
    except Exception:                                   # unreadable: keep it
        return False


ANLAGEN_REV = 2
ANABIN = "anabin-Auszug (Universität Guelma, Status H+)"
BACHELOR = "Bachelorzeugnis"


def add_bachelor_anlagen(anlagen: list[str], first: bool = False) -> list[str]:
    """Bachelorzeugnis and the anabin printout right after it - each only if
    it is not in the list yet.  The Bachelor goes after the Abitur, or with
    first=True (jobs: highest degree first) before it."""
    result = list(anlagen)
    if not any("bachelor" in a.lower() for a in result):
        abitur = next((i for i, a in enumerate(result) if "abitur" in a.lower()), None)
        where = len(result) if abitur is None else (abitur if first else abitur + 1)
        result.insert(where, BACHELOR)
    if not any("anabin" in a.lower() for a in result):
        after = next(i + 1 for i, a in enumerate(result) if "bachelor" in a.lower())
        result.insert(after, ANABIN)
    return result


def default_bereiche() -> list[Bereich]:
    from pflege_csv import ANLAGEN, CORE_TYPES, NOT_CARE, PARAGRAPHS
    return [
        Bereich("pflege", "Pflegefachmann", "Pflegefachmann", "Pflegefachmann", paragraphs=list(PARAGRAPHS),
                anlagen=list(ANLAGEN), core_types=CORE_TYPES.pattern, exclude=NOT_CARE.pattern),
        elektroniker_v3(),
        elektroniker_job(),
        Bereich("gastronomie", "Gastronomie / Hotel", "Gastronomie",
                "Fachmann für Restaurants und Veranstaltungsgastronomie", paragraphs=[], anlagen=[],
                core_types=r"hotel|restaurant|gasthof|gasthaus|landgasthof|catering|systemgastronomie|brauhaus|"
                           r"wirtshaus|eventlocation|kantine",
                exclude=r"imbiss|lieferdienst|bäckerei|metzgerei"),
    ]


class BereichStore:
    """All Bereiche of the data folder (built-in ones are created on first use)."""

    def __init__(self, root: Path):
        self.root = Path(root) / "bereiche"
        self.root.mkdir(parents=True, exist_ok=True)
        self._adopt_second_elektroniker()
        self._update_elektroniker_text()
        self._add_bachelor_anlagen()
        self._update_job_text()
        for default in default_bereiche():
            target = self.root / default.key / "bereich.json"
            if not target.exists():
                default.folder = str(self.root / default.key)
                default.save()

    def _update_elektroniker_text(self) -> None:
        """Version 3-6 -> 7: the new letter text (the user's, Dec 2026); the old
        bereich.json is kept as bereich_v<n>.json.  Version 3 also gets the
        Anlagen as a list.  Nothing else of the Bereich is changed."""
        info = self.root / "elektroniker" / "bereich.json"
        try:
            data = json.loads(info.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if data.get("version") not in (3, 4, 5, 6):
            return
        backup = info.with_name(f"bereich_v{data.get('version')}.json")
        if not backup.exists():
            shutil.copyfile(info, backup)
        if data.get("version") == 3:
            data["anlagen_inline"] = False
        data["paragraphs"] = list(ELEKTRO_PARAGRAPHS)
        data["version"] = ELEKTRO_VERSION
        info.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info("Elektroniker letter updated to version %s", ELEKTRO_VERSION)

    def _update_job_text(self) -> None:
        """Once: the user's job letter (Dec 2026) for Elektroniker Job, with
        subject "Bewerbung als {stelle}".  The old bereich.json is kept as
        bereich_job_v0.json; base PDF, signature and Anlagen stay."""
        info = self.root / "elektroniker_job" / "bereich.json"
        try:
            data = json.loads(info.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        version = data.get("job_version", 0)
        if version >= JOB_VERSION:
            return
        backup = info.with_name(f"bereich_job_v{version}.json")
        if not backup.exists():
            shutil.copyfile(info, backup)
        if version == 3:                                # 1.25: only the job title, the rest stays
            data.update(paragraphs=[p.replace(JOB_TITLE_V3, "ausgeschriebene Stelle als {stelle} zu sein")
                                    for p in data.get("paragraphs") or []], job_version=JOB_VERSION)
        elif version >= 1:                              # 1.24: the user's new letter (no company aspect)
            data.update(paragraphs=list(JOB_PARAGRAPHS), job_version=JOB_VERSION, **JOB_LAYOUT)
        else:
            data.update(paragraphs=list(JOB_PARAGRAPHS), subject=JOB_SUBJECT, mail_subject=JOB_SUBJECT,
                        job_mode=True, job_version=JOB_VERSION, specialty_mode="", **JOB_LAYOUT)
        info.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info("Elektroniker Job: new letter (version %s)", JOB_VERSION)

    def _add_bachelor_anlagen(self) -> None:
        """Once: Bachelorzeugnis + anabin printout in the Anlagen of Elektroniker
        Job (before the Abitur) and Pflege.  The Elektroniker Ausbildung does
        not list them (1.20.0 added them there by mistake: removed again).
        Removing them by hand later is kept (anlagen_rev)."""
        for info in sorted(self.root.glob("*/bereich.json")):
            try:
                data = json.loads(info.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            key, rev, anlagen = info.parent.name, data.get("anlagen_rev", 0), data.get("anlagen") or []
            if rev >= ANLAGEN_REV:
                continue
            if key == "elektroniker":
                if rev == 1:
                    anlagen = [a for a in anlagen if a not in (BACHELOR, ANABIN)]
            elif key == "elektroniker_job" and anlagen:
                if rev == 1:                    # 1.20.0 put them after the Abitur
                    anlagen = [a for a in anlagen if a not in (BACHELOR, ANABIN)]
                anlagen = add_bachelor_anlagen(anlagen, first=True)
            elif key == "pflege" and anlagen and rev < 1:
                anlagen = add_bachelor_anlagen(anlagen)
            data["anlagen"], data["anlagen_rev"] = anlagen, ANLAGEN_REV
            info.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            log.info("%s: Anlagen %s", key, anlagen)

    def _adopt_second_elektroniker(self) -> None:
        """A second Elektroniker Bereich made by hand (e.g. "Elektroniker 2")
        is renamed to "Elektroniker Job" and moved to its key, keeping its
        base PDF, signature and letter."""
        target = self.root / "elektroniker_job"
        if (target / "bereich.json").exists():
            return
        for folder in sorted(self.root.iterdir()):
            info = folder / "bereich.json"
            if folder.name in ("elektroniker", "elektroniker_job") or not info.exists():
                continue
            try:
                data = json.loads(info.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if "elektroniker" not in str(data.get("name", "")).lower():
                continue
            data.update(key="elektroniker_job", name="Elektroniker Job")
            try:
                folder.rename(target)
                (target / "bereich.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                log.info("Bereich '%s' renamed to 'Elektroniker Job'", folder.name)
            except OSError as exc:
                log.warning("Could not rename Bereich %s: %s", folder.name, exc)
            return

    def all(self) -> list[Bereich]:
        result = []
        for folder in sorted(p for p in self.root.iterdir() if (p / "bereich.json").exists()):
            try:
                data = json.loads((folder / "bereich.json").read_text(encoding="utf-8"))
                known = {f for f in Bereich.__dataclass_fields__}
                bereich = Bereich(**{k: v for k, v in data.items() if k in known})
                bereich.folder = str(folder)
                result.append(bereich)
            except (OSError, ValueError, TypeError) as exc:
                log.warning("Bereich %s not readable: %s", folder.name, exc)
        order = {b.key: i for i, b in enumerate(default_bereiche())}
        return sorted(result, key=lambda b: (order.get(b.key, 99), b.name))

    def get(self, key: str) -> Bereich | None:
        return next((b for b in self.all() if b.key == key), None)

    def create(self, name: str) -> Bereich:
        key = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "bereich"
        word = re.sub(r"[^A-Za-z]", "", name.title()) or "Bewerbung"
        bereich = Bereich(key, name, word, name, folder=str(self.root / key))
        bereich.save()
        return bereich

    # -- automatic import ------------------------------------------------
    def sent_list(self) -> list[str]:
        path = self.root / "bereits_gesendet.txt"
        try:
            return [s.strip() for s in path.read_text(encoding="utf-8").splitlines() if s.strip()]
        except OSError:
            return []

    def import_html(self, html_path: Path) -> list[str]:
        """Take CV, certificates, signature, sent list (and the Elektroniker
        texts) from Bewerbungs_App.html.  Existing files are kept."""
        from pypdf import PdfReader, PdfWriter
        from pflege_csv import load_assets
        text = Path(html_path).read_text(encoding="utf-8")
        start = text.index("{", text.index("const DATA="))
        data = json.loads(text[start:text.index("};", start) + 1])
        assets = load_assets(html_path)
        done: list[str] = []

        def pages(pdf: bytes, indices) -> bytes:
            reader, writer = PdfReader(io.BytesIO(pdf)), PdfWriter()
            for i in indices:
                if i < len(reader.pages):
                    writer.add_page(reader.pages[i])
            out = io.BytesIO()
            writer.write(out)
            return out.getvalue()

        def joined(*parts: bytes) -> bytes:
            writer = PdfWriter()
            for part in parts:
                for page in PdfReader(io.BytesIO(part)).pages:
                    writer.add_page(page)
            out = io.BytesIO()
            writer.write(out)
            return out.getvalue()

        # The page plans of Bewerbungs_App.html: Pflege = CV + base pages 3-6
        # (Anschreiben first); Elektroniker = cover sheet, Anschreiben, CV,
        # base pages 3.. .  Each can be replaced by its own file any time.
        base = assets["base"]
        base_count = len(PdfReader(io.BytesIO(base)).pages)
        cv_elektro = base64.b64decode(data["cvOhne"]) if data.get("cvOhne") else b""
        # Elektroniker documents come only from the one-time update
        # (migrate_elektroniker, Bewerbungs_App_neu.html) - never from here.
        plan = {"pflege": (joined(assets["cv"], pages(base, (3, 4, 5, 6))), 1)}
        del cv_elektro, base_count
        for key, (basis, position) in plan.items():
            bereich = self.get(key)
            if bereich is None:
                continue
            if not bereich.file("basis").exists():
                bereich.letter_position = position
                bereich.save()
            for kind, content in (("basis", basis), ("unterschrift", assets["sig"])):
                if content and not bereich.file(kind).exists():
                    bereich.file(kind).write_bytes(content)
                    done.append(f"{bereich.name}: {kind}")
        sent = sorted(set(self.sent_list()) | {s.lower() for s in assets["sent"]})
        (self.root / "bereits_gesendet.txt").write_text("\n".join(sent) + "\n", encoding="utf-8")
        return done

    def migrate_elektroniker(self, places: list[Path]) -> list[str]:
        """One-time update of the Elektroniker Bereich to the approved
        specialty letter.  Always backs up bereiche\\elektroniker first, then

        * after the 1.8 update (documents already from the new app): replaces
          text and settings, keeps basis.pdf and the signature;
        * otherwise: replaces text, settings, basis.pdf (CV = DATA.cvElektro,
          then base pages 4 and 6-11) and the signature from
          Bewerbungs_App_neu.html.

        Only this folder is touched (never token or credential files).  Until
        it succeeded the Bereich is not ready, so nothing is sent with old
        documents or old text."""
        from datetime import datetime as _dt
        folder = self.root / "elektroniker"
        documents_current = (folder / PREVIOUS_MARK).exists() and (folder / FILES["basis"]).exists() \
            and (folder / FILES["unterschrift"]).exists()
        source = next((pl / NEW_APP for pl in places if (pl / NEW_APP).is_file()), None)
        cv_file = next((pl / CV_FILE for pl in places if (pl / CV_FILE).is_file()), None)
        if source is None and not documents_current:
            return []
        try:
            basis = signature = None
            notes: list[str] = []
            data = _read_data(source) if source is not None else {}
            cv_data = base64.b64decode(data["cvElektro"]) if data.get("cvElektro") else None
            cv = cv_file.read_bytes() if cv_file is not None else cv_data
            if cv_file is not None:
                notes.append(f"Lebenslauf aus {cv_file} verwendet.")
                if cv_data is not None:
                    difference = _pdf_difference(cv, cv_data)
                    if difference:
                        notes.append(f"ACHTUNG: {CV_FILE} und DATA.cvElektro unterscheiden sich ({difference}) - "
                                     "die Datei wird verwendet.")
                pages = _page_count(cv)
                if pages != 1:
                    notes.append(f"Hinweis: {CV_FILE} hat {pages} Seiten (erwartet 1).")
            if source is not None and not documents_current:
                for key in ("base", "sig"):
                    if not data.get(key):
                        raise ValueError(f"{NEW_APP}: DATA.{key} fehlt")
                if cv is None:
                    raise ValueError(f"{NEW_APP}: DATA.cvElektro fehlt und {CV_FILE} nicht gefunden")
                basis = _pdf_join(cv, _pdf_pages(base64.b64decode(data["base"]), (3, 5, 6, 7, 8, 9, 10), need=11))
                signature = base64.b64decode(data["sig"])
            elif cv_file is not None:
                # Documents from the 1.8 update: swap only the CV page(s) for the file.
                from pypdf import PdfReader
                old_cv = _pdf_pages((folder / FILES["basis"]).read_bytes(), [0])
                difference = _pdf_difference(cv, old_cv)
                if difference:
                    notes.append(f"Bisheriger Lebenslauf (aus DATA.cvElektro) ersetzt: {difference}.")
                rest = list(range(1, len(PdfReader(str(folder / FILES["basis"])).pages)))
                basis = _pdf_join(cv, _pdf_pages((folder / FILES["basis"]).read_bytes(), rest))
            if folder.exists():
                shutil.copytree(folder, self.root / f"elektroniker_backup_{_dt.now():%Y%m%d_%H%M%S_%f}")
            folder.mkdir(parents=True, exist_ok=True)
            if basis is not None:
                (folder / FILES["basis"]).write_bytes(basis)
            if signature is not None:
                (folder / FILES["unterschrift"]).write_bytes(signature)
            elektroniker_v3(str(folder)).save()
            if notes:
                (folder / CV_NOTE).write_text(" ".join(notes), encoding="utf-8")
                log.info("Elektroniker: %s", " ".join(notes))
            (folder / MIGRATION_ERROR).unlink(missing_ok=True)
            (folder / MIGRATION_MARK).write_text(f"{source or 'Text-Update (Unterlagen von 1.8)'}\n", encoding="utf-8")
            log.info("Elektroniker Bereich updated (%s)", source or "text only")
            return (["Elektroniker: neues Anschreiben" + ("" if basis is None else ", Lebenslauf und Unterlagen")
                     + " übernommen"] + notes)
        except Exception as exc:
            log.warning("Elektroniker update failed: %s", exc)
            folder.mkdir(parents=True, exist_ok=True)
            (folder / MIGRATION_ERROR).write_text(f"Update fehlgeschlagen: {exc}", encoding="utf-8")
            return []

    def import_zip(self, zip_path: Path) -> list[str]:
        """A "Bewerbungs_Bereiche*.zip" package: bereiche/<key>/basis.pdf,
        unterschrift.png, bereich.json and bereiche/bereits_gesendet.txt.
        A Bereich that already has its base file is not changed."""
        done = []
        allowed = set(FILES.values()) | {"bereich.json"}
        with zipfile.ZipFile(zip_path) as zf:
            members = [m for m in zf.namelist() if not m.endswith("/") and ".." not in Path(m).parts]
            fresh = {Path(m).parts[1] for m in members if len(Path(m).parts) == 3 and Path(m).parts[0] == "bereiche"
                     and not (self.root / Path(m).parts[1] / FILES["basis"]).exists()}
            for member in members:
                parts = Path(member).parts
                if parts == ("bereiche", "bereits_gesendet.txt"):
                    merged = set(self.sent_list()) | {s.strip().lower() for s in
                                                      zf.read(member).decode("utf-8").splitlines() if s.strip()}
                    (self.root / "bereits_gesendet.txt").write_text("\n".join(sorted(merged)) + "\n", encoding="utf-8")
                    done.append("bereits_gesendet.txt")
                    continue
                if len(parts) != 3 or parts[0] != "bereiche" or parts[2] not in allowed or parts[1] not in fresh:
                    continue
                if parts[1] == "elektroniker":       # only from the one-time update
                    continue
                if not re.fullmatch(r"[a-z0-9_]+", parts[1]):
                    continue
                target = self.root / parts[1] / parts[2]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(member))
                done.append(f"{parts[1]}: {parts[2]}")
        return done

    def auto_import(self, places: list[Path] | None = None) -> list[str]:
        """Look for Bewerbungs_App.html / Bewerbungs_Bereiche*.zip in the
        usual places and import what is still missing."""
        home = Path.home()
        places = places or [home / "Desktop" / "bewsystem", home / "Desktop", home / "Downloads",
                            home / "Documents", home / "OneDrive" / "Desktop", home / "OneDrive" / "Desktop" / "bewsystem"]
        done: list[str] = []
        elektro = self.get("elektroniker")
        if elektro is not None and not (elektro.path / MIGRATION_MARK).exists():
            done += self.migrate_elektroniker(places)
        if all(b.ready for b in self.all() if b.key in ("pflege", "elektroniker")):
            return done
        for place in places:
            try:
                candidates = sorted(place.glob("Bewerbungs_Bereiche*.zip")) + sorted(
                    p for p in place.glob("Bewerbungs_App*.html") if p.name != NEW_APP)
            except OSError:
                continue
            for candidate in candidates:
                try:
                    done += self.import_zip(candidate) if candidate.suffix == ".zip" else self.import_html(candidate)
                    log.info("Imported Bereich files from %s", candidate)
                except Exception as exc:
                    log.warning("Could not import %s: %s", candidate, exc)
        return done


# --------------------------------------------------------------------------
# The application PDF of a Bereich
# --------------------------------------------------------------------------

def _read_data(html_path: Path) -> dict[str, Any]:
    text = Path(html_path).read_text(encoding="utf-8")
    start = text.index("{", text.index("const DATA="))
    return json.loads(text[start:text.index("};", start) + 1])


def _pdf_pages(pdf: bytes, indices, need: int = 0) -> bytes:
    from pypdf import PdfReader, PdfWriter
    reader, writer = PdfReader(io.BytesIO(pdf)), PdfWriter()
    if need and len(reader.pages) < need:
        raise ValueError(f"Basis-PDF hat {len(reader.pages)} statt mindestens {need} Seiten")
    for i in indices:
        writer.add_page(reader.pages[i])
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _page_count(pdf: bytes) -> int:
    from pypdf import PdfReader
    return len(PdfReader(io.BytesIO(pdf)).pages)


def _pdf_difference(a: bytes, b: bytes) -> str:
    """'' if both PDFs have the same pages and text, else what differs."""
    from pypdf import PdfReader
    if a == b:
        return ""
    ra, rb = PdfReader(io.BytesIO(a)), PdfReader(io.BytesIO(b))
    if len(ra.pages) != len(rb.pages):
        return f"{len(ra.pages)} statt {len(rb.pages)} Seiten"
    for i, (pa, pb) in enumerate(zip(ra.pages, rb.pages), 1):
        ta, tb = " ".join((pa.extract_text() or "").split()), " ".join((pb.extract_text() or "").split())
        if ta != tb:
            return f"Text auf Seite {i} ist anders"
    return ""


def _pdf_join(*parts: bytes) -> bytes:
    from pypdf import PdfReader, PdfWriter
    writer = PdfWriter()
    for part in parts:
        for page in PdfReader(io.BytesIO(part)).pages:
            writer.add_page(page)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


class LetterTooLong(Exception):
    pass


_REGISTERED = False


def _fonts() -> tuple[str, str]:
    global _REGISTERED
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    if not _REGISTERED:
        pdfmetrics.registerFont(TTFont("Carlito", str(FONT_DIR / "Carlito-Regular.ttf")))
        pdfmetrics.registerFont(TTFont("Carlito-Bold", str(FONT_DIR / "Carlito-Bold.ttf")))
        _REGISTERED = True
    return "Carlito", "Carlito-Bold"


def _wrap(text: str, font: str, size: float, width: float) -> list[str]:
    from reportlab.pdfbase import pdfmetrics
    out, cur = [], ""
    for word in text.replace("Online-", "Online- ").split(" "):
        candidate = (cur + ("" if cur.endswith("Online-") else " ") + word).strip()
        if pdfmetrics.stringWidth(candidate, font, size) <= width:
            cur = candidate
        else:
            out.append(cur)
            cur = word
    out.append(cur)
    return out


def fill(template: str, values: dict[str, str]) -> str:
    if "bei_firma" in values:          # "bei {firma}" -> "beim Seniorenzentrum St. Anna" / "bei der AWO Kulmbach"
        template = re.sub(r"\b([Bb])ei \{firma\}", lambda m: "{Bei_firma}" if m.group(1) == "B" else "{bei_firma}",
                          template)
        values = {**values, "Bei_firma": values["bei_firma"][:1].upper() + values["bei_firma"][1:]}
    for key in OPTIONAL:               # no company sentence: the placeholder goes, with the space before it
        if "{" + key + "}" in template and not (values.get(key) or "").strip():
            template = re.sub(r"[ \t]*\{" + key + r"\}", "", template)
    return re.sub(r"\{(\w+)\}", lambda m: values.get(m.group(1), m.group(0)), template)


OPTIONAL = ("firmensatz_kurz", "firmensatz", "firma_im_satz")


def drop_aspekt(paragraph: str) -> str:
    """No {konkreter_aspekt} from the finder: the clause with it goes
    ("..., da Sie nicht nur hochwertige Technik anbieten, sondern auch {x}."
    -> "... einsetzen.")."""
    if "{konkreter_aspekt}" not in paragraph:
        return paragraph
    cut = re.sub(r",\s*(?:da|weil)\s[^.!?]*\{konkreter_aspekt\}", "", paragraph)
    if "{konkreter_aspekt}" in cut:                     # other wording: from the last comma before it
        cut = re.sub(r",[^,.!?]*\{konkreter_aspekt\}", "", cut)
    return cut.replace("{konkreter_aspekt}", "")


def aspekt_sentence(bereich: Any, company: Any) -> str:
    """The finished sentence with {konkreter_aspekt} (or the fallback without
    it), as the letter will have it - for checking before sending."""
    template = next((p for p in bereich.paragraphs if "{konkreter_aspekt}" in p), "")
    if not template:
        return ""
    values = letter_values(bereich, company)
    if "konkreter Aspekt passt nicht" in (getattr(company, "satz_note", "") or ""):
        values["konkreter_aspekt"] = ""                 # the page was too full: built without it
    text = " ".join(fill(template if values["konkreter_aspekt"] else drop_aspekt(template), values).split())
    sentences = re.split(r"(?<=[.!?])\s+(?=[A-ZÄÖÜ])", text)
    marker = values["konkreter_aspekt"] or None
    return next((x for x in sentences if marker and marker in x), sentences[-1] if sentences else "")


def letter_paragraphs(bereich: Bereich, company: Any, values: dict[str, str], satz: str = "") -> list[str]:
    """The filled paragraphs of the Anschreiben.  firma_im_satz (if valid)
    replaces "in Ihrer Einrichtung"; *satz* (the finder's firmensatz) becomes
    its own paragraph right after the opening one and replaces the generic
    company paragraph of the Elektroniker letter ("Bei Ihnen spricht mich
    besonders an, dass Sie {dass_sie} ...")."""
    paragraphs = list(bereich.paragraphs)
    if getattr(bereich, "job_mode", False) and not (values.get("konkreter_aspekt") or "").strip():
        paragraphs = [drop_aspekt(p) for p in paragraphs]
    im_satz = (getattr(company, "firma_im_satz", "") or "").strip()
    if im_satz:
        paragraphs = [p.replace("in Ihrer Einrichtung", im_satz) for p in paragraphs]
    satz = " ".join((satz or "").split())
    filled = [" ".join(fill(p, values).split()) for p in paragraphs]
    if not satz or not filled:
        return filled
    generic = next((i for i, p in enumerate(paragraphs) if i > 0 and "{dass_sie}" in p), None)
    if generic is None:
        filled.insert(1, satz)                       # Pflege: own paragraph after the opening one
        return filled
    follow = " " + fill(ELEKTRO_SATZ_FOLLOW, values) if "{moeglichkeit}" in paragraphs[generic] else ""
    del filled[generic]
    filled.insert(1, satz + follow)                  # Elektroniker: instead of "dass Sie {dass_sie}"
    return filled


def letter_values(bereich: Bereich, company: Any) -> dict[str, str]:
    """Placeholders for letter, subject and e-mail of one company."""
    from firmen import bei_firma
    values = {"firma": company.name, "bei_firma": bei_firma(company.name), "beginn": company.beginn,
              "startdatum": start_text(company.beginn, getattr(company, "ad_start", "")),
              "ort": getattr(company, "ort", "") or company.city.split(" ", 1)[-1]}
    values["firma_im_satz"] = (getattr(company, "firma_im_satz", "") or "").strip()
    if values["firma_im_satz"]:
        values["bei_firma"] = values["firma_im_satz"]              # the finder's "beim Seniorenzentrum ..."
    from firmensatz import kurz_ok
    values["firmensatz_kurz"] = " ".join(company.firmensatz_kurz.split()) if kurz_ok(company) else ""
    if bereich.specialty_mode == "elektro":
        values.update(elektro_values(getattr(company, "fach", "") or NEUTRAL))
    else:
        values["fach"] = getattr(company, "fach", "") or ""
        values["titel"] = fill(bereich.titel, values)
    values["beruf"] = values["titel"]
    from firmensatz import reference_of
    initiative = getattr(company, "finder_list", False) and getattr(company, "priority", "") == "C"
    values["betreff_zusatz"], values["referenz"] = ("", "") if initiative else reference_of(company)
    if getattr(bereich, "job_mode", False):
        from firmensatz import JOB_DEFAULT, aspekt_ok, no_gender, one_title, stelle_of
        title = " ".join((getattr(company, "stellenbezeichnung", "") or "").split())
        if initiative:
            values["stelle"] = JOB_DEFAULT                          # C: initiative application, no opening
        elif title or getattr(company, "finder_list", False):
            values["stelle"] = title or JOB_DEFAULT                 # the finder's clean title, as it is
        else:
            values["stelle"] = stelle_of(getattr(company, "ad_title", ""))
        values["stelle"] = no_gender(one_title(values["stelle"])) or "Elektroniker"   # one title, no (m/w/d)
        values["konkreter_aspekt"] = aspekt_ok(company) if uses_aspekt(bereich) else ""
    return values


def uses_aspekt(bereich: Any) -> bool:
    """Job letters: only a text with {konkreter_aspekt} uses the finder's aspect."""
    return any("{konkreter_aspekt}" in p for p in getattr(bereich, "paragraphs", []))


def build_application(bereich: Bereich, company: Any, today: date | None = None) -> bytes:
    """The Bereich's base file with the Anschreiben inserted at its position
    (letter layout of Bewerbungs_App.html).  With a usable firmensatz (see
    firmensatz.py) it is added as its own paragraph; if the letter then does
    not fit on its page, the short sentence is tried, then the neutral
    letter (noted in company.satz_note).  Raises LetterTooLong if even the
    neutral letter does not fit."""
    from firmensatz import decide, kurz_ok
    if getattr(bereich, "job_mode", False):
        return _build_job_application(bereich, company, today)
    use, why = decide(company)
    tries = [("lang", company.firmensatz)] if use else []
    if use and kurz_ok(company):
        tries.append(("kurz", company.firmensatz_kurz))
    tries.append(("", ""))
    for n, (kind, satz) in enumerate(tries):
        try:
            data = _build_application(bereich, company, today, satz)
        except LetterTooLong:
            if n == len(tries) - 1:
                raise
            continue
        note = why if not use else ("" if kind == "lang" else
                                    "Firmensatz zu lang für die Seite - Kurzsatz verwendet" if kind == "kurz" else
                                    "Firmensatz passt nicht auf die Seite - neutraler Brief")
        for attr, value in (("satz_used", kind), ("satz_note", note)):
            try:
                setattr(company, attr, value)
            except AttributeError:
                pass
        return data
    raise LetterTooLong("Anschreiben passt nicht auf eine Seite")


def _build_job_application(bereich: Bereich, company: Any, today: date | None) -> bytes:
    """Job letter ({konkreter_aspekt} instead of the firmensatz).  Anlagen as a
    list of dashes; only if the page is too full: Anlagen in one line, then
    without the aspect clause (noted in company.satz_note)."""
    from firmensatz import aspekt_ok
    has = bool(aspekt_ok(company)) and uses_aspekt(bereich)
    tries = [(True, False), (True, True)] if has else []
    tries += [(False, False), (False, True)]
    for n, (aspekt, inline) in enumerate(tries):
        try:
            data = _build_application(bereich, company, today, "", inline=inline, aspekt=aspekt)
        except LetterTooLong:
            if n == len(tries) - 1:
                raise
            continue
        note = "; ".join(x for x in (
            "Anlagen in einer Zeile (Platz)" if inline else "",
            "konkreter Aspekt passt nicht auf die Seite" if has and not aspekt else "") if x)
        for attr, value in (("satz_used", "aspekt" if aspekt else ""), ("satz_note", note)):
            try:
                setattr(company, attr, value)
            except AttributeError:
                pass
        return data
    raise LetterTooLong("Anschreiben passt nicht auf eine Seite")


def _build_application(bereich: Bereich, company: Any, today: date | None, satz: str,
                       inline: bool | None = None, aspekt: bool = True) -> bytes:
    from pypdf import PdfReader, PdfWriter
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfgen import canvas
    regular, bold = _fonts()
    values = letter_values(bereich, company)
    if not aspekt:
        values["konkreter_aspekt"] = ""
    inline = bereich.anlagen_inline if inline is None else inline
    width, height, left, right, shift = 595.3, 841.9, 85.08, 510.3, bereich.shift
    buffer = io.BytesIO()
    page = canvas.Canvas(buffer, pagesize=(width, height))

    def line(x, top, text, font=regular, size=11.0, align_right=False):
        y = height - (top - shift + 11.52)
        page.setFont(font, size)
        page.drawString(right - pdfmetrics.stringWidth(text, font, size) if align_right else x, y, text)

    for i, text in enumerate(SENDER):
        line(0, 70.07 + 13.44 * i, text, align_right=True)
    recipient = _wrap(company.name, regular, 11, right - left) + [company.line2, company.street, company.city]
    recipient = [t for t in recipient if t.strip()]
    if len(recipient) > 5:
        raise LetterTooLong("Empfängerblock zu lang")
    for i, text in enumerate(recipient):
        line(left, 137.15 + 13.44 * i, text)
    date_top = 190.9
    if bereich.specialty_mode == "elektro" and len(recipient) > 4:
        date_top += 13.44                    # long name: date below the address block, not beside it
    # only the date - never "Tébessa, " before it (the user's wish, 1.21.3; date_prefix is ignored)
    line(0, date_top, (today or date.today()).strftime("%d.%m.%Y"), align_right=True)
    y = 238.77
    for text in _wrap(fill(bereich.subject, values).strip() + values.get("betreff_zusatz", ""), bold,
                      bereich.subject_size, right - left):
        line(left, y + 2.25, text, bold, bereich.subject_size)
        y += 17.04
    top = y + (293.63 - 238.77 - 2 * 17.04)
    from firmen import sehr_geehrte
    line(left, top, sehr_geehrte(company.anrede))
    y = top + 22
    for paragraph in letter_paragraphs(bereich, company, values, satz):
        for text in _wrap(paragraph, regular, 11, right - left + 0.5):
            line(left, y, text)
            y += 12
        y += bereich.gap
    y -= bereich.gap
    line(left, y + 20.04, "Mit freundlichen Grüßen")
    signature = bereich.file("unterschrift")
    page.drawImage(ImageReader(str(signature)), left + 7.53, height - (y - shift + 20.04 + 14 + 29.1) + 5.56,
                   86.7, 29.1, mask="auto")
    end = y + 20.04 + 14 + 29.1
    if bereich.anlagen:
        end += 10
        line(left, end, "Anlagen", bold)
        items = (_wrap(", ".join(bereich.anlagen), regular, 11, right - left) if inline
                 else [f"– {item}" for item in bereich.anlagen])
        for item in items:
            end += 13
            line(left, end, item)
        end += 12
    if end - shift > height - 30:
        raise LetterTooLong("Anschreiben passt nicht auf eine Seite")
    page.save()
    writer = PdfWriter()
    base_pages = list(PdfReader(str(bereich.file("basis"))).pages)
    position = max(1, min(int(bereich.letter_position or 1), len(base_pages) + 1))
    for page_ in base_pages[:position - 1]:
        writer.add_page(page_)
    writer.add_page(PdfReader(io.BytesIO(buffer.getvalue())).pages[0])        # the Anschreiben
    for page_ in base_pages[position - 1:]:
        writer.add_page(page_)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


# --------------------------------------------------------------------------
# Elektroniker: specialty groups and their sentences
# --------------------------------------------------------------------------

NEUTRAL = ""          # specialty unclear -> neutral letter, titel "Elektroniker"

ELEKTRO_GROUPS: dict[str, dict[str, Any]] = {
    "GEB": {"faecher": ["Energie- und Gebäudetechnik", "Gebäudesystemintegration", "Gebäude- und Infrastruktursysteme"],
            "dass_sie": "elektrische Installationen in Gebäuden planen und ausführen",
            "moeglichkeit": "praktische Einblicke in die Gebäudetechnik zu gewinnen",
            "tun": "Installationen in Gebäuden auszuführen und zu prüfen",
            "warum": "warum ein Fehler entsteht"},
    "BT": {"faecher": ["Betriebstechnik"],
           "dass_sie": "elektrische Anlagen in Betrieben betreuen und instand halten",
           "moeglichkeit": "zu lernen, wie Anlagen zuverlässig laufen und Störungen behoben werden",
           "tun": "elektrische Anlagen in Betrieben zu warten und instand zu setzen",
           "warum": "warum eine Störung entsteht"},
    "AUTO": {"faecher": ["Automatisierungstechnik", "Automatisierungs- und Systemtechnik"],
             "dass_sie": "Steuerungen und automatisierte Abläufe aufbauen und in Betrieb nehmen",
             "moeglichkeit": "praktische Einblicke in die Steuerungs- und Automatisierungstechnik zu gewinnen",
             "tun": "Steuerungen aufzubauen und in Betrieb zu nehmen",
             "warum": "warum ein Ablauf nicht wie geplant funktioniert"},
    "MA": {"faecher": ["Maschinen und Antriebstechnik"],
           "dass_sie": "Motoren und Antriebe montieren, prüfen und instand setzen",
           "moeglichkeit": "praktische Einblicke in die Antriebstechnik zu gewinnen",
           "tun": "Motoren und Antriebe zu montieren und zu prüfen",
           "warum": "warum eine Maschine ausfällt"},
    "GER": {"faecher": ["Geräte und Systeme", "Informations- und Systemtechnik"],
            "dass_sie": "Geräte und Baugruppen fertigen und prüfen",
            "moeglichkeit": "zu lernen, wie elektronische Geräte aufgebaut und geprüft werden",
            "tun": "Geräte und Baugruppen zu fertigen und zu prüfen",
            "warum": "warum in einer Schaltung ein Fehler auftritt"},
    "NEUTRAL": {"faecher": [],
                "dass_sie": "elektrische Anlagen und Systeme praktisch umsetzen",
                "moeglichkeit": "praktische Einblicke in den Beruf zu gewinnen",
                "tun": "elektrische Anlagen zu installieren und zu prüfen",
                "warum": "warum ein Fehler entsteht"},
}
TEXT_KEYS = ("dass_sie", "moeglichkeit", "tun", "warum")

# Most specific patterns first; a match is removed before the next pattern
# is tried ("Automatisierungs- und Systemtechnik" must not also count as
# "Automatisierungstechnik").
_FACH_PATTERNS = [
    ("Automatisierungs- und Systemtechnik", r"automatisierungs\W*(?:und|&)\W*systemtechnik"),
    ("Informations- und Systemtechnik", r"informations\W*(?:und|&)\W*systemtechnik"),
    ("Gebäude- und Infrastruktursysteme", r"geb(?:ä|ae)ude\W*(?:und|&)\W*infrastruktursysteme|infrastruktursysteme"),
    ("Gebäudesystemintegration", r"geb(?:ä|ae)udesystemintegration"),
    ("Energie- und Gebäudetechnik", r"energie\W*(?:und|&)\W*geb(?:ä|ae)udetechnik|geb(?:ä|ae)udetechnik"),
    ("Maschinen und Antriebstechnik", r"maschinen\W*(?:und|&)\W*antriebstechnik|antriebstechnik"),
    ("Geräte und Systeme", r"ger(?:ä|ae)te\W*(?:und|&)\W*systeme"),
    ("Automatisierungstechnik", r"automatisierungstechnik"),
    ("Betriebstechnik", r"betriebstechnik"),
]


def detect_fach(*texts: str) -> str:
    """The one Elektroniker specialty named in the texts, or NEUTRAL ("")
    when none or several different ones are named.  Never guesses."""
    text = " ".join(t or "" for t in texts).lower()
    found: set[str] = set()
    for fach, pattern in _FACH_PATTERNS:
        if re.search(pattern, text):
            found.add(fach)
            text = re.sub(pattern, " ", text)
    return found.pop() if len(found) == 1 else NEUTRAL


def fach_of(row: dict[str, str]) -> str:
    """Specialty of a company row from what describes the TRAINING: job ad
    title, the evidence text (website / ad about the Ausbildung) and specialty
    columns.  Company name and type are not used (they describe the
    business).  Several different specialties -> NEUTRAL."""
    return detect_fach(row.get("ad_title", ""), row.get("evidence_text", ""), row.get("fachrichtung", ""),
                       row.get("specialty", ""))


def group_of(fach: str) -> str:
    return next((g for g, data in ELEKTRO_GROUPS.items() if fach in data["faecher"]), "NEUTRAL")


def elektro_values(fach: str) -> dict[str, str]:
    """titel / dass_sie / moeglichkeit / tun / warum (NEUTRAL if unknown)."""
    if fach not in ELEKTRO_FACH:
        fach = NEUTRAL
    data = ELEKTRO_GROUPS[group_of(fach)]
    return {"titel": f"Elektroniker für {fach}" if fach else "Elektroniker", "fach": fach,
            **{key: data[key] for key in TEXT_KEYS}}


ELEKTRO_PARAGRAPHS = [
    "mein Name ist Amine Haouam, ich bin 22 Jahre alt und wohne in Algerien. Hiermit bewerbe ich mich um "
    "einen Ausbildungsplatz zum {titel} {firma_im_satz}.",
    "Meine Begeisterung für elektrische Systeme begann im Abitur mit der Fachrichtung Elektrotechnik. Als ich selbst "
    "Schaltungen aufbaute, wollte ich genau verstehen, wie sie funktionieren, und habe gemerkt, dass schon kleine "
    "Details entscheidend sind.",
    "In meinen Praktika bei SONELGAZ, COSIDER und am Ausbildungszentrum Oumeddour Abd Elhak wurde mir klar, dass "
    "dieser Beruf der richtige für mich ist. Besonders gern habe ich nachvollzogen, wie Fehler gefunden und behoben "
    "werden. Dass mein Einsatz und meine Disziplin dabei anerkannt wurden, hat mich zusätzlich bestärkt, und die "
    "Zusammenarbeit im Team hat mir viel Freude gemacht.",
    "In der Ausbildung möchte ich lernen, wie Ihr Team arbeitet, und von Ihren erfahrenen Kolleginnen und Kollegen "
    "so viel wie möglich mitnehmen. Mein Ziel ist, nach der Ausbildung bei Ihnen zu bleiben und selbst Verantwortung "
    "zu übernehmen.",
    "Mit dem ÖSD-Zertifikat B2 habe ich die sprachliche Grundlage geschaffen. Darauf möchte ich in Deutschland mit "
    "einem C1-Kurs an einer Hochschule aufbauen, besonders in der technischen Fachsprache. Ich lerne gern dazu und "
    "möchte neben der Ausbildung auch an Kursen und Weiterbildungen teilnehmen, zum Beispiel bei der IHK oder der "
    "Innung. Ich möchte, dass sich mein Team bald auf mich verlassen kann.",
    "Um Visum, Unterlagen und Wohnung kümmere ich mich selbst. Vielen Dank für die Berücksichtigung meiner "
    "Bewerbung. Ich freue mich auf ein Online-Vorstellungsgespräch.",
]
# One letter for every specialty (only {titel} changes); the Job Finder's company sentence becomes its own
# paragraph after the opening one.  Older stored texts with the "dass Sie {dass_sie}" paragraph: the finder
# sentence replaces that sentence and the specialty part follows like this.
ELEKTRO_SATZ_FOLLOW = "Ich freue mich darauf, während meiner Ausbildung {moeglichkeit}."
ELEKTRO_ANLAGEN = ["Lebenslauf", "ÖSD-Zertifikat B2", "Abiturzeugnis mit Notenübersicht", "Praktikumszeugnisse"]
# Jobs: the Bachelor (highest degree) before the Abitur
ELEKTRO_JOB_ANLAGEN = ["Lebenslauf", "ÖSD-Zertifikat B2", BACHELOR, ANABIN, "Abiturzeugnis mit Notenübersicht",
                       "Praktikumszeugnisse"]
ELEKTRO_VERSION = 7          # 5: new text (Dec 2026); 6: no 2nd "Mein Ziel ist"; 7: one letter for all specialties


# The user's job letter (version 3, Dec 2026).  Greeting, "Mit freundlichen Grüßen"
# and the name come from the app.  No company aspect any more (the user gave it up):
# without {konkreter_aspekt} in the text the finder's aspect is never used.
JOB_SUBJECT = "Bewerbung als {stelle}"
JOB_PARAGRAPHS = [
    "mein Interesse an der deutschen Elektrotechnikbranche ist während meines Elektrotechnikstudiums gewachsen, "
    "als ich regelmäßig mit elektrischen Komponenten und Lösungen deutscher Hersteller in Berührung gekommen bin. "
    "Mit diesem Interesse, meinem elektrotechnischen Fachwissen und meiner hohen Motivation bin ich überzeugt, die "
    "passende Verstärkung für Ihr Team und die von Ihnen ausgeschriebene Stelle als {stelle} zu sein.",
    "Ich kann Ihr Team von Anfang an bei Elektroinstallationen unterstützen, beispielsweise bei der Montage und dem "
    "Anschluss elektrischer Komponenten. Ich bin zeitlich flexibel, bereit, an wechselnden Einsatzorten zu arbeiten "
    "und bei Bedarf auch Nacht- und Wochenendschichten zu übernehmen. Dabei kann ich meine Kollegen bei hohem "
    "Arbeitsaufkommen entlasten. So erledige ich meine Arbeit sorgfältig und zuverlässig, halte mich an die "
    "Sicherheitsvorschriften und befolge die Anweisungen meiner Vorgesetzten und Kollegen genau.",
    "Die Kenntnisse in Energieverteilung, Netzschutztechnik und industriellen Anlagen habe ich während meines "
    "dreijährigen Elektrotechnikstudiums an der Universität Guelma erworben, die in der Anabin-Datenbank mit H+ als "
    "anerkannte Hochschule eingestuft ist. Dieses Wissen konnte ich in mehreren Praktika bei Elektroinstallationen "
    "und technischen Arbeiten praktisch anwenden.",
    "Meine Deutschkenntnisse liegen derzeit auf B2-Niveau. Gleichzeitig arbeite ich intensiv daran, sie weiter zu "
    "verbessern, lerne elektrotechnische Fachbegriffe und bereite mich auf den Führerschein vor, um mich schnell in "
    "Ihren Arbeitsalltag einzufinden.",
    "Für einen zeitnahen Einstieg bin ich bereit. Um die notwendigen Schritte für meine Arbeitsaufnahme und meinen "
    "Umzug nach Deutschland kümmere ich mich selbst.",
    "Ich freue mich auf die Möglichkeit eines Online-Vorstellungsgesprächs.",
]
JOB_VERSION = 4              # 2: Anlagen as a list of dashes again (1.21.1); 3: new letter, no aspect (1.24)
#                              4: the job title ({stelle}) in the letter text (1.25)
JOB_TITLE_V3 = "ausgeschriebene Stelle als Elektroniker zu sein"
# the long job letter: a little higher on the page; Anlagen as a list (one line only if it does not fit)
JOB_LAYOUT = {"anlagen_inline": False, "shift": 36.0, "gap": 8.0}


def elektroniker_job(folder: str = "") -> "Bereich":
    """Second Elektroniker Bereich: applications for jobs - direct employment
    (lists of the finder's "Elektroniker Job" search).  Own base PDF,
    signature and letter (the user's job letter); no Ausbildung wording."""
    return Bereich("elektroniker_job", "Elektroniker Job", "Elektroniker_Job", "Elektroniker",
                   subject=JOB_SUBJECT, mail_subject=JOB_SUBJECT, job_mode=True, job_version=JOB_VERSION,
                   **JOB_LAYOUT,
                   paragraphs=list(JOB_PARAGRAPHS), anlagen=list(ELEKTRO_JOB_ANLAGEN),
                   core_types=r"elektro|elektrik|elektrotechnik|gebäudetechnik|energie|anlagenbau|automatisierung|"
                              r"stadtwerke|netz|industrie",
                   exclude=r"informationselektronik", exclude_ad_title=True, folder=folder)


def elektroniker_v3(folder: str = "") -> "Bereich":
    """The Elektroniker Bereich: specialty-matched letter (version 2)."""
    return Bereich("elektroniker", "Elektroniker", "Elektroniker", "Elektroniker",
                   subject="Bewerbung um eine Ausbildung zum {titel} (m/w/d) ab {beginn}",
                   mail_subject="Bewerbung um einen Ausbildungsplatz zum {titel} (m/w/d)",
                   paragraphs=list(ELEKTRO_PARAGRAPHS), anlagen=list(ELEKTRO_ANLAGEN), date_prefix="",
                   shift=36, gap=9, subject_size=12.5,
                   core_types=r"elektro|elektrik|elektrotechnik|gebäudetechnik|energie|anlagenbau|automatisierung|"
                              r"stadtwerke|netz|industrie",
                   exclude=r"informationselektronik", letter_position=1, specialty_mode="elektro",
                   exclude_ad_title=True, version=ELEKTRO_VERSION, anlagen_inline=False, folder=folder)


# --------------------------------------------------------------------------
# Lists: which Bereich a file belongs to, names of curated files
# --------------------------------------------------------------------------

def guess_bereich(bereiche: list["Bereich"], filename: str) -> "Bereich | None":
    """The Bereich a list belongs to, from its file name (None = unclear)."""
    name = filename.lower()
    for b in sorted(bereiche, key=lambda b: -len(b.file_word)):     # our own curated files say it exactly
        if f"_{b.file_word.lower()}_kuratiert" in name:
            return b
    if "elektro" in name and re.search(r"(?<![a-z])jobs?(?![a-z])", name.replace("_", " ").replace("-", " ")):
        job = next((b for b in bereiche if b.key == "elektroniker_job"), None)
        if job is not None:
            return job
    for b in bereiche:
        if b.key == "elektroniker_job":
            continue
        words = {b.key, b.file_word.lower(), b.name.lower().split()[0]}
        if b.key == "elektroniker":
            words.add("elektro")
        if b.key == "gastronomie":
            words |= {"gastro", "hotel"}
        if any(w and w in name for w in words):
            return b
    return None


def curated_paths(csv_path: Path, bereich: "Bereich", bereiche: list["Bereich"]) -> tuple[Path, Path]:
    """<list>_<Bereich>_kuratiert.xlsx/.csv next to the list - one pair per
    Bereich, so curating for Elektroniker never replaces the Pflege file."""
    csv_path = Path(csv_path)
    stem = re.sub(r"_kuratiert$", "", csv_path.stem, flags=re.IGNORECASE)
    for b in sorted(bereiche, key=lambda b: -len(b.file_word)):
        if stem.lower().endswith("_" + b.file_word.lower()):
            stem = stem[:-len(b.file_word) - 1]
            break
    base = f"{stem}_{bereich.file_word}_kuratiert"
    return csv_path.with_name(base + ".xlsx"), csv_path.with_name(base + ".csv")
