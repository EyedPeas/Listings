"""Unit tests for the job aggregator's pure helpers and a mocked workflow run."""

import asyncio
from datetime import timedelta

import httpx
import pytest
from mistralai.workflows.testing import create_test_worker

import worker.workflows.job_aggregator as job_aggregator
from worker.workflows.job_aggregator import (
    JobPosting,
    JobSearchInput,
    ScoredPosting,
    ScoringVerdict,
    ScoringVerdicts,
    SourceStats,
    dedupe_postings,
    filter_postings,
    render_digest,
)


def test_adzuna_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_send(_client, _request, **_kwargs):
        req = httpx.Request("GET", "https://api.adzuna.com/v1/api/jobs/de/search/1")
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "Python Developer (m/w/d)",
                        "description": "Remote-friendly Python role",
                        "redirect_url": "https://example.com/job/1",
                        "company": {"display_name": "Adzuna Tech"},
                        "location": {"display_name": "München"},
                        "salary_min": 60000,
                        "salary_max": 75000,
                        "contract_time": "full_time",
                        "created": "2026-01-05T10:00:00Z",
                    },
                    {"title": ""},
                ]
            },
            request=req,
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", fake_send)
    monkeypatch.setenv("ADZUNA_APP_ID", "id")
    monkeypatch.setenv("ADZUNA_APP_KEY", "key")

    posting = asyncio.run(job_aggregator.fetch_adzuna_jobs(JobSearchInput(location="München")))[0]
    assert posting.title == "Python Developer (m/w/d)"
    assert posting.company == "Adzuna Tech"
    assert posting.remote is True
    assert posting.salary_min_eur == 60000
    assert posting.contract_type == "Vollzeit"
    assert posting.source == "adzuna"


def _posting(**overrides) -> JobPosting:
    defaults = {"title": "Softwareentwickler", "company": "ACME", "source": "arbeitsagentur"}
    defaults.update(overrides)
    return JobPosting(**defaults)


def test_remote_only_filter() -> None:
    params = JobSearchInput(remote_only=True)
    kept = filter_postings(
        [_posting(remote=True), _posting(remote=False, title="Onsite Dev")], params
    )
    assert [p.title for p in kept] == ["Softwareentwickler"]


def test_excluded_terms_filter() -> None:
    params = JobSearchInput(excluded_terms=["java"])
    kept = filter_postings(
        [_posting(description="Legacy Java stack"), _posting(description="Python, Go, K8s")], params
    )
    assert [p.title for p in kept] == ["Softwareentwickler"]


def test_salary_filter_ignores_unknown_salaries() -> None:
    params = JobSearchInput(salary_min_eur=60000)
    kept = filter_postings(
        [
            _posting(salary_min_eur=50000),
            _posting(salary_max_eur=70000),
            _posting(),
        ],
        params,
    )
    assert [p.title for p in kept] == ["Softwareentwickler", "Softwareentwickler"]


def test_dedupe_keeps_first_occurrence() -> None:
    unique = dedupe_postings(
        [
            _posting(source="arbeitsagentur", url="https://a"),
            _posting(source="linkedin", url="https://b"),
            _posting(company="acme", title="softwareentwickler"),
        ]
    )
    assert len(unique) == 1
    assert unique[0].source == "arbeitsagentur"


def test_digest_renders_ranked_list() -> None:
    params = JobSearchInput(keywords=["Python"], location="München", salary_min_eur=60000)
    stats = [SourceStats(source="arbeitsagentur", found=2, after_filter=1)]
    digest = render_digest(
        [ScoredPosting(**_posting(company="Munich Devs", location="München").model_dump(), match_score=88, match_reason="Passt gut")],
        params,
        stats,
    )
    assert "# Stellenanzeigen-Digest" in digest
    assert "**Gehalt ab:** 60.000" in digest
    assert "88/100" in digest
    assert "Passt gut" in digest
    assert "| arbeitsagentur | 2 | 1 |" in digest


def _search_response(items: list[dict]) -> httpx.Response:
    request = httpx.Request("GET", "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v6/jobs")
    return httpx.Response(200, json={"ergebnisliste": items}, request=request)


async def test_workflow_aggregates_and_ranks(temporal_env, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_send(_client, _request, **_kwargs):
        return _search_response(
            [
                {
                    "stellenangebotsTitel": "Senior Python Developer",
                    "firma": "Berlin Tech",
                    "stellenlokationen": [{"adresse": {"ort": "Berlin"}}],
                    "homeofficemoeglich": True,
                    "verguetungsangabe": "JAHRESGEHALT",
                    "gehaltsspanneVon": 65000,
                    "referenznummer": "10001-1002716922-S",
                    "ersteVeroeffentlichungsdatum": "2026-01-05",
                },
                {
                    "stellenangebotsTitel": "Java Legacy Maintainer",
                    "firma": "Old Corp",
                    "homeofficemoeglich": False,
                },
            ]
        )

    async def fake_chat_parse(model_class, _request):
        if model_class is ScoringVerdicts:
            return ScoringVerdicts(
                verdicts=[ScoringVerdict(index=0, match_score=90, match_reason="Sehr gut")]
            )
        return job_aggregator.JobPostingList(postings=[])

    class FakeOutput:
        text = "keine Anzeigen gefunden"

    class FakeConversation:
        outputs = [FakeOutput()]

    async def fake_start_conversation(_params):
        return FakeConversation()

    monkeypatch.setattr(httpx.AsyncClient, "send", fake_send)
    monkeypatch.setattr(job_aggregator, "chat_parse_to_model", fake_chat_parse)
    monkeypatch.setattr(job_aggregator, "mistralai_start_conversation", fake_start_conversation)

    params = JobSearchInput(
        keywords=["Python"],
        location="Berlin",
        excluded_terms=["java"],
        remote_only=True,
        sources=["arbeitsagentur", "linkedin"],
    )
    async with create_test_worker(
        temporal_env,
        workflows=[job_aggregator.JobAggregator],
        activities=[
            job_aggregator.fetch_arbeitsagentur_jobs,
            job_aggregator.fetch_adzuna_jobs,
            job_aggregator.search_job_board,
            job_aggregator.score_listings,
            job_aggregator.publish_digest_to_library,
        ],
    ):
        handle = await temporal_env.client.start_workflow(
            "job-aggregator",
            params,
            id="test-job-aggregator",
            task_queue="test-task-queue",
            execution_timeout=timedelta(seconds=20),
        )
        result = await asyncio.wait_for(handle.result(), timeout=25)

    assert result["structuredContent"]["total_matches"] == 1
    assert result["structuredContent"]["sources"] == [
        {"source": "arbeitsagentur", "found": 2, "after_filter": 1, "error": ""},
        {"source": "linkedin", "found": 0, "after_filter": 0, "error": ""},
    ]
    digest = "\n".join(part["text"] for part in result["content"])
    assert "Senior Python Developer" in digest
    assert "Java Legacy Maintainer" not in digest
