# RedApi

A small FastAPI service that re-implements, approximately, how
[Redlib](https://github.com/redlib-org/redlib) talks to Reddit - so you get a
REST API that serves Reddit data the way Redlib's own backend does, instead of
hitting Reddit's official rate-limited public API directly.

## How Redlib actually does it (and what this copies)

Per Redlib's own README and the maintainer's public write-up:

1. **Safari TLS fingerprinting (`curl_cffi`)** - Reddit's CDN blocks standard
   HTTP clients (`httpx`, `curl`, Chrome/Firefox/OkHttp fingerprints) with
   HTTP 403 (`"Blocked by network security"`). Using Safari TLS impersonation
   and rerolling profiles on 403 bypasses the fingerprint block.
2. **OAuth `loid` + `GenericWebAuth` fallback** - `POST /auth/v2/oauth/access-token/loid`
   with Android device headers (`x-reddit-loid`, `x-reddit-session`) obtains
   an anonymous bearer token; if that fails, `www.reddit.com`'s JS challenge
   is solved for a `token_v2` cookie.
3. **GraphQL (`gql-fed.reddit.com` over HTTP/1.1)** - Reddit blocks anonymous
   JSON on comments, user profiles/listings, and search with 403 even with a
   valid token, so those routes query Reddit's persisted GraphQL API over
   HTTP/1.1 and shape the response into Reddit's JSON API format.
4. **Fallbacks** when something breaks: retry with backoff on 429/5xx,
   force-refresh the token on 401/403, rotate client_id / Safari profile,
   fall back to `oauth.reddit.com` / `www.reddit.com` / `old.reddit.com`
   `*.json`, and serve stale cache as a last resort.

This project implements that same chain in Python:

```
reddit_client.py + gql.py
 ├── _fetch_loid_token()    # /auth/v2/oauth/access-token/loid
 ├── _fetch_web_token()     # www.reddit.com JS challenge -> token_v2 fallback
 ├── gql_query() / fetch_gql() # gql-fed.reddit.com (HTTP/1.1) for comments/user/search
 ├── _request_oauth()       # oauth.reddit.com with Safari TLS impersonation
 └── get()                  # GQL-first where needed, FALLBACK_TIERS, stale cache
```

It's an **approximation**, not a port of Redlib's Rust source - the request
shape and fallback *strategy* match, the exact header set and edge-case
handling don't claim byte-for-byte parity.

## Setup

```bash
pip install -r requirements.txt
uvicorn main:app --reload --port 8080
```

## Endpoints

| Route | Mirrors |
|---|---|
| `GET /r/{subreddit}/{sort}` | `reddit.com/r/{sub}/{hot,new,top,rising,controversial}.json` |
| `GET /r/{subreddit}/about` | subreddit info |
| `GET /r/{subreddit}/comments/{post_id}` | post + comment tree |
| `GET /comments/{post_id}` | same, short form |
| `GET /user/{username}/about` | user details only |
| `GET /user/{username}` | combined user details + listing (defaults to overview) |
| `GET /user/{username}/{sort}` | overview/submitted/comments/upvoted/gilded |
| `GET /search?q=...&subreddit=...` | search, optionally scoped to a sub |
| `GET /best` | r/popular-style front page |
| `GET /raw/{path}` | escape hatch - any reddit.com JSON path through the same fallback chain |

```bash
curl http://localhost:8080/r/python/hot
curl http://localhost:8080/r/python/comments/abc123
curl http://localhost:8080/user/spez
curl "http://localhost:8080/user/spez?sort=submitted&limit=10"
curl "http://localhost:8080/search?q=rust&subreddit=programming"
curl "http://localhost:8080/raw/r/python/top?t=week"
```

## Things to know before you run this for real

- **`ANDROID_CLIENT_IDS` in `config.py`** holds the historical public Android
  client_id. Reddit rotates/blocks these from time to time - if token
  requests start failing with 400/401, you'll need to capture a current one
  yourself (mitmproxy against the real app, same technique the Redlib
  maintainer used) or pull whatever Redlib's `src/client.rs` currently uses,
  and add it to the list. Multiple entries let the rotation logic actually
  do something when one gets blocked.
- **Cache is in-memory and per-process** - fine for a single `uvicorn`
  worker, not for a multi-process/multi-machine deployment as-is.
- **ToS** - this hits Reddit the same way Redlib does. Whether that's fine
  for your use case (personal self-hosted frontend vs. high-volume scraping)
  is worth checking against [Reddit's terms](https://www.redditinc.com/policies)
  yourself.

## Files

- `config.py` - client_id pool, Safari impersonations, Android device/UA pools, timing constants
- `cache.py` - tiny TTL cache (fresh + stale reads)
- `gql.py` - GraphQL persisted-query fallback (`gql-fed.reddit.com`)
- `reddit_client.py` - `curl_cffi` Safari client, `loid`/`token_v2` OAuth, fallback chain
- `main.py` - FastAPI routes
