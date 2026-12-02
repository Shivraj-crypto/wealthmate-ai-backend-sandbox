"""Seed paid access from a trusted account-to-purchase CSV and the provider APIs."""

import argparse
import csv

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.database import SessionLocal
from app.models import User
from app.services.billing import PurchaseOwnerConflict, verify_purchase
from app.services.billing_providers import InvalidPurchase, StoreUnavailable


def run(path):
    saved = skipped = 0
    with open(path, encoding="utf-8-sig", newline="") as file:
        rows = csv.DictReader(file)
        if not {"firebase_uid", "platform", "proof"} <= set(rows.fieldnames or ()):
            raise SystemExit("CSV columns must include firebase_uid, platform, proof.")
        for number, row in enumerate(rows, start=2):
            platform = (row["platform"] or "").strip()
            uid = (row["firebase_uid"] or "").strip()
            proof = (row["proof"] or "").strip()
            if platform not in {"android", "ios", "razorpay"} or not 1 <= len(uid) <= 128 or not 1 <= len(proof) <= 24000:
                print(f"Row {number}: invalid user, provider, or proof.")
                skipped += 1
                continue
            with SessionLocal() as db:
                db.execute(insert(User).values(firebase_uid=uid).on_conflict_do_nothing(index_elements=["firebase_uid"]))
                user = db.scalar(select(User).where(User.firebase_uid == uid, User.is_active.is_(True)))
                if not user:
                    print(f"Row {number}: account unavailable.")
                    skipped += 1
                    continue
                try:
                    verify_purchase(db, user, platform, proof, restore=True)
                    saved += 1
                except (InvalidPurchase, PurchaseOwnerConflict, StoreUnavailable) as error:
                    print(f"Row {number}: {error}")
                    skipped += 1
    print(f"Verified {saved} subscriptions. Skipped {skipped} rows.")
    return int(skipped > 0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", help="Trusted account-to-purchase export. Keep this file private.")
    raise SystemExit(run(parser.parse_args().csv))

