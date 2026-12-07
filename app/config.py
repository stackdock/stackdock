"""Central configuration. Everything comes from environment variables (.env)."""
import json
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
DB_PATH = DATA_DIR / "stackdock.db"

# ---- Site / auth ----
SITE_TITLE = os.getenv("SITE_TITLE", "Chudstack")
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/")
# Signs session cookies. Generate with: openssl rand -hex 32
SECRET_KEY = os.getenv("SECRET_KEY", "dev-only-change-me")
# Used once, to seed the first admin account on an empty database
BASIC_AUTH_USER = os.getenv("BASIC_AUTH_USER", "admin")
BASIC_AUTH_PASS = os.getenv("BASIC_AUTH_PASS", "change-me")
# Long random token that protects the podcast RSS feed URL (podcast apps can't do basic auth well)
FEED_TOKEN = os.getenv("FEED_TOKEN", "set-a-long-random-token")

# ---- IMAP (Substack article ingestion via email) ----
IMAP_HOST = os.getenv("IMAP_HOST", "")
IMAP_PORT = int(os.getenv("IMAP_PORT", "993"))
IMAP_USER = os.getenv("IMAP_USER", "")
IMAP_PASS = os.getenv("IMAP_PASS", "")
IMAP_FOLDER = os.getenv("IMAP_FOLDER", "INBOX")
# Only ingest mail whose From address matches one of these domains
IMAP_ALLOWED_SENDER_DOMAINS = [
    d.strip().lower()
    for d in os.getenv("IMAP_ALLOWED_SENDER_DOMAINS", "substack.com,substackcdn.com").split(",")
    if d.strip()
]

# ---- Podcast feeds (Substack private per-subscriber feeds, anything RSS) ----
# JSON object: {"Feed display name": "https://...rss-url..."}
try:
    PODCAST_FEEDS: dict[str, str] = json.loads(os.getenv("PODCAST_FEEDS", "{}"))
except json.JSONDecodeError:
    PODCAST_FEEDS = {}

# ---- Plex (read-only browse tab) ----
# PLEX_TOKEN must be the PER-SERVER access token when the server is shared with
# the account rather than owned by it (scripts/plex_token.sh does the exchange).
PLEX_URL = os.getenv("PLEX_URL", "").strip()
PLEX_TOKEN = os.getenv("PLEX_TOKEN", "").strip()           # seed; refreshed copy lives in DB
PLEX_SERVER_ID = os.getenv("PLEX_SERVER_ID", "").strip()   # deep links + token refresh matching
# Optional: with these set, a 401 from the server triggers an automatic plex.tv
# sign-in that mints a fresh per-server token (stored in the DB, never logged).
PLEX_EMAIL = os.getenv("PLEX_EMAIL", "").strip()
PLEX_PASSWORD = os.getenv("PLEX_PASSWORD", "")

# ---- Member radio (yt-dlp; see app/radio.py) ----
RADIO_MAX_MINUTES = int(os.getenv("RADIO_MAX_MINUTES", "15"))
RADIO_POLL_MINUTES = int(os.getenv("RADIO_POLL_MINUTES", "5"))
RADIO_PROXY_TRIES = int(os.getenv("RADIO_PROXY_TRIES", "3"))
# Spotify app credentials (developer.spotify.com -> Create app). Without them
# playlist sync falls back to the embed page, which TRUNCATES long playlists.
SPOTIFY_CLIENT_ID = os.getenv("SPOTIFY_CLIENT_ID", "").strip()
SPOTIFY_CLIENT_SECRET = os.getenv("SPOTIFY_CLIENT_SECRET", "").strip()
# Must match a redirect URI registered on the Spotify app EXACTLY
SPOTIFY_REDIRECT_URI = os.getenv("SPOTIFY_REDIRECT_URI", PUBLIC_BASE_URL + "/callback")
# Netscape cookies.txt from a youtube.com session (THROWAWAY account only).
# OFF BY DEFAULT and measured, not assumed: cookies DO clear the bot-check, but
# an authenticated session gets YouTube's SABR-only response — storyboards and
# ZERO audio formats, with or without a proxy (probed live 3 Aug 2026). The
# anonymous-through-residential-proxy path is the one that actually downloads.
# Flip RADIO_USE_COOKIES=1 to re-test if yt-dlp gains SABR support.
RADIO_COOKIES_FILE = os.getenv("RADIO_COOKIES_FILE", str(DATA_DIR / "youtube-cookies.txt"))
RADIO_USE_COOKIES = os.getenv("RADIO_USE_COOKIES", "0") == "1"
# Public Spotify playlists to mirror onto the station (JSON list of URLs)
try:
    RADIO_PLAYLISTS: list[str] = json.loads(os.getenv("RADIO_PLAYLISTS", "[]"))
except json.JSONDecodeError:
    RADIO_PLAYLISTS = []

# ---- Article feeds (any blog RSS/Atom with full-text items, e.g. a Hugo site) ----
# JSON object: {"Publication display name": "https://...feed-url..."}
try:
    ARTICLE_FEEDS: dict[str, str] = json.loads(os.getenv("ARTICLE_FEEDS", "{}"))
except json.JSONDecodeError:
    ARTICLE_FEEDS = {}
ARTICLE_POLL_MINUTES = int(os.getenv("ARTICLE_POLL_MINUTES", "60"))

# ---- Substack cookie sync ----
# Max posts to backfill per publication on an account's first sync
SUBSTACK_BACKFILL_POSTS = int(os.getenv("SUBSTACK_BACKFILL_POSTS", "50"))
SUBSTACK_POLL_MINUTES = int(os.getenv("SUBSTACK_POLL_MINUTES", "60"))
# Periodic paid-content refresh: re-fetch locked previews in pubs a connected
# account now pays for and upgrade them in place (upgrade-only, safe). Runs every
# N hours (0 disables the schedule; the manual /admin button still works).
# MAX caps how many locked posts to re-fetch per run so it can't hammer Substack.
SUBSTACK_REFRESH_HOURS = int(os.getenv("SUBSTACK_REFRESH_HOURS", "12"))
SUBSTACK_REFRESH_MAX = int(os.getenv("SUBSTACK_REFRESH_MAX", "150"))
# The periodic maintenance passes (paid refresh, paid-access verify) share the
# sync lock. They WAIT up to this long for an in-flight sync to finish rather
# than skipping outright — a non-blocking skip meant a 12h/24h tick that landed
# mid-sync never ran at all, so locked previews for now-paid pubs stayed locked.
SUBSTACK_LOCK_WAIT = int(os.getenv("SUBSTACK_LOCK_WAIT", "900"))

# ---- Patreon cookie sync (session_id; fetched via curl_cffi past Cloudflare) ----
PATREON_BACKFILL_POSTS = int(os.getenv("PATREON_BACKFILL_POSTS", "50"))
PATREON_POLL_MINUTES = int(os.getenv("PATREON_POLL_MINUTES", "60"))
# Per-campaign back-catalog sweep: max posts pulled per campaign, and how often the
# sweep is repeated (it retries locked stubs, so a new pledge/trial unlocks history).
PATREON_CAMPAIGN_BACKFILL_POSTS = int(os.getenv("PATREON_CAMPAIGN_BACKFILL_POSTS", "500"))
PATREON_BACKFILL_REFRESH_DAYS = int(os.getenv("PATREON_BACKFILL_REFRESH_DAYS", "7"))
# Publications Substack's subscriptions API doesn't return (some paid / podcast
# subs). JSON list of {"name": ..., "base_url": ...} synced for EVERY connected
# account, in addition to the auto-discovered list.
try:
    SUBSTACK_EXTRA_PUBS: list[dict] = json.loads(os.getenv("SUBSTACK_EXTRA_PUBS", "[]"))
except json.JSONDecodeError:
    SUBSTACK_EXTRA_PUBS = []

# ---- NYT (server-side browser pull past DataDome) ----
# The member's nytimes.com cookie header (or at least NYT-S; nyt-a/nyt-b-sid/
# nyt-purr help). Never commit it. A residential proxy is REQUIRED because the
# droplet's datacenter IP has negative DataDome trust.
NYT_COOKIE = os.getenv("NYT_COOKIE", "")
# DataImpulse (or any residential) gateway, e.g. http://gw.dataimpulse.com:823
NYT_PROXY_SERVER = os.getenv("NYT_PROXY_SERVER", "")
# BASE login only (we append ;sessid/;sessttl/__cr.us ourselves).
NYT_PROXY_USER = os.getenv("NYT_PROXY_USER", "")
NYT_PROXY_PASS = os.getenv("NYT_PROXY_PASS", "")
# Sticky session hold (minutes) and how many exits to try before giving up on
# finding a clean consumer-ISP IP (DataImpulse mixes in hosting ASNs).
NYT_PROXY_STICKY_MINUTES = int(os.getenv("NYT_PROXY_STICKY_MINUTES", "30"))
NYT_PROXY_MAX_TRIES = int(os.getenv("NYT_PROXY_MAX_TRIES", "20"))
# How many times to launch a browser for the actual pull (each ~400 MB, so keep
# this small — IP vetting is browser-free; this only retries DataDome blocks).
NYT_BROWSER_TRIES = int(os.getenv("NYT_BROWSER_TRIES", "3"))
NYT_PROXY_SESSION_PREFIX = os.getenv("NYT_PROXY_SESSION_PREFIX", "nyt")
# How many 3s polls to wait for the article body / DataDome to settle.
NYT_FETCH_POLL_TRIES = int(os.getenv("NYT_FETCH_POLL_TRIES", "15"))
# Retry sweep for rows left 'pulling' after a crash/restart (on-demand pulls
# fire immediately; this is just the safety net).
NYT_POLL_MINUTES = int(os.getenv("NYT_POLL_MINUTES", "15"))

# ---- Stale-cookie reminders ----
# Re-alert this often (hours) while a cookie stays stale. 0 = alert once only.
STALE_REMINDER_HOURS = int(os.getenv("STALE_REMINDER_HOURS", "24"))
# Ingest watchdog: Discord alert when Substack/Patreon store nothing new for
# this many days (re-alerts every STALE_REMINDER_HOURS). 0 disables.
INGEST_STALL_DAYS = float(os.getenv("INGEST_STALL_DAYS", "2"))

# ---- Object storage (Cloudflare R2 / Backblaze B2 / any S3-compatible) ----
S3_ENDPOINT_URL = os.getenv("S3_ENDPOINT_URL", "")
S3_ACCESS_KEY_ID = os.getenv("S3_ACCESS_KEY_ID", "")
S3_SECRET_ACCESS_KEY = os.getenv("S3_SECRET_ACCESS_KEY", "")
S3_BUCKET = os.getenv("S3_BUCKET", "stackdock")
# Optional: if the bucket is served from a public/custom domain (e.g. R2 custom domain),
# set it here and enclosure links will be plain URLs. Otherwise presigned URLs are used.
S3_PUBLIC_BASE_URL = os.getenv("S3_PUBLIC_BASE_URL", "").rstrip("/")
# 7 days is the SigV4 hard maximum; a larger value produces URLs R2/S3 reject at
# fetch time, so clamp rather than trust the env blindly.
PRESIGN_EXPIRY_SECONDS = min(7 * 24 * 3600,
                             int(os.getenv("PRESIGN_EXPIRY_SECONDS", str(7 * 24 * 3600))))

# ---- Cloud provider metrics (optional, for /status) ----
# Cloudflare: read-only token with Account Analytics:Read. Account ID is on the R2 page.
CLOUDFLARE_API_TOKEN = os.getenv("CLOUDFLARE_API_TOKEN", "")
CLOUDFLARE_ACCOUNT_ID = os.getenv("CLOUDFLARE_ACCOUNT_ID", "")
# DigitalOcean: read-only token; droplet ID is the number in the droplet's dashboard URL.
DO_API_TOKEN = os.getenv("DO_API_TOKEN", "")
DO_DROPLET_ID = os.getenv("DO_DROPLET_ID", "")

# ---- GitHub Actions pipeline badges (optional, for /status) ----
# "owner/name" of the repo; badges are hidden when blank. Comma-separated workflow
# file names as they live in .github/workflows/. Private-repo badges only render
# for viewers signed in to GitHub.
GITHUB_REPO = os.getenv("GITHUB_REPO", "stackdock/stackdock")
# ci.yml runs the test suite on PRs + non-main pushes; deploy.yml tests AND
# deploys on every push to main. Both badges are meaningful. Override via
# GITHUB_WORKFLOWS.
GITHUB_WORKFLOWS = [w.strip() for w in
                    os.getenv("GITHUB_WORKFLOWS", "ci.yml,deploy.yml").split(",") if w.strip()]

# ---- Discord ----
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")

# ---- Generic outbound webhook (optional) ----
# If set, every sync that finds new content POSTs ONE combined JSON payload here:
# {"source": "stackdock", "new_articles": [...], "new_episodes": [...]}.
# Use it to push the aggregated firehose into anything (n8n, Zapier, your own bot).
OUTBOUND_WEBHOOK_URL = os.getenv("OUTBOUND_WEBHOOK_URL", "")

# ---- mde.tv (lazy catalogue + on-demand download to R2) ----
MDE_API_BASE = os.getenv("MDE_API_BASE", "https://api.mde.tv/v1")
# The member's mde.tv tokens (from the mde-access-token / mde-refresh-token
# cookies). The access token is a 15-min JWT; the refresh token is the durable
# one. Only the /sign download step needs auth — the catalogue is public.
MDE_ACCESS_TOKEN = os.getenv("MDE_ACCESS_TOKEN", "")
MDE_REFRESH_TOKEN = os.getenv("MDE_REFRESH_TOKEN", "")
# Preferred: log in to mint tokens (POST /v1/auth/login) — self-healing, no manual
# cookies. Used as the fallback when the stored/refresh tokens are dead.
MDE_EMAIL = os.getenv("MDE_EMAIL", "")
MDE_PASSWORD = os.getenv("MDE_PASSWORD", "")
# Catalogue responses are cached this long so browsing doesn't hammer mde.tv.
MDE_CACHE_SECONDS = int(os.getenv("MDE_CACHE_SECONDS", "1800"))
# Periodic sweep that picks up any queued download the on-demand trigger missed
# (queued while a run held the lock, or stranded 'downloading' by a restart).
MDE_POLL_MINUTES = int(os.getenv("MDE_POLL_MINUTES", "5"))
# Separate, slower cadence: refresh the browse catalogue cache so the /mde tab is
# current without a cold fetch on open (list_series + episodes; see mde.refresh).
MDE_CATALOGUE_MINUTES = int(os.getenv("MDE_CATALOGUE_MINUTES", "60"))

# ---- YouTube (channel upload notifications via per-channel RSS) ----
# Default channels seeded on startup (handles, without the leading @). Members can
# add more in the UI. A new upload with "PRIORITY" in the title @everyones the
# Discord server; others get a normal webhook notification.
YOUTUBE_DEFAULT_CHANNELS = [
    c.strip().lstrip("@") for c in
    os.getenv("YOUTUBE_DEFAULT_CHANNELS", "S2Underground,BubGames").split(",")
    if c.strip()
]
YOUTUBE_POLL_MINUTES = int(os.getenv("YOUTUBE_POLL_MINUTES", "20"))

# ---- Scheduler intervals (minutes) ----
EMAIL_POLL_MINUTES = int(os.getenv("EMAIL_POLL_MINUTES", "10"))
PODCAST_POLL_MINUTES = int(os.getenv("PODCAST_POLL_MINUTES", "30"))
