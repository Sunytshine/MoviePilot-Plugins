"""Base HTTP client with proxy support, retries, and clean HTML helpers."""
from __future__ import annotations

import os
import re
import threading
from typing import Any, Dict, Optional

import requests
from bs4 import BeautifulSoup

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)


class HttpClient:
    """Lightweight requests wrapper supporting MP proxy settings and cookies."""

    def __init__(
        self,
        proxy: Optional[str] = None,
        timeout: int = 15,
        use_mp_proxy: bool = True,
    ):
        self.timeout = timeout
        self._proxies = self._resolve_proxies(proxy, use_mp_proxy)
        self._local = threading.local()
        self._session_override: Optional[requests.Session] = None

    @property
    def session(self) -> requests.Session:
        """Return per-thread requests.Session (or explicit override if assigned)."""
        if self._session_override is not None:
            return self._session_override
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.headers.update(
                {
                    "User-Agent": DEFAULT_UA,
                    "Accept-Language": "zh-CN,zh;q=0.9,ja;q=0.8,en;q=0.7",
                }
            )
            if self._proxies:
                sess.proxies.update(self._proxies)
            self._local.session = sess
        return sess

    @session.setter
    def session(self, value: Optional[requests.Session]) -> None:
        self._session_override = value

    @staticmethod
    def _resolve_proxies(proxy: Optional[str], use_mp_proxy: bool) -> Optional[Dict[str, str]]:
        p = (proxy or "").strip()
        if not p and use_mp_proxy:
            try:
                from app.core.config import settings  # type: ignore

                mp_proxy = getattr(settings, "PROXY_HOST", None) or getattr(settings, "PROXY", None)
                if isinstance(mp_proxy, dict):
                    return mp_proxy
                if isinstance(mp_proxy, str) and mp_proxy.strip():
                    p = mp_proxy.strip()
            except Exception:
                pass
            if not p:
                p = os.environ.get("https_proxy") or os.environ.get("http_proxy") or ""
        if p:
            if not p.startswith("http"):
                p = f"http://{p}"
            return {"http": p, "https": p}
        return None

    def get(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        cookies: Optional[Dict[str, str]] = None,
        allow_redirects: bool = True,
    ) -> Optional[requests.Response]:
        try:
            resp = self.session.get(
                url,
                headers=headers,
                cookies=cookies,
                timeout=self.timeout,
                allow_redirects=allow_redirects,
            )
            if resp.status_code == 200:
                return resp
            return None
        except Exception:
            return None

    def get_json(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        cookies: Optional[Dict[str, str]] = None,
    ) -> Optional[Any]:
        resp = self.get(url, headers=headers, cookies=cookies)
        if not resp:
            return None
        try:
            return resp.json()
        except Exception:
            return None

    def post_json(
        self,
        url: str,
        payload: Dict[str, Any],
        headers: Optional[Dict[str, str]] = None,
        cookies: Optional[Dict[str, str]] = None,
    ) -> Optional[Any]:
        try:
            resp = self.session.post(
                url,
                json=payload,
                headers=headers,
                cookies=cookies,
                timeout=self.timeout,
            )
            if resp.status_code == 200:
                return resp.json()
            return None
        except Exception:
            return None

    def get_soup(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        cookies: Optional[Dict[str, str]] = None,
    ) -> Optional[BeautifulSoup]:
        resp = self.get(url, headers=headers, cookies=cookies)
        if not resp:
            return None
        resp.encoding = resp.apparent_encoding or "utf-8"
        return BeautifulSoup(resp.text, "lxml")


def clean_text(val: Optional[str]) -> str:
    if not val:
        return ""
    return re.sub(r"\s+", " ", val).strip()


def parse_cookie_string(cookie_str: str) -> Dict[str, str]:
    cookies: Dict[str, str] = {}
    if not cookie_str:
        return cookies
    for part in cookie_str.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k:
                cookies[k] = v
    return cookies

