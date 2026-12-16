"""Newer JobFinder lists (1.22.0): prioritaet/passung/status, the anrede
column, stellenbezeichnung, Kennziffer/Referenznummer, firma_offiziell,
the address order and "online bewerben" from <list>_stellen.csv."""

import io

import pytest

pytest.importorskip("reportlab")
pytest.importorskip("pypdf")

from bereiche import BereichStore, aspekt_sentence, build_application, fill, letter_values, mail_text  # noqa: E402
from pflege_csv import (FINDER_D, ONLINE, STATUS_SET, CsvRunner, read_csv, select_companies,  # noqa: E402
                        write_curated_csv, curate)
from test_pflege_csv import _pdf, _png  # noqa: E402

ASPEKT = "Ihre Mitarbeitenden regelmäßig in Schulungen zu neuer Gebäudetechnik weiterbilden"
COLUMNS = ["name", "email", "email_bewerbung", "ad_email", "other_emails", "address", "website", "ad_title", "ad_url",
           "prioritaet", "passung", "status", "anrede", "stellenbezeichnung", "referenznummer", "ba_referenznummer",
           "firma_offiziell", "konkreter_aspekt", "aspekt_fakt", "aspekt_quelle", "pruefen", "spricht_dagegen",
           "alle_stellen", "contact", "phone", "notes"]


def row(**kw):
    data = {k: "" for k in COLUMNS}
    data.update(name="Elektro Muster GmbH", email="info@elektro-muster.de", address="Weg 1, 70173 Stuttgart",
                website="https://elektro-muster.de", ad_title="Elektroniker (m/w/d) - Vollzeit",
                ad_url="https://jobs.example/1", prioritaet="A", passung="90",
                anrede="Sehr geehrte Frau Klein,", stellenbezeichnung="Elektroniker für Betriebstechnik (m/w/d)")
    data.update(kw)
    return data


@pytest.fixture
def job(tmp_path):
    b = BereichStore(tmp_path / "data").get("elektroniker_job")
    b.file("basis").write_bytes(_pdf(10))
    b.file("unterschrift").write_bytes(_png())
    return b


def select(rows, b=None, reasons=None):
    from pflege_csv import bereich_rules
    return select_companies(rows, [], reasons if reasons is not None else {}, **bereich_rules(b))[0]


# -- which companies ----------------------------------------------------------------

def test_priority_order_d_status_and_empty_priority(job):
    reasons = {}
    rows = [row(name="B Firma", email="a@b-firma.de", prioritaet="B", passung="95"),
            row(name="A Niedrig", email="a@a-niedrig.de", prioritaet="A", passung="70"),
            row(name="A Hoch", email="a@a-hoch.de", prioritaet="A", passung="88"),
            row(name="Alte Zeile", email="a@alt.de", prioritaet="", passung=""),
            row(name="Zeitarbeit X", email="a@zeit.de", prioritaet="D", spricht_dagegen="Zeitarbeit"),
            row(name="Schon Erledigt", email="a@erledigt.de", status="beworben 03.12.")]
    chosen = select(rows, job, reasons)
    assert [(c.name, c.priority) for c in chosen] == [("A Hoch", "A"), ("A Niedrig", "A"), ("B Firma", "B"),
                                                     ("Alte Zeile", "C")]
    assert reasons[4] == f"{FINDER_D}; Zeitarbeit" and reasons[5] == f"{STATUS_SET}: beworben 03.12."
    assert chosen[0].reason == "JobFinder A, Passung 88" and "Initiativbewerbung" in chosen[3].reason


def test_address_order_never_guesses(job):
    first = select([row(email="info@m.de", email_bewerbung="jobs@m.de", ad_email="hr@m.de")], job)[0]
    assert first.email == "info@m.de"                   # email is already the best address (spec 2)
    only_ad = select([row(email="", ad_email="hr@m.de", other_emails="chef@m.de")], job)[0]
    assert only_ad.email == "hr@m.de"
    assert select([row(email="", other_emails="chef@m.de")], job) == []          # never another address


def test_no_address_but_online_form_goes_to_the_online_list(job, tmp_path):
    main = tmp_path / "elektro-job.csv"
    main.write_text(";".join(COLUMNS) + "\n" + ";".join(row(email="")[k] for k in COLUMNS) + "\n",
                    encoding="utf-8-sig")
    (tmp_path / "elektro-job_stellen.csv").write_text(
        "name;ad_url;bewerbung_online\nElektro Muster GmbH;https://jobs.example/1;https://muster.de/apply\n",
        encoding="utf-8-sig")
    reasons = {}
    assert select(read_csv(main), job, reasons) == []
    assert reasons[0] == f"{ONLINE}: https://muster.de/apply"


# -- the letter and the e-mail ---------------------------------------------------------

def test_anrede_column_is_used_exactly_and_never_guessed(job):
    c = select([row(anrede="Sehr geehrter Herr Özdemir,")], job)[0]
    assert c.anrede == "Sehr geehrter Herr Özdemir," and c.line2 == "z. Hd. Herrn Özdemir" and c.anrede_fixed
    neutral = select([row(anrede="")], job)[0]
    assert neutral.anrede == "Sehr geehrte Damen und Herren," and neutral.line2 == "Personalabteilung"
    named = select([row(anrede="Sehr geehrte Damen und Herren,", contact="Roland Müller (Geschäftsführung)")], job)[0]
    assert named.anrede == "Sehr geehrte Damen und Herren," and named.line2 == "z. Hd. Roland Müller"   # no Herr


def test_stellenbezeichnung_kennziffer_and_firma_offiziell(job):
    c = select([row(referenznummer="E-2026-17", ba_referenznummer="10000-123", firma_offiziell="Elektro Muster GmbH & Co. KG",
                    konkreter_aspekt=ASPEKT)], job)[0]
    values = letter_values(job, c)
    assert values["stelle"] == "Elektroniker für Betriebstechnik" and c.name == "Elektro Muster GmbH & Co. KG"
    subject = fill(job.mail_subject, values).strip() + values["betreff_zusatz"]
    assert subject == "Bewerbung als Elektroniker für Betriebstechnik – Kennziffer E-2026-17"
    body = mail_text(job, c)
    assert "E-2026-17" not in body and "Stellenanzeige" not in body           # 1.25.3: only in the Betreff
    assert "10000-123" not in body and "  " not in body
    from pypdf import PdfReader
    text = " ".join(PdfReader(io.BytesIO(build_application(job, c))).pages[0].extract_text().split())
    assert "Kennziffer E-2026-17" in text and "Sehr geehrte Frau Klein," in text and ASPEKT not in text


def test_ba_number_empty_title_and_initiative(job):
    c = select([row(stellenbezeichnung="", ba_referenznummer="10000-123")], job)[0]
    values = letter_values(job, c)
    assert values["stelle"] == "Elektroniker" and values["betreff_zusatz"] == " – Referenznummer 10000-123"
    assert "10000-123" not in mail_text(job, c)                                  # only in the Betreff
    initiative = select([row(prioritaet="C", referenznummer="X1")], job)[0]
    values = letter_values(job, initiative)
    assert values["stelle"] == "Elektroniker" and values["betreff_zusatz"] == ""
    assert "X1" not in mail_text(job, initiative)


def test_no_aspekt_sentence_without_the_placeholder(job):
    c = select([row(konkreter_aspekt=ASPEKT)], job)[0]
    assert aspekt_sentence(job, c) == ""                     # 1.24: the job letter has no aspect any more


def test_review_shows_what_to_check(job):
    import webapp
    c = select([row(konkreter_aspekt=ASPEKT, aspekt_fakt="Schulungen jeden Monat", aspekt_quelle="https://m.de/team",
                    pruefen="Führerschein Klasse B nötig", referenznummer="7")], job)[0]
    shown = webapp.Controller._check(job, c)
    assert shown["prio"] == "A" and shown["passung"] == 90 and shown["anrede"] == "Sehr geehrte Frau Klein,"
    assert shown["betreff"].endswith("– Kennziffer 7") and shown["pruefen_hits"] == ["Führerschein"]
    assert shown["satz"] == "" and not shown["aspekt_used"]
    assert "Führerschein" not in mail_text(job, c)


def test_old_lists_keep_their_greeting_logic(tmp_path):
    main = tmp_path / "liste.csv"
    main.write_text("name;email;contact;address\nHeim A;info@heim-a.de;Frau Petra Klein;Weg 1, 70173 Stuttgart\n",
                    encoding="utf-8-sig")
    (tmp_path / "liste_firmensaetze.csv").write_text("name;firmensatz;status\nHeim A;Ein Satz.;ok\n",
                                                     encoding="utf-8-sig")
    c = select_companies(read_csv(main))[0][0]
    assert not c.anrede_fixed and not c.finder_list and c.anrede == "Sehr geehrte Frau Klein,"


def test_curated_finder_list_keeps_one_prioritaet_column(job, tmp_path):
    rows = [row(), row(name="B GmbH", email="a@b.de", prioritaet="B")]
    cur = curate(rows, bereich=job)
    write_curated_csv(cur, tmp_path / "k.csv")
    header = (tmp_path / "k.csv").read_text(encoding="utf-8-sig").split("\n", 1)[0].split(";")
    assert header.count("prioritaet") == 1
    again = select(read_csv(tmp_path / "k.csv"), job)
    assert [(c.name, c.priority) for c in again] == [("Elektro Muster GmbH", "A"), ("B GmbH", "B")]


def test_dry_run_keeps_the_list_anrede(gmail, db, config, backend, folder, job, tmp_path):
    path = tmp_path / "elektro-job.csv"
    path.write_text(";".join(COLUMNS) + "\n" + ";".join(row(anrede="")[k] for k in COLUMNS) + "\n",
                    encoding="utf-8-sig")
    config.data["bulk_delay_seconds"] = 0
    runner = CsvRunner(gmail, db, config.data, path, job, priorities="ABCD")
    runner.scan(folder)
    runner.load_drafts()
    while not runner.done:
        runner.step(True)
    item = runner.items[0]
    assert item.state == "dry_run" and "Sehr geehrte Damen und Herren," in item.detail
    assert backend.sent == [] and backend.created == []


# -- status after a real send --------------------------------------------------------------

def test_status_is_written_only_into_the_empty_cell_of_that_row(tmp_path):
    from pflege_csv import mark_sent_in_list
    path = tmp_path / "liste.csv"
    original = ("name;email;status;notiz\r\nA GmbH;a@a.de;;\"mit ; Semikolon\"\r\n\r\n"
                "B GmbH;b@b.de;mein Status;x\r\nC GmbH;c@c.de;;y\r\n")
    path.write_bytes(b"\xef\xbb\xbf" + original.encode("utf-8"))
    assert mark_sent_in_list(path, 0, "A GmbH", "beworben 14.12.2026") == ""
    assert mark_sent_in_list(path, 1, "B GmbH", "beworben 14.12.2026") == ""      # user's status: kept
    assert "geändert" in mark_sent_in_list(path, 2, "Andere GmbH", "beworben")      # wrong row: nothing
    assert mark_sent_in_list(path, 2, "C GmbH", "beworben 14.12.2026") == ""        # after the blank line
    raw = path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    assert raw.decode("utf-8-sig") == original.replace("a@a.de;;", "a@a.de;beworben 14.12.2026;").replace(
        "c@c.de;;", "c@c.de;beworben 14.12.2026;")
    assert list(tmp_path.glob("*.tmp")) == []


def test_real_send_marks_the_list_and_the_next_run_skips_it(gmail, db, config, backend, folder, job, tmp_path):
    from datetime import date
    path = tmp_path / "elektro-job.csv"
    path.write_text(";".join(COLUMNS) + "\n" + ";".join(row(spricht_dagegen="Notiz bleibt")[k] for k in COLUMNS)
                    + "\n", encoding="utf-8-sig")
    config.data["bulk_delay_seconds"] = 0
    runner = CsvRunner(gmail, db, config.data, path, job, priorities="ABCD")
    runner.scan(folder)
    runner.load_drafts()
    while not runner.done:
        runner.step(False)                                                  # fake Gmail only
    assert runner.items[0].state == "sent" and len(backend.sent) == 1
    rows = read_csv(path)
    assert rows[0]["status"] == "beworben" and rows[0]["status_date"] == f"{date.today():%Y-%m-%d}"
    assert rows[0]["spricht_dagegen"] == "Notiz bleibt"
    reasons = {}
    assert select(rows, job, reasons) == [] and reasons[0].startswith(STATUS_SET)


def test_the_original_list_is_marked_too_when_running_a_curated_copy(tmp_path):
    from pflege_csv import mark_sent_in_list
    path = tmp_path / "liste.csv"
    path.write_text("name;status\nA GmbH;\nB GmbH;\nB GmbH;\n", encoding="utf-8-sig")
    assert mark_sent_in_list(path, -1, "A GmbH", "beworben 1.1.") == ""
    assert "eindeutig" in mark_sent_in_list(path, -1, "B GmbH", "beworben 1.1.")       # two rows: none
    assert path.read_text(encoding="utf-8-sig") == "name;status\nA GmbH;beworben 1.1.\nB GmbH;\nB GmbH;\n"


@pytest.mark.parametrize("titel, firma, expected", [
    ("Elektroniker für {fach}", "FBB Elektronanlagen & Bahnstrom GmbH",
     "Amine_Haouam_Bewerbung_Elektroniker_FBB_Elektronanlagen_Bahnstrom_GmbH.pdf"),
    ("Elektroniker", "Müller-Söhne Elektrotechnik GmbH & Co. KG",
     "Amine_Haouam_Bewerbung_Elektroniker_Mueller-Soehne_Elektrotechnik_GmbH_Co_KG.pdf"),
    ("{titel}", "Weiß / Groß (Zweigstelle)", "Amine_Haouam_Bewerbung_Elektroniker_Weiss_Gross_Zweigstelle.pdf"),
])
def test_clean_file_names(tmp_path, titel, firma, expected):
    from pflege_csv import Company, job_file_word, pdf_path
    c = Company(name=firma, email="a@b.de", priority="A")
    assert pdf_path(tmp_path, c, job_file_word(titel), kind="Bewerbung").name == expected



# -- 1.23: the _stellen file, status in other lists, bounces, automatic aspects ------------------

def _write(path, rows):
    path.write_text(";".join(COLUMNS + ["beste_stelle"]) + "\n" +
                    "".join(";".join(r.get(k, "") for k in COLUMNS + ["beste_stelle"]) + "\n" for r in rows),
                    encoding="utf-8-sig")


def test_stellen_file_sends_only_the_best_opening_and_marks_that_row(gmail, db, config, backend, folder, job,
                                                                     tmp_path):
    lists = tmp_path / "lists"
    lists.mkdir()
    path = lists / "elektro-job_stellen.csv"
    _write(path, [row(ad_title="Zweite Stelle", beste_stelle=""), row(beste_stelle="ja"),
                  row(ad_title="Dritte", beste_stelle="nein")])
    rows = read_csv(path)
    assert len(rows) == 1 and rows[0]["_line"] == "1"
    config.data["bulk_delay_seconds"] = 0
    runner = CsvRunner(gmail, db, config.data, path, job, priorities="ABCD")
    runner.scan(folder)
    runner.load_drafts()
    while not runner.done:
        runner.step(False)                                                  # fake Gmail only
    assert len(backend.sent) == 1
    import csv
    marked = list(csv.DictReader(io.StringIO(path.read_text(encoding="utf-8-sig")), delimiter=";"))
    assert [bool(r["status"]) for r in marked] == [False, True, False]
    assert "_line" not in path.read_text(encoding="utf-8-sig")


def test_status_in_another_list_blocks_the_company(job, tmp_path):
    lists = tmp_path / "lists"
    lists.mkdir()
    _write(lists / "elektro-ausbildung.csv", [row(email="azubi@elektro-muster.de", name="Andere Filiale",
                                                  status="beworben 01.12.2026")])
    _write(lists / "pflege_firmensaetze.csv", [row(name="Heim Zwei GmbH", email="x@heim2.de", status="ok")])
    _write(lists / "elektro-job.csv", [row(), row(name="Heim Zwei GmbH", email="info@heim2.de")])
    reasons = {}
    chosen = select(read_csv(lists / "elektro-job.csv"), job, reasons)
    assert [c.name for c in chosen] == ["Heim Zwei GmbH"]                    # sentence status: not a status
    assert reasons[0].endswith("elektro-ausbildung.csv: beworben 01.12.2026")


def test_after_a_bounce_the_best_other_email_is_used(gmail, db, config, backend, folder, job, tmp_path):
    path = tmp_path / "elektro-job.csv"
    _write(path, [row(other_emails="info@blitz.de zytur@blitz.de bewerbung@blitz.de", contact="Frau Anja Zytur (HR)")])
    db.bounced = lambda: {"info@elektro-muster.de"}
    config.data["bulk_delay_seconds"] = 0
    runner = CsvRunner(gmail, db, config.data, path, job, priorities="ABCD")
    runner.scan(folder)
    runner.load_drafts()
    while not runner.done:
        runner.step(True)
    item = runner.items[0]
    assert item.recipient == "zytur@blitz.de" and item.state != "invalid"       # the contact's own address first
    assert backend.sent == []                                                     # dry run


def test_next_address_order_and_nothing_left():
    from pflege_csv import Company, next_address
    c = Company(name="X", email="a@x.de", priority="A", alternativen="info@x.de karriere@x.de jobs@arbeitsagentur.de")
    assert next_address(c, {"a@x.de"}) == "karriere@x.de"            # bewerb/karriere/personal before info
    assert next_address(c, {"a@x.de", "karriere@x.de", "info@x.de"}) == ""   # never the Arbeitsagentur
    assert next_address(Company(name="X", email="a@x.de", priority="A"), {"a@x.de"}) == ""


def test_overflow_semicolon_stays_in_notes_and_status_stays_empty(job, tmp_path):
    path = tmp_path / "elektro-job.csv"
    path.write_text("prioritaet;passung;name;email;anrede;address;notes;status\n"
                    "A;80;Avanti GmbH;bewerbung@avanti.jobs;Guten Tag Petra Reinholz,;70839 Gerlingen;"
                    "Zeitarbeit (laut Anzeige); same email as: X;\n", encoding="utf-8-sig")
    rows = read_csv(path)
    assert rows[0]["notes"] == "Zeitarbeit (laut Anzeige); same email as: X" and rows[0]["status"] == ""
    c = select(rows, job)[0]
    assert c.city == "70839 Gerlingen" and c.street == "" and c.anrede == "Sehr geehrte Damen und Herren,"


def test_no_email_goes_to_post_never_dropped_and_arbeitsagentur_never(job, tmp_path):
    from pflege_csv import POST, post_letters
    reasons, post = {}, []
    rows = [row(name="Gross GmbH", email="", address="Schuckertstr. 17, 71254 Ditzingen"),
            row(name="ZAV Fall GmbH", email="zav@arbeitsagentur.de", address="70173 Stuttgart")]
    for r in rows:
        r["phone"] = "0711 123"
    from pflege_csv import bereich_rules
    chosen, _ = select_companies(rows, [], reasons, post=post, **bereich_rules(job))
    assert chosen == [] and [c.name for c in post] == ["Gross GmbH", "ZAV Fall GmbH"]
    assert reasons[0].startswith(POST) and "Ditzingen" in reasons[0] and "Tel. 0711 123" in reasons[0]
    path = tmp_path / "liste.csv"
    _write(path, rows)
    made = post_letters(path, job, tmp_path / "post")
    assert len(made) == 2 and all(p.read_bytes().startswith(b"%PDF") for p in made)


def test_approved_d_is_sent_with_b(job):
    rows = [row(name="Vonovia Recruiting DE", prioritaet="D", spricht_dagegen="Name klingt nach Zeitarbeit")]
    reasons = {}
    assert select(rows, job, reasons) == [] and reasons[0].startswith(FINDER_D)
    from pflege_csv import bereich_rules
    c = select_companies(rows, [], {}, allow_d=["Vonovia Recruiting DE"], **bereich_rules(job))[0][0]
    assert c.priority == "B" and "freigegeben" in c.reason


def test_job_title_is_in_the_letter_text(job):
    from bereiche import letter_values
    c = select([row(stellenbezeichnung="Elektroniker im Schaltschrankbau (m/w/d)")], job)[0]
    text = " ".join(PdfReader_text(build_application(job, c)).split())
    assert "ausgeschriebene Stelle als Elektroniker im Schaltschrankbau zu sein" in text
    assert letter_values(job, c)["stelle"] == "Elektroniker im Schaltschrankbau"


def PdfReader_text(data):
    from pypdf import PdfReader
    return PdfReader(io.BytesIO(data)).pages[0].extract_text()


def test_automatic_aspekt_is_marked_and_later_status_means_no_firmensatz(job):
    import webapp
    from firmensatz import decide
    c = select([row(konkreter_aspekt=ASPEKT, aspekt_fakt="automatisch aus den Texten (ohne Claude): Bahnstromanlagen 14×")],
               job)[0]
    assert c.aspekt_auto and not webapp.Controller._check(job, c)["auto"]          # not used: nothing to mark
    assert aspekt_sentence(job, c) == "" and "Bahnstrom" not in mail_text(job, c)
    later = select([row(firmensatz="Ein Satz.", firmensatz_kurz="Kurz.", satz_status="später: kein Key")], job)[0]
    assert decide(later)[0] is False and "Kurz." not in mail_text(job, later)


@pytest.mark.parametrize("title, expected", [
    ("Elektriker/Elektromonteur/Elektroinstallateur (m/w/d)", "Elektriker (m/w/d)"),
    ("Monteur für Medientechnik / Technischer Allrounder (m/w/d)", "Monteur für Medientechnik (m/w/d)"),
    ("Servicetechniker HKLS / Elektro (m/w/d)", "Servicetechniker HKLS (m/w/d)"),
    ("Elektriker oder Elektroniker (m/w/d)", "Elektriker (m/w/d)"),
    ("Elektroniker/in für Betriebstechnik (m/w/d)", "Elektroniker/in für Betriebstechnik (m/w/d)"),
    ("Elektroniker für Energie-/Gebäudetechnik (m/w/d)", "Elektroniker für Energie-/Gebäudetechnik (m/w/d)"),
    ("Elektroniker im Schaltschrankbau (m/w/d)", "Elektroniker im Schaltschrankbau (m/w/d)"),
])
def test_one_job_title_never_a_list(title, expected, job):
    from firmensatz import one_title
    assert one_title(title) == expected
    c = select([row(stellenbezeichnung=title)], job)[0]
    values = letter_values(job, c)
    shown = expected.replace(" (m/w/d)", "")                        # no (m/w/d) in letter, Betreff, e-mail
    assert values["stelle"] == shown and fill(job.mail_subject, values).strip() == f"Bewerbung als {shown}"
    assert f"um eine Stelle als {shown} bei" in mail_text(job, c) and "m/w/d" not in mail_text(job, c)


def test_never_guten_tag_in_any_mail_or_letter(job):
    """The user's rule: every e-mail and letter starts with "Sehr geehrte"."""
    from firmen import sehr_geehrte
    c = select([row(anrede="Guten Tag Marco Zorcic,", contact="Marco Zorcic (Geschäftsführung)")], job)[0]
    assert c.anrede == "Sehr geehrte Damen und Herren," and c.line2 == "z. Hd. Marco Zorcic"
    assert mail_text(job, c).startswith("Sehr geehrte Damen und Herren,\n")
    c.anrede = "Guten Tag Marco Zorcic,"                       # even if something sets it later
    assert mail_text(job, c).startswith("Sehr geehrte Damen und Herren,\n")
    from pypdf import PdfReader
    text = PdfReader(io.BytesIO(build_application(job, c))).pages[0].extract_text()
    assert "Guten Tag" not in text and "Sehr geehrte Damen und Herren," in text
    assert sehr_geehrte("Sehr geehrte Frau Zytur,") == "Sehr geehrte Frau Zytur,"
    assert sehr_geehrte("Hallo Max,") == sehr_geehrte("") == "Sehr geehrte Damen und Herren,"
