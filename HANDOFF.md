# Handoff – state of the project (for a new Claude Code chat)

Branch: `claude/great-brown-eyx5q1` (everything is committed and pushed).
Run the tests: `python -m pytest -q` (Linux needs `xvfb-run` for the GUI tests;
on Windows they run directly). Expected: all tests pass.

## Two apps in this repository

1. **Bewerbung Attach Assistant** (root folder, `main.py`, version in `config.py`)
   - Attaches the application PDF to the matching Gmail draft and sends it
     (Gmail API, OAuth, token encrypted with DPAPI).
   - Tabs: *Attach* (single PDF, automatic folder watching), *Bulk (many PDFs)*
     (folder of PDFs, or a company list "Run from CSV"), *Bereiche*,
     *Processing history*, *Activity log*.
   - Run from CSV (`pflege_csv.py`): company choice A–D, one application per
     organisation, Gmail "Sent" check per organisation, Anschreiben + PDF,
     draft, attach, send; pause/stop/daily limit/progress; dry-run.
   - Bereiche (`bereiche.py`): Pflegefachmann, Elektroniker, Gastronomie / Hotel
     (+ own ones). Each: own base PDF (application without the Anschreiben),
     signature, letter text, Anlagen, page of the Anschreiben. Stored in the
     app data folder, imported automatically (Bewerbungs_App.html or a
     Bewerbungs_Bereiche*.zip). Personal files are never in the repository.
   - Start tab (1.9): the workflow in 4 steps with "Next: …" hint.
   - Elektroniker (1.9): approved letter per specialty (groups GEB, BT, AUTO,
     MA, GER, NEUTRAL in `bereiche.py`, texts `dass_sie/moeglichkeit/tun/warum`),
     strict detection from the job ad, review window before each run, one-time
     migration (v3) from `Bewerbungs_App_neu.html` + CV file
     `Desktop\bewsystem\Lebenslauf_Elektroniker_NEU.pdf` (wins over
     DATA.cvElektro; difference is reported) → 9 pages; blocked until done.
   - Safety tests (`tests/test_no_send.py`) pin which Gmail calls exist and where.

2. **Ausbildung Job Finder** (`jobfinder/`): collects listings from the
   Jobsuche der Bundesagentur für Arbeit (Elektroniker Ausbildung, Elektroniker
   jobs, Pflegefachmann Ausbildung), captcha alert (never solved
   automatically), import of saved lists, website contact check.

## Open points (next steps)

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
