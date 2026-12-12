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


# -- Job Finder company sentences (firmensatz) ------------------------------------------------------

SATZ = "Mich spricht an, dass Ihr Haus eine eigene Pflegeschule hat und Auszubildende von Anfang an begleitet."
KURZ = "Besonders spricht mich Ihre eigene Pflegeschule an."
FINDER = {"firma_offiziell": "Seniorenzentrum St. Anna gGmbH", "firma_im_satz": "beim Seniorenzentrum St. Anna",
          "firmensatz": SATZ, "firmensatz_kurz": KURZ, "fakt_original": "Wir haben eine eigene Pflegeschule.",
          "quelle_url": "https://st-anna.de/ausbildung | https://st-anna.de/schule", "sicherheit": "hoch",
          "satz_status": "ok", "bildet_aus": "ja", "status": "offen"}


def _satz_row(**changes):
    row = dict(rows()[0], name="Seniorenzentrum St. Anna", email="info@st-anna.de", website="https://www.st-anna.de",
               contact="")
    row.update(FINDER)
    row.update(changes)
    return row


def _letter(bereich, company):
    from pypdf import PdfReader
    from bereiche import build_application
    data = build_application(bereich, company)
    assert check_pdf(data, expected_pages=6) is None
    return " ".join(PdfReader(io.BytesIO(data)).pages[0].extract_text().split())


def _clean(text):
    assert "{" not in text and "}" not in text and "  " not in text and "\n\n\n" not in text and " \n" not in text
    return text


def test_ok_sentence_goes_into_letter_and_mail(bereich):
    company = select_companies([_satz_row()])[0][0]
    assert (company.firmensatz, company.sicherheit, company.satz_status) == (SATZ, "hoch", "ok")
    assert company.firma_im_satz == "beim Seniorenzentrum St. Anna"
    letter = _letter(bereich, company)
    assert letter.count(SATZ) == 1 and company.satz_used == "lang"
    assert "Ausbildungsplatz zum Pflegefachmann beim Seniorenzentrum St. Anna." in letter
    assert "in Ihrer Einrichtung" not in letter
    assert "Besonders interessiert mich an der Pflege" in letter                 # about the job: kept
    # the sentence is its own paragraph right after the opening one
    assert letter.index("Besonders interessiert mich") < letter.index(SATZ) < letter.index("Zurzeit engagiere")
    body = _clean(mail_body(company))
    assert body.count(KURZ) == 1
    assert "als Pflegefachmann ab 2027. " + KURZ + "\n\nÜber eine Rückmeldung" in body


@pytest.mark.parametrize("changes, why", [
    ({"satz_status": "überspringen: keine Website"}, "JobFinder: keine website"),
    ({"satz_status": "überspringen: kein lesbarer Text"}, "JobFinder: kein lesbarer text"),
    ({"satz_status": "überspringen: kein konkreter Fakt"}, "JobFinder: kein konkreter fakt"),
    ({"satz_status": ""}, "Firmensatz noch nicht erstellt"),
    ({"sicherheit": "niedrig"}, "Firmensatz unsicher, nicht verwendet"),
    ({"sicherheit": ""}, "Sicherheit fehlt"),
    ({"firmensatz": "Bei {firma} lernt man viel."}, "enthält { oder }"),
    ({"firmensatz": "Ihre Pflegeschule gefällt mir"}, "endet nicht"),
    ({"firmensatz": " ".join(["Wort"] * 36) + "."}, "mehr als 35 Wörter"),
    ({"firmensatz": ""}, "leer"),
])
def test_neutral_letter_and_mail_in_every_other_case(bereich, changes, why):
    old = select_companies([_satz_row(**{k: "" for k in FINDER})])[0][0]       # a list without the columns
    company = select_companies([_satz_row(firma_im_satz="", **changes)])[0][0]
    assert why in company.satz_note
    assert _clean(mail_body(company)) == mail_body(old)
    assert _letter(bereich, company) == _letter(bereich, old) and company.satz_used == ""
    assert SATZ not in mail_body(company) and KURZ not in mail_body(company)


def test_old_list_without_columns_is_unchanged(bereich):
    company = select_companies(rows())[0][0]
    assert (company.firmensatz, company.satz_status, company.firma_im_satz) == ("", "", "")
    body = _clean(mail_body(company))
    assert "2028.\n\nÜber eine Rückmeldung freue ich mich." in body
    assert "in Ihrer Einrichtung" in _letter(bereich, company)


def test_short_sentence_too_long_is_left_out_of_the_mail():
    company = select_companies([_satz_row(firmensatz_kurz=" ".join(["Wort"] * 19) + ".")])[0][0]
    assert "Wort" not in _clean(mail_body(company))


def test_finder_skip_reasons():
    from firmensatz import ALREADY_APPLIED, NO_TRAINING
    data = [_satz_row(name="A Heim", email="a@a-heim.de", website="", satz_status="überspringen: schon beworben"),
            _satz_row(name="B Heim", email="b@b-heim.de", website="", satz_status="überspringen: keine E-Mail-Adresse"),
            _satz_row(name="C Heim", email="c@c-heim.de", website="", bildet_aus="nein"),
            _satz_row(name="D Heim", email="d@d-heim.de", website="", bildet_aus="unklar"),
            _satz_row(name="E Heim", email="e@e-heim.de", website="", bildet_aus="")]
    chosen, skipped = select_companies(data)
    assert skipped[ALREADY_APPLIED] == ["A Heim"] and skipped["ohne E-Mail"] == ["B Heim"]
    assert skipped[NO_TRAINING] == ["C Heim"] and NO_TRAINING == "bildet laut Website nicht aus"
    assert {c.name for c in chosen} == {"D Heim", "E Heim"}


@pytest.mark.parametrize("im_satz", ["bei StAnna", "bei_st_anna", "Seniorenzentrum St. Anna", "bei Stuttgart",
                                     "beim {firma}", "", "bei der AWOKulmbach"])
def test_invalid_firma_im_satz_falls_back(bereich, im_satz):
    company = select_companies([_satz_row(firma_im_satz=im_satz, satz_status="")])[0][0]
    assert company.firma_im_satz == ""
    assert "Pflegefachmann in Ihrer Einrichtung" in _letter(bereich, company)


def test_valid_firma_im_satz_forms():
    from firmensatz import valid_firma_im_satz
    assert valid_firma_im_satz("Bei der AWO Kulmbach") == "bei der AWO Kulmbach"
    assert valid_firma_im_satz("beim Klinikum Nord gGmbH") == "beim Klinikum Nord gGmbH"        # GmbH is no CamelCase
    assert valid_firma_im_satz("an der Universität Heidelberg") == "an der Universität Heidelberg"
    assert valid_firma_im_satz("bei Bayreuth", "Bayreuth") == ""


def test_firma_im_satz_replaces_bei_firma_also_without_sentence(bereich):
    from bereiche import fill, letter_values
    company = select_companies([_satz_row(satz_status="überspringen: keine Website")])[0][0]
    values = letter_values(bereich, company)
    assert fill("Ausbildung bei {firma}.", values) == "Ausbildung beim Seniorenzentrum St. Anna."
    assert "beim Seniorenzentrum St. Anna" in _letter(bereich, company) and SATZ not in _letter(bereich, company)


def test_page_overflow_uses_short_sentence_then_neutral(bereich, monkeypatch):
    import bereiche
    real = bereiche._build_application

    def too_long_for(limit):
        def build(b, company, today, satz):
            if len(satz.split()) > limit:
                raise bereiche.LetterTooLong("Anschreiben passt nicht auf eine Seite")
            return real(b, company, today, satz)
        return build
    company = select_companies([_satz_row()])[0][0]
    monkeypatch.setattr(bereiche, "_build_application", too_long_for(10))       # the long one does not fit
    letter = _letter(bereich, company)
    assert KURZ in letter and SATZ not in letter and company.satz_used == "kurz"
    assert "Kurzsatz" in company.satz_note
    monkeypatch.setattr(bereiche, "_build_application", too_long_for(0))        # nothing extra fits
    letter = _letter(bereich, company)
    assert KURZ not in letter and SATZ not in letter and company.satz_used == ""
    assert "neutraler Brief" in company.satz_note


def test_finder_addresses_and_contact_fallback():
    row = _satz_row(email="info@st-anna.de", email_bewerbung="bewerbung@st-anna.de",
                    ad_email="p.berg@st-anna-gruppe.de", ansprechpartner="Frau Anna Berg")
    company = select_companies([row])[0][0]
    assert company.email == "bewerbung@st-anna.de"                              # preferred over info@
    assert {"info@st-anna.de", "bewerbung@st-anna.de", "p.berg@st-anna-gruppe.de"} <= set(company.own_addresses)
    assert company.anrede == "Sehr geehrte Frau Berg,"                         # ansprechpartner as fallback
    listed = select_companies([dict(row, contact="Herr Tom Bauer (Heimleitung)")])[0][0]
    assert listed.anrede == "Sehr geehrter Herr Bauer,"                        # the list's contact wins
    _chosen, skipped = select_companies([row], sent=["p.berg@st-anna-gruppe.de"])
    assert skipped["schon beworben"] == ["Seniorenzentrum St. Anna"]


def test_side_file_is_merged_by_domain_then_name(tmp_path):
    lines = ["Seniorenzentrum St. Anna;Pflegeheim;Hauptstr. 1, 70173 Stuttgart;https://www.st-anna.de;info@st-anna.de;;;;;;0;;",
             "Haus Linde;Pflegeheim;Weg 2, 70173 Stuttgart;;info@linde-heim.de;;;;;;0;;",
             "Haus Eiche;Pflegeheim;Weg 3, 70173 Stuttgart;;info@eiche-heim.de;;;;;;0;;"]
    path = _csv(tmp_path, lines)
    side = tmp_path / "liste_firmensaetze.csv"
    side.write_text("name;website;firma_offiziell;firma_im_satz;firmensatz;firmensatz_kurz;fakt_original;"
                    "quelle_url;sicherheit;status\n"
                    f"St. Anna Seniorenzentrum (anderer Name);st-anna.de/kontakt;;beim Seniorenzentrum St. Anna;{SATZ};"
                    f"{KURZ};Fakt;https://st-anna.de;hoch;ok\n"
                    "Haus Linde;;;;;;;;;überspringen: keine Website\n", encoding="utf-8-sig")
    data = read_csv(path)
    assert data[0]["firmensatz"] == SATZ and data[0]["satz_status"] == "ok"      # by domain
    assert data[1]["satz_status"] == "überspringen: keine Website"              # by name
    assert data[2]["satz_status"] == "" and "status" not in data[2]             # my own status untouched
    chosen = {c.name: c for c in select_companies(data)[0]}
    assert chosen["Seniorenzentrum St. Anna"].firmensatz == SATZ
    assert read_csv(_csv(tmp_path, lines))[0].get("firmensatz") == SATZ         # file next to it is found again


def test_selection_and_workbook_show_the_sentences(tmp_path):
    import csv as csv_mod
    from pflege_csv import curate, write_selection, write_workbook
    data = [_satz_row(), _satz_row(name="Haus B", email="info@haus-b.de", website="", sicherheit="niedrig")]
    companies, _ = select_companies(data)
    write_selection(companies, tmp_path / "auswahl.csv")
    with open(tmp_path / "auswahl.csv", encoding="utf-8-sig") as fh:
        out = {r["name"]: r for r in csv_mod.DictReader(fh, delimiter=";")}
    anna = out["Seniorenzentrum St. Anna"]
    assert (anna["firmensatz_verwendet"], anna["firmensatz"], anna["sicherheit"]) == ("ja", SATZ, "hoch")
    assert anna["quelle_url"].startswith("https://st-anna.de") and anna["fakt_original"]
    assert out["Haus B"]["firmensatz_verwendet"] == "nein"
    assert out["Haus B"]["firmensatz_grund"] == "Firmensatz unsicher, nicht verwendet"
    from openpyxl import load_workbook
    write_workbook(curate(data), tmp_path / "k.xlsx")
    sheet = load_workbook(tmp_path / "k.xlsx")["Auswahl"]
    header = [c.value for c in sheet[1]]
    assert {"firmensatz_verwendet", "firmensatz", "firmensatz_kurz", "quelle_url", "sicherheit", "fakt_original",
            "firmensatz_grund"} <= set(header)


def test_run_uses_the_sentence_in_the_sent_mail(gmail, db, config, backend, folder, bereich, tmp_path):
    import email
    import email.policy
    path = tmp_path / "liste.csv"
    keys = list(_satz_row().keys())
    path.write_text(";".join(keys) + "\n" + ";".join(_satz_row().values()) + "\n", encoding="utf-8-sig")
    config.data["bulk_delay_seconds"] = 0
    runner = CsvRunner(gmail, db, config.data, path, bereich)
    runner.scan(folder)
    runner.load_drafts()
    runner.step(True)                                                           # dry run: nothing created
    assert backend.created == [] and backend.sent == [] and "Firmensatz verwendet" in runner.items[0].detail
    runner = CsvRunner(gmail, db, config.data, path, bereich)
    runner.scan(folder)
    runner.load_drafts()
    runner.step(False)                                                          # fake Gmail only
    msg = email.message_from_bytes(backend.sent[0]["raw"], policy=email.policy.default)
    text = next(p.get_content() for p in msg.walk() if p.get_content_type() == "text/plain").replace("\r\n", "\n")
    assert text.count(KURZ) == 1 and "{" not in text and "  " not in text
