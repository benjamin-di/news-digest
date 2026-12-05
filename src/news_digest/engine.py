"""Read-only preparation: selection, novelty, retrieval and rendering.

Preparation never submits mail or writes delivery/story state. The caller owns
source/model lifetimes and supplies a person-scoped Markdown history directory.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import archive, registry, render, selection, synth, triage
from . import events as log_mod
from .config import (
    CLUSTER_GET_ATTEMPTS,
    DATE_FLOOR_DAYS,
    RETRIEVAL_DEADLINE_SECONDS,
    SCORE_THRESHOLD,
    SESSION_PROVIDERS,
    PipelineOptions,
)
from .ports import ArticleError, ArticleSource, HtmlRenderer, ModelClient, Target
from .schemas import Candidate, Cluster, Retrieved, SessionHealthSummary, SourceState

logger = logging.getLogger("news_digest.engine")


def _session_issue(health: SessionHealthSummary) -> SourceState | None:
    health_is_anomalous = health.health not in (None, "fresh")
    renewal_failures = health.consecutive_renewal_failures or 0
    has_renewal_error = health.last_renewal_error is not None
    if (
        health.status == "verified"
        and not health_is_anomalous
        and renewal_failures == 0
        and not has_renewal_error
    ):
        return None

    details: list[str] = []
    if health.status != "verified" and health.health is not None:
        details.append(f"status={health.status}")
    if renewal_failures:
        noun = "failure" if renewal_failures == 1 else "failures"
        details.append(f"{renewal_failures} renewal {noun}")
    if health.last_renewal_error is not None:
        details.append(f"last={health.last_renewal_error}")
    return SourceState(
        provider=health.provider,
        state=health.health or health.status,
        reason="; ".join(details) or None,
    )


async def _preflight_skiplist(
    client: ArticleSource,
) -> tuple[list[str], list[SourceState]]:
    """Build the retrieval skip-list and report stored session anomalies.

    Discovery is never gated here — FT/WSJ search is anonymous, and a provider
    whose search genuinely fails surfaces in SearchResponse.sources instead.
    A failed status read does NOT skip the provider: individual gets may still
    succeed. A stale verified session is advisory and retrieval still runs.
    """
    skiplist: list[str] = []
    issues: list[SourceState] = []
    for provider in SESSION_PROVIDERS:
        try:
            health = await client.session_status(provider)
        except Exception as exc:  # noqa: BLE001
            log_mod.event(
                logger,
                "preflight.status_error",
                provider=provider,
                error=str(exc)[:200],
            )
            issues.append(SourceState(provider, "unavailable", "status check failed"))
            continue
        issue = _session_issue(health)
        if issue is not None:
            issues.append(issue)
            log_mod.event(
                logger,
                "preflight.session_health",
                provider=provider,
                status=health.status,
                health=health.health,
                consecutive_renewal_failures=(health.consecutive_renewal_failures),
                last_renewal_error=health.last_renewal_error,
            )
        if health.status != "verified":
            skiplist.append(provider)
            log_mod.event(
                logger,
                "preflight.skiplist",
                provider=provider,
                status=health.status,
            )
    return skiplist, issues


async def _search_all(
    client: ArticleSource,
    companies: list[Target],
    seen: set[str],
    concurrency: int,
    now: datetime,
) -> tuple[list[Candidate], list[SourceState], int]:
    """Fan out bounded issuer aliases. Returns unique candidates/issues/hits."""
    sem = asyncio.Semaphore(concurrency)
    issues: dict[str, SourceState] = {}
    n_hits = 0
    all_candidates: list[Candidate] = []

    async def one(c: Target) -> None:
        nonlocal n_hits
        async with sem:
            hits_by_url: dict[str, dict] = {}
            failed_queries: list[str] = []
            successful_queries = 0
            for query in c.queries:
                try:
                    hits, sources = await client.search(query)
                except Exception as exc:  # noqa: BLE001
                    failed_queries.append(query)
                    log_mod.event(
                        logger,
                        "search.failed",
                        issuer=c.issuer,
                        query=query,
                        error=str(exc)[:200],
                    )
                    continue
                successful_queries += 1
                for hit in hits:
                    hits_by_url.setdefault(str(hit["url"]), hit)
                for source in sources:
                    if source.state != "ok":
                        issues.setdefault(source.provider, source)

            if failed_queries:
                state = "partial" if successful_queries else "failed"
                issues[f"search:{c.issuer}"] = SourceState(
                    "search",
                    state,
                    (f"{c.issuer}: {len(failed_queries)}/{len(c.queries)} query variants failed"),
                )
            n_hits += len(hits_by_url)
            all_candidates.extend(selection.select(c.issuer, list(hits_by_url.values()), seen, now))

    await asyncio.gather(*(one(c) for c in companies))
    return (
        selection.dedupe_across_issuers(all_candidates),
        list(issues.values()),
        n_hits,
    )


def _story_fields(cluster: Cluster) -> dict:
    return {
        "story_key": cluster.story_key,
        "novelty": cluster.novelty,
        "prior_gist": cluster.prior.gist if cluster.prior else None,
    }


async def _retrieve(
    client: ArticleSource,
    ordered_clusters: list[Cluster],
    skiplist: list[str],
    max_stories: int,
    now: datetime,
    *,
    prior_failures: Mapping[str, int] | None = None,
) -> tuple[list[Retrieved], list[Retrieved], list[Cluster]]:
    """Sequential per-story retrieval under cap + stage deadline.

    Returns (emitted, stale_filtered, deferred_clusters). One story = one cap
    slot; a terminal get failure falls back to the next member's URL (another
    outlet, same event) instead of rendering headline-only. A cluster defers
    whole — every member URL stays outside the seen-set (plan §4.2) — when
    nothing was told this fire but something recoverable remains: a deferred
    session, a retryable failure, or members past the attempts bound.
    """
    deadline = time.monotonic() + RETRIEVAL_DEADLINE_SECONDS
    floor = now - timedelta(days=DATE_FLOOR_DAYS)
    emitted: list[Retrieved] = []
    stale: list[Retrieved] = []
    deferred: list[Cluster] = []
    n_retrieved = 0

    for cluster in ordered_clusters:
        retrievable = [m for m in cluster.members if m.provider not in skiplist]
        if not retrievable:
            # A provider session can recover independently before the next
            # fire. Keep the story outside the seen-set instead of
            # permanently consuming it as a source-limited headline.
            providers = ", ".join(sorted({m.provider for m in cluster.members}))
            cluster.reason = f"provider session unavailable ({providers})"
            deferred.append(cluster)
            continue
        if n_retrieved >= max_stories or time.monotonic() > deadline:
            cluster.reason = "story cap or stage deadline reached"
            deferred.append(cluster)
            continue
        # One cap slot per story, charged up front and never refunded — the
        # cap is a load valve (a slot ≈ up to CLUSTER_GET_ATTEMPTS gets), so
        # a story that ends up deferring on recoverable failures still counts
        # against this fire's provider budget.
        n_retrieved += 1

        ordered_retrievable = (
            sorted(retrievable, key=lambda m: prior_failures.get(m.url, 0))
            if prior_failures
            else retrievable
        )
        attempts = ordered_retrievable[:CLUSTER_GET_ATTEMPTS]
        recoverable = False
        errors: list[str] = []
        failed_urls: list[str] = []
        retrieved: Retrieved | None = None
        for member in attempts:
            try:
                article = await client.get(member.url)
            except ArticleError as exc:
                failed_urls.append(member.url)
                renewal_pending = exc.action == "renewal_pending"
                if exc.retryable or renewal_pending:
                    category = exc.category or "unknown"
                    member.reason = (
                        f"renewal-pending retrieval failure ({category})"
                        if renewal_pending
                        else f"retryable retrieval failure ({category})"
                    )
                    recoverable = True
                    log_mod.event(
                        logger,
                        "retrieve.deferred",
                        url=member.url[:200],
                        category=category,
                        retry_after_seconds=exc.retry_after_seconds,
                        action=exc.action,
                        renewal_pending=renewal_pending,
                    )
                    continue
                log_mod.event(
                    logger,
                    "retrieve.failed",
                    url=member.url[:200],
                    category=exc.category,
                    error=str(exc)[:200],
                )
                errors.append(str(exc)[:300])
                continue
            except Exception as exc:  # noqa: BLE001
                failed_urls.append(member.url)
                log_mod.event(
                    logger,
                    "retrieve.failed",
                    url=member.url[:200],
                    error=str(exc)[:200],
                )
                errors.append(str(exc)[:300])
                continue

            published = article.get("published")
            retrieved_published = None
            if published:
                try:
                    retrieved_published = datetime.fromisoformat(str(published))
                except ValueError:
                    retrieved_published = None
                else:
                    if retrieved_published.tzinfo is None:
                        # naive comparison against the aware floor would
                        # TypeError and kill the fire before archive write
                        retrieved_published = retrieved_published.replace(tzinfo=timezone.utc)
            retrieved = Retrieved(
                candidate=member,
                disposition="full",
                body_markdown=str(article.get("body_markdown") or ""),
                word_count=int(article.get("word_count") or 0),
                retrieved_published=retrieved_published,
                siblings=[m for m in cluster.members if m is not member],
                **_story_fields(cluster),
            )
            break

        if retrieved is not None:
            # Post-retrieval date floor: undated SEARCH results bypass the
            # local floor by design; re-apply it on the retrieved date (plan
            # §4.3). The event is one story — the whole cluster goes stale.
            rp = retrieved.retrieved_published
            if rp is not None and rp < floor:
                for m in cluster.members:
                    m.reason = "stale at retrieval"
                retrieved.disposition = "stale"
                retrieved.body_markdown = ""
                retrieved.word_count = 0
                stale.append(retrieved)
                continue
            emitted.append(retrieved)
            continue

        untried = len(retrievable) > len(attempts)
        skiplisted = len(cluster.members) > len(retrievable)
        if recoverable or untried or skiplisted:
            causes = [
                cause
                for cause, hit in (
                    ("recoverable retrieval failures", recoverable),
                    ("members past the attempts bound", untried),
                    ("session-unavailable members", skiplisted),
                )
                if hit
            ]
            cluster.reason = "; ".join(causes)
            cluster.failed_urls = failed_urls
            deferred.append(cluster)
            continue
        # Terminal on every member: the story is told headline-only, once.
        primary = cluster.members[0]
        emitted.append(
            Retrieved(
                candidate=primary,
                disposition="unretrieved",
                error="; ".join(errors)[:300] or None,
                siblings=[m for m in cluster.members if m is not primary],
                **_story_fields(cluster),
            )
        )

    return emitted, stale, deferred


@dataclass
class PreparedDigest:
    subject: str | None
    html: str
    markdown: str
    metadata: dict


async def prepare(
    targets: list[Target],
    *,
    articles: ArticleSource,
    model: ModelClient,
    history_dir: Path,
    run_id: str,
    now: datetime,
    label: str,
    timezone_name: str = "UTC",
    options: PipelineOptions = PipelineOptions(),
    html_renderer: HtmlRenderer | None = None,
) -> PreparedDigest | None:
    """Prepare against a snapshot of history without writing state or sending.

    First use seeds all discovered URLs and sends nothing, preserving the
    original warm-start behavior. Models receive only editorial inputs.
    """
    if now.tzinfo is None:
        raise ValueError("run clock must be timezone-aware")
    date_str = now.astimezone(ZoneInfo(timezone_name)).date().isoformat()
    companies = targets
    client = articles
    wiki_slugs = {c.issuer: c.wiki_slug for c in companies}
    seen = selection.load_seen_urls(history_dir, now=now)
    prior_failures = selection.load_deferred_failure_counts(history_dir, now=now)
    story_registry = registry.load(history_dir, now=now)
    prev_fire_ts = archive.most_recent_fire_ts(history_dir)
    seeding = not selection.has_prior_archive(history_dir)

    skiplist, session_issues = await _preflight_skiplist(client)
    candidates, source_issues, n_hits = await _search_all(
        client, companies, seen, options.search_concurrency, now
    )
    if not candidates and source_issues:
        issue_summary = ", ".join(f"{s.provider}={s.state}" for s in source_issues)
        log_mod.event(
            logger,
            "discovery.failed",
            seeding=seeding,
            n_hits=n_hits,
            issues=[f"{s.provider}:{s.state}" for s in source_issues],
        )
        raise ArticleError(
            f"discovery failed with zero candidates ({issue_summary})",
            category="transport",
            retryable=True,
        )
    if seeding:
        return PreparedDigest(
            subject=None,
            html="",
            markdown=f"# Portfolio news — seed run {date_str}\n\n"
            f"Seeded {len(candidates)} URLs into the seen-set. No email sent.",
            metadata={
                "ts": now.isoformat(),
                "label": label,
                "run_id": run_id,
                "seed": True,
                "emitted_urls": [],
                "filtered_urls": [c.url for c in candidates],
                "filtered_detail": [
                    {"url": c.url, "issuer": c.issuer, "score": 0, "reason": "seed run"}
                    for c in candidates
                ],
                "stories": [],
            },
        )
    if not candidates:
        return None
    # ---- triage ------------------------------------------------------
    with log_mod.step(logger, "step3.triage", n=len(candidates)):
        triage_provider = await triage.run(
            candidates,
            registry=story_registry,
            model=model,
            run_id=run_id,
            timeout_seconds=options.timeout_synth_seconds,
        )
    # ---- repeat suppression + clustering ------------------------------
    # A repeat is suppressed regardless of score: the reader was already
    # sent the story and this candidate adds nothing material. It enters
    # the seen-set via the filtered list, auditable in frontmatter.
    repeats = [c for c in candidates if c.novelty == "repeat"]
    for c in repeats:
        c.reason = f"repeat of story {c.story_key}: {c.reason}"
    material = [
        c for c in candidates if (c.score or 0) >= SCORE_THRESHOLD and c.novelty != "repeat"
    ]
    sub_threshold = [
        c for c in candidates if (c.score or 0) < SCORE_THRESHOLD and c.novelty != "repeat"
    ]
    clusters = triage.cluster_order(triage.build_clusters(material, story_registry))
    log_mod.event(
        logger,
        "triage.clustered",
        n_material=len(material),
        n_stories=len(clusters),
        n_repeats=len(repeats),
    )

    # ---- retrieval ---------------------------------------------------
    with log_mod.step(logger, "step4.retrieve", n_stories=len(clusters)):
        emitted, stale, deferred_clusters = await _retrieve(
            client,
            clusters,
            skiplist,
            options.max_articles_per_fire,
            now,
            prior_failures=prior_failures,
        )
    deferred_members = [m for cl in deferred_clusters for m in cl.members]
    deferred_failed_urls = [url for cl in deferred_clusters for url in cl.failed_urls]

    # ---- summarise ------------------------------------------------------
    full = [r for r in emitted if r.disposition == "full"]
    with log_mod.step(logger, "step5.synth", n_full=len(full)):
        synth_provider = await synth.run(
            full,
            model=model,
            run_id=run_id,
            timeout_seconds=options.timeout_synth_seconds,
        )

    # ---- render ---------------------------------------------------------
    groups = render.group_by_issuer(emitted, wiki_slugs, prev_fire_ts=prev_fire_ts)
    filtered = (
        [(c, c.reason or "") for c in sub_threshold]
        + [(m, "stale at retrieval") for r in stale for m in (r.candidate, *r.siblings)]
        + [(c, c.reason or "") for c in repeats]
    )
    n_summarised = sum(1 for r in emitted if r.bullets)
    emitted_urls = [u for r in emitted for u in (r.candidate.url, *(s.url for s in r.siblings))]
    footer = render.Footer(
        n_issuers=len(companies),
        n_candidates=n_hits,
        n_new=len(candidates),
        n_material=len(material),
        n_selected=len(emitted),
        n_articles=len(emitted_urls),
        n_repeats=len(repeats),
        n_summarised=n_summarised,
        n_source_limited=sum(1 for r in emitted if r.disposition == "unretrieved"),
        n_deferred=len(deferred_members),
        n_filtered=len(filtered),
        source_issues=source_issues,
        session_issues=session_issues,
        skiplist=skiplist,
        synth_provider=synth_provider if full else "n/a",
        label=label,
        run_id=run_id,
        prev_fire_ts=prev_fire_ts,
    )
    subject = render.subject(label, date_str, groups)
    renderer = html_renderer or render.email_html
    html_body = renderer(groups, footer, date_str, timezone_name=timezone_name)
    md_body = render.archive_md(groups, footer, date_str)
    coverage_note = render.coverage_summary(footer)

    metadata = {
        "ts": now.isoformat(),
        "label": label,
        "run_id": run_id,
        "delivery_key": None,
        "subject": subject if groups else None,
        "mail_id": None,
        "delivery": None,
        "n_issuers": len(companies),
        "n_hits": n_hits,
        "n_new": len(candidates),
        "n_material": len(material),
        "n_selected": footer.n_selected,
        "n_stories": footer.n_selected,
        "n_articles": footer.n_articles,
        "n_repeats": footer.n_repeats,
        "n_summarised": footer.n_summarised,
        "n_source_limited": footer.n_source_limited,
        "n_deferred": len(deferred_members),
        "triage_provider": triage_provider,
        "synth_provider": footer.synth_provider,
        "skiplist": skiplist,
        # every member URL of an emitted story is seen: the story
        # was told, each outlet is linked in the entry
        "emitted_urls": emitted_urls,
        "filtered_urls": [c.url for c, _ in filtered],
        "filtered_detail": [
            {
                "url": c.url,
                "issuer": c.issuer,
                "score": c.score or 0,
                "reason": reason,
            }
            for c, reason in filtered
        ],
        # observability only — deliberately NOT a seen-set key
        "deferred_urls": [c.url for c in deferred_members],
        # the registry the next fires judge repeats against
        "stories": registry.to_frontmatter(emitted, now),
    }
    if coverage_note:
        metadata["coverage_note"] = coverage_note
    if deferred_failed_urls:
        metadata["deferred_failed_urls"] = deferred_failed_urls
    return PreparedDigest(subject if groups else None, html_body, md_body, metadata)
