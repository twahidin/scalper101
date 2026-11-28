"""News sources. Each source has a pure `parse(payload)` (tested against saved responses)
and an async `fetch(client)` that downloads and parses the latest items."""
from __future__ import annotations

import base64
import calendar
import html
import json
import re
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import feedparser
import httpx
from bs4 import BeautifulSoup

CST = timezone(timedelta(hours=8))  # China Standard Time, used by most Chinese feeds
BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0 Safari/537.36"
)

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_HEADLINE_RE = re.compile(r"^\s*【([^】]{2,200})】")


def clean_text(text: str | None) -> str:
    """Strip HTML tags/entities and collapse whitespace."""
    if not text:
        return ""
    text = html.unescape(_TAG_RE.sub(" ", text))
    return _WS_RE.sub(" ", text).strip()


def cst_to_epoch(stamp: str) -> float:
    return datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=CST).timestamp()


@dataclass
class NewsItem:
    source: str
    source_id: str
    published_at: float  # epoch seconds, as stamped by the source
    title: str
    body: str
    url: str = ""
    important: bool = False
    tags: list[str] = field(default_factory=list)

    @property
    def uid(self) -> str:
        return f"{self.source}:{self.source_id}"

    @property
    def headline(self) -> str:
        """Short headline: explicit title, else the 【...】 lead of the body, else its start."""
        if self.title:
            return self.title
        m = _HEADLINE_RE.match(self.body)
        if m:
            return m.group(1).strip()
        return self.body[:80]

    def text_for_llm(self, max_chars: int = 600) -> str:
        body = self.body
        if self.title and not body.startswith(self.title) and f"【{self.title}】" not in body:
            body = f"{self.title}\n{body}" if body else self.title
        return body[:max_chars]


class Source:
    name: str = ""
    url: str = ""
    poll_interval_s: float = 5.0
    headers: dict[str, str] = {}

    async def fetch(self, client: httpx.AsyncClient) -> list[NewsItem]:
        resp = await client.get(self.url, headers={"User-Agent": BROWSER_UA, **self.headers})
        resp.raise_for_status()
        return self.parse(self.decode(resp))

    def decode(self, resp: httpx.Response):
        return resp.json()

    def parse(self, payload) -> list[NewsItem]:  # pragma: no cover - abstract
        raise NotImplementedError


class Jin10(Source):
    """金十数据 flash news (macro + China). Type 0 = flash, 1 = data release, 2 = promo article."""

    name = "jin10"
    url = "https://flash-api.jin10.com/get_flash_list?channel=-8200&vip=1"
    poll_interval_s = 3.0
    # Public app id used by jin10.com's own web client.
    headers = {"x-app-id": "bVBF4FyRTn5NJF5n", "x-version": "1.0.0"}

    def parse(self, payload) -> list[NewsItem]:
        out = []
        for it in payload.get("data") or []:
            if it.get("type") == 2 or (it.get("extras") or {}).get("ad"):
                continue
            data = it.get("data") or {}
            if it.get("type") == 1:
                parts = [str(data.get(k)) for k in ("country", "name", "time_period", "unit") if data.get(k)]
                nums = {k: data.get(k) for k in ("actual", "consensus", "previous") if data.get(k) not in (None, "")}
                body = " ".join(parts) + (" " + json.dumps(nums, ensure_ascii=False) if nums else "")
                title = ""
            else:
                body = clean_text(data.get("content"))
                title = clean_text(data.get("title"))
            if not body and not title:
                continue
            out.append(NewsItem(
                source=self.name, source_id=str(it["id"]), published_at=cst_to_epoch(it["time"]),
                title=title, body=body, url=f"https://flash.jin10.com/detail/{it['id']}",
                important=bool(it.get("important")),
            ))
        return out


class Sina724(Source):
    """新浪财经 7x24."""

    name = "sina"
    url = "https://zhibo.sina.com.cn/api/zhibo/feed?page=1&page_size=20&zhibo_id=152&tag_id=0&type=0"
    poll_interval_s = 5.0

    def parse(self, payload) -> list[NewsItem]:
        feed = (((payload.get("result") or {}).get("data") or {}).get("feed") or {}).get("list") or []
        out = []
        for it in feed:
            if int(it.get("is_delete") or 0):
                continue
            body = clean_text(it.get("rich_text"))
            if not body:
                continue
            out.append(NewsItem(
                source=self.name, source_id=str(it["id"]), published_at=cst_to_epoch(it["create_time"]),
                title="", body=body, url=it.get("docurl") or "",
                important=bool(int(it.get("is_focus") or 0)),
                tags=[t.get("name", "") for t in it.get("tag") or []],
            ))
        return out


class EastMoney(Source):
    """东方财富 7x24."""

    name = "eastmoney"
    url = ("https://np-weblist.eastmoney.com/comm/web/getFastNewsList?client=web&biz=web_724"
           "&fastColumn=102&sortEnd=&pageSize=20&req_trace=1")
    poll_interval_s = 5.0

    def parse(self, payload) -> list[NewsItem]:
        out = []
        for it in (payload.get("data") or {}).get("fastNewsList") or []:
            title = clean_text(it.get("title"))
            body = clean_text(it.get("summary")) or title
            out.append(NewsItem(
                source=self.name, source_id=str(it["code"]), published_at=cst_to_epoch(it["showTime"]),
                title=title, body=body, url=f"https://finance.eastmoney.com/a/{it['code']}.html",
                important=bool(it.get("titleColor")),
            ))
        return out


class WallStreetCN(Source):
    """华尔街见闻 live feed (via its awtmt.com API host)."""

    name = "wallstreetcn"
    url = "https://api-one-wscn.awtmt.com/apiv1/content/lives?channel=global-channel&limit=20"
    poll_interval_s = 3.0

    def parse(self, payload) -> list[NewsItem]:
        out = []
        for it in (payload.get("data") or {}).get("items") or []:
            body = clean_text(it.get("content_text") or it.get("content"))
            title = clean_text(it.get("title"))
            if not body and not title:
                continue
            out.append(NewsItem(
                source=self.name, source_id=str(it["id"]), published_at=float(it["display_time"]),
                title=title, body=body or title, url=it.get("uri") or "",
                important=(it.get("score") or 1) >= 2,
            ))
        return out


class Odaily(Source):
    """Odaily 星球日报 crypto newsflash (RSS)."""

    name = "odaily"
    url = "https://rss.odaily.news/rss/newsflash"
    poll_interval_s = 10.0

    def decode(self, resp: httpx.Response):
        return resp.text

    def parse(self, payload) -> list[NewsItem]:
        out = []
        for e in feedparser.parse(payload).entries:
            link = e.get("link", "")
            sid = link.rstrip("/").rsplit("/", 1)[-1] or e.get("id", link)
            ts = e.get("published_parsed")
            if not ts:
                continue
            out.append(NewsItem(
                source=self.name, source_id=str(sid), published_at=float(calendar.timegm(ts)),
                title=clean_text(e.get("title")), body=clean_text(e.get("description")), url=link,
            ))
        return out


class Foresight(Source):
    """Foresight News (crypto). The list is zlib-compressed, base64-encoded JSON."""

    name = "foresight"
    url = "https://api.foresightnews.pro/v1/news?page=1&size=20"
    poll_interval_s = 5.0

    @staticmethod
    def decode_list(blob):
        if isinstance(blob, list):
            return blob
        return json.loads(zlib.decompress(base64.b64decode(blob)))

    def parse(self, payload) -> list[NewsItem]:
        out = []
        for it in self.decode_list((payload.get("data") or {}).get("list") or []):
            title = clean_text(it.get("title"))
            body = clean_text(it.get("brief") or it.get("content")) or title
            out.append(NewsItem(
                source=self.name, source_id=str(it["id"]), published_at=float(it["published_at"]),
                title=title, body=body, url=f"https://foresightnews.pro/news/detail/{it['id']}",
                important=bool(it.get("is_important")),
                tags=[t.get("name", "") for t in it.get("tags") or []],
            ))
        return out


class BinanceAnnouncements(Source):
    """Binance announcements. Catalog 48 = new listings, 161 = delistings."""

    poll_interval_s = 15.0

    def __init__(self, catalog_id: int = 48, label: str = "listing"):
        self.catalog_id = catalog_id
        self.name = f"binance_{label}"
        self.url = ("https://www.binance.com/bapi/composite/v1/public/cms/article/list/query"
                    f"?type=1&catalogId={catalog_id}&pageNo=1&pageSize=10")

    def parse(self, payload) -> list[NewsItem]:
        out = []
        for cat in (payload.get("data") or {}).get("catalogs") or []:
            for a in cat.get("articles") or []:
                title = clean_text(a.get("title"))
                out.append(NewsItem(
                    source=self.name, source_id=str(a["code"]), published_at=a["releaseDate"] / 1000.0,
                    title=title, body=title,
                    url=f"https://www.binance.com/en/support/announcement/{a['code']}", important=True,
                ))
        return out


class TelegramChannel(Source):
    """Public Telegram channel via its t.me/s/ web preview (e.g. Wu Blockchain)."""

    poll_interval_s = 15.0

    def __init__(self, channel: str):
        self.channel = channel
        self.name = f"tg_{channel}"
        self.url = f"https://t.me/s/{channel}"

    def decode(self, resp: httpx.Response):
        return resp.text

    def parse(self, payload) -> list[NewsItem]:
        soup = BeautifulSoup(payload, "lxml")
        out = []
        for msg in soup.select("div.tgme_widget_message[data-post]"):
            text_el = msg.select_one(".tgme_widget_message_text")
            time_el = msg.select_one("time[datetime]")
            if text_el is None or time_el is None:
                continue
            body = clean_text(text_el.get_text(" "))
            if not body:
                continue
            post = msg["data-post"]
            published = datetime.fromisoformat(time_el["datetime"]).timestamp()
            out.append(NewsItem(
                source=self.name, source_id=post.rsplit("/", 1)[-1], published_at=published,
                title="", body=body, url=f"https://t.me/{post}",
            ))
        return out


def default_sources() -> list[Source]:
    return [
        Jin10(), WallStreetCN(), Sina724(), EastMoney(), Foresight(), Odaily(),
        BinanceAnnouncements(48, "listing"), BinanceAnnouncements(161, "delisting"),
        TelegramChannel("wublockchainenglish"),
    ]
