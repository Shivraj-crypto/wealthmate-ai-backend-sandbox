"""Generate a market briefing from the ingested news feed."""

from datetime import datetime, timedelta, timezone
from html import escape

from fastapi import APIRouter, Response
from sqlalchemy import select

from .account_routes import Account, Database
from .models import News
from .services.billing import entitlement


router = APIRouter(prefix="/market", tags=["news"])


def plain_markdown(text):
    return escape(" ".join(text.split())).translate({
        ord("["): "&#91;", ord("]"): "&#93;", ord("*"): "&#42;", ord("_"): "&#95;", 96: "&#96;",
    })


@router.get("/digest")
def daily_digest(db: Database, user: Account, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    full_access = entitlement(db, user.id)["plan"] is not None
    sections, sources = [], []
    seen = set()
    cutoff = datetime.now(timezone.utc) - timedelta(days=3)
    for market, label in (("US", "U.S. markets"), ("IN", "Indian markets")):
        items = db.scalars(select(News).where(News.market == market, News.published_at >= cutoff)
                           .order_by(News.published_at.desc(), News.id.desc()).limit(12))
        headlines = []
        for item in items:
            title = " ".join(item.title.split())
            if not title or title.casefold() in seen:
                continue
            seen.add(title.casefold())
            headline = f"- **{plain_markdown(title)}**"
            if item.description:
                headline += f" — {plain_markdown(item.description[:420])}"
            if not full_access:
                return {"summary": f"## {label}\n\n{headline}", "sources": [],
                        "published_at": item.published_at, "full_access": False}
            headlines.append(headline)
            sources.append({"title": title, "source": item.publisher_name, "link": item.article_url,
                            "published_at": item.published_at})
            if len(headlines) == 3:
                break
        if headlines:
            sections.append(f"## {label}\n\n" + "\n".join(headlines))
    return {"summary": "\n\n".join(sections), "sources": sources, "full_access": full_access,
            "published_at": max((item["published_at"] for item in sources), default=None)}

