# Bauplan: vom Telegram-Bot zur Medienzentrale

Stand: 31. Dezember 2026. Klickbarer Entwurf: https://claude.ai/artifact/LwhAEV4fQq4tG9YorbWbp7

## Ziel

Eine Webseite im Docker-Container, die Radarr, Sonarr, Chaptarr, SABnzbd und Plex oder Jellyfin zusammenführt. Man sieht
an einer Stelle, was gewünscht, vorhanden, unvollständig und unterwegs ist und wann wieder gesucht wird. Radarr und Sonarr
machen weiter die normale Arbeit. Die Medienzentrale überwacht sie und springt ein, wenn sie nichts finden.

## Entschieden

| Thema | Entscheidung |
|---|---|
| Radarr, Sonarr, Chaptarr | bleiben. Sie suchen zuerst, laden über SABnzbd und sortieren ein |
| Medienzentrale | sucht nur im Ausnahmefall selbst beim Indexer |
| Indexer-Limits | werden erkannt und eingehalten, ein Teil bleibt für Radarr und Sonarr frei |
| SABnzbd | bleibt der Downloader |
| Plex und Jellyfin | zeigen, was wirklich da ist: Sprache, Auflösung, gesehen |
| Löschen | wie im Bot: Gesehenes, lange nicht Angeschautes, nie Angeschautes, Doppeltes |
| KI | versteht Eingaben, schlägt vor, baut Qualitätsprofile und Regeln |
| Neuer Wunsch | ein Suchfeld, kein Chat. Passend zur Eingabe erscheinen Felder, Knöpfe und Auswahllisten |
| Nutzer | eigener Login, Kontingente, Höchstqualität, Rechte und Freigaben wie im Bot |
| Telegram-Bot | läuft im selben Container mit, abschaltbar |
| Zugriff | Heimnetz oder VPN |
| Quellen | nur Usenet |
| Aussehen | hell wie im Entwurf. „Medienzentrale“ ist ein Arbeitstitel |

## Wer wann sucht

1. **Radarr, Sonarr oder Chaptarr** suchen, sobald ein Wunsch angelegt ist.
2. **Nichts geladen?** Die Medienzentrale prüft, woran es liegt, und behebt es dort: Titel nicht überwacht, Profil zu
   streng, Kategorie fehlt, Import hängt.
3. **Immer noch nichts?** Sie sucht direkt beim Indexer mit allen bekannten Titeln, wenn das Limit es zulässt. Der Fund geht
   an SABnzbd in der Kategorie von Radarr oder Sonarr. Diese sortieren ihn ein wie jeden anderen Download.
4. **KI zuletzt:** Sie schlägt weitere Titel und Schreibweisen vor. Ob ein Fund wirklich passt, entscheidet der Code.
5. **Weiterhin nichts?** Nächster Versuch nach 30 Minuten, 2, 6 und 12 Stunden, danach täglich, nach 30 Versuchen alle
   3 Tage. Der Nutzer erfährt den Grund.

Der Autopilot des Bots arbeitet schon weitgehend so. Neu sind die Limits über alle Programme hinweg, mehrere Indexer und die
Vorschläge der KI.

## Limits beim Indexer

Heute zählt der Bot nur seine eigenen Anfragen, höchstens 200 am Tag. Er weiß nicht, was Radarr und Sonarr verbrauchen.
Das wird so gelöst:

1. **Der Indexer sagt es selbst.** Die Newznab-Schnittstelle sieht vor, dass Antworten den Verbrauch und das Limit
   enthalten. Darin steckt auch, was Radarr und Sonarr mit demselben Schlüssel verbraucht haben.
2. **Der Indexer sagt nichts.** Dann trägst du das Limit ein. Für eine genaue Zahl kann die Medienzentrale als Zählstelle
   dazwischen sitzen: Radarr und Sonarr fragen sie, sie reicht die Anfrage weiter und zählt mit. Nachteil: Steht der
   Container, suchen auch Radarr und Sonarr nicht. Deshalb ist das nur eine Option.

**Ob deine Indexer den Verbrauch melden, ist noch nicht geprüft.** Das zeigt der Verbindungstest in Etappe 3.
Die Aufteilung „Radarr 31, Sonarr 42, wir 11“ aus dem Entwurf gibt es nur mit der Zählstelle. Ohne sie steht dort
„wir“ und „alle anderen“.

Regeln:
- Suchen und Downloads werden getrennt gezählt.
- Ein einstellbarer Teil bleibt für Radarr und Sonarr frei, Vorschlag 50 %.
- Auch die Versionsliste über Radarr oder Sonarr kostet Anfragen und zählt mit. Ergebnisse werden kurz zwischengespeichert.
- Meldet der Indexer „Limit erreicht“, ist Pause. Der nächste Indexer übernimmt.
- Reicht es nicht für alle Wünsche, kommen die mit den wenigsten Versuchen zuerst dran.

## Abgleich mit Plex und Jellyfin

Einmal täglich, nach jedem Import und auf Knopfdruck wird verglichen: Was will das Profil, was meldet Radarr oder Sonarr,
was zeigt der Medienserver?

| Ergebnis | Was passiert |
|---|---|
| Geladen, aber nicht zu sehen | Bibliothek neu einlesen |
| Sprache fehlt | neue Version suchen |
| Auflösung zu niedrig | bessere Version suchen, wenn gewünscht |
| Nur auf dem Medienserver vorhanden | in Radarr oder Sonarr übernehmen, wenn gewünscht |
| Doppelt | unter „Aufräumen“ anzeigen |

- Jede automatische Reaktion lässt sich einzeln ein- und ausschalten.
- Eine vorhandene Datei wird erst ersetzt, wenn die neue geladen ist.
- Manche Dateien tragen eine falsche Sprachangabe. Für Zweifelsfälle gibt es weiter „Reinhören“ aus dem Bot.
- Beim Wünschen steht sofort dabei, was schon da ist.
- Bücher verwaltet weiter Chaptarr, sie werden hier nicht verglichen.

## Aufräumen

- Vier Listen: von allen gesehen, lange nicht angeschaut, nie angeschaut, doppelt.
- Geschützt sind Titel mit „Immer behalten“, Titel, die jemand gerade schaut, und Titel, die jemand anderes in den letzten
  30 Tagen gewünscht hat.
- Vor dem Löschen erscheint immer die ganze Liste. Nur ausdrücklich automatische Regeln löschen ohne Nachfrage.
- Gelöscht wird über Radarr und Sonarr, Doppeltes über Plex oder Jellyfin. Der Titel lässt sich danach neu wünschen.
- Regeln gehen als Satz: „Filme, die alle gesehen haben, nach 60 Tagen löschen“.
- „Von allen gesehen“ zählt nur Nutzer, die ihr Plex- oder Jellyfin-Konto verbunden haben. Die Seite zeigt, wer fehlt.

## Neuer Wunsch mit KI

1. **Verstehen:** Aus „Two and a half Men Staffel 1 bis 3 in 720p“ werden feste Angaben. Passt ein Titel genau, geht es
   ohne KI, das spart Geld.
2. **Nachsehen:** Der Code prüft TMDB, Bibliothek und Medienserver, dann das Angebot beim Indexer. Das kostet Anfragen und
   wird deshalb erst nach der Auswahl des Titels geladen.
3. **Felder zeigen**, zusammengesetzt aus festen Bausteinen:

   | Eingabe | Felder |
   |---|---|
   | Serie | Umfang, bei Bedarf Staffeln, Qualität, Ton |
   | Filmreihe | Teile mit „schon da“, Qualität, Ton |
   | Buch | Format, Sprache, wohin damit |
   | Idee („was Lustiges unter 90 Minuten“) | Stimmung, Länge, wer mitschaut, Vorschläge |
   | Unklar | Auswahl der möglichen Treffer |

4. **Kontingent prüfen**, immer auf dem Server. Gesperrte Qualitäten sind sichtbar, aber nicht wählbar.
5. **Profil anlegen:** Fehlt ein passendes Profil, wird es in Radarr oder Sonarr angelegt, höchstens bis zur erlaubten
   Qualität des Nutzers.

## Was wir schon haben

| Baustein | Heute in |
|---|---|
| Suche beim Indexer, Namensvergleich | `newznab.py` |
| Einspringen, Wiederholen, hängende Importe | `autopilot.py`, `diagnose.py` |
| Radarr, Sonarr, Chaptarr, SABnzbd | `arr.py`, `chaptarr.py`, `sabnzbd.py`, `downloads.py` |
| KI, Werkzeuge, Profile aus einem Satz | `llm.py`, `agent.py`, `tools*.py`, `qprofiles.py` |
| Nutzer, Limits, Rechte, Freigaben | `users.py`, `approval.py` |
| Plex, Mediathek, Duplikate, Aufräumregeln | `plex.py`, `media.py`, `dupes.py`, `cleanup.py`, `mediamgr.py`, `watchask.py` |
| Tonspur prüfen | `german.py`, `listen.py` |

Neu sind Webseite, Login, Datenbank, Jellyfin, der laufende Abgleich, das gemeinsame Limit, mehrere Indexer und ein
Kontingent für Bücher. Telegram selbst steckt nur in `bot.py` und `live.py`.

## Aufbau im Repository

```
arrbot/
  core/      Datenbank, Wünsche, Suchplan, Limits, Abgleich, Aufräumen, Nutzer
  sources/   Radarr, Sonarr, Chaptarr, SABnzbd, Indexer, Plex, Jellyfin, TMDB
  ai/        Anbieter, Werkzeuge, Verstehen der Eingabe
  web/       Seiten, Login, Live-Anzeige
  bot/       Telegram
templates/   Vorlage für Unraid (Community Apps, dazu ca_profile.xml)
unraid/      Symbol und Bilder für den Store
```

- **Webseite:** FastAPI mit fertigen HTML-Seiten und htmx. Kein Node, ein Image.
- **Datenbank:** SQLite in `/data`. Die bisherigen JSON-Dateien bleiben in Benutzung, so ist der Weg zurück zur alten Version offen.
- **Ein Prozess:** Die Zeitpläne hängen heute an Telegram und ziehen in den gemeinsamen Teil um.

## Etappen

Jede Etappe ist für sich benutzbar. **Alle fünf sind gebaut (Version 3.0.0)** und gegen nachgebaute Dienste geprüft. Offen ist
der Test mit den echten Diensten: ob die Indexer ihren Verbrauch melden und ob der Abgleich in der echten Bibliothek Fehlalarme zeigt.

| | Inhalt | Prüfung |
|---|---|---|
| **1. Umbau** | Neue Struktur, Zeitpläne von Telegram lösen. Nach außen ändert sich nichts | alle 268 Tests bestehen, der Bot verhält sich wie vorher |
| **2. Webseite** | Login, Übersicht, Wünsche, Neuer Wunsch mit KI, Bibliothek, Downloads, Kalender, Nutzer, Einstellungen, Docker, Unraid | ein Wunsch über die Webseite landet in Plex, ein Nutzer kann sein Kontingent nicht umgehen |
| **3. Indexer und Limits** | mehrere Indexer, gemeinsames Limit, Reserve, Direktsuche, KI-Vorschläge | bei erreichter Reserve sucht die Medienzentrale nachweislich nicht mehr selbst |
| **4. Abgleich** | Plex und Jellyfin, Soll und Ist, automatische Reaktionen | bekannte Abweichungen aus deiner Bibliothek werden gefunden, ohne Fehlalarm |
| **5. Aufräumen** | Listen, Regeln, Duplikate | geschützte Titel tauchen nie zum Löschen auf, zuerst nur mit Nachfrage |

## Risiken

| Risiko | Umgang damit |
|---|---|
| Der Indexer meldet den Verbrauch nicht | Limit eintragen, auf Wunsch Zählstelle |
| Falsches wird gelöscht | Liste vor jedem Löschen, Schutzregeln, automatische Regeln nur ausdrücklich |
| Der Abgleich löst zu viele Suchen aus | höchstens wenige pro Tag, zählt ins Limit, Auflösung ist anfangs aus |
| Webseite mit API-Schlüsseln | Login Pflicht, Schlüssel werden nie angezeigt, Kennwörter nur als Prüfwert gespeichert |

## Docker und Unraid

- Image bleibt `ghcr.io/syncip/telegram_sabnzbd`, dazu kommt ein Port für die Webseite (Vorschlag: 8765).
- `/data` für Einstellungen und Datenbank. Medienordner braucht der Container nur lesend, für „Reinhören“ und Bücher.
- Beim ersten Start führt die Webseite durch die Einrichtung. Werte aus einer vorhandenen `docker-compose.yml` werden
  übernommen.
- Für Unraid gibt es eine Vorlage mit Symbol, Port, Pfaden und Link zur Webseite.
