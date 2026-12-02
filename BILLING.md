# Subscription rollout

FastAPI stores verified subscriptions in PostgreSQL. The app uses Firebase ID tokens to authenticate billing requests. Provider credentials belong on the FastAPI server.

## Google Play

Enable the Google Play Developer API and grant the service account access to the app and its orders. Set:

- `PLAY_BILLING_ENABLED=1`
- `PLAY_BILLING_CREDENTIALS_FILE` to the service account JSON path, or use Google Application Default Credentials with equivalent Play Console access.
- `PLAY_BILLING_PACKAGE` only if the published package differs from `com.wmv4`.

## Apple App Store

Install the backend requirements. Set:

- `APPLE_IAP_KEY_FILE` to the App Store Connect In-App Purchase signing key path.
- `APPLE_IAP_KEY_ID` and `APPLE_IAP_ISSUER_ID` from App Store Connect.
- `APPLE_IAP_BUNDLE_ID` and `APPLE_IAP_APP_ID` to the published bundle ID and numeric app ID.
- `APPLE_IAP_ROOT_CERTIFICATES` to comma-separated paths to Apple's DER roots for signature verification.
- `APPLE_IAP_SANDBOX=1` on a dedicated sandbox backend only.

Both stores must offer `com.wmv4.premium.monthly` and `com.wmv4.premium.yearly`. The app opens checkout only after FastAPI issues a store account token.

## Existing subscribers

Apply `python -m alembic upgrade head` before releasing the mobile update. While the previous billing flow is available, verify a store sandbox purchase, restore, cancellation, and renewal for each supported platform.

For a pre-release transfer, prepare a private CSV from trusted billing records with `firebase_uid,platform,proof` and run `python -m scripts.import_store_subscriptions <private-file.csv>`. Use the Google purchase token for `android`, a StoreKit 2 signed transaction for `ios`, or the existing subscription ID for `razorpay`. The command checks every row against the issuing provider and reports failures by row number. Existing native customers can also use **Restore purchases** in the app. An old StoreKit 1 receipt needs an on-device restore to supply a signed transaction.

For legacy Razorpay access, configure `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_MONTHLY_PLAN_ID`, and `RAZORPAY_YEARLY_PLAN_ID` before importing. Use the original production Razorpay account and plan IDs.

FastAPI rechecks known purchases on a schedule, normally every 30 minutes per purchase and at the recorded end of a current period. Review the import results and verify existing paid accounts before retiring the legacy billing jobs.

