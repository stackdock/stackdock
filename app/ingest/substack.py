"""Sync Substack subscriptions directly via each member's session cookie.

Each user connects their own Substack account by pasting the value of the
`substack.sid` cookie (from a logged-in browser at substack.com). For every
connected account we:

  1. Fetch the account's subscription list   (substack.com/api/v1/subscriptions)
  2. For each publication, page through its archive
                                              ({pub}/api/v1/archive?sort=new&cursor=...)
  3. For each post we haven't stored yet, fetch the full body
                                              ({pub}/api/v1/posts/{slug})

Paid posts return full body_html when the cookie's account is a paying
subscriber. When a body isn't accessible (e.g. publication on a custom domain
where the substack.com cookie doesn't apply, or a preview-only post) we still
store the post as a LINK entry — title, date, and a link to the original — so
the unified page lists everything.

The first sync of an account is a BACKFILL (up to SUBSTACK_BACKFILL_POSTS per
publication) and does not send Discord notifications; later syncs notify
normally. These endpoints are unofficial; if Substack changes them, the JSON
walking below is written defensively and is the place to fix.
"""
import html
import json
import logging
import threading
import random
import time
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

from .. import config, db, notify, storage
from .podcast_rss import _download_to_storage, _slug

log = logging.getLogger("stackdock.substack")

# Rotate a realistic desktop UA per session (a real browser keeps ONE UA for a
# session, so we pick once at session creation rather than per request).
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4.1 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:127.0) Gecko/20100101 Firefox/127.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36 Edg/125.0.0.0",
]
PAGE_SIZE = 25
# Jittered pacing so requests aren't perfectly periodic (that pattern is bot-like).
REQUEST_GAP_MIN, REQUEST_GAP_MAX = 0.8, 2.2
MAX_RETRIES = 4            # on 429/503
BACKOFF_CAP_S = 90

# Substack auto-subscribes every account to its own promo/editorial blogs — "The
# Substack Post" (post.substack.com) and "On Substack" (on.substack.com). Both
# are Substack-official noise, never a real subscription — never ingest them.
SKIP_SUBDOMAINS = {"post", "on"}


def _session(cookie: str) -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
    })
    s.cookies.set("substack.sid", cookie, domain=".substack.com")
    return s


def polite_get(s: requests.Session, url: str, **kwargs) -> requests.Response:
    """GET with jittered pacing + exponential backoff on rate limits (429/503).
    Honours Retry-After when present. Returns the last response either way."""
    kwargs.setdefault("timeout", 30)
    r = None
    for attempt in range(MAX_RETRIES):
        time.sleep(random.uniform(REQUEST_GAP_MIN, REQUEST_GAP_MAX))
        r = s.get(url, **kwargs)
        if r.status_code not in (429, 503):
            return r
        if attempt == MAX_RETRIES - 1:
            return r   # out of retries — don't sleep out a backoff we won't use
        ra = r.headers.get("Retry-After", "")
        wait = min(BACKOFF_CAP_S, int(ra) if ra.isdigit() else 5 * 2 ** attempt)
        wait += random.uniform(0, 3)
        log.warning("rate limited (%s) on %s — backing off %.1fs (try %d/%d)",
                    r.status_code, url, wait, attempt + 1, MAX_RETRIES)
        time.sleep(wait)
    return r


def _get_json(s: requests.Session, url: str, params=None):
    r = polite_get(s, url, params=params)
    if r is None or r.status_code != 200:
        return None
    try:
        return r.json()
    except ValueError:
        return None


def _post_by_id(s: requests.Session, post_id) -> dict | None:
    """Full post JSON via substack.com's cross-domain reader endpoint. The
    substack.com cookie ALWAYS applies here, so this returns full body_html and
    the full (paid) podcast_url for pubs the account actually pays for — even on
    custom domains, where {custom}/api/v1/posts/{slug} would only give a preview."""
    data = _get_json(s, f"https://substack.com/api/v1/posts/by-id/{post_id}")
    if isinstance(data, dict):
        return data.get("post", data)
    return None


_PAYWALL_MARKERS = ("paywall-jump", "paywalltodom", 'class="paywall')


def _is_locked(post: dict) -> bool:
    """Decide whether a paid post's body is a no-access PREVIEW (vs the full text).

    Primary signal is Substack's own `hidden` flag on the posts/by-id response:
    it is True when the body was withheld from this viewer (a no-access preview)
    and falsy/None when the body we received is the full text. This replaced a
    paywall-marker-only heuristic that mislabeled publications which serve full
    paid bodies to subscribers WITHOUT any marker (e.g. J'accuse: a paying cookie
    gets the complete ~10 KB essay, `hidden`=None, and no marker — the old rule
    wrongly kept it locked, while a non-paying cookie gets a ~200-char body with
    `hidden`=True).

    A present paywall marker still positively confirms full access (belt and
    suspenders); an empty body is treated as locked. Body LENGTH is deliberately
    NOT a signal (a no-access preview can run several KB and truncate mid-sentence
    with no gate text)."""
    body = post.get("body_html") or ""
    if not body.strip():
        return True
    if any(m in body.lower() for m in _PAYWALL_MARKERS):
        return False   # Substack rendered the wall inline ⇒ we read past it
    return post.get("hidden") is True


def _effective_base(s: requests.Session, sub: str | None, custom: str | None) -> str:
    """Custom-domain pubs publish from their own domain; their {sub}.substack.com
    archive is empty. Follow the subdomain's redirect to find the real host."""
    if custom:
        return f"https://{custom}"
    base = f"https://{sub}.substack.com"
    try:
        r = polite_get(s, base, timeout=15, allow_redirects=True)
        host = urlparse(r.url).netloc
        if host and host != f"{sub}.substack.com":
            return f"https://{host}"
    except requests.RequestException:
        pass
    return base


class SubscriptionsApiError(RuntimeError):
    """The subscriptions endpoint rejected every request shape we know."""


# Substack changes what api/v1/subscriptions expects (June 2026: it started
# requiring ?tvOnly=false, returning 400 otherwise — which previously looked
# like "no subscriptions"). Shapes are tried in order; when Substack breaks
# this again, capture the 400 body (it names the param) and add a shape here.
SUBSCRIPTION_REQUESTS = [
    ("https://substack.com/api/v1/subscriptions", {"tvOnly": "false"}),
    ("https://substack.com/api/v1/subscriptions", None),
    ("https://substack.com/api/v1/reader/subscriptions", None),
]


def _self_handle(s: requests.Session) -> str | None:
    """The logged-in account's own Substack handle (drives public-profile discovery)."""
    data = _get_json(s, "https://substack.com/api/v1/user/profile/self")
    return data.get("handle") if isinstance(data, dict) else None


def get_publications_via_profile(s: requests.Session, handle: str) -> list[dict]:
    """Discovery fallback used by the community substack-api library: the PUBLIC
    profile endpoint lists a user's subscriptions with no auth at all.
    Requires the member's reading list to be visible on their profile."""
    data = _get_json(s, f"https://substack.com/api/v1/user/{handle}/public_profile")
    if not isinstance(data, dict):
        return []
    pubs, seen = [], set()
    for sub in data.get("subscriptions") or []:
        pub = (sub or {}).get("publication") or {}
        name, subdomain, custom = pub.get("name"), pub.get("subdomain"), pub.get("custom_domain")
        if not name or not (subdomain or custom) or subdomain in SKIP_SUBDOMAINS:
            continue
        key = custom or subdomain
        if key not in seen:
            seen.add(key)
            # membership_state: "free_signup" = free; "subscribed"/"comped"/
            # "founding"/etc = paying. Anything that isn't a free signup is treated
            # as paid access — the reliable signal for whether this account gets the
            # FULL paid podcast audio (the post text paywall marker is no signal).
            ms = (sub or {}).get("membership_state")
            pubs.append({"name": name, "base_url": _effective_base(s, subdomain, custom),
                         "paid": bool(ms) and ms != "free_signup"})
    return pubs


def get_publications(s: requests.Session) -> list[dict] | None:
    """Return [{'name':..., 'base_url':...}] for everything the account subscribes to.

    Returns None when the cookie is stale (auth rejected), [] when the account
    simply has no subscriptions. Raises SubscriptionsApiError when the endpoint
    rejects every known request shape, with Substack's own error message so it
    shows up verbatim in the account status on /accounts.
    """
    data, failures = None, []
    for url, params in SUBSCRIPTION_REQUESTS:
        r = polite_get(s, url, params=params)
        if r.status_code in (401, 403):
            return None  # stale/invalid cookie
        if r.status_code == 200:
            try:
                data = r.json()
                break
            except ValueError:
                failures.append(f"{url} -> 200 but not JSON")
                continue
        failures.append(f"{url}{'?' + str(params) if params else ''} -> "
                        f"HTTP {r.status_code}: {r.text[:200]}")
    if data is None:
        raise SubscriptionsApiError(
            "subscriptions endpoint rejected all known request shapes — "
            + " | ".join(failures))

    raw, seen = [], set()

    def consider(node: dict):
        sub = node.get("subdomain")
        custom = node.get("custom_domain")
        name = node.get("name")
        if not name or not (sub or custom):
            return
        if sub in SKIP_SUBDOMAINS:
            return
        key = custom or sub
        if key not in seen:
            seen.add(key)
            raw.append((name, sub, custom))

    def walk(node):
        if isinstance(node, dict):
            consider(node)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for x in node:
                walk(x)

    walk(data)

    # resolve each pub's real host (custom domains publish off their own domain)
    pubs = [{"name": name, "base_url": _effective_base(s, sub, custom)}
            for name, sub, custom in raw]
    # add manually-listed pubs the subscriptions API omits (some paid / podcast subs)
    have = {p["base_url"] for p in pubs}
    for extra in config.SUBSTACK_EXTRA_PUBS:
        base = (extra.get("base_url") or "").rstrip("/")
        if base and base not in have:
            pubs.append({"name": extra.get("name") or base, "base_url": base})
    return pubs


def fetch_archive(s: requests.Session, base_url: str, max_posts: int) -> list[dict]:
    """Newest-first archive posts. Substack switched /api/v1/archive (Nov 2026)
    from offset paging returning a bare list to cursor paging returning
    {"posts": [...], "nextCursor": "..."} -- and now 400s on any `offset`.
    Both shapes are handled so an old-style pub still pages correctly."""
    posts = []
    cursor, offset = None, 0
    while len(posts) < max_posts:
        params = {"sort": "new", "limit": PAGE_SIZE}
        if cursor:
            params["cursor"] = cursor
        elif offset:
            params["offset"] = offset
        r = polite_get(s, f"{base_url}/api/v1/archive", params=params)
        if r is None or r.status_code != 200:
            if r is not None:
                log.warning("archive fetch %s -> HTTP %s: %s",
                            base_url, r.status_code, r.text[:200])
            break
        try:
            data = r.json()
        except ValueError:
            break
        if isinstance(data, dict):
            batch = data.get("posts") or []
            cursor = data.get("nextCursor")
        else:
            batch, cursor = (data if isinstance(data, list) else []), None
        if not batch:
            break
        posts.extend(batch)
        if isinstance(data, dict):
            if not cursor:
                break
        else:
            if len(batch) < PAGE_SIZE:
                break
            offset += len(batch)
    return posts[:max_posts]


def fetch_body(s: requests.Session, base_url: str, slug: str) -> str | None:
    data = _get_json(s, f"{base_url}/api/v1/posts/{slug}")
    if isinstance(data, dict):
        return data.get("body_html") or None
    return None


_SUBSCRIBE_SELECTORS = (
    ".subscription-widget-wrap", ".subscription-widget", ".subscribe-widget",
    ".subscribe-dialog", ".subscription-widget-wrap-editor",
)


def _clean_body(html: str | None) -> str | None:
    """Strip Substack's injected subscribe widgets — the 'X is a reader-supported
    publication… become a free or paid subscriber' CTA and the email box under it
    (which looks like a search bar)."""
    if not html:
        return html
    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        return html
    changed = False
    for sel in _SUBSCRIBE_SELECTORS:
        for el in soup.select(sel):
            el.decompose()
            changed = True
    # fallback: any stray CTA paragraph the widget classes missed
    for el in soup.find_all(["p", "div"]):
        txt = el.get_text(" ", strip=True).lower()
        if "reader-supported publication" in txt and "subscriber" in txt:
            el.decompose()
            changed = True
    return str(soup) if changed else html


def _stub_html(url: str) -> str:
    safe = html.escape(url or "", quote=True)
    return (f'<p class="stub">Full text couldn\'t be mirrored for this post. '
            f'<a href="{safe}" rel="noopener">Read it on the original site →</a></p>')


def sync_account(account) -> tuple[int, str, list[dict]]:
    """Sync one connected account. Returns (new_articles, status_message, notify_items)."""
    s = _session(account["cookie"])

    # Payer-priority: an account VERIFIED to pay for a publication (by the daily
    # verify_paid_access run -> connected_accounts.paid_json) outranks this cookie
    # for paid content it can't open, so a post lands full the first time ANY
    # account sees it instead of waiting up to SUBSTACK_REFRESH_HOURS for the
    # refresh pass. Verification can be up to a day stale, so text bodies fetched
    # this way are still checked with _is_locked before being trusted.
    _payers: dict[str, tuple | None] = {}

    def payer_for(pub_name: str):
        """(account_row, session) for another account verified to pay for
        pub_name, or None. Cached per publication for this run."""
        if pub_name not in _payers:
            found = None
            for other in db.list_accounts(service="substack"):
                if (other["id"] != account["id"]
                        and pub_name in json.loads(other["paid_json"] or "[]")):
                    found = (other, _session(other["cookie"]))
                    break
            _payers[pub_name] = found
        return _payers[pub_name]

    manual = [{"name": m["name"], "base_url": m["base_url"]}
              for m in db.list_tracked_publications(user_id=account["user_id"])]
    try:
        pubs = get_publications(s)   # cookie subscriptions endpoint — only a partial set
    except SubscriptionsApiError as e:
        log.warning("[%s] subscriptions API unavailable: %s", account["label"], e)
        pubs = []
    if pubs is None:
        return 0, "STALE: cookie expired or invalid — reconnect on the Accounts page", []

    # The subscriptions API returns only a curated handful; the member's public
    # profile lists EVERY subscription (free + paid). Auto-detect the handle and
    # always merge the full list in.
    handle = account["handle"] or _self_handle(s)
    if handle and not account["handle"]:
        db.set_account_handle(account["id"], handle)
    have = {p["base_url"] for p in pubs}
    paid_map = {}
    if handle:
        for p in get_publications_via_profile(s, handle):
            paid_map[p["base_url"]] = p.get("paid", False)
            if p["base_url"] not in have:
                have.add(p["base_url"]); pubs.append(p)
        log.info("[%s] discovery: %d publications (profile=%s)", account["label"], len(pubs), handle)

    pubs += [m for m in manual if m["base_url"] not in have]
    # stamp paid-subscription status (from the public-profile membership) on every
    # pub, so the podcast path knows whether THIS account gets full paid audio
    for p in pubs:
        p["paid"] = paid_map.get(p["base_url"], p.get("paid", False))
    # snapshot who this account follows / pays for, for the /status breakdown
    db.set_account_subs(account["id"],
                        [{"name": p["name"], "paid": bool(p.get("paid"))} for p in pubs])
    if not pubs:
        return 0, "OK: no subscriptions found on this account", []

    is_backfill = account["last_sync"] is None
    new_count, mirrored, link_only, episodes = 0, 0, 0, 0
    items: list[dict] = []  # collected for the unified digest (one push per run)

    synced, unreachable = set(), []
    for pub in pubs:
        # one dead host must not abort every pub after it in the list
        try:
            archive = fetch_archive(s, pub["base_url"], config.SUBSTACK_BACKFILL_POSTS)
        except requests.RequestException as e:
            log.warning("[%s] %s: archive unreachable at %s, skipping: %s",
                        account["label"], pub["name"], pub["base_url"], e)
            unreachable.append(pub["name"])
            continue
        synced.add(pub["name"])
        log.info("[%s] %s: %d posts in archive window", account["label"], pub["name"], len(archive))
        for post in archive:
            post_id = post.get("id")
            slug = post.get("slug")
            if not post_id or not slug:
                continue
            guid = f"substack:{post_id}"
            url = post.get("canonical_url") or f"{pub['base_url']}/p/{slug}"
            title = post.get("title") or "(untitled)"

            # ---- podcast episodes: pull the audio via the cookie ----
            # A paid show served to a NON-paying subscriber yields a short preview
            # podcast_url; a paying subscriber gets the full episode. So audio access
            # tracks paid-SUBSCRIPTION status (pub["paid"], from the public-profile
            # membership) — NOT the post text paywall (a podcast body is just show
            # notes). Dedupe by post id; a paying account upgrades a stored preview
            # to full audio in place (replacing the old R2 object). is_paid (green
            # chip) is the audience flag and is refreshed cheaply for existing rows.
            if post.get("type") == "podcast":
                is_paid = post.get("audience") == "only_paid"
                account_pays = bool(pub.get("paid"))
                # payer-priority: a paid episode this account would only get the
                # preview clip of is fetched with a verified payer's cookie instead
                fetch_acct, fetch_s = account, s
                if is_paid and not account_pays:
                    payer = payer_for(pub["name"])
                    if payer:
                        fetch_acct, fetch_s = payer
                        account_pays = True
                existing_ep = db.get_episode_by_guid(guid)
                if existing_ep:
                    db.set_episode_paid(guid, is_paid)   # keep green flag current (cheap)
                    if existing_ep["paid_access"] or not account_pays:
                        continue   # already full, or no available cookie gets a better version
                    # else: we hold a preview AND a paying cookie is available -> upgrade below
                full = _post_by_id(fetch_s, post_id) or {}
                # For a paid episode pulled with a PAYING cookie, the full audio
                # only comes from the by-id response fetched with that cookie. The
                # archive post["podcast_url"] was fetched with the (possibly
                # non-paying) syncing account and may be the short preview — never
                # fall back to it here, or we'd download a preview and stamp it
                # paid_access=1, which future syncs skip forever (frozen preview).
                if is_paid and account_pays:
                    audio_url = full.get("podcast_url")
                    if not audio_url:
                        log.info("[%s] paid podcast audio unavailable (by-id fetch "
                                 "failed) — will retry next sync: %s",
                                 fetch_acct["label"], title)
                        continue
                else:
                    audio_url = full.get("podcast_url") or post.get("podcast_url")
                    if not audio_url:
                        continue
                ext = audio_url.split("?")[0].rsplit(".", 1)
                ext = ext[1].lower() if len(ext) == 2 and len(ext[1]) <= 4 else "mp3"
                # include the post id so two episodes with the SAME title (common
                # on these feeds: "Open Thread", "Weekly Q&A") don't collide on
                # one R2 key and overwrite each other's audio. Stable per post, so
                # the preview->full upgrade still replaces in place.
                key = f"podcasts/{_slug(pub['name'])}/{post_id}-{_slug(title)}.{ext}"
                dl_headers = {"User-Agent": fetch_s.headers["User-Agent"]}
                # scope the session cookie to substack.com via a jar so it is NOT
                # leaked to a third-party CDN the podcast_url may redirect to
                dl_jar = requests.cookies.RequestsCookieJar()
                dl_jar.set("substack.sid", fetch_acct["cookie"],
                           domain=".substack.com", path="/")
                size = mime = None
                for attempt in range(MAX_RETRIES):
                    try:
                        size, mime = _download_to_storage(audio_url, key,
                                                          headers=dl_headers, cookies=dl_jar)
                        break
                    except requests.HTTPError as e:
                        code = getattr(e.response, "status_code", None)
                        if code in (429, 503) and attempt < MAX_RETRIES - 1:
                            wait = min(BACKOFF_CAP_S, 5 * 2 ** attempt) + random.uniform(0, 3)
                            log.warning("Podcast download rate-limited (%s) %s — backoff %.1fs",
                                        code, title, wait)
                            time.sleep(wait)
                            continue
                        log.warning("Podcast download failed (%s): %s", title, e)
                        break
                    except Exception as e:
                        log.warning("Podcast download failed (%s): %s", title, e)
                        break
                if mime is None:   # all attempts failed (size can legitimately be 0)
                    continue
                dur = full.get("podcast_duration") or post.get("podcast_duration")
                ep_image = (full.get("podcast_episode_image_url")
                            or post.get("podcast_episode_image_url") or post.get("cover_image"))
                if existing_ep:
                    # paying subscriber replaces the stored preview with full audio
                    db.upgrade_episode(
                        guid, audio_key=key, audio_bytes=size, audio_mime=mime,
                        duration=str(round(dur)) if dur else "",
                        image_url=ep_image, paid_access=1, is_paid=1 if is_paid else 0)
                    old_key = existing_ep["audio_key"]
                    if old_key and old_key != key:
                        try:
                            storage.delete(old_key)
                        except Exception as e:
                            log.warning("Could not delete old preview audio %s: %s", old_key, e)
                    log.info("[%s] upgraded podcast to full paid audio: %s",
                             account["label"], title)
                    episodes += 1
                    continue   # an upgrade is not a NEW item — don't re-notify
                episode_id = db.insert_episode(
                    guid=guid, feed_name=pub["name"], title=title,
                    description=full.get("subtitle") or "",
                    audio_key=key, audio_bytes=size, audio_mime=mime,
                    duration=str(round(dur)) if dur else "",
                    published_at=post.get("post_date"),
                    image_url=ep_image,
                    paid_access=1 if account_pays else 0,   # full only when this account pays
                    is_paid=1 if is_paid else 0,
                    notified=0 if not is_backfill else 1,   # backfill is silent
                )
                if episode_id:
                    new_count += 1
                    episodes += 1
                    if not is_backfill:
                        items.append({"type": "episode", "source": pub["name"], "title": title,
                                      "url": f"{config.PUBLIC_BASE_URL}/listen/{db.get_episode(episode_id)['slug']}",
                                      "original_url": url, "published_at": post.get("post_date")})
                continue

            # ---- text articles (full body if accessible, preview/link otherwise) ----
            # Content is deduped across members. If we already have this post,
            # just credit this account too — and if ours is a locked preview but
            # this account can read the full post, upgrade it in place.
            is_paid = post.get("audience") == "only_paid"
            # Same post may already exist from ANY source: this guid, an email
            # ingest (different message_id), or an anonymous tracked-pub sync.
            existing = (db.get_article_by_message_id(guid)
                        or db.find_article_match(url, pub["name"], title))
            if existing:
                # body needs upgrading if it's a locked preview, an empty/stub
                # link-only row, and this account might have full access
                needs_body = bool(existing["is_locked"] or not existing["html"]
                                  or 'class="stub"' in (existing["html"] or ""))
                new_body, body_via = None, account["label"]
                if needs_body:
                    full = _post_by_id(s, post_id)
                    if full and full.get("body_html") and (pub.get("paid") or not _is_locked(full)):
                        new_body = _clean_body(full["body_html"])
                    elif is_paid:
                        # payer-priority: this account can't open it — try an
                        # account verified to pay for this publication
                        payer = payer_for(pub["name"])
                        if payer:
                            p_acct, p_s = payer
                            try:
                                p_full = _post_by_id(p_s, post_id)
                            except Exception:                       # noqa: BLE001
                                p_full = None
                            if p_full and p_full.get("body_html") and not _is_locked(p_full):
                                new_body = _clean_body(p_full["body_html"])
                                body_via = p_acct["label"]
                    if new_body:
                        log.info("[%s] upgraded existing post to full body (via %s): %s",
                                 account["label"], body_via, title)
                db.absorb_article(
                    existing["id"], message_id=guid, html=new_body,
                    cover_image=post.get("cover_image"),
                    author=(post.get("publishedBylines") or [{}])[0].get("name"),
                    published_at=post.get("post_date"), original_url=url,
                    is_paid=is_paid, source_label=account["label"])
                if new_body and body_via != account["label"]:
                    db.add_article_source(existing["id"], body_via)
                continue

            full = _post_by_id(s, post_id)
            # A confirmed paid subscriber (pub["paid"]) always has full access;
            # fall back to the body heuristic only when membership is unknown.
            locked = bool(is_paid and not pub.get("paid") and (_is_locked(full) if full else True))
            body_via = account["label"]
            if locked:
                # payer-priority: pull the body with a verified payer's cookie so
                # the post lands full NOW instead of as a locked preview that
                # waits up to SUBSTACK_REFRESH_HOURS for the refresh pass
                payer = payer_for(pub["name"])
                if payer:
                    p_acct, p_s = payer
                    try:
                        p_full = _post_by_id(p_s, post_id)
                    except Exception:                               # noqa: BLE001
                        p_full = None
                    if p_full and p_full.get("body_html") and not _is_locked(p_full):
                        full, locked, body_via = p_full, False, p_acct["label"]
            body = _clean_body((full or {}).get("body_html"))
            if body:
                mirrored += 1
            else:
                link_only += 1
                body = _stub_html(url)

            article_id = db.insert_article(
                message_id=guid,
                publication=pub["name"],
                title=title,
                author=(post.get("publishedBylines") or [{}])[0].get("name") or pub["name"],
                original_url=url,
                html=body,
                published_at=post.get("post_date"),
                added_by=body_via,   # whoever's cookie supplied the body
                cover_image=post.get("cover_image"),
                is_paid=is_paid,
                is_locked=locked,
                notified=0 if not is_backfill else 1,   # backfill is silent
            )
            if article_id:
                db.add_article_source(article_id, account["label"])
                if body_via != account["label"]:
                    db.add_article_source(article_id, body_via)
                new_count += 1
                if not is_backfill:
                    items.append({
                        "type": "article",
                        "source": pub["name"],
                        "title": title,
                        "url": f"{config.PUBLIC_BASE_URL}/read/{db.get_article(article_id)['slug']}",
                        "original_url": url,
                        "published_at": post.get("post_date"),
                    })

    status = (f"OK: {len(pubs)} publications, {new_count} new "
              f"({mirrored} mirrored, {link_only} link-only, {episodes} episodes)")
    # a pub that also synced under another base (stale custom domain) isn't missing
    missing = sorted(set(unreachable) - synced)
    if missing:
        status += f"; {len(missing)} unreachable: {', '.join(missing)}"
    return new_count, status, items


def sync_orphan_tracked_pubs(covered_user_ids: set[int]) -> int:
    """Tracked publications whose owner has no connected account still sync
    anonymously: full archive listing + free post bodies; paid posts go link-only."""
    orphans = [m for m in db.list_tracked_publications()
               if m["user_id"] not in covered_user_ids]
    if not orphans:
        return 0
    s = requests.Session()
    s.headers.update({"User-Agent": random.choice(USER_AGENTS),
                      "Accept-Language": "en-US,en;q=0.9"})
    new_count = 0
    for m in orphans:
        archive = fetch_archive(s, m["base_url"], config.SUBSTACK_BACKFILL_POSTS)
        for post in archive:
            post_id, slug = post.get("id"), post.get("slug")
            if not post_id or not slug or post.get("type") == "podcast"                     or db.article_exists(f"substack:{post_id}"):
                continue
            url = post.get("canonical_url") or f"{m['base_url']}/p/{slug}"
            body = fetch_body(s, m["base_url"], slug) or _stub_html(url)
            is_paid = post.get("audience") == "only_paid"
            if db.insert_article(
                    message_id=f"substack:{post_id}", publication=m["name"],
                    title=post.get("title") or "(untitled)",
                    author=(post.get("publishedBylines") or [{}])[0].get("name") or m["name"],
                    original_url=url, html=body, published_at=post.get("post_date"),
                    added_by=f"tracked:{m['name']}", cover_image=post.get("cover_image"),
                    is_paid=is_paid, is_locked=is_paid, notified=1):  # silent backfill
                new_count += 1
    return new_count  # silent (treated like backfill); digest covers account syncs


_RUN_LOCK = threading.Lock()


def run() -> int:
    if not _RUN_LOCK.acquire(blocking=False):
        log.info("%s sync already running; skipping overlapping run.", __name__)
        return 0
    try:
        return _run()
    finally:
        _RUN_LOCK.release()


def refresh_locked() -> int:
    """Re-fetch locked previews in publications a connected account now PAYS for
    and upgrade them to full in place. Upgrade-only — it never downgrades or
    deletes, so it's safe to run on a schedule. Shares the sync lock so it can't
    stack on a live sync (or another refresh), but WAITS for it rather than
    skipping: this pass fires only every SUBSTACK_REFRESH_HOURS, and a
    non-blocking skip meant a tick landing mid-sync never ran at all — leaving
    locked previews for pubs a member pays for (but whose sync discovery misses)
    permanently locked. Returns count upgraded."""
    if not _RUN_LOCK.acquire(timeout=config.SUBSTACK_LOCK_WAIT):
        log.info("%s busy > %ss; skipping paid refresh.", __name__, config.SUBSTACK_LOCK_WAIT)
        return 0
    try:
        return _refresh_locked()
    finally:
        _RUN_LOCK.release()


def _refresh_locked() -> int:
    # Access-DRIVEN, not discovery-driven: a member can pay for a publication we
    # can't see in their (private) reading list or the flaky subscriptions API,
    # so we don't trust the paid-flag here — we just try to fetch the real body.
    # Group locked posts by publication; for each pub, probe accounts with ONE
    # post until one returns full access, then bulk-upgrade that pub with that
    # account. Pubs no account can open cost only one probe per account.
    accounts = [(a, _session(a["cookie"])) for a in db.list_accounts(service="substack")]
    if not accounts:
        return 0
    by_pub: dict[str, list] = {}
    for art in db.list_locked_articles():
        mid = art["message_id"] or ""
        if mid.startswith("substack:"):      # only canonical posts have a by-id
            by_pub.setdefault(art["publication"], []).append(art)

    def _pid(art):
        return art["message_id"].split(":", 1)[1]

    upgraded = checked = 0
    cap = config.SUBSTACK_REFRESH_MAX
    for pub_name, arts in by_pub.items():
        if checked >= cap:
            break
        # find an account that can actually read this pub's paid posts
        opener = probe_full = None
        for account, s in accounts:
            if checked >= cap:
                break
            checked += 1
            try:
                full = _post_by_id(s, _pid(arts[0]))
            except Exception:                                   # noqa: BLE001
                continue
            if full and full.get("body_html") and not _is_locked(full):
                opener, probe_full = (account, s), full
                break
        if not opener:
            continue
        account, s = opener
        for art in arts:
            if checked >= cap:
                break
            try:
                full = probe_full if art is arts[0] else _post_by_id(s, _pid(art))
            except Exception:                                   # noqa: BLE001
                continue
            if art is not arts[0]:
                checked += 1
            if full and full.get("body_html") and not _is_locked(full):
                body = _clean_body(full["body_html"])
                if body:
                    db.upgrade_article_body(art["id"], body, account["label"])
                    db.add_article_source(art["id"], account["label"])  # credit the unlocker
                    upgraded += 1
                    log.info("[%s] paid-refresh upgraded: %s",
                             account["label"], art["title"])
    log.info("Paid refresh: checked %d post(s), upgraded %d.", checked, upgraded)
    return upgraded


def verify_paid_access() -> int:
    """Authoritatively determine which publications each account PAYS for by
    testing real access: fetch one known paid post per publication via the
    account's cookie and check whether it reads the full body (not a preview).

    This is the only trustworthy 'who pays' signal — membership_state can lie and
    article_sources definitely does (deduped posts credit co-subscribers, not the
    payer). It also catches paid subs hidden behind a private reading list.
    Returns the total number of (account, publication) paid pairs confirmed."""
    if not _RUN_LOCK.acquire(timeout=config.SUBSTACK_LOCK_WAIT):
        log.info("%s busy > %ss; skipping paid-access verification.",
                 __name__, config.SUBSTACK_LOCK_WAIT)
        return 0
    try:
        return _verify_paid_access()
    finally:
        _RUN_LOCK.release()


def _verify_paid_access() -> int:
    probes = db.paid_publication_probes()   # {publication: [substack:id, ...]}
    accounts = [(a, _session(a["cookie"])) for a in db.list_accounts(service="substack")]
    if not accounts:
        return 0

    # For each pub, pick a probe post that is CURRENTLY only_paid (audience is a
    # property of the post, not the viewer — our stored is_paid can be stale, so
    # a "paid" post may since have been un-paywalled and would read for everyone).
    # Try each account's session in turn so one stale/rate-limited cookie can't
    # blank probe discovery for the whole fleet.
    probe_by_pub: dict[str, str] = {}
    for pub, mids in probes.items():
        for mid in mids:
            pid = mid.split(":", 1)[1]
            f = None
            for _, s in accounts:
                try:
                    f = _post_by_id(s, pid)
                except Exception:                               # noqa: BLE001
                    continue
                if f is not None:
                    break
            if f and f.get("audience") == "only_paid":
                probe_by_pub[pub] = pid
                break   # found a genuinely paywalled post to test this pub with

    # Verification is EVIDENCE-POSITIVE: we only add a pub on proof of access and
    # only REMOVE one on proof of no-access (a successful fetch that read a
    # preview). A fetch that errors, or a pub with no usable probe, leaves that
    # account's existing verified entry untouched — otherwise one stale cookie or
    # a transient rate-limit would wipe everyone's paid_json (breaking
    # payer-priority fleet-wide until the next daily run).
    confirmed: dict[int, set[str]] = {a["id"]: set() for a, _ in accounts}
    disproven: dict[int, set[str]] = {a["id"]: set() for a, _ in accounts}
    for pub, pid in probe_by_pub.items():
        for account, s in accounts:
            try:
                f = _post_by_id(s, pid)
            except Exception:                                   # noqa: BLE001
                continue   # transient — no evidence either way, leave as-is
            if not f or f.get("audience") != "only_paid":
                continue   # couldn't read it / post changed — inconclusive
            if f.get("body_html") and not _is_locked(f):
                confirmed[account["id"]].add(pub)     # proof of payment
            else:
                disproven[account["id"]].add(pub)     # read only a preview -> no access

    total = 0
    for account, _ in accounts:
        prior = set(json.loads(account["paid_json"] or "[]"))
        names = (prior - disproven[account["id"]]) | confirmed[account["id"]]
        db.set_account_paid_verified(account["id"], sorted(names))
        total += len(names)
        log.info("[%s] verified paid access: %d publication(s) "
                 "(+%d confirmed, -%d disproven)", account["label"], len(names),
                 len(confirmed[account["id"]]), len(disproven[account["id"]]))
    return total


def _run() -> int:
    """Sync every connected account + manually tracked publications."""
    accounts = db.list_accounts(service='substack')
    if not accounts and not db.list_tracked_publications():
        log.info("No Substack accounts or tracked publications; skipping.")
        return 0

    total, all_items = 0, []
    for account in accounts:
        try:
            count, status, items = sync_account(account)
            total += count
            all_items.extend(items)
            notify.alert_if_stale(account, status, "substack", db.get_user, db.set_account_alert)
            # a STALE result keeps last_sync unchanged so the next fix triggers a fresh backfill check
            db.update_account(account["id"],
                              None if status.startswith("STALE") else db.now_iso(),
                              status)
            log.info("[%s] %s", account["label"], status)
        except Exception as e:
            db.update_account(account["id"], None, f"Error: {e}")
            log.warning("Sync failed for %s: %s", account["label"], e)
    covered = {a["user_id"] for a in accounts}
    try:
        total += sync_orphan_tracked_pubs(covered)
    except Exception as e:
        log.warning("Tracked-publication sync failed: %s", e)
    # ONE unified, resilient digest for everything not yet announced (this run's
    # new items + any orphaned by a prior interrupted run)
    notify.flush()
    return total
