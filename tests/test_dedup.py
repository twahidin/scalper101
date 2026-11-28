from scalper.dedup import Deduper, normalize


def test_normalize_strips_datelines_and_punctuation():
    assert normalize("金十数据11月28日讯，央行：下调存款准备金率0.5个百分点！") == "央行下调存款准备金率05个百分点"


def test_same_story_on_two_feeds_is_duplicate():
    d = Deduper()
    assert d.check("sina:1", "sina", "加拿大首份林业战略将美国关税列为关键挑战", 100.0) is None
    assert d.check("eastmoney:9", "eastmoney", "加拿大首份林业战略将美国关税列为关键挑战", 104.0) == "sina:1"


def test_longer_variant_still_matches_and_chains_to_root():
    d = Deduper()
    d.check("jin10:1", "jin10", "中国人民银行决定下调金融机构存款准备金率0.5个百分点", 0.0)
    assert d.check("wscn:2", "wallstreetcn", "央行：中国人民银行决定下调金融机构存款准备金率0.5个百分点，释放长期资金约1万亿元", 3.0) == "jin10:1"
    assert d.check("sina:3", "sina", "央行：下调金融机构存款准备金率0.5个百分点，释放长期资金约1万亿元", 5.0) == "jin10:1"


def test_different_stories_are_not_duplicates():
    d = Deduper()
    d.check("a:1", "a", "香港证监会批准首批以太坊现货ETF质押功能", 0.0)
    assert d.check("b:1", "b", "美国11月非农就业人口增加22万人，高于预期", 1.0) is None


def test_same_source_never_dedupes_itself_and_window_expires():
    d = Deduper(window_s=60)
    d.check("a:1", "a", "比特币突破十万美元关口创历史新高", 0.0)
    assert d.check("a:2", "a", "比特币突破十万美元关口创历史新高", 1.0) is None
    assert d.check("b:1", "b", "比特币突破十万美元关口创历史新高", 120.0) is None  # a:1 expired; a:2 too (t=1)


def test_short_headlines_are_not_matched():
    d = Deduper()
    d.check("a:1", "a", "快讯", 0.0)
    assert d.check("b:1", "b", "快讯", 1.0) is None
