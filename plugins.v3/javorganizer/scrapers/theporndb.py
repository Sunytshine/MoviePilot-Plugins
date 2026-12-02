"""ThePornDB JAV metadata scraper using a user supplied API key."""
from __future__ import annotations

import re
from typing import Optional
from urllib.parse import quote

from ..models import ActorInfo, JavMetadata
from .base import HttpClient


API_ROOT = "https://api.theporndb.net"


def _number_key(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", value.upper())


def _image(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return str(value.get("large") or value.get("full") or value.get("medium") or "")
    return ""


def scrape(client: HttpClient, number: str, api_key: str) -> Optional[JavMetadata]:
    if not api_key.strip():
        return None
    headers = {"Authorization": f"Bearer {api_key.strip()}", "Accept": "application/json"}
    url = f"{API_ROOT}/jav?parse={quote(number)}&hash=&year="
    payload = client.get_json(url, headers=headers)
    candidates = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(candidates, list):
        return None
    target = _number_key(number)
    candidate = next(
        (
            item for item in candidates
            if isinstance(item, dict) and any(
                _number_key(str(item.get(field) or "")) == target
                for field in ("code", "number", "title")
            )
        ),
        None,
    )
    if candidate is None:
        candidate = next(
            (
                item for item in candidates if isinstance(item, dict)
                and re.search(rf"(?<![A-Z0-9]){re.escape(number)}(?![A-Z0-9])", str(item.get("title") or ""), re.I)
            ),
            None,
        )
    if candidate is None and len(candidates) == 1 and isinstance(candidates[0], dict):
        candidate = candidates[0]
    if not candidate or not candidate.get("id"):
        return None
    detail = client.get_json(f"{API_ROOT}/jav/{quote(str(candidate['id']))}", headers=headers)
    data = detail.get("data") if isinstance(detail, dict) else None
    if not isinstance(data, dict) or not data.get("title"):
        return None
    site = data.get("site") if isinstance(data.get("site"), dict) else {}
    actors = []
    for item in data.get("performers") or []:
        if not isinstance(item, dict):
            continue
        person = item.get("parent") if isinstance(item.get("parent"), dict) else item
        if person.get("name"):
            actors.append(ActorInfo(name=str(person["name"]), thumb=str(person.get("face") or person.get("image") or ""), role="女优"))
    date = str(data.get("date") or "")[:10]
    tags = [str(tag["name"]) for tag in data.get("tags") or [] if isinstance(tag, dict) and tag.get("name")]
    directors = [str(person["name"]) for person in data.get("directors") or [] if isinstance(person, dict) and person.get("name")]
    try:
        rating = float(data.get("rating") or 0)
    except (ValueError, TypeError):
        rating = 0
    return JavMetadata(
        number=number.upper(), title=str(data["title"]), original_title=str(data["title"]),
        plot=str(data.get("description") or ""), release_date=date, year=date[:4],
        director=", ".join(directors), studio=str(site.get("name") or ""),
        maker=str(site.get("name") or ""), actors=actors, genres=tags,
        cover_url=_image(data.get("background")) or _image(data.get("background_back")),
        poster_url=_image(data.get("posters")) or _image(data.get("poster")),
        rating=rating, source="theporndb",
        source_url=f"https://theporndb.net/jav/{candidate['id']}",
        sources_used=["theporndb"],
    )
