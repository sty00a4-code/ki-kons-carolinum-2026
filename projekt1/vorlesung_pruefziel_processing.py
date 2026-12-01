import pdfplumber
from openai import OpenAI
import requests
import base64
import glob
import json
import fitz
from pandas import json_normalize
import matplotlib.pyplot as plt

from transformers import pipeline
from PIL import Image
import requests
import torch

import io

from pathlib import Path

from PIL import Image

import base64

import pandas as pd

import json

client = OpenAI(
    api_key="sk-hmb6GIEX2f_-TD6PVdiTPQ",
    base_url="https://litellm.s.studiumdigitale.uni-frankfurt.de/v1/"
)


with open('pruefziele.json', 'r', encoding='utf-8') as file:
    pruefziele = json.load(file)

with open('vorlesung.json', 'r', encoding='utf-8') as file:
    vorlesung = json.load(file)

vorlesungsInhaltTXT = Path("vorlesungFull.txt").read_text(encoding="utf-8")


jsonPromptAnswer = []
pruefzieleInsgesamt = []
pruefzieleAlle = []
pruefzieleAnzahl = []

def find_key(obj, key): #Felder in der JSON abrufen
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key:
                yield v
            yield from find_key(v, key)
    elif isinstance(obj, list):
        for item in obj:
            yield from find_key(item, key)

ids = find_key(pruefziele, "id")
beschreibungen = find_key(pruefziele, "beschreibung")




beschreibungenListe = list(beschreibungen)
pruefzielIDs = list(ids)

AI_Bewertung = []

i = 0
for pruefzielID in pruefzielIDs:

    chat_completion = client.chat.completions.create(
        messages=[
            {
                "role": "system",
                "content": [{"type": "text", "text": "Du bist ein Dozent der Zahnmedizin und prüfst, welche Prüfziele durch eine Vorlesungsfolie tatsächlich abgedeckt werden. Du arbeitest streng und konservativ: Eine falsche Zuordnung ist schlimmer als eine fehlende."}]
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Beschreibung: " + beschreibungenListe[i]},

                    {"type": "text", "text": "Vorlesungsinhalt: " + vorlesungsInhaltTXT},

                    {"type": "text",
                     "text": f"Entscheide ob die vorliegende Beschreibung im Vorlesungsinhalt enthalten ist."
                             f"Gebe nur ein JA oder NEIN zurück."},
                ]

            }],
        model="qwen3-30b-a3b-instruct-2507",  # Beispiel-Modell
        temperature=0.0
    )
    AI_Bewertung.append(chat_completion.choices[0].message.content)

    if chat_completion.choices[0].message.content is not None:
        promptAusgabe = f"Prüfziel: {pruefzielID}\n"+chat_completion.choices[0].message.content+f"\nBeschreibung: {beschreibungenListe[i]}"
        print(promptAusgabe)
    else:
        continue
    i+=1



datensaetzePruefzielAI_Bewertung_Beschreibung = [
    {"id": i, "beinhaltet": b, "beschreibung": e}
    for i, b, e in zip(pruefzielIDs, AI_Bewertung, beschreibungenListe)
]

with open("PruefzielBeinhaltetZuordnung.json", "w", encoding="utf-8") as f:
    json.dump(datensaetzePruefzielAI_Bewertung_Beschreibung, f, ensure_ascii=False, indent=2)

with open("PruefzielBeinhaltetZuordnung.json") as file:
    data = json.load(file)
    df = json_normalize(data)
    df.to_excel("PruefzielBeinhaltetZuordnung.xlsx", index=False)