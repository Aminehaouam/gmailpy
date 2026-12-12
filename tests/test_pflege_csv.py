"""Run from CSV (Pflegefachmann): company choice, PDF, draft, attach, send."""

import base64
import io
import json

import pytest

pytest.importorskip("reportlab")
pytest.importorskip("pypdf")

from pflege_csv import DUPLICATE, ALREADY, CsvRunner, check_pdf, mail_body, pdf_path, read_csv, select_companies  # noqa: E402

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def _pdf(pages):
    from reportlab.pdfgen import canvas
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for i in range(pages):
        c.drawString(100, 700, f"Seite {i}")
        c.showPage()
    c.save()
    return buf.getvalue()


def _png():
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGBA", (40, 14), (0, 0, 0, 255)).save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture
def html(tmp_path):
    b64 = lambda data: base64.b64encode(data).decode()   # noqa: E731
    data = {"font": b64(open(FONT, "rb").read()), "bold": b64(open(BOLD, "rb").read()), "base": b64(_pdf(7)),
            "cvPflege": b64(_pdf(1)), "cvOhne": "", "sig": b64(_png()), "elektro": [], "used": [],
            "sent": ["bewerbung@schon-beworben.de"]}
    path = tmp_path / "Bewerbungs_App.html"
    path.write_text("<html><script>const DATA=" + json.dumps(data) + ";</script></html>", encoding="utf-8")
    return path


HEADER = "name;type;address;website;email;contact;evidence;ad_title;ad_url;ad_start;score;other_emails;osm_email"
ROWS = [
    "Pflegeheim Sonne;Pflegeheim;Hauptstr. 1, 70173 Stuttgart;;bewerbung@sonne-pflege.de;Frau Petra Klein (Heimleitung);unknown;;;;5;;",
    "Klinikum Nord;Krankenhaus;Ring 2, 69117 Heidelberg;;info@klinikum-nord.de;;yes;;;;8;ausbildung@klinikum-nord.de;",
    "Klinikum Nord Haus B;Krankenhaus;Ring 4, 69117 Heidelberg;;haus-b@klinikum-nord.de;;yes;;;;3;;",
    "Seniorenresidenz Anzeige;Pflegeheim;Weg 3, 79098 Freiburg;;karriere@residenz-a.de;;unknown;Ausbildung Pflegefachmann 2028;https://x;2028-10-01;9;;",
    "Betreutes Wohnen Linde;Betreutes Wohnen;;;;;unknown;;;;0;;linde@web.de",
    "Apotheke am Markt;Apotheke;Markt 1, 70173 Stuttgart;;info@apo.de;;unknown;;;;0;;",
    "Haus Alt;Pflegeheim;Alte Str. 1, 70173 Stuttgart;;info@schon-beworben.de;;yes;;;;0;;",
    "Ohne Mail;Pflegeheim;Str. 5, 70173 Stuttgart;;;;yes;;;;0;;",
    "DRK Tagespflege;Tagespflege;Str. 6, 68159 Mannheim;;rettsan-ausbildung@drk-ma.de;;unknown;;;;0;personal@drk-ma.de;",
]


def rows():
    keys = HEADER.split(";")
    return [dict(zip(keys, line.split(";"))) for line in ROWS]


def test_broad_company_choice():
    companies, skipped = select_companies(rows(), sent=["info@schon-beworben.de"])
    by_name = {c.name: c for c in companies}
    assert by_name["Seniorenresidenz Anzeige"].priority == "A" and by_name["Seniorenresidenz Anzeige"].beginn == "2028"
    nord = by_name["Klinikum Nord"]
    assert nord.priority == "B" and "Klinikum Nord Haus B" not in by_name     # same domain: one organisation
    assert "Klinikum Nord Haus B" in skipped[DUPLICATE]
    assert by_name["Pflegeheim Sonne"].priority == "C"
    assert by_name["Pflegeheim Sonne"].anrede == "Sehr geehrte Frau Klein,"
    assert by_name["Pflegeheim Sonne"].line2 == "z. Hd. Frau Petra Klein | Heimleitung"
    assert by_name["Betreutes Wohnen Linde"].priority == "D" and by_name["Betreutes Wohnen Linde"].email == "linde@web.de"
    assert by_name["DRK Tagespflege"].email == "personal@drk-ma.de"                 # not the Rettungsdienst address
    assert "Apotheke am Markt" in skipped["passt nicht zum Beruf"]
    assert "Haus Alt" in skipped["schon beworben"] and "Ohne Mail" in skipped["ohne E-Mail"]
    assert [c.priority for c in companies] == sorted(c.priority for c in companies)


def test_always_one_application_per_organisation():
    data = rows()
    for one_per_org in (False, True):                       # the old switch does not matter any more
        chosen, skipped = select_companies(data, sent=["bewerbung@schon-beworben.de"], one_per_org=one_per_org)
        names = {c.name for c in chosen}
        assert "Klinikum Nord Haus B" not in names and "Haus Alt" in skipped["schon beworben"]


def test_same_name_in_the_same_town_is_one_organisation():
    data = rows()[:1] + [dict(rows()[0], email="info@sonne-zwei.de", name="Pflegeheim Sonne GmbH")]
    chosen, skipped = select_companies(data)
    assert len(chosen) == 1 and skipped[DUPLICATE] == ["Pflegeheim Sonne GmbH"]
    other_town = dict(rows()[0], email="info@sonne-drei.de", address="Weg 1, 79098 Freiburg")
    chosen, _ = select_companies(rows()[:1] + [other_town])
    assert len(chosen) == 2                                 # a different home with the same name


def test_same_address_twice_is_one_application():
    data = rows() + [dict(rows()[0], name="Pflegeheim Sonne Kopie")]
    chosen, skipped = select_companies(data)
    assert [c.email for c in chosen].count("bewerbung@sonne-pflege.de") == 1


@pytest.fixture
def bereich(tmp_path):
    """Pflege Bereich with a simulated 5-page base file and signature."""
    from bereiche import BereichStore
    store = BereichStore(tmp_path / "data")
    b = store.get("pflege")
    b.file("basis").write_bytes(_pdf(5))
    b.file("unterschrift").write_bytes(_png())
    return b


def test_pdf_has_letter_first_then_base_file(bereich, tmp_path):
    from pypdf import PdfReader
    from bereiche import build_application
    company = select_companies(rows())[0][0]
    data = build_application(bereich, company)
    assert check_pdf(data, expected_pages=6) is None
    pages = [page.extract_text() for page in PdfReader(io.BytesIO(data)).pages]
    assert "Mit freundlichen" in pages[0] and "Seite 0" in pages[1] and "Seite 4" in pages[5]
    bereich.letter_position = 2                                            # e.g. after a cover sheet
    pages = [page.extract_text() for page in PdfReader(io.BytesIO(build_application(bereich, company))).pages]
    assert "Seite 0" in pages[0] and "Mit freundlichen" in pages[1]
    first = pdf_path(tmp_path, company)
    first.write_bytes(data)
    assert pdf_path(tmp_path, company).name.endswith("_2.pdf")                   # never overwritten
    body = mail_body(company)
    assert body.startswith(company.anrede + "\n\nanbei sende ich Ihnen meine Bewerbung um einen Ausbildungsplatz "
                                            "als Pflegefachmann ab ")
    assert body.endswith("Über eine Rückmeldung freue ich mich.\n\nMit freundlichen Grüßen\nAmine Haouam\n"
                         "+213 778 690 960")


def _csv(tmp_path, lines):
    path = tmp_path / "liste.csv"
    path.write_text(HEADER + "\n" + "\n".join(lines) + "\n", encoding="utf-8-sig")
    return path


def test_run_from_csv_builds_drafts_and_sends(gmail, db, config, backend, folder, bereich, tmp_path):
    csv_file = _csv(tmp_path, ROWS)
    backend.earlier_sent.append("karriere@residenz-a.de")                       # Gmail "Sent" knows it
    config.data["bulk_delay_seconds"] = 0
    runner = CsvRunner(gmail, db, config.data, csv_file, bereich, priorities="ABCD",
                       sent=["info@schon-beworben.de"])
    total = runner.scan(folder)
    runner.load_drafts()
    while not runner.done:
        runner.step(False)
    counts = runner.counts()
    assert counts["sent"] == total - 1 and counts[ALREADY] == 1
    assert len(backend.created) == len(backend.sent) == total - 1
    for item in backend.sent:
        assert b"Amine_Haouam_Ausbildung_Pflegefachmann_" in item["raw"]
        assert b"Pflegefachmann (m/w/d)" in item["raw"]
    sent_paths = [i.path for i in runner.items if i.state == "sent"]
    assert all(p.parent == folder / "sent_pdfs" / "Pflegefachmann" for p in sent_paths)
    again = CsvRunner(gmail, db, config.data, csv_file, bereich, sent=["info@schon-beworben.de"])  # 2nd run: nothing
    again.scan(folder)
    again.load_drafts()
    while not again.done:
        again.step(False)
    assert again.counts()["sent"] == 0 and len(backend.sent) == total - 1


def test_unready_bereich_is_refused(gmail, db, config, folder, tmp_path):
    from bereiche import BereichStore
    from pflege_csv import AssetError
    empty = BereichStore(tmp_path / "data2").get("gastronomie")
    runner = CsvRunner(gmail, db, config.data, _csv(tmp_path, ROWS[:1]), empty)
    with pytest.raises(AssetError):
        runner.scan(folder)


def test_dry_run_builds_pdfs_but_sends_nothing(gmail, db, config, backend, folder, bereich, tmp_path):
    runner = CsvRunner(gmail, db, config.data, _csv(tmp_path, ROWS[:1]), bereich, priorities="C")
    runner.scan(folder)
    runner.load_drafts()
    runner.step(True)
    assert runner.items[0].state == "dry_run" and runner.items[0].path.exists()
    assert backend.created == [] and backend.sent == []


def test_automatic_import_from_html_and_zip(html, tmp_path):
    import zipfile
    from bereiche import BereichStore
    store = BereichStore(tmp_path / "d")
    assert not store.get("pflege").ready
    done = store.auto_import([tmp_path / "nowhere", html.parent])
    pflege, elektro = store.get("pflege"), store.get("elektroniker")
    assert pflege.ready and pflege.status()["basis"] == "5 Seiten" and pflege.letter_position == 1
    assert not elektro.file("basis").exists() and not elektro.ready    # only from the one-time update
    assert "bewerbung@schon-beworben.de" in store.sent_list() and done
    package = tmp_path / "pkg" / "Bewerbungs_Bereiche_Amine.zip"
    package.parent.mkdir()
    with zipfile.ZipFile(package, "w") as zf:
        zf.writestr("bereiche/gastronomie/basis.pdf", _pdf(6))
        zf.writestr("bereiche/gastronomie/unterschrift.png", _png())
        zf.writestr("bereiche/../evil.txt", "x")
    with zipfile.ZipFile(package, "a") as zf:
        zf.writestr("bereiche/gastronomie/bereich.json", json.dumps(
            {"key": "gastronomie", "name": "Gastronomie / Hotel", "file_word": "Gastronomie", "titel": "Koch",
             "paragraphs": ["Absatz"], "letter_position": 2}))
        zf.writestr("bereiche/bereits_gesendet.txt", "alt@firma.de\n")
    other = BereichStore(tmp_path / "e")
    other.import_zip(package)
    gastro = other.get("gastronomie")
    assert gastro.status()["basis"] == "6 Seiten" and gastro.letter_position == 2 and gastro.titel == "Koch"
    assert "alt@firma.de" in other.sent_list()
    assert not (tmp_path / "e" / "evil.txt").exists()
    gastro.titel = "Selbst geändert"
    gastro.save()
    other.import_zip(package)                                                 # never overwrites own settings
    assert other.get("gastronomie").titel == "Selbst geändert"


def test_rules_per_bereich():
    from bereiche import default_bereiche
    gastro = next(b for b in default_bereiche() if b.key == "gastronomie")
    data = [dict(zip(HEADER.split(";"), line.split(";"))) for line in (
        "Hotel Adler;Hotel;Str. 1, 70173 Stuttgart;;info@hotel-adler.de;;unknown;;;;0;;",
        "Imbiss Ecke;Imbiss;Str. 2, 70173 Stuttgart;;info@imbiss.de;;unknown;;;;0;;")]
    chosen, skipped = select_companies(data, core_types=gastro.core_types, exclude=gastro.exclude)
    assert [c.name for c in chosen] == ["Hotel Adler"] and chosen[0].priority == "C"
    assert "Imbiss Ecke" in skipped["passt nicht zum Beruf"]


def test_folder_watcher_ignores_sent_pdfs(gmail, db, config, folder):
    from auto_sender import AutoSender
    sender = AutoSender(gmail, db, config.data)
    (folder / "sent_pdfs").mkdir()
    (folder / "sent_pdfs" / "Amine_Haouam_Ausbildung_Pflegefachmann_X.pdf").write_bytes(b"%PDF-1.4 x %%EOF")
    assert sender.latest_pdf(folder) is None


def test_curation_checks_gmail_and_writes_excel(tmp_path):
    from openpyxl import load_workbook
    from pflege_csv import GMAIL_SENT, curate, read_csv, write_curated_csv, write_workbook
    data = rows()
    checked = []

    def sent_check(key):
        checked.append(key)
        return key == "klinikum-nord.de"            # written to outside the app (any address of the domain)
    curation = curate(data, sent=["info@schon-beworben.de"], sent_check=sent_check)
    names = {c.name for c in curation.companies}
    assert "Klinikum Nord" not in names and "Klinikum Nord Haus B" not in names and curation.gmail_checked
    assert GMAIL_SENT in curation.row_reasons.values()
    assert len(curation.companies) + len(curation.row_reasons) == len(data)     # every row accounted for
    write_workbook(curation, tmp_path / "k.xlsx")
    book = load_workbook(tmp_path / "k.xlsx")
    assert book["Auswahl"].max_row - 1 == len(curation.companies)
    assert book["Ausgelassen"].max_row - 1 == len(curation.row_reasons)
    write_curated_csv(curation, tmp_path / "k.csv")
    again, _ = select_companies(read_csv(tmp_path / "k.csv"))             # usable as input again
    assert {c.name for c in again} == names


def test_curation_without_gmail():
    from pflege_csv import curate
    curation = curate(rows(), sent_check=None)
    assert not curation.gmail_checked and curation.companies


def test_job_finder_export_is_read_directly(tmp_path):
    """The CSV exported by the Ausbildung Job Finder (German columns) works
    as a company list: every ad with an e-mail is a target."""
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "jobfinder"))
    from ba_parser import Job
    from jobfinder_db import JobStore
    store = JobStore(tmp_path / "jobs.db")
    store.save(Job("1", "Ausbildung Elektroniker/in für Betriebstechnik 2027", "Elektroniker/in", "Betriebstechnik",
                   "Elektro Muster GmbH", street="Hauptstr. 5", plz="70173", ort="Stuttgart", start="2027-09-01",
                   emails=["info@muster.de", "bewerbung@muster.de"], recommended_email="bewerbung@muster.de",
                   contact_person="Frau Dr. Lisa Schmidt", contact_position="Ausbildungsleitung",
                   contact_status="ok"))
    store.save(Job("2", "Ausbildung Elektroniker/in", "Elektroniker/in", "", "Ohne Mail AG", contact_status="none"))
    store.save(Job("3", "Elektroniker/in (Job)", "Elektroniker/in", "", "Zweite Anzeige GmbH",
                   emails=["Jobs@Zweite.de"], contact_status="ok"))
    export = tmp_path / "elektroniker_jobs_2026-12-06.csv"
    store.export_csv(export)
    rows = read_csv(export)
    companies, reasons = select_companies(rows)
    by_name = {c.name: c for c in companies}
    assert set(by_name) == {"Elektro Muster GmbH", "Zweite Anzeige GmbH"}
    c = by_name["Elektro Muster GmbH"]
    assert c.email == "bewerbung@muster.de" and c.priority == "A"
    assert (c.street, c.city) == ("Hauptstr. 5", "70173 Stuttgart") and c.beginn == "2027"
    assert c.anrede == "Sehr geehrte Frau Schmidt," and c.line2 == "z. Hd. Frau Lisa Schmidt | Ausbildungsleitung"
    assert by_name["Zweite Anzeige GmbH"].email == "jobs@zweite.de"
    assert list(reasons.values()) == [["Ohne Mail AG"]]
    from bereiche import fach_of
    assert fach_of(next(r for r in rows if r["name"] == "Elektro Muster GmbH")) == "Betriebstechnik"


def test_application_address_beats_info_for_elektroniker():
    from pflege_csv import bereich_rules, select_companies
    from bereiche import default_bereiche, elektroniker_job, elektroniker_v3
    row = {"name": "VAF GmbH", "type": "Elektrotechnik", "email": "info@vaf.de",
           "other_emails": "jobs@vaf.de | presse@vaf.de | info@hwk.de", "address": "Str. 1, 73441 Bopfingen"}
    person = dict(row, name="Hekatron", email="alexander.zimmermann@hekatron.de", other_emails="jobs@hekatron.de")
    for bereich in (elektroniker_v3(), elektroniker_job()):
        companies, _ = select_companies([row, person], **bereich_rules(bereich))
        emails = {c.name: c.email for c in companies}
        assert emails == {"VAF GmbH": "jobs@vaf.de", "Hekatron": "alexander.zimmermann@hekatron.de"}  # a person stays
    pflege = default_bereiche()[0]
    companies, _ = select_companies([dict(row, name="Pflegeheim Sonne", type="Pflegeheim")], **bereich_rules(pflege))
    assert companies[0].email == "info@vaf.de"                                     # Pflege unchanged


def test_already_sent_covers_all_own_addresses(tmp_path):
    from pflege_csv import Company, curate
    c = Company(name="X", email="jobs@vaf.de", priority="A", other_emails=["info@vaf.de", "info@hwk.de"])
    assert c.own_addresses == ["jobs@vaf.de", "info@vaf.de"]                        # not the Handwerkskammer
    rows = [{"name": "VAF", "type": "Elektrotechnik", "email": "jobs@vaf.de", "other_emails": "info@vaf.de"}]
    asked = []
    cur = curate(rows, sent_check=lambda a: asked.append(a) or a == "vaf.de")
    assert cur.companies == [] and asked == ["vaf.de"]                              # the whole organisation
