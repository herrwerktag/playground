# squeeze

Ein Werkzeug für Leser mit knappem Kontext, also für KI-Agenten (und müde Menschen).

Tests, Builds und Installationen erzeugen tausende Zeilen: Fortschrittsbalken,
Farbcodes, hundertmal dieselbe Meldung. Die eine Zeile, auf die es ankommt, geht
darin unter oder wird abgeschnitten. `squeeze` führt einen Befehl aus und zeigt
nur das Relevante, **ohne etwas zu verlieren**:

- **behält:** Fehler, Fehlschläge, Exceptions, vollständige Tracebacks, Kontext drumherum, Anfang und Ende der Ausgabe
- **fasst zusammen:** Zeilen, die sich nur in Zahlen unterscheiden (`test_1 PASSED` … `test_1499 PASSED`), Fortschrittsbalken (`\r`), ANSI-Farben
- **faltet Stacktraces** (JS, Java, C#, Go: `at fn (datei.js:12:3)`) auf den ersten Frame zusammen
- **bündelt einzeilige Warnungen** mit gleichem Präfix: `… 20 more 'npm warn deprecated': request@2.88.2, glob@7.2.3, …`
  (mehrzeilige Blöcke wie `npm warn EBADENGINE {…}` bleiben intakt)
- **merged nie** unterschiedliche Fehlerzeilen, damit jeder Fehlschlag sichtbar bleibt
- **blendet nichts ohne Not aus:** Freies Budget wird mit den übrigen Zeilen aufgefüllt
- **sammelt** die Fundstellen (`datei:zeile`) aus Python, GCC/Clang/Rust/Go (`pfad:zeile:spalte`) und TypeScript (`datei(zeile,spalte)`)
- **speichert** das komplette, bereinigte Log. Jede gezeigte Zeile trägt ihre Zeilennummer
  im Log, und Lücken werden als `… 230 lines omitted (L2–L231) …` angezeigt. Holen lässt sich das gezielt mit
  `sed -n 2,231p LOG`.
- **reicht den Exit-Code durch** (124 bei Timeout, 127 wenn der Befehl fehlt)

## Benutzung

```sh
python3 squeeze/squeeze.py -- pytest -q
python3 squeeze/squeeze.py --timeout 300 -- npm run build
make 2>&1 | python3 squeeze/squeeze.py
```

Beispiel (1811 Zeilen Testausgabe):

```
$ python3 noisy.py  → exit 1 · 0.0s · 1811 lines · log: /tmp/squeeze/20261127-174857-400.log
errors: 4 · warnings: 1 · shown 15/1811 lines
locations: src/util.py:88, src/app.py:42, src/calc.py:7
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
 ...
1810!│ FAILED tests/test_app.py::test_main - ZeroDivisionError
1811!│ ====== 1 failed, 1799 passed, 1 warning in 12.3s ======
```

`!` markiert Fehler, `~` Warnungen.

## Optionen

| Option | Standard | Bedeutung |
|---|---|---|
| `-n`, `--budget` | 60 | maximale Anzahl gezeigter Einträge |
| `--head` / `--tail` | 5 / 15 | Zeilen, die vom Anfang/Ende immer bleiben |
| `-C`, `--context` | 2 | Kontextzeilen um Fehler |
| `--full-under` | 40 | kürzere Ausgaben werden komplett gezeigt |
| `--max-chars` | 300 | sehr lange Zeilen kürzen |
| `--timeout` | – | Befehl nach N Sekunden abbrechen |
| `--log` | `$SQUEEZE_DIR` oder `/tmp/squeeze/` | Pfad des vollständigen Logs |

## Wie es entscheidet

**Der angegebene Schweregrad schlägt Schlüsselwörter.** `main.cpp:9:5: note: … failed` ist eine
Notiz, kein Fehler, und `gyp verb \`which\` failed` ist Geplauder auf Verbose-Ebene. Erst wenn ein
Werkzeug nichts selbst angibt, entscheiden Wörter wie *error*, *failed* oder *Exception*.

**Nicht alle Fehler sind gleich wichtig.** Ganz oben stehen:
- der **erste** Fehler (bei Compilern ist alles danach oft Folgeschaden),
- der **letzte Fehlerblock** (bei Build-Tools das Urteil),
- Fehler, die in **eigene Dateien** zeigen (nicht `/usr/include`, `node_modules`, `site-packages` …),
  dazu Rückverweise wie `main.cpp:13:14: required from here`.

Passt alles ins Budget, wird alles gezeigt. Sonst gilt diese Rangfolge: Schlüsselfehler, dann
deren Kontext und das Ende, dann übrige Fehler, dann Anfang und Ergebniszeilen (`added 493 packages`,
`12 passed`), dann Warnungen.

## Erprobt an echter Ausgabe

| Fall | Zeilen | gezeigt | „Fehler“ vorher → nachher |
|---|---|---|---|
| `g++`, Template-Fehler (fehlender `operator<`/`<<`) | 476 | 50 | 49 → 7, Fundstellen genau die 4 eigenen Bugs |
| `npm install node-sass@4` auf Node 22 | 101 | 32 | 44 → 21, Ursache (`print` ohne Klammern → braucht Python 2) sichtbar |
| `npm install` alter Pakete (erfolgreich) | 44 | 24 | 21 Deprecations als eine Zeile, `added 493 packages` sichtbar |

Jeder dieser Läufe hat Fehler in `squeeze` aufgedeckt, die jetzt als Regressionstests festgehalten sind.

Nur Python-Standardbibliothek, keine Abhängigkeiten. Tests: `cd squeeze && python3 -m unittest`.
