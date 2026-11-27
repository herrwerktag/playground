# squeeze

Ein Werkzeug für Leser mit knappem Kontext, also für KI-Agenten (und müde Menschen).

Tests, Builds und Installationen erzeugen tausende Zeilen: Fortschrittsbalken,
Farbcodes, hundertmal dieselbe Meldung. Die eine Zeile, auf die es ankommt, geht
darin unter oder wird abgeschnitten. `squeeze` führt einen Befehl aus und zeigt
nur das Relevante, **ohne etwas zu verlieren**. Das komplette, bereinigte Log wird gespeichert,
jede gezeigte Zeile trägt ihre Zeilennummer darin, und jede Lücke sagt, was fehlt:
`… 230 lines omitted (L2–L231) …`. Holen lässt sich das gezielt mit `sed -n 2,231p LOG`.

```sh
python3 squeeze/squeeze.py -- pytest -q
python3 squeeze/squeeze.py --timeout 300 -- npm run build
make 2>&1 | python3 squeeze/squeeze.py
```

Beispiel (1811 Zeilen Testausgabe):

```
$ python3 noisy.py  → exit 1 · 0.0s · 1811 lines · log: /tmp/squeeze/example.log
errors: 3 blocks (4 lines) (first L1504, last L1811) · warnings: 1 · shown 15/1811 lines
locations: src/app.py:42, src/calc.py:7
   1 │ collecting tests...
   2 │ Downloading package 199/200 [###################]
   3 │ tests/test_mod0.py::test_case_0 PASSED
     ┆ … 1498 similar lines …
1502 │ tests/test_mod19.py::test_case_1499 PASSED
1503~│ src/util.py:88: DeprecationWarning: use new_api()
1504!│ Traceback (most recent call last):
1505 │   File "src/app.py", line 42, in main
1506 │     result = compute(x)
1507 │   File "src/calc.py", line 7, in compute
1508 │     return 1 / x
1509!│ ZeroDivisionError: division by zero
1510 │ tests/test_more.py::test_0 PASSED
     ┆ … 298 similar lines …
1809 │ tests/test_more.py::test_299 PASSED
1810!│ FAILED tests/test_app.py::test_main - ZeroDivisionError
1811!│ ====== 1 failed, 1799 passed, 1 warning in 12.3s ======
```

`!` markiert Fehler, `~` Warnungen. Der Exit-Code des Befehls wird durchgereicht
(124 bei Timeout, 127 wenn der Befehl fehlt).

## Was es zusammenfasst

- **Wiederholungen:** Zeilen, die sich nur in Zahlen unterscheiden (`test_1 PASSED` … `test_1499 PASSED`)
- **Fortschrittsbalken** (`\r`) und **ANSI-Farben**
- **Stacktraces** (JS, Java, C#: `at fn (datei.js:12:3)`) auf den ersten Frame, plus die Frames aus
  **eigenem Code**, inklusive Rekursion: `at App.depth(App.java:3)  (×31)`
- **Einzeilige Warnungen** mit gleichem Präfix: `… 20 more 'npm warn deprecated': request@2.88.2, glob@7.2.3, …`
  (mehrzeilige Blöcke wie `npm warn EBADENGINE {…}` bleiben intakt)

Unterschiedliche Fehlerzeilen werden **nie** zusammengelegt. Passt alles ins Budget, wird alles gezeigt.

## Wie es entscheidet

**Der angegebene Schweregrad schlägt Schlüsselwörter.** `main.cpp:9:5: note: … failed` ist eine
Notiz, kein Fehler, und `gyp verb \`which\` failed` ist Geplauder auf Verbose-Ebene. Erst wenn ein
Werkzeug nichts selbst angibt, entscheiden Wörter wie *error*, *failed* oder *Exception*. Go nennt
gar keinen Schweregrad (`./main.go:5:14: undefined: y`); solche Zeilen zählen als Fehler, wenn der Befehl scheiterte.

**Nicht alle Fehler sind gleich wichtig.** Ganz oben stehen:
- der **erste** Fehler (bei Compilern ist alles danach oft Folgeschaden),
- der **letzte Fehlerblock** (bei Build-Tools das Urteil),
- Fehler, die in **eigene Dateien** zeigen (nicht `/usr/include`, `node_modules`, `site-packages`, JDK …),
  dazu Rückverweise wie `main.cpp:13:14: required from here`.

Ist das Budget knapp, gilt diese Rangfolge: Schlüsselfehler, dann deren Kontext und das Ende, dann
übrige Fehler, dann Anfang und Ergebniszeilen (`added 493 packages`, `12 passed`), dann Warnungen.

**Fundstellen** (`locations:`) sammelt es aus Python, GCC/Clang, Rust, Go, Java und TypeScript, aber nur
aus eigenem Code und nur von Fehlern, nicht von Warnungen, die zufällig daneben stehen.

## Erprobt an echter Ausgabe

Zehn echte Läufe liegen in [`fixtures/`](fixtures/) und sind Teil der Tests. Fast jeder hat einen
Fehler in `squeeze` aufgedeckt:

| Fall | Zeilen | gezeigt | was anfangs schiefging |
|---|---|---|---|
| `g++`, Template-Fehler | 476 | 50 | 49 „Fehler“ statt 7, weil `note: … failed` mitzählte; absolute Pfade wurden nie erkannt |
| `npm install node-sass@4` | 101 | 32 | ein harmloser `gyp verb`-Versuch verdrängte die eigentliche Ursache |
| `npm install` (erfolgreich) | 44 | 24 | ausgerechnet `added 493 packages` fehlte, trotz freiem Budget |
| Java-Exception, Rekursion | 41 | 7 | die eigenen Frames waren weggefaltet; Fundstelle war JDK-intern |
| `go build` | 5 | 5 | 0 Fehler erkannt statt 4 |
| `go test` mit Panic | 23 | 23 | – |
| `pytest`, 6 Fehlschläge | 91 | 60 | – |
| `cargo build`, `tsc`, `javac` | 4–31 | alle | – |

## Optionen

| Option | Standard | Bedeutung |
|---|---|---|
| `-n`, `--budget` | 60 | maximale Anzahl gezeigter Einträge |
| `--head` / `--tail` | 5 / 15 | Zeilen, die vom Anfang/Ende bevorzugt bleiben |
| `-C`, `--context` | 2 | Kontextzeilen um Fehler |
| `--max-chars` | 300 | sehr lange Zeilen kürzen |
| `--timeout` | – | Befehl nach N Sekunden abbrechen |
| `--log` | `$SQUEEZE_DIR` oder `/tmp/squeeze/` | Pfad des vollständigen Logs |

Nur Python-Standardbibliothek, keine Abhängigkeiten. Tests: `cd squeeze && python3 -m unittest`.

## Grenzen

Es sind Heuristiken. Neue Werkzeuge mit eigenem Ausgabeformat können falsch eingeordnet
werden. Dann hilft das vollständige Log, und ein neuer Fall in `fixtures/` mit Test.
