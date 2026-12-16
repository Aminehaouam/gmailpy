"""Greeting and company name of one application.

* Greeting ({anrede}, e-mail and Anschreiben):
  - personal address (vorname.nachname@, v.nachname@, nachname@) -> that
    person: "Sehr geehrter Herr Müller," / "Sehr geehrte Frau Müller," when
    the gender is clear (first name or "Frau/Herr" on the website / in the
    list), otherwise "Sehr geehrte Damen und Herren," (never "Guten Tag");
  - general address (info@, bewerbung@ ...) -> the Ausbildung/HR contact of
    the list or the website, otherwise "Sehr geehrte Damen und Herren,".
  Titles are never a name ("Dipl.-Ing. Max Müller" -> "Herr Müller").
* Company name: internal IDs, CamelCase, odd characters and names that are
  only a town are cleaned or marked as unclear (then the real name is taken
  from the website, see website.py), and "bei {firma}" becomes "beim
  Seniorenzentrum St. Anna" / "bei der AWO Kulmbach" / "an der Universität".
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from vornamen import gender_of, is_first_name

GENERIC_GREETING = "Sehr geehrte Damen und Herren,"
GENERIC_LINE2 = "Personalabteilung"

# --------------------------------------------------------------------------
# Names of people
# --------------------------------------------------------------------------

_TITLE = re.compile(
    r"^\(?(dipl|dr|prof|ing|mag|msc|bsc|meng|beng|ma|ba|mba|llm|med|rer|nat|phil|oec|hc|fh|staatl|gepr|geprüft"
    r"|geprüfte|geprüfter|examiniert|examinierte|examinierter|pdl|ihk|hwk|dipl-ing|dr-ing|dipl-kfm|dipl-kffr"
    r"|dipl-päd|dipl-betriebsw|dipl-wirt-ing|sen|jun|jr|sr)\)?$", re.I)

# Words that are a department, a job or a place, never a person's name.
ROLE_WORDS = set("""
info infos kontakt contact mail email e-mail office service services verwaltung zentrale post hallo hello empfang
sekretariat vertrieb sales anfrage anfragen team buero büro bewerbung bewerbungen ausbildung azubi azubis
karriere career careers job jobs personal hr recruiting recruitment personalabteilung personalwesen leitung
geschaeftsfuehrung geschäftsführung gf ceo chef inhaber technik einkauf buchhaltung rechnung rechnungen presse
datenschutz marketing kundenservice kundencenter kundenzentrum support hotline auftrag auftraege aufträge
projekte projekt planung montage lager versand logistik produktion qualitaet qualität werkstatt elektro
haustechnik elektrotechnik heizung sanitaer sanitär solar energie netz netze strom gas wasser stadtwerke
pflege pflegedienst heimleitung pdl pflegedienstleitung verwaltung station wohnbereich haus heim klinik
klinikum praxis schule pflegeschule akademie bildung institut zentrum seniorenzentrum ambulant ambulanter
ansprechpartner ansprechpartnerin abteilung bereich standort filiale niederlassung noreply no-reply webmaster
admin administrator it edv web internet shop order bestellung termine termin dispo disposition notdienst
""".split())


def fold(text: str) -> str:
    """Lowercase, ä -> ae, ß -> ss, accents off: 'Schäfer' == 'schaefer'."""
    text = (text or "").lower().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    text = unicodedata.normalize("NFKD", text)
    return "".join(c for c in text if not unicodedata.combining(c))


def _is_name_word(word: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-zÀ-ÖØ-öø-ÿĀ-žẞ']{2,}(?:-[A-Za-zÀ-ÖØ-öø-ÿĀ-žẞ']{2,})?", word or "")) \
        and fold(word) not in ROLE_WORDS


def _cap(word: str) -> str:
    return "-".join(p[:1].upper() + p[1:].lower() if p.islower() or p.isupper() else p for p in word.split("-"))


@dataclass
class Person:
    first: str = ""         # "" if unknown
    last: str = ""
    gender: str = ""        # "m", "f" or ""
    initial: str = ""       # "M" when the address only has the initial (m.mueller@)

    def key(self) -> str:
        return fold(f"{self.first} {self.last}".strip())


def parse_person(text: str) -> Person | None:
    """'Frau Dr. Petra Klein (Heimleitung)', 'Herr Dipl.-Ing. Max Müller',
    'Max Müller', 'Frau Müller' -> Person (None if it is no person)."""
    text = re.sub(r"\([^)]*\)", " ", text or "")
    text = re.sub(r"[,;|/].*$", "", text).strip()
    words = [w for w in re.split(r"\s+", text) if w]
    gender = ""
    if words and re.fullmatch(r"(?i)frau", words[0]):
        gender, words = "f", words[1:]
    elif words and re.fullmatch(r"(?i)herrn?", words[0]):
        gender, words = "m", words[1:]
    names = []
    for word in words:
        word = word.strip(",:")
        if "." in word or _TITLE.match(word):
            continue                                        # Dr. / Dipl.-Ing. / M.Sc. / B.Eng. / initial M.
        names.append(word)
    if not names or not all(_is_name_word(n) for n in names):
        return None
    last = _cap(names[-1])
    first = _cap(names[0]) if len(names) > 1 else ""
    if not gender and not first:
        return None                                         # "Müller" alone: no person we can address
    return Person(first, last, gender or gender_of(first))


def person_from_address(email: str) -> Person | None:
    """vorname.nachname@ / v.nachname@ / vorname_nachname@ -> Person
    (gender from the first name, '' if unclear).  A single word (nachname@)
    is returned with last only - it counts as a person only if the list or
    the website knows that name (see resolve_greeting)."""
    local = (email or "").split("@", 1)[0].lower()
    if re.search(r"\d", local):
        return None
    parts = [p for p in re.split(r"[._]", local) if p]
    if len(parts) == 2:
        first, last = parts
        if fold(first) in ROLE_WORDS or fold(last) in ROLE_WORDS or len(last) < 2:
            return None
        if not re.fullmatch(r"[a-zäöüß'-]+", first + last):
            return None
        if len(first) == 1:
            return Person("", _cap(last), "", initial=first.upper())
        return Person(_cap(first), _cap(last), gender_of(first))
    if len(parts) == 1 and re.fullmatch(r"[a-zäöüß-]{3,}", parts[0]) and fold(parts[0]) not in ROLE_WORDS:
        return Person("", _cap(parts[0]), "")
    return None


def _same_person(address_person: Person, known: Person, local: str) -> bool:
    if fold(known.last) != fold(address_person.last):
        # nachname@ / vnachname@ written together
        if address_person.first or address_person.initial:
            return False
        joined = fold(local)
        return bool(known.first) and joined in (fold(known.first[0] + known.last), fold(known.first + known.last))
    if address_person.first and known.first:
        return fold(address_person.first) == fold(known.first)
    if address_person.initial and known.first:
        return fold(known.first)[:1] == address_person.initial.lower()
    return True


def resolve_greeting(email: str, list_contact: str = "", website_people: list[Person] | None = None,
                     website_contact: Person | None = None) -> Person | None:
    """The person to greet (None = Damen und Herren).
    website_people: everyone named on the website (for spelling/gender of
    the address' person); website_contact: the one Ausbildung/HR contact."""
    known = [p for p in [parse_person(list_contact)] + list(website_people or []) if p is not None]
    local = (email or "").split("@", 1)[0]
    person = person_from_address(email)
    if person is not None:
        match = next((k for k in known if _same_person(person, k, local) and k.gender), None) \
            or next((k for k in known if _same_person(person, k, local)), None)
        if match is not None:
            return Person(match.first or person.first, match.last,
                          match.gender or gender_of(match.first or person.first), person.initial if not
                          (match.first or person.first) else "")
        if person.first or person.initial:
            return person
        # nachname@ alone: only if the name is known from the list / website
    else:
        for k in known:                                     # vnachname@ / vornamenachname@
            if k.first and fold(local) in (fold(k.first[0] + k.last), fold(k.first + k.last)):
                return k
    if not is_personal_address(email):
        contact = parse_person(list_contact)
        if contact is not None:
            return contact
        if website_contact is not None:
            return website_contact
    return None


def is_personal_address(email: str) -> bool:
    person = person_from_address(email)
    return person is not None and bool(person.first or person.initial)


def greeting(person: Person | None) -> tuple[str, str]:
    """(anrede, line for the address block)."""
    if person is None or not person.last:
        return GENERIC_GREETING, GENERIC_LINE2
    full = " ".join(x for x in (person.first or (person.initial + "." if person.initial else ""), person.last) if x)
    if person.gender == "m":
        return f"Sehr geehrter Herr {person.last},", f"z. Hd. Herrn {full}"
    if person.gender == "f":
        return f"Sehr geehrte Frau {person.last},", f"z. Hd. Frau {full}"
    return GENERIC_GREETING, f"z. Hd. {full}"          # gender unknown: never "Guten Tag" (the user's rule)


def sehr_geehrte(anrede: str) -> str:
    """Last check before every e-mail and letter: the greeting always starts
    with "Sehr geehrte" - anything else becomes "Sehr geehrte Damen und Herren,"."""
    anrede = " ".join((anrede or "").split())
    return anrede if anrede.startswith("Sehr geehrte") and anrede.endswith(",") else GENERIC_GREETING


# --------------------------------------------------------------------------
# Company names
# --------------------------------------------------------------------------

LEGAL = r"(?:gGmbH|GmbH|mbH|AG|KG|KGaA|SE|UG|OHG|GbR|e\.\s?V\.|e\.\s?K\.|eG|PartG|Ltd\.?|Inc\.?)"
_KNOWN_ABBR = {"st.", "co.", "dr.", "e.v.", "e.k.", "str.", "gem.", "ggmbh.", "inc.", "ltd.", "prof.", "hl.",
               "kath.", "ev.", "evang.", "ing.", "dipl.", "u.", "mbh.", "nr.", "gebr.", "sen.", "jun.", "gmbh."}
# Words that make a name a real business name (not only a town)
_BUSINESS = re.compile(
    r"elektr|technik|tech|energie|solar|bau|werk|haus|heim|pflege|klinik|hospital|spital|stift|zentrum|center|"
    r"dienst|service|station|praxis|apotheke|hotel|gasthof|gasthaus|restaurant|stadt|gemeinde|kreis|amt|universit|"
    r"hochschule|schule|akademie|institut|stiftung|verein|verband|diakon|caritas|awo|arbeiterwohlfahrt|drk|asb|"
    r"lebenshilfe|johanniter|malteser|residenz|wohn|senior|gruppe|holding|systeme|anlagen|automation|antrieb|"
    r"maschinen|metall|holz|kunststoff|logistik|handel|gmbh|\bag\b|\bkg\b|\bse\b|e\.v\.|netz|versorg|kraft|"
    r"strom|gas|wasser|labor|fabrik|manufaktur|betrieb|firma|bäckerei|küche|zahn|medizin|reha|kranken",
    re.I)


@dataclass
class CleanName:
    name: str
    unclear: str = ""      # why the name should be checked on the website ("" = fine)


def clean_company_name(raw: str, town: str = "") -> CleanName:
    """'StAnna' -> 'St. Anna', 'AWOKulmbach' -> 'AWO Kulmbach',
    'Küenle Antriebssyst.GmbH&Co.KG' -> unclear (abbreviation), 'Bayreuth'
    -> unclear (only a town)."""
    name = re.sub(r"\s+", " ", (raw or "").replace("­", "")).strip(" ;,|-")
    unclear = ""
    if re.search(r"[;|#@*_{}<>\[\]\\]|\d{4,}", name):
        unclear = "seltsame Zeichen / Nummer im Namen"
    # legal forms: "GmbH&Co.KG" -> "GmbH & Co. KG"
    name = re.sub(r"\s*&\s*", " & ", name)
    name = re.sub(r"\bCo\.\s*KG\b", "Co. KG", name)
    name = re.sub(r"(?<=[a-zäöü])\.(?=(?:GmbH|AG|KG)\b)", ". ", name)
    name = re.sub(r"(?<=\w)(GmbH|gGmbH)\b", r" \1", name) if re.search(r"[a-zäöü](GmbH)\b", name) else name
    has_legal = bool(re.search(rf"(?<!\w){LEGAL}(?!\w)", name))
    words = []
    for word in name.split(" "):
        if re.fullmatch(LEGAL, word) or len(word) < 4:
            words.append(word)
            continue
        if re.search(r"[A-ZÄÖÜ]{2,}[a-zäöüß]+[A-ZÄÖÜ]", word) or re.search(r"[a-zäöüß][A-ZÄÖÜ][a-zäöüß]*[A-ZÄÖÜ]{2,}", word):
            unclear = unclear or "Groß-/Kleinschreibung seltsam"
        # CamelCase: StAnna -> St Anna, AWOKulmbach -> AWO Kulmbach, DiakonieNNO -> Diakonie NNO
        split = re.sub(r"(?<=[a-zäöüß])(?=[A-ZÄÖÜ])", " ", word)
        split = re.sub(r"(?<=[A-ZÄÖÜ])(?=[A-ZÄÖÜ][a-zäöüß]{2,})", " ", split)
        if split != word and not has_legal and not re.fullmatch(r"(Mc|Mac|De|Di|La|Le|Van|Von)[A-Z]\w+", word):
            unclear = unclear or "zusammengeschriebener Name (CamelCase)"
            word = split
        words.append(word)
    name = " ".join(words)
    name = re.sub(r"\bSt\.?\s+(?=[A-ZÄÖÜ])", "St. ", name)
    name = re.sub(r"\bHl\.?\s+(?=[A-ZÄÖÜ])", "Hl. ", name)
    for word in re.findall(r"[A-Za-zÄÖÜäöüß]+\.(?=\s|$|[A-Z])", name):
        if word.lower() not in _KNOWN_ABBR and len(word) > 3:
            unclear = unclear or f"Abkürzung im Namen ('{word}')"
    plain = re.sub(LEGAL, "", name).strip(" &.")
    if " " not in plain and not has_legal and not _BUSINESS.search(plain):
        unclear = unclear or "nur ein Wort / Ort - kein Firmenname"
    if town and fold(plain) == fold(town):
        unclear = unclear or "Name ist nur der Ort"
    if re.search(r"[a-zäöü]{2,}-(frei|neu|alt)$", name):
        unclear = unclear or "seltsame Zeichen / Nummer im Namen"
    return CleanName(re.sub(r"\s+", " ", name).strip(), unclear)


# The noun that decides the article (ending of the first word that is no adjective)
_PLURAL = ("stadtwerke", "werke", "kliniken", "werkstätten", "werkstaetten", "betriebe", "dienste", "einrichtungen",
           "wohnstätten", "kliniken", "anstalten", "heime", "häuser", "schulen")
_AN_DER = ("universität", "universitaet", "hochschule", "fachhochschule", "uni")
_FEM = ("klinik", "station", "stiftung", "gemeinde", "stadt", "verwaltung", "diakonie", "caritas", "awo",
        "arbeiterwohlfahrt", "lebenshilfe", "gesellschaft", "genossenschaft", "anstalt", "einrichtung", "residenz",
        "akademie", "schule", "praxis", "apotheke", "firma", "gruppe", "holding", "bank", "sparkasse", "kirche",
        "hilfe", "mission", "behörde", "agentur", "werkstatt", "versicherung", "pflege", "sozialstation",
        "kreisverwaltung", "landesklinik", "fabrik", "manufaktur", "bäckerei", "brauerei", "druckerei", "gärtnerei",
        "schreinerei", "tischlerei", "metzgerei", "spedition", "union", "vereinigung", "werft", "zentrale", "kanzlei",
        "kita", "tagespflege", "wohngemeinschaft", "johanniter-unfall-hilfe", "rettung", "elektro-innung", "innung")
_MASC_NEUT = ("zentrum", "centrum", "center", "heim", "haus", "klinikum", "hospital", "spital", "stift", "institut",
              "werk", "unternehmen", "dienst", "betrieb", "hotel", "restaurant", "amt", "büro", "buero", "team",
              "netzwerk", "labor", "studio", "geschäft", "verband", "verein", "landkreis", "kreis", "bezirk",
              "verbund", "konzern", "rathaus", "seniorenstift", "gasthof", "gasthaus", "krankenhaus", "kloster",
              "rotes", "deutsche rote kreuz", "drk", "asb", "bildungswerk", "kraftwerk", "elektrohaus", "autohaus",
              "wohnstift", "pflegeheim", "altenheim", "senioren-zentrum")
_ADJ = re.compile(r"^(evangelisch|katholisch|städtisch|staedtisch|kommunal|diakonisch|christlich|privat|ambulant|"
                  r"allgemein|deutsch|international|bayerisch|württembergisch|badisch|frei|neu|alt|sozial|"
                  r"medizinisch|psychiatrisch|regional|evangelisch-lutherisch|kirchlich|öffentlich|gemeinnützig|"
                  r"st[aä]dtisch|kreis|bezirks|landes)(e|es|er|en)?$", re.I)


def _adj_dative(word: str) -> str:
    return re.sub(r"(es|er|e|en)?$", "en", word, count=1)


def bei_firma(name: str) -> str:
    """'Seniorenzentrum St. Anna' -> 'beim Seniorenzentrum St. Anna',
    'AWO Kulmbach' -> 'bei der AWO Kulmbach', 'Stadtwerke Konstanz' -> 'bei
    den Stadtwerken Konstanz', 'Universität Heidelberg' -> 'an der
    Universität Heidelberg', 'Müller Elektro GmbH' -> 'bei der Müller Elektro
    GmbH', 'Elektro Schmitt' -> 'bei Elektro Schmitt'."""
    name = (name or "").strip()
    words = name.split(" ")
    if not words or not words[0]:
        return f"bei {name}".strip()
    head_index = 0
    while head_index < len(words) - 1 and _ADJ.match(words[head_index]):
        head_index += 1
    head = words[head_index].lower()
    adjectives = [_adj_dative(w) for w in words[:head_index]]
    rest = words[head_index:]

    def joined(first: str) -> str:
        return " ".join(adjectives + [first] + rest[1:])

    if head in _AN_DER or head.endswith(("universität", "hochschule")):
        return "an der " + joined(rest[0])
    if head.endswith(_PLURAL):
        plural = rest[0] if rest[0].endswith(("n", "s")) else rest[0] + "n"
        return "bei den " + joined(plural)
    if head.endswith(_FEM) and not head.endswith(("zentrum",)):
        return "bei der " + joined(rest[0])
    if head.endswith(_MASC_NEUT):
        return "beim " + joined(rest[0])
    if adjectives:
        return "bei " + name
    if re.search(r"\b(gGmbH|GmbH|AG|KG|KGaA|SE|UG|OHG|GbR|eG|mbH)\b(?!.*\b(e\.\s?K\.))", name):
        return "bei der " + name                            # die GmbH / AG / KG
    if re.search(r"\be\.\s?V\.$", name):
        return "beim " + name                               # der Verein
    return "bei " + name
