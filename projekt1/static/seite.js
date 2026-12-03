// Lädt die Seite mit der gewählten Option neu, damit ihre Ziele zur Auswahl stehen.
const auswahl = document.getElementById("auswahl");

if (auswahl) {
  auswahl.addEventListener("change", () => {
    location.search = `?auswahl=${auswahl.value}`;
  });
}

// Trägt das gewählte Ziel in die Liste für den Vergleich ein.
const ziele = document.getElementById("ziele");
const gewaehlt = document.getElementById("gewaehlt");

// Ein Ziel der Liste lässt sich nicht noch einmal auswählen.
function sperren(id, gesperrt) {
  for (const option of ziele.options) {
    if (option.value === id) {
      option.disabled = gesperrt;
    }
  }
}

if (ziele) {
  document.getElementById("hinzufuegen").addEventListener("click", () => {
    const option = ziele.selectedOptions[0];
    if (!option.value) {
      return;
    }
    const vorlage = document.getElementById("ziel-vorlage");
    const eintrag = vorlage.content.firstElementChild.cloneNode(true);
    eintrag.querySelector("input").value = option.value;
    eintrag.querySelector("span").textContent = `${option.value} ${option.title}`;
    gewaehlt.append(eintrag);
    sperren(option.value, true);
    ziele.selectedIndex = 0;
  });

  gewaehlt.addEventListener("click", (ereignis) => {
    if (ereignis.target.tagName === "BUTTON") {
      const eintrag = ereignis.target.closest("li");
      sperren(eintrag.querySelector("input").value, false);
      eintrag.remove();
    }
  });
}

// Hängt eine weitere leere Zeile für eigenen Inhalt an.
const weitere = document.getElementById("weitere");

if (weitere) {
  weitere.addEventListener("click", () => {
    const zeilen = document.getElementById("ergaenzungen");
    const zeile = zeilen.firstElementChild.cloneNode(true);
    for (const feld of zeile.querySelectorAll("input, textarea")) {
      feld.value = "";
    }
    zeilen.append(zeile);
  });
}

// Fragt alle zwei Sekunden nach dem Stand, zeigt den Fortschritt und öffnet am Ende das Ergebnis.
const balken = document.getElementById("balken");

if (balken) {
  const takt = setInterval(async () => {
    const antwort = await fetch("/stand");
    const stand = await antwort.json();
    if (!stand.laeuft) {
      clearInterval(takt);
      location.replace("/ergebnis");
      return;
    }
    document.getElementById("schritt").textContent = stand.schritt;
    if (stand.folien) {
      balken.max = stand.folien;
      balken.value = stand.fertig;
    } else {
      balken.removeAttribute("value");
    }
  }, 2000);
}
