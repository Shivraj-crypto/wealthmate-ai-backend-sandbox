"""Preview or copy legacy account profiles and bookmarks into PostgreSQL."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime

from firebase_admin import firestore
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.auth import firebase_app
from app.database import SessionLocal
from app.models import Asset, AssetProviderSymbol, User, UserAssetBookmark


def catalog_lookup(db):
    canonical = {}
    candidates = defaultdict(set)
    for asset_id, public_id, symbol in db.execute(select(Asset.id, Asset.public_id, Asset.symbol)):
        canonical[public_id] = asset_id
        candidates[symbol].add(asset_id)
    for asset_id, symbol in db.execute(
        select(AssetProviderSymbol.asset_id, AssetProviderSymbol.provider_symbol)
        .where(AssetProviderSymbol.is_active.is_(True))
    ):
        candidates[symbol].add(asset_id)
    aliases = {key: next(iter(matches)) for key, matches in candidates.items() if len(matches) == 1}
    return {**aliases, **canonical}


def parse_user(uid, raw, lookup):
    def text_field(key, size):
        value = raw.get(key)
        return value.strip()[:size] or None if isinstance(value, str) else None

    profile = {
        "firebase_uid": uid,
        "email": text_field("email", 320),
        "display_name": text_field("displayName", 150),
        "photo_url": text_field("photoURL", 2000),
        "email_verified": raw.get("emailVerified") is True,
    }
    for source, dest in (("createdAt", "created_at"), ("lastLoginAt", "last_login_at")):
        stamp = raw.get(source)
        if isinstance(stamp, datetime) and stamp.tzinfo:
            profile[dest] = stamp
    labels = raw.get("favoriteStocks")
    bookmarks = {}
    unmatched = 0
    if isinstance(labels, list):
        for label in labels:
            asset_id = lookup.get(label.strip().upper()) if isinstance(label, str) else None
            if asset_id is None:
                unmatched += 1
            else:
                bookmarks.setdefault(asset_id, len(bookmarks))
    return profile, bookmarks, unmatched


def write_user(db, profile, bookmarks):
    # A re-run must not overwrite data already written to PostgreSQL.
    statement = insert(User).values(**profile).on_conflict_do_nothing(index_elements=[User.firebase_uid])
    user_id = db.scalar(statement.returning(User.id))
    if user_id is None:
        return False
    if bookmarks:
        db.execute(insert(UserAssetBookmark), [
            {"user_id": user_id, "asset_id": asset_id, "position": position}
            for asset_id, position in bookmarks.items()
        ])
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Write profiles and bookmarks after inspecting the preview.")
    parser.add_argument("--uid", help="Limit the import to one Firebase user.")
    args = parser.parse_args()
    source = firestore.client(app=firebase_app()).collection("users")
    snapshots = (source.document(args.uid).get(),) if args.uid else source.stream()
    with SessionLocal() as db:
        lookup = catalog_lookup(db)
    totals = Counter()
    for snapshot in snapshots:
        if not snapshot.exists:
            continue
        profile, bookmarks, unmatched = parse_user(snapshot.id, snapshot.to_dict(), lookup)
        totals["users"] += 1
        totals["bookmarks"] += len(bookmarks)
        totals["unmatched_bookmarks"] += unmatched
        if args.apply:
            with SessionLocal.begin() as db:
                if write_user(db, profile, bookmarks):
                    totals["new_users"] += 1
    print(
        f"{'Import' if args.apply else 'Preview'}: {totals['users']} profiles, "
        f"{totals['bookmarks']} mapped bookmarks, {totals['unmatched_bookmarks']} unmatched, "
        f"{totals['new_users']} new profiles written."
    )


if __name__ == "__main__":
    main()
