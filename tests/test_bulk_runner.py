"""Bulk mode: thousands of PDFs and drafts, one by one."""

import time

import mime_samples as ms
from bulk_runner import AMBIGUOUS, NO_COMPANY, NO_DRAFT, NOT_READY, PENDING, SENT, BulkRunner
from fakes import http_error

JOB = "Fachmann für Restaurants und Veranstaltungsgastronomie"


def body(word):
    return (f"Sehr geehrte Damen und Herren,\n\ngerne möchte ich mich um einen Ausbildungsplatz zum {JOB} "
            f"(m/w/d) bei {word} bewerben.\n\nMit freundlichen Grüßen\nAmine Haouam")


def add_draft(backend, word, to=None, text=None, subject=None):
    raw = ms.alternative_draft(subject if subject is not None else f"Bewerbung um einen Ausbildungsplatz zum {JOB} (m/w/d)",
                               to if to is not None else f"info@hotel-{word.lower()}x.de",
                               body_plain=text if text is not None else body(word))
    return backend.add_draft(raw)


def runner(gmail, db, config):
    config.data["bulk_delay_seconds"] = 0
    return BulkRunner(gmail, db, config.data)


def pdf_name(word):
    return f"Amine_Haouam_Ausbildung_Gastronomie_{word}.pdf"


def run_all(r, dry_run=False):
    results = []
    while not r.done:
        results.append(r.step(dry_run))
    return results


def test_many_pdfs_each_into_its_own_draft(gmail, db, config, backend, folder, make_pdf):
    words = [f"Betrieb{i:03d}" for i in range(60)]
    ids = {w: add_draft(backend, w) for w in words}
    for i in range(20):                                       # unrelated drafts
        add_draft(backend, f"Anderer{i}", text=body(f"Anderer{i}"))
    for n, w in enumerate(words):
        make_pdf(pdf_name(w), age=1000 - n)
    r = runner(gmail, db, config)
    assert r.scan(folder) == 60
    assert r.load_drafts() == 80
    run_all(r)
    assert r.counts()[SENT] == 60
    assert [s["draft_id"] for s in backend.sent] == [ids[w] for w in words]     # oldest PDF first
    assert r.scan(folder) == 0                                 # nothing left after a restart


def test_what_does_not_fit_is_skipped_with_reason(gmail, db, config, backend, folder, make_pdf):
    add_draft(backend, "Doppel")
    add_draft(backend, "Doppel", to="jobs@doppelhaus.de")
    add_draft(backend, "Leer", subject="")
    add_draft(backend, "Gut")
    for w in ("Fehlt", "Doppel", "Leer", "Gut"):
        make_pdf(pdf_name(w), age=100)
    make_pdf("Lebenslauf.pdf", age=100)
    r = runner(gmail, db, config)
    r.scan(folder)
    r.load_drafts()
    run_all(r)
    states = {i.path.name: i.state for i in r.items}
    assert states[pdf_name("Fehlt")] == NO_DRAFT and states[pdf_name("Doppel")] == AMBIGUOUS
    assert states[pdf_name("Leer")] == NOT_READY and states["Lebenslauf.pdf"] == NO_COMPANY
    assert states[pdf_name("Gut")] == SENT and len(backend.sent) == 1


def test_skipped_ones_can_be_retried_after_writing_drafts(gmail, db, config, backend, folder, make_pdf):
    make_pdf(pdf_name("Spaet"), age=100)
    r = runner(gmail, db, config)
    r.scan(folder)
    r.load_drafts()
    run_all(r)
    assert r.items[0].state == NO_DRAFT
    add_draft(backend, "Spaet")
    assert r.retry_skipped() == 1 and r.items[0].state == PENDING
    r.load_drafts()
    run_all(r)
    assert r.items[0].state == SENT


def test_network_problem_pauses_and_tries_the_same_pdf_again(gmail, db, config, backend, folder, make_pdf):
    add_draft(backend, "Netz")
    make_pdf(pdf_name("Netz"), age=100)
    r = runner(gmail, db, config)
    r.scan(folder)
    r.load_drafts()
    backend.fail_before["drafts.update"] = [TimeoutError("timed out")]
    first = r.step(False)
    assert first.retry_same and first.pause_seconds == 20 and not r.done
    second = r.step(False)
    assert second.item.state == SENT and r.done


def test_rate_limit_waits_longer(gmail, db, config, backend, folder, make_pdf):
    add_draft(backend, "Limit")
    make_pdf(pdf_name("Limit"), age=100)
    r = runner(gmail, db, config)
    r.scan(folder)
    r.load_drafts()
    backend.fail_before["drafts.update"] = [http_error(429, "rateLimitExceeded", "Too many")]
    assert r.step(False).pause_seconds == 60


def test_daily_limit(gmail, db, config):
    config.data["bulk_daily_limit"] = 2
    r = runner(gmail, db, config)
    assert r.limit_wait() == 0
    for n in range(2):
        rid = db.start_operation(pdf_filename=f"{n}.pdf", pdf_path=f"/x/{n}.pdf", sha256=f"s{n}", file_size=1,
                                 file_mtime=1.0, company_name="X", draft_id="d", draft_message_id="m",
                                 draft_subject="s", draft_recipients="r", status="success", finished=True)
        db.set_send_result(rid, "sent", message_id="m")
    assert r.sent_last_24h() == 2
    assert 23 * 3600 < r.limit_wait() <= 24 * 3600 + 120


def test_draft_with_pdf_inside_and_edited_draft(gmail, db, config, backend, folder, make_pdf):
    inside = make_pdf(pdf_name("Drin"), age=100)
    backend.add_draft(ms.mixed_draft_with_attachment(f"Bewerbung zum {JOB}", "info@drin-hotel.de",
                                                     inside.read_bytes(), pdf_name("Drin"), body_plain=body("Drin")))
    edited = add_draft(backend, "Neu")
    make_pdf(pdf_name("Neu"), age=90)
    r = runner(gmail, db, config)
    r.scan(folder)
    r.load_drafts()
    backend.edit_draft_externally(edited, ms.alternative_draft(
        f"Bewerbung zum {JOB}", "info@hotel-neux.de", body_plain=body("Neu") + "\nP.S. geändert"))
    run_all(r)
    assert r.counts()[SENT] == 2
    assert b"P.S." in backend.sent[1]["raw"]


def test_dry_run_sends_nothing(gmail, db, config, backend, folder, make_pdf):
    add_draft(backend, "Probe")
    make_pdf(pdf_name("Probe"), age=100)
    r = runner(gmail, db, config)
    r.scan(folder)
    r.load_drafts()
    run_all(r, dry_run=True)
    assert backend.sent == [] and r.items[0].state == "dry_run"


def test_index_is_fast_for_thousands(gmail, db, config, backend):
    for i in range(1500):
        add_draft(backend, f"Firma{i:04d}")
    r = runner(gmail, db, config)
    r.load_drafts()
    start = time.time()
    for i in range(0, 1500, 15):
        draft, state, _ = r.choose(f"Firma{i:04d}")
        assert draft is not None, state
    assert time.time() - start < 5
