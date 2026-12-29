# Instagram Reels Publishing Setup Guide (Phase 15 — `v0.13.0`)

CutVera integrates with the official **Meta Instagram Platform API with Instagram Login** (Business and Creator professional accounts; **no Facebook Page required** for the primary login mode).

> **Important Distinction:** CutVera contains the full Instagram Login integration, DPAPI token vault, Reels validator, container lifecycle engine, media delivery abstraction, and UI. **CutVera is NOT a Meta-verified or approved app** — you connect using **your own Meta Developer App**, your own credentials, and your own HTTPS temporary media delivery endpoint.

---

## 1. Account Eligibility

Supported by Meta's official Content Publishing API:
- **Instagram Business** account
- **Instagram Creator** (`MEDIA_CREATOR`) account

**NOT supported:**
- Personal / consumer Instagram accounts. CutVera detects unsupported account types during OAuth discovery and rejects them with a clear message.

---

## 2. Create & Configure Your Meta App

1. Open [Meta for Developers](https://developers.facebook.com/) and sign in with your developer account.
2. Click **My Apps → Create App**.
3. Choose an app type supporting Instagram Platform (**Business** / Instagram API).
4. Add the **Instagram** product to your app.
5. Under **Instagram → API setup with Instagram login**:
   - Note your **Instagram App ID** (`META_APP_ID`) and **Instagram App Secret** (`META_APP_SECRET`).
   - Add your exact **Valid OAuth Redirect URI** (`META_INSTAGRAM_REDIRECT_URI`).
6. Request/enable the required scopes:
   - `instagram_business_basic`
   - `instagram_business_content_publish`

### Development Mode vs. Production / Clients

| Mode | Who can connect | Review required? |
| --- | --- | --- |
| **Development Mode (Testing)** | Only Instagram accounts explicitly added under **App Roles → Instagram Testers** (and accepted inside Instagram App → Website Permissions → Tester Invites) | No App Review required for your own tester accounts |
| **Live Mode (External Creators / Clients)** | Any authorized creator/client professional account | Requires **Meta App Review** (Advanced Access for `instagram_business_basic` and `instagram_business_content_publish`) and, where Meta requires it, **Business Verification** |

---

## 3. OAuth Redirect URI Notes

Meta strictly validates `redirect_uri` character-for-character and commonly rejects plain `http://127.0.0.1` callbacks for production Meta apps.

- Set `META_INSTAGRAM_REDIRECT_URI` to the **exact** HTTPS callback URI registered in your Meta App Dashboard (for example, `https://your-tunnel-or-reverse-proxy.example.com/api/publishing/instagram/oauth/callback` forwarding only `/api/publishing/instagram/oauth/callback` to `http://127.0.0.1:8770/api/publishing/instagram/oauth/callback`).
- CutVera never weakens or bypasses Meta's redirect validation.

---

## 4. CRITICAL: Temporary HTTPS Media Delivery (`video_url`)

CutVera processes and stores all media **locally**. However, Meta's Reels Content Publishing API requires Meta's servers to download the video from a **publicly reachable HTTPS `video_url`**. A local path like `D:\Cutvera\data\media\video.mp4` cannot be fetched by Meta.

Because CutVera refuses to bind `0.0.0.0` or expose your Media Library publicly, choose **one** supported delivery mode in `config.toml` under `[instagram]`:

### Option A — Operator-Controlled HTTPS Origin (`media_delivery_mode = "signed_https_origin"`)
Route **only** `/api/publishing/media-staging/*` from your HTTPS reverse proxy or tunnel (e.g., Caddy, nginx, Cloudflare Tunnel) to `http://127.0.0.1:8770`.
- CutVera generates a **256-bit CSPRNG token** per approved asset, stores only its **SHA-256 hash** in SQLite, serves `GET`/`HEAD` + HTTP Range (`206`) for that **single** verified file only, redacts the token from logs, verifies SHA-256 before serving, enforces short TTL, and invalidates the link (`410`) immediately after container processing completes or on cleanup.
- Set in `.env`:
  ```ini
  INSTAGRAM_MEDIA_ORIGIN_BASE_URL=https://your-proxy.example.com
  ```

### Option B — S3-Compatible Object Storage (`media_delivery_mode = "s3_compatible"`)
Use any user-controlled S3-compatible HTTPS bucket (Cloudflare R2, Backblaze B2, AWS S3, Wasabi, MinIO).
- CutVera uploads **only** the explicitly approved video via zero-dep AWS SigV4 `PUT`, generates a short-lived presigned HTTPS `GET` URL (or uses your custom `INSTAGRAM_S3_PUBLIC_BASE_URL`), and deletes the staged object idempotently after container processing completes or fails.
- Set in `.env`:
  ```ini
  INSTAGRAM_S3_ENDPOINT=https://<account-id>.r2.cloudflarestorage.com
  INSTAGRAM_S3_BUCKET=your-temp-reels-bucket
  INSTAGRAM_S3_REGION=auto
  INSTAGRAM_S3_ACCESS_KEY_ID=<your-key-id>
  INSTAGRAM_S3_SECRET_ACCESS_KEY=<your-secret-key>
  # Optional public CDN/domain prefix:
  INSTAGRAM_S3_PUBLIC_BASE_URL=
  ```

> **Cost Note:** CutVera's local AI, transcription, editing, rendering, and QA stay 100% free of cloud API fees. Temporary HTTPS media delivery may incur minor hosting/egress costs from the storage or tunnel provider you choose. If left unconfigured (`"disabled"`), Instagram staging fails safely with `MEDIA_DELIVERY_NOT_CONFIGURED`.

---

## 5. Configure `.env` (Never Commit Secrets!)

```ini
META_APP_ID=<your-instagram-app-id>
META_APP_SECRET=<your-instagram-app-secret>
META_INSTAGRAM_REDIRECT_URI=https://<your-https-host>/api/publishing/instagram/oauth/callback
META_GRAPH_API_VERSION=v22.0

# Plus Option A OR Option B above:
INSTAGRAM_MEDIA_ORIGIN_BASE_URL=
```

Restart CutVera after editing `.env` and `config.toml`.

---

## 6. Connect & Publish Your First Controlled Reel

1. Open `http://127.0.0.1:8770/publishing?platform=instagram`.
2. Go to **Instagram Accounts → Connect Instagram Account**.
3. Sign in with your Business or Creator tester account and approve `instagram_business_basic` and `instagram_business_content_publish`.
4. Go to **New Reel**, pick your approved vertical `9:16` MP4 (`H.264/HEVC`, `AAC 48 kHz`, `23–60 fps`, `3s–15m`), click **Validate Reels Specs**, review caption/hashtags/share-to-feed, and click **Prepare Media Container**.
5. In **Queue & Containers**, click **Check Status** or **Auto-Poll** until container status reaches `FINISHED` (job becomes `ready_to_publish`; staged media is cleaned up automatically).
6. Click **Confirm & Publish Publicly**, review destination account, caption, hashtags, feed visibility, and authorization basis, check both confirmations, and publish.
7. Verify the returned Instagram Media ID and **View** permalink in **History**.

---

## 7. Known API Limitations & Troubleshooting

| Limitation / Error | Explanation & Action |
| --- | --- |
| No private / unlisted mode | Instagram Reels Content Publishing API has no YouTube-style private upload mode. Creating a container never publishes; actual `media_publish` strictly requires double human confirmation (`REQUIRES_HUMAN_PUBLICATION_CONFIRMATION`). |
| No native `publishAt` scheduling | Instagram Login API exposes no native future scheduling. Unified cross-platform scheduling is planned for **Phase 16**. |
| `instagram_personal_account_unsupported` | Convert the account to **Business** or **Creator** inside the Instagram mobile app and reconnect. |
| `MEDIA_DELIVERY_NOT_CONFIGURED` | Configure Option A (`signed_https_origin`) or Option B (`s3_compatible`) in `config.toml` and `.env`. |
| Disconnect & remote revocation | Meta's Instagram Login API does not provide a stateless revoke endpoint equivalent to Google's `oauth2/revoke`. CutVera wipes encrypted local tokens immediately; optionally remove CutVera in Instagram App → Settings → Website Permissions. |
| Container `EXPIRED` | Containers expire after 24 hours. Click **Retry / Reconcile** to restage and create a fresh container. |
| Long-lived token expiry | Tokens last ~60 days. CutVera proactively refreshes them via `ig_refresh_token` when `< 7 days` remain. |
| Timeout during publish | Do **not** blindly retry — CutVera automatically inspects recent account media (`/{ig_user_id}/media`) to prevent duplicate public Reels. |
| `v22.0` Graph API version | Configurable via `META_GRAPH_API_VERSION` in `.env` and `config.toml` as Meta rolls out newer versions. |
| Future Facebook Login mode | `InstagramPublishingProvider` isolates auth modes so a separate `facebook_login` (`graph.facebook.com` + Facebook Page) adapter can be added cleanly later without mixing tokens or rewriting publishing queues. |
