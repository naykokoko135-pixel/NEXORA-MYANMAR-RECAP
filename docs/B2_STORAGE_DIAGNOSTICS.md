# NEXORA private media storage diagnostics

The Studio `GET /api/storage` response includes a safe `media_storage` diagnostic block. It reports only whether each setting is present, the endpoint hostname, whether HTTPS is used, the inferred region, and the configured addressing style. It never returns access-key IDs or secret values.

## Backblaze B2 S3 settings

Set these Render environment variables on the NEXORA web service:

- `NEXORA_MEDIA_S3_ENDPOINT`: the bucket's **S3 API endpoint**, e.g. `https://s3.us-east-005.backblazeb2.com` (use the exact region shown in the B2 bucket details).
- `NEXORA_MEDIA_S3_REGION`: the matching region, e.g. `us-east-005`; do not set a different region.
- `NEXORA_MEDIA_S3_BUCKET`: exact bucket name.
- `NEXORA_MEDIA_S3_ACCESS_KEY_ID`: B2 Application Key ID.
- `NEXORA_MEDIA_S3_SECRET_ACCESS_KEY`: B2 Application Key secret.

The application uses SigV4 and path-style addressing. The application key must be authorized for the target bucket and permit object listing/read, write, and delete operations needed by the Studio. Do not use the Backblaze web-console URL, an account dashboard URL, or an S3 endpoint from another bucket region.

## Verify

1. Open Studio `Settings → Storage`.
2. Confirm the endpoint hostname and region match the bucket details.
3. Run **Test connection**. This performs a temporary private-object write, read-back comparison, and delete.
4. Only treat storage as durable after the test reports `ok: true`. A configured flag alone does not prove access.
5. If the test fails with 403, create or correct a B2 Application Key scoped to the exact bucket with the required capabilities, then update the Render variables. Never paste credentials into issue comments or logs.

A successful Render deploy does not prove the external bucket credentials or permissions are valid. Daily production automation must remain gated until a real source-video workflow and storage test pass.
