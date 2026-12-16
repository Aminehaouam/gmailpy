"""Common first names in Germany (German, Turkish, Arabic, East European,
international) with their gender, for "Sehr geehrter Herr / Sehr geehrte
Frau".  Names that are used for both (Kim, Toni, Sascha, Andrea, Robin ...)
are left out on purpose: then the greeting is "Sehr geehrte Damen und Herren," (never "Guten Tag").
"""
from __future__ import annotations

MALE = set("""
aaron achim adam adrian ahmad ahmed ahmet alan albert alberto albrecht aleksandar aleksander alessandro alexander
alexandre alfons alfred ali alois alwin amin amine andre andré andreas andrei andrej andrzej anton antonio armin
arne arnd arndt arno arnold arthur artur august axel bastian ben benedikt benjamin bernd bernhard bert berthold
bjoern björn bodo boris bruno burak burkhard carl carlos carsten cem christian christof christoph christopher
claus clemens constantin cornelius cristian damian daniel dariusz david deniz dennis detlef detlev diego dieter
dietmar dietrich dimitri dimitrios dirk dmitri dominic dominik edgar eduard edwin egon ehsan elias emil emre
engelbert enrico eric erich erik ernst erwin eugen fabian falk felix ferdinand filip florian frank franz
fred frederik friedemann friedrich fritz gabriel georg georgios gerald gerd gerhard gernot gerold gert gottfried
gregor guenter guenther guido gunnar gunter günter günther gustav hakan hamid hannes hans harald harry hartmut
hasan hassan heiko heinrich heinz helge helmut hendrik henning henrik herbert hermann holger horst hubert hugo
hüseyin ibrahim igor ingo ivan jacob jakob jan janik janis jannik jannis jens jeremias jerome joachim jochen
johann johannes jonas jonathan jörg joerg josef joseph julian julius jürgen juergen justus kai kamil karl
karsten kaspar kemal kevin khaled klaus konrad konstantin kurt lars laurenz leander leo leon leonard leonhard
leopold lorenz lothar louis luca luis lukas lutz magnus mahmoud malte manfred manuel marc marcel marcin marco
marcus mario marius mark marko markus martin mathias matthias mats mattis max maxim maximilian mehmet michael
michel mikael milan mirko mohamed mohammad mohammed moritz murat mustafa nico niclas nicolai niklas nikolai
nikolas nils norbert oliver omar oskar osman otto ozan pascal patrick paul pawel peter philip philipp piotr
rafael rainer ralf ralph raphael reiner reinhard reinhold rene rené richard rico robert roberto roger roland
rolf roman ronald ronny rudi rudolf rüdiger ruediger said samuel sandro sebastian serkan sergej sergio siegfried
simon stanislaw stefan steffen stephan sven thilo thomas thorsten tilo tim timo tobias tom tomasz torsten
uli ulrich uwe valentin viktor vincent volker waldemar walter werner wilfried wilhelm willi winfried wolf
wolfgang yannick yusuf yves zoran ottmar otmar ewald gerrit hagen jost kilian korbinian lennart lennard lino
lucas marvin mathis merlin nick noah ole oscar quentin raffael sami silvio sönke soenke steven till
tillmann valentino vitali wladimir yasin yunus emin erkan erol fatih ferhat gökhan hakki halil ilker kadir
kerem levent mert metin onur orhan recep sinan tarik tolga ufuk volkan ömer
""".split())

FEMALE = set("""
adelheid agnes alexandra alice alina aline amelie amira ana anastasia anette angela angelika anja anke anna
annabelle anne annegret anneliese annemarie annett annette antje antonia ariane astrid aylin ayse ayşe barbara
beate beatrice beatrix bettina bianca birgit birte brigitte britta carina carla carmen carola caroline carolin
cathrin catrin cecilia celina charlotte christa christel christiane christin christina christine claudia
cornelia dagmar dana daniela denise diana dominika dora doreen doris dorothea edith eleni elena elif elisabeth
elisa elke ella ellen elvira emilia emily emine emma erika esra esther eva evelyn ewa fabienne fatima fatma
franziska frauke friederike gabi gabriele gerda gertrud gisela greta gudrun hanna hannah hannelore heide heidi
heike helena helene helga henrike hildegard hilde ida ilka ilona ina ines inga inge ingeborg ingrid irene iris
irina isabel isabell isabella isabelle jacqueline jana janina jasmin jeannette jennifer jessica johanna josephine
judith julia juliane jutta karin karina katarina katharina kathrin katja katrin kerstin kirsten klara
kristina lara laura lea lena leonie liane lidia lilli lina linda lisa lotte luisa luise lydia madeleine magdalena
maike maja manuela mareike margarete margit marianne marie marina marion marlene marta martha martina mechthild
melanie melina merve mia michaela milena miriam mona monika nadine nadja natalia natalie nathalie nicole nina
nora olga patricia paula paulina petra pia ramona rebecca rebekka regina renate ricarda rita romy rosa rosemarie
roswitha ruth sabine sabrina sandra sara sarah saskia selin selina silke silvia simone sofia sonja sophia sophie
stefanie steffi stephanie susan susanne svenja svetlana swantje sylvia tamara tanja tatjana teresa theresa
tina ulla ulrike ursula uta ute valentina vanessa vera verena veronika viktoria viola waltraud wiebke yasemin
yvonne zeynep zoe maria marija mariam antonie berit franka gesa gesine hedwig henriette imke insa jule lieselotte malin
mathilde nele neele rieke rike sigrid sina tabea theda ulrike annika anika annalena bärbel baerbel carmen
dilara ebru emel gül gülay hatice hülya leyla meryem nurcan özlem songül sevgi tuba yeliz zehra derya
""".split())


def gender_of(first_name: str) -> str:
    """'m', 'f' or '' (unknown / used for both)."""
    name = (first_name or "").strip().lower().split("-")[0]
    if name in MALE and name not in FEMALE:
        return "m"
    if name in FEMALE and name not in MALE:
        return "f"
    return ""


def is_first_name(word: str) -> bool:
    name = (word or "").strip().lower().split("-")[0]
    return name in MALE or name in FEMALE
