"""Lernziel/Prüfziel Vorlesungsabgleich als Flask-Anwendung.

Flask-Fassung von UI.py: Option wählen, Vorlesung als PDF hochladen und den
Vergleich starten. Auf Wunsch lässt sich der Vergleich auf einzelne Ziele und
Folien eingrenzen und um eigenen Inhalt zu den Folien ergänzen. Der Vergleich
läuft im Hintergrund. Danach zeigt die Seite für jedes Ziel, ob es in der
Vorlesung enthalten ist.

Start aus dem Hauptordner des Repositories:

    pip install flask
    python projekt1/app.py

Danach im Browser http://127.0.0.1:5001 öffnen.
"""

import json
import os
import re
import runpy
import shutil
import tempfile
import threading
import time

import matplotlib
import pdfplumber
from flask import (
    Flask,
    abort,
    redirect,
    render_template,
    request,
    send_from_directory,
    url_for,
)

import lernziel_preprocessing
import pruefziel_preprocessing
import vorlesung_preprocessing

# Die Skripte lesen und schreiben relativ zu diesem Ordner.
PROJEKT_ORDNER = os.path.dirname(os.path.abspath(__file__))
os.chdir(PROJEKT_ORDNER)

# Die Skripte laufen im Hintergrund, eine Grafik darf dort kein Fenster öffnen.
matplotlib.use("Agg")

# Je Option: Texte der Seite, Datei mit allen Zielen, Skript für den Vergleich
# und die beiden Dateien, die das Skript schreibt
VERGLEICHE = {
    "lernziele": {
        "option": "Lernziele mit Vorlesung vergleichen",
        "einzahl": "Lernziel",
        "mehrzahl": "Lernziele",
        "ziele": "lernziele_umstrukturiert.json",
        "skript": "vorlesung_lernziel_processing.py",
        "ergebnis": "LernzielBeinhaltetZuordnung.json",
        "excel": "LernzielBeinhaltetZuordnung.xlsx",
    },
    "pruefziele": {
        "option": "Prüfziele mit Vorlesung vergleichen",
        "einzahl": "Prüfziel",
        "mehrzahl": "Prüfziele",
        "ziele": "pruefziele.json",
        "skript": "vorlesung_pruefziel_processing.py",
        "ergebnis": "PruefzielBeinhaltetZuordnung.json",
        "excel": "PruefzielBeinhaltetZuordnung.xlsx",
    },
}
ORDNER_VORLESUNG = "assets/Vorlesung"
ORDNER_PRUEFZIELE = "assets/Prüfziele"
ORDNER_SEITEN = "einzelne_seiten_vorlesung"
ORDNER_BILDER = "vorlesung_pngs"

# Dateien, die die Auswertung der Vorlesung schreibt
FOLIEN = "vorlesung.json"
VORLESUNGSTEXT = "vorlesungFull.txt"

app = Flask(__name__)
# Obergrenze für einen Upload, wie in Streamlit 200 MB
app.config["MAX_CONTENT_LENGTH"] = 200 * 1024 * 1024

# Stand des letzten Vergleichs
stand = {
    "laeuft": False,
    "fehler": None,
    "gespeichert": [],
    "hinweis": None,
    "auswahl": "lernziele",
    "schritt": "",
    "folien": 0,
    "start": 0.0,
}


def dateiname(datei):
    """Liefert den Namen einer hochgeladenen Datei ohne Ordneranteil."""
    return os.path.basename(datei.filename or "")


def ist_pdf(datei):
    """Prüft, ob eine PDF-Datei hochgeladen wurde."""
    if datei is None:
        return False
    return dateiname(datei).lower().endswith(".pdf")


def speichern(datei, ordner):
    """Speichert eine hochgeladene Datei im Zielordner und liefert ihren Namen."""
    name = dateiname(datei)
    os.makedirs(ordner, exist_ok=True)
    datei.save(os.path.join(ordner, name))
    return name


def ziele_sammeln(daten):
    """Sammelt aus einer JSON-Struktur alle Einträge mit id und beschreibung."""
    ziele = []
    if isinstance(daten, dict):
        if "id" in daten and "beschreibung" in daten:
            ziele.append({"id": daten["id"], "beschreibung": daten["beschreibung"]})
        for wert in daten.values():
            ziele.extend(ziele_sammeln(wert))
    elif isinstance(daten, list):
        for eintrag in daten:
            ziele.extend(ziele_sammeln(eintrag))
    return ziele


def ziele_lesen(auswahl):
    """Liest alle Lernziele oder Prüfziele aus ihrer JSON-Datei."""
    pfad = os.path.join(PROJEKT_ORDNER, VERGLEICHE[auswahl]["ziele"])
    if not os.path.exists(pfad):
        return []
    with open(pfad, encoding="utf-8") as datei:
        return ziele_sammeln(json.load(datei))


def folien_lesen(angabe):
    """Liest eine Angabe wie "1-10, 15" als Liste von Bereichen (von, bis).

    Ohne Angabe ist die Liste leer. Bei einer fehlerhaften Angabe ist das
    Ergebnis None.
    """
    bereiche = []
    for teil in "".join(angabe.split()).split(","):
        if not teil:
            continue
        treffer = re.fullmatch(r"(\d+)(?:-(\d+))?", teil)
        if not treffer:
            return None
        von, bis = int(treffer[1]), int(treffer[2] or treffer[1])
        if not 1 <= von <= bis:
            return None
        bereiche.append((von, bis))
    return bereiche


def notizen_lesen():
    """Liest den eigenen Inhalt aus dem Formular als Liste aus (Folie, Text).

    Die Folie ist 0, wenn der Text für die ganze Vorlesung gilt. Bei einer
    fehlerhaften Foliennummer ist das Ergebnis None.
    """
    notizen = []
    folien = request.form.getlist("notiz_folie")
    texte = request.form.getlist("notiz_text")
    for angabe, eingabe in zip(folien, texte):
        folie = angabe.strip()
        text = " ".join(eingabe.split())
        if not text:
            continue
        if folie and not folie.isdecimal():
            return None
        notizen.append((int(folie or 0), text))
    return notizen


def folien_auswaehlen(bereiche):
    """Entfernt die Seiten, die nicht geprüft werden, und zählt die übrigen."""
    seiten = len(os.listdir(ORDNER_SEITEN))
    if bereiche:
        for nummer in range(1, seiten + 1):
            if not any(von <= nummer <= bis for von, bis in bereiche):
                os.remove(os.path.join(ORDNER_SEITEN, f"Seite_{nummer}.pdf"))
    anzahl = len(os.listdir(ORDNER_SEITEN))
    if not anzahl:
        meldung = "Die gewählten Folien gibt es in der Vorlesung nicht."
        raise RuntimeError(meldung)
    return anzahl


def folie_nennen(folie):
    """Nennt eine Folie für das Modell mit dem Anfang ihres Texts.

    Die Nummern in vorlesung.json folgen der Reihenfolge der Dateien im Ordner
    und nicht den Seiten der Vorlesung. Deshalb steht hier der Text der Folie.
    """
    if not folie:
        return "Zur gesamten Vorlesung"
    pfad = os.path.join(ORDNER_SEITEN, f"Seite_{folie}.pdf")
    if not os.path.exists(pfad):
        meldung = f"Die Vorlesung hat keine Folie {folie}."
        raise RuntimeError(meldung)
    with pdfplumber.open(pfad) as pdf:
        anfang = " ".join((pdf.pages[0].extract_text() or "").split())[:80]
    if not anfang:
        return "Zu einer Folie ohne Text"
    return f'Zur Folie "{anfang}"'


def ergaenzungen_schreiben(notizen):
    """Schreibt den eigenen Inhalt der Lehrenden als Text für das Modell."""
    if not notizen:
        return ""
    zeilen = [f"{folie_nennen(folie)}: {text}" for folie, text in notizen]
    return (
        "\n\nErgänzungen der Lehrenden, die in der Vorlesung zusätzlich "
        "vorgetragen werden:\n" + "\n".join(zeilen)
    )


def folien_pruefen():
    """Bricht ab, wenn die Auswertung der Vorlesung keine Folie geliefert hat."""
    with open(FOLIEN, encoding="utf-8") as datei:
        folien = json.load(datei)
    if not folien:
        meldung = "Die Auswertung hat keine Folien gefunden."
        raise RuntimeError(meldung)


def ziele_vergleichen(vergleich, ziele, ergaenzungen):
    """Vergleicht die gewählten Ziele mit der Vorlesung (JSON und Excel).

    Das Skript liest alle Ziele aus seiner JSON-Datei im aktuellen Ordner. Es
    läuft deshalb in einem eigenen Ordner: Dort enthält diese Datei nur die
    gewählten Ziele, und am Text der Vorlesung hängen die Ergänzungen.
    """
    with tempfile.TemporaryDirectory() as ordner:
        shutil.copy(FOLIEN, ordner)
        shutil.copy(VORLESUNGSTEXT, ordner)
        with open(os.path.join(ordner, VORLESUNGSTEXT), "a", encoding="utf-8") as datei:
            datei.write(ergaenzungen)
        with open(
            os.path.join(ordner, vergleich["ziele"]), "w", encoding="utf-8"
        ) as datei:
            json.dump(ziele, datei, ensure_ascii=False, indent=2)
        os.chdir(ordner)
        try:
            runpy.run_path(os.path.join(PROJEKT_ORDNER, vergleich["skript"]))
        finally:
            os.chdir(PROJEKT_ORDNER)
        for name in (vergleich["ergebnis"], vergleich["excel"]):
            shutil.copy(os.path.join(ordner, name), PROJEKT_ORDNER)


def vergleichen(auswahl, vorlesung_pfad, bereiche, notizen, ziele):
    """Vergleicht die Vorlesung mit den Zielen, läuft im Hintergrund."""
    vergleich = VERGLEICHE[auswahl]
    try:
        # Seiten einer früheren Vorlesung entfernen, dann die neue aufteilen
        shutil.rmtree(ORDNER_SEITEN, ignore_errors=True)
        lernziel_preprocessing.pdf_in_einzelne_seiten_aufteilen(
            vorlesung_pfad, ORDNER_SEITEN
        )
        ergaenzungen = ergaenzungen_schreiben(notizen)
        stand["folien"] = folien_auswaehlen(bereiche)
        # Text und Bild jeder Folie auswerten, Ergebnis in vorlesung.json
        vorlesung_preprocessing.vorlesungs_preprocessing()
        folien_pruefen()
        # Alle Folien als ein Text in vorlesungFull.txt
        runpy.run_path("vorlesungPartsToText.py")
        stand.update(
            folien=0,
            schritt=f"Die {vergleich['mehrzahl']} werden mit der Vorlesung verglichen.",
        )
        ziele_vergleichen(vergleich, ziele, ergaenzungen)
    except Exception as fehler:
        stand["fehler"] = f"{type(fehler).__name__}: {fehler}"
        raise
    finally:
        stand.update(laeuft=False, folien=0)


def starten(auswahl):
    """Prüft die Eingaben, speichert die Uploads und startet den Vergleich.

    Liefert die Fehlermeldung, wenn eine Eingabe nicht stimmt, sonst None.
    """
    vorlesung = request.files.get("vorlesung")
    pruefziele = request.files.get("pruefziele")
    bereiche = folien_lesen(request.form.get("folien", ""))
    notizen = notizen_lesen()
    pruefungen = [
        (stand["laeuft"], "Es läuft bereits ein Vergleich."),
        (not ist_pdf(vorlesung), "Bitte laden Sie Ihre Vorlesung als PDF hoch."),
        (
            bool(pruefziele) and not ist_pdf(pruefziele),
            "Bitte laden Sie Ihre Prüfziele als PDF hoch.",
        ),
        (
            bereiche is None,
            (
                "Bitte geben Sie die Folien als Zahlen oder Bereiche an, "
                "zum Beispiel 1-10, 15."
            ),
        ),
        (
            notizen is None,
            "Bitte geben Sie beim eigenen Inhalt die Folie als Zahl an.",
        ),
    ]
    for trifft_zu, meldung in pruefungen:
        if trifft_zu:
            return meldung

    name = speichern(vorlesung, ORDNER_VORLESUNG)
    stand.update(
        fehler=None,
        hinweis=None,
        gespeichert=[(ORDNER_VORLESUNG, name)],
        auswahl=auswahl,
    )
    if auswahl == "pruefziele" and ist_pdf(pruefziele):
        # Eine hochgeladene Tabelle ersetzt die Prüfziele in pruefziele.json.
        name_pruefziele = speichern(pruefziele, ORDNER_PRUEFZIELE)
        stand["gespeichert"].append((ORDNER_PRUEFZIELE, name_pruefziele))
        anzahl = pruefziel_preprocessing.pruefziele_speichern(
            os.path.join(ORDNER_PRUEFZIELE, name_pruefziele)
        )
        if not anzahl:
            return "In der Datei wurde keine Tabelle mit Prüfzielen gefunden."
        stand["hinweis"] = (
            f"{anzahl} Prüfziele stehen jetzt in {pruefziel_preprocessing.JSON}."
        )

    # Ohne Auswahl werden alle Ziele verglichen.
    alle = ziele_lesen(auswahl)
    gewaehlt = request.form.getlist("ziele")
    ziele = [ziel for ziel in alle if ziel["id"] in gewaehlt] or alle
    if not ziele:
        vergleich = VERGLEICHE[auswahl]
        return f"In {vergleich['ziele']} stehen keine {vergleich['mehrzahl']}."
    stand.update(
        laeuft=True,
        start=time.time(),
        folien=0,
        schritt="Die Vorlesung wird in einzelne Folien aufgeteilt.",
    )
    threading.Thread(
        target=vergleichen,
        args=(
            auswahl,
            os.path.join(ORDNER_VORLESUNG, name),
            bereiche,
            notizen,
            ziele,
        ),
        daemon=True,
    ).start()
    return None


def fortschritt():
    """Beschreibt für die Seite, wie weit der Vergleich ist.

    Die Auswertung legt für jede Folie ein Bild im Ordner vorlesung_pngs ab.
    Die Bilder seit dem Start zeigen, bei welcher Folie die Auswertung ist.
    """
    ordner = os.path.join(PROJEKT_ORDNER, ORDNER_BILDER)
    schritt = stand["schritt"]
    fertig = 0
    if stand["folien"]:
        if os.path.isdir(ordner):
            fertig = sum(
                os.path.getmtime(os.path.join(ordner, bild)) >= stand["start"]
                for bild in os.listdir(ordner)
            )
        schritt = f"Folie {max(fertig, 1)} von {stand['folien']} wird ausgewertet."
    return {
        "laeuft": stand["laeuft"],
        "schritt": schritt,
        "fertig": fertig,
        "folien": stand["folien"],
    }


def ergebnis_lesen(auswahl):
    """Liest das Ergebnis je Ziel, sobald der Vergleich es geschrieben hat."""
    pfad = os.path.join(PROJEKT_ORDNER, VERGLEICHE[auswahl]["ergebnis"])
    if stand["laeuft"] or stand["fehler"] or not os.path.exists(pfad):
        return []
    with open(pfad, encoding="utf-8") as datei:
        ziele = json.load(datei)
    for ziel in ziele:
        # Antwort des Modells einheitlich als "JA" oder "NEIN"
        antwort = str(ziel["beinhaltet"] or "")
        ziel["beinhaltet"] = antwort.strip().rstrip(".").upper()
    return ziele


@app.route("/", methods=["GET", "POST"])
def index():
    """Zeigt die Seite, speichert die Uploads und startet den Vergleich."""
    auswahl = request.values.get("auswahl", stand["auswahl"])
    if auswahl not in VERGLEICHE:
        auswahl = "lernziele"
    eingabefehler = None

    if request.method == "POST":
        eingabefehler = starten(auswahl)
        if not eingabefehler:
            return redirect(url_for("index"))

    # Nach einem Eingabefehler bleiben die Angaben im Formular stehen.
    alle = ziele_lesen(auswahl)
    gewaehlt = request.form.getlist("ziele")
    notizen = list(
        zip(request.form.getlist("notiz_folie"), request.form.getlist("notiz_text"))
    )
    return render_template(
        "index.html",
        vergleiche=VERGLEICHE,
        vergleich=VERGLEICHE[auswahl],
        auswahl=auswahl,
        eingabefehler=eingabefehler,
        stand=stand,
        fortschritt=fortschritt(),
        alle=alle,
        gewaehlt=[ziel for ziel in alle if ziel["id"] in gewaehlt],
        notizen=notizen or [("", "")],
        ergebnis=ergebnis_lesen(auswahl),
    )


@app.route("/stand")
def stand_melden():
    """Meldet dem Skript der Seite, wie weit der Vergleich ist."""
    return fortschritt()


@app.route("/ergebnis")
def zum_ergebnis():
    """Öffnet die Seite nach dem Vergleich an der Stelle mit dem Ergebnis."""
    return redirect(url_for("index", _anchor="ergebnis"))


@app.route("/excel/<auswahl>")
def excel(auswahl):
    """Liefert die Excel-Datei mit dem Ergebnis zum Herunterladen."""
    if auswahl not in VERGLEICHE:
        abort(404)
    return send_from_directory(
        PROJEKT_ORDNER, VERGLEICHE[auswahl]["excel"], as_attachment=True
    )


if __name__ == "__main__":
    app.run(port=5001)
