"""GUI workflow tests: the real Tk application driven programmatically.

Runs with a display (on Linux CI: xvfb-run).  Modal dialogs are replaced by
scripted answers through the App's ask_*/show_* methods.
"""

import gc

import pytest

tk = pytest.importorskip("tkinter")

from database import STATUS_DRY_RUN, STATUS_SUCCESS  # noqa: E402
from fakes import FakeGmailService  # noqa: E402
from gmail_client import GmailClient  # noqa: E402
from matching_engine import MULTIPLE, NO_MATCH, SINGLE_STRONG  # noqa: E402
import mime_samples as ms  # noqa: E402


def _display_available():
    try:
        root = tk.Tk()
        root.destroy()
        return True
    except tk.TclError:
        return False


pytestmark = pytest.mark.skipif(not _display_available(), reason="no display available")


class Script:
    """Records dialogs and returns scripted answers."""

    def __init__(self):
        self.infos, self.warnings, self.errors, self.questions, self.confirms = [], [], [], [], []
        self.answer_yes = True
        self.confirm = True
        self.company = None
        self.pick_draft = None


@pytest.fixture
def make_app(config, db, backend, folder):
    apps = []

    def _make(auto_check=False):
        from gui import App
        config.watch_folder = folder
        config.auto_check = auto_check
        config.auto_send = False
        script = Script()

        def factory(paths, token_store, **kwargs):
            return GmailClient(FakeGmailService(backend), account_email=backend.account, num_retries=0)

        app = App(config, db, gmail_factory=factory, auto_connect=False)
        app.show_info = lambda msg, title="": script.infos.append(msg)
        app.show_warning = lambda msg, title="": script.warnings.append(msg)
        app.show_error = lambda msg, title="": script.errors.append(msg)

        def ask_yes_no(msg, title="", warning=False):
            script.questions.append(msg)
            return script.answer_yes

        def ask_confirm_plan(plan, match, manual):
            script.confirms.append((plan, match, manual))
            return script.confirm

        app.ask_yes_no = ask_yes_no
        app.ask_confirm_plan = ask_confirm_plan
        app.ask_company = lambda filename, explanation, initial: script.company
        app.ask_pick_draft = lambda matches: script.pick_draft(matches) if script.pick_draft else None
        apps.append(app)
        return app, script

    yield _make
    for app in apps:
        try:
            app._on_close()
        except tk.TclError:
            pass
    apps.clear()
    gc.collect()  # free Tk objects on the main thread, never on a worker thread


def connect(app):
    app.connect_gmail(interactive=False)
    app.wait_until_idle()
    assert app.gmail is not None


def state(widget):
    return "disabled" if widget.instate(["disabled"]) else "normal"


def test_full_workflow_dry_run_then_live(make_app, backend, make_pdf, db):
    target = backend.add_draft(ms.alternative_draft("Bewerbung - Trompetter GmbH", "bewerbung@trompetter.de"))
    other = backend.add_draft(ms.alternative_draft("Bewerbung Siemens", "jobs@siemens.com"))
    original = backend.raw_of(target)
    other_original = backend.raw_of(other)
    make_pdf("Amine_Haouam_Ausbildung_Elektroniker_Trompetter.pdf", age=60)
    app, script = make_app()

    assert state(app.confirm_button) == "disabled"
    connect(app)
    assert "amine.test@gmail.com" in app.gmail_pill.cget("text")

    app.scan_newest()
    app.wait_until_idle()
    assert app.company == "Trompetter"
    assert app.pdf_labels["company"].cget("text") == "Trompetter"
    assert app.outcome.status == SINGLE_STRONG
    assert app.selected_match.draft.draft_id == target
    assert "bewerbung@trompetter.de" in app.detail_labels["recipient"].cget("text")
    assert state(app.confirm_button) == "normal"
    assert app.confirm_button.cget("text") == "Confirm (Dry Run)"

    # Dry run (default): nothing changes in Gmail.
    app.confirm_and_attach()
    app.wait_until_idle()
    assert app.last_result.status == STATUS_DRY_RUN
    assert backend.raw_of(target) == original
    assert backend.method_calls("drafts.update") == []
    plan, match, manual = script.confirms[-1]
    assert plan.pdf.name.endswith("Trompetter.pdf") and not manual

    # Live mode.
    app.dry_run_var.set(False)
    app._on_dry_run_toggled()
    assert app.confirm_button.cget("text") == "Confirm and Attach"
    app.confirm_and_attach()
    app.wait_until_idle()
    assert app.last_result.status == STATUS_SUCCESS, app.last_result.message
    assert [a.filename for a in app.gmail.get_draft_info(target).attachments] == \
        ["Amine_Haouam_Ausbildung_Elektroniker_Trompetter.pdf"]
    assert backend.raw_of(other) == other_original      # other drafts untouched
    assert backend.forbidden == []
    assert app.current_pdf is None                      # workflow reset after success
    assert len(app.history_tree.get_children()) == 2    # dry run + success
    assert db.list_history()[0].status == STATUS_SUCCESS


def test_declining_final_confirmation_changes_nothing(make_app, backend, make_pdf):
    target = backend.add_draft(ms.alternative_draft("Bewerbung - Trompetter GmbH", "bewerbung@trompetter.de"))
    original = backend.raw_of(target)
    make_pdf("Amine_Haouam_Ausbildung_Elektroniker_Trompetter.pdf", age=60)
    app, script = make_app()
    app.dry_run_var.set(False)
    app._on_dry_run_toggled()
    connect(app)
    app.scan_newest()
    app.wait_until_idle()
    script.confirm = False
    app.confirm_and_attach()
    app.wait_until_idle()
    assert backend.raw_of(target) == original
    assert backend.method_calls("drafts.update") == []
    assert app.last_result is None


def test_multiple_matches_require_explicit_selection(make_app, backend, make_pdf):
    a = backend.add_draft(ms.alternative_draft("Bewerbung Trompetter", "jobs@trompetter.de"))
    backend.add_draft(ms.alternative_draft("Nachfrage Trompetter", "info@trompetter.de"))
    make_pdf("Amine_Haouam_Ausbildung_Elektroniker_Trompetter.pdf", age=60)
    app, _script = make_app()
    connect(app)
    app.scan_newest()
    app.wait_until_idle()
    assert app.outcome.status == MULTIPLE
    assert app.selected_match is None
    assert state(app.confirm_button) == "disabled"      # nothing chosen automatically
    assert len(app.tree.get_children()) == 2
    # user selects a row
    for item, match in app._tree_items.items():
        if match.draft.draft_id == a:
            app.tree.selection_set(item)
    app.update()
    assert app.selected_match.draft.draft_id == a
    assert state(app.confirm_button) == "normal"


def test_no_match_blocks_until_manual_selection(make_app, backend, make_pdf):
    unrelated = backend.add_draft(ms.alternative_draft("Bewerbung Siemens", "jobs@siemens.com"))
    make_pdf("Amine_Haouam_Ausbildung_Elektroniker_Trompetter.pdf", age=60)
    app, script = make_app()
    connect(app)
    app.scan_newest()
    app.wait_until_idle()
    assert app.outcome.status == NO_MATCH
    assert state(app.confirm_button) == "disabled"
    assert "Nothing will be attached" in app.banner.cget("text")

    # Manual intervention: user picks the unrelated draft and confirms the warning.
    script.pick_draft = lambda matches: next(m for m in matches if m.draft.draft_id == unrelated)
    script.answer_yes = False
    app.select_another_draft()
    assert app.selected_match is None                   # warning declined -> still blocked
    script.answer_yes = True
    app.select_another_draft()
    assert app.selected_match.draft.draft_id == unrelated
    assert state(app.confirm_button) == "normal"
    app.confirm_and_attach()
    app.wait_until_idle()
    _plan, _match, manual = script.confirms[-1]
    assert manual is True                               # final dialog shows the extra warning


def test_reject_match(make_app, backend, make_pdf):
    backend.add_draft(ms.alternative_draft("Bewerbung Trompetter", "jobs@trompetter.de"))
    make_pdf("Amine_Haouam_Ausbildung_Elektroniker_Trompetter.pdf", age=60)
    app, _script = make_app()
    connect(app)
    app.scan_newest()
    app.wait_until_idle()
    assert app.outcome.status == SINGLE_STRONG
    app.reject_match()
    assert app.outcome.status == NO_MATCH
    assert app.selected_match is None
    assert state(app.confirm_button) == "disabled"


def test_unparseable_filename_asks_for_company(make_app, backend, make_pdf):
    target = backend.add_draft(ms.alternative_draft("Bewerbung bei Bosch", "karriere@bosch.de"))
    make_pdf("Bewerbung_Bosch_final.pdf", age=60)
    app, script = make_app()
    connect(app)
    script.company = "Bosch"
    app.scan_newest()
    app.wait_until_idle()
    assert app.company == "Bosch"
    assert app.selected_match.draft.draft_id == target


def test_unparseable_filename_cancelled_stops(make_app, backend, make_pdf):
    backend.add_draft(ms.alternative_draft("Bewerbung bei Bosch", "karriere@bosch.de"))
    make_pdf("Bewerbung_Bosch_final.pdf", age=60)
    app, script = make_app()
    connect(app)
    script.company = None
    app.scan_newest()
    app.wait_until_idle()
    assert app.company is None
    assert app.drafts is None                            # Gmail was not even searched
    assert state(app.confirm_button) == "disabled"


def test_duplicate_attachment_offers_marking_processed(make_app, backend, make_pdf, config, db, folder):
    path = make_pdf("Amine_Haouam_Ausbildung_Elektroniker_Trompetter.pdf", age=60)
    backend.add_draft(ms.mixed_draft_with_attachment("Bewerbung Trompetter", "jobs@trompetter.de",
                                                     path.read_bytes(), path.name))
    app, script = make_app()
    connect(app)
    app.scan_newest()
    app.wait_until_idle()
    app.confirm_and_attach()
    app.wait_until_idle()
    assert any("already attached" in q for q in script.questions)
    assert backend.method_calls("drafts.update") == []
    from file_scanner import FileScanner
    assert FileScanner(db, config.scanner).scan(folder).selected is None


def test_forced_dry_run_cannot_be_disabled(config, db, backend):
    from gui import App
    app = App(config, db, force_dry_run=True, auto_connect=False,
              gmail_factory=lambda *a, **k: GmailClient(FakeGmailService(backend)))
    try:
        app.dry_run_var.set(False)
        app._on_dry_run_toggled()
        assert app.dry_run_active
        assert app.dry_run_check.instate(["disabled"])
    finally:
        app._on_close()
        del app
        gc.collect()


def test_dialogs_render_and_settings_save(make_app, backend, make_pdf, config):
    """Instantiate every dialog (non-modally) and exercise the settings logic."""
    from gui import CompanyDialog, DraftPickerDialog, PdfPickerDialog, SettingsDialog
    backend.add_draft(ms.alternative_draft("Bewerbung Trompetter", "jobs@trompetter.de"))
    make_pdf("Amine_Haouam_Ausbildung_Elektroniker_Trompetter.pdf", age=60)
    app, _script = make_app()
    connect(app)
    app.scan_newest()
    app.wait_until_idle()

    company = CompanyDialog(app, "x.pdf", "explanation", "Trompetter")
    company.var.set("  Barth   und Kerner  ")
    company._ok()
    assert company.result == "Barth und Kerner"

    picker = DraftPickerDialog(app, app.outcome.all_matches, set(), "Trompetter")
    first = picker.tree.get_children()[0]
    picker.tree.selection_set(first)
    picker._choose()
    assert picker.result.draft.subject == "Bewerbung Trompetter"

    candidates = app._make_scanner().list_candidates(app.current_pdf.path.parent)
    pdf_picker = PdfPickerDialog(app, candidates)
    pdf_picker.tree.selection_set(pdf_picker.tree.get_children()[0])
    pdf_picker._choose()
    assert pdf_picker.result == app.current_pdf.path

    settings = SettingsDialog(app, config)
    settings.vars["job_titles"].set("Elektroniker, Mechatroniker , Elektroniker für Betriebstechnik")
    settings.vars["min_file_age_seconds"].set("5,5")
    settings._save()
    assert settings.result is True
    assert config.filename_parser["job_titles"] == ["Elektroniker", "Mechatroniker", "Elektroniker für Betriebstechnik"]
    assert config.scanner["min_file_age_seconds"] == 5.5


def enable_auto(app, *, send, live):
    app.auto_check_var.set(True)
    app._on_auto_toggled()
    app.auto_send_var.set(send)
    app._on_auto_send_toggled()
    app.dry_run_var.set(not live)
    app._on_dry_run_toggled()


def auto_tick(app):
    app._auto_tick()
    app.wait_until_idle()
    app.wait_until_idle()  # the scan may chain the draft search and the attachment


def test_auto_check_finds_new_pdf_without_scan_click(make_app, backend, make_pdf):
    target = backend.add_draft(ms.alternative_draft("Bewerbung - Trompetter GmbH", "bewerbung@trompetter.de"))
    app, _script = make_app()
    enable_auto(app, send=False, live=True)
    connect(app)
    auto_tick(app)
    assert app.current_pdf is None                      # empty folder: nothing happens
    make_pdf("Amine_Haouam_Ausbildung_Elektroniker_Trompetter.pdf", age=60)
    auto_tick(app)
    assert app.company == "Trompetter"
    assert app.selected_match.draft.draft_id == target
    assert backend.method_calls("drafts.update") == []  # without auto-send it waits for the click
    auto_tick(app)                                      # no new scan while a PDF is pending
    assert app.current_pdf is not None


@pytest.fixture
def chimes(monkeypatch):
    import gui
    played = []
    monkeypatch.setattr(gui, "play_success_sound", lambda fallback=None: played.append(True))
    return played


def test_auto_send_without_any_click_and_chime(make_app, backend, make_pdf, db, chimes):
    backend.add_draft(ms.alternative_draft("Bewerbung Siemens", "jobs@siemens.com"))
    target = backend.add_draft(ms.alternative_draft("Bewerbung - Trompetter GmbH", "bewerbung@trompetter.de"))
    app, script = make_app()
    script.answer_yes = True                            # confirms enabling auto-send once
    enable_auto(app, send=True, live=True)
    connect(app)
    make_pdf("Amine_Haouam_Ausbildung_Elektroniker_Trompetter.pdf", age=30)
    auto_tick(app)
    assert [s["draft_id"] for s in backend.sent] == [target]
    assert chimes == [True]                             # success sound
    assert script.confirms == [] and script.infos == script.warnings == script.errors == []
    assert "Last sent" in app.banner.cget("text")
    assert db.list_history()[0].send_status == "sent"
    assert app.history_tree.get_children()
    auto_tick(app)                                      # nothing is sent twice
    assert len(backend.sent) == 1 and chimes == [True]


def test_auto_waiting_is_shown_without_dialog(make_app, backend, make_pdf, chimes):
    app, script = make_app()
    enable_auto(app, send=True, live=True)
    connect(app)
    make_pdf("Amine_Haouam_Ausbildung_Elektroniker_Trompetter.pdf", age=30)
    auto_tick(app)
    text = app.banner.cget("text")
    assert "Latest PDF" in text and "no drafts in Gmail yet" in text
    assert app.current_pdf is None and backend.sent == [] and chimes == []
    assert script.infos == script.warnings == script.errors == script.questions[1:] == []
    # The draft is written afterwards -> sent on the next check.
    backend.add_draft(ms.alternative_draft("Bewerbung - Trompetter GmbH", "bewerbung@trompetter.de"))
    app._auto_sender._next_try.clear()
    auto_tick(app)
    assert len(backend.sent) == 1 and chimes == [True]


def test_auto_check_keeps_buttons_usable(make_app, backend, make_pdf):
    app, _script = make_app()
    enable_auto(app, send=True, live=True)
    connect(app)
    make_pdf("Amine_Haouam_Ausbildung_Elektroniker_Trompetter.pdf", age=30)
    app._auto_tick()
    assert state(app.scan_button) == "normal"           # no flicker every few seconds
    app.wait_until_idle()


def test_auto_send_failure_shows_no_dialog(make_app, backend, make_pdf, chimes):
    from fakes import http_error
    backend.add_draft(ms.alternative_draft("Bewerbung - Trompetter GmbH", "bewerbung@trompetter.de"))
    backend.fail_before["drafts.send"] = [http_error(400, "invalidArgument", "Invalid To header")]
    app, script = make_app()
    enable_auto(app, send=True, live=True)
    connect(app)
    make_pdf("Amine_Haouam_Ausbildung_Elektroniker_Trompetter.pdf", age=30)
    auto_tick(app)
    assert script.warnings == script.errors == [] and chimes == []
    assert "Needs your attention" in app.banner.cget("text")
    assert app.db.list_history()[0].send_status == "failed"


def test_auto_send_in_dry_run_sends_nothing(make_app, backend, make_pdf, chimes):
    target = backend.add_draft(ms.alternative_draft("Bewerbung - Trompetter GmbH", "bewerbung@trompetter.de"))
    original = backend.raw_of(target)
    app, _script = make_app()
    enable_auto(app, send=True, live=False)
    connect(app)
    make_pdf("Amine_Haouam_Ausbildung_Elektroniker_Trompetter.pdf", age=30)
    auto_tick(app)
    auto_tick(app)
    assert backend.sent == [] and backend.raw_of(target) == original and chimes == []
    assert len([r for r in app.db.list_history() if r.status == STATUS_DRY_RUN]) == 1


def test_enabling_auto_send_needs_confirmation(make_app):
    app, script = make_app()
    script.answer_yes = False
    app.auto_send_var.set(True)
    app._on_auto_send_toggled()
    assert not app.send_enabled
    assert app.config_obj.auto_send is False


def test_manual_confirm_with_send_enabled_sends(make_app, backend, make_pdf):
    backend.add_draft(ms.alternative_draft("Bewerbung Trompetter", "jobs@trompetter.de"))
    backend.add_draft(ms.alternative_draft("Nachfrage Trompetter", "info@trompetter.de"))
    app, script = make_app()
    enable_auto(app, send=True, live=True)
    app.auto_check_var.set(False)
    connect(app)
    make_pdf("Amine_Haouam_Ausbildung_Elektroniker_Trompetter.pdf", age=60)
    app.scan_newest()
    app.wait_until_idle()
    item = next(iter(app._tree_items))
    app.tree.selection_set(item)
    app.update()
    assert app.confirm_button.cget("text") == "Confirm, Attach and Send"
    app.confirm_and_attach()
    app.wait_until_idle()
    assert len(backend.sent) == 1 and len(script.confirms) == 1


def test_batch_sends_every_new_pdf_one_after_another(make_app, backend, make_pdf, chimes):
    import time
    barth = backend.add_draft(ms.alternative_draft("Bewerbung Barth und Kerner", "info@barth-kerner.de"))
    trompetter = backend.add_draft(ms.alternative_draft("Bewerbung - Trompetter GmbH", "bewerbung@trompetter.de"))
    app, script = make_app()
    enable_auto(app, send=True, live=True)
    connect(app)
    app._get_auto_sender().since = time.time() - 3600
    make_pdf("Amine_Haouam_Ausbildung_Elektroniker_Barth_und_Kerner_GmbH.pdf", age=40)
    make_pdf("Amine_Haouam_Ausbildung_Elektroniker_Trompetter.pdf", age=30)
    auto_tick(app)                                       # the first one ...
    deadline = time.time() + 5
    while len(backend.sent) < 2 and time.time() < deadline:
        app.update()                                     # ... and the next one right away
        app.wait_until_idle()
        time.sleep(0.01)
    assert [s["draft_id"] for s in backend.sent] == [barth, trompetter]
    assert chimes == [True, True]
    assert "every new PDF" in app.banner.cget("text")
    assert script.infos == script.warnings == script.errors == []


def test_batch_mode_can_be_switched_off(make_app, config):
    app, _script = make_app()
    assert app.auto_batch_var.get() is True
    app.auto_batch_var.set(False)
    app._on_auto_batch_toggled()
    assert config.data["auto_batch"] is False
    from config import Config
    assert Config.load(config.paths).data["auto_batch"] is False


def test_gmail_reconnects_by_itself_and_sends(make_app, backend, make_pdf, chimes, config):
    """Gmail could not be reached (e.g. Windows just started, Wi-Fi not up
    yet): automatic mode connects again by itself - no restart needed."""
    from fakes import FakeGmailService
    from gmail_client import GmailNetworkError
    from secure_storage import TokenStore
    TokenStore(config.paths.token_file).save("{}")             # a saved sign-in exists
    target = backend.add_draft(ms.alternative_draft("Bewerbung - Trompetter GmbH", "bewerbung@trompetter.de"))
    app, _script = make_app()
    attempts = []

    def flaky_factory(paths, token_store, **kwargs):
        attempts.append(kwargs["interactive"])
        if len(attempts) == 1:
            raise GmailNetworkError("Network error: no connection")
        return GmailClient(FakeGmailService(backend), account_email=backend.account, num_retries=0)

    app.gmail_factory = flaky_factory
    enable_auto(app, send=True, live=True)
    make_pdf("Amine_Haouam_Ausbildung_Elektroniker_Trompetter.pdf", age=30)
    app._reconnect_at = 0
    auto_tick(app)                                            # offline: not connected
    assert app.gmail is None and "connecting again automatically" in app.banner.cget("text")
    app._reconnect_at = 0
    auto_tick(app)                                            # online again: connected
    assert app.gmail is not None
    auto_tick(app)                                            # ... and the e-mail goes out
    assert [s["draft_id"] for s in backend.sent] == [target] and chimes == [True]
    assert attempts == [False, False]                         # never a browser sign-in


def test_no_reconnect_without_saved_sign_in(make_app, config):
    app, _script = make_app()
    calls = []
    app.gmail_factory = lambda *a, **k: calls.append(k) or None
    enable_auto(app, send=False, live=True)
    app._reconnect_at = 0
    auto_tick(app)
    assert calls == [] and "Gmail sign-in needed" in app.banner.cget("text")


def _pump(app, until, timeout=15):
    import time
    deadline = time.time() + timeout
    while not until() and time.time() < deadline:
        app.update()
        time.sleep(0.02)
    app.update()
    return until()


def test_bulk_tab_runs_one_by_one_with_pause_and_progress(make_app, backend, make_pdf, chimes, config):
    def gastro(word):
        return ms.alternative_draft("Bewerbung um einen Ausbildungsplatz zum Hotelfachmann (m/w/d)",
                                    f"info@hotel{word.lower()}x.de",
                                    body_plain=f"gerne möchte ich mich um einen Ausbildungsplatz zum Hotelfachmann "
                                               f"(m/w/d) bei {word} bewerben. Mit freundlichen Grüßen")
    ids = [backend.add_draft(gastro(w)) for w in ("Alpha", "Beta", "Gamma")]
    for n, w in enumerate(("Alpha", "Beta", "Gamma", "Fehlt")):
        make_pdf(f"Amine_Haouam_Ausbildung_Gastronomie_{w}.pdf", age=100 - n)
    app, script = make_app()
    app.dry_run_var.set(False)
    app._on_dry_run_toggled()
    connect(app)
    app.bulk_delay_var.set(0)
    app.bulk_start_run()
    assert _pump(app, lambda: len(backend.sent) >= 1)
    app.bulk_toggle_pause()                                      # pause after the current e-mail
    assert "PAUSED" in app.bulk_state_label.cget("text")
    _pump(app, lambda: not app._bulk_in_flight)
    paused_at = len(backend.sent)
    _pump(app, lambda: False, timeout=1)
    assert len(backend.sent) == paused_at                        # nothing happens while paused
    app.bulk_toggle_pause()                                      # continue
    assert _pump(app, lambda: app._bulk_state == "finished")
    assert [s["draft_id"] for s in backend.sent] == ids
    assert "4 of 4 PDFs done (100 %)" in app.bulk_big.cget("text")
    counts = app.bulk_counts.cget("text")
    assert "Sent: 3" in counts and "No draft: 1" in counts and "Remaining: 0" in counts
    rows = [app.bulk_tree.item(i)["values"] for i in app.bulk_tree.get_children()]
    assert len(rows) == 4 and rows[0][3] == "kein Entwurf"
    assert script.errors == script.warnings == []


def test_bulk_stop_and_automatic_mode_waits(make_app, backend, make_pdf, chimes):
    for w in ("Eins", "Zwei", "Drei"):
        backend.add_draft(ms.alternative_draft("Bewerbung", f"info@{w.lower()}-hotel.de",
                                               body_plain=f"Ich möchte mich bei {w} bewerben, mit Grüßen."))
        make_pdf(f"Amine_Haouam_Ausbildung_Gastronomie_{w}.pdf", age=100)
    app, _script = make_app()
    app.dry_run_var.set(False)
    app._on_dry_run_toggled()
    connect(app)
    app.bulk_delay_var.set(30)                                   # long pause between e-mails
    app.bulk_start_run()
    assert _pump(app, lambda: len(backend.sent) == 1 and not app._bulk_in_flight)
    _pump(app, lambda: "next e-mail in" in app.bulk_state_label.cget("text"), timeout=2)
    assert app._bulk_active and "next e-mail in" in app.bulk_state_label.cget("text")
    app._auto_now()                                              # automatic mode does not interfere
    assert not app._auto_running
    app.bulk_stop_run()
    _pump(app, lambda: False, timeout=0.5)
    assert app._bulk_state == "stopped" and len(backend.sent) == 1 and not app._bulk_active


def test_bulk_tab_runs_a_csv_list(make_app, backend, chimes, tmp_path):
    pytest.importorskip("reportlab")
    import test_pflege_csv as t
    csv_file = tmp_path / "liste.csv"
    csv_file.write_text(t.HEADER + "\n" + "\n".join(t.ROWS[:4]) + "\n", encoding="utf-8-sig")
    app, script = make_app()
    pflege = app.bereiche.get("pflege")
    pflege.file("basis").write_bytes(t._pdf(5))
    pflege.file("unterschrift").write_bytes(t._png())
    app.dry_run_var.set(False)
    app._on_dry_run_toggled()
    connect(app)
    app.bulk_delay_var.set(0)
    app.bulk_source_var.set("csv")
    app.bulk_csv_var.set(str(csv_file))
    app.bulk_bereich_var.set("Pflegefachmann")
    app.bulk_start_run()
    assert _pump(app, lambda: app._bulk_state == "finished", timeout=30)
    assert len(backend.sent) == 3 and len(backend.created) == 3        # 2 of the 4 rows: one organisation
    assert "Sent: 3" in app.bulk_counts.cget("text")
    assert script.errors == script.warnings == []


def test_bereiche_tab_edits_and_saves(make_app, tmp_path):
    import test_pflege_csv as t
    app, script = make_app()
    names = list(app.bereich_list.get(0, "end"))
    assert any("Pflegefachmann" in n for n in names) and any("Gastronomie" in n for n in names)
    app.bereich_list.selection_clear(0, "end")
    app.bereich_list.selection_set([i for i, n in enumerate(names) if "Gastronomie" in n][0])
    app._bereich_show()
    assert "NOT READY" in app.bereich_status.cget("text")
    app.bereich_text.insert("1.0", "erster Absatz bei {firma}.\n\nzweiter Absatz.")
    app.bereich_anlagen.insert("1.0", "- Lebenslauf\nZeugnisse")
    app._bereich_save()
    gastro = app.bereiche.get("gastronomie")
    assert gastro.paragraphs == ["erster Absatz bei {firma}.", "zweiter Absatz."]
    assert gastro.anlagen == ["Lebenslauf", "Zeugnisse"]
    gastro.file("basis").write_bytes(t._pdf(3))
    gastro.file("unterschrift").write_bytes(t._png())
    app._bereich_refresh_list("gastronomie")
    assert "READY" in app.bereich_status.cget("text") and "NOT" not in app.bereich_status.cget("text")


def test_bulk_tab_curates_a_raw_list(make_app, backend, tmp_path):
    pytest.importorskip("openpyxl")
    import test_pflege_csv as t
    csv_file = tmp_path / "rohliste.csv"
    csv_file.write_text(t.HEADER + "\n" + "\n".join(t.ROWS) + "\n", encoding="utf-8-sig")
    backend.earlier_sent.append("info@klinikum-nord.de")
    app, script = make_app()
    connect(app)
    app.bulk_csv_var.set(str(csv_file))
    app.bulk_curate()
    assert _pump(app, lambda: "Curated:" in app.bulk_state_label.cget("text") or "failed" in app.bulk_state_label.cget("text"))
    assert "Gmail 'Sent' checked" in app.bulk_state_label.cget("text")
    assert (tmp_path / "rohliste_Pflegefachmann_kuratiert.xlsx").exists()
    assert app.bulk_csv_var.get().endswith("rohliste_Pflegefachmann_kuratiert.csv") and app.bulk_source_var.get() == "csv"
    curated = (tmp_path / "rohliste_Pflegefachmann_kuratiert.csv").read_text(encoding="utf-8-sig")
    # written to klinikum-nord.de before: the whole organisation is out (both rows)
    assert "klinikum-nord.de" not in curated and "Pflegeheim Sonne" in curated


def test_curated_files_are_named_per_bereich(make_app, tmp_path):
    app, script = make_app()
    pflege, elektro = app.bereiche.get("pflege"), app.bereiche.get("elektroniker")
    job = app.bereiche.get("elektroniker_job")
    raw = tmp_path / "liste.csv"
    assert app._curated_paths(raw, pflege)[1].name == "liste_Pflegefachmann_kuratiert.csv"
    assert app._curated_paths(raw, elektro)[1].name == "liste_Elektroniker_kuratiert.csv"
    assert app._curated_paths(raw, job)[1].name == "liste_Elektroniker_Job_kuratiert.csv"
    again = tmp_path / "liste_Elektroniker_kuratiert.csv"                     # curating a curated list again
    assert app._curated_paths(again, elektro)[1].name == "liste_Elektroniker_kuratiert.csv"
    assert app._curated_paths(tmp_path / "liste_kuratiert.csv", pflege)[1].name == "liste_Pflegefachmann_kuratiert.csv"
    assert app._bereich_from_name("pflege_ausbildung_Elektroniker_kuratiert.csv").key == "elektroniker"
    assert app._bereich_from_name("x_Elektroniker_Job_kuratiert.csv").key == "elektroniker_job"


def test_list_of_another_bereich_needs_a_yes(make_app, tmp_path):
    app, script = make_app()
    csv_file = tmp_path / "pflege_ausbildung_2026-12-01.csv"
    csv_file.write_text("name;email\n", encoding="utf-8")
    app.bulk_bereich_var.set("Elektroniker")
    app.bulk_csv_var.set(str(csv_file))
    script.answer_yes = False
    app.bulk_curate()
    assert not list(tmp_path.glob("*_kuratiert.*"))                           # stopped, nothing written
    assert any("looks like a Pflegefachmann list" in q for q in script.questions)


def test_elektroniker_run_shows_specialties_first(make_app, backend, tmp_path, monkeypatch):
    pytest.importorskip("reportlab")
    import json
    import test_elektroniker as te
    import test_pflege_csv as t
    app, script = make_app()
    te._new_app(tmp_path)
    assert app.bereiche.migrate_elektroniker([tmp_path])
    csv_file = tmp_path / "elektro.csv"
    csv_file.write_text(t.HEADER + "\nElektro A;Elektroinstallation;Str. 1, 70173 Stuttgart;;bewerbung@a.de;;yes;"
                        "Ausbildung Elektroniker Betriebstechnik;https://x;;0;;\nElektro B;Elektroinstallation;"
                        "Str. 2, 70173 Stuttgart;;bewerbung@b.de;;yes;Ausbildung Elektroniker (m/w/d);https://y;;0;;\n",
                        encoding="utf-8-sig")
    connect(app)                                              # dry-run stays ON: nothing is sent
    app.bulk_delay_var.set(0)
    app.bulk_source_var.set("csv")
    app.bulk_csv_var.set(str(csv_file))
    app.bulk_bereich_var.set("Elektroniker")
    shown = []
    monkeypatch.setattr(app, "ask_specialties", lambda companies: shown.append(
        {c.email: c.fach for c in companies}) or None)
    app.bulk_start_run()
    assert shown == [{"bewerbung@a.de": "Betriebstechnik", "bewerbung@b.de": ""}]
    assert app._bulk is None                                  # cancelled: nothing started
    monkeypatch.setattr(app, "ask_specialties", lambda companies: {
        "bewerbung@a.de": "Betriebstechnik", "bewerbung@b.de": "Automatisierungstechnik"})
    app.bulk_start_run()
    assert _pump(app, lambda: app._bulk_state == "finished", timeout=30)
    saved = json.loads((app.bereiche.get("elektroniker").path / "fachrichtungen.json").read_text(encoding="utf-8"))
    assert saved == {"bewerbung@b.de": "Automatisierungstechnik"}          # only the correction
    assert backend.sent == [] and backend.created == []
    states = {i.company: i.state for i in app._bulk.items}
    assert states == {"Elektro A": "dry_run", "Elektro B": "dry_run"}


def test_specialty_dialog_changes_selected_rows(make_app):
    import gui
    from pflege_csv import Company
    app, _script = make_app()
    companies = [Company(name="A", email="a@x.de", priority="A", fach="Betriebstechnik", reason="Stellenanzeige: x"),
                 Company(name="B", email="b@x.de", priority="C", fach="", reason="Pflegeheim")]
    dialog = gui.SpecialtyDialog(app, companies, app.fonts)
    dialog.tree.selection_set(["b@x.de"])
    dialog.choice.set("Geräte und Systeme")
    dialog.apply()
    assert dialog.tree.set("b@x.de", "fach") == "Geräte und Systeme"
    dialog.accept()
    assert dialog.result == {"a@x.de": "Betriebstechnik", "b@x.de": "Geräte und Systeme"}


def test_start_page_guides_step_by_step(make_app, backend, tmp_path, monkeypatch):
    pytest.importorskip("reportlab")
    import test_pflege_csv as t
    app, script = make_app()
    assert app.notebook.select() == str(app.start_tab)                 # opens on the Start page
    app._start_refresh()
    assert app.start_next.cget("text") == "Next: Connect Gmail (step 1)."
    assert app.start_go.instate(["disabled"])
    connect(app)
    app._start_refresh()
    assert app.start_next.cget("text") == "Next: Choose the company list (step 2)."
    csv_file = tmp_path / "pflege_liste.csv"
    csv_file.write_text(t.HEADER + "\n" + "\n".join(t.ROWS[:2]) + "\n", encoding="utf-8-sig")
    import gui
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **k: str(csv_file))
    app._start_choose_list()                                             # Bereich comes from the file name
    assert app.bulk_bereich_var.get() == "Pflegefachmann"
    app._start_refresh()
    assert "Set up 'Pflegefachmann'" in app.start_next.cget("text")
    pflege = app.bereiche.get("pflege")
    pflege.file("basis").write_bytes(t._pdf(5))
    pflege.file("unterschrift").write_bytes(t._png())
    app._start_list_changed()
    assert _pump(app, lambda: "applications" in app.start_analysis.cget("text"), timeout=10)
    assert "2 with e-mail" in app.start_analysis.cget("text")
    assert app.start_next.cget("text").startswith("Ready") and not app.start_go.instate(["disabled"])
    assert "test run" in app.start_go.cget("text")                       # dry-run stays on
    script.answer_yes = False
    app.start_really.set(True)
    app._start_really_toggled()                                          # "Really send?" -> no
    assert app.dry_run_active and not app.start_really.get()
    app.bulk_delay_var.set(0)
    app._start_go()
    assert _pump(app, lambda: app._bulk_state == "finished", timeout=30)
    assert backend.sent == [] and backend.created == []
    assert "PDFs done (100 %)" in app.start_progress.cget("text") + app.start_state.cget("text")
    assert len(app.start_tree.get_children()) == 2                      # results shown on the same page
    app.show_tab(app.log_tab)
    assert app.notebook.select() == str(app.more_tab) and app.more_notebook.select() == str(app.log_tab)


def test_start_page_shows_why_elektroniker_is_blocked(make_app):
    app, _script = make_app()
    app.bulk_bereich_var.set("Elektroniker")
    app._start_refresh()
    texts = [w.cget("text") for row in app.start_bereich_frame.winfo_children() for w in row.winfo_children()
             if isinstance(w, tk.ttk.Label)]
    assert any("Elektroniker update" in text for text in texts)


def test_each_bereich_remembers_its_own_list(make_app, tmp_path, monkeypatch):
    import gui
    app, _script = make_app()
    pflege_csv = tmp_path / "pflege_ausbildung_2026-12-01.csv"
    elektro_csv = tmp_path / "elektro-ausbildung_baden-wuerttemberg.csv"
    job_csv = tmp_path / "elektroniker_jobs_2026-12-01.csv"
    for f in (pflege_csv, elektro_csv, job_csv):
        f.write_text("name;email\n", encoding="utf-8")
    for f, expected in ((pflege_csv, "Pflegefachmann"), (elektro_csv, "Elektroniker"), (job_csv, "Elektroniker Job")):
        monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda f=f, **k: str(f))
        app._start_choose_list()
        assert app.bulk_bereich_var.get() == expected
    for name, expected in (("Pflegefachmann", pflege_csv), ("Elektroniker", elektro_csv),
                           ("Elektroniker Job", job_csv)):
        app.bulk_bereich_var.set(name)
        app._bereich_changed()
        assert app.bulk_csv_var.get() == str(expected)
    assert app.config_obj.data["bereich_lists"]["elektroniker_job"] == str(job_csv)
    app.bulk_bereich_var.set("Gastronomie / Hotel")                       # nothing used yet -> empty
    app._bereich_changed()
    assert app.bulk_csv_var.get() == ""


def test_job_finder_sentences_are_checked_before_the_run(make_app, backend, tmp_path, monkeypatch):
    pytest.importorskip("reportlab")
    import gui
    import test_pflege_csv as t
    app, _script = make_app()
    b = app.bereiche.get("pflege")
    b.file("basis").write_bytes(t._pdf(5))
    b.file("unterschrift").write_bytes(t._png())
    path = tmp_path / "pflege_satz.csv"
    row = t._satz_row()
    path.write_text(";".join(row) + "\n" + ";".join(row.values()) + "\n", encoding="utf-8-sig")
    connect(app)                                              # dry-run stays ON: nothing is sent
    app.bulk_delay_var.set(0)
    app.bulk_source_var.set("csv")
    app.bulk_csv_var.set(str(path))
    app.bulk_bereich_var.set("Pflegefachmann")
    shown = []
    monkeypatch.setattr(app, "ask_sentences", lambda companies: shown.append([c.firmensatz for c in companies]))
    app.bulk_start_run()
    assert shown == [[t.SATZ]] and app._bulk is None         # cancelled: nothing started
    monkeypatch.setattr(app, "ask_sentences", lambda companies: True)
    app.bulk_start_run()
    assert _pump(app, lambda: app._bulk_state == "finished", timeout=30)
    assert backend.sent == [] and backend.created == []
    assert [i.state for i in app._bulk.items] == ["dry_run"]
    dialog = gui.SentenceDialog(app, app._bulk.items[0].data and [app._bulk.items[0].data])
    first = dialog.tree.get_children()[0]
    assert dialog.tree.set(first, "used") == "ja" and dialog.tree.set(first, "satz") == t.SATZ
    dialog.accept()
    assert dialog.result is True
