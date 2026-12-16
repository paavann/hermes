from __future__ import annotations
import json
from dataclasses import dataclass
from datetime import datetime
from hermes_ai.models.labels import ArticleLabelExtraction, LabelArticleInput
from hermes_db.enums import (
    ArticleBodySource,
    ArticleCategory,
    ArticleCertainty,
    ArticleType,
    EventForm,
    EventScope,
    RejectStage,
    SourceFetchPolicy,
)
from hermes_db.models.articles.article_label import ArticleLabel
from hermes_db.queries.articles import AnalysisArticle
from hermes_db.utils.datetime import ensure_utc
from hermes_worker.services.article_scraper import FetchResult
from hermes_worker.services.fingerprints import sha256_hex, simhash_hex


MIN_SPECIFICITY = 3
MIN_POLICY_ACTION_SPECIFICITY = 4
REJECTED_ARTICLE_TYPES = frozenset(
    {
        ArticleType.ANALYSIS,
        ArticleType.FEATURE,
        ArticleType.LISTICLE,
        ArticleType.OPINION,
    }
)
MAX_GATE_REASON_CHARS = 300


@dataclass(frozen=True, slots=True)
class LabelPayload:
    is_event: bool
    article_type: ArticleType
    event_time: datetime | None
    severity: int | None
    scope: EventScope | None
    confidence: float | None
    fact: str | None
    scale_facts: dict[str, object]
    entities: list[dict[str, object]]
    locations: list[dict[str, object]]
    category: ArticleCategory | None
    event_form: EventForm | None
    specificity: int | None
    consequence: int | None
    certainty: ArticleCertainty | None
    reject_reason: str | None
    input_hash: str | None
    evidence_quote: str | None


@dataclass(frozen=True, slots=True)
class GateDecision:
    rejected: bool
    stage: RejectStage | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class SelectedText:
    body_source: ArticleBodySource | None
    text: str
    input_quality: float
    word_count: int
    http_status: int | None


def build_label_input(
    index: int,
    article: AnalysisArticle,
    body: str | None,
) -> LabelArticleInput:
    return LabelArticleInput(
        index=index,
        title=article.title,
        source=article.source_name or "unknown",
        published_at=(
            article.published_at.isoformat() if article.published_at else None
        ),
        language=article.language,
        summary=article.feed_summary,
        body=body,
    )


def label_input_hash(label_input: LabelArticleInput) -> str:
    canonical = json.dumps(
        [
            label_input.title,
            label_input.source,
            label_input.published_at,
            label_input.language,
            label_input.summary,
            label_input.body,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return sha256_hex(canonical)


def select_text(article: AnalysisArticle, fetched: FetchResult | None) -> SelectedText:
    if (
        article.fetch_policy == SourceFetchPolicy.FULL_TEXT
        and not article.paywall
        and fetched is not None
        and fetched.ok
        and fetched.text
    ):
        body_source: ArticleBodySource | None = ArticleBodySource.FULL_TEXT
        text = fetched.text
        quality = min(1.0, 0.7 + min(len(text), 3000) / 10_000)
    elif summary := " ".join((article.feed_summary or "").split()):
        body_source = ArticleBodySource.FEED_SUMMARY
        text = summary
        quality = min(0.6, 0.25 + len(summary) / 2000)
    else:
        body_source = None
        text = ""
        quality = 0.1

    return SelectedText(
        body_source=body_source,
        text=text,
        input_quality=quality,
        word_count=len(text.split()),
        http_status=fetched.http_status if fetched is not None else None,
    )


def _resolve_fact(
    fact: str | None,
    *,
    is_event: bool,
    evidence_quote: str | None,
) -> str | None:
    if (
        not fact
        and is_event
        and evidence_quote
        and (cleaned := " ".join(evidence_quote.split()))
    ):
        return cleaned[:400]
    return fact


def to_label_payload(
    label: ArticleLabelExtraction,
    *,
    input_hash: str,
) -> LabelPayload:
    scale_facts: dict[str, object] = {
        key: value for key, value in label.scale_facts.items()
    }
    entities: list[dict[str, object]] = [
        {"name": entity.name, "kind": entity.kind.value} for entity in label.entities
    ]
    locations: list[dict[str, object]] = [
        {"name": location.name, "country_code": location.country_code}
        for location in label.locations
    ]
    return LabelPayload(
        is_event=label.is_event,
        article_type=ArticleType(label.article_type.value),
        event_time=(
            ensure_utc(label.event_time) if label.event_time is not None else None
        ),
        severity=label.severity,
        scope=EventScope(label.scope.value),
        confidence=label.confidence,
        fact=_resolve_fact(
            label.fact,
            is_event=label.is_event,
            evidence_quote=label.evidence_quote,
        ),
        scale_facts=scale_facts,
        entities=entities,
        locations=locations,
        category=ArticleCategory(label.category.value),
        event_form=(
            EventForm(label.event_form.value) if label.event_form is not None else None
        ),
        specificity=label.specificity,
        consequence=label.consequence,
        certainty=(
            ArticleCertainty(label.certainty.value)
            if label.certainty is not None
            else None
        ),
        reject_reason=label.reject_reason,
        input_hash=input_hash,
        evidence_quote=label.evidence_quote,
    )


def payload_from_row(row: ArticleLabel) -> LabelPayload:
    return LabelPayload(
        is_event=row.is_event,
        article_type=row.article_type,
        event_time=row.event_time,
        severity=row.severity,
        scope=row.scope,
        confidence=row.confidence,
        fact=_resolve_fact(
            row.fact,
            is_event=row.is_event,
            evidence_quote=row.evidence_quote,
        ),
        scale_facts=dict(row.scale_facts),
        entities=list(row.entities),
        locations=list(row.locations),
        category=row.category,
        event_form=row.event_form,
        specificity=row.specificity,
        consequence=row.consequence,
        certainty=row.certainty,
        reject_reason=row.reject_reason,
        input_hash=row.input_hash,
        evidence_quote=row.evidence_quote,
    )


def evaluate_gate(label: LabelPayload) -> GateDecision:
    specificity = label.specificity or 0
    rejection: tuple[RejectStage, str] | None = None
    if not label.is_event:
        reason = (
            f"not_event: {label.reject_reason}"
            if label.reject_reason
            else "not_event"
        )
        rejection = (RejectStage.LABEL, reason[:MAX_GATE_REASON_CHARS])
    elif not label.fact:
        rejection = (RejectStage.LABEL, "missing_fact")
    elif label.article_type in REJECTED_ARTICLE_TYPES:
        rejection = (
            RejectStage.GATE,
            f"article_type_{label.article_type.value.lower()}",
        )
    elif specificity < MIN_SPECIFICITY:
        rejection = (RejectStage.GATE, f"low_specificity_{specificity}")
    elif (
        label.event_form == EventForm.POLICY_ACTION
        and specificity < MIN_POLICY_ACTION_SPECIFICITY
    ):
        rejection = (
            RejectStage.GATE,
            f"policy_action_low_specificity_{specificity}",
        )
    if rejection is not None:
        return GateDecision(rejected=True, stage=rejection[0], reason=rejection[1])
    return GateDecision(rejected=False)


def build_text_hashes(
    *,
    title: str,
    text: str,
) -> tuple[str | None, str | None]:
    return simhash_hex(title), simhash_hex(text) if text else None


def build_embedding_text(label: LabelPayload, *, title: str) -> str:
    parts = [title, label.fact or ""]
    parts.extend(
        str(entity.get("name", "")) for entity in label.entities if entity.get("name")
    )
    parts.extend(
        str(location.get("name", ""))
        for location in label.locations[:1]
        if location.get("name")
    )
    return "\n".join(part for part in parts if part)


def embedding_input_hash(text: str) -> str:
    return sha256_hex(text)
