"""Aggregate software-developer job postings across the German job market.

Primary source is the Bundesagentur für Arbeit Jobsuche API (the largest German
job database). The commercial boards (LinkedIn, Indeed, Stepstone) have no open
APIs, so they are queried through a web-search agent. Every parameter of the
search - keywords, location, salary, remote, contract type, exclusions - is
configurable per execution. Results are scored against the caller's profile and
returned as a markdown digest, optionally uploaded to a document library.
"""

from datetime import timedelta

from pydantic import BaseModel, Field

import mistralai.workflows as workflows
from mistralai.workflows.plugins.mistralai import (
    ChatAssistantWorkflowOutput,
    ChatCompletionRequest,
    ConversationRequest,
    TextOutput,
    UserMessage,
    chat_parse_to_model,
    get_mistral_client,
    mistralai_start_conversation,
)

JOBSUCHE_BASE_URL = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc"
JOBSUCHE_API_KEY = "jobboerse-jobsuche"
JOBSUCHE_DETAIL_URL = "https://www.arbeitsagentur.de/jobsuche/jobdetail"

WEB_BOARDS: dict[str, str] = {
    "linkedin": "www.linkedin.com/jobs",
    "indeed": "de.indeed.com",
    "stepstone": "www.stepstone.de",
}

ADZUNA_BASE_URL = "https://api.adzuna.com/v1/api/jobs/de/search"

DEFAULT_KEYWORDS = ["Softwareentwickler", "Software Developer"]
DEFAULT_SOURCES = ["arbeitsagentur", "linkedin", "indeed", "stepstone"]

CONTRACT_TYPE_TO_ARBEITSZEIT: dict[str, str] = {
    "vollzeit": "vz",
    "full-time": "vz",
    "fulltime": "vz",
    "teilzeit": "tz",
    "part-time": "tz",
    "parttime": "tz",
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


class SourceStats(BaseModel):
    source: str
    found: int = 0
    after_filter: int = 0
    error: str = ""


class JobSearchInput(BaseModel):
    keywords: list[str] = Field(default_factory=lambda: list(DEFAULT_KEYWORDS))
    location: str = "Berlin"
    radius_km: int = 25
    job_description: str = ""
    salary_min_eur: int | None = None
    remote_only: bool = False
    contract_type: str | None = None
    published_since_days: int = 28
    excluded_terms: list[str] = Field(default_factory=list)
    exclude_temp_agencies: bool = True
    max_results_per_source: int = 20
    sources: list[str] = Field(
        default_factory=lambda: list(DEFAULT_SOURCES) + ["adzuna"]
    )
    library_id: str | None = None


class PublishResult(BaseModel):
    uploaded: bool = False
    document_id: str | None = None
    error: str = ""


class ScoringVerdict(BaseModel):
    index: int
    match_score: int = Field(ge=0, le=100)
    match_reason: str = ""


class ScoringVerdicts(BaseModel):
    verdicts: list[ScoringVerdict] = Field(default_factory=list)


class JobSearchResult(BaseModel):
    digest_markdown: str
    total_matches: int
    sources: list[SourceStats]
    publish: PublishResult


async def _chat_parse_with_backoff(model_class, request):
    """Retry a chat-parse call on the API's 429 rate limit with growing waits."""
    with workflows.workflow.unsafe.imports_passed_through():
        import asyncio

    max_attempts = 7
    delay = 10.0
    for attempt in range(max_attempts):
        try:
            return await chat_parse_to_model(model_class, request)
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


def _is_excluded(posting: JobPosting, excluded_terms: list[str]) -> bool:
    haystack = f"{posting.title} {posting.company} {posting.description}".lower()
    return any(term.lower() in haystack for term in excluded_terms)


def _salary_ok(posting: JobPosting, salary_min_eur: int | None) -> bool:
    if salary_min_eur is None:
        return True
    known = [v for v in (posting.salary_min_eur, posting.salary_max_eur) if v is not None]
    if not known:
        return True
    return max(known) >= salary_min_eur


def _contract_ok(posting: JobPosting, contract_type: str | None) -> bool:
    if not contract_type:
        return True
    wanted = contract_type.lower()
    return wanted in posting.contract_type.lower()


def filter_postings(postings: list[JobPosting], params: JobSearchInput) -> list[JobPosting]:
    filtered = []
    for posting in postings:
        if params.remote_only and not posting.remote:
            continue
        if _is_excluded(posting, params.excluded_terms):
            continue
        if not _salary_ok(posting, params.salary_min_eur):
            continue
        if not _contract_ok(posting, params.contract_type):
            continue
        filtered.append(posting)
    return filtered


def _dedupe_key(posting: JobPosting) -> str:
    title = " ".join(posting.title.lower().split())
    company = " ".join(posting.company.lower().split())
    return f"{title}|{company}"


def dedupe_postings(postings: list[JobPosting]) -> list[JobPosting]:
    seen: set[str] = set()
    unique = []
    for posting in postings:
        key = _dedupe_key(posting)
        if key in seen:
            continue
        seen.add(key)
        unique.append(posting)
    return unique


def _fmt_salary(posting: JobPosting) -> str:
    if posting.salary_min_eur and posting.salary_max_eur:
        return f"{posting.salary_min_eur:,}–{posting.salary_max_eur:,} €".replace(",", ".")
    if posting.salary_min_eur:
        return f"ab {posting.salary_min_eur:,} €".replace(",", ".")
    if posting.salary_max_eur:
        return f"bis {posting.salary_max_eur:,} €".replace(",", ".")
    return "k. A."


def render_digest(ranked: list[ScoredPosting], params: JobSearchInput, stats: list[SourceStats]) -> str:
    lines = [
        "# Stellenanzeigen-Digest",
        "",
        f"**Suche:** {', '.join(params.keywords)} · {params.location} (+{params.radius_km} km)"
        f" · veröffentlicht seit ≤ {params.published_since_days} Tagen",
    ]
    if params.remote_only:
        lines.append("**Filter:** nur Homeoffice")
    if params.salary_min_eur:
        lines.append(f"**Gehalt ab:** {params.salary_min_eur:,} €/Jahr".replace(",", "."))
    if params.contract_type:
        lines.append(f"**Vertragsart:** {params.contract_type}")
    if params.excluded_terms:
        lines.append(f"**Ausgeschlossen:** {', '.join(params.excluded_terms)}")
    lines += ["", "| Quelle | gefunden | nach Filter |", "| --- | --- | --- |"]
    lines += [f"| {s.source} | {s.found} | {s.after_filter} |" for s in stats]
    failed = [s for s in stats if s.error]
    if failed:
        lines += ["", "## Fehlgeschlagene Quellen", ""]
        lines += [f"- **{s.source}**: {s.error}" for s in failed]
    lines += ["", f"## {len(ranked)} Treffer (nach Relevanz sortiert)", ""]
    if not ranked:
        lines.append("_Keine Treffer für diese Suchparameter._")
    for i, posting in enumerate(ranked, start=1):
        score = getattr(posting, "match_score", 0)
        reason = getattr(posting, "match_reason", "")
        lines.append(f"### {i}. {posting.title} — {score}/100")
        meta = [part for part in [posting.company, posting.location or None, posting.source] if part]
        lines.append(f"*{' · '.join(meta)}*")
        extras = [f"Gehalt: {_fmt_salary(posting)}"]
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
        if reason:
            lines.append(f"> {reason}")
            lines.append("")
    return "\n".join(lines)


@workflows.activity(start_to_close_timeout=timedelta(seconds=300), retry_policy_max_attempts=3)
async def fetch_arbeitsagentur_jobs(params: JobSearchInput) -> list[JobPosting]:
    """Query the Bundesagentur für Arbeit Jobsuche API and normalize the results."""
    import base64

    with workflows.workflow.unsafe.imports_passed_through():
        import asyncio

        import httpx

    def map_job(item: dict, description: str = "") -> JobPosting | None:
        title = item.get("stellenangebotsTitel") or ""
        if not title:
            return None
        locations = item.get("stellenlokationen") or []
        ort = ""
        if locations:
            ort = ((locations[0].get("adresse") or {}).get("ort")) or ""
        salary_min = None
        salary_max = None
        if item.get("verguetungsangabe") == "JAHRESGEHALT":
            salary_min = item.get("gehaltsspanneVon")
            salary_max = item.get("gehaltsspanneBis") or item.get("festgehalt")
        refnr = item.get("referenznummer") or ""
        return JobPosting(
            title=title,
            company=item.get("firma") or "",
            location=ort or params.location,
            source="arbeitsagentur",
            url=f"{JOBSUCHE_DETAIL_URL}/{refnr}" if refnr else "",
            description=description,
            remote=bool(item.get("homeofficemoeglich")),
            salary_min_eur=salary_min,
            salary_max_eur=salary_max,
            contract_type=item.get("vertragsdauer") or "",
            published_at=item.get("ersteVeroeffentlichungsdatum") or "",
        )

    arbeitszeit = CONTRACT_TYPE_TO_ARBEITSZEIT.get((params.contract_type or "").lower())
    query: dict[str, str | int] = {
        "was": " ".join(params.keywords),
        "wo": params.location,
        "umkreis": params.radius_km,
        "angebotsart": 1,
        "size": 100,
        "page": 1,
        "veroeffentlichtseit": params.published_since_days,
    }
    if arbeitszeit:
        query["arbeitszeit"] = arbeitszeit
    if params.exclude_temp_agencies:
        query["zeitarbeit"] = "false"
        query["pav"] = "false"

    headers = {"X-API-Key": JOBSUCHE_API_KEY, "Accept": "application/json"}
    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.get(f"{JOBSUCHE_BASE_URL}/v6/jobs", headers=headers, params=query)
        response.raise_for_status()
        items = response.json().get("ergebnisliste", [])[: params.max_results_per_source]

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

        descriptions = await asyncio.gather(
            *[fetch_description(item) for item in items], return_exceptions=True
        )

    postings = []
    for item, description in zip(items, descriptions, strict=True):
        text = description if isinstance(description, str) else ""
        posting = map_job(item, text)
        if posting is not None:
            postings.append(posting)
    return postings


@workflows.activity(start_to_close_timeout=timedelta(seconds=60), retry_policy_max_attempts=3)
async def fetch_adzuna_jobs(params: JobSearchInput) -> list[JobPosting]:
    """Query the Adzuna aggregator API (free tier covers many German boards)."""
    import os

    with workflows.workflow.unsafe.imports_passed_through():
        import httpx

    app_id = os.environ.get("ADZUNA_APP_ID", "")
    app_key = os.environ.get("ADZUNA_APP_KEY", "")
    if not app_id or not app_key:
        raise workflows.WorkflowError(
            "ADZUNA_APP_ID/ADZUNA_APP_KEY sind nicht gesetzt - Adzuna-Quelle "
            "übersprungen (Kostenlose Registrierung: developer.adzuna.com).",
            non_retryable=True,
        )

    def map_job(item: dict) -> JobPosting:
        text = f"{item.get('title', '')} {item.get('description', '')}".lower()
        contract = {"full_time": "Vollzeit", "part_time": "Teilzeit"}.get(
            item.get("contract_time") or "", ""
        )
        return JobPosting(
            title=item.get("title") or "",
            company=(item.get("company") or {}).get("display_name") or "",
            location=(item.get("location") or {}).get("display_name") or params.location,
            source="adzuna",
            url=item.get("redirect_url") or "",
            description=item.get("description") or "",
            remote="remote" in text or "homeoffice" in text or "home office" in text,
            salary_min_eur=item.get("salary_min"),
            salary_max_eur=item.get("salary_max"),
            contract_type=contract,
            published_at=(item.get("created") or "")[:10],
        )

    query: dict[str, str | int] = {
        "app_id": app_id,
        "app_key": app_key,
        "what": " ".join(params.keywords),
        "where": params.location,
        "results_per_page": min(params.max_results_per_source, 50),
        "max_days_old": max(params.published_since_days, 1),
        "content-type": "application/json",
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.get(f"{ADZUNA_BASE_URL}/1", params=query)
        response.raise_for_status()
        items = response.json().get("results", [])
    return [map_job(item) for item in items if item.get("title")]


@workflows.activity(start_to_close_timeout=timedelta(seconds=600), retry_policy_max_attempts=2)
async def search_job_board(source: str, params: JobSearchInput) -> list[JobPosting]:
    """Search one commercial job board through an inline web-search conversation."""
    site = WEB_BOARDS.get(source)
    if site is None:
        return []

    with workflows.workflow.unsafe.imports_passed_through():
        from mistralai.client.models import TextChunk, WebSearchTool

    prompt = (
        f"Suche auf {site} nach aktuellen Stellenanzeigen."
        f" Suchbegriffe: {', '.join(params.keywords)}."
        f" Ort: {params.location} (Umkreis {params.radius_km} km)."
    )
    if params.remote_only:
        prompt += "\nNur Positionen mit Homeoffice/Remote."
    if params.salary_min_eur:
        prompt += f"\nJahresgehalt idealerweise ab {params.salary_min_eur} EUR brutto."
    if params.contract_type:
        prompt += f"\nVertragsart: {params.contract_type}."
    if params.excluded_terms:
        prompt += f"\nSchließe Angebote mit diesen Begriffen aus: {', '.join(params.excluded_terms)}."
    if params.job_description:
        prompt += f"\nProfil des Kandidaten: {params.job_description}"
    prompt += (
        f"\nGib höchstens {params.max_results_per_source} Treffer zurück."
        " Antworte ausschließlich mit einem JSON-Objekt:"
        ' {"postings": [{"title", "company", "location", "source", "url",'
        ' "description", "remote", "salary_min_eur", "salary_max_eur",'
        ' "contract_type", "published_at"}]}'
        f" ohne Quelle, die keine echte Stellenanzeige ist. Verwende null für"
        f" unbekannte Werte und \"source\": \"{source}\"."
    )

    conversation = await mistralai_start_conversation(
        ConversationRequest(
            model="mistral-medium-latest",
            instructions=(
                "You scout job postings on German job boards. Use web search, open the "
                "board's own job pages and only report postings you actually saw, each "
                "with its real URL. Answer in German."
            ),
            tools=[WebSearchTool()],
            inputs=prompt,
        )
    )
    answer = "\n".join(
        output.text for output in conversation.outputs if isinstance(output, TextChunk)
    )
    request = ChatCompletionRequest(
        model="mistral-small-latest",
        messages=[
            UserMessage(
                content=(
                    "Extrahiere aus dem folgenden Text alle Stellenanzeigen als JSON."
                    ' Antworte nur mit {"postings": [...]}, Felder: title, company,'
                    " location, source, url, description, remote (bool),"
                    " salary_min_eur, salary_max_eur, contract_type, published_at."
                    " Jahregehälter in EUR; unbekannte Werte null.\n\n" + answer
                )
            )
        ],
    )
    parsed = await _chat_parse_with_backoff(JobPostingList, request)
    return [
        posting.model_copy(update={"source": posting.source or source})
        for posting in parsed.postings
    ]


@workflows.activity(start_to_close_timeout=timedelta(seconds=900), retry_policy_max_attempts=2)
async def score_listings(postings: list[JobPosting], params: JobSearchInput) -> list[ScoredPosting]:
    """Score each posting against the keywords and the candidate profile."""
    with workflows.workflow.unsafe.imports_passed_through():
        import asyncio

    if not postings:
        return []
    profile = (
        params.job_description
        or "Erfahrener Softwareentwickler mit Fokus auf: " + ", ".join(params.keywords)
    )
    chunk_size = 20
    scored: list[ScoredPosting] = []
    for start in range(0, len(postings), chunk_size):
        chunk = postings[start : start + chunk_size]
        rendered = []
        for offset, posting in enumerate(chunk):
            rendered.append(
                f"[{offset}] {posting.title} | {posting.company} | {posting.location}"
                f" | remote={posting.remote} | Gehalt: {_fmt_salary(posting)}\n"
                f"{posting.description[:600]}"
            )
        request = ChatCompletionRequest(
            model="mistral-small-latest",
            messages=[
                UserMessage(
                    content=(
                        "Bewerte für einen Softwareentwickler, wie gut jede Stellenanzeige passt.\n"
                        f"Profil/Suchwörter: {profile}\n"
                        f"Gewünschte Vertragsart: {params.contract_type or 'beliebig'}\n"
                        f"Nur Homeoffice: {params.remote_only}\n\n"
                        "Anzeigen:\n" + "\n\n".join(rendered) + "\n\n"
                        "Antworte nur mit JSON: {\"verdicts\": [{\"index\": <int>,"
                        " \"match_score\": <0-100>, \"match_reason\": \"<ein Satz, Deutsch>\"}]}"
                        " für jeden Index."
                    )
                )
            ],
        )
        try:
            verdicts = await _chat_parse_with_backoff(ScoringVerdicts, request)
        except Exception:
            continue
        for verdict in verdicts.verdicts:
            if 0 <= verdict.index < len(chunk):
                scored.append(
                    ScoredPosting(
                        **chunk[verdict.index].model_dump(),
                        match_score=verdict.match_score,
                        match_reason=verdict.match_reason,
                    )
                )
        if start + chunk_size < len(postings):
            await asyncio.sleep(5)
    return scored


@workflows.activity(start_to_close_timeout=timedelta(seconds=60), retry_policy_max_attempts=1)
async def publish_digest_to_library(markdown: str, library_id: str, name: str) -> PublishResult:
    """Upload the digest as a markdown document into the given document library."""
    with workflows.workflow.unsafe.imports_passed_through():
        from mistralai.client.models import File

    try:
        client = get_mistral_client()
        document = await client.beta.libraries.documents.upload_async(
            library_id=library_id,
            file=File(
                file_name=f"{name}.md",
                content=markdown.encode("utf-8"),
                content_type="text/markdown",
            ),
        )
    except Exception as error:
        return PublishResult(uploaded=False, error=f"{type(error).__name__}: {error}")
    return PublishResult(uploaded=True, document_id=document.id)


@workflows.workflow.define(name="job-aggregator")
class JobAggregator:
    @workflows.workflow.entrypoint
    async def run(self, params: JobSearchInput) -> ChatAssistantWorkflowOutput:
        all_postings: list[JobPosting] = []
        stats: list[SourceStats] = []
        for source in params.sources:
            source_error = ""
            try:
                if source == "arbeitsagentur":
                    found = await fetch_arbeitsagentur_jobs(params)
                elif source == "adzuna":
                    found = await fetch_adzuna_jobs(params)
                else:
                    found = await search_job_board(source, params)
            except (workflows.WorkflowError, workflows.ActivityError) as error:
                found = []
                source_error = f"{type(error).__name__}: {error}"
            filtered = filter_postings(found, params)
            stats.append(
                SourceStats(source=source, found=len(found), after_filter=len(filtered), error=source_error)
            )
            all_postings.extend(filtered)

        unique = dedupe_postings(all_postings)
        scored = await score_listings(unique, params)
        ranked = sorted(scored, key=lambda p: (-p.match_score,))
        digest = render_digest(ranked, params, stats)
        publish = PublishResult()
        if params.library_id:
            stamp = workflows.workflow.now().strftime("%Y-%m-%d")
            publish = await publish_digest_to_library(
                digest,
                params.library_id,
                f"job-digest-{params.location}-{stamp}",
            )

        return ChatAssistantWorkflowOutput(
            content=[TextOutput(text=digest)],
            structuredContent={
                "total_matches": len(ranked),
                "sources": [s.model_dump() for s in stats],
                "publish": publish.model_dump(),
            },
        )
