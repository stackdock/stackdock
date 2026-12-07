# CLAUDE.md — Agent handoff for Stackdock setup

You are helping the user deploy **Stackdock**: a private FastAPI app that mirrors their paid Substack newsletters (via per-user substack.sid cookies, with an optional IMAP fallback) and their Substack podcast subscriptions (via private per-subscriber RSS feeds in PODCAST_FEEDS) to a DigitalOcean droplet, with audio stored in Cloudflare R2, a private podcast RSS feed, Discord webhook notifications, and **multi-user session auth** (invite-only signup, bcrypt passwords, admin-generated one-time reset links — see `app/auth.py`). Deploys run via GitHub Actions on push to `main`.

Auth model: first admin is seeded from `BASIC_AUTH_USER`/`BASIC_AUTH_PASS` on an empty DB; `SECRET_KEY` signs session cookies (generate with `openssl rand -hex 32`); invites and reset links are created at `/admin`. The podcast feed stays token-protected (no session) because podcast apps need plain URLs.

Read `README.md` for the full architecture and click-by-click UI instructions. This file tells you how to run the setup.

## Security rules (non-negotiable)

1. NEVER ask the user to paste secrets (API keys, cookies, passwords, SSH private keys) into the chat. Direct them to put values into `.env` on the server or GitHub Secrets themselves, or have them edit files locally.
2. NEVER commit `.env`, SSH keys, or any credential. `.gitignore` already excludes `.env` — verify before every commit (`git status`).
3. NEVER print the contents of `.env` or `~/.ssh/*` into chat output or logs. If you must verify a var is set, use e.g. `grep -c '^S3_SECRET' .env` or `test -n "$VAR"` patterns.
4. This app mirrors paid content for personal use. Do not add features that publish content publicly, remove auth, or weaken the feed token.

## Division of labor

**Only the human can do these (browser UIs — walk them through using README Part 1):**
- Create the DigitalOcean droplet + add their SSH public key (cloud.digitalocean.com → Create → Droplets)
- DNS A record for their domain
- Cloudflare R2 bucket + API token (dash.cloudflare.com → R2)
- Collector Gmail account, Substack email changes/forwarding, Gmail app password
- Copy Substack private podcast feed URLs from each publication
- Discord webhook URL (Server Settings → Integrations → Webhooks)
- GitHub repo creation + the three Actions secrets: `DROPLET_HOST`, `DROPLET_USER`, `DROPLET_SSH_KEY`

**You can do these (terminal/code):**
- Local smoke test, git init/commit/push
- Generate `FEED_TOKEN` (`openssl rand -hex 24`) and a strong `BASIC_AUTH_PASS`
- Guide or perform droplet bootstrap over SSH (Docker install, clone to `/opt/stackdock`, compose up)
- Edit `Caddyfile` with their domain
- Debug failed deploys, parse logs, fix code

## Setup sequence (follow in order)

1. **Local sanity check** (optional but fast):
   `pip install -r requirements.txt && DATA_DIR=./data uvicorn app.main:app` → GET `http://localhost:8000/healthz` should return `{"ok": true}`.
2. **Push to GitHub** (private repo recommended). Confirm `.env` is NOT tracked.
3. Human creates droplet + DNS + the three GitHub secrets (README Parts 1A, 1B, Part 3 step 3).
4. **Droplet bootstrap** (over SSH, README Part 2):
   - `curl -fsSL https://get.docker.com | sh`
   - `git clone <repo> /opt/stackdock` — if repo is private, generate a deploy key on the droplet and have the human add it: repo → Settings → Deploy keys.
   - `cp .env.example .env` → human fills credentials (you may scaffold non-secret values: SITE_TITLE, PUBLIC_BASE_URL, poll intervals, IMAP_HOST/PORT).
   - Set domain in `Caddyfile`.
   - `docker compose up -d --build`
5. **Verify**:
   - `docker compose logs -f stackdock` shows "Stackdock started"
   - `https://<domain>/healthz` returns ok; `/` prompts for basic auth
   - Trigger each ingester: use the buttons on /admin (or POST /admin/sync/email as a logged-in admin; also `/podcasts`, `/substack`) and check `new_items` + Discord channel
   - Subscribe to `https://<domain>/feed/<FEED_TOKEN>/all.xml` in a podcast app;
     `/feed/<FEED_TOKEN>/articles.xml` and `/everything.xml` work in any RSS reader
6. **Test CI/CD**: make a trivial commit to `main`, watch repo → Actions tab → deploy job → health check passes.

## Architecture quick map

```
app/main.py              FastAPI routes, session auth pages, APScheduler jobs
app/auth.py              bcrypt, signed session cookies, invites, reset links
app/config.py            all env vars
app/db.py                SQLite (articles, episodes) at $DATA_DIR/stackdock.db
app/storage.py           S3-compatible client (R2); url_for() = presigned or public URL
app/metrics.py           optional Cloudflare R2 + DigitalOcean metrics for /status
                         (read-only tokens: CLOUDFLARE_API_TOKEN/_ACCOUNT_ID, DO_API_TOKEN/_DROPLET_ID;
                         cached 5 min; soft-fails to "not configured")
app/feedgen.py           private RSS feeds: all.xml (audio, for podcast apps),
                         articles.xml (full-text articles), everything.xml (both merged)
app/notify.py            ONE Discord digest embed per sync run (notify_digest) listing all
                         new items across every member, plus an optional generic outbound
                         JSON webhook (OUTBOUND_WEBHOOK_URL) that gets one combined payload
app/ingest/substack.py       PRIMARY source: per-user substack.sid cookies (added at /accounts)
                             → subscriptions (api/v1/subscriptions?tvOnly=false) + SUBSTACK_EXTRA_PUBS
                             → archive → per-post via substack.com/api/v1/posts/by-id/{id} (cross-domain,
                             cookie always applies). TEXT posts → articles (full body if the account pays,
                             else preview marked is_locked); PODCAST posts → download full podcast_url audio
                             to R2 → episodes. Custom-domain pubs auto-resolved via redirect.
app/ingest/email_ingest.py   optional fallback: IMAP poll → parse Substack emails → articles
app/ingest/podcast_rss.py    poll PODCAST_FEEDS (Substack private podcast feeds, or any RSS)
                             → stream audio to R2 → episodes (with feed thumbnails)
app/ingest/rss_articles.py   poll ARTICLE_FEEDS (JSON {name: url}; any full-text blog RSS/Atom,
                             e.g. lukesmith.xyz/index.xml) → articles; dedupe rss:{guid};
                             first sync per publication silent; job id "articles" (hourly)
(comments)               Highlight-anchored threads on articles + timestamp threads on
                         episodes, with reply notifications. Tables comment_threads
                         (anchor JSON: {text,prefix,suffix} | {t:sec}) / comments /
                         notifications; API /api/comments/{kind}/{ref} (GET list, POST new
                         thread), /api/threads/{id}/reply, /api/threads/comment/{id}/delete
                         (own or admin; emptied thread deleted), /api/notifications (+/read).
                         REPLY/DELETE LIVE UNDER /api/threads — a /api/comments/reply/{id}
                         path is shadowed by the earlier {kind}/{ref} route (404 as
                         kind='reply'). Article anchoring is CLIENT-side: match prefix+text+
                         suffix against concatenated text nodes, wrap in <mark data-thread>;
                         unmatched (edited) passages fall back to the index below the article.
                         Selection button uses pointerdown (click fires after iOS clears the
                         selection). Panel: margin card >=1100px, bottom sheet below. Replies
                         notify all thread participants except the author; the logo badge
                         (#notif-dot, base.html) polls /api/notifications every 90s and
                         deep-links /read|listen/{slug}#c{thread} (episode pages seek to t).
                         SHOUTBOX: floating 💬 fab (base.html, every page) opens a panel
                         merging chat (shout_messages table, GET/POST /api/shoutbox,
                         /delete/{id} own-or-admin) with the site-wide comment stream;
                         badge = posts newer than the localStorage shout:seen cursor,
                         own posts excluded; polls 25s.
app/radio.py             Member radio (/radio, nav '📻 Radio'): anyone submits a song (text
                         or any-platform URL; non-YouTube links resolve via og:title) -> yt-dlp
                         (PINNED in requirements; bump when YouTube breaks it) downloads the
                         native AAC stream (bestaudio[ext=m4a], no ffmpeg) -> R2 radio/{id}.m4a.
                         Worker = job 'radio' (RADIO_POLL_MINUTES=5 + one-shot on submit); YouTube
                         BOT-CHECKS datacenter IPs — retries across RADIO_PROXY_TRIES FRESH
                         NYT_PROXY_* residential sessions (transient SSL EOF / truncated downloads
                         retry the same way). RADIO_USE_COOKIES is OFF by default: a cookies.txt
                         session clears the bot-check but YouTube then serves SABR-only (ZERO
                         audio formats, proxy or not — measured 3 Aug 2026).
                         SPOTIFY: playlist sync needs a USER token. App-only client credentials
                         return playlist METADATA with an EMPTY track list (403 on /tracks) under
                         Spotify's 2025 restrictions, and the no-auth embed page silently
                         truncates (14 of a 65-track playlist). So: SPOTIFY_CLIENT_ID/SECRET +
                         one-click OAuth at /radio/spotify/connect (admin) -> /callback stores
                         ONLY the refresh token (spotify_auth table, rotation-aware). BUT as
                         of 3 Aug 2026 Spotify BLOCKS playlist CONTENTS for this app tier:
                         /me + /me/playlists + playlist metadata all 200, every playlist's
                         `tracks` field comes back null, and /playlists/{id}/tracks 403s with
                         a bare 'Forbidden' (scoped endpoints say 'Insufficient client scope'
                         instead, so the scope IS granted). PROVEN not IP-related: identical
                         403 through the residential proxy. Don't chase this in code — it
                         needs Spotify Extended Quota approval. POST /radio/import (bulk
                         paste, one song per line, accepts the desktop app's tab-separated
                         clipboard and numbered lists) is the working path for big playlists.
                         RUNNING ORDER (station_order) is TWO blocks: [1] UP NEXT — a real queue;
                         a finished download joins the BOTTOM automatically, /radio/promote
                         appends the same way, /radio/playnext cuts to the front, ↑/↓ and
                         DRAG (pointer events, not HTML5 DnD — that never fires on touch;
                         the ⠿ handle sets touch-action:none so a drag doesn't scroll)
                         reorder via POST /radio/reorder,
                         and AIRING POPS IT OFF. [2] ROTATION — everything already played,
                         least-recently-played first: sorted by last_played_at then split at
                         COOLDOWN_FRACTION=0.7 into cool/hot blocks each shuffled with the UTC
                         date seed, so a track can't come back around until most others have
                         had a turn (a pure shuffle re-randomizes whenever the list changes and
                         can replay a song immediately).
                         THE NEEDLE IS EXPLICIT (radio_state.current_track_id + started_at +
                         cycle), advanced lazily in station_now(). NOT clock-modulo-playlist:
                         with modulo, every playlist change (submission, promotion, a track
                         graduating) re-maps the timeline and yanks the song currently playing.
                         Advancing is bounded by MAX_CATCHUP_STEPS: the clock runs whether or
                         not anyone listens, so an unbounded catch-up would 'play' the whole
                         station in one request — popping every queued song unheard and
                         stamping last_played_at across the catalogue at one instant (which
                         flattens the cooldown ordering). Past the cap it resumes from now.
                         A deleted current track falls through to the head. station_skip
                         takes expected_cycle as a COMPARE-AND-SWAP so two votes landing
                         together can't jump two tracks. db.radio_move only ranges over
                         QUEUED rows (over all ready rows, the neighbour could be a rotation
                         track and ↑/↓ appeared to do nothing).
                         GET /radio/now is the single source of truth every client follows
                         (track, offset, artwork, vote tally) AND the listener heartbeat.
                         VOTE-SKIP (POST /radio/vote): votes scoped to (track, cycle) so they
                         never carry to the next airing; a STRICT majority of current listeners
                         (floor(n/2)+1) moves the needle for EVERYONE. No pause — the control
                         mutes (vol:global/mute:global, slider hidden on iOS); lock-screen
                         play/pause both mute, nexttrack votes. Artwork art_for(track_id) ->
                         static/radio-art/{1..ART_COUNT}.jpg, stable per track and shared by all
                         listeners (add one: drop a 600px jpg in and bump ART_COUNT).
                         DEDUPE runs in PYTHON, never SQL: Spotify joins artists with U+00A0
                         which SQLite LOWER/TRIM ignore, so every multi-artist track re-downloaded
                         each sync (rows 8/17, 3 Aug 2026) — db.radio_norm() NFKC-folds and strips
                         '(Official Video)'-style tails; radio_title_exists also catches the same
                         song under a different YouTube title via containment with a 12-char
                         floor; a duplicate submission DELETES its row instead of parking a
                         failure. _meta() picks display metadata: uploaders are labels or
                         re-upload channels ('Astro Nautico'), so artist = music metadata, then
                         the 'Artist - Title' split, then the uploader.
                         JINJA GOTCHA: the track-row macro takes loop.first/loop.last as ARGS —
                         a macro cannot see the caller's `loop` (that 500ed /radio, 3 Aug 2026).
app/plex.py              Plex tab (/plex): libraries, recently-added, search,
                         poster grid, show->season->episode drill-down. INLINE playback:
                         /plex/watch/{key} <video> -> /plex/stream/{key} 302s to the raw file
                         (browser-native mp4/h264/aac) or Plex's live HLS transcode (runs on
                         the PLEX server, not the droplet; per-user+item session param or
                         concurrent transcodes kill each other; Safari/iOS play HLS natively,
                         Chrome/Firefox via VENDORED app/static/hls.min.js (v1.5.20 — Plex
                         serves CORS for it, verified; same architecture as Plex's own web app).
                         Stream URLs carry the PER-SERVER token (accepted tradeoff for a
                         trusted member group; NOT the admin account token — a shared server
                         401s the plain account token, scripts/plex_token.sh exchanges it).
                         Posters proxy through /plex/art (path-guarded to /library/*,
                         &w= uses Plex's photo transcoder to downscale).
                         /status has a Plex panel (plex.health(), soft). Token AUTO-REFRESH:
                         on 401, plex.tv sign-in with PLEX_EMAIL/PLEX_PASSWORD (env only, never
                         logged) -> per-server accessToken matching PLEX_SERVER_ID -> stored in
                         the plex_auth DB table (container can't rewrite .env; DB token wins
                         over the .env seed), then the request retries once.
.github/workflows/deploy.yml SSH deploy: reset to origin/main, compose up, health check
docker-compose.yml       stackdock (internal :8000) + caddy (80/443, auto-HTTPS) + uptime-kuma (status.<domain>, external healthz monitor — first visit creates its admin; point a monitor at /healthz and wire the Discord webhook in its UI)
```

## Known gotchas

- Port 8000 is `expose`d, not published — health checks from the droplet host must go through the compose network (the workflow already does: `docker compose exec -T caddy wget -qO- http://stackdock:8000/healthz`).
- Caddy needs the DNS A record live and port 80/443 open before it can issue a cert. DO droplets have no firewall by default; if the human enabled one, allow 22/80/443.
- Gmail IMAP requires an **app password** (2FA on). Auth failures usually mean a normal password was used.
- Substack has NO official public API; sync uses the substack.sid cookie against unofficial endpoints (written defensively in app/ingest/substack.py). Hard-won details:
  - `api/v1/subscriptions` now REQUIRES `?tvOnly=false` or it 400s ("param tvOnly invalid value"), which used to look like "no subscriptions".
  - That endpoint only returns a CURATED handful (6 even when the account follows 35+). The COMPLETE list lives at `api/v1/user/{handle}/public_profile` (`.subscriptions[]`, with `membership_state` = `subscribed`=paid / `free_signup`=free). The handle is auto-detected from the cookie via `api/v1/user/profile/self` (no need to ask the user for it; the optional handle field on /accounts is just a fallback). sync always merges the public-profile list (requires the member's reading list to be public). `SUBSTACK_EXTRA_PUBS` / tracked_publications still cover anything the profile misses.
  - Post bodies/audio are fetched via `substack.com/api/v1/posts/by-id/{id}` (the substack.com cookie applies cross-domain, so it returns FULL paid content + the full podcast_url for pubs the account actually pays for — unlike `{custom-domain}/api/v1/posts/{slug}`, which only previews).
  - "The Substack Post" (subdomain `post`) is Substack's auto-subscribed promo blog and is skipped (`SKIP_SUBDOMAINS`).
  - Paid detection: a post is paid if `audience == "only_paid"`; it's LOCKED (preview only) when body_html lacks Substack's paywall marker (`paywall-jump` / `paywalltodom` / `class="paywall`). When you CAN read a paid post, body_html includes that marker (you see past the wall); a no-access preview omits it entirely. (Length ratios are unreliable — some previews run several paragraphs.) Stored as `articles.is_paid` / `articles.is_locked`; UI shows green "paid" (full) or red "paid 🔒" (preview).
  - Content is deduped across members by post id. `article_sources(article_id, label)` records EVERY connected account that also has a post (shown as per-account badges). When an account that pays unlocks a post we previously stored as a locked preview, `upgrade_article_body` replaces the body + clears is_locked. Each member can also Track-by-URL pubs at /accounts (tracked_publications).
  - PODCAST-type posts: the full episode audio (podcast_url from posts/by-id) is downloaded to R2 and stored as an episode — the cookie path gets full paid audio even when the post TEXT is a locked preview. PODCAST_FEEDS (private per-subscriber RSS) still works too for non-cookie podcasts.
  - First sync per account is a silent backfill (no Discord spam); later syncs notify. Reset an account's `last_sync` to NULL to force a fresh silent backfill.
- Members' substack.sid cookies are stored in SQLite on the server. Accounts are connected in the UI at /accounts. Treat the droplet and DB backups as sensitive.
- Email ingest only processes UNSEEN messages from `IMAP_ALLOWED_SENDER_DOMAINS`. If testing with old mail, mark messages unread first.
- Deploys do a `git reset --hard origin/main` in `/opt/stackdock` — never store uncommitted changes or secrets in tracked files there. `.env` is untracked and survives deploys.
- SQLite + audio DB live in the `stackdock-data` Docker volume; `docker compose down -v` would destroy it. Audio itself is safe in R2.

- Content URLs are slugs: articles at `/read/{slug}`, episodes (in-browser player page) at `/listen/{slug}`. Slugs are generated at insert (db._unique_slug, collisions get -2/-3 suffixes) and backfilled for old rows on startup (db.init). Old `/article/{id}` and `/episode/{id}` URLs 301-redirect to the slug versions.
- Thumbnails: articles store Substack's `cover_image` URL; episodes store the RSS feed/episode image URL. Both are remote hotlinked URLs with a CSS fallback tile — nothing is downloaded or generated server-side.
- Aggregation model: every member's connected Substack account contributes all of its subscriptions; posts dedupe globally by `substack:{post_id}` (two members subscribed to the same blog never create duplicates). The index, the three /feed/<token>/ URLs, the Discord digest, and OUTBOUND_WEBHOOK_URL all operate on this single merged pool.
- Notifications are batched: ingesters collect new items and call notify.push_new_items once per run (one Discord embed + one outbound JSON POST), instead of one message per article.
- Discovery resilience (restored after the June 2026 tvOnly incident): get_publications tries SUBSCRIPTION_REQUESTS shapes in order (tvOnly=false first) and RAISES SubscriptionsApiError with Substack's verbatim error body instead of silently returning [] — a silent [] is what disguised the tvOnly 400 as "no subscriptions" for days. Fallback chain when it raises: (1) public profile endpoint substack.com/api/v1/user/{handle}/public_profile (no auth, same method as the substack-api PyPI library; needs the member's handle saved on the account and a visible reading list), (2) DB tracked publications (/accounts -> Track publications by URL, member-facing complement to the admin-only SUBSTACK_EXTRA_PUBS env var; owner's pubs sync with their cookie through the full by-id/podcast pipeline, pubs whose owner has no account sync anonymously with paid posts link-only).
- Debugging "connected a cookie but nothing pulls": run scripts/debug_substack.py ON THE DROPLET with the cookie in env var SUBSTACK_SID (never as a CLI arg, never pasted into chat); optional SUBSTACK_HANDLE tests profile discovery. It distinguishes expired cookie, Cloudflare IP challenge, wrong encoding, and changed request shapes (dumps 400 bodies verbatim — they name the missing param).
- If a member's cookie was ever exposed (pasted into a chat, committed, etc.), have them sign out of that Substack browser session to invalidate it, then reconnect a fresh cookie at /accounts.
- Rate-limit posture (app/ingest/substack.py): jittered 0.8-2.2s gaps between requests (polite_get), per-session UA from USER_AGENTS, exponential backoff honoring Retry-After on 429/503 (MAX_RETRIES=4, cap 90s), podcast downloads retry the same way, and substack/podcast run() take a non-blocking lock so a manual /admin sync can't stack on top of the scheduler run. If Substack starts rate-limiting anyway, raise REQUEST_GAP_MIN/MAX before anything else.
- Substack `_RUN_LOCK` sharing (app/ingest/substack.py): the hourly sync run() takes it NON-blocking (overlapping syncs skip — coalesce handles cadence). The periodic maintenance passes refresh_locked() (SUBSTACK_REFRESH_HOURS) and verify_paid_access() (24h) take it BLOCKING with a SUBSTACK_LOCK_WAIT timeout (default 900s) — they must WAIT out an in-flight sync, not skip. They previously used a non-blocking acquire; because their sparse 12h/24h tick almost always landed mid-sync, refresh_locked effectively NEVER ran, so a locked preview for a pub a member pays for but whose sync DISCOVERY misses (private reading list / thin get_publications — refresh_locked is the discovery-INDEPENDENT, access-driven safety net for exactly that) stayed locked forever (e.g. J'accuse via chudcrusherloyalist, July 2026).
- Episode published_at is normalized to ISO at ingest (RSS RFC-822 dates broke string sorting); db.init() migrates legacy rows once.
- PWA: app/static/manifest.webmanifest + icons (Pillow-generated; regenerate via the snippet in git history if the palette changes) + /sw.js (served from the root route in main.py so its scope covers "/"). The service worker deliberately NEVER caches page content (cookie-authed app; cached pages could outlive a logout) — static assets stale-while-revalidate, navigations network-FIRST (the successful online `/offline` response is written back to STATIC_CACHE so the precached shelf + its position-sync JS don't freeze until a version bump), offline nav falls back to the cached `/offline`, and saved-audio requests to `/offline-audio/{slug}` are served from AUDIO_CACHE. STATIC_CACHE is at **v35** — bump it when changing static assets. (Bumping does NOT refresh `/offline` on its own anymore; the network-first write-back handles that, but the bump still clears old CSS/JS.)
- Podcast player (templates/episode.html): per-episode resume via localStorage keys pos:{slug}/dur:{slug}/done:{slug} (client-side only, per device — by design, no server round-trips), global speed in rate:global, Media Session API for lock-screen controls, keyboard space/arrows, and a real Download link via storage.url_for(key, download_name=...) which presigns with Content-Disposition: attachment (the HTML download attribute is ignored cross-origin). Index audio cards paint progress/played state from the same localStorage keys.
- Cross-source dedupe/merge (db.find_article_match + db.absorb_article): the same post can arrive via cookie sync (substack:{id}), email ingest (email Message-ID), or anonymous tracked-pub sync — message_id alone can't dedupe across those. Matching is by normalized canonical URL (host+path, utm/query/scheme stripped) with a (publication, title) fallback. absorb_article is fill-missing-only (never overwrites existing metadata), upgrades the body whenever the existing row is locked/stub/empty and the new source has full access (clearing is_locked), adopts the canonical substack: message_id so future syncs dedupe on the fast path, and credits the account in article_sources. Both substack.py and email_ingest.py route through this — adding a new member's cookie backfills silently and everything already mirrored just gains a source badge (and possibly an unlocked body) instead of duplicating.
- Player position saves are gated by an `engaged` flag (set on first play) and a t>5s floor — a visit where playback never started must NOT clobber the stored position with 0 on pagehide/visibilitychange. Volume/mute persist in vol:global/mute:global; iOS ignores programmatic volume (hardware buttons only), which is expected.
- Multi-user merge invariants are pinned by tests/test_multiuser_merge.py (a fake-Substack harness that runs the REAL sync_account/run flows). Invariants: N accounts syncing overlapping subscriptions never duplicate articles or episodes; a paying member's sync upgrades locked previews and stub rows in place; a free member's sync never downgrades anything; email rows get absorbed by cookie syncs (canonical guid adopted, metadata filled); the same post discovered under different bases (subdomain vs custom domain) merges; podcast audio downloads exactly once; a new post seen by every account in one run yields exactly ONE digest item; and a member joining later only adds source credits. CRITICAL GUARD: find_article_match's (publication, title) fallback excludes rows whose message_id starts with 'substack:' — canonical posts dedupe strictly by post id, otherwise recurring titles ("Open Thread") would absorb genuinely new posts. If you touch the merge path, run this test file first.
- Listening positions are now server-synced: listen_positions table keyed (user_id, slug); GET /api/positions returns the current user's map, POST /api/positions/{slug} upserts (accepts fetch JSON and sendBeacon text/plain; validated 0..24h). The player saves locally instantly, pushes to the server every ~10s while playing and via sendBeacon on pagehide/visibilitychange; restore takes the FURTHEST of local vs server. This exists because iOS gives an installed home-screen PWA a SEPARATE storage container from Safari, and because positions should follow members across devices. Index cards merge server positions over localStorage. Playback errors after engagement (expired presigned URL) save + reload once (sessionStorage pp-reloaded guard) so a fresh presign resumes seamlessly.
- Theming: CSS vars only — surfaces use --panel, never hardcoded #fff (on-accent text color:#fff is fine). The two themes are `html[data-theme="agartha"]` (light) and `html[data-theme="brimstone"]` (dark), plus a `prefers-color-scheme` auto block. The toggle is a fixed `<select id="theme-select">` (options: auto / ☀ Agartha / 🌙 Brimstone), persisted in localStorage("theme"), applied by an inline pre-paint script in base.html to avoid flashing. NOTE: the old "work mode" feature is GONE (no `data-workmode`, no 💼/W-W/triple-tap, no work-icon.svg) — only vestigial `.fun-label`/`.work-label` span pairs remain in templates (the `.work-label` twin is hidden via CSS). You can keep adding the twin for consistency, but nothing toggles it; don't "restore" a work-mode toggle expecting it to exist.
- Mobile theming: paired theme-color metas with prefers-color-scheme media queries give the right browser chrome before JS runs (JS overrides both for an explicit theme and restores the pair on auto); apple status bar is black-translucent so dark mode has no white strip in the installed app — the **`.masthead` padding-top uses `max(…, env(safe-area-inset-top))`** so the header clears the iOS status bar (a bare `header{}` rule was previously overridden by the more-specific `.masthead` and did nothing); nav links, the logout button, and follow stars get >=40px tap targets under 640px; :root declares color-scheme: light and the dark blocks color-scheme: dark so native controls match.
- Your Stuff tab (tab=mine): follows table (user_id, kind 'pub'|'show', name); POST /follow toggles (back param sanitized against open redirects); db.list_articles(publications=[...]) / list_episodes(feeds=[...]) take IN-lists where EMPTY list means "match nothing". Star toggles render via the follow_star macro next to every pub/show chip.
- Offline episodes: playback always uses presigned R2 URLs, but offline SAVES go through the authenticated same-origin GET /audio/{slug} streaming proxy (storage.open_stream, which now yields via a generator that CLOSES the boto body on completion/disconnect) because JS can't fetch() cross-origin presigned URLs. The save fetch REJECTS a redirected or non-audio response (an expired session 303s /audio → the login HTML page; caching that as "audio" was a real bug). The proxy RESUMES on a mid-stream R2 read error (Range re-open at the sent offset, ≤4 consecutive zero-progress failures) — a stalled mobile client left the R2 socket idle past boto's 60s read timeout and truncated 100MB+ saves (Zombi Wars, Aug 2026); the save also holds a screen wake lock (re-acquired on return to visible) and streams progress through a byte-counting TransformStream (Content-Length re-declared on the synthesized response for the shelf's size line — still streamed, never whole-file in memory). Saved audio lives in Cache Storage "stackdock-audio-v1" under the STABLE key /offline-audio/{slug} (presigned URLs expire; the key doesn't) with metadata in localStorage offline:{slug}. The SW serves `/offline-audio/{slug}` straight from AUDIO_CACHE, so BOTH the episode page and the /offline shelf set `audio.src = /offline-audio/{slug}` and STREAM from cache — the shelf no longer loads every saved blob into memory (that OOM-crashed the flight use-case); its size line reads each cached response's Content-Length header instead. The /offline page is deliberately UNAUTHENTICATED + self-contained (inline CSS/JS, zero server data) and precached; offline navigations fall back to it. CRITICAL: the SW activate handler must never delete AUDIO_CACHE — keep the `k !== AUDIO_CACHE` guard or users lose their flight downloads on every deploy. navigator.storage.persist() is requested on first save to reduce eviction on Android.

## Current state & changes since v1.0 (as of June 2026, live at chudcrushers.com)

Tagged releases exist (v1.0, v1.1). Release model: **deploys run on EVERY push to main** (deploy.yml, push trigger); a **GitHub release is just an announcement** — release-discord.yml fires on ANY published release and posts the release body (changelog) to the Discord webhook (DISCORD_WEBHOOK_URL is a GitHub Actions secret, set from the droplet .env). ci.yml runs the test suite on every push (incl main) + PRs; /status shows both the ci.yml and deploy.yml badges (GITHUB_REPO/GITHUB_WORKFLOWS in config). To ship + announce a version: `gh release create vX.Y --generate-notes` (or curated notes).

- Pagination: index is paginated, PAGE_SIZE=25, `page` query param; db.count_articles()/count_episodes() give true totals (use these, NOT len(list_*), which default-cap at 1000/500 — /status library count and tab badges both use count_*). pager() macro in index.html renders prev/next for Articles, Podcasts, and both Your Stuff sub-tabs.
- Multi-select filters: `pub` and `show` are repeated query params (FastAPI list[str] = Query([])); active_pubs/active_shows. Chips toggle in/out (× on selected), "All"/"unselect all" link uses &clear=1. Selection persists in localStorage (pubfilter/showfilter) and is re-applied pre-paint by a script in base.html head on a bare /?tab=text or /?tab=audio view; clear=1 forgets it. list_articles(publications=[...]) / list_episodes(feeds=[...]) IN-lists; empty list still means "match nothing".
- Long publication/show filter lists are collapsed in a <details class="filter-box"> disclosure (auto-open when a filter is active).
- Mobile nav (Aug 2026 UX experiment; git tag `restore-pre-ux` = the pre-experiment state): on <=640px the top `.tabs` row is hidden and a fixed bottom dock (`.dock` in base.html — Articles/Podcasts/Yours/Saved, active state set by a tiny inline script from ?tab=/pathname) replaces it; `main` gets bottom padding clearing the dock + safe-area. The Your Stuff sub-tabs render as a full-width segmented control (`.pub-filter.subtabs` overrides) at every viewport. The masthead nav also collapses on <=640px: wordmark + ☰ burger (body.nav-open toggles), and links the dock already covers (Articles/Podcasts/Saved, class `dock-dup`) are hidden on phones entirely. The theme `<select>` MARKUP lives inside the masthead (position:fixed ignores DOM placement, so desktop keeps its bottom-right float) — on phones it goes static and appears inside the open ☰ menu (a floating picker blocked the burger; logged-out mobile pages therefore have no picker, acceptable).
- db.init() merges case-variant publication/show names (per-post name stamping splits a source into two chips when a Substack pub re-capitalizes itself — GrimDark/GrimdarkEnlightenment, Aug 2026): each case-insensitive group merges to its newest item's spelling, follows migrate with OR IGNORE.
- Your Stuff (tab=mine) has Articles/Podcasts SUB-tabs (sub=articles|podcasts), a newest/oldest sort, and PER-USER read/hide that persists: hidden_items table (user_id, kind 'article'|'episode', ref=slug); POST /mine/hide; hidden excluded from the default view, shown under a "read/hidden" toggle. Per-user (one member's hide never affects another).
- Paid "green" rules (paid AND genuinely held, not a fluke): articles — db.list_publications paid=1 only when accessible-paid (is_paid=1 AND is_locked=0) > 0 AND >= locked-paid (is_paid=1 AND is_locked=1). Podcast shows — db.list_episode_feeds paid=1 only when the show is PREDOMINANTLY paid: paid episodes (is_paid=1) > 0 AND >= free episodes. Per-article badge: green paid-open if is_paid & not is_locked, red paid-locked 🔒 otherwise.
- Episodes carry is_paid (source post audience==only_paid) and paid_access (downloaded with FULL audio). CRITICAL podcast lesson: a podcast post body is just show notes, so the article paywall marker (_is_locked) is NOT a signal of AUDIO access. Audio access tracks PAID-SUBSCRIPTION status: get_publications_via_profile now returns per-pub `paid` from membership_state (anything but "free_signup" = paying), stamped onto each pub in sync_account. A non-paying member's cookie gets the short PREVIEW podcast_url (paid_access=0); a paying member's sync re-downloads the FULL episode and replaces it in place (db.upgrade_episode, same guid/slug so positions survive; old R2 object deleted via storage.delete). Existing episodes' is_paid flag is refreshed cheaply on resync (db.set_episode_paid) without re-download.
- Resilient Discord digest: articles+episodes have a `notified` column. New announce-worthy items insert notified=0; backfill / orphan tracked-pub / already-stored items insert notified=1 (silent). At the end of every ingest run, notify.flush() (DB-driven: db.list_unnotified_items / mark_items_notified) sends ONE digest for all notified=0 items and marks them — so a run that dies mid-way leaves items pending and the NEXT run sends them (exactly-once, crash-safe; replaces the old end-of-run push_new_items(all_items) that lost pings on restart). Migration sets ALL existing rows notified=1 once (don't blast the backlog). Digest cadence = the ingest poll intervals (substack 60m, podcasts 30m, email 10m, + ~1min after each boot).
- Sync scheduling: APScheduler jobs kick off ~30-110s after startup (next_run_time staggered) so a fresh boot/deploy syncs within ~a minute instead of waiting a full interval. Manual sync buttons (/admin/sync, /accounts/sync) AND the scheduler all go through run_job() so /status JOB_STATE reflects manual runs too.
- Connecting a cookie (/accounts/add): account label is auto-set to the member's own username (no free-text label); Substack username (handle) is REQUIRED and the leading @ is stripped; the same cookie can't be connected by two accounts (db.account_with_cookie rejects); reconnecting with the same (user, service, label) UPDATES in place (db.add_account upsert) keeping last_sync (skips re-backfill) and clearing stale status; on connect, a best-effort public-profile check warns the member to make their reading list public if we can't read their subscriptions. /accounts shows the saved handle.
- Offline reachability: a persistent "📦 Saved" masthead nav link + a manifest `shortcuts` entry both point at /offline (the SW serves it even offline). The /offline shelf shows the real saved-AUDIO size (summed blob sizes, KB/MB/GB/TB formatted), not raw origin usage.
- Broken remote thumbnails fall back to the CSS tile via a global capture-phase img error handler in base.html (data-fallback = letter for articles, ▶ for episodes).
- Custom /404 page (Tumblr-style, self-contained, tiled bg + figure + embedded YouTube audio attempt); signup page meme copy. SW STATIC_CACHE is at **v35** — bump it when static assets change.
- Listening positions are SERVER-MONOTONIC (July 2026): db.upsert_listen_position keeps `position = MAX(existing, incoming)` unless the payload sets `override:true` (a deliberate scrub-back / restart, tracked client-side as `userScrubbed`) or `done` — so a stale still-open tab beaconing an old position on blur can't rewind progress made on another device. The player sends `override` on scrubs. done-ness is SERVER-AUTHORITATIVE with a client `done:{slug}` value of `"1"` (synced) vs `"pending"` (finished offline, not yet pushed): the base.html + /offline flushers PROMOTE pending→"1" on a successful push, and when the server says not-done but local is a synced "1" they DELETE the local flag (defer to the server) instead of re-pushing done=true — this killed a cross-device fight loop where a finished device kept re-zeroing a device that had resumed. index cards read done as `server.done || local==="pending"`.
- XSS: remote HTML (article bodies, episode/show notes) is scrubbed at RENDER time by the `sanitize` Jinja filter (app/sanitize.py → nh3/ammonia allowlist) — templates use `{{ x | sanitize | safe }}`, NOT bare `| safe`. This also covers rows stored before sanitization existed. `original_url` and other remote URL fields in hrefs go through the `safe_url` filter (http/https only, else `#`) so a stored `javascript:` scheme can't execute. nh3 is a hard dep (requirements.txt); if it's ever missing the filter fails SAFE by escaping everything.
- CSRF: a Sec-Fetch-Site middleware (main.py) rejects state-changing POST/PUT/PATCH/DELETE whose `Sec-Fetch-Site` is `cross-site` OR `same-site` (the status.<domain> uptime-kuma subdomain is SAME-site, which SameSite=Lax cookies do NOT protect against). Same-origin (our forms/fetch) and absent (old browsers) are allowed. Logout is POST-only for the same reason. `/article/{id}/hide` (a GLOBAL hide) is admin-only; per-user hiding is `/mine/hide`.
- Manual sync buttons (/admin/sync/{job}, /status/sync, /accounts/sync) OFFLOAD to the scheduler via `_trigger_job` (one-shot job, non-blocking lock, coalesce) instead of running a minutes-long rate-limited sync on the HTTP worker thread — the response returns immediately and /status shows the outcome. The admin Sync UI now says "started — watch Status".
- R2 audio keys include a stable per-post id: `podcasts/{pub}/{post_id}-{slug}.{ext}` (substack), `patreon/{pub}/{pid}-{slug}.mp3`, `podcasts/{feed}/{sha1(guid)[:10]}-{slug}.{ext}` (rss) — two episodes sharing a title (common: "Open Thread", "Weekly Q&A") no longer collide on one object and overwrite each other's audio. Substack keys stay stable per post so the preview→full upgrade still replaces in place.
- Discord digest reliability (July 2026): notify.flush() marks items `notified=1` ONLY when the Discord post actually succeeds (notify._post now returns a delivered? bool and retries 429/5xx honoring Retry-After); a webhook outage leaves items pending for the next run instead of silently dropping the digest. A module `_FLUSH_LOCK` serializes concurrent ingesters so the same items aren't listed-and-sent twice.
- verify_paid_access is EVIDENCE-POSITIVE (July 2026): it only adds a pub to an account's paid_json on proof of access and only REMOVES one on a SUCCESSFUL probe that read a preview — a stale cookie / rate-limited probe (or accounts[0] failing) no longer wipes the whole fleet's paid_json (which would break payer-priority for 24h). Probe discovery also tries each account's session, not just accounts[0]. Its schedule first-runs boot+6h (not +260s) so its daily tick doesn't collide with the 12h refresh tick and starve on the sync lock.
- The payer-priority podcast path NEVER falls back to the archive (preview) podcast_url when the paying cookie's by-id fetch fails: it skips and retries next run, because downloading the preview and stamping paid_access=1 froze it forever (later syncs skip paid_access=1 rows).
- Timeouts: podcast_rss fetches feeds via requests(timeout=30) then feedparser.parse(content), and email_ingest opens IMAP4_SSL(timeout=60) — feedparser/imaplib have NO default timeout, so a black-holed host used to wedge the ingest thread (and its _RUN_LOCK) forever, silently killing that ingester. Patreon audio streams to a SpooledTemporaryFile (no OOM on multi-hour episodes). Substack podcast downloads scope the substack.sid cookie to a `.substack.com` jar (not a raw Cookie header) so it isn't leaked to a redirect CDN. feedgen enclosure attributes use quoteattr (a `"` in a URL/Content-Type no longer breaks the feed).
- Debugging when `docker compose exec` hangs (droplet busy during a rate-limited sync): read the SQLite DB directly from the host volume read-only — `sqlite3 file:/var/lib/docker/volumes/stackdock_stackdock-data/_data/stackdock.db?mode=ro` (or python with uri=True). This bypasses the busy app container.
- Payer-priority pulls (July 2026): sync_account consults connected_accounts.paid_json (stamped by the daily verify_paid_access run) via a per-run payer_for(pub) cache. When an account hits a paid TEXT post it can't open (new insert OR a stored locked/stub row), or a paid PODCAST episode it would only get the preview clip of, the body/audio is fetched with a VERIFIED payer's cookie instead — the post lands full the first time ANY account sees it (added_by = the payer, both accounts credited in article_sources) rather than waiting up to SUBSTACK_REFRESH_HOURS for refresh_locked. Payer-fetched text bodies are still _is_locked-checked before being trusted (paid_json can be ≤24h stale); refresh_locked remains the safety net. Pinned by the test_payer_priority_* tests in tests/test_multiuser_merge.py. Trigger case: nigger/chudcrusherloyalist pays for J'accuse but his private reading list exposes only 2 pubs, so jimbo's sync stored new J'accuse posts as locked previews for up to 12h ("Gun Rights", July 2026).
- verify_paid scheduling (July 2026): first run is boot+6h, no longer boot+260s. The 12h refresh (boot+200s) and 24h verify (boot+260s) were anchored to the same instant, so verify's daily tick landed right after a refresh tick FOREVER; the refresh's rate-limited probes (plus the hourly sync) hold the sync lock past SUBSTACK_LOCK_WAIT (900s) and verify was starved daily (last completed 8 Jul before the fix). 6h is maximally far from the 12h refresh ticks. Cost: paid_json refreshes no sooner than 6h after a deploy.
- Position-sync 401 hardening (July 2026): sessions now have SLIDING expiry (session_refresh middleware in main.py re-signs the cookie once >24h old — auth.SESSION_REFRESH_AFTER; skips responses that already Set-Cookie so logout isn't resurrected). The July 2026 data-loss chain it fixes: fixed 30-day cookies expired on installed PWAs → every /api/positions call 401ed SILENTLY → both flushers treated the failed GET as an EMPTY server and the "local done but server not-done → defer to server" branch DELETED local done flags. Flushers (base.html + offline.html) now ABORT on a non-ok GET (base.html also shows a fixed "session expired — tap to log in" banner on 401). done-flags are promoted pending→"1" only when the push returns ok (pushServer/pushPos resolve a delivered? bool; sendBeacon resolves false since it can't confirm) — never from navigator.onLine, which says "online" even when the session is dead.
- iOS Media Session (July 2026): iOS DROPS the Now Playing / lock-screen entry after pausing web audio (~30s on iOS 17/18; user-reported IMMEDIATE on iOS 26 — WebKit deactivates its shared AVAudioSession; Apple forums thread 762582, WebKit bug 261858 — not preventable via Media Session APIs). Aug 2026, USER-APPROVED reversal of the old "no silent-audio keepalive" stance: episode.html now runs a BOUNDED pause keepalive — on pause (engaged, not ended) it loops a runtime-generated silent WAV (silent SAMPLES, not volume=0, which iOS ignores) for a 5-min grace window so lock-screen resume keeps working, then releases audio focus. The keeper runs from FIRST PLAY onward (not started at pause time — a lock-screen pause happens on a hidden page where starting NEW audio can be refused; already-playing audio just continues), stops 5 min after pause / on done / ended / pagehide. CRITICAL keeper consequence (device-trace-proven, Aug 2026): iOS keeps its OWN playing/paused model of the session, updated by the action it last sent AND by what it actually hears — the keeper makes those disagree, so the model drifts arbitrarily: traces showed "play" delivered while playing, "pause" while paused, inverted lock-screen icons, and iOS once pausing the element itself with no tap. Resolution: BOTH ms action handlers ("play" and "pause") are one TOGGLE (every tap flips playback regardless of the icon shown), and ms.playbackState declares what iOS HEARS, not the true state — "playing" whenever keeperAlive (silent loop audible through a pause), "paused" only once genuinely silent (stopKeeper re-declares) — because declaring "paused" while the keeper played is what made the model oscillate. Cosmetic cost accepted: during the 5-min grace the lock screen shows the ⏸/playing presentation while actually paused (scrubber frozen via setPositionState playbackRate 0 while paused; rate-0 try/caught with rate-1 fallback). Tradeoffs accepted: holds audio focus + battery during the window. Not yet added to the /offline shelf player. DEAD END — do NOT retry (tried + reverted 2 Aug 2026, commits 506c1b5/0358183): replacing the audible <audio> keeper with a silent running AudioContext (gain-0 ConstantSource) to get truthful icons DETACHES Media Session action delivery entirely on iOS — with the ctx running, lock-screen taps stopped reaching the page even during normal playback (device trace: ctx running, locked, then zero ms actions). The audible-keeper + both-actions-toggle state is the verified functional ceiling for a web app; the icon sometimes lying during the grace window is the unavoidable cosmetic cost (every tap still does the right thing). If icons ever matter more than lock-screen resume, the alternatives are removing the keepalive or native podcast apps via the private RSS feed. Remote diagnostics are PERMANENT and app-wide (user request, Aug 2026 — installed iOS web apps can't be remotely inspected): `window.diag` in base.html HEAD keeps a localStorage-persisted event ring (`diag:pending`, cap 200, survives crashes/offline sessions, entries carry pathname + "[hidden]" tags) flushed to POST /api/diag/{key} (auth-required; LOGGED to docker logs only, never stored) on visibility change/pagehide (hooks registered in the BOTTOM script so page scripts log their own visibility events first) + a boot "leftovers" flush. Auto-captured: JS errors, unhandled rejections, positions-GET failures, done-flag drops/push failures, player events (play/pause/ms actions/keeper outcomes/presign reloads/offline-save failures). The /offline page appends to the SAME ring via its self-contained `olog` but never flushes itself (must work with zero network); base.html ships its entries next signed-in page. Read with `docker compose logs stackdock | grep 'PLAYER DIAG'`. Add `diag.log(...)` calls freely when debugging device-side behavior. The players mitigate: navigator.audioSession.type="playback" (Safari 16.4+), setPositionState kept fresh (play/pause/seeked/ratechange + ~4s timeupdate throttle — required for a live lock-screen scrubber, esp. at non-1× speed), playbackState mirrored, artwork declared at BOTH 128x128 and 512x512 (same src; pre-iOS-18 compact player needs the small entry), and the whole session (metadata+handlers+position) RE-ASSERTED on visibilitychange→visible / pageshow so controls rebuild the moment the app is reopened (that reopen requirement is the platform behavior, not a bug in our player).
- Patreon (app/ingest/patreon.py, hourly): per-member `session_id` cookie at /accounts, fetched via curl_cffi Chrome impersonation (bare session — extra headers like Referer break the Cloudflare fingerprint). Stream posts + per-campaign BACK-CATALOG sweeps (fetch_campaign_posts via /api/posts?filter[campaign_id], up to PATREON_CAMPAIGN_BACKFILL_POSTS=500) because the stream only surfaces recent posts — "the MAN report" (June 2026, patreon.com/bst = Brad Troemel) was invisible until this existed. Sweep state in `patreon_campaigns` table, re-swept every PATREON_BACKFILL_REFRESH_DAYS=7 so a new pledge/free-trial unlocks old locked stubs (backfill inserts are always notified=1/silent). CRITICAL flag lesson: Patreon `is_paid` does NOT mean patron-gated (gated posts routinely report is_paid=false; it's pay-per-post) — access truth is `current_user_can_view`; we store locked = !can_view, is_paid = is_paid OR locked. Free trials can be EXCLUDED from some posts by the creator (can_view=false despite an active trial) — that's Patreon, not a bug. FREE-TIER PROMO FILTER (Aug 2026): can_view=true posts whose served body is a membership upsell ("You're currently on the free tier..." — Brad Troemel blasts these constantly) are detected by _is_tier_promo (phrase list _PROMO_PHRASES, first 500 chars of rendered text) and stored hidden=1 + locked=1 + silent; a paying account's later sync upgrades the body and auto-unhides (only rows whose STORED body matches the promo pattern — admin hides never resurface). 11 pre-existing Brad Troemel rows were backfilled hidden directly in the prod DB. Video posts (video_external_file) become articles with media_key=post id, played via /media/{slug} → fresh signed Mux HLS per play. scripts/debug_patreon.py still exists for cookie probing (env PATREON_SESSION, never CLI/chat).
- /help member guide (July 2026, auth-required, nav link "Help"): PWA install steps for iOS/Android + the substack.sid cookie walkthrough + offline tips. Illustrated with inline theme-aware SVG mockups in help.html (CSS vars, no new static assets, FAKE placeholder cookie values — never commit real DevTools screenshots; they'd contain a live session cookie). Header wordmark + logo sit STRAIGHT by default now (resting tilts removed from .wordmark/.brand-chud; the hover wiggle remains, chud-mode still suppresses it).

- Substack archive paging (Dec 2026): `/api/v1/archive` now 400s on ANY `offset` param and pages by cursor (`{"posts": [...], "nextCursor": ...}`); fetch_archive handles both shapes and logs non-200 bodies. The old code swallowed the 400, so every pub logged "0 posts in archive window" and syncs reported OK for 5 days (2-7 Dec). Pinned by tests/test_archive_cursor.py.
- Ingest watchdog (app/watchdog.py, job "watchdog", hourly, first run boot+20min): Discord alert when a source (Substack / Patreon, by message_id/guid prefix) stores nothing new for INGEST_STALL_DAYS (default 2, 0 = off), re-alerting every STALE_REMINDER_HOURS; state in the watchdog_alerts table, cleared when something new lands. Checked PER SOURCE on purpose — Patreon kept pulling through the Dec 2026 Substack outage, so a combined check would have stayed silent. Sources with no non-STALE account are skipped (the cookie alert covers those).

## Known issues / debt (June 2026)

- Gmail IMAP email ingest is failing with AUTHENTICATIONFAILED — the IMAP_PASSWORD in the droplet .env is wrong/expired (Gmail needs a 16-char app password with 2FA). Config-only fix the human must make; not a code bug.
- GitHub Actions: checkout bumped to @v5 (July 2026); setup-python@v5 still runs on Node20 but is force-migrated to Node24 by the runner — bump when a v6 lands.
- "Corrupt Luxury" (a free BAP post) never pinged Discord because it was inserted during the chaotic v1.0 redeploy day before the resilient digest existed — one-off, now prevented by the notified flag.
