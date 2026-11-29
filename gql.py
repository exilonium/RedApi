"""
Minimal GraphQL fallback (gql-fed.reddit.com) for endpoints Reddit blocks on
anonymous JSON (comments, user profiles/listings, search, and subreddit fallback).
Mirrors Redlib's src/backends/gql.rs persisted queries and JSON API shaping.
"""

import base64
import uuid
from datetime import datetime
from typing import Any, Optional

# Persisted query hashes from Redlib's src/backends/gql.rs
HASHES = {
    "PostComments": "314f29c2494fd78c7844ef2c6b09acb4bef5b37ab50b4ddc01691d6d5c8433f8",
    "PostsByIds": "0e471495bcba33554b6c540b3cf1cae23dd5432a8b741dddc7fd6717dc2520a7",
    "SubredditFeedElements": "97046e2a48050f10a507db354a8da60955ffccb586dcf63163bdfc6610d5cf7a",
    "PopularFeedElements": "728c0f9a4d12c17b8cffe07669bb1a8770b0f2ec0c84e040485f8fad2d9c417f",
    "SubredditInfoByName": "6b9c1679e69097e1c6df364adc11183afe6e2b6545dd1c0c1cc8f7490448c3e5",
    "DynamicSearch": "4acac653e5aac2ae2f08114d07ba7582e852464a57e324547c259ea3ef2ebd40",
    "UserProfileDetails": "4822704f40348a38e37626b62f7f2a4e4af88aa5ab90f271a0c539db7ab2ac2f",
    "UserSubmittedPosts": "78a213c02a340db4a707d4bcd375ce34f733b75893379603acb4ec20388fafe6",
    "SubmittedComments": "e1b37f521fb40af2120946b70e7fbf6a3d924db2abaf28ff2164d4cfacca28db",
    "LiveCommentsByIds": "51ab9f2e0eb87b6dac9aac02012ba7046049e516ec55ec442abfed0f19c6f311",
}

SORTS = {"hot", "new", "top", "rising", "controversial"}


def _ts(val: Optional[str]) -> Optional[float]:
    if not val:
        return None
    try:
        return datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _listing(children: list[dict], after: Optional[str] = None) -> dict:
    data: dict[str, Any] = {"children": children}
    if after is not None:
        data["after"] = after
    return {"kind": "Listing", "data": data}


def _after(conn: dict) -> Optional[str]:
    page = conn.get("pageInfo") or {}
    if page.get("hasNextPage") is False:
        return None
    cursor = page.get("endCursor")
    if not cursor:
        return None
    try:
        return base64.b64decode(cursor).decode("utf-8")
    except Exception:
        return None


def _author(info: Optional[dict]) -> Optional[str]:
    if not info:
        return None
    return info.get("name") or info.get("displayName")


def _post(node: Optional[dict]) -> Optional[dict]:
    if not isinstance(node, dict):
        return None
    if isinstance(node.get("postInfo"), dict):
        node = node["postInfo"]
    if node.get("__typename") not in ("SubredditPost", "ProfilePost"):
        return None
    fullname = node.get("id")
    if not fullname:
        return None

    content = node.get("content") or {}
    sub = node.get("subreddit") or {}
    prof = node.get("profile") or {}
    thumb = {} if node.get("isThumbnailEnabled") is False else (node.get("thumbnail") or {})
    flair = node.get("flair") or {}
    a_flair = node.get("authorFlair") or {}

    data: dict[str, Any] = {
        "id": fullname.removeprefix("t3_"),
        "name": fullname,
        "title": node.get("title") or node.get("postTitle") or "",
        "author": _author(node.get("authorInfo")) or "[deleted]",
        "author_flair_text": a_flair.get("text"),
        "subreddit": sub.get("name") or prof.get("name"),
        "subreddit_name_prefixed": sub.get("prefixedName") or (prof.get("redditorInfo") or {}).get("prefixedName"),
        "permalink": node.get("permalink"),
        "url": node.get("url"),
        "domain": node.get("domain"),
        "is_self": node.get("isSelfPost") is True,
        "selftext": content.get("markdown") or "",
        "score": node.get("score") or 0,
        "upvote_ratio": node.get("upvoteRatio"),
        "num_comments": node.get("commentCount") or 0,
        "created_utc": _ts(node.get("createdAt")) or 0,
        "edited": _ts(node.get("editedAt")) or False,
        "over_18": node.get("isNsfw") is True,
        "spoiler": node.get("isSpoiler") is True,
        "stickied": node.get("isStickied") is True,
        "locked": node.get("isLocked") is True,
        "archived": node.get("isArchived") is True,
        "hide_score": node.get("isScoreHidden") is True,
        "distinguished": (node.get("distinguishedAs") or "").lower() or None,
        "link_flair_text": flair.get("text"),
        "thumbnail": thumb.get("url") or "",
    }
    if node.get("isSelfPost") is not True:
        data["url_overridden_by_dest"] = node.get("url")

    still = ((node.get("media") or {}).get("still") or {}).get("source")
    if isinstance(still, dict):
        dims = still.get("dimensions") or {}
        data["preview"] = {"images": [{"source": {"url": still.get("url"), "width": dims.get("width"), "height": dims.get("height")}}]}

    streaming = (node.get("media") or {}).get("streaming")
    if isinstance(streaming, dict):
        hls = streaming.get("hlsUrl")
        data["secure_media"] = {
            "reddit_video": {
                "fallback_url": streaming.get("fallbackUrl") or "",
                "hls_url": hls if isinstance(hls, str) and ".m3u8" in hls else None,
                "is_gif": streaming.get("isGif") is True,
            }
        }
    return {"kind": "t3", "data": data}


def _comment_item(tree: dict, post_id: str) -> Optional[tuple[int, dict]]:
    depth = tree.get("depth")
    if depth is None:
        return None
    parent = tree.get("parentId") or f"t3_{post_id}"

    more = tree.get("more")
    if isinstance(more, dict):
        return (
            depth,
            {
                "kind": "more",
                "data": {
                    "id": "",
                    "count": more.get("count") or 0,
                    "parent_id": parent,
                    "cursor": more.get("cursor"),
                    "more_query": "gql",
                },
            },
        )

    node = tree.get("node") or {}
    fullname = node.get("id") or ""
    author = _author(node.get("authorInfo")) or "[unknown]"
    content = node.get("content") or {}

    if node.get("__typename") == "DeletedComment":
        author, body = "[deleted]", "[deleted]"
    elif node.get("isAdminTakedown") is True:
        body = "[ Removed by Reddit ]"
    elif node.get("isRemoved") is True:
        author, body = "[deleted]", "[removed]"
    else:
        body = content.get("markdown") or ""

    return (
        depth,
        {
            "kind": "t1",
            "data": {
                "id": fullname.removeprefix("t1_"),
                "name": fullname,
                "author": author,
                "body": body,
                "created_utc": _ts(node.get("createdAt")) or 0,
                "edited": _ts(node.get("editedAt")) or False,
                "score": node.get("score") or 0,
                "score_hidden": node.get("isScoreHidden") is True,
                "stickied": node.get("isStickied") is True,
                "distinguished": (node.get("distinguishedAs") or "").lower() or None,
                "parent_id": parent,
                "replies": "",
            },
        },
    )


def _nest_comments(items: list[tuple[int, dict]]) -> list[dict]:
    top: list[dict] = []
    open_stack: list[tuple[int, dict]] = []

    def close_one() -> None:
        _, item = open_stack.pop()
        if not open_stack:
            top.append(item)
            return
        parent = open_stack[-1][1]
        if not isinstance(parent["data"]["replies"], dict):
            parent["data"]["replies"] = _listing([])
        parent["data"]["replies"]["data"]["children"].append(item)

    for depth, item in items:
        while open_stack and open_stack[-1][0] >= depth:
            close_one()
        open_stack.append((depth, item))
    while open_stack:
        close_one()
    return top


def _subreddit(node: Optional[dict]) -> Optional[dict]:
    if not isinstance(node, dict) or not node.get("name"):
        return None
    fullname = node.get("id") or ""
    return {
        "kind": "t5",
        "data": {
            "id": fullname.removeprefix("t5_"),
            "name": fullname,
            "display_name": node.get("name"),
            "display_name_prefixed": node.get("prefixedName"),
            "title": node.get("title"),
            "public_description": node.get("publicDescriptionText") or "",
            "subscribers": node.get("subscribersCount"),
            "over18": node.get("isNsfw") is True,
            "created_utc": _ts(node.get("createdAt")) or 0,
            "url": f"/r/{node['name']}/",
        },
    }


def _feed_vars(params: dict, sort: str) -> dict:
    s = sort.upper()
    v: dict[str, Any] = {"sort": s, "pageSize": int(params.get("limit") or 25)}
    t = params.get("t")
    if t and s in ("TOP", "CONTROVERSIAL"):
        v["range"] = str(t).upper()
    after = params.get("after")
    if after:
        v["after"] = base64.b64encode(str(after).encode()).decode()
    return v


def _search_result(res: dict) -> Optional[dict]:
    t = res.get("__typename")
    if t in ("SearchPost", "SearchMediaPost"):
        return _post(res.get("post"))
    if t == "SearchCommunity":
        return _subreddit(res.get("community"))
    if t == "SearchComment":
        c = res.get("comment") or {}
        p = c.get("postInfo") or {}
        parsed = _comment_item({"depth": 0, "parentId": p.get("id"), "node": c}, "")
        if parsed:
            item = parsed[1]
            item["data"]["link_title"] = p.get("title")
            item["data"]["permalink"] = c.get("permalink")
            return item
    return None


async def fetch_gql(client: Any, path: str, params: dict) -> Optional[Any]:
    """Attempt to satisfy `path` via Reddit's GraphQL API. Returns None if
    `path` has no GQL handler (caller should fall through to JSON tiers)."""
    clean = path.removesuffix(".json")
    segs = [s for s in clean.split("/") if s]

    # /r/{sub}/comments/{id} or /comments/{id}
    if "comments" in segs and not (len(segs) >= 3 and segs[0] == "user"):
        idx = segs.index("comments")
        if idx + 1 >= len(segs):
            return None
        post_id = segs[idx + 1]
        sort = str(params.get("sort") or "confidence").upper()
        post_vars = {"ids": [f"t3_{post_id}"], "includePostContentPostHint": True, "includePostContentThumbnailEnabled": True}
        comm_vars = {
            "id": f"t3_{post_id}",
            "sortType": sort,
            "count": 200,
            "maxDepth": 10,
            "includeConsistencyToken": False,
            "includePremiumAvatarTreatment": False,
        }
        post_res = await client.gql_query("PostsByIds", HASHES["PostsByIds"], post_vars)
        comm_res = await client.gql_query("PostComments", HASHES["PostComments"], comm_vars)
        posts = [p for p in (_post(x) for x in (post_res.get("data", {}).get("postsInfoByIds") or [])) if p]
        trees = (comm_res.get("data", {}).get("postInfoById") or {}).get("commentForest", {}).get("trees") or []
        parsed = [c for c in (_comment_item(t, post_id) for t in trees) if c is not None]
        return [_listing(posts), _listing(_nest_comments(parsed))]

    # /user/{name}/about | submitted | comments | overview
    if len(segs) >= 2 and segs[0] == "user":
        name = segs[1]
        subroute = segs[2] if len(segs) > 2 else "overview"
        if subroute == "about":
            res = await client.gql_query("UserProfileDetails", HASHES["UserProfileDetails"], {"username": name})
            info = (res.get("data") or {}).get("redditorInfoByName")
            if not info or not info.get("name"):
                raise client.error_cls(f"u/{name} not found", status_code=404)
            prof = info.get("profileInfo") or {}
            return {
                "kind": "t2",
                "data": {
                    "name": info["name"],
                    "created": _ts(prof.get("createdAt")),
                    "total_karma": round(float((info.get("karma") or {}).get("total") or 0)),
                    "subreddit": {
                        "title": prof.get("title"),
                        "icon_img": (info.get("icon") or {}).get("url"),
                        "banner_img": (prof.get("styles") or {}).get("profileBanner"),
                        "public_description": prof.get("publicDescriptionText"),
                        "over_18": prof.get("isNsfw") is True,
                    },
                },
            }

        if subroute == "submitted":
            v = _feed_vars(params, str(params.get("sort") or "new"))
            v["username"] = name
            v["includeSubredditInPosts"] = True
            res = await client.gql_query("UserSubmittedPosts", HASHES["UserSubmittedPosts"], v)
            conn = ((res.get("data") or {}).get("postFeed") or {}).get("posts") or {}
            children = [p for p in (_post(e.get("node")) for e in (conn.get("edges") or [])) if p]
            return _listing(children, _after(conn))

        if subroute == "comments":
            v = _feed_vars(params, str(params.get("sort") or "new"))
            v["name"] = name
            res = await client.gql_query("SubmittedComments", HASHES["SubmittedComments"], v)
            conn = ((res.get("data") or {}).get("redditorInfoByName") or {}).get("comments") or {}
            edges = conn.get("edges") or []
            ids = [e["node"]["id"] for e in edges if (e.get("node") or {}).get("id")]
            full_map: dict[str, dict] = {}
            if ids:
                full = await client.gql_query("LiveCommentsByIds", HASHES["LiveCommentsByIds"], {"ids": ids, "includePremiumAvatarTreatment": False})
                for c in (full.get("data") or {}).get("commentsByIds") or []:
                    if c and c.get("id"):
                        full_map[c["id"]] = c
            children = []
            for e in edges:
                prev = e.get("node") or {}
                c = full_map.get(prev.get("id"))
                if not c:
                    continue
                pinfo = prev.get("postInfo") or {}
                parsed = _comment_item({"depth": 0, "parentId": pinfo.get("id"), "node": c}, "")
                if parsed:
                    item = parsed[1]
                    item["data"]["link_title"] = pinfo.get("title")
                    item["data"]["link_id"] = pinfo.get("id")
                    item["data"]["permalink"] = c.get("permalink")
                    children.append(item)
            return _listing(children, _after(conn))

        if subroute == "overview":
            posts = await fetch_gql(client, f"/user/{name}/submitted", params)
            comments = await fetch_gql(client, f"/user/{name}/comments", params)
            merged = (posts["data"]["children"] if posts else []) + (comments["data"]["children"] if comments else [])
            merged.sort(key=lambda x: x["data"].get("created_utc") or 0, reverse=True)
            return _listing(merged[: int(params.get("limit") or 25)])

    # /search or /r/{sub}/search
    if segs == ["search"] or (len(segs) == 3 and segs[0] == "r" and segs[2] == "search"):
        text = str(params.get("q") or "")
        if len(segs) == 3 and params.get("restrict_sr"):
            text = f"{text} subreddit:{segs[1]}"
        sort = str(params.get("sort") or "relevance").upper()
        filters = [{"key": "safe_search", "value": "off" if params.get("include_over_18") else "on"}, {"key": "sort", "value": sort}]
        if params.get("t") and sort not in ("HOT", "NEW"):
            filters.append({"key": "time_range", "value": str(params["t"])})
        options = [
            {"key": "page_type", "value": "search_results"},
            {"key": "pane", "value": "posts"},
            {"key": "pref_allow_nsfw", "value": "1" if params.get("include_over_18") else "0"},
            {"key": "is_eligible_for_kwf", "value": "0"},
            {"key": "after", "value": str(params.get("after") or "")},
            {"key": "treatment", "value": "default"},
        ]
        res = await client.gql_query(
            "DynamicSearch",
            HASHES["DynamicSearch"],
            {"query": text, "queryId": str(uuid.uuid5(uuid.NAMESPACE_DNS, text)), "filters": filters, "options": options, "includeSubredditUnit": True},
        )
        main_conn = ((((res.get("data") or {}).get("search") or {}).get("dynamic") or {}).get("components") or {}).get("main") or {}
        children = []
        for edge in main_conn.get("edges") or []:
            for child in (edge.get("node") or {}).get("children") or []:
                item = _search_result(child)
                if item:
                    children.append(item)
        if not params.get("include_over_18"):
            children = [c for c in children if not c["data"].get("over_18")]
        limit = int(params.get("limit") or 25)
        page = main_conn.get("pageInfo") or {}
        after = page.get("endCursor") if page.get("hasNextPage") else None
        return _listing(children[:limit], after)

    # /r/{sub}/about
    if len(segs) == 3 and segs[0] == "r" and segs[2] == "about":
        res = await client.gql_query("SubredditInfoByName", HASHES["SubredditInfoByName"], {"name": segs[1]})
        sub = _subreddit((res.get("data") or {}).get("subredditInfoByName"))
        if not sub:
            raise client.error_cls(f"r/{segs[1]} not found", status_code=404)
        return sub

    # /r/{sub}/{sort}
    if len(segs) in (2, 3) and segs[0] == "r" and segs[1] != "all":
        sort = segs[2] if len(segs) == 3 else "hot"
        if sort not in SORTS:
            return None
        if segs[1] == "popular":
            res = await client.gql_query("PopularFeedElements", HASHES["PopularFeedElements"], _feed_vars(params, sort))
            conn = ((res.get("data") or {}).get("popular") or {}).get("elements") or {}
        else:
            v = _feed_vars(params, sort)
            v["subredditName"] = segs[1]
            v["includeSubredditInPosts"] = True
            res = await client.gql_query("SubredditFeedElements", HASHES["SubredditFeedElements"], v)
            conn = ((res.get("data") or {}).get("postFeed") or {}).get("elements") or {}
        children = [p for p in (_post(e.get("node")) for e in (conn.get("edges") or [])) if p]
        return _listing(children, _after(conn))

    return None
