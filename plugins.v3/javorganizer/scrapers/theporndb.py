"""Optional API-key-backed Japanese video metadata source."""
from __future__ import annotations

import re
from urllib.parse import quote, unquote, urlencode, urlsplit

from ..models import ActorInfo, JavMetadata
from .base import HttpClient, clean_text

SOURCE = "theporndb"
API = "https://api.theporndb.net"
_CODE_FIELDS = ("sku", "code", "catalog_id", "product_id", "product_code")


def _dict(value):
    return value if isinstance(value, dict) else {}


def _rows(value):
    return value[:30] if isinstance(value, list) else []


def _text(value):
    return clean_text(value[:6000]) if isinstance(value, str) else ""


def _media(value):
    values = ((value.get("large"), value.get("medium"), value.get("url")) if isinstance(value, dict) else (value,))
    for item in values:
        if not isinstance(item, str) or len(item) > 2048:
            continue
        try:
            url = urlsplit(item)
            host = url.hostname or ""
            if (url.scheme == "https" and not url.username and not url.password and url.port in (None, 443)
                    and (host == "theporndb.net" or host.endswith(".theporndb.net")) and not any(c.isspace() for c in item)):
                return item
        except ValueError:
            continue
    return ""


def _key(value):
    return re.sub(r"[\s_\-]", "", str(value or "").upper())


def _match_rank(row, number):
    keys = [_key(row.get(field)) for field in _CODE_FIELDS if row.get(field)]
    if keys:
        return 2 if _key(number) in keys else 0
    code = r"[-_\s]*".join(re.escape(part) for part in re.split(r"[-_\s]+", number))
    pattern = re.compile(r"(?<![A-Z0-9])" + code + r"(?![A-Z0-9])", re.I | re.ASCII)
    for field in ("title", "slug", "url"):
        if pattern.search(unquote(_text(row.get(field)))):
            return 1
    return 0


def _data(client, path, api_key):
    # The key applies only to this fixed HTTPS endpoint, never to artwork or redirects.
    response = client.get(API + path, headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
                          allow_redirects=False)
    if response is None or len(response.content) > 2 * 1024 * 1024:
        return None
    try:
        return _dict(response.json()).get("data")
    except (TypeError, ValueError):
        return None


def scrape(client: HttpClient, number: str, api_key: str) -> JavMetadata | None:
    token = api_key.strip()
    if not token or len(token) > 2048 or any(c.isspace() for c in token):
        return None
    # Keep the provider's default pagination (NGi notes oversized requests fail).
    data = _data(client, "/jav?" + urlencode({"parse": number}), token)
    ranked = [(rank, row) for row in _rows(data) if isinstance(row, dict) and (rank := _match_rank(row, number))]
    if not ranked:
        return None
    best_rank = max(rank for rank, _ in ranked)
    best = [row for rank, row in ranked if rank == best_rank]
    if len(best) != 1:
        return None
    row = best[0]
    identity = str(row.get("id") or "")
    if re.fullmatch(r"[a-fA-F0-9-]{1,64}", identity) and not (row.get("performers") and row.get("description")):
        detail = _dict(_data(client, "/jav/" + quote(identity, safe=""), token))
        if str(detail.get("id") or "") == identity and (
            not any(detail.get(field) for field in _CODE_FIELDS) or _match_rank(detail, number)
        ):
            row = {**row, **{key: value for key, value in detail.items() if value}}

    title = _text(row.get("title"))
    if not title:
        return None
    actors = []
    for entry in _rows(row.get("performers")):
        entry = _dict(entry)
        person = _dict(entry.get("parent")) or _dict(entry.get("performer")) or entry
        name = _text(person.get("name") or entry.get("name"))
        if name:
            actors.append(ActorInfo(name=name, thumb=_media(person.get("face")) or _media(person.get("image")),
                                    role=_text(entry.get("role")) or "演员"))
    studio = _text(_dict(row.get("site")).get("name") or _dict(row.get("studio")).get("name"))
    date = _text(row.get("date") or row.get("release_date"))[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        date = ""

    def names(items):
        return list(dict.fromkeys(
            name for item in _rows(items) if (name := _text(item if isinstance(item, str) else _dict(item).get("name")))
        ))

    poster = _media(row.get("posters")) or _media(row.get("poster"))
    backdrop = _media(row.get("background")) or _media(row.get("background_back"))
    return JavMetadata(
        number=number.upper(), title=title, original_title=title, plot=_text(row.get("description")),
        release_date=date, year=date[:4], studio=studio, maker=studio,
        director=", ".join(names(row.get("directors"))), actors=actors, genres=names(row.get("tags")),
        cover_url=backdrop, poster_url=poster, source=SOURCE, sources_used=[SOURCE],
    )
