"""Parsers against trimmed real responses saved on 2026-11-28. If a feed changes format,
re-save a response into tests/fixtures and update the parser."""
import json
import pathlib

import pytest

from scalper.sources import (BinanceAnnouncements, EastMoney, Foresight, Jin10, NewsItem, Odaily, Sina724,
                             TelegramChannel, WallStreetCN, clean_text, cst_to_epoch)

FIX = pathlib.Path(__file__).parent / "fixtures"
NOV_2026 = (1793491200, 1796083200)  # 2026-11-01 .. 2026-12-01 UTC


def load(name):
    path = FIX / name
    return json.loads(path.read_text("utf-8")) if name.endswith(".json") else path.read_text("utf-8")


CASES = [
    (Jin10(), "jin10.json", 3),  # 3 flashes; the promo article (type 2) is dropped
    (Sina724(), "sina.json", 3),
    (EastMoney(), "eastmoney.json", 3),
    (WallStreetCN(), "wscn.json", 3),
    (Foresight(), "foresight.json", 3),
    (Odaily(), "odaily.xml", 3),
    (BinanceAnnouncements(48, "listing"), "binance_cms.json", 3),
    (TelegramChannel("wublockchainenglish"), "telegram.html", 3),
]


@pytest.mark.parametrize("source,fixture,expected", CASES, ids=[c[0].name for c in CASES])
def test_parse_fixture(source, fixture, expected):
    items = source.parse(load(fixture))
    assert len(items) == expected
    for it in items:
        assert isinstance(it, NewsItem)
        assert it.source == source.name and it.source_id
        assert NOV_2026[0] < it.published_at < NOV_2026[1]
        assert it.headline and "<" not in it.headline and "<p>" not in it.body
    assert len({it.uid for it in items}) == len(items)


def test_jin10_headline_from_brackets():
    item = Jin10().parse(load("jin10.json"))[0]
    assert item.title == ""
    assert item.body.startswith("【") and item.headline == item.body[1:item.body.index("】")]


def test_cst_conversion():
    assert cst_to_epoch("2026-11-28 10:27:38") == 1795832858.0  # 02:27:38 UTC


def test_clean_text():
    assert clean_text("<p>a&amp;b</p>\n<br/> c") == "a&b c"


def test_text_for_llm_prepends_title_once():
    it = NewsItem("x", "1", 0, title="标题", body="正文内容")
    assert it.text_for_llm() == "标题\n正文内容"
    it2 = NewsItem("x", "2", 0, title="标题", body="【标题】正文内容")
    assert it2.text_for_llm() == "【标题】正文内容"
