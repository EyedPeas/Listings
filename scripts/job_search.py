"""Standalone job aggregator for the German software-developer job market.

Runs without the Mistral Workflows platform - only Python, an API key and two
packages are needed:

    pip install "mistralai>=3.6.0" httpx
    export MISTRAL_API_KEY=dein-key
    python scripts/job_search.py --keywords Python Kubernetes --location Berlin \
        --remote-only --min-salary 60000 --library-id <id> --output digest.md

Sources:
- Bundesagentur für Arbeit Jobsuche API (official, full descriptions) and
  Adzuna (aggregator, free credentials) are the defaults - both need no chat
  model and work without API billing.
- LinkedIn, Indeed and Stepstone are optional via --sources; they run through
  a web-search agent (no open APIs) and need API billing + web-search quota.

Results are deduplicated, filtered, scored against the profile, and rendered as
a markdown digest written to --output and optionally uploaded to a Mistral
document library.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import re
import sys
from datetime import date

import httpx
from mistralai.client import Mistral
from mistralai.client.models import File, TextChunk, WebSearchTool
from pydantic import BaseModel, Field

JOBSUCHE_BASE_URL = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc"
JOBSUCHE_API_KEY = "jobboerse-jobsuche"
JOBSUCHE_DETAIL_URL = "https://www.arbeitsagentur.de/jobsuche/jobdetail"

WEB_BOARDS = {
    "linkedin": "www.linkedin.com/jobs",
    "indeed": "de.indeed.com",
    "stepstone": "www.stepstone.de",
}

CONTRACT_TYPE_TO_ARBEITSZEIT = {
    "vollzeit": "vz",
    "full-time": "vz",
    "teilzeit": "tz",
    "part-time": "tz",
    "minijob": "mj",
}


class JobPosting(BaseModel):
    title: str
    company: str = ""
    location: str = ""
    source: str = ""
    url: str = ""
    description: str = ""
    remote: bool = False
    salary_min_eur: int | None = None
    salary_max_eur: int | None = None
    contract_type: str = ""
    published_at: str = ""


class JobPostingList(BaseModel):
    postings: list[JobPosting] = Field(default_factory=list)


class ScoredPosting(JobPosting):
    match_score: int = 0
    match_reason: str = ""


class ScoringVerdicts(BaseModel):
    verdicts: list[ScoringVerdict] = Field(default_factory=list)


class ScoringVerdict(BaseModel):
    index: int
    match_score: int = Field(ge=0, le=100)
    match_reason: str = ""


class Options:
    def __init__(self, args: argparse.Namespace) -> None:
        self.keywords: list[str] = args.keywords
        self.location: str = args.location
        self.radius_km: int = args.radius
        self.salary_min_eur: int | None = args.min_salary
        self.remote_only: bool = args.remote_only
        self.contract_type: str | None = args.contract_type
        self.published_since_days: int = args.since_days
        self.excluded_terms: list[str] = args.exclude
        self.exclude_temp_agencies: bool = not args.include_temp_agencies
        self.max_results_per_source: int = args.max_results
        self.sources: list[str] = args.sources
        self.profile: str = args.profile
        self.library_id: str | None = args.library_id
        self.output: str = args.output
        self.dry_run: bool = args.dry_run


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--keywords", nargs="+", default=["Softwareentwickler", "Software Developer"])
    parser.add_argument("--location", default="Berlin")
    parser.add_argument("--radius", type=int, default=25)
    parser.add_argument("--min-salary", type=int, default=None)
    parser.add_argument("--remote-only", action="store_true")
    parser.add_argument("--contract-type", default=None)
    parser.add_argument("--since-days", type=int, default=28, choices=[0, 1, 7, 14, 28])
    parser.add_argument("--exclude", nargs="*", default=[])
    parser.add_argument("--include-temp-agencies", action="store_true")
    parser.add_argument("--max-results", type=int, default=20)
    parser.add_argument(
        "--sources",
        nargs="+",
        default=["arbeitsagentur", "adzuna"],
        choices=["arbeitsagentur", "adzuna"] + list(WEB_BOARDS),
    )
    parser.add_argument("--profile", default="", help="Profiltext für das Relevanz-Scoring")
    parser.add_argument("--library-id", default=None, help="Mistral Document Library ID für den Upload")
    parser.add_argument("--output", default=None, help="Markdown-Ausgabedatei (Standard: job-digest-<ort>.md)")
    parser.add_argument("--dry-run", action="store_true", help="Nicht in die Document Library hochladen")
    return parser.parse_args(argv)


async def fetch_arbeitsagentur_jobs(client: httpx.AsyncClient, options: Options) -> list[JobPosting]:
    query: dict[str, str | int] = {
        "was": " ".join(options.keywords),
        "wo": options.location,
        "umkreis": options.radius_km,
        "angebotsart": 1,
        "size": 100,
        "page": 1,
        "veroeffentlichtseit": options.published_since_days,
    }
    arbeitszeit = CONTRACT_TYPE_TO_ARBEITSZEIT.get((options.contract_type or "").lower())
    if arbeitszeit:
        query["arbeitszeit"] = arbeitszeit
    if options.exclude_temp_agencies:
        query["zeitarbeit"] = "false"
        query["pav"] = "false"

    headers = {"X-API-Key": JOBSUCHE_API_KEY, "Accept": "application/json"}

    def map_job(item: dict, description: str = "") -> JobPosting | None:
        title = item.get("stellenangebotsTitel") or ""
        if not title:
            return None
        locations = item.get("stellenlokationen") or []
        ort = (locations[0].get("adresse") or {}).get("ort") if locations else ""
        salary_min = None
        salary_max = None
        if item.get("verguetungsangabe") == "JAHRESGEHALT":
            salary_min = item.get("gehaltsspanneVon")
            salary_max = item.get("gehaltsspanneBis") or item.get("festgehalt")
        refnr = item.get("referenznummer") or ""
        return JobPosting(
            title=title,
            company=item.get("firma") or "",
            location=ort or options.location,
            source="arbeitsagentur",
            url=f"{JOBSUCHE_DETAIL_URL}/{refnr}" if refnr else "",
            description=description,
            remote=bool(item.get("homeofficemoeglich")),
            salary_min_eur=salary_min,
            salary_max_eur=salary_max,
            contract_type=item.get("vertragsdauer") or "",
            published_at=item.get("ersteVeroeffentlichungsdatum") or "",
        )

    response = await client.get(f"{JOBSUCHE_BASE_URL}/v6/jobs", headers=headers, params=query)
    response.raise_for_status()
    items = response.json().get("ergebnisliste", [])[: options.max_results_per_source]

    async def fetch_description(item: dict) -> str:
        refnr = item.get("referenznummer")
        if not refnr:
            return ""
        try:
            encoded = base64.b64encode(refnr.encode()).decode()
            detail = await client.get(f"{JOBSUCHE_BASE_URL}/v4/jobdetails/{encoded}", headers=headers)
            detail.raise_for_status()
            return detail.json().get("stellenangebotsBeschreibung") or ""
        except httpx.HTTPError:
            return ""

    descriptions = await asyncio.gather(*[fetch_description(item) for item in items])
    postings = []
    for item, description in zip(items, descriptions, strict=True):
        posting = map_job(item, description)
        if posting is not None:
            postings.append(posting)
    return postings


async def search_job_board(mistral: Mistral, source: str, options: Options) -> list[JobPosting]:
    site = WEB_BOARDS.get(source)
    if site is None:
        return []

    prompt = (
        f"Suche auf {site} nach aktuellen Stellenanzeigen."
        f" Suchbegriffe: {', '.join(options.keywords)}."
        f" Ort: {options.location} (Umkreis {options.radius_km} km)."
    )
    if options.remote_only:
        prompt += "\nNur Positionen mit Homeoffice/Remote."
    if options.salary_min_eur:
        prompt += f"\nJahresgehalt idealerweise ab {options.salary_min_eur} EUR brutto."
    if options.contract_type:
        prompt += f"\nVertragsart: {options.contract_type}."
    if options.excluded_terms:
        prompt += f"\nSchließe Angebote mit diesen Begriffen aus: {', '.join(options.excluded_terms)}."
    if options.profile:
        prompt += f"\nProfil des Kandidaten: {options.profile}"
    prompt += (
        f"\nGib höchstens {options.max_results_per_source} Treffer zurück."
        " Antworte ausschließlich mit einem JSON-Objekt:"
        ' {"postings": [{"title", "company", "location", "source", "url",'
        ' "description", "remote", "salary_min_eur", "salary_max_eur",'
        ' "contract_type", "published_at"}]}'
        " ohne Quelle, die keine echte Stellenanzeige ist. Verwende null für"
        f" unbekannte Werte und \"source\": \"{source}\"."
    )

    conversation = await mistral.beta.conversations.start_async(
        inputs=prompt,
        model="mistral-medium-latest",
        tools=[WebSearchTool()],
        instructions=(
            "You scout job postings on German job boards. Use web search, open the "
            "board's own job pages and only report postings you actually saw, each "
            "with its real URL. Answer in German."
        ),
    )
    answer = "\n".join(output.text for output in conversation.outputs if isinstance(output, TextChunk))
    return await extract_postings(mistral, answer, source)


async def _chat_parse_with_backoff(mistral: Mistral, model, messages) -> JobPostingList | ScoringVerdicts:
    """Retry a chat-parse call on the API's 429 rate limit with growing waits."""
    max_attempts = 7
    delay = 10.0
    for attempt in range(max_attempts):
        try:
            return await mistral.chat.parse_async(
                model="mistral-small-latest", messages=messages, response_format=model
            )
        except Exception as error:
            raw = getattr(error, "raw_response", None)
            rate_limited = (
                getattr(raw, "status_code", None) == 429 or "Status 429" in str(error)
            )
            if not rate_limited or attempt == max_attempts - 1:
                raise
            wait = delay
            headers = getattr(raw, "headers", None)
            if headers is not None:
                try:
                    wait = max(wait, float(headers.get("retry-after", 0)))
                except (TypeError, ValueError):
                    pass
            await asyncio.sleep(wait)
            delay = min(delay * 2, 60.0)


async def extract_postings(mistral: Mistral, text: str, source: str) -> list[JobPosting]:
    messages = [
        {
            "role": "user",
            "content": (
                "Extrahiere aus dem folgenden Text alle Stellenanzeigen als JSON."
                ' Antworte nur mit {"postings": [...]}, Felder: title, company,'
                " location, source, url, description, remote (bool),"
                " salary_min_eur, salary_max_eur, contract_type, published_at."
                " Jahregehälter in EUR; unbekannte Werte null.\n\n" + text
            ),
        }
    ]
    parsed = await _chat_parse_with_backoff(mistral, JobPostingList, messages)
    return [p.model_copy(update={"source": p.source or source}) for p in parsed.postings]


async def score_listings(mistral: Mistral, postings: list[JobPosting], options: Options) -> list[ScoredPosting]:
    if not postings:
        return []
    scored = [ScoredPosting(**p.model_dump()) for p in postings]
    profile = options.profile or "Erfahrener Softwareentwickler mit Fokus auf: " + ", ".join(options.keywords)
    chunk_size = 20
    for start in range(0, len(scored), chunk_size):
        chunk = scored[start : start + chunk_size]
        rendered = [
            f"[{offset}] {p.title} | {p.company} | {p.location} | remote={p.remote}\n{p.description[:600]}"
            for offset, p in enumerate(chunk)
        ]
        try:
            messages = [
                {
                    "role": "user",
                    "content": (
                        "Bewerte für einen Softwareentwickler, wie gut jede Stellenanzeige passt.\n"
                        f"Profil/Suchwörter: {profile}\n"
                        f"Gewünschte Vertragsart: {options.contract_type or 'beliebig'}\n"
                        f"Nur Homeoffice: {options.remote_only}\n\n"
                        "Anzeigen:\n" + "\n\n".join(rendered) + "\n\n"
                        "Antworte nur mit JSON: {\"verdicts\": [{\"index\": <int>,"
                        " \"match_score\": <0-100>, \"match_reason\": \"<ein Satz, Deutsch>\"}]}"
                        " für jeden Index."
                    ),
                }
            ]
            parsed = await _chat_parse_with_backoff(mistral, ScoringVerdicts, messages)
        except Exception as error:
            print(f"Scoring übersprungen ({type(error).__name__}: {error})", file=sys.stderr)
            continue
        for verdict in parsed.verdicts:
            if 0 <= verdict.index < len(chunk):
                chunk[verdict.index].match_score = verdict.match_score
                chunk[verdict.index].match_reason = verdict.match_reason
        if start + chunk_size < len(scored):
            await asyncio.sleep(5)
    return sorted(scored, key=lambda p: -p.match_score)


def filter_postings(postings: list[JobPosting], options: Options) -> list[JobPosting]:
    filtered = []
    for posting in postings:
        if options.remote_only and not posting.remote:
            continue
        haystack = f"{posting.title} {posting.company} {posting.description}".lower()
        if any(term.lower() in haystack for term in options.excluded_terms):
            continue
        known = [v for v in (posting.salary_min_eur, posting.salary_max_eur) if v is not None]
        if options.salary_min_eur and known and max(known) < options.salary_min_eur:
            continue
        if options.contract_type and options.contract_type.lower() not in posting.contract_type.lower():
            continue
        filtered.append(posting)
    return filtered


def dedupe_postings(postings: list[JobPosting]) -> list[JobPosting]:
    seen = set()
    unique = []
    for posting in postings:
        key = f"{' '.join(posting.title.lower().split())}|{' '.join(posting.company.lower().split())}"
        if key not in seen:
            seen.add(key)
            unique.append(posting)
    return unique


def fmt_salary(posting: JobPosting) -> str:
    def eur(value: int) -> str:
        return f"{value:,} €".replace(",", ".")

    if posting.salary_min_eur and posting.salary_max_eur:
        return f"{eur(posting.salary_min_eur)}–{eur(posting.salary_max_eur)}"
    if posting.salary_min_eur:
        return f"ab {eur(posting.salary_min_eur)}"
    if posting.salary_max_eur:
        return f"bis {eur(posting.salary_max_eur)}"
    return "k. A."


def render_digest(postings: list[ScoredPosting], stats: list[dict], options: Options) -> str:
    lines = [
        "# Stellenanzeigen-Digest",
        "",
        f"**Suche:** {', '.join(options.keywords)} · {options.location} (+{options.radius_km} km)"
        f" · veröffentlicht seit ≤ {options.published_since_days} Tagen",
    ]
    if options.remote_only:
        lines.append("**Filter:** nur Homeoffice")
    if options.salary_min_eur:
        lines.append(f"**Gehalt ab:** {options.salary_min_eur:,} €/Jahr".replace(",", "."))
    if options.contract_type:
        lines.append(f"**Vertragsart:** {options.contract_type}")
    if options.excluded_terms:
        lines.append(f"**Ausgeschlossen:** {', '.join(options.excluded_terms)}")
    lines += ["", "| Quelle | gefunden | nach Filter |", "| --- | --- | --- |"]
    lines += [f"| {s['source']} | {s['found']} | {s['kept']} |" for s in stats]
    lines += ["", f"## {len(postings)} Treffer (nach Relevanz sortiert)", ""]
    if not postings:
        lines.append("_Keine Treffer für diese Suchparameter._")
    for i, posting in enumerate(postings, start=1):
        lines.append(f"### {i}. {posting.title} — {posting.match_score}/100")
        meta = [part for part in [posting.company, posting.location or None, posting.source] if part]
        lines.append(f"*{' · '.join(meta)}*")
        extras = [f"Gehalt: {fmt_salary(posting)}"]
        if posting.remote:
            extras.append("Homeoffice möglich")
        if posting.contract_type:
            extras.append(posting.contract_type)
        if posting.published_at:
            extras.append(f"veröffentlicht: {posting.published_at}")
        lines.append(" · ".join(extras))
        lines.append("")
        if posting.url:
            lines.append(f"[Zur Anzeige]({posting.url})")
            lines.append("")
        if posting.match_reason:
            lines.append(f"> {posting.match_reason}")
            lines.append("")
    return "\n".join(lines)


def upload_digest(mistral: Mistral, markdown: str, library_id: str, name: str) -> str:
    document = mistral.beta.libraries.documents.upload(
        library_id=library_id,
        file=File(file_name=f"{name}.md", content=markdown.encode("utf-8"), content_type="text/markdown"),
    )
    return document.id


async def main_async(argv: list[str] | None = None) -> int:
    options = Options(parse_args(argv))
    api_key = os.environ.get("MISTRAL_API_KEY")
    if not api_key:
        print("Fehler: MISTRAL_API_KEY ist nicht gesetzt.", file=sys.stderr)
        return 2
    mistral = Mistral(api_key=api_key)

    stats: list[dict] = []
    collected: list[JobPosting] = []
    async with httpx.AsyncClient(timeout=30.0) as http:
        for source in options.sources:
            if source == "arbeitsagentur":
                found = await fetch_arbeitsagentur_jobs(http, options)
            else:
                try:
                    found = await search_job_board(mistral, source, options)
                except Exception as error:
                    print(f"Quelle {source} fehlgeschlagen: {type(error).__name__}: {error}", file=sys.stderr)
                    found = []
            kept = filter_postings(found, options)
            stats.append({"source": source, "found": len(found), "kept": len(kept)})
            collected.extend(kept)
            print(f"{source}: {len(found)} gefunden, {len(kept)} nach Filter", file=sys.stderr)

    unique = dedupe_postings(collected)
    ranked = await score_listings(mistral, unique, options)
    digest = render_digest(ranked, stats, options)

    output = options.output or f"job-digest-{re.sub(r'[^a-zA-Z0-9]+', '-', options.location.lower())}-{date.today().isoformat()}.md"
    with open(output, "w", encoding="utf-8") as handle:
        handle.write(digest)
    print(f"Digest geschrieben: {output} ({len(ranked)} Treffer)", file=sys.stderr)

    if options.library_id and not options.dry_run:
        try:
            name = output.removesuffix(".md")
            document_id = upload_digest(mistral, digest, options.library_id, name)
            print(f"In Library hochgeladen: {document_id}", file=sys.stderr)
        except Exception as error:
            print(f"Library-Upload fehlgeschlagen: {type(error).__name__}: {error}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_async()))
