# Handoff – state of the project (for a new Claude Code chat)

Branch: `claude/great-brown-eyx5q1` (everything is committed and pushed).
Run the tests: `python -m pytest -q` (Linux needs `xvfb-run` for the GUI tests;
on Windows they run directly). Expected: all tests pass.

## Two apps in this repository

1. **Bewerbung Attach Assistant** (root folder, `main.py`, version in `config.py`)
   - Attaches the application PDF to the matching Gmail draft and sends it
     (Gmail API, OAuth, token encrypted with DPAPI).
   - Default window (1.14): `webapp.py` (local HTTP server + token, `Run`
     drives CsvRunner in a thread, `Controller` = everything the page can do)
     and `web/index.html` (own design: navy sidebar, Fraunces + Manrope in
     `web/fonts`, OFL). Opens in its own pywebview window (WebView2, 1.15;
     file dialogs = `WebviewDialogs`); fallback: Edge/Chrome app mode with
     `QUIET_BROWSER_FLAGS` and its own profile in the data folder. Update:
     `updater.py` compares `APP_VERSION` with GitHub, the Update button runs
     install.ps1 with BEWERBUNG_UPDATE_DIR/PID (waits, installs, restarts). Tests: `tests/test_webapp.py`. `--classic` or the
     sidebar link opens the Tk window (`gui.py`).
   - Classic window tabs (1.10): *▶ Apply* (whole workflow on one page: steps 1–4 left,
     5 Go + progress + results right), *Bereiche*, *History*, *More*
     (single PDF → draft, folder of PDFs / run details, activity log).
   - Run from CSV (`pflege_csv.py`): input is the CSV of the finder app
     (Maps finder format, or the Job Finder export - mapped in `from_job_finder`).
     Company choice A–D; every address with an e-mail is a target (only the
     same address twice is merged); Gmail "Sent" check per address. Option
     "one application per organisation" (off by default) = per e-mail domain.
     The list is analysed as soon as it is chosen; the Bereich is guessed
     from the file name ("elektro…job…" → Elektroniker Job). Last list is
     remembered per Bereich (config `bereich_lists`). Anschreiben + PDF, draft, attach, send;
     pause/stop/daily limit/progress; dry-run.
   - Bereiche (`bereiche.py`): Pflegefachmann, Elektroniker, Elektroniker Job
     (job lists; needs its own letter + files), Gastronomie / Hotel
     (+ own ones). Each: own base PDF (application without the Anschreiben),
     signature, letter text, Anlagen, page of the Anschreiben. Stored in the
     app data folder, imported automatically (Bewerbungs_App.html or a
     Bewerbungs_Bereiche*.zip). Personal files are never in the repository.
   - Elektroniker (1.9): approved letter per specialty (groups GEB, BT, AUTO,
     MA, GER, NEUTRAL in `bereiche.py`, texts `dass_sie/moeglichkeit/tun/warum`),
     strict detection from the job ad, review window before each run, one-time
     migration (v3) from `Bewerbungs_App_neu.html` + CV file
     `Desktop\bewsystem\Lebenslauf_Elektroniker_NEU.pdf` (wins over
     DATA.cvElektro; difference is reported) → 9 pages; blocked until done.
   - Safety tests (`tests/test_no_send.py`) pin which Gmail calls exist and where.
   - 1.16: new e-mail body (all Bereiche), greeting rules for e-mail and
     Anschreiben (`firmen.py`, `vornamen.py`), company-name cleaning + article
     ("beim …"/"bei der …"), website check with 60-day cache (`website.py`),
     always one application per organisation (domain or name+town), contact
     warning, no-training skip, Gmail bounce scan (table `bounced_addresses`).
   - 1.17: Job Finder company sentences (`firmensatz.py`): own paragraph after
     the opening one (Elektroniker: replaces the dass_sie paragraph), short
     sentence in the e-mail, strict rules (ok + hoch/mittel + clean text),
     page-overflow fallback kurz → neutral, side file merge, review dialogs.
     The stored paragraph texts are unchanged (done at build time).
   - 1.18: new Elektroniker letter text (user's, version 5, old kept as
     bereich_v4.json); {firma_im_satz} at the end of P1 (optional placeholder);
     firmensatz + "Ich freue mich darauf, während meiner Ausbildung {moeglichkeit}."
     replaces the dass_sie paragraph.
   - 1.19: one Elektroniker letter for all specialties (dass_sie paragraph
     removed, version 7); only {titel} differs; finder sentence = own paragraph.
     The Anschreiben paragraph texts were NOT changed – the user will rewrite
     them later.
   - 1.20: Bereiche "Add pages" appends a PDF to basis.pdf (blank pages skipped,
     backup basis_vorher_*.pdf). 1.20.1: "Bachelorzeugnis" + "anabin-Auszug
     (Universität Guelma, Status H+)" only in Elektroniker Job (before the
     Abitur) and Pflege, NOT in the Elektroniker Ausbildung (`anlagen_rev` 2
     removes them there). CVs/base PDFs are the user's own files, never in git.
   - 1.21: Elektroniker Job = direct employment. job_mode Bereich: the user's
     job letter (JOB_PARAGRAPHS, job_version 1), {stelle} (firmensatz.stelle_of),
     {konkreter_aspekt} (firmensatz.aspekt_ok, finder column; clause dropped
     when missing), JOB_BODY. 1.21.1 (job_version 2): Anlagen as a dash list
     again; _build_job_application falls back to one line, then no aspect. Job runs skip Ausbildung-applied
     companies as LEAD ("Job-Lead (später)") - until the user says to apply
     there as a job; earlier "Bewerbung als" mails count as already applied.
   - 1.21.2: update card always visible + "Check again"; 1.21.3: date without "Tébessa, ".
   - 1.22: newer JobFinder columns (pflege_csv.is_finder_row: `passung`, or
     `prioritaet` without the app's own `grund`). prioritaet A/B/C (empty=C,
     sorted by passung), D + set `status` skipped (FINDER_D / STATUS_SET),
     finder_address (email_bewerbung > email > ad_email), ONLINE skip from
     `<list>_stellen.csv` (firmensatz.merge_online_links), anrede column exact
     (finder_anrede, anrede_fixed - _prepare never overrides), stellenbezeichnung,
     firma_offiziell, Kennziffer/Referenznummer (firmensatz.reference_of,
     values["betreff_zusatz"], bereiche.with_reference/mail_text), review
     `check` column + D / online lists (webapp.Controller._check). 1.22.1: after a
     real send, mark_sent_in_list writes "beworben <date>" into an empty
     `status` (atomic, BOM/; kept, name-checked; original of a _kuratiert
     copy by name).
   - 1.23: read_csv adds row["_line"] (file row; status write-back via
     Company.file_row), filters `beste_stelle` = "ja" (any "ja" or a *_stellen
     file), mark_status_elsewhere (LIST_FOLDERS filled by webapp; skips
     *_firmensaetze) -> STATUS_ELSEWHERE; finder_address = email > ad_email;
     bounces of finder rows never fall back (Company.alternativen shown);
     Company.aspekt_auto; decide(): "später" = no firmensatz. Keys starting
     with "_" are never written to the curated CSV/workbook.
   - 1.24: Elektroniker Job = the user's new letter (JOB_PARAGRAPHS, job_version 3; the stored text
     is replaced once, backup bereich_job_v<n>.json). Company aspect given up: {konkreter_aspekt}
     is only used if an own text still contains it (uses_aspekt); no firmensatz_kurz in JOB_BODY.
     CV (Führerschein Klasse B, H+ next to the university) is the user's own PDF - not in git.
   - 1.25: JobFinder rules (user's spec, Dec 2026): read_csv/dict_rows fix rows with an unquoted ";"
     (fix_overflow: extra cells back into notes); "Guten Tag <Name>," anrede accepted exactly;
     address "70173 Stuttgart" (no street) parsed; arbeitsagentur.de never a recipient (usable);
     no e-mail + no online form -> POST list (address/phone) + "Make letters for post"
     (post_letters, no e-mail); D rows approved per Bereich (d_freigabe.json, sent with the B
     rows); after a bounce next_address() takes other_emails (contact name > bewerb/karriere/
     personal/job > rest); status "beworben" + status_date YYYY-MM-DD (column added if missing);
     {stelle} in the job letter text (job_version 4); notes about Arbeitsagentur/ZAV or a
     different e-mail shown in the check column.
   - 1.25.1: firmensatz.one_title: {stelle} is ONE title ("Elektriker/Elektromonteur/… (m/w/d)"
     -> "Elektriker (m/w/d)"; "/in" and "Energie-/…" are no lists) - letter, Betreff, e-mail.
   - 1.25.2: no "(m/w/d)" (or w/m/d, gn*, m/w/d) in {stelle}: letter, Betreff, e-mail (firmensatz.no_gender).
   - 1.25.3: job e-mail = the first short text again (1.21): no reference sentence in the e-mail
     (Kennziffer/Referenznummer only in the Betreff and the letter's subject line).
   - 1.25.4: job e-mail: "Für ein Vorstellungsgespräch stehe ich Ihnen gerne zur Verfügung." instead of
     "Ich bin ab sofort verfügbar." (user's wish).
   - 1.25.5: job e-mail = the user's text ("gerne möchte ich mich um eine Stelle als {stelle}
     {bei_firma} bewerben. / Im Anhang ... / Online-Vorstellungsgespräch ..."), no phone line.
   - 1.25.6: NEVER "Guten Tag" (user's rule, all Bereiche): greeting() with unknown gender and a
     "Guten Tag ..." anrede column -> "Sehr geehrte Damen und Herren," (z. Hd. line keeps the name);
     firmen.sehr_geehrte() checks every e-mail and letter greeting right before it is used.
   - 1.22.2: clean PDF names (pflege_csv.safe_name: no {placeholders}, ae/oe/ue,
     only letters/digits/-/_; job_file_word: "Elektroniker für {fach}" -> "Elektroniker").

2. **Ausbildung Job Finder** (`jobfinder/`): collects listings from the
   Jobsuche der Bundesagentur für Arbeit (Elektroniker Ausbildung, Elektroniker
   jobs, Pflegefachmann Ausbildung), captcha alert (never solved
   automatically), import of saved lists, website contact check.

## Open points (next steps)

- **Anschreiben texts:** the user will rewrite them; only the greeting and
  "bei {firma}" → right article are filled in by code.
- Curation's Gmail check per domain does not yet ignore bounced addresses
  (the send run does).

- **Elektroniker:** not yet checked with the real `Bewerbungs_App_neu.html`
  (it was not available in the cloud session). On the PC: start the app,
  tab *Bereiche* → Elektroniker should show "Elektroniker update: ok", then
  *Preview PDF* and check all 9 pages. Compare the letter layout with `build()`
  of `Bewerbungs_App_neu.html` (subject size is 12.5 pt; old app used 14).
- The user has **not confirmed the internship tasks in the CV** – do not start
  a real Elektroniker run before that. Dry-run stays on.
- **Gastronomie / Hotel** Bereich still needs its base PDF, signature and
  letter text (tab *Bereiche*).
- Rules from the user: never send e-mails or create Gmail drafts while
  developing; keep Pflege and Gastronomie unchanged unless asked; keep personal
  files (CV, certificates, signature, company lists) out of the repository
  (`ausgabe/` is git-ignored).

## Install / update on Windows

```
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://raw.githubusercontent.com/Aminehaouam/gmailpy/claude/great-brown-eyx5q1/install.ps1 | iex"
```
Job Finder: same with `jobfinder/install_jobfinder.ps1`.
