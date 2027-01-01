from __future__ import annotations
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final
from hermes_db.enums import IngestStatus
from hermes_db.queries import health as health_queries
from hermes_db.queries.articles import queue
from hermes_worker.jobs.context import JobContext
from hermes_worker.jobs.errors import SchemaCheckError
from hermes_worker.jobs.stages.types import StageName, StageStats


EXPECTED_COLUMNS: Final[dict[str, frozenset[str]]] = {
    "articles": frozenset(
        {
            "claimed_at",
            "claimed_by",
            "attempt_count",
            "last_error",
            "canonical_url_hash",
            "duplicate_of_id",
            "family_id",
            "body_simhash",
            "word_count",
            "body_source",
            "input_quality",
            "fetch_http_status",
            "reject_stage",
            "reject_reason",
            "rejected_at",
            "embedding",
            "embedding_model",
            "embedding_input_hash",
        }
    ),
    "sources": frozenset(
        {
            "fallback_feed_url",
            "feed_provider",
            "canonical_domain",
            "paywall",
            "fetch_policy",
        }
    ),
    "article_labels": frozenset(
        {
            "category",
            "event_form",
            "specificity",
            "consequence",
            "certainty",
            "reject_reason",
            "input_hash",
            "evidence_quote",
        }
    ),
    "article_families": frozenset(
        {
            "representative_article_id",
            "title_simhash",
            "body_simhash",
            "primary_origin_group",
            "member_count",
        }
    ),
}


@dataclass(frozen=True, slots=True)
class SchemaReport:
    missing: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.missing


def evaluate_schema(
    *,
    columns: Mapping[str, Collection[str]],
    ingest_constraint: str | None,
    claim_index_exists: bool,
    url_identity_index_exists: bool,
) -> SchemaReport:
    missing: list[str] = []
    for table, expected in EXPECTED_COLUMNS.items():
        present = frozenset(columns.get(table, ()))
        for column in sorted(expected - present):
            missing.append(f"{table}.{column}")

    if ingest_constraint is None:
        missing.append("articles.ingeststatus")
    else:
        for value in ("ANALYZING", "FAILED"):
            if f"'{value}'" not in ingest_constraint:
                missing.append(f"articles.ingest_status[{value}]")

    if not claim_index_exists:
        missing.append("articles.idx_articles_analyzing_claimed_at")

    if not url_identity_index_exists:
        missing.append("articles.uq_articles_canonical_url_hash")

    return SchemaReport(tuple(missing))


class HealthcheckStage:
    name = StageName.HEALTHCHECK

    async def run(self, ctx: JobContext) -> StageStats:
        stats = StageStats()
        now = datetime.now(UTC)

        async with ctx.session_factory() as session:
            schema = await health_queries.probe_schema(
                session,
                tuple(EXPECTED_COLUMNS),
            )
            stats.add("db_ok")

            report = evaluate_schema(
                columns=schema.columns,
                ingest_constraint=schema.ingest_constraint,
                claim_index_exists=schema.claim_index_exists,
                url_identity_index_exists=schema.url_identity_index_exists,
            )
            stats.add("schema_ok", 1 if report.ok else 0)
            if not report.ok:
                stats.add("schema_missing", len(report.missing))
                raise SchemaCheckError(
                    f"worker schema is incomplete: {', '.join(report.missing)}."
                )

            counts = await queue.status_counts(session)
            for status in IngestStatus:
                stats.add(
                    f"queue_{status.value.lower()}",
                    counts.get(status, 0),
                )
            stale_before = now - timedelta(
                minutes=ctx.settings.ARTICLE_CLAIM_STALE_MINUTES
            )
            stats.add(
                "stale_claims",
                await queue.count_stale(session, older_than=stale_before),
            )

        return stats
