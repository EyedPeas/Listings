# Listings

Aggregation von Stellenanzeigen für den deutschen Softwareentwickler-Jobmarkt auf Basis von **Mistral Workflows**.

Der Workflow `job-aggregator` fragt die offizielle **Jobsuche-API der Bundesagentur für Arbeit** ab (größte Stellendatenbank Deutschlands, inkl. vollständiger Stellenbeschreibungen) und durchsucht zusätzlich per Websuche **LinkedIn**, **Indeed** und **Stepstone**, da diese Boards keine offenen APIs anbieten. Alle Treffer werden dedupliziert, gegen Ausschlussbegriffe gefiltert, per LLM gegen dein Profil bewertet (Score 0–100 mit einzeiliger Begründung) und als Markdown-Digest sortiert nach Relevanz zurückgegeben – optional als Dokument in einer Mistral Document Library.

## Setup (lokal, ohne Managed Deployment)

Ausführungen laufen, während dein lokaler Worker läuft – ideal für die On-Demand-Nutzung und mit dem Free Tier möglich.

1. **Repository klonen und Abhängigkeiten installieren** ([uv](https://docs.astral.sh/uv/) und [Bun](https://bun.sh/docs/installation) werden benötigt):

   ```bash
   git clone https://github.com/EyedPeas/Listings && cd Listings
   bun install
   ```

2. **`.env` anlegen**: Die Datei ist gitignored und muss im Projektroot von Hand erstellt werden (fehlt sie, bricht der Worker mit `DEPLOYMENT_NAME is required` ab). Erstelle einen API-Key in der [Mistral Console](https://console.mistral.ai/api-keys/new) und trage ihn zusammen mit dem Rest ein:

   ```
   DEPLOYMENT_NAME=deployment-job-listings-marc
   WORKFLOWS_DEPLOYMENT_NAME=
   WORKFLOWS_BASE_URL=
   LOG_LEVEL=INFO
   LOG_FORMAT=console
   APP_NAME=job-listings
   MISTRAL_API_KEY=dein-key
   MISTRAL_BASE_URL=https://api.mistral.ai
   MISTRAL_SECRETS_ENABLED=true
   TELEMETRY_ENABLED=true
   TELEMETRY_ENDPOINT=https://api.mistral.ai/telemetry/v1/logs
   TELEMETRY_SERVICE_NAME=job-listings
   TELEMETRY_EXPORT_TIMEOUT_SECONDS=5.0
   OTEL_METRICS_ENDPOINT=
   ```

   `DEPLOYMENT_NAME` ist ein frei wählbarer, stabiler Name (hier: `deployment-job-listings-marc`) – nur ändern, wenn der Worker nicht läuft.

3. **Mistral CLI anmelden** (einmalig, benötigt Browser):

   ```bash
   mistral login
   ```

4. **Worker starten** (Blockiert das Terminal; bei Dateiänderungen startet er neu):

   ```bash
   mistral dev
   ```

   Der Worker registriert den Workflow `job-aggregator` und wartet auf Ausführungen.

## Suche starten

**Variante A – Mistral Studio:** Console → Workflows → `job-aggregator` → *Start Workflow*, z. B.:

```json
{
  "keywords": ["Python", "Softwareentwickler"],
  "location": "Berlin",
  "remote_only": true,
  "library_id": "01a22cf6-ded6-70a7-b9f6-deeb79d51dbf"
}
```

**Variante B – Kommandozeile:**

```bash
curl -X POST https://api.mistral.ai/v1/workflows/job-aggregator/execute \
  -H "Authorization: Bearer $MISTRAL_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"input": {"keywords": ["Python", "Softwareentwickler"], "location": "Berlin"}, "wait_for_result": true}'
```

Das Ergebnis enthält den kompletten Digest als Markdown (`result.content[0].text`).

## Parameter

| Parameter | Typ | Standard | Bedeutung |
| --- | --- | --- | --- |
| `keywords` | `list[str]` | `["Softwareentwickler", "Software Developer"]` | Suchbegriffe/Buzzwords für alle Quellen und das Relevanz-Scoring |
| `location` | `str` | `"Berlin"` | Ort oder PLZ |
| `radius_km` | `int` | `25` | Umkreis in Kilometern |
| `job_description` | `str` | `""` | Dein Profil bzw. Wunschprofil; fließt ins Relevanz-Scoring ein |
| `salary_min_eur` | `int \| null` | `null` | Jahresgehalt brutto mindestens; Treffer ohne Gehaltsangabe bleiben erhalten |
| `remote_only` | `bool` | `false` | Nur Positionen mit Homeoffice/Remote |
| `contract_type` | `str \| null` | `null` | z. B. `"Vollzeit"`, `"Teilzeit"`, `"Minijob"` |
| `published_since_days` | `int` | `28` | Nur Anzeigen der letzten N Tage (zulässig: 0, 1, 7, 14, 28) |
| `excluded_terms` | `list[str]` | `[]` | Begriffe, die Titel, Firma oder Beschreibung ausschließen |
| `exclude_temp_agencies` | `bool` | `true` | Zeitarbeitsfirmen und private Vermittler ausschließen |
| `max_results_per_source` | `int` | `20` | Maximale Treffer pro Quelle |
| `sources` | `list[str]` | `["arbeitsagentur", "linkedin", "indeed", "stepstone", "adzuna"]` | Welche Quellen abgefragt werden |
| `library_id` | `str \| null` | `null` | ID einer Document Library; gesetzt = Digest wird als Markdown-Dokument dort abgelegt |

## Quellen

- **`arbeitsagentur`** – offizielle Jobsuche-API der Bundesagentur für Arbeit, keine Registrierung nötig; größte deutsche Stellendatenbank mit vollständigen Beschreibungen.
- **`adzuna`** – Adzuna-Aggregator-API (Free Tier: 250 Calls/Tag, bündelt deutsche Anzeigen vieler Boards). Einmalig kostenlos auf [developer.adzuna.com](https://developer.adzuna.com/) registrieren und die Credentials in die `.env` legen:

  ```
  ADZUNA_APP_ID=deine-app-id
  ADZUNA_APP_KEY=dein-app-key
  ```

  Ohne Credentials wird die Quelle im Digest unter „Fehlgeschlagene Quellen" mit einem Hinweis gemeldet, die Ausführung läuft weiter.
- **`linkedin`, `indeed`, `stepstone`** – über eine Konversation mit dem eingebauten Web-Search-Tool (`mistral-medium-latest`), da diese Boards keine offenen APIs haben. Das Free Tier hat ein strenges **Web-Search-Ratenlimit** (Fehler 429): Schlägt eine Quelle fehl, erscheint sie im Digest unter **Fehlgeschlagene Quellen**, die übrigen Quellen laufen weiter. Wenn die Boards dauerhaft am Ratenlimit scheitern, decken `arbeitsagentur` + `adzuna` den deutschen Markt bereits breit ab; die Web-Quellen lassen sich mit `sources` auch gezielt abschalten, z. B. `"sources": ["arbeitsagentur", "adzuna"]`.

### Wichtig: API-Budget (Fehler 402)

Seit Ende November 2026 enthält der kostenlose Mistral-Plan **keinen API-Zugang** mehr (HTTP 402, Code 2314 `billing_no_api_budget_configured`). Ohne aktiviertes Billing funktionieren alle Chat-Aufrufe nicht – d. h. das Relevanz-Scoring und die Web-Board-Quellen (LinkedIn/Indeed/Stepstone) scheitern. Die Quellen `arbeitsagentur` und `adzuna` brauchen **keinen** Chat-Aufruf und laufen weiterhin; der Digest entsteht dann ohne Relevanz-Sortierung (Score 0). Für volles Funktionsumfang im Admin Panel → **Billing** Pay-as-you-go aktivieren – ein kompletter Lauf kostet typischerweise wenige Cent.

### Backoff bei HTTP 429

Chat-Aufrufe (Extraktion der Websuche-Ergebnisse und Relevanz-Scoring) werden bei `429 Rate limit exceeded` (Code 1300) automatisch wiederholt – bis zu 7 Versuche mit wachsender Pause (10 s, 20 s, 40 s, danach max. 60 s). Enthält die Antwort einen `Retry-After`-Header, wird diese Wartezeit respektiert. Zwischen den Scoring-Chunks liegt zusätzlich ein fester Abstand von 5 Sekunden, damit die Requests-per-Minute-Limits des Free Tiers nicht geburstet werden. Scheitert ein Scoring-Chunk endgültig, bleiben dessen Anzeigen unbenotet (Score 0), die Ausführung läuft weiter.

## Digest in einer Document Library

Im Studio eine Library anlegen (oder die bestehende **Job Digests**, ID `01a22cf6-ded6-70a7-b9f6-deeb79d51dbf`) und ihre ID als `library_id` übergeben. Jede Ausführung legt dort `job-digest-<Ort>-<Datum>.md` ab.

## Entwicklung

```bash
cd apps/worker
uv run --all-packages pytest tests/ -q          # Tests
cd .. && bunx nx run worker:semgrep             # Advisory-Regeln
```

Der Worker wird von `apps/worker/src/worker/entrypoints/worker.py` automatisch erkannt; neue Workflows genügt eine Datei in `apps/worker/src/worker/workflows/`.
