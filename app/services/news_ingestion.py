"""Refresh provider news and associate articles with canonical catalog assets."""

import argparse
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import ceil, isfinite
from time import sleep
from urllib.parse import urlsplit

import requests
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert

from ..database import SessionLocal
from ..models import Asset, AssetProviderSymbol, IngestionProviderState, News, NewsAsset, NewsProviderRequest
from .ingestion_throttle import retry_after_deadline
from .news_service import NEWS_FEED_SIZE, PROVIDERS, NewsProviderError, fetch_news_page


logger = logging.getLogger(__name__)
NEWS_RETENTION = timedelta(days=7)
INDIA_REFRESH_PAGES = 4
INDIAN_EXCHANGES = {
    "NSE": "NSE", "XNSE": "NSE", "NSI": "NSE",
    "BSE": "BSE", "XBOM": "BSE", "BOM": "BSE",
}
SENTIMENTS = {"positive", "negative", "neutral"}


@dataclass(frozen=True)
class Mention:
    symbol: str
    exchange: str | None = None
    sentiment: str | None = None
    reasoning: str | None = None


def _string(value):
    return value.strip() or None if isinstance(value, str) else None


def _http_url(value):
    value = _string(value)
    if value:
        try:
            parsed = urlsplit(value)
            if parsed.scheme in {"http", "https"} and parsed.hostname:
                return value
        except ValueError:
            pass
    return None


def _objects(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _strings(value):
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _us_mentions(raw):
    insights = {item.get("ticker"): item for item in _objects(raw.get("insights")) if isinstance(item.get("ticker"), str)}
    for symbol in dict.fromkeys([*_strings(raw.get("tickers")), *insights]):
        insight = insights.get(symbol, {})
        sentiment = _string(insight.get("sentiment"))
        yield Mention(symbol, sentiment=sentiment if sentiment in SENTIMENTS else None,
                      reasoning=_string(insight.get("sentiment_reasoning")))


def _india_mentions(raw):
    for entity in _objects(raw.get("entities")):
        symbol = _string(entity.get("symbol"))
        country = (_string(entity.get("country")) or "").upper()
        if not symbol or country not in {"", "IN"}:
            continue
        exchange = (_string(entity.get("exchange")) or "").upper()
        venue = INDIAN_EXCHANGES.get(exchange)
        if exchange and not venue:
            continue
        symbol = symbol.upper()
        if symbol.endswith((".NS", ".BO")):
            suffix_venue = "NSE" if symbol.endswith(".NS") else "BSE"
            if venue and venue != suffix_venue:
                continue
            venue = suffix_venue
        score = entity.get("sentiment_score")
        sentiment = None
        if type(score) in (int, float) and -1 <= score <= 1 and isfinite(score):
            sentiment = "positive" if score > 0 else "negative" if score < 0 else "neutral"
        yield Mention(symbol, venue, sentiment)


def _normalize(raw, provider, now):
    if not isinstance(raw, dict):
        return None
    us = provider.market == "US"
    external_id = _string(raw.get("id" if us else "uuid"))
    title = _string(raw.get("title"))
    article_url = _http_url(raw.get("article_url" if us else "url"))
    timestamp = _string(raw.get("published_utc" if us else "published_at"))
    if not external_id or len(external_id) > 128 or not title or not article_url or not timestamp:
        return None
    try:
        published = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    if published.tzinfo is None:
        published = published.replace(tzinfo=timezone.utc)
    if published > now + timedelta(minutes=5):
        return None

    keywords = raw.get("keywords")
    if isinstance(keywords, str):
        keywords = [word.strip() for word in keywords.split(",") if word.strip()]
    publisher = raw.get("publisher")
    if not isinstance(publisher, dict):
        publisher = {}
    mentions = list(_us_mentions(raw) if us else _india_mentions(raw))
    return {
        "external_id": external_id,
        "provider": provider.name,
        "market": provider.market,
        "title": title,
        "author": _string(raw.get("author")),
        "description": _string(raw.get("description")) or _string(raw.get("snippet")),
        "article_url": article_url,
        "image_url": _http_url(raw.get("image_url")),
        "publisher_name": _string(publisher.get("name")) if us else _string(raw.get("source")),
        "publisher_homepage_url": _http_url(publisher.get("homepage_url")),
        "publisher_logo_url": _http_url(publisher.get("logo_url")),
        "publisher_favicon_url": _http_url(publisher.get("favicon_url")),
        "published_at": published,
        "fetched_at": now,
        "tickers": sorted({mention.symbol.strip().upper() for mention in mentions if mention.symbol.strip()}),
        "keywords": _strings(keywords),
        "insights": _objects(raw.get("insights")) if us else [],
    }, mentions


def _provider_state(db, provider):
    db.execute(insert(IngestionProviderState).values(provider=provider.name).on_conflict_do_nothing())
    return db.get(IngestionProviderState, provider.name, with_for_update=True)


def _reserve_request(provider):
    with SessionLocal.begin() as db:
        state = _provider_state(db, provider)
        now = datetime.now(timezone.utc)
        if state.paused_until and state.paused_until > now:
            return False
        attempts = NewsProviderRequest
        db.execute(delete(attempts).where(attempts.provider == provider.name,
                                         attempts.requested_at <= now - provider.request_window))
        used = db.scalar(select(func.count()).select_from(attempts).where(attempts.provider == provider.name))
        if used >= provider.request_limit:
            return False
        db.add(NewsProviderRequest(provider=provider.name, requested_at=now))
    return True


def _pause_provider(provider, error):
    with SessionLocal.begin() as db:
        state = _provider_state(db, provider)
        now = datetime.now(timezone.utc)
        header_deadline = retry_after_deadline(error, now)
        cooldown = provider.request_window if error.response.status_code == 402 else provider.cooldown
        deadline = header_deadline if header_deadline > now else now + cooldown
        state.paused_until = max(state.paused_until or now, deadline)
        state.last_rate_limited_at = now
        state.rate_limit_count += 1
        return state.paused_until


def _symbol_key(symbol, market):
    symbol = symbol.strip().upper()
    return symbol.replace("-", ".") if market == "US" else symbol


def _catalog_index(db, market):
    query = select(Asset.id, Asset.public_id, Asset.symbol, Asset.exchange).where(
        Asset.market == market, Asset.category.in_(("STOCK", "ETF", "INDEX")),
    )
    index = defaultdict(dict)
    for asset_id, public_id, ticker, exchange in db.execute(query):
        for symbol in (public_id, ticker):
            index[_symbol_key(symbol, market)][asset_id] = exchange
    mappings = db.execute(
        select(Asset.id, Asset.exchange, AssetProviderSymbol.provider_symbol)
        .join_from(Asset, AssetProviderSymbol, AssetProviderSymbol.asset_id == Asset.id)
        .where(Asset.market == market, Asset.category.in_(("STOCK", "ETF", "INDEX")),
               AssetProviderSymbol.is_active.is_(True))
    )
    for asset_id, exchange, symbol in mappings:
        index[_symbol_key(symbol, market)][asset_id] = exchange
    return index


def _link_mentions(news_id, mentions, catalog, market):
    links = {}
    for mention in mentions:
        candidates = catalog.get(_symbol_key(mention.symbol, market), {})
        matches = [asset_id for asset_id, venue in candidates.items()
                   if mention.exchange is None or mention.exchange == venue]
        if len(matches) != 1:
            continue
        asset_id = matches[0]
        existing = links.get(asset_id)
        if existing is None or (existing["sentiment"] is None and mention.sentiment is not None):
            links[asset_id] = {
                "news_id": news_id, "asset_id": asset_id,
                "sentiment": mention.sentiment, "sentiment_reasoning": mention.reasoning,
            }
    return list(links.values())


def _save_articles(provider, articles, now):
    with SessionLocal.begin() as db:
        statement = insert(News).values([articles[key][0] for key in sorted(articles)])
        incoming = statement.excluded
        stored = db.execute(statement.on_conflict_do_update(
            constraint="uq_news_provider_external_id",
            set_={column.name: getattr(incoming, column.name) for column in News.__table__.columns
                  if column.name not in {"id", "external_id", "provider", "market"}},
            where=News.fetched_at <= incoming.fetched_at,
        ).returning(News.id, News.external_id)).all()

        if stored:
            catalog = _catalog_index(db, provider.market)
            db.execute(delete(NewsAsset).where(NewsAsset.news_id.in_([row.id for row in stored])))
            links = [
                link for news_id, external_id in stored
                for link in _link_mentions(news_id, articles[external_id][1], catalog, provider.market)
            ]
            if links:
                db.execute(insert(NewsAsset), links)
        else:
            links = []

        # Keep the feed full on quiet weekends, with a grace period for older article links.
        recent = select(News.id).where(News.market == provider.market).order_by(
            News.published_at.desc(), News.id.desc(),
        ).limit(NEWS_FEED_SIZE)
        db.execute(delete(News).where(News.market == provider.market,
                                       News.published_at < now - NEWS_RETENTION,
                                       News.id.not_in(recent)))
    return len(stored), len(links)


def _request_news_page(client, provider, token, page, cutoff):
    for attempt in range(2):
        if not _reserve_request(provider):
            logger.info("%s news request budget exhausted or paused", provider.name)
            return None
        try:
            return fetch_news_page(client, provider, token, page, cutoff)
        except NewsProviderError as exc:
            status = getattr(exc.response, "status_code", None)
            if status == 429 or (provider.market == "IN" and status == 402):
                deadline = _pause_provider(provider, exc)
                logger.warning("%s news paused after HTTP %s until %s", provider.name, status, deadline.isoformat())
            elif exc.retryable and attempt == 0:
                sleep(1)
                continue
            else:
                logger.warning("%s news fetch failed (%s)", provider.name, exc)
            return None


def ingest_news(source="massive"):
    provider = PROVIDERS[source]
    if not (token := provider.token):
        logger.warning("%s news is unconfigured", provider.name)
        return False

    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        recent = db.execute(
            select(News.external_id, News.published_at).where(News.provider == provider.name)
            .order_by(News.published_at.desc(), News.id.desc()).limit(NEWS_FEED_SIZE)
        ).all()
    known = {row.external_id for row in recent}
    india_backfill = provider.market == "IN" and len(known) < NEWS_FEED_SIZE
    cutoff = now
    if india_backfill:
        max_pages = ceil((NEWS_FEED_SIZE - len(known)) / provider.page_size)
        if recent:
            # Resume an interrupted bootstrap and overlap the boundary second.
            cutoff = min(now, recent[-1].published_at + timedelta(seconds=1))
            max_pages += 1
    else:
        max_pages = 1 if provider.market == "US" else INDIA_REFRESH_PAGES

    articles = {}
    with requests.Session() as client:
        for page in range(1, max_pages + 1):
            batch = _request_news_page(client, provider, token, page, cutoff)
            if batch is None:
                break
            page_ids = set()
            for raw in batch:
                article = _normalize(raw, provider, now)
                if article is not None:
                    external_id = article[0]["external_id"]
                    page_ids.add(external_id)
                    articles.setdefault(external_id, article)
                    if len(articles) == NEWS_FEED_SIZE:
                        break
            if len(articles) >= NEWS_FEED_SIZE or len(batch) < provider.page_size:
                break
            if india_backfill and len(known | articles.keys()) >= NEWS_FEED_SIZE:
                break
            if not india_backfill and page_ids and page_ids <= known:
                break

    if not articles:
        return False
    stored, links = _save_articles(provider, articles, now)
    logger.info("%s news: %s articles saved, %s asset links resolved", provider.name, stored, links)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=("all", *PROVIDERS), default="all")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    providers = [name for name, config in PROVIDERS.items() if config.token] if args.provider == "all" else [args.provider]
    results = [ingest_news(name) for name in providers]
    if args.provider != "all" and not all(results):
        return 1
    if not providers:
        parser.error("configure MASSIVE_API_KEY or MARKETAUX_API_KEY")
    return 0 if any(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
