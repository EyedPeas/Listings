# Standalone Job-Suche (ohne Workflows-Plattform)

`job_search.py` macht dasselbe wie der `job-aggregator`-Workflow, aber als einfaches Python-Skript – **kein Worker, keine Managed Deployment** nötig. Gut geeignet für das Free Tier.

## Voraussetzungen

```bash
pip install "mistralai>=3.6.0" httpx
export MISTRAL_API_KEY=dein-key   # https://console.mistral.ai/api-keys/new
```

## Nutzung

```bash
# Minimal
python scripts/job_search.py --location Berlin

# Voller Beispielaufruf
python scripts/job_search.py \
  --keywords Python Kubernetes Softwareentwickler \
  --location München --radius 50 \
  --remote-only --contract-type Vollzeit \
  --min-salary 65000 --since-days 14 \
  --exclude "Java" "Berufseinsteiger" \
  --profile "Senior Python-Entwickler, 5 Jahre Erfahrung, Cloud/DevOps Schwerpunkt" \
  --max-results 15 \
  --library-id 01a22cf6-ded6-70a7-b9f6-deeb79d51dbf \
  --output digest-berlin.md
```

Jeder Lauf schreibt den Digest als Markdown-Datei (`--output`, sonst `job-digest-<ort>-<datum>.md`) und – wenn `--library-id` gesetzt und nicht `--dry-run` – zusätzlich als Dokument in die angegebene Document Library. Fortschritt und Fehlermeldungen erscheinen auf stderr.

## Parameter

| Flag | Standard | Bedeutung |
| --- | --- | --- |
| `--keywords` | `Softwareentwickler "Software Developer"` | Suchbegriffe/Buzzwords (mehrere erlaubt) |
| `--location` | `Berlin` | Ort oder PLZ |
| `--radius` | `25` | Umkreis in km |
| `--min-salary` | – | Jahresgehalt brutto mindestens; Treffer ohne Angabe bleiben erhalten |
| `--remote-only` | aus | Nur Positionen mit Homeoffice/Remote |
| `--contract-type` | – | z. B. `Vollzeit`, `Teilzeit`, `Minijob` |
| `--since-days` | `28` | Nur Anzeigen der letzten N Tage (0, 1, 7, 14 oder 28) |
| `--exclude` | – | Begriffe, die Titel, Firma oder Beschreibung ausschließen |
| `--include-temp-agencies` | aus | Zeitarbeit/Vermittler nicht ausschließen |
| `--max-results` | `20` | Maximale Treffer pro Quelle |
| `--sources` | alle vier | z. B. `--sources arbeitsagentur stepstone` |
| `--profile` | – | Profiltext für das Relevanz-Scoring |
| `--library-id` | – | Document Library ID für den Upload |
| `--output` | auto | Pfad der Markdown-Datei |
| `--dry-run` | aus | Kein Upload in die Library |

## Quellen

- **Bundesagentur für Arbeit**: offizielle Jobsuche-API (`/pc/v6/jobs`), inkl. vollständiger Stellenbeschreibungen.
- **LinkedIn, Indeed, Stepstone**: keine offenen APIs; abgefragt über einen Websuche-Agent (`mistral-medium-latest` mit `WebSearchTool`). Treffer dort sind darauf angewiesen, was die Websuche aktuell findet – URLs werden verifiziert zurückgegeben, aber die Abdeckung ist nicht garantiert.

## Kosten

Läuft auf dem Mistral-API-Key: Modellaufrufe (Websuche-Agent + Scoring) werden nach Token abgerechnet, die BA-API ist kostenlos. Ein Lauf mit den Standardwerten bleibt typischerweise im Cent-Bereich.
