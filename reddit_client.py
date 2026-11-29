"""
RedditClient -- mirrors Redlib's updated request pipeline:

1. Safari TLS impersonation via curl_cffi (Reddit's CDN blocks non-Safari
   fingerprints with 403 "Blocked by network security").
2. MobileSpoofAuth: POST /auth/v2/oauth/access-token/loid with Android device
   headers, saving x-reddit-loid and x-reddit-session for subsequent calls.
3. GenericWebAuth fallback: solves www.reddit.com's JS challenge for token_v2.
4. GraphQL (gql-fed.reddit.com over HTTP/1.1) for endpoints Reddit blocks on
   anonymous JSON (/comments/, /user/, /search) or as a fallback when JSON 403s.
5. Fallback to oauth.reddit.com / www.reddit.com / old.reddit.com *.json and
   last-resort stale cache.
"""

import asyncio
import random
import re
import time
import uuid
from typing import Any, Optional

from curl_cffi.requests import AsyncSession

import config
from cache import TTLCache
from gql import fetch_gql


class RedditAPIError(Exception):
    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


class _Token:
    __slots__ = ("value", "expires_at", "client_id", "headers")

    def __init__(self, value: str, expires_in: int, client_id: str, headers: dict[str, str]):
        self.value = value
        self.expires_at = time.monotonic() + expires_in
        self.client_id = client_id
        self.headers = headers

    @property
    def is_fresh(self) -> bool:
        return time.monotonic() < (self.expires_at - config.TOKEN_SAFETY_MARGIN)


def _is_fingerprint_block(resp: Any) -> bool:
    ctype = (resp.headers.get("content-type") or "").lower()
    return resp.status_code == 403 and ctype.startswith("text/html") and "blocked by network security" in resp.text.lower()


def _needs_gql_first(path: str) -> bool:
    clean = path.removesuffix(".json")
    return "/comments/" in clean or clean.startswith("/comments/") or clean.startswith("/user/") or clean == "/search" or clean.endswith("/search")


class RedditClient:
    error_cls = RedditAPIError

    def __init__(self) -> None:
        self._impersonation_index = 0
        self._http: Optional[AsyncSession] = None
        self._token: Optional[_Token] = None
        self._token_lock = asyncio.Lock()
        self._device_id = str(uuid.uuid4())
        self._ad_id = str(uuid.uuid4())
        self._client_id_index = 0
        self._cache = TTLCache()

    def _session(self) -> AsyncSession:
        if self._http is None:
            profile = config.SAFARI_IMPERSONATIONS[self._impersonation_index % len(config.SAFARI_IMPERSONATIONS)]
            self._http = AsyncSession(impersonate=profile, timeout=config.REQUEST_TIMEOUT)
        return self._http

    async def _reroll_session(self) -> None:
        self._impersonation_index += 1
        if self._http is not None:
            await self._http.close()
            self._http = None

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.close()
            self._http = None

    # ---------------------------------------------------------------- token

    def _android_headers(self) -> dict[str, str]:
        qos = f"down-rate-mbps={random.uniform(1.0, 100.0):.3f}"
        return {
            "User-Agent": config.random_android_user_agent(),
            "x-reddit-retry": "attempt=0, max=3",
            "x-reddit-compression": "1",
            "x-reddit-qos": qos,
            "x-reddit-media-codecs": "available-codecs=video/avc, video/hevc, video/x-vnd.on2.vp9",
            "client-vendor-id": self._device_id,
            "X-Reddit-Device-Id": self._device_id,
            "X-Dev-Ad-Id": self._ad_id,
            "Device-Name": random.choice(config.ANDROID_DEVICES),
            "Accept-Language": "en-US",
            "X-Reddit-Http-QoS": "GOOD",
        }

    async def _fetch_loid_token(self, client_id: str) -> _Token:
        headers = self._android_headers()
        resp = await self._session().post(
            config.OAUTH_TOKEN_URL,
            json={"scopes": ["*", "email", "pii", "adsread", "adsedit"]},
            headers=headers,
            auth=(client_id, ""),
        )
        if resp.status_code != 200:
            raise RedditAPIError(f"loid token failed ({resp.status_code}): {resp.text[:200]}", status_code=resp.status_code)
        payload = resp.json()
        for key in ("x-reddit-loid", "x-reddit-session"):
            if val := resp.headers.get(key):
                headers[key] = val
        headers["Authorization"] = f"Bearer {payload['access_token']}"
        return _Token(
            value=payload["access_token"],
            expires_in=payload.get("expires_in", config.TOKEN_LIFETIME_SECONDS),
            client_id=client_id,
            headers=headers,
        )

    async def _fetch_web_token(self) -> _Token:
        """GenericWebAuth fallback: solve www.reddit.com's JS challenge for token_v2."""
        s = self._session()
        ua = random.choice(config.DESKTOP_USER_AGENTS)
        r1 = await s.get("https://www.reddit.com/", headers={"Accept": "text/html", "User-Agent": ua})
        m_sol = re.search(r'e=>e\+e\)\("([^"]+)"', r1.text)
        m_tok = re.search(r'name="jsc_token" value="([^"]+)"', r1.text)
        if not (m_sol and m_tok):
            raise RedditAPIError(f"web JS challenge not found ({r1.status_code})", status_code=r1.status_code)
        sol = m_sol.group(1) * 2
        r2 = await s.get(
            f"https://www.reddit.com/?solution={sol}&js_challenge=1&jsc_token={m_tok.group(1)}&jsc_orig_r=",
            headers={"Accept": "text/html", "Referer": "https://www.reddit.com/", "User-Agent": ua},
        )
        tok = r2.cookies.get("token_v2") or s.cookies.get("token_v2")
        if not tok:
            raise RedditAPIError("token_v2 cookie missing after JS challenge", status_code=403)
        headers = {"Authorization": f"Bearer {tok}", "Origin": "https://www.reddit.com", "User-Agent": ua}
        return _Token(value=tok, expires_in=3600, client_id="web", headers=headers)

    async def _get_token(self, force_refresh: bool = False) -> _Token:
        async with self._token_lock:
            if self._token and self._token.is_fresh and not force_refresh:
                return self._token

            last_error: Optional[Exception] = None
            for _ in range(len(config.ANDROID_CLIENT_IDS)):
                client_id = config.ANDROID_CLIENT_IDS[self._client_id_index % len(config.ANDROID_CLIENT_IDS)]
                try:
                    self._token = await self._fetch_loid_token(client_id)
                    return self._token
                except Exception as exc:
                    last_error = exc
                    self._client_id_index += 1

            try:
                self._token = await self._fetch_web_token()
                return self._token
            except Exception as exc:
                raise RedditAPIError(f"all OAuth flows failed (loid: {last_error}; web: {exc})")

    # ------------------------------------------------------------- requests

    async def gql_query(self, operation: str, sha256_hash: str, variables: dict) -> dict:
        """Send a persisted GraphQL query to gql-fed.reddit.com over HTTP/1.1."""
        token = await self._get_token()
        headers = {k: v for k, v in token.headers.items() if k.lower() != "content-type"}
        headers.update({
            "X-APOLLO-OPERATION-NAME": operation,
            "X-APOLLO-OPERATION-ID": sha256_hash,
            "Accept": "multipart/mixed;deferSpec=20220824, application/graphql-response+json, application/json",
        })
        body = {
            "operationName": operation,
            "variables": variables,
            "extensions": {"persistedQuery": {"version": 1, "sha256Hash": sha256_hash}},
        }
        # Reddit answers gql-fed.reddit.com with 403 over HTTP/2
        resp = await self._session().post(config.GQL_URL, json=body, headers=headers, http_version="v1")
        if _is_fingerprint_block(resp):
            await self._reroll_session()
            resp = await self._session().post(config.GQL_URL, json=body, headers=headers, http_version="v1")
        if resp.status_code in (401, 403):
            token = await self._get_token(force_refresh=True)
            headers["Authorization"] = f"Bearer {token.value}"
            resp = await self._session().post(config.GQL_URL, json=body, headers=headers, http_version="v1")
        if resp.status_code != 200:
            raise RedditAPIError(f"gql {operation} returned {resp.status_code}", status_code=resp.status_code)
        data = resp.json()
        if data.get("data") is None:
            raise RedditAPIError(f"gql {operation} error: {data.get('errors')}", status_code=502)
        return data

    async def _request_oauth(self, path: str, params: dict) -> Any:
        token = await self._get_token()
        url = f"{config.FALLBACK_TIERS[0]['base']}{path}"
        resp = await self._session().get(url, params=params, headers=token.headers)
        if _is_fingerprint_block(resp):
            await self._reroll_session()
            resp = await self._session().get(url, params=params, headers=token.headers)
        if resp.status_code == 401:
            token = await self._get_token(force_refresh=True)
            resp = await self._session().get(url, params=params, headers=token.headers)
        return resp

    async def _request_tier(self, tier: dict, path: str, params: dict) -> Any:
        if tier["auth"]:
            return await self._request_oauth(path, params)
        headers = {"User-Agent": random.choice(config.DESKTOP_USER_AGENTS)}
        return await self._session().get(f"{tier['base']}{path}", params=params, headers=headers, allow_redirects=False)

    async def _request_cookied_json(self, path: str, params: dict) -> Any:
        cookie = config.REDDIT_COOKIE
        if "=" not in cookie:
            cookie = f"reddit_session={cookie}"
        headers = {
            "User-Agent": random.choice(config.DESKTOP_USER_AGENTS),
            "Cookie": cookie,
        }
        return await self._session().get(f"https://www.reddit.com{path}", params=params, headers=headers, allow_redirects=False)

    async def get(self, path: str, params: Optional[dict] = None) -> Any:
        """Fetch a Reddit JSON resource by path, e.g. '/r/python/hot',
        using GQL where anonymous JSON is blocked and Safari-impersonated JSON tiers."""
        params = dict(params or {})
        if not path.endswith(".json"):
            path = f"{path}.json"

        cache_key = f"{path}?{sorted(params.items())}"
        cached = self._cache.get_fresh(cache_key, config.CACHE_TTL_SECONDS)
        if cached is not None:
            return cached

        if _needs_gql_first(path):
            try:
                data = await fetch_gql(self, path, params)
                if data is not None:
                    self._cache.set(cache_key, data)
                    return data
            except RedditAPIError as exc:
                if exc.status_code == 404:
                    raise

        last_status = 502
        last_detail = "unknown error"

        for tier in config.FALLBACK_TIERS:
            for attempt in range(config.MAX_RETRIES_PER_TIER):
                try:
                    resp = await self._request_tier(tier, path, params)
                except Exception as exc:
                    last_detail = f"{tier['name']} transport error: {exc}"
                    await asyncio.sleep(config.BACKOFF_BASE_SECONDS * (2 ** attempt))
                    continue

                if resp.status_code == 200:
                    try:
                        data = resp.json()
                    except ValueError:
                        last_detail = f"{tier['name']} returned non-JSON body"
                        break
                    self._cache.set(cache_key, data)
                    return data

                if resp.status_code == 429:
                    retry_after = float(resp.headers.get("retry-after", 0)) or (config.BACKOFF_BASE_SECONDS * (2 ** attempt))
                    last_status, last_detail = 429, f"{tier['name']} rate limited"
                    await asyncio.sleep(retry_after)
                    continue

                if resp.status_code in (401, 403):
                    last_status, last_detail = resp.status_code, f"{tier['name']} forbidden"
                    if tier["auth"] and not _needs_gql_first(path):
                        try:
                            data = await fetch_gql(self, path, params)
                            if data is not None:
                                self._cache.set(cache_key, data)
                                return data
                        except RedditAPIError:
                            pass
                    break

                if 500 <= resp.status_code < 600:
                    last_status, last_detail = resp.status_code, f"{tier['name']} server error {resp.status_code}"
                    await asyncio.sleep(config.BACKOFF_BASE_SECONDS * (2 ** attempt))
                    continue

                raise RedditAPIError(f"{tier['name']} returned {resp.status_code}", status_code=resp.status_code)

        if config.REDDIT_COOKIE:
            try:
                resp = await self._request_cookied_json(path, params)
                if resp.status_code == 200:
                    data = resp.json()
                    self._cache.set(cache_key, data)
                    return data
                last_status, last_detail = resp.status_code, f"cookied-json returned {resp.status_code}"
            except Exception as exc:
                last_detail = f"cookied-json error: {exc}"

        stale = self._cache.get_stale(cache_key, config.CACHE_STALE_MAX_SECONDS)
        if stale is not None:
            return stale

        raise RedditAPIError(f"all tiers failed: {last_detail}", status_code=last_status)


reddit_client = RedditClient()
