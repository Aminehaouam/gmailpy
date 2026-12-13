"""Elektroniker: Anschreiben matched to each company's specialty."""

import base64
import io
import json
import re

import pytest

pytest.importorskip("reportlab")
pytest.importorskip("pypdf")

from bereiche import (ELEKTRO_FACH, ELEKTRO_PARAGRAPHS, MIGRATION_ERROR, MIGRATION_MARK, NEW_APP, PREVIOUS_MARK,  # noqa: E402
                      BereichStore, build_application, detect_fach, elektro_values, fill, group_of, letter_values)
from pflege_csv import AssetError, Company, CsvRunner, select_companies  # noqa: E402
from test_pflege_csv import HEADER, _pdf, _png  # noqa: E402

LONG = "Elektrotechnik Müller-Lüdenscheidt Söhne und Partner Installations- und Servicegesellschaft mbH & Co. KG"


def _labelled_pdf(labels):
    from reportlab.pdfgen import canvas
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for label in labels:
        c.drawString(100, 700, label)
        c.showPage()
    c.save()
    return buf.getvalue()


def _new_app(folder, **overrides):
    b64 = lambda d: base64.b64encode(d).decode()          # noqa: E731
    data = {"cvElektro": b64(_labelled_pdf(["CV-Elektro"])),
            "base": b64(_labelled_pdf([f"Basis {i}" for i in range(1, 12)])), "sig": b64(_png())}
    data.update(overrides)
    path = folder / NEW_APP
    path.write_text("<script>const DATA=" + json.dumps(data) + ";</script>", encoding="utf-8")
    return path


@pytest.fixture
def store(tmp_path):
    store = BereichStore(tmp_path / "data")
    _new_app(tmp_path)
    assert store.migrate_elektroniker([tmp_path])
    return store


def company(fach, name=LONG):
    return Company(name=name, email="bewerbung@firma.de", priority="A", street="Sehr lange Industriestraße 123",
                   city="70173 Stuttgart", ort="Stuttgart", fach=fach, beginn="2027",
                   anrede="Sehr geehrter Herr Schmidt,", line2="z. Hd. Herrn Dr. Klaus-Peter Schmidt | Ausbildungsleitung")


def text_of(page):
    return " ".join((page.extract_text() or "").split())


CASES = ELEKTRO_FACH + [""]

# The approved texts, copied from the task (independent of the code).
APPROVED = {
    "GEB": ("elektrische Installationen in Gebäuden planen und ausführen",
            "praktische Einblicke in die Gebäudetechnik zu gewinnen",
            "Installationen in Gebäuden auszuführen und zu prüfen", "warum ein Fehler entsteht"),
    "BT": ("elektrische Anlagen in Betrieben betreuen und instand halten",
           "zu lernen, wie Anlagen zuverlässig laufen und Störungen behoben werden",
           "elektrische Anlagen in Betrieben zu warten und instand zu setzen", "warum eine Störung entsteht"),
    "AUTO": ("Steuerungen und automatisierte Abläufe aufbauen und in Betrieb nehmen",
             "praktische Einblicke in die Steuerungs- und Automatisierungstechnik zu gewinnen",
             "Steuerungen aufzubauen und in Betrieb zu nehmen", "warum ein Ablauf nicht wie geplant funktioniert"),
    "MA": ("Motoren und Antriebe montieren, prüfen und instand setzen",
           "praktische Einblicke in die Antriebstechnik zu gewinnen",
           "Motoren und Antriebe zu montieren und zu prüfen", "warum eine Maschine ausfällt"),
    "GER": ("Geräte und Baugruppen fertigen und prüfen",
            "zu lernen, wie elektronische Geräte aufgebaut und geprüft werden",
            "Geräte und Baugruppen zu fertigen und zu prüfen", "warum in einer Schaltung ein Fehler auftritt"),
    "NEUTRAL": ("elektrische Anlagen und Systeme praktisch umsetzen",
                "praktische Einblicke in den Beruf zu gewinnen",
                "elektrische Anlagen zu installieren und zu prüfen", "warum ein Fehler entsteht"),
}


def approved_letter(titel, group):
    dass_sie, moeglichkeit, tun, warum = APPROVED[group]
    return [
        "mein Name ist Amine Haouam, ich bin 22 Jahre alt und wohne in Algerien. Hiermit bewerbe ich mich "
        f"um einen Ausbildungsplatz zum {titel}.",
        "Meine Begeisterung für elektrische Systeme begann im Abitur mit der Fachrichtung Elektrotechnik. Als ich "
        "selbst Schaltungen aufbaute, wollte ich genau verstehen, wie sie funktionieren, und habe gemerkt, dass schon "
        "kleine Details entscheidend sind.",
        "In meinen Praktika bei SONELGAZ, COSIDER und am Ausbildungszentrum Oumeddour Abd Elhak wurde mir klar, dass "
        "dieser Beruf der richtige für mich ist. Besonders gern habe ich nachvollzogen, wie Fehler gefunden und "
        "behoben werden. Dass mein Einsatz und meine Disziplin dabei anerkannt wurden, hat mich zusätzlich bestärkt, "
        "und die Zusammenarbeit im Team hat mir viel Freude gemacht.",
        "In der Ausbildung möchte ich lernen, wie Ihr Team arbeitet, und von Ihren erfahrenen Kolleginnen und "
        "Kollegen so viel wie möglich mitnehmen. Mein Ziel ist, nach der Ausbildung bei Ihnen zu bleiben und selbst "
        "Verantwortung zu übernehmen.",
        "Mit dem ÖSD-Zertifikat B2 habe ich die sprachliche Grundlage geschaffen. Darauf möchte ich in Deutschland mit "
        "einem C1-Kurs an einer Hochschule aufbauen, besonders in der technischen Fachsprache. Ich lerne gern dazu und "
        "möchte neben der Ausbildung auch an Kursen und Weiterbildungen teilnehmen, zum Beispiel bei der IHK oder der "
        "Innung. Ich möchte, dass sich mein Team bald auf mich verlassen kann.",
        "Um Visum, Unterlagen und Wohnung kümmere ich mich selbst. Vielen Dank für die Berücksichtigung meiner "
        "Bewerbung. Ich freue mich auf ein Online-Vorstellungsgespräch.",
    ]


@pytest.mark.parametrize("fach", CASES, ids=[f or "NEUTRAL" for f in CASES])
def test_letter_matches_the_specialty(store, fach):
    from pypdf import PdfReader
    from bereiche import BODY
    bereich = store.get("elektroniker")
    c = company(fach)
    pdf = PdfReader(io.BytesIO(build_application(bereich, c)))                 # one page or LetterTooLong
    assert len(pdf.pages) == 9
    pages = [text_of(p) for p in pdf.pages]
    letter = pages[0]
    assert pages[1] == "CV-Elektro"
    assert pages[2:] == ["Basis 4", "Basis 6", "Basis 7", "Basis 8", "Basis 9", "Basis 10", "Basis 11"]
    titel = f"Elektroniker für {fach}" if fach else "Elektroniker"
    values = letter_values(bereich, c)
    subject = fill(bereich.subject, values)
    mail_subject = fill(bereich.mail_subject, values)
    body = fill(BODY, {**values, "anrede": c.anrede})
    assert subject == f"Bewerbung um eine Ausbildung zum {titel} (m/w/d) ab 2027"
    assert mail_subject == f"Bewerbung um einen Ausbildungsplatz zum {titel} (m/w/d)"
    for paragraph in approved_letter(titel, group_of(fach)):                  # word for word, in order
        assert paragraph in letter, paragraph[:60]
    positions = [letter.index(p) for p in approved_letter(titel, group_of(fach))]
    assert positions == sorted(positions)
    assert letter.index("Sehr geehrter Herr Schmidt,") < positions[0]
    assert "Anlagen – Lebenslauf – ÖSD-Zertifikat B2 – Abiturzeugnis mit Notenübersicht – Praktikumszeugnisse" in letter
    assert "Tébessa, Algerien" not in letter
    assert "Sehr geehrter Herr Schmidt," in letter
    assert re.search(r"\d{2}\.\d{2}\.\d{4}", letter) and not re.search(r"Tébessa, \d", letter)
    assert all(item in letter for item in ("Lebenslauf", "ÖSD-Zertifikat B2", "Abiturzeugnis mit Notenübersicht",
                                           "Praktikumszeugnisse"))
    assert "Bachelor" not in letter and "Studium" not in letter and "anabin" not in letter
    for other in ELEKTRO_FACH:                                                  # never a foreign specialty
        if other != fach:
            for text in (letter, subject, mail_subject, body):
                # approved AUTO wording "Steuerungs- und Automatisierungstechnik" is a field, not a specialty title
                cleaned = text.replace("Steuerungs- und Automatisierungstechnik", "")
                assert f"Elektroniker für {other}" not in text and other not in cleaned, (other, text[:80])
    if group_of(fach) != "GEB":                                                # "Gebäude" only for GEB
        for text in (letter, subject, mail_subject, body):
            assert "Gebäude" not in text
    else:
        assert "Gebäude" in letter


def test_detection_never_guesses():
    assert detect_fach("Ausbildung Elektroniker/in für Betriebstechnik 2027") == "Betriebstechnik"
    assert detect_fach("Elektroniker - Automatisierungs- und Systemtechnik") == "Automatisierungs- und Systemtechnik"
    assert detect_fach("Elektroniker Automatisierungstechnik (m/w/d)") == "Automatisierungstechnik"
    assert detect_fach("Elektroniker Energie und Gebäudetechnik") == "Energie- und Gebäudetechnik"
    assert detect_fach("Elektroniker Gebaeudesystemintegration") == "Gebäudesystemintegration"
    assert detect_fach("Elektroniker für Maschinen & Antriebstechnik") == "Maschinen und Antriebstechnik"
    assert detect_fach("Elektroniker (m/w/d)") == ""                                     # unclear
    assert detect_fach("Elektroniker Betriebstechnik oder Automatisierungstechnik") == ""  # several
    assert detect_fach("") == ""
    assert elektro_values("Quatsch")["titel"] == "Elektroniker"


def test_informationselektronik_stays_excluded(store):
    bereich = store.get("elektroniker")
    rows = [dict(zip(HEADER.split(";"), line.split(";"))) for line in (
        "Elektro Meier;Elektroinstallation;Str. 1, 70173 Stuttgart;;info@meier.de;;yes;"
        "Ausbildung Informationselektroniker 2027;https://x;;0;;",
        "Elektro Huber;Elektroinstallation;Str. 2, 70173 Stuttgart;;info@huber.de;;yes;"
        "Ausbildung Elektroniker Betriebstechnik;https://y;;0;;")]
    chosen, skipped = select_companies(rows, core_types=bereich.core_types, exclude=bereich.exclude,
                                       exclude_ad_title=bereich.exclude_ad_title)
    assert [c.name for c in chosen] == ["Elektro Huber"] and chosen[0].fach == "Betriebstechnik"
    assert "Elektro Meier" in skipped["passt nicht zum Beruf"]


def test_migration_backs_up_and_replaces_old_documents(tmp_path):
    root = tmp_path / "data"
    store = BereichStore(root)
    old = store.root / "elektroniker"
    (old / "basis.pdf").write_bytes(_pdf(10))
    (old / "bereich.json").write_text(json.dumps({"key": "elektroniker", "name": "Elektroniker", "file_word": "Elektroniker",
                                                  "titel": "Elektroniker für {fach}", "paragraphs": ["alter Text Studium"],
                                                  "letter_position": 2}), encoding="utf-8")
    (root / "token.bin").write_bytes(b"secret-token")
    (root / "client_secret.json").write_text("{}", encoding="utf-8")
    assert not store.get("elektroniker").ready                                   # blocked before the update
    _new_app(tmp_path)
    store.auto_import([tmp_path])
    elektro = store.get("elektroniker")
    assert elektro.ready and elektro.letter_position == 1 and elektro.version == 7
    assert "alter Text Studium" not in json.dumps(elektro.paragraphs)
    assert (elektro.path / MIGRATION_MARK).exists()
    backups = list(store.root.glob("elektroniker_backup_*"))
    assert len(backups) == 1 and "alter Text" in (backups[0] / "bereich.json").read_text(encoding="utf-8")
    assert (root / "token.bin").read_bytes() == b"secret-token" and (root / "client_secret.json").exists()
    # never again: a second start keeps own changes
    elektro.anlagen = ["Lebenslauf"]
    elektro.save()
    store.auto_import([tmp_path])
    assert store.get("elektroniker").anlagen == ["Lebenslauf"]


def test_failed_migration_blocks_elektroniker(gmail, db, config, folder, tmp_path):
    store = BereichStore(tmp_path / "data")
    _new_app(tmp_path, cvElektro="")                                            # broken new app
    store.auto_import([tmp_path])
    elektro = store.get("elektroniker")
    assert not elektro.ready and (elektro.path / MIGRATION_ERROR).exists()
    assert "fehlgeschlagen" in elektro.status()["update"]
    csv_file = tmp_path / "l.csv"
    csv_file.write_text(HEADER + "\nA;Elektro;Str. 1, 70173 Stuttgart;;info@a.de;;yes;;;;0;;\n", encoding="utf-8-sig")
    with pytest.raises(AssetError):
        CsvRunner(gmail, db, config.data, csv_file, elektro).scan(folder)


def test_without_the_new_app_elektroniker_stays_blocked(tmp_path):
    store = BereichStore(tmp_path / "data")
    store.auto_import([tmp_path / "empty"])
    assert not store.get("elektroniker").ready
    assert "Bewerbungs_App_neu.html" in store.get("elektroniker").status()["update"]


def test_corrected_specialty_is_used_for_letter_and_mail(gmail, db, config, backend, folder, store, tmp_path):
    csv_file = tmp_path / "l.csv"
    csv_file.write_text(HEADER + "\nElektro A;Elektroinstallation;Str. 1, 70173 Stuttgart;;bewerbung@a.de;;yes;"
                        "Ausbildung Elektroniker (m/w/d);https://x;;0;;\n", encoding="utf-8-sig")
    config.data["bulk_delay_seconds"] = 0
    runner = CsvRunner(gmail, db, config.data, csv_file, store.get("elektroniker"),
                       fach_overrides={"bewerbung@a.de": "Betriebstechnik"})
    runner.scan(folder)
    runner.load_drafts()
    runner.step(False)                                                          # fake Gmail only
    import email
    import email.policy
    msg = email.message_from_bytes(backend.sent[0]["raw"], policy=email.policy.default)
    assert msg["Subject"] == "Bewerbung um einen Ausbildungsplatz zum Elektroniker für Betriebstechnik (m/w/d)"
    text = next(part.get_content() for part in msg.walk() if part.get_content_type() == "text/plain")
    assert "anbei sende ich Ihnen meine Bewerbung um einen Ausbildungsplatz als Elektroniker für Betriebstechnik " \
           "ab 2027." in text
    assert runner.items[0].path.name == "Amine_Haouam_Ausbildung_Elektroniker_Elektro_A.pdf"


def test_after_the_18_update_only_text_and_settings_are_replaced(tmp_path):
    """Documents already came from Bewerbungs_App_neu.html (1.8): the new
    text is applied without needing that file again; documents are kept."""
    store = BereichStore(tmp_path / "data")
    folder = store.root / "elektroniker"
    (folder / "basis.pdf").write_bytes(_labelled_pdf(["CV-Elektro"] + [f"Basis {i}" for i in (4, 6, 7, 8, 9, 10, 11)]))
    (folder / "unterschrift.png").write_bytes(_png())
    (folder / "bereich.json").write_text(json.dumps({"key": "elektroniker", "name": "Elektroniker",
                                                     "file_word": "Elektroniker", "titel": "Elektroniker",
                                                     "paragraphs": ["{reiz} alter 1.8-Text"], "version": 2}),
                                         encoding="utf-8")
    (folder / PREVIOUS_MARK).write_text("x", encoding="utf-8")
    before = (folder / "basis.pdf").read_bytes()
    assert not store.get("elektroniker").ready                  # old text: blocked until updated
    store.auto_import([tmp_path / "no_html_here"])
    elektro = store.get("elektroniker")
    assert elektro.ready and elektro.version == 7 and not elektro.anlagen_inline
    assert elektro.paragraphs == ELEKTRO_PARAGRAPHS and "alter 1.8-Text" not in " ".join(elektro.paragraphs)
    assert (folder / "basis.pdf").read_bytes() == before
    assert len(list(store.root.glob("elektroniker_backup_*"))) == 1


def test_cv_file_wins_and_a_difference_is_reported(tmp_path):
    from pypdf import PdfReader
    from bereiche import CV_FILE
    store = BereichStore(tmp_path / "data")
    _new_app(tmp_path)                                                         # DATA.cvElektro = "CV-Elektro"
    (tmp_path / CV_FILE).write_bytes(_labelled_pdf(["CV-Datei NEU"]))
    store.auto_import([tmp_path])
    elektro = store.get("elektroniker")
    pages = [text_of(p) for p in PdfReader(str(elektro.file("basis"))).pages]
    assert pages[0] == "CV-Datei NEU" and len(pages) == 8
    assert elektro.ready and "unterscheiden sich" in elektro.status()["lebenslauf"]


def test_identical_cv_file_gives_no_warning(tmp_path):
    from bereiche import CV_FILE
    store = BereichStore(tmp_path / "data")
    _new_app(tmp_path)
    (tmp_path / CV_FILE).write_bytes(_labelled_pdf(["CV-Elektro"]))            # same content as DATA.cvElektro
    store.auto_import([tmp_path])
    assert "unterscheiden" not in store.get("elektroniker").status()["lebenslauf"]


def test_after_18_update_the_cv_page_is_swapped_for_the_file(tmp_path):
    from pypdf import PdfReader
    from bereiche import CV_FILE
    store = BereichStore(tmp_path / "data")
    folder = store.root / "elektroniker"
    (folder / "basis.pdf").write_bytes(_labelled_pdf(["CV-Elektro"] + [f"Basis {i}" for i in (4, 6, 7, 8, 9, 10, 11)]))
    (folder / "unterschrift.png").write_bytes(_png())
    (folder / PREVIOUS_MARK).write_text("x", encoding="utf-8")
    (tmp_path / CV_FILE).write_bytes(_labelled_pdf(["CV-Datei NEU"]))
    store.auto_import([tmp_path])
    pages = [text_of(p) for p in PdfReader(str(folder / "basis.pdf")).pages]
    assert pages == ["CV-Datei NEU", "Basis 4", "Basis 6", "Basis 7", "Basis 8", "Basis 9", "Basis 10", "Basis 11"]
    assert "ersetzt" in store.get("elektroniker").status()["lebenslauf"]


def test_second_elektroniker_is_named_elektroniker_job(tmp_path):
    from bereiche import BereichStore
    store = BereichStore(tmp_path)
    job = store.get("elektroniker_job")
    assert job is not None and job.name == "Elektroniker Job" and not job.ready     # own files + letter
    assert [b.name for b in store.all()][:3] == ["Pflegefachmann", "Elektroniker", "Elektroniker Job"]


def test_self_made_second_elektroniker_is_renamed(tmp_path):
    import json
    from bereiche import BereichStore
    own = tmp_path / "bereiche" / "elektroniker_2"
    own.mkdir(parents=True)
    (own / "bereich.json").write_text(json.dumps({"key": "elektroniker_2", "name": "Elektroniker 2",
                                                  "file_word": "Elektroniker", "titel": "Elektroniker",
                                                  "paragraphs": ["Mein Text"]}), encoding="utf-8")
    (own / "basis.pdf").write_bytes(b"%PDF-1.4")
    store = BereichStore(tmp_path)
    job = store.get("elektroniker_job")
    from bereiche import JOB_PARAGRAPHS
    assert job.name == "Elektroniker Job" and job.paragraphs == JOB_PARAGRAPHS      # the user's job letter (1.21)
    assert "Mein Text" in (job.path / "bereich_job_v0.json").read_text(encoding="utf-8")   # old text kept
    assert (job.path / "basis.pdf").exists() and not own.exists()
    assert sum(1 for b in store.all() if "Elektroniker" in b.name) == 2


def test_version_3_letter_is_updated_without_touching_anything_else(tmp_path):
    store = BereichStore(tmp_path / "data")
    folder = store.root / "elektroniker"
    data = json.loads((folder / "bereich.json").read_text(encoding="utf-8"))
    data.update(version=3, anlagen_inline=True, shift=40, gap=7)
    data["paragraphs"][0] = data["paragraphs"][0].replace("wohne in Algerien.", "wohne in Tébessa, Algerien.")
    (folder / "bereich.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    (folder / MIGRATION_MARK).write_text("x", encoding="utf-8")
    elektro = BereichStore(tmp_path / "data").get("elektroniker")
    assert elektro.version == 7 and not elektro.anlagen_inline
    assert elektro.paragraphs == ELEKTRO_PARAGRAPHS                              # the new text
    assert elektro.shift == 40 and elektro.gap == 7                              # settings kept
    assert (folder / MIGRATION_MARK).exists()
    assert json.loads((folder / "bereich_v3.json").read_text(encoding="utf-8"))["version"] == 3   # backup


def test_version_4_letter_gets_the_new_text(tmp_path):
    store = BereichStore(tmp_path / "data")
    folder = store.root / "elektroniker"
    data = json.loads((folder / "bereich.json").read_text(encoding="utf-8"))
    data.update(version=4, paragraphs=["alter Text"], shift=41)
    (folder / "bereich.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    elektro = BereichStore(tmp_path / "data").get("elektroniker")
    assert elektro.version == 7 and elektro.paragraphs == ELEKTRO_PARAGRAPHS and elektro.shift == 41
    assert json.loads((folder / "bereich_v4.json").read_text(encoding="utf-8"))["paragraphs"] == ["alter Text"]


def test_short_cv_note_fits_one_line():
    from bereiche import short_cv_note
    note = ("Lebenslauf aus C:\\Users\\Amine Haouam\\Desktop\\bewsystem\\Lebenslauf_Elektroniker_NEU.pdf verwendet. "
            "ACHTUNG: Lebenslauf_Elektroniker_NEU.pdf und DATA.cvElektro unterscheiden sich (Text auf Seite 1 ist "
            "anders) - die Datei wird verwendet.")
    short = short_cv_note(note)
    assert short == "CV: Lebenslauf_Elektroniker_NEU.pdf is used (it replaces the older CV from the old app)."
    assert "C:\\" not in short and short_cv_note("") == ""


def test_firmensatz_replaces_the_generic_company_paragraph(store):
    from pypdf import PdfReader
    from bereiche import BODY, build_application, fill, letter_values
    satz = "Mich spricht an, dass Sie Schaltanlagen für Stadtwerke in der ganzen Region bauen und warten."
    kurz = "Ihre Schaltanlagen für Stadtwerke sprechen mich an."
    b = store.get("elektroniker")
    for fach in ("Betriebstechnik", ""):
        c = company(fach, name="Elektro Muster GmbH")
        neutral = " ".join(PdfReader(io.BytesIO(build_application(b, c))).pages[0].extract_text().split())
        assert "Bei Ihnen spricht mich besonders an" not in neutral and "Dadurch" not in neutral   # same for all
        assert neutral.index("Hiermit bewerbe ich mich") < neutral.index("Meine Begeisterung")
        c.firmensatz, c.firmensatz_kurz, c.satz_status, c.sicherheit = satz, kurz, "ok", "mittel"
        c.firma_im_satz = "bei der Elektro Muster GmbH"
        letter = " ".join(PdfReader(io.BytesIO(build_application(b, c))).pages[0].extract_text().split())
        assert letter.count(satz) == 1 and c.satz_used == "lang"
        assert "Bei Ihnen spricht mich besonders an" not in letter and "Dadurch sehe ich" not in letter
        assert letter.index("Hiermit bewerbe ich mich") < letter.index(satz) < letter.index("Meine Begeisterung")
        assert f"{satz} Meine Begeisterung" in letter                              # its own paragraph, nothing added
        titel = f"Elektroniker für {fach}" if fach else "Elektroniker"
        assert f"Ausbildungsplatz zum {titel} bei der Elektro Muster GmbH." in letter
        body = fill(BODY, {**letter_values(b, c), "anrede": c.anrede})
        assert body.count(kurz) == 1 and "{" not in body and "  " not in body
        c.sicherheit = "niedrig"                                                   # unsure: neutral again
        again = " ".join(PdfReader(io.BytesIO(build_application(b, c))).pages[0].extract_text().split())
        assert satz not in again and "Ihre Schaltanlagen" not in again                   # neutral again
        assert "bei der Elektro Muster GmbH." in again                                 # the name rule still applies
        assert kurz not in fill(BODY, {**letter_values(b, c), "anrede": c.anrede})


def test_without_finder_data_the_opening_sentence_is_unchanged(store):
    from pypdf import PdfReader
    b = store.get("elektroniker")
    c = company("Betriebstechnik", name="Elektro Muster GmbH")
    letter = " ".join(PdfReader(io.BytesIO(build_application(b, c))).pages[0].extract_text().split())
    assert "Ausbildungsplatz zum Elektroniker für Betriebstechnik. Meine Begeisterung" in letter
    c.firma_im_satz = "bei der Elektro Muster GmbH"                 # name only, no sentence
    letter = " ".join(PdfReader(io.BytesIO(build_application(b, c))).pages[0].extract_text().split())
    assert "für Betriebstechnik bei der Elektro Muster GmbH. Meine Begeisterung" in letter


@pytest.mark.parametrize("fach", CASES, ids=[f or "NEUTRAL" for f in CASES])
def test_longest_case_still_fits_or_falls_back(store, fach):
    """Longest name + longest specialty + a 35-word sentence: one page, never an error."""
    from pypdf import PdfReader
    c = company(fach)
    c.firma_im_satz = "bei der " + LONG
    c.firmensatz = " ".join(["Schaltanlagenbau"] * 34) + "."
    c.firmensatz_kurz = "Ihre Schaltanlagen für Stadtwerke sprechen mich an."
    c.satz_status, c.sicherheit = "ok", "hoch"
    pdf = PdfReader(io.BytesIO(build_application(store.get("elektroniker"), c)))
    assert len(pdf.pages) == 9 and c.satz_used in ("lang", "kurz", "")


def test_the_letter_is_the_same_for_every_specialty(store):
    from pypdf import PdfReader
    b = store.get("elektroniker")
    texts = set()
    for fach in CASES:
        letter = text_of(PdfReader(io.BytesIO(build_application(b, company(fach, name="Elektro Muster GmbH")))).pages[0])
        titel = f"Elektroniker für {fach}" if fach else "Elektroniker"
        texts.add(letter.replace(titel, "TITEL"))
    assert len(texts) == 1                                                       # only the title differs


# -- 1.20: Bachelor + anabin ----------------------------------------------------

def test_bachelor_and_anabin_only_for_the_job_and_pflege(tmp_path):
    from bereiche import ANABIN, add_bachelor_anlagen
    root = tmp_path / "data" / "bereiche"
    elektro = ["Lebenslauf", "ÖSD-Zertifikat B2", "Abiturzeugnis mit Notenübersicht", "Praktikumszeugnisse"]
    old = {"elektroniker": (elektro, 0), "elektroniker_job": (elektro, 0),
           "pflege": (["Lebenslauf", "ÖSD-Zertifikat B2", "Bachelorzeugnis", "Abiturzeugnis mit Notenübersicht"], 0),
           "gastronomie": ([], 0)}
    for key, (anlagen, rev) in old.items():
        (root / key).mkdir(parents=True)
        (root / key / "bereich.json").write_text(json.dumps({"key": key, "name": key, "file_word": key, "titel": key,
                                                             "anlagen": anlagen, "anlagen_rev": rev, "version": 7}),
                                                 encoding="utf-8")
    store = BereichStore(tmp_path / "data")
    assert store.get("elektroniker").anlagen == elektro                          # Ausbildung: unchanged
    assert store.get("elektroniker_job").anlagen == ["Lebenslauf", "ÖSD-Zertifikat B2", "Bachelorzeugnis", ANABIN,
                                                     "Abiturzeugnis mit Notenübersicht", "Praktikumszeugnisse"]
    assert store.get("pflege").anlagen == ["Lebenslauf", "ÖSD-Zertifikat B2", "Bachelorzeugnis", ANABIN,
                                           "Abiturzeugnis mit Notenübersicht"]
    assert store.get("gastronomie").anlagen == []
    b = store.get("elektroniker_job")                                            # removed by hand: stays removed
    b.anlagen = [a for a in b.anlagen if a != ANABIN]
    b.save()
    assert ANABIN not in BereichStore(tmp_path / "data").get("elektroniker_job").anlagen
    assert add_bachelor_anlagen(["Lebenslauf"]) == ["Lebenslauf", "Bachelorzeugnis", ANABIN]


def test_the_1_20_0_mistake_is_undone_for_the_ausbildung(tmp_path):
    from bereiche import ANABIN
    root = tmp_path / "data" / "bereiche" / "elektroniker"
    root.mkdir(parents=True)
    wrong = ["Lebenslauf", "ÖSD-Zertifikat B2", "Abiturzeugnis mit Notenübersicht", "Bachelorzeugnis", ANABIN,
             "Praktikumszeugnisse"]
    (root / "bereich.json").write_text(json.dumps({"key": "elektroniker", "name": "Elektroniker", "file_word": "E",
                                                   "titel": "E", "anlagen": wrong, "anlagen_rev": 1, "version": 7}),
                                       encoding="utf-8")
    job = tmp_path / "data" / "bereiche" / "elektroniker_job"
    job.mkdir()
    (job / "bereich.json").write_text((root / "bereich.json").read_text(encoding="utf-8").replace(
        '"elektroniker"', '"elektroniker_job"'), encoding="utf-8")
    store = BereichStore(tmp_path / "data")
    assert store.get("elektroniker_job").anlagen == ["Lebenslauf", "ÖSD-Zertifikat B2", "Bachelorzeugnis", ANABIN,
                                                     "Abiturzeugnis mit Notenübersicht", "Praktikumszeugnisse"]
    assert BereichStore(tmp_path / "data").get("elektroniker").anlagen == [
        "Lebenslauf", "ÖSD-Zertifikat B2", "Abiturzeugnis mit Notenübersicht", "Praktikumszeugnisse"]


def test_add_pages_appends_the_printout_without_empty_pages(store, tmp_path):
    from pypdf import PdfReader, PdfWriter
    b = store.get("elektroniker")
    before = len(PdfReader(str(b.file("basis"))).pages)
    printout = PdfReader(io.BytesIO(_labelled_pdf(["anabin Status H+"])))
    writer = PdfWriter()
    writer.add_page(printout.pages[0])
    writer.add_blank_page()                                                       # the empty browser page
    source = tmp_path / "anabin.pdf"
    with open(source, "wb") as f:
        writer.write(f)
    assert b.add_pages(source) == 1
    pages = PdfReader(str(b.file("basis"))).pages
    assert len(pages) == before + 1 and text_of(pages[-1]) == "anabin Status H+"
    assert len(list(b.path.glob("basis_vorher_*.pdf"))) == 1
    full = PdfReader(io.BytesIO(build_application(b, company("Betriebstechnik", name="Elektro Muster GmbH"))))
    assert len(full.pages) == before + 2 and text_of(full.pages[-1]) == "anabin Status H+"
    empty = tmp_path / "leer.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    with open(empty, "wb") as f:
        writer.write(f)
    with pytest.raises(ValueError):
        b.add_pages(empty)
