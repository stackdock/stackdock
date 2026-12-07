"""SQLite storage for articles and podcast episodes."""
import json
import re
import sqlite3
import threading
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from . import config

_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS articles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT UNIQUE,            -- email Message-ID, dedupe key
    publication TEXT,                  -- e.g. "Astral Codex Ten"
    title TEXT NOT NULL,
    author TEXT,
    original_url TEXT,
    html TEXT NOT NULL,
    published_at TEXT,
    created_at TEXT NOT NULL,
    cover_image TEXT,                  -- remote thumbnail URL (Substack cover_image)
    slug TEXT,                         -- pretty URL: /read/{slug}
    is_paid INTEGER DEFAULT 0,         -- 1 if the source post is paid-subscriber-only
    is_locked INTEGER DEFAULT 0,       -- 1 if paid but we only got a preview (no full access)
    hidden INTEGER DEFAULT 0,          -- 1 = manually hidden from the listing
    notified INTEGER DEFAULT 0,        -- 1 once announced in a Discord digest
    media_key TEXT                     -- Patreon video: the post id, for /media HLS playback
);

CREATE TABLE IF NOT EXISTS nyt_articles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    original_url TEXT UNIQUE,           -- the pasted URL, dedupe key
    canonical_url TEXT,
    title TEXT NOT NULL,
    author TEXT,
    section TEXT,
    kind TEXT DEFAULT 'article',        -- article | cooking | interactive
    html TEXT,
    published_at TEXT,
    created_at TEXT NOT NULL,
    cover_image TEXT,                   -- og:image URL (hotlinked, like articles)
    slug TEXT,                          -- pretty URL: /nyt/read/{slug}
    added_by TEXT,                      -- username of the member who pulled it
    status TEXT DEFAULT 'pulling'       -- pulling | ready | failed: <reason>
);

CREATE TABLE IF NOT EXISTS youtube_channels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    handle TEXT UNIQUE NOT NULL,        -- @handle without the @ (dedupe key)
    channel_id TEXT,                    -- resolved UC... id (null until first sync)
    name TEXT,                          -- channel display name
    added_by TEXT,                      -- username, or 'system' for seeded defaults
    last_sync TEXT,                     -- null = first sync is a silent backfill
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS youtube_videos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id TEXT UNIQUE NOT NULL,      -- YouTube video id, dedupe key
    channel TEXT,                       -- channel display name
    title TEXT NOT NULL,
    url TEXT,                           -- https://www.youtube.com/watch?v=...
    published_at TEXT,
    thumbnail TEXT,
    slug TEXT,                          -- /youtube/watch/{slug}
    priority INTEGER DEFAULT 0,         -- 1 if "PRIORITY" in title -> @everyone
    notified INTEGER DEFAULT 0,         -- 1 once announced (backfill inserts as 1)
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mde_downloads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id TEXT UNIQUE NOT NULL,      -- mde.tv video uuid, dedupe key
    series_tag TEXT,
    series_name TEXT,
    title TEXT,
    episode INTEGER,
    duration INTEGER,                   -- seconds
    thumbnail TEXT,
    r2_key TEXT,                        -- object key in R2 once downloaded
    size_bytes INTEGER,
    slug TEXT,                          -- /mde/watch/{slug}
    added_by TEXT,
    status TEXT DEFAULT 'pending',      -- pending | downloading | ready | failed: <reason>
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mde_auth (
    id INTEGER PRIMARY KEY CHECK (id = 1),   -- single row
    access_token TEXT,
    refresh_token TEXT,                       -- rotates every refresh; persist it
    updated_at TEXT
);

-- Member radio: songs submitted by anyone (text or any-platform URL), resolved
-- to YouTube by yt-dlp, audio stored in R2, played as a synced pseudo-live
-- station at /radio. status: pending -> ready | failed.
CREATE TABLE IF NOT EXISTS radio_tracks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    query TEXT NOT NULL,               -- what the member submitted, verbatim
    status TEXT NOT NULL DEFAULT 'pending',
    title TEXT,
    artist TEXT,
    source_url TEXT,                   -- resolved YouTube watch URL (dedupe key)
    audio_key TEXT,                    -- R2 object
    duration REAL,                     -- seconds (the station math needs it)
    position INTEGER,                   -- ordering within the Up Next block
    promoted_at TEXT,                   -- non-NULL = pinned to Up Next (plays first)
    aired_at TEXT,                      -- first time it went out; NULL = never played yet
    last_played_at TEXT,                -- every airing; drives least-recently-played rotation
    error TEXT,
    added_by TEXT,
    created_at TEXT NOT NULL
);

-- Station clock offset: vote-skips ADD the remaining seconds of the current
-- track, which advances the shared timeline for every listener at once.
-- The needle: which track is on air and when it started. Explicit position
-- (not clock-modulo-playlist) so adding, reordering, promoting or deleting a
-- track changes only what plays NEXT — it can't yank the song you're hearing.
CREATE TABLE IF NOT EXISTS radio_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    offset_seconds REAL NOT NULL DEFAULT 0,   -- legacy, unused
    current_track_id INTEGER,
    started_at REAL,                          -- epoch seconds
    cycle INTEGER NOT NULL DEFAULT 0,         -- bumped every advance; scopes skip votes
    updated_at TEXT
);

-- Skip votes for ONE airing of a track: (track, cycle) — cycle = which pass
-- through the playlist — so a vote can't carry over to the next time it plays.
CREATE TABLE IF NOT EXISTS radio_votes (
    user_id INTEGER NOT NULL,
    track_id INTEGER NOT NULL,
    cycle INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, track_id, cycle)
);

-- Who's tuned in right now (heartbeat from the player), so the vote threshold
-- can scale with the audience instead of being a fixed number.
CREATE TABLE IF NOT EXISTS radio_listeners (
    user_id INTEGER PRIMARY KEY,
    last_seen TEXT NOT NULL
);

-- Spotify OAuth: app-only (client-credentials) tokens get playlist metadata but
-- an EMPTY track list under Spotify's 2025 restrictions, so reading a playlist
-- needs a USER token. Only the long-lived refresh token is stored.
CREATE TABLE IF NOT EXISTS spotify_auth (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    refresh_token TEXT,
    state TEXT,                              -- CSRF nonce for the pending authorize
    updated_at TEXT
);

-- Current Plex per-server access token. Lives in the DB (not .env) because the
-- auto-refresher runs inside the container, which can't rewrite .env; .env's
-- PLEX_TOKEN is the seed/fallback.
CREATE TABLE IF NOT EXISTS plex_auth (
    id INTEGER PRIMARY KEY CHECK (id = 1),   -- single row
    token TEXT,
    updated_at TEXT
);

-- Shadow index of every episode ever seen in the mde.tv catalogue, so the hourly
-- refresh can tell what's NEW (to Discord-ping it once). NOT the browse UI — the
-- /mde tab still lists live from the API; this only drives new-episode pings.
CREATE TABLE IF NOT EXISTS mde_catalogue (
    video_id TEXT PRIMARY KEY,
    video_tag TEXT,                           -- /mde/{series_tag}/{video_tag} link
    series_tag TEXT,
    series_name TEXT,
    title TEXT,
    episode INTEGER,
    notified INTEGER DEFAULT 0,               -- 0 = new, not yet pinged
    first_seen TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bussy_members (
    user_id INTEGER PRIMARY KEY,             -- flagged once a valid card is entered
    created_at TEXT NOT NULL                 -- (no card data is ever stored)
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS invites (
    code TEXT PRIMARY KEY,
    used_by TEXT,                      -- username that consumed it
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reset_tokens (
    token_hash TEXT PRIMARY KEY,       -- sha256 of token; raw token only in the link
    user_id INTEGER NOT NULL,
    expires_at TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS connected_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    service TEXT NOT NULL,             -- 'substack'
    label TEXT NOT NULL,               -- e.g. "Sam's account"
    cookie TEXT NOT NULL,              -- session cookie value for the service
    handle TEXT,                       -- optional Substack username, enables public-profile discovery
    last_alert TEXT,                   -- when we last alerted about this account being stale
    last_sync TEXT,                    -- NULL until first (backfill) sync completes
    status TEXT,                       -- last sync result message
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS watchdog_alerts (
    source TEXT PRIMARY KEY,           -- 'substack' | 'patreon'
    alerted_at TEXT NOT NULL           -- last ingest-stall alert for this source
);

CREATE TABLE IF NOT EXISTS follows (
    user_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                -- 'pub' (article publication) | 'show' (podcast feed)
    name TEXT NOT NULL,
    PRIMARY KEY (user_id, kind, name)
);

CREATE TABLE IF NOT EXISTS listen_positions (
    user_id INTEGER NOT NULL,
    slug TEXT NOT NULL,                -- episode slug
    position REAL NOT NULL DEFAULT 0,  -- seconds into the episode
    duration REAL NOT NULL DEFAULT 0,
    done INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, slug)
);

CREATE TABLE IF NOT EXISTS hidden_items (
    user_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                -- 'article' | 'episode'
    ref TEXT NOT NULL,                 -- article/episode slug
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, kind, ref)   -- per-user "read it, hide it" in Your Stuff
);

CREATE TABLE IF NOT EXISTS tracked_publications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    base_url TEXT NOT NULL UNIQUE,     -- e.g. https://example.substack.com (one global mirror)
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS article_sources (
    article_id INTEGER NOT NULL,       -- content is deduped; this maps it to every
    label TEXT NOT NULL,               -- connected account that also has it (shown as badges)
    UNIQUE(article_id, label)
);

CREATE TABLE IF NOT EXISTS patreon_campaigns (
    id TEXT PRIMARY KEY,               -- Patreon campaign id
    name TEXT,
    backfilled_at TEXT NOT NULL        -- last full back-catalog sweep; swept again when
                                       -- stale so later access changes unlock old stubs
);

CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guid TEXT UNIQUE,                  -- RSS guid, dedupe key
    feed_name TEXT NOT NULL,           -- e.g. "Some Podcast (Substack)"
    title TEXT NOT NULL,
    description TEXT,
    audio_key TEXT NOT NULL,           -- object storage key
    audio_bytes INTEGER,
    audio_mime TEXT,
    duration TEXT,
    published_at TEXT,
    created_at TEXT NOT NULL,
    image_url TEXT,                    -- remote thumbnail URL from the RSS feed
    slug TEXT,                         -- pretty URL: /listen/{slug}
    paid_access INTEGER DEFAULT 0,     -- 1 = downloaded with FULL access (not a free preview)
    is_paid INTEGER DEFAULT 0,         -- 1 = the source post is paid-subscriber-only
    notified INTEGER DEFAULT 0         -- 1 once announced in a Discord digest
);

CREATE TABLE IF NOT EXISTS comment_threads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,                -- 'article' | 'episode'
    ref TEXT NOT NULL,                 -- slug
    anchor TEXT NOT NULL,              -- JSON: {text,prefix,suffix} | {t: seconds}
    created_by INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_threads_ref ON comment_threads(kind, ref);

CREATE TABLE IF NOT EXISTS comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_comments_thread ON comments(thread_id);

CREATE TABLE IF NOT EXISTS shout_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,          -- recipient
    comment_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    read_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_notif_user ON notifications(user_id, read_at);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _expired(iso_ts: str) -> bool:
    """True if an ISO timestamp is in the past. Compares parsed datetimes, not
    strings: isoformat() drops the fractional part when microsecond==0, so a
    lexicographic compare isn't chronological near second boundaries."""
    try:
        return datetime.fromisoformat(iso_ts) < datetime.now(timezone.utc)
    except (TypeError, ValueError):
        return True  # unparseable expiry -> treat as expired (fail safe)


def slugify(text: str) -> str:
    """'My Great Post!' -> 'my-great-post'. ASCII-ish, max 80 chars."""
    s = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    s = re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-").lower()
    return s[:80] or "untitled"


def _unique_slug(c, table: str, title: str) -> str:
    """Return a slug unique within `table`, appending -2, -3, ... on collision."""
    base = slugify(title)
    slug, n = base, 1
    while c.execute(f"SELECT 1 FROM {table} WHERE slug = ?", (slug,)).fetchone():
        n += 1
        slug = f"{base}-{n}"
    return slug


@contextmanager
def conn():
    with _lock:
        c = sqlite3.connect(config.DB_PATH)
        c.row_factory = sqlite3.Row
        try:
            yield c
            c.commit()
        finally:
            c.close()


def init():
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    with conn() as c:
        c.executescript(SCHEMA)
        # lightweight migrations for existing databases
        for table, col in [("articles", "added_by TEXT"),
                           ("articles", "cover_image TEXT"),
                           ("articles", "slug TEXT"),
                           ("articles", "is_paid INTEGER DEFAULT 0"),
                           ("articles", "is_locked INTEGER DEFAULT 0"),
                           ("articles", "hidden INTEGER DEFAULT 0"),
                           ("articles", "media_key TEXT"),
                           ("episodes", "image_url TEXT"),
                           ("episodes", "slug TEXT"),
                           ("episodes", "paid_access INTEGER DEFAULT 0"),
                           ("episodes", "is_paid INTEGER DEFAULT 0"),
                           ("connected_accounts", "last_alert TEXT"),
                           ("connected_accounts", "handle TEXT"),
                           ("connected_accounts", "subs_json TEXT"),
                           ("connected_accounts", "paid_json TEXT"),
                           ("radio_tracks", "position INTEGER"),
                           ("radio_tracks", "promoted_at TEXT"),
                           ("radio_tracks", "aired_at TEXT"),
                           ("radio_tracks", "last_played_at TEXT"),
                           ("radio_state", "current_track_id INTEGER"),
                           ("radio_state", "started_at REAL"),
                           ("radio_state", "cycle INTEGER NOT NULL DEFAULT 0"),
                           ("users", "session_gen INTEGER NOT NULL DEFAULT 0"),
                           ("invites", "created_by TEXT")]:
            try:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise   # a lock/disk error is not "already migrated"
        # `notified` is special: when first added, mark all existing rows as
        # already-notified so we don't blast the entire backlog into Discord.
        for table in ("articles", "episodes"):
            try:
                c.execute(f"ALTER TABLE {table} ADD COLUMN notified INTEGER DEFAULT 0")
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise
            else:
                c.execute(f"UPDATE {table} SET notified = 1")   # once, on add
        try:
            c.execute(
                "INSERT INTO connected_accounts (user_id, service, label, cookie, last_sync, status, created_at) "
                "SELECT user_id, 'substack', label, cookie, last_sync, status, created_at FROM substack_accounts"
            )
            c.execute("DROP TABLE substack_accounts")
        except sqlite3.OperationalError:
            pass  # old table doesn't exist
        # drop accounts for services we no longer support (e.g. the removed gumroad);
        # anything in the current SERVICES list (substack, patreon, ...) is kept.
        ph = ",".join("?" * len(SERVICES))
        c.execute(f"DELETE FROM connected_accounts WHERE service NOT IN ({ph})", SERVICES)
        # backfill slugs for rows created before slugs existed
        for table in ("articles", "episodes"):
            for row in c.execute(f"SELECT id, title FROM {table} WHERE slug IS NULL").fetchall():
                c.execute(f"UPDATE {table} SET slug = ? WHERE id = ?",
                          (_unique_slug(c, table, row["title"]), row["id"]))
        # Up Next became the single queue new songs join (was: a separate
        # "recently added" block). Anything ready that never aired belongs in
        # the queue; runs once, since it only touches rows with no promoted_at.
        c.execute("UPDATE radio_tracks SET promoted_at = created_at "
                  "WHERE status='ready' AND aired_at IS NULL AND promoted_at IS NULL")
        # Merge case-variant publication/show names: Substack pubs occasionally
        # re-capitalize themselves, and per-post name stamping then splits one
        # source into two filter chips (e.g. GrimDarkEnlightenment vs
        # GrimdarkEnlightenment, Aug 2026). Each case-insensitive group merges
        # to the spelling of its newest item; follows come along (OR IGNORE:
        # a user following both variants keeps one).
        for table, col, kind in (("articles", "publication", "pub"),
                                 ("episodes", "feed_name", "show")):
            dupes = c.execute(
                f"SELECT LOWER({col}) lo FROM {table} GROUP BY lo "
                f"HAVING COUNT(DISTINCT {col}) > 1").fetchall()
            for d in dupes:
                canon = c.execute(
                    f"SELECT {col} FROM {table} WHERE LOWER({col}) = ? "
                    "ORDER BY published_at DESC LIMIT 1", (d["lo"],)).fetchone()[0]
                c.execute(f"UPDATE {table} SET {col} = ? WHERE LOWER({col}) = ? AND {col} <> ?",
                          (canon, d["lo"], canon))
                c.execute("UPDATE OR IGNORE follows SET name = ? "
                          "WHERE kind = ? AND LOWER(name) = ? AND name <> ?",
                          (canon, kind, d["lo"], canon))
        # normalize legacy RFC-822 episode dates ("Wed, 04 Jun ...") to ISO so
        # date sorting works; new inserts are normalized at ingest
        from email.utils import parsedate_to_datetime
        for row in c.execute(
                "SELECT id, published_at FROM episodes WHERE published_at LIKE '%,%'").fetchall():
            try:
                iso = parsedate_to_datetime(row["published_at"]).isoformat()
            except (TypeError, ValueError):
                continue
            c.execute("UPDATE episodes SET published_at = ? WHERE id = ?", (iso, row["id"]))
        # seed article_sources from each article's original contributor
        c.execute("INSERT OR IGNORE INTO article_sources (article_id, label) "
                  "SELECT id, added_by FROM articles WHERE added_by IS NOT NULL AND added_by != ''")
        # seed the default YouTube channels (handles, no @) — members add more in UI
        for handle in config.YOUTUBE_DEFAULT_CHANNELS:
            c.execute("INSERT OR IGNORE INTO youtube_channels (handle, added_by, created_at) "
                      "VALUES (?, 'system', ?)", (handle, now_iso()))
        # indexes for the hot paths: slug lookups on every /read, /listen, /audio
        # hit; the paginated index sorts by COALESCE(published_at, created_at).
        # slug is app-unique (not a UNIQUE column), so index it explicitly.
        for stmt in (
            "CREATE INDEX IF NOT EXISTS idx_articles_slug ON articles(slug)",
            "CREATE INDEX IF NOT EXISTS idx_episodes_slug ON episodes(slug)",
            "CREATE INDEX IF NOT EXISTS idx_articles_order ON articles(COALESCE(published_at, created_at) DESC)",
            "CREATE INDEX IF NOT EXISTS idx_episodes_order ON episodes(COALESCE(published_at, created_at) DESC)",
        ):  # message_id/guid are already UNIQUE (auto-indexed); listen_positions PK covers user_id
            try:
                c.execute(stmt)
            except sqlite3.OperationalError:
                pass  # column/table not present in an older shape; harmless


# ---------- articles ----------

def publication_has_articles(publication: str) -> bool:
    with conn() as c:
        return c.execute("SELECT 1 FROM articles WHERE publication = ? LIMIT 1",
                         (publication,)).fetchone() is not None


def article_exists(message_id: str) -> bool:
    with conn() as c:
        r = c.execute("SELECT 1 FROM articles WHERE message_id = ?", (message_id,)).fetchone()
        return r is not None


def delete_article_by_message_id(message_id: str) -> None:
    with conn() as c:
        row = c.execute("SELECT id FROM articles WHERE message_id = ?", (message_id,)).fetchone()
        if row:
            c.execute("DELETE FROM article_sources WHERE article_id = ?", (row["id"],))
            c.execute("DELETE FROM articles WHERE id = ?", (row["id"],))


def _norm_url(u: str | None) -> str | None:
    """host + path, no scheme/query/fragment/trailing slash — utm params and
    http/https differences must not defeat dedupe."""
    if not u:
        return None
    from urllib.parse import urlparse
    p = urlparse(u)
    return f"{p.netloc.lower()}{p.path.rstrip('/')}" or None


def find_article_match(original_url: str | None = None, publication: str | None = None,
                       title: str | None = None):
    """Find an already-mirrored article that is the SAME POST arriving from a
    different source (email vs cookie sync vs orphan sync), which therefore has
    a different message_id. Match by canonical URL first, then (pub, title)."""
    with conn() as c:
        target = _norm_url(original_url)
        if target:
            seg = target.rsplit("/", 1)[-1]
            if seg:
                for r in c.execute(
                        "SELECT * FROM articles WHERE original_url LIKE ?",
                        (f"%/{seg}%",)).fetchall():
                    if _norm_url(r["original_url"]) == target:
                        return r
        if publication and title:
            # Title fallback ONLY matches rows that aren't already canonical
            # substack posts. Canonical rows dedupe strictly by post id —
            # otherwise a pub's recurring titles ("Open Thread", "Weekly
            # Roundup") would absorb a genuinely NEW post into an old one.
            return c.execute(
                "SELECT * FROM articles WHERE lower(publication) = lower(?) "
                "AND lower(title) = lower(?) AND message_id NOT LIKE 'substack:%' "
                "LIMIT 1",
                (publication, title)).fetchone()
    return None


def absorb_article(article_id: int, *, message_id=None, html=None, cover_image=None,
                   author=None, published_at=None, original_url=None, is_paid=None,
                   source_label=None, unlock=True) -> None:
    """Merge a duplicate sighting of an article into the existing row:
    fill in metadata the existing row is missing, upgrade the body when the new
    source has full access (html given -> also clears is_locked, UNLESS
    unlock=False), and adopt the canonical substack:{id} message_id so future
    syncs dedupe on the fast path.

    unlock=False is for sources that can't prove full access (email ingest: a
    Substack email to a free subscriber is itself a truncated preview). Such a
    source may fill an EMPTY/stub body but must not clear is_locked on a paid
    preview — otherwise refresh_locked (which only revisits is_locked=1 rows)
    would never replace it with the real full body from a paying cookie."""
    with conn() as c:
        row = c.execute("SELECT * FROM articles WHERE id = ?", (article_id,)).fetchone()
        if not row:
            return
        updates, args = [], []

        def fill(col, val):
            if val and not row[col]:
                updates.append(f"{col} = ?"); args.append(val)

        if (message_id and message_id.startswith("substack:")
                and not (row["message_id"] or "").startswith("substack:")):
            updates.append("message_id = ?"); args.append(message_id)
        if html:
            updates.append("html = ?"); args.append(html)
            # only declare the post unlocked when the source proves full access;
            # a not-unlock source that fills a body leaves is_locked as it was
            if unlock:
                updates.append("is_locked = 0")
        fill("cover_image", cover_image)
        fill("author", author)
        fill("published_at", published_at)
        fill("original_url", original_url)
        if is_paid is not None and not row["is_paid"]:
            updates.append("is_paid = ?"); args.append(1 if is_paid else 0)
        if updates:
            args.append(article_id)
            c.execute(f"UPDATE articles SET {', '.join(updates)} WHERE id = ?", args)
    if source_label:
        add_article_source(article_id, source_label)


def get_article_by_message_id(message_id: str):
    with conn() as c:
        return c.execute("SELECT * FROM articles WHERE message_id = ?", (message_id,)).fetchone()


def add_article_source(article_id: int, label: str) -> None:
    """Credit a connected account as also having this (deduped) article."""
    if not label:
        return
    with conn() as c:
        c.execute("INSERT OR IGNORE INTO article_sources (article_id, label) VALUES (?,?)",
                  (article_id, label))


def list_article_sources(article_id: int) -> list[str]:
    with conn() as c:
        return [r["label"] for r in c.execute(
            "SELECT label FROM article_sources WHERE article_id = ? ORDER BY label",
            (article_id,)).fetchall()]


def upgrade_article_body(article_id: int, html: str, added_by: str) -> None:
    """A paying account unlocked a post we previously stored as a preview."""
    with conn() as c:
        c.execute("UPDATE articles SET html = ?, is_locked = 0, added_by = ? WHERE id = ?",
                  (html, added_by, article_id))


def list_locked_articles(publication: str | None = None, limit: int = 5000):
    """Locked previews (is_locked=1), optionally scoped to one publication.
    Used by the periodic paid-content refresh to find posts worth re-fetching."""
    with conn() as c:
        if publication is not None:
            return c.execute(
                "SELECT id, message_id, title FROM articles "
                "WHERE is_locked = 1 AND publication = ? LIMIT ?",
                (publication, limit)).fetchall()
        return c.execute(
            "SELECT id, message_id, title, publication FROM articles "
            "WHERE is_locked = 1 LIMIT ?", (limit,)).fetchall()


def insert_article(message_id, publication, title, author, original_url, html,
                   published_at, added_by=None, cover_image=None, is_paid=0, is_locked=0,
                   notified=0, media_key=None) -> int:
    with conn() as c:
        if c.execute("SELECT 1 FROM articles WHERE message_id = ?", (message_id,)).fetchone():
            return 0
        cur = c.execute(
            """INSERT OR IGNORE INTO articles
               (message_id, publication, title, author, original_url, html, published_at,
                created_at, added_by, cover_image, slug, is_paid, is_locked, notified, media_key)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (message_id, publication, title, author, original_url, html, published_at,
             now_iso(), added_by, cover_image, _unique_slug(c, "articles", title),
             1 if is_paid else 0, 1 if is_locked else 0, 1 if notified else 0, media_key),
        )
        return cur.lastrowid or 0


def set_article_publication(article_id: int, publication: str) -> None:
    """Re-home an article whose publication was stored under a fallback name.
    Also rewrites author, so only call where author mirrors the publication
    (the Patreon ingester stores author = campaign name)."""
    with conn() as c:
        c.execute("UPDATE articles SET publication = ?, author = ? WHERE id = ?",
                  (publication, publication, article_id))


def set_article_media(article_id: int, media_key: str) -> None:
    with conn() as c:
        c.execute("UPDATE articles SET media_key = ? WHERE id = ?", (media_key, article_id))


_ARTICLE_COLS = (
    "id, publication, title, author, original_url, published_at, created_at, "
    "added_by, cover_image, slug, is_paid, is_locked, hidden, "
    "(SELECT GROUP_CONCAT(label, ',') FROM article_sources s WHERE s.article_id = articles.id) AS sources"
)


def _article_where(publication, publications, q, include_hidden):
    """Shared filter for list_articles / count_articles. Returns (sql, args), or
    None when the filter can match nothing (empty publications list)."""
    where, args = [], []
    if not include_hidden:
        where.append("hidden = 0")
    if publication:
        where.append("publication = ?"); args.append(publication)
    if publications is not None:
        if not publications:
            return None
        where.append(f"publication IN ({','.join('?' * len(publications))})")
        args += list(publications)
    if q:
        where.append("(title LIKE ? OR publication LIKE ? OR author LIKE ?)")
        args += [f"%{q}%", f"%{q}%", f"%{q}%"]
    return (" WHERE " + " AND ".join(where)) if where else "", args


def list_articles(limit=1000, publication=None, publications=None, q=None,
                  sort="new", include_hidden=False, offset=0):
    w = _article_where(publication, publications, q, include_hidden)
    if w is None:
        return []
    wsql, args = w
    order = "ASC" if sort == "old" else "DESC"
    args += [limit, offset]
    with conn() as c:
        return c.execute(
            f"SELECT {_ARTICLE_COLS} FROM articles{wsql} "
            f"ORDER BY COALESCE(published_at, created_at) {order} LIMIT ? OFFSET ?", args).fetchall()


def count_articles(publication=None, publications=None, q=None, include_hidden=False) -> int:
    w = _article_where(publication, publications, q, include_hidden)
    if w is None:
        return 0
    wsql, args = w
    with conn() as c:
        return c.execute(f"SELECT COUNT(*) AS n FROM articles{wsql}", args).fetchone()["n"]


def set_article_hidden(article_id: int, hidden: bool) -> None:
    with conn() as c:
        c.execute("UPDATE articles SET hidden = ? WHERE id = ?", (1 if hidden else 0, article_id))


def count_hidden_articles() -> int:
    with conn() as c:
        return c.execute("SELECT COUNT(*) AS n FROM articles WHERE hidden = 1").fetchone()["n"]


def list_publications():
    """[{'publication', 'n', 'paid'}] — paid=1 (green chip) only when we genuinely
    have paid access: at least one fully-accessible paid post AND at least as many
    accessible paid posts as locked previews. This stops a single fluke-unlocked
    post (e.g. an author freebie) from flagging a whole publication as a paid sub
    we don't actually hold. Patreon publications are always paid (you pay Patreon
    to follow a creator). Paid pubs sort first, then by article count."""
    with conn() as c:
        return c.execute(
            "SELECT publication, COUNT(*) AS n, "
            "(MAX(CASE WHEN message_id LIKE 'patreon:%' THEN 1 ELSE 0 END) = 1 "
            " OR (SUM(CASE WHEN is_paid = 1 AND is_locked = 0 THEN 1 ELSE 0 END) > 0 "
            "     AND SUM(CASE WHEN is_paid = 1 AND is_locked = 0 THEN 1 ELSE 0 END) "
            "         >= SUM(CASE WHEN is_paid = 1 AND is_locked = 1 THEN 1 ELSE 0 END))) AS paid "
            "FROM articles WHERE hidden = 0 GROUP BY publication "
            "ORDER BY paid DESC, n DESC"
        ).fetchall()


def list_articles_with_html(limit=200):
    """Newest articles including full bodies — used to build the unified RSS feeds."""
    with conn() as c:
        return c.execute(
            "SELECT * FROM articles ORDER BY COALESCE(published_at, created_at) DESC LIMIT ?",
            (limit,),
        ).fetchall()


def get_article(article_id: int):
    with conn() as c:
        return c.execute("SELECT * FROM articles WHERE id = ?", (article_id,)).fetchone()


def get_article_by_slug(slug: str):
    with conn() as c:
        return c.execute("SELECT * FROM articles WHERE slug = ?", (slug,)).fetchone()


# ---------- episodes ----------

def episode_exists(guid: str) -> bool:
    with conn() as c:
        r = c.execute("SELECT 1 FROM episodes WHERE guid = ?", (guid,)).fetchone()
        return r is not None


def feed_has_episodes(feed_name: str) -> bool:
    """Whether we've ever stored an episode for this feed — used to make the
    FIRST poll of a new podcast feed a silent backfill (no Discord blast)."""
    with conn() as c:
        r = c.execute("SELECT 1 FROM episodes WHERE feed_name = ? LIMIT 1",
                      (feed_name,)).fetchone()
        return r is not None


def insert_episode(guid, feed_name, title, description, audio_key,
                   audio_bytes, audio_mime, duration, published_at, image_url=None,
                   paid_access=0, is_paid=0, notified=0) -> int:
    with conn() as c:
        if c.execute("SELECT 1 FROM episodes WHERE guid = ?", (guid,)).fetchone():
            return 0
        cur = c.execute(
            """INSERT OR IGNORE INTO episodes
               (guid, feed_name, title, description, audio_key, audio_bytes,
                audio_mime, duration, published_at, created_at, image_url, slug,
                paid_access, is_paid, notified)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (guid, feed_name, title, description, audio_key, audio_bytes,
             audio_mime, duration, published_at, now_iso(), image_url,
             _unique_slug(c, "episodes", title), 1 if paid_access else 0,
             1 if is_paid else 0, 1 if notified else 0),
        )
        return cur.lastrowid or 0


def get_episode_by_guid(guid: str):
    with conn() as c:
        return c.execute("SELECT * FROM episodes WHERE guid = ?", (guid,)).fetchone()


def list_unnotified_items() -> list[dict]:
    """Articles/episodes inserted as announce-worthy (notified=0) but not yet sent
    in a Discord digest. Drives a resilient digest: an interrupted sync leaves
    items unnotified and the next run sends them, so pings are never silently lost."""
    base = config.PUBLIC_BASE_URL
    items = []
    with conn() as c:
        for a in c.execute("SELECT id, slug, title, publication, original_url, published_at "
                           "FROM articles WHERE notified = 0").fetchall():
            items.append({"type": "article", "id": a["id"], "source": a["publication"],
                          "title": a["title"], "url": f"{base}/read/{a['slug']}",
                          "original_url": a["original_url"], "published_at": a["published_at"]})
        for e in c.execute("SELECT id, slug, title, feed_name, published_at "
                           "FROM episodes WHERE notified = 0").fetchall():
            items.append({"type": "episode", "id": e["id"], "source": e["feed_name"],
                          "title": e["title"], "url": f"{base}/listen/{e['slug']}",
                          "original_url": None, "published_at": e["published_at"]})
    return items


def mark_items_notified(items: list[dict]) -> None:
    art = [i["id"] for i in items if i.get("type") == "article"]
    eps = [i["id"] for i in items if i.get("type") == "episode"]
    with conn() as c:
        if art:
            c.execute(f"UPDATE articles SET notified = 1 WHERE id IN ({','.join('?' * len(art))})", art)
        if eps:
            c.execute(f"UPDATE episodes SET notified = 1 WHERE id IN ({','.join('?' * len(eps))})", eps)


def set_episode_paid(guid, is_paid) -> None:
    """Keep an existing episode's paid-show flag (green chip) current from the
    archive — cheap, no by-id fetch / no re-download. Does NOT touch paid_access
    (full-vs-preview audio), which only a paid-subscriber download can establish."""
    with conn() as c:
        c.execute("UPDATE episodes SET is_paid=? WHERE guid=?",
                  (1 if is_paid else 0, guid))


def upgrade_episode(guid, *, audio_key, audio_bytes, audio_mime,
                    duration, image_url=None, paid_access=1, is_paid=1) -> None:
    """Replace a stored episode's audio in place when a PAYING subscriber supplies
    the full version of a preview-only download. Keeps guid/slug so listening
    positions and links survive. Caller deletes the old R2 object if the key moved."""
    with conn() as c:
        c.execute(
            """UPDATE episodes SET audio_key=?, audio_bytes=?, audio_mime=?,
                 duration=?, image_url=COALESCE(?, image_url), paid_access=?, is_paid=?
               WHERE guid=?""",
            (audio_key, audio_bytes, audio_mime, duration, image_url,
             1 if paid_access else 0, 1 if is_paid else 0, guid))


def _episode_where(feed, feeds):
    """Shared filter for list_episodes / count_episodes. (sql, args) or None."""
    where, args = [], []
    if feed:
        where.append("feed_name = ?"); args.append(feed)
    if feeds is not None:
        if not feeds:
            return None
        where.append(f"feed_name IN ({','.join('?' * len(feeds))})")
        args += list(feeds)
    return (" WHERE " + " AND ".join(where)) if where else "", args


def list_episodes(limit=500, feed=None, feeds=None, sort="new", offset=0):
    w = _episode_where(feed, feeds)
    if w is None:
        return []
    wsql, args = w
    order = "ASC" if sort == "old" else "DESC"
    args += [limit, offset]
    with conn() as c:
        return c.execute(
            f"SELECT * FROM episodes{wsql} "
            f"ORDER BY COALESCE(published_at, created_at) {order} LIMIT ? OFFSET ?", args).fetchall()


def count_episodes(feed=None, feeds=None) -> int:
    w = _episode_where(feed, feeds)
    if w is None:
        return 0
    wsql, args = w
    with conn() as c:
        return c.execute(f"SELECT COUNT(*) AS n FROM episodes{wsql}", args).fetchone()["n"]


def rename_feed(old_name: str, new_name: str) -> int:
    """Consolidate episodes stored under different display names for the same show."""
    with conn() as c:
        return c.execute("UPDATE episodes SET feed_name = ? WHERE feed_name = ?",
                         (new_name, old_name)).rowcount


def list_episode_feeds():
    """[{'feed_name', 'n', 'paid'}], busiest first — podcast shows for the filter
    bar. paid=1 (green) when the show is PREDOMINANTLY paid (>= as many paid as free
    episodes), or it's a Patreon show (you pay Patreon to follow a creator)."""
    with conn() as c:
        return c.execute(
            "SELECT feed_name, COUNT(*) AS n, "
            "(MAX(CASE WHEN guid LIKE 'patreon:%' THEN 1 ELSE 0 END) = 1 "
            " OR (SUM(CASE WHEN is_paid = 1 THEN 1 ELSE 0 END) > 0 "
            "     AND SUM(CASE WHEN is_paid = 1 THEN 1 ELSE 0 END) "
            "         >= SUM(CASE WHEN is_paid = 0 THEN 1 ELSE 0 END))) AS paid "
            "FROM episodes GROUP BY feed_name ORDER BY n DESC"
        ).fetchall()


def get_episode(episode_id: int):
    with conn() as c:
        return c.execute("SELECT * FROM episodes WHERE id = ?", (episode_id,)).fetchone()


def get_episode_by_slug(slug: str):
    with conn() as c:
        return c.execute("SELECT * FROM episodes WHERE slug = ?", (slug,)).fetchone()


# ---------- users / invites / resets ----------

def user_count() -> int:
    with conn() as c:
        return c.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]


def get_user_by_name(username: str):
    with conn() as c:
        return c.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()


def get_user(user_id: int):
    with conn() as c:
        return c.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()


def list_users():
    with conn() as c:
        return c.execute("SELECT id, username, is_admin, created_at FROM users ORDER BY id").fetchall()


def create_user(username: str, password_hash: str, is_admin: bool = False) -> int:
    with conn() as c:
        cur = c.execute(
            "INSERT INTO users (username, password_hash, is_admin, created_at) VALUES (?,?,?,?)",
            (username, password_hash, int(is_admin), now_iso()),
        )
        return cur.lastrowid


def set_password(user_id: int, password_hash: str) -> None:
    # bumping session_gen invalidates every session issued before the change
    with conn() as c:
        c.execute("UPDATE users SET password_hash = ?, session_gen = session_gen + 1 "
                  "WHERE id = ?", (password_hash, user_id))


def create_invite(code: str, created_by: str | None = None) -> None:
    with conn() as c:
        c.execute("INSERT INTO invites (code, created_at, created_by) VALUES (?,?,?)",
                  (code, now_iso(), created_by))


def list_invites():
    with conn() as c:
        return c.execute("SELECT * FROM invites ORDER BY created_at DESC").fetchall()


def list_invites_by(username: str):
    with conn() as c:
        return c.execute("SELECT * FROM invites WHERE created_by = ? ORDER BY created_at DESC",
                         (username,)).fetchall()


class SignupError(Exception):
    """Signup failed for a user-presentable reason (message is safe to show)."""


def create_user_with_invite(username: str, password_hash: str, code: str) -> int:
    """Claim the invite and create the user in ONE transaction so neither a
    duplicate-username race (two signups, same name) nor a concurrent invite
    claim can burn an invite without producing an account or 500 on the UNIQUE
    constraint. Raises SignupError(message) on either failure; returns user_id."""
    with conn() as c:
        claimed = c.execute(
            "UPDATE invites SET used_by = ? WHERE code = ? AND used_by IS NULL",
            (username, code)).rowcount == 1
        if not claimed:
            raise SignupError("Invalid or already-used invite code.")
        try:
            cur = c.execute(
                "INSERT INTO users (username, password_hash, is_admin, created_at) "
                "VALUES (?,?,0,?)", (username, password_hash, now_iso()))
        except sqlite3.IntegrityError:
            # username taken (UNIQUE NOCASE) — roll the whole tx back so the
            # invite stays unclaimed and reusable
            raise SignupError("That username is taken.")
        return cur.lastrowid


def delete_invite(code: str) -> None:
    with conn() as c:
        c.execute("DELETE FROM invites WHERE code = ?", (code,))


def clear_invites(only_used: bool = False) -> int:
    """Delete invites; only the consumed ones when only_used=True. Returns count removed."""
    with conn() as c:
        sql = "DELETE FROM invites" + (" WHERE used_by IS NOT NULL" if only_used else "")
        return c.execute(sql).rowcount


def create_reset_token(token_hash: str, user_id: int, expires_at: str) -> None:
    with conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO reset_tokens (token_hash, user_id, expires_at, used) VALUES (?,?,?,0)",
            (token_hash, user_id, expires_at),
        )


def consume_reset_token(token_hash: str):
    """Mark a token used if valid and unexpired; return the user_id or None."""
    with conn() as c:
        row = c.execute(
            "SELECT user_id, expires_at, used FROM reset_tokens WHERE token_hash = ?",
            (token_hash,),
        ).fetchone()
        if not row or row["used"] or _expired(row["expires_at"]):
            return None
        c.execute("UPDATE reset_tokens SET used = 1 WHERE token_hash = ?", (token_hash,))
        return row["user_id"]


# ---------- connected accounts (substack) ----------

SERVICES = ("substack", "patreon")


def add_account(user_id: int, service: str, label: str, cookie: str, handle: str | None = None) -> int:
    """Connect an account, or RECONNECT one with the same (user, service, label):
    reconnecting replaces the cookie in place and keeps last_sync, so a fresh
    cookie for an account we already mirror only picks up new posts (no full
    re-backfill / no duplicate row), and clears the stale status + alert state."""
    with conn() as c:
        existing = c.execute(
            "SELECT id FROM connected_accounts WHERE user_id=? AND service=? AND label=?",
            (user_id, service, label)).fetchone()
        if existing:
            c.execute(
                "UPDATE connected_accounts SET cookie=?, handle=COALESCE(?, handle), "
                "status=NULL, last_alert=NULL WHERE id=?",
                (cookie, handle, existing["id"]))
            return existing["id"]
        cur = c.execute(
            "INSERT INTO connected_accounts (user_id, service, label, cookie, handle, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (user_id, service, label, cookie, handle, now_iso()),
        )
        return cur.lastrowid


def account_exists(user_id: int, service: str, label: str) -> bool:
    with conn() as c:
        return c.execute(
            "SELECT 1 FROM connected_accounts WHERE user_id=? AND service=? AND label=?",
            (user_id, service, label)).fetchone() is not None


def account_with_cookie(service: str, cookie: str):
    """The account already using this exact cookie (any member), or None — so we
    can reject connecting one login twice."""
    with conn() as c:
        return c.execute(
            "SELECT id, user_id, label FROM connected_accounts WHERE service=? AND cookie=?",
            (service, cookie)).fetchone()


def last_ingest_at(prefix: str) -> str | None:
    """created_at of the newest article/episode whose id starts with prefix."""
    with conn() as c:
        return c.execute(
            "SELECT MAX(t) FROM (SELECT MAX(created_at) t FROM articles WHERE message_id LIKE ? "
            "UNION ALL SELECT MAX(created_at) FROM episodes WHERE guid LIKE ?)",
            (prefix + "%", prefix + "%")).fetchone()[0]


def get_watchdog_alert(source: str) -> str | None:
    with conn() as c:
        r = c.execute("SELECT alerted_at FROM watchdog_alerts WHERE source = ?", (source,)).fetchone()
        return r[0] if r else None


def set_watchdog_alert(source: str, ts: str) -> None:
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO watchdog_alerts (source, alerted_at) VALUES (?, ?)",
                  (source, ts))


def clear_watchdog_alert(source: str) -> None:
    with conn() as c:
        c.execute("DELETE FROM watchdog_alerts WHERE source = ?", (source,))


def list_accounts(service: str | None = None, user_id: int | None = None):
    q = "SELECT * FROM connected_accounts WHERE 1=1"
    args = []
    if service is not None:
        q += " AND service = ?"; args.append(service)
    if user_id is not None:
        q += " AND user_id = ?"; args.append(user_id)
    with conn() as c:
        return c.execute(q + " ORDER BY id", args).fetchall()


def delete_account(account_id: int, user_id: int) -> bool:
    """Users can only delete their own accounts."""
    with conn() as c:
        cur = c.execute(
            "DELETE FROM connected_accounts WHERE id = ? AND user_id = ?",
            (account_id, user_id),
        )
        return cur.rowcount == 1


def add_radio_track(query: str, added_by: str) -> int:
    with conn() as c:
        cur = c.execute("INSERT INTO radio_tracks (query, added_by, created_at) VALUES (?,?,?)",
                        (query, added_by, now_iso()))
        return cur.lastrowid


def radio_pending() -> list:
    with conn() as c:
        return c.execute("SELECT * FROM radio_tracks WHERE status = 'pending' "
                         "ORDER BY id").fetchall()


def radio_norm(text: str, drop_brackets: bool = False) -> str:
    """Comparison key for song text. Normalization happens in PYTHON, never in
    SQL: Spotify separates artists with a NON-BREAKING space (U+00A0), which
    SQLite's LOWER/TRIM leave alone — so every multi-artist track slipped past
    the old SQL dedupe and re-downloaded on each playlist sync (rows 8 & 17,
    3 Aug 2026). NFKC folds those into plain spaces.
    drop_brackets also removes '(Official Video)' / '[Audio]' / '| Live'
    tails, which is what makes two YouTube titles for one song compare equal."""
    s = unicodedata.normalize("NFKC", text or "").lower()
    if drop_brackets:
        s = re.sub(r"[\(\[\{].*?[\)\]\}]", " ", s)
        s = s.split("|")[0]
    s = re.sub(r"[^\w\s]", " ", s, flags=re.UNICODE)
    return " ".join(s.split())


def _radio_all_text(column: str) -> list[str]:
    with conn() as c:
        return [r[0] for r in c.execute(
            f"SELECT {column} FROM radio_tracks WHERE {column} IS NOT NULL")]


def radio_query_exists(query: str) -> bool:
    """Any status counts: a failed playlist track must not re-queue forever."""
    norm = radio_norm(query)
    return any(radio_norm(q) == norm for q in _radio_all_text("query"))


def radio_title_exists(title: str, artist: str = "") -> bool:
    """True if this song is already on the station under some other title.
    YouTube gives the same song many titles ('X - Y', 'X - Y (Official Video)',
    'Y'), so compare bracket-stripped keys and treat containment as a match —
    with a length floor so short titles ('discard') can't swallow everything."""
    key = radio_norm(f"{artist} {title}" if artist else title, drop_brackets=True)
    bare = radio_norm(title, drop_brackets=True)
    if not bare:
        return False
    with conn() as c:
        rows = c.execute("SELECT title, artist FROM radio_tracks "
                         "WHERE status='ready' AND title IS NOT NULL").fetchall()
    for r in rows:
        other = radio_norm(r["title"], drop_brackets=True)
        other_full = radio_norm(f"{r['artist'] or ''} {r['title']}", drop_brackets=True)
        if not other:
            continue
        if other == bare or other_full == key:
            return True
        for a, b in ((bare, other), (key, other), (bare, other_full)):
            if len(a) >= 12 and len(b) >= 12 and (a in b or b in a):
                return True
    return False


def radio_set_queue_order(ids: list[int]) -> None:
    """Explicit Up Next order (from a drag). Only queued rows are touched, and
    any queued track the client didn't know about keeps its place at the end
    rather than colliding on a position."""
    with conn() as c:
        queued = [r["id"] for r in c.execute(
            f"SELECT id FROM radio_tracks WHERE promoted_at IS NOT NULL {_RADIO_ORDER}")]
        seen, ordered = set(), []
        for tid in ids:
            if tid in queued and tid not in seen:
                seen.add(tid)
                ordered.append(tid)
        ordered += [t for t in queued if t not in seen]
        for pos, tid in enumerate(ordered):
            c.execute("UPDATE radio_tracks SET position=? WHERE id=?", (pos, tid))


def radio_play_next(track_id: int) -> None:
    """Jump a track to the TOP of Up Next — it plays as soon as the current one
    finishes (promote appends at the bottom; this cuts the line)."""
    with conn() as c:
        row = c.execute("SELECT MIN(COALESCE(position, id)) m FROM radio_tracks "
                        "WHERE promoted_at IS NOT NULL AND id != ?", (track_id,)).fetchone()
        top = (row["m"] - 1) if row and row["m"] is not None else 0
        c.execute("UPDATE radio_tracks SET promoted_at=?, position=? WHERE id=?",
                  (now_iso(), top, track_id))


def radio_promote(track_id: int, on: bool) -> None:
    """Queue a track at the BOTTOM of Up Next (exactly where a new song lands),
    or drop it back into the shuffled rotation."""
    with conn() as c:
        if on:
            c.execute("UPDATE radio_tracks SET promoted_at=?, position=? WHERE id=?",
                      (now_iso(), _next_queue_position(c), track_id))
        else:
            c.execute("UPDATE radio_tracks SET promoted_at=NULL WHERE id=?", (track_id,))


def radio_source_exists(source_url: str) -> bool:
    with conn() as c:
        return c.execute("SELECT 1 FROM radio_tracks WHERE source_url = ? AND status = 'ready'",
                         (source_url,)).fetchone() is not None


def _next_queue_position(c) -> int:
    """Bottom of the Up Next queue. Uses COALESCE(position, id) because that's
    what the ordering uses — taking MAX(position) alone would return NULL for
    never-reordered rows and put the newcomer at the FRONT."""
    row = c.execute("SELECT MAX(COALESCE(position, id)) m FROM radio_tracks "
                    "WHERE promoted_at IS NOT NULL").fetchone()
    return (row["m"] + 1) if row and row["m"] is not None else 0


def radio_set_ready(track_id: int, *, title, artist, source_url, audio_key, duration) -> None:
    """A finished download joins the BOTTOM of the Up Next queue — a new song is
    guaranteed to play, then graduates into the shuffled rotation."""
    with conn() as c:
        c.execute("""UPDATE radio_tracks SET status='ready', title=?, artist=?,
                     source_url=?, audio_key=?, duration=?, error=NULL,
                     promoted_at=?, position=? WHERE id=?""",
                  (title, artist, source_url, audio_key, duration,
                   now_iso(), _next_queue_position(c), track_id))


def radio_set_failed(track_id: int, error: str) -> None:
    with conn() as c:
        c.execute("UPDATE radio_tracks SET status='failed', error=? WHERE id=?",
                  (error[:300], track_id))


_RADIO_ORDER = "ORDER BY COALESCE(position, id), id"   # NULL position = never reordered


def list_radio_tracks(status: str | None = "ready") -> list:
    with conn() as c:
        if status:
            return c.execute(f"SELECT * FROM radio_tracks WHERE status=? {_RADIO_ORDER}",
                             (status,)).fetchall()
        return c.execute(f"SELECT * FROM radio_tracks {_RADIO_ORDER}").fetchall()


def radio_move(track_id: int, direction: int) -> bool:
    """Move a QUEUED track one slot up (-1) or down (+1) within Up Next.
    Restricted to the queue: ranging over every ready track meant the neighbour
    could be a rotation track, so the swap did nothing visible. Positions are
    renumbered densely first so a NULL/duplicated position can't wedge it.
    Returns False at the ends (nothing to swap with)."""
    with conn() as c:
        rows = c.execute(f"SELECT id FROM radio_tracks WHERE status='ready' "
                         f"AND promoted_at IS NOT NULL {_RADIO_ORDER}").fetchall()
        ids = [r["id"] for r in rows]
        if track_id not in ids:
            return False
        i = ids.index(track_id)
        j = i + direction
        if not 0 <= j < len(ids):
            return False
        ids[i], ids[j] = ids[j], ids[i]
        for pos, tid in enumerate(ids):
            c.execute("UPDATE radio_tracks SET position=? WHERE id=?", (pos, tid))
        return True


def get_radio_track(track_id: int):
    with conn() as c:
        return c.execute("SELECT * FROM radio_tracks WHERE id=?", (track_id,)).fetchone()


def delete_radio_track(track_id: int) -> None:
    with conn() as c:
        c.execute("DELETE FROM radio_tracks WHERE id=?", (track_id,))


def radio_retry(track_id: int) -> None:
    with conn() as c:
        c.execute("UPDATE radio_tracks SET status='pending', error=NULL "
                  "WHERE id=? AND status='failed'", (track_id,))


def spotify_get_refresh_token() -> str | None:
    with conn() as c:
        row = c.execute("SELECT refresh_token FROM spotify_auth WHERE id = 1").fetchone()
        return row["refresh_token"] if row else None


def spotify_set_refresh_token(token: str) -> None:
    with conn() as c:
        c.execute("""INSERT INTO spotify_auth (id, refresh_token, updated_at)
                     VALUES (1, ?, ?)
                     ON CONFLICT(id) DO UPDATE SET refresh_token = excluded.refresh_token,
                                                   updated_at = excluded.updated_at""",
                  (token, now_iso()))


def spotify_set_state(state: str) -> None:
    with conn() as c:
        c.execute("""INSERT INTO spotify_auth (id, state, updated_at) VALUES (1, ?, ?)
                     ON CONFLICT(id) DO UPDATE SET state = excluded.state,
                                                   updated_at = excluded.updated_at""",
                  (state, now_iso()))


def spotify_take_state() -> str | None:
    """Read and clear the pending CSRF nonce (single use)."""
    with conn() as c:
        row = c.execute("SELECT state FROM spotify_auth WHERE id = 1").fetchone()
        c.execute("UPDATE spotify_auth SET state = NULL WHERE id = 1")
        return row["state"] if row else None


def radio_get_state() -> dict:
    with conn() as c:
        row = c.execute("SELECT current_track_id, started_at, cycle "
                        "FROM radio_state WHERE id = 1").fetchone()
    return ({"track_id": row["current_track_id"], "started_at": row["started_at"],
             "cycle": row["cycle"] or 0} if row
            else {"track_id": None, "started_at": None, "cycle": 0})


def radio_set_state(track_id: int, started_at: float, cycle: int) -> None:
    with conn() as c:
        c.execute("""INSERT INTO radio_state (id, current_track_id, started_at, cycle, updated_at)
                     VALUES (1, ?, ?, ?, ?)
                     ON CONFLICT(id) DO UPDATE SET
                       current_track_id = excluded.current_track_id,
                       started_at = excluded.started_at,
                       cycle = excluded.cycle,
                       updated_at = excluded.updated_at""",
                  (track_id, started_at, cycle, now_iso()))


def radio_mark_aired(track_id: int) -> None:
    """First airing graduates a track out of 'Recently added' and consumes its
    Up Next pin (an up-next queue is spent once it plays)."""
    with conn() as c:
        now = now_iso()
        c.execute("UPDATE radio_tracks SET aired_at = COALESCE(aired_at, ?), "
                  "last_played_at = ?, promoted_at = NULL WHERE id = ?",
                  (now, now, track_id))


def radio_touch_listener(user_id: int) -> None:
    with conn() as c:
        c.execute("""INSERT INTO radio_listeners (user_id, last_seen) VALUES (?, ?)
                     ON CONFLICT(user_id) DO UPDATE SET last_seen = excluded.last_seen""",
                  (user_id, now_iso()))


def radio_listener_names(within_seconds: int = 120) -> list[str]:
    """Who is tuned in right now (heartbeat within the window)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=within_seconds)).isoformat()
    with conn() as c:
        return [r["username"] for r in c.execute(
            "SELECT u.username FROM radio_listeners l JOIN users u ON u.id = l.user_id "
            "WHERE l.last_seen > ? ORDER BY LOWER(u.username)", (cutoff,)).fetchall()]


def radio_listener_count(within_seconds: int = 120) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=within_seconds)).isoformat()
    with conn() as c:
        return c.execute("SELECT COUNT(*) n FROM radio_listeners WHERE last_seen > ?",
                         (cutoff,)).fetchone()["n"]


def radio_vote(user_id: int, track_id: int, cycle: int) -> int:
    """Record one listener's skip vote for this airing; returns the vote count."""
    with conn() as c:
        c.execute("INSERT OR IGNORE INTO radio_votes (user_id, track_id, cycle, created_at) "
                  "VALUES (?,?,?,?)", (user_id, track_id, cycle, now_iso()))
        # votes for airings that never reached the threshold would otherwise
        # accumulate forever (clearing only happens on a passed skip)
        c.execute("DELETE FROM radio_votes WHERE created_at < ?",
                  ((datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),))
        return c.execute("SELECT COUNT(*) n FROM radio_votes WHERE track_id=? AND cycle=?",
                         (track_id, cycle)).fetchone()["n"]


def radio_vote_count(track_id: int, cycle: int) -> int:
    with conn() as c:
        return c.execute("SELECT COUNT(*) n FROM radio_votes WHERE track_id=? AND cycle=?",
                         (track_id, cycle)).fetchone()["n"]


def radio_voted(user_id: int, track_id: int, cycle: int) -> bool:
    with conn() as c:
        return c.execute("SELECT 1 FROM radio_votes WHERE user_id=? AND track_id=? AND cycle=?",
                         (user_id, track_id, cycle)).fetchone() is not None


def radio_clear_votes(track_id: int, cycle: int) -> None:
    with conn() as c:
        c.execute("DELETE FROM radio_votes WHERE track_id=? AND cycle=?", (track_id, cycle))
        # keep the table from growing forever
        c.execute("DELETE FROM radio_votes WHERE created_at < ?",
                  ((datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),))


def get_plex_token() -> str | None:
    with conn() as c:
        row = c.execute("SELECT token FROM plex_auth WHERE id = 1").fetchone()
        return row["token"] if row else None


def set_plex_token(token: str) -> None:
    with conn() as c:
        c.execute("""INSERT INTO plex_auth (id, token, updated_at) VALUES (1, ?, ?)
                     ON CONFLICT(id) DO UPDATE SET token = excluded.token,
                                                   updated_at = excluded.updated_at""",
                  (token, now_iso()))


def patreon_campaign_needs_backfill(campaign_id: str, max_age_days: int) -> bool:
    """True until the campaign's back catalog has been swept, and again once the
    sweep is older than max_age_days (so access changes unlock old stubs)."""
    with conn() as c:
        row = c.execute("SELECT backfilled_at FROM patreon_campaigns WHERE id = ?",
                        (campaign_id,)).fetchone()
    if not row:
        return True
    try:
        done = datetime.fromisoformat(row["backfilled_at"])
    except (ValueError, TypeError):
        return True
    return datetime.now(timezone.utc) - done > timedelta(days=max_age_days)


def mark_patreon_campaign_backfilled(campaign_id: str, name: str | None) -> None:
    with conn() as c:
        c.execute("""INSERT INTO patreon_campaigns (id, name, backfilled_at)
                     VALUES (?, ?, ?)
                     ON CONFLICT(id) DO UPDATE SET name = excluded.name,
                                                   backfilled_at = excluded.backfilled_at""",
                  (campaign_id, name, now_iso()))


def toggle_follow(user_id: int, kind: str, name: str) -> bool:
    """Follow/unfollow a source. Returns True if now following."""
    assert kind in ("pub", "show")
    with conn() as c:
        cur = c.execute("DELETE FROM follows WHERE user_id=? AND kind=? AND name=?",
                        (user_id, kind, name))
        if cur.rowcount:
            return False
        c.execute("INSERT INTO follows (user_id, kind, name) VALUES (?,?,?)",
                  (user_id, kind, name))
        return True


def list_follows(user_id: int, kind: str | None = None) -> list[str]:
    q, args = "SELECT kind, name FROM follows WHERE user_id = ?", [user_id]
    if kind:
        q += " AND kind = ?"; args.append(kind)
    with conn() as c:
        return [r["name"] for r in c.execute(q + " ORDER BY name", args).fetchall()]


def set_hidden_item(user_id: int, kind: str, ref: str, hidden: bool) -> None:
    """Per-user hide/unhide of an article or episode (by slug) in Your Stuff.
    Independent of the global articles.hidden flag used on the Articles tab."""
    assert kind in ("article", "episode")
    with conn() as c:
        if hidden:
            c.execute("INSERT OR IGNORE INTO hidden_items (user_id, kind, ref, created_at) "
                      "VALUES (?,?,?,?)", (user_id, kind, ref, now_iso()))
        else:
            c.execute("DELETE FROM hidden_items WHERE user_id=? AND kind=? AND ref=?",
                      (user_id, kind, ref))


def list_hidden_refs(user_id: int, kind: str) -> set[str]:
    with conn() as c:
        return {r["ref"] for r in c.execute(
            "SELECT ref FROM hidden_items WHERE user_id=? AND kind=?",
            (user_id, kind)).fetchall()}


def upsert_listen_position(user_id: int, slug: str, position: float,
                           duration: float, done: bool, override: bool = False) -> None:
    """Store a listening position. By default the stored position is MONOTONIC
    (never regressed) so a stale still-open tab that beacons an old position on
    blur can't rewind progress made on another device. override=True (a deliberate
    scrub-back / restart) or done (mark-played, position 0) sets the exact value."""
    with conn() as c:
        c.execute(
            """INSERT INTO listen_positions (user_id, slug, position, duration, done, updated_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(user_id, slug) DO UPDATE SET
                 position = CASE WHEN ? OR excluded.done = 1 THEN excluded.position
                                 ELSE MAX(listen_positions.position, excluded.position) END,
                 duration = MAX(listen_positions.duration, excluded.duration),
                 done = excluded.done, updated_at = excluded.updated_at""",
            (user_id, slug, max(0.0, float(position)), max(0.0, float(duration)),
             1 if done else 0, now_iso(), 1 if override else 0))


def get_listen_positions(user_id: int) -> dict:
    """{slug: {position, duration, done}} for every episode this user touched."""
    with conn() as c:
        return {r["slug"]: {"position": r["position"], "duration": r["duration"],
                            "done": bool(r["done"])}
                for r in c.execute(
                    "SELECT slug, position, duration, done FROM listen_positions "
                    "WHERE user_id = ?", (user_id,)).fetchall()}


def add_tracked_publication(user_id: int, name: str, base_url: str) -> int:
    """Track a publication by URL; returns 0 if the URL is already tracked by anyone."""
    with conn() as c:
        cur = c.execute(
            "INSERT OR IGNORE INTO tracked_publications (user_id, name, base_url, created_at) "
            "VALUES (?,?,?,?)", (user_id, name, base_url, now_iso()))
        return cur.lastrowid if cur.rowcount else 0


def list_tracked_publications(user_id: int | None = None):
    q, args = "SELECT * FROM tracked_publications", []
    if user_id is not None:
        q += " WHERE user_id = ?"; args.append(user_id)
    with conn() as c:
        return c.execute(q + " ORDER BY id", args).fetchall()


def delete_tracked_publication(pub_id: int, user_id: int) -> bool:
    with conn() as c:
        cur = c.execute("DELETE FROM tracked_publications WHERE id = ? AND user_id = ?",
                        (pub_id, user_id))
        return cur.rowcount == 1


def set_account_alert(account_id: int, ts: str) -> None:
    with conn() as c:
        c.execute("UPDATE connected_accounts SET last_alert = ? WHERE id = ?", (ts, account_id))


def set_account_handle(account_id: int, handle: str) -> None:
    with conn() as c:
        c.execute("UPDATE connected_accounts SET handle = ? WHERE id = ?", (handle, account_id))


def set_account_subs(account_id: int, subs: list[dict]) -> None:
    """Persist an account's subscription snapshot [{name, paid}], deduped by name,
    so /status can show who they follow / pay for without a live Substack call."""
    dedup = {}
    for s in subs:
        name = (s.get("name") or "").strip()
        if name:
            dedup[name] = dedup.get(name, False) or bool(s.get("paid"))
    payload = json.dumps([{"name": n, "paid": p} for n, p in sorted(dedup.items())])
    with conn() as c:
        c.execute("UPDATE connected_accounts SET subs_json = ? WHERE id = ?",
                  (payload, account_id))


def paid_publication_probes(per_pub: int = 8) -> dict[str, list[str]]:
    """Candidate paid post ids per publication for testing real paid access.
    Returns {publication: [substack:{id}, ...]} newest-first. Several candidates
    because our stored is_paid can be stale (a post can be un-paywalled later), so
    the caller must confirm a candidate is CURRENTLY only_paid before trusting it.
    Article_sources is NOT usable for "who pays" (posts dedupe across members, so
    a co-subscriber of an unlocked post is not the payer) — access is tested."""
    with conn() as c:
        rows = c.execute(
            "SELECT publication, message_id FROM articles "
            "WHERE is_paid = 1 AND message_id LIKE 'substack:%' "
            "AND publication IS NOT NULL ORDER BY publication, id DESC").fetchall()
    out: dict[str, list[str]] = {}
    for r in rows:
        lst = out.setdefault(r["publication"], [])
        if len(lst) < per_pub:
            lst.append(r["message_id"])
    return out


def set_account_paid_verified(account_id: int, names: list[str]) -> None:
    """Persist the publications an account was CONFIRMED to pay for (it could read
    a paywalled post). Authoritative source for the /status 'pays for' list."""
    with conn() as c:
        c.execute("UPDATE connected_accounts SET paid_json = ? WHERE id = ?",
                  (json.dumps(sorted(set(names))), account_id))


def update_account(account_id: int, last_sync: str | None, status: str) -> None:
    with conn() as c:
        if last_sync:
            c.execute("UPDATE connected_accounts SET last_sync = ?, status = ? WHERE id = ?",
                      (last_sync, status, account_id))
        else:
            c.execute("UPDATE connected_accounts SET status = ? WHERE id = ?", (status, account_id))


# ---------- NYT articles (server-side browser pull) ----------

_NYT_COLS = ("id, original_url, canonical_url, title, author, section, kind, "
             "published_at, created_at, cover_image, slug, added_by, status")


def insert_nyt_pending(original_url: str, added_by: str) -> tuple[int, bool]:
    """Insert a 'pulling' stub for a pasted URL. Returns (id, created).

    If the URL was already pulled, returns the existing row's id and False so the
    caller can point the member at it instead of duplicating the fetch.
    """
    with conn() as c:
        row = c.execute("SELECT id FROM nyt_articles WHERE original_url = ?",
                        (original_url,)).fetchone()
        if row:
            return row["id"], False
        cur = c.execute(
            "INSERT INTO nyt_articles (original_url, title, added_by, status, created_at) "
            "VALUES (?, ?, ?, 'pulling', ?)",
            (original_url, original_url, added_by, now_iso()))
        return cur.lastrowid, True


def list_nyt_pending() -> list:
    with conn() as c:
        return c.execute(
            "SELECT id, original_url FROM nyt_articles WHERE status = 'pulling' "
            "ORDER BY created_at ASC").fetchall()


def finish_nyt_article(row_id: int, *, canonical_url: str, title: str, author: str,
                       section: str, kind: str, html: str, published_at: str,
                       cover_image: str) -> None:
    """Fill a pulled article's body + metadata and mark it ready."""
    with conn() as c:
        c.execute(
            "UPDATE nyt_articles SET canonical_url = ?, title = ?, author = ?, "
            "section = ?, kind = ?, html = ?, published_at = ?, cover_image = ?, "
            "slug = ?, status = 'ready' WHERE id = ?",
            (canonical_url, title, author, section, kind, html, published_at,
             cover_image, _unique_slug(c, "nyt_articles", title or "nyt"), row_id))


def set_nyt_status(row_id: int, status: str) -> None:
    with conn() as c:
        c.execute("UPDATE nyt_articles SET status = ? WHERE id = ?", (status, row_id))


def list_nyt_articles(limit: int = 10, offset: int = 0, sort: str = "new") -> list:
    order = "ASC" if sort == "old" else "DESC"
    with conn() as c:
        return c.execute(
            f"SELECT {_NYT_COLS} FROM nyt_articles WHERE status = 'ready' "
            f"ORDER BY COALESCE(published_at, created_at) {order} LIMIT ? OFFSET ?",
            (limit, offset)).fetchall()


def count_nyt_articles() -> int:
    with conn() as c:
        return c.execute(
            "SELECT COUNT(*) AS n FROM nyt_articles WHERE status = 'ready'").fetchone()["n"]


def get_nyt_article_by_slug(slug: str):
    with conn() as c:
        return c.execute("SELECT * FROM nyt_articles WHERE slug = ?", (slug,)).fetchone()


def nyt_status_counts() -> dict:
    """Pull-health snapshot for /status: counts by state + last successful pull."""
    with conn() as c:
        row = c.execute(
            "SELECT "
            "SUM(status='ready') AS ready, "
            "SUM(status='pulling') AS pulling, "
            "SUM(status LIKE 'failed:%') AS failed, "
            "MAX(CASE WHEN status='ready' THEN created_at END) AS last_pull "
            "FROM nyt_articles").fetchone()
        return {"ready": row["ready"] or 0, "pulling": row["pulling"] or 0,
                "failed": row["failed"] or 0, "last_pull": row["last_pull"]}


def recent_nyt_failures(limit: int = 5) -> list:
    """Recent non-ready rows (pulling / failed) to surface state on the page."""
    with conn() as c:
        return c.execute(
            "SELECT id, original_url, status, created_at FROM nyt_articles "
            "WHERE status != 'ready' ORDER BY created_at DESC LIMIT ?",
            (limit,)).fetchall()


# ---------- YouTube (channel upload notifications) ----------

def list_youtube_channels() -> list:
    with conn() as c:
        return c.execute(
            "SELECT id, handle, channel_id, name, added_by, last_sync "
            "FROM youtube_channels ORDER BY LOWER(COALESCE(name, handle))").fetchall()


def add_youtube_channel(handle: str, added_by: str) -> tuple[int, bool]:
    """Add a channel by @handle (no @). Returns (id, created); created=False if it
    already existed."""
    with conn() as c:
        row = c.execute("SELECT id FROM youtube_channels WHERE handle = ? COLLATE NOCASE",
                        (handle,)).fetchone()
        if row:
            return row["id"], False
        cur = c.execute(
            "INSERT INTO youtube_channels (handle, added_by, created_at) VALUES (?, ?, ?)",
            (handle, added_by, now_iso()))
        return cur.lastrowid, True


def set_youtube_channel_meta(channel_row_id: int, channel_id: str, name: str) -> None:
    with conn() as c:
        c.execute("UPDATE youtube_channels SET channel_id = ?, name = ? WHERE id = ?",
                  (channel_id, name, channel_row_id))


def set_youtube_channel_sync(channel_row_id: int, ts: str) -> None:
    with conn() as c:
        c.execute("UPDATE youtube_channels SET last_sync = ? WHERE id = ?",
                  (ts, channel_row_id))


def remove_youtube_channel(channel_row_id: int) -> None:
    with conn() as c:
        c.execute("DELETE FROM youtube_channels WHERE id = ?", (channel_row_id,))


def youtube_video_exists(video_id: str) -> bool:
    with conn() as c:
        return c.execute("SELECT 1 FROM youtube_videos WHERE video_id = ?",
                         (video_id,)).fetchone() is not None


def insert_youtube_video(*, video_id: str, channel: str, title: str, url: str,
                         published_at: str, thumbnail: str, priority: int,
                         notified: int) -> int:
    with conn() as c:
        if c.execute("SELECT 1 FROM youtube_videos WHERE video_id = ?", (video_id,)).fetchone():
            return 0
        cur = c.execute(
            "INSERT OR IGNORE INTO youtube_videos "
            "(video_id, channel, title, url, published_at, thumbnail, slug, "
            " priority, notified, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (video_id, channel, title, url, published_at, thumbnail,
             _unique_slug(c, "youtube_videos", title), priority, notified, now_iso()))
        return cur.lastrowid or 0


def list_youtube_videos(limit: int = 12, offset: int = 0) -> list:
    with conn() as c:
        return c.execute(
            "SELECT id, video_id, channel, title, url, published_at, thumbnail, "
            "slug, priority, created_at FROM youtube_videos "
            "ORDER BY COALESCE(published_at, created_at) DESC LIMIT ? OFFSET ?",
            (limit, offset)).fetchall()


def count_youtube_videos() -> int:
    with conn() as c:
        return c.execute("SELECT COUNT(*) AS n FROM youtube_videos").fetchone()["n"]


def get_youtube_video_by_slug(slug: str):
    with conn() as c:
        return c.execute("SELECT * FROM youtube_videos WHERE slug = ?", (slug,)).fetchone()


def list_unnotified_youtube() -> list:
    with conn() as c:
        return c.execute(
            "SELECT id, channel, title, url, priority FROM youtube_videos "
            "WHERE notified = 0 ORDER BY COALESCE(published_at, created_at) ASC").fetchall()


def mark_youtube_notified(ids: list[int]) -> None:
    if not ids:
        return
    with conn() as c:
        c.executemany("UPDATE youtube_videos SET notified = 1 WHERE id = ?",
                      [(i,) for i in ids])


# ---------- mde.tv (on-demand downloads to R2) ----------

def get_mde_download(video_id: str):
    with conn() as c:
        return c.execute("SELECT * FROM mde_downloads WHERE video_id = ?",
                         (video_id,)).fetchone()


def get_mde_download_by_slug(slug: str):
    with conn() as c:
        return c.execute("SELECT * FROM mde_downloads WHERE slug = ?", (slug,)).fetchone()


def mde_status_map(video_ids: list[str]) -> dict:
    """{video_id: (status, slug)} for a set of ids — to render episode buttons."""
    if not video_ids:
        return {}
    ph = ",".join("?" * len(video_ids))
    with conn() as c:
        return {r["video_id"]: (r["status"], r["slug"]) for r in c.execute(
            f"SELECT video_id, status, slug FROM mde_downloads WHERE video_id IN ({ph})",
            video_ids).fetchall()}


def request_mde_download(*, video_id: str, series_tag: str, series_name: str,
                         title: str, episode, duration, thumbnail: str,
                         added_by: str) -> tuple[str, bool]:
    """Insert a 'pending' download (or return the existing status). Returns
    (status, created)."""
    with conn() as c:
        row = c.execute("SELECT status FROM mde_downloads WHERE video_id = ?",
                        (video_id,)).fetchone()
        if row:
            return row["status"], False
        c.execute(
            "INSERT INTO mde_downloads (video_id, series_tag, series_name, title, "
            "episode, duration, thumbnail, slug, added_by, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,'pending',?)",
            (video_id, series_tag, series_name, title, episode, duration, thumbnail,
             _unique_slug(c, "mde_downloads", title or video_id), added_by, now_iso()))
        return "pending", True


def finish_mde_download(video_id: str, *, r2_key: str, size_bytes: int) -> None:
    with conn() as c:
        c.execute("UPDATE mde_downloads SET r2_key = ?, size_bytes = ?, "
                  "status = 'ready' WHERE video_id = ?", (r2_key, size_bytes, video_id))


def set_mde_status(video_id: str, status: str) -> None:
    with conn() as c:
        c.execute("UPDATE mde_downloads SET status = ? WHERE video_id = ?",
                  (status, video_id))


def list_mde_pending() -> list:
    with conn() as c:
        return c.execute(
            "SELECT video_id FROM mde_downloads WHERE status IN ('pending','downloading') "
            "ORDER BY created_at ASC").fetchall()


def list_mde_ready() -> list:
    with conn() as c:
        return c.execute(
            "SELECT video_id, series_name, title, episode, duration, thumbnail, slug "
            "FROM mde_downloads WHERE status = 'ready' ORDER BY created_at DESC").fetchall()


# ---------- mde.tv catalogue shadow index (drives new-episode pings) ----------

def mde_catalogue_count() -> int:
    with conn() as c:
        return c.execute("SELECT COUNT(*) AS n FROM mde_catalogue").fetchone()["n"]


def mde_catalogue_seen_ids() -> set:
    with conn() as c:
        return {r["video_id"] for r in c.execute("SELECT video_id FROM mde_catalogue")}


def add_mde_catalogue_item(*, video_id: str, video_tag: str, series_tag: str,
                           series_name: str, title: str, episode, notified: int) -> None:
    """Record a catalogue episode. INSERT OR IGNORE — an already-seen video_id is
    never re-inserted (so it's never re-pinged)."""
    with conn() as c:
        c.execute(
            "INSERT OR IGNORE INTO mde_catalogue (video_id, video_tag, series_tag, "
            "series_name, title, episode, notified, first_seen) VALUES (?,?,?,?,?,?,?,?)",
            (video_id, video_tag, series_tag, series_name, title, episode,
             notified, now_iso()))


def list_unnotified_mde() -> list:
    with conn() as c:
        return c.execute(
            "SELECT video_id, video_tag, series_tag, series_name, title, episode "
            "FROM mde_catalogue WHERE notified = 0 ORDER BY first_seen ASC").fetchall()


def mark_mde_notified(video_ids: list) -> None:
    if not video_ids:
        return
    with conn() as c:
        c.executemany("UPDATE mde_catalogue SET notified = 1 WHERE video_id = ?",
                      [(v,) for v in video_ids])


# ---------- mde.tv auth tokens (single row, refresh rotates) ----------

def get_mde_tokens() -> tuple[str, str]:
    with conn() as c:
        r = c.execute("SELECT access_token, refresh_token FROM mde_auth WHERE id = 1").fetchone()
        return (r["access_token"] or "", r["refresh_token"] or "") if r else ("", "")


def set_mde_tokens(access_token: str, refresh_token: str) -> None:
    with conn() as c:
        c.execute(
            "INSERT INTO mde_auth (id, access_token, refresh_token, updated_at) "
            "VALUES (1, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
            "access_token = excluded.access_token, refresh_token = excluded.refresh_token, "
            "updated_at = excluded.updated_at",
            (access_token, refresh_token, now_iso()))


# ---------- bussy zone membership flag (no card data, just a flag) ----------

def set_bussy_member(user_id: int) -> None:
    with conn() as c:
        c.execute("INSERT OR IGNORE INTO bussy_members (user_id, created_at) VALUES (?, ?)",
                  (user_id, now_iso()))


def is_bussy_member(user_id: int) -> bool:
    with conn() as c:
        return c.execute("SELECT 1 FROM bussy_members WHERE user_id = ?",
                         (user_id,)).fetchone() is not None


def count_bussy_members() -> int:
    with conn() as c:
        return c.execute("SELECT COUNT(*) FROM bussy_members").fetchone()[0]


# ---------- comments & notifications ----------

def create_comment_thread(kind: str, ref: str, anchor: str, user_id: int, body: str) -> int:
    with conn() as c:
        cur = c.execute(
            "INSERT INTO comment_threads (kind, ref, anchor, created_by, created_at) "
            "VALUES (?,?,?,?,?)", (kind, ref, anchor, user_id, now_iso()))
        tid = cur.lastrowid
        c.execute("INSERT INTO comments (thread_id, user_id, body, created_at) VALUES (?,?,?,?)",
                  (tid, user_id, body, now_iso()))
        return tid


def add_comment(thread_id: int, user_id: int, body: str):
    """Reply to a thread; fan a notification out to every other participant.
    Returns the comment id, or None if the thread is gone."""
    with conn() as c:
        th = c.execute("SELECT * FROM comment_threads WHERE id = ?", (thread_id,)).fetchone()
        if not th:
            return None
        cur = c.execute("INSERT INTO comments (thread_id, user_id, body, created_at) VALUES (?,?,?,?)",
                        (thread_id, user_id, body, now_iso()))
        cid = cur.lastrowid
        participants = {r["user_id"] for r in c.execute(
            "SELECT DISTINCT user_id FROM comments WHERE thread_id = ?", (thread_id,))}
        participants.add(th["created_by"])
        for uid in participants - {user_id}:
            c.execute("INSERT INTO notifications (user_id, comment_id, created_at) VALUES (?,?,?)",
                      (uid, cid, now_iso()))
        return cid


def get_comment(comment_id: int):
    with conn() as c:
        return c.execute("SELECT * FROM comments WHERE id = ?", (comment_id,)).fetchone()


def delete_comment(comment_id: int) -> None:
    """Remove a comment (+ its notifications); an emptied thread is removed too."""
    with conn() as c:
        row = c.execute("SELECT thread_id FROM comments WHERE id = ?", (comment_id,)).fetchone()
        if not row:
            return
        c.execute("DELETE FROM notifications WHERE comment_id = ?", (comment_id,))
        c.execute("DELETE FROM comments WHERE id = ?", (comment_id,))
        left = c.execute("SELECT COUNT(*) FROM comments WHERE thread_id = ?",
                         (row["thread_id"],)).fetchone()[0]
        if not left:
            c.execute("DELETE FROM comment_threads WHERE id = ?", (row["thread_id"],))


def list_comment_threads(kind: str, ref: str) -> list[dict]:
    with conn() as c:
        threads = c.execute(
            "SELECT t.*, u.username AS author FROM comment_threads t "
            "JOIN users u ON u.id = t.created_by "
            "WHERE t.kind = ? AND t.ref = ? ORDER BY t.id", (kind, ref)).fetchall()
        out = []
        for t in threads:
            comments = c.execute(
                "SELECT c.id, c.user_id, c.body, c.created_at, u.username FROM comments c "
                "JOIN users u ON u.id = c.user_id WHERE c.thread_id = ? ORDER BY c.id",
                (t["id"],)).fetchall()
            out.append({"id": t["id"], "anchor": t["anchor"], "author": t["author"],
                        "created_at": t["created_at"],
                        "comments": [dict(x) for x in comments]})
        return out


def list_notifications(user_id: int, limit: int = 30) -> list[dict]:
    """Unread notifications, newest first, with everything the dropdown shows."""
    with conn() as c:
        rows = c.execute(
            "SELECT n.id, n.comment_id, c.thread_id, c.body, c.created_at, "
            "       u.username AS author, t.kind, t.ref, t.anchor "
            "FROM notifications n "
            "JOIN comments c ON c.id = n.comment_id "
            "JOIN users u ON u.id = c.user_id "
            "JOIN comment_threads t ON t.id = c.thread_id "
            "WHERE n.user_id = ? AND n.read_at IS NULL "
            "ORDER BY n.id DESC LIMIT ?", (user_id, limit)).fetchall()
        out = []
        for r in rows:
            table = "articles" if r["kind"] == "article" else "episodes"
            title = c.execute(f"SELECT title FROM {table} WHERE slug = ?",
                              (r["ref"],)).fetchone()
            out.append({"id": r["id"], "thread_id": r["thread_id"], "kind": r["kind"],
                        "ref": r["ref"], "anchor": r["anchor"], "author": r["author"],
                        "snippet": r["body"][:120], "created_at": r["created_at"],
                        "title": title["title"] if title else r["ref"]})
        return out


def mark_notifications_read(user_id: int, notif_id: int | None = None) -> None:
    with conn() as c:
        if notif_id is None:
            c.execute("UPDATE notifications SET read_at = ? WHERE user_id = ? AND read_at IS NULL",
                      (now_iso(), user_id))
        else:
            c.execute("UPDATE notifications SET read_at = ? WHERE user_id = ? AND id = ?",
                      (now_iso(), user_id, notif_id))


# ---------- shoutbox ----------

def add_shout(user_id: int, body: str) -> int:
    with conn() as c:
        return c.execute("INSERT INTO shout_messages (user_id, body, created_at) VALUES (?,?,?)",
                         (user_id, body, now_iso())).lastrowid


def get_shout(shout_id: int):
    with conn() as c:
        return c.execute("SELECT * FROM shout_messages WHERE id = ?", (shout_id,)).fetchone()


def delete_shout(shout_id: int) -> None:
    with conn() as c:
        c.execute("DELETE FROM shout_messages WHERE id = ?", (shout_id,))


def list_shoutbox(limit: int = 50) -> list[dict]:
    """Merged feed, oldest first: chat messages + every comment site-wide
    (comments carry kind/ref/thread_id so the client can link to the thread)."""
    with conn() as c:
        shouts = c.execute(
            "SELECT s.id, s.body, s.created_at, u.username AS author "
            "FROM shout_messages s JOIN users u ON u.id = s.user_id "
            "ORDER BY s.id DESC LIMIT ?", (limit,)).fetchall()
        comments = c.execute(
            "SELECT c.id, c.body, c.created_at, u.username AS author, "
            "       c.thread_id, t.kind, t.ref "
            "FROM comments c JOIN users u ON u.id = c.user_id "
            "JOIN comment_threads t ON t.id = c.thread_id "
            "ORDER BY c.id DESC LIMIT ?", (limit,)).fetchall()
        items = [{"type": "chat", "id": r["id"], "author": r["author"],
                  "body": r["body"], "created_at": r["created_at"]} for r in shouts]
        for r in comments:
            table = "articles" if r["kind"] == "article" else "episodes"
            title = c.execute(f"SELECT title FROM {table} WHERE slug = ?", (r["ref"],)).fetchone()
            items.append({"type": "comment", "id": r["id"], "author": r["author"],
                          "body": r["body"], "created_at": r["created_at"],
                          "kind": r["kind"], "ref": r["ref"], "thread_id": r["thread_id"],
                          "title": title["title"] if title else r["ref"]})
        items.sort(key=lambda x: x["created_at"], reverse=True)
        return list(reversed(items[:limit]))
