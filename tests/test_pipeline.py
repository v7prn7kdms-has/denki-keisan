import json
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from autosite import analysis as an
from autosite import announce, commentary, gate, render, report

TODAY = date(2026, 11, 5)
CFG = {"site_name": "テスト", "site_url": "https://example.com", "operator": "運営", "tag": "abc-22"}
TOPICS = an.load_json("data/topics.json")
APPLIANCES = an.load_json("data/appliances.json")
PRODUCTS = an.fresh_products(TODAY)


def result(slug):
    topic = next(t for t in TOPICS if t["slug"] == slug)
    return topic, an.analyze(topic, PRODUCTS, APPLIANCES)


def article_html(slug="fridge-runtime"):
    topic, analysis = result(slug)
    return render.article(CFG, topic, analysis, commentary.fallback(analysis), "2026-11-05")


class FakeClient:
    def __init__(self, payload, stop="end_turn"):
        block = SimpleNamespace(type="text", text=json.dumps(payload, ensure_ascii=False))
        response = SimpleNamespace(stop_reason=stop, content=[block])
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: response))


class AnalysisTest(unittest.TestCase):
    def test_fridge_runtime_math(self):
        _, a = result("fridge-runtime")
        self.assertEqual(a["best"][1], "約51時間")  # 2048Wh * 0.85 / 34W = 51.2
        self.assertEqual(a["worst"][1], "約6時間")  # 230Wh * 0.85 / 34W = 5.75

    def test_capability_flags_low_output(self):
        _, a = result("dryer-output")
        self.assertEqual(a["count_ok"], "7機種")
        self.assertEqual(a["rows"][-1][2], "定格超過")

    def test_topic_capacity_filter(self):
        _, a = result("small-class-charges")
        self.assertTrue(all(p["capacity_wh"] <= 600 for p in a["products"]))
        self.assertEqual(a["rows"][-1][3], "約13回")  # 230Wh * 0.85 / 15Wh = 13.0

    def test_charge_speed_uses_published_times_only(self):
        _, a = result("charge-speed")
        self.assertTrue(all(p["ac_full_charge_min"] for p in a["products"]))
        self.assertEqual(a["best"][1], "約20.7Wh/分")  # 2048Wh / 99分

    def test_classes_cover_each_band(self):
        _, a = result("capacity-classes")
        self.assertEqual([r[0][:2] for r in a["rows"]], ["小型", "1k", "2k"])

    def test_scenario_breakdown_adds_up(self):
        _, a = result("home-shelter-day")
        self.assertEqual(a["breakdown"]["rows"][-1][3], "1026Wh")  # 34*24 + 10*6 + 50*3
        self.assertTrue(all(p["capacity_wh"] >= 1000 for p in a["products"]))

    def test_matrix_marks_by_rated_output(self):
        _, a = result("appliance-matrix")
        river = next(r for r in a["rows"] if r[0].startswith("EcoFlow RIVER 3"))
        self.assertEqual(river[2:], ["○", "○", "×", "×", "×", "×"])  # 300W
        self.assertIn("7機種", a["notes"][0])  # 定格1400W以上: 1kWh級4機種 + 2kWh級3機種
        self.assertTrue(commentary.numbers_allowed(commentary.fallback(a)["points"][0], a))

    def test_solar_skips_unpublished_values(self):
        _, a = result("solar-charging")
        self.assertEqual(len(a["rows"]), 5)
        self.assertIn("未確認", [r[2] for r in a["rows"]])
        self.assertEqual(a["rows"][-1][4], "約9.8日")  # 2048Wh / (100W*3h*0.7)

    def test_solar_text_says_shortest(self):
        _, a = result("solar-charging")
        first = commentary.fallback(a)["points"][0]
        self.assertTrue(first.startswith("公称の満充電時間が最も短いのは"))
        self.assertIn("約108分", first)

    def test_scenario_counts_charges(self):
        _, a = result("car-camping-night")
        self.assertEqual(a["breakdown"]["rows"][2][1:4], ["1回15Wh", "2回", "30Wh"])
        self.assertEqual(a["breakdown"]["rows"][-1][3], "470Wh")  # 50*8 + 10*4 + 15*2
        self.assertTrue(all(p["capacity_wh"] <= 1200 for p in a["products"]))
        self.assertEqual(a["breakdown"]["title"], "1晩に使う電力量の内訳")

    def test_decimal_capacity_is_not_rounded(self):
        _, a = result("small-class-charges")
        self.assertIn("268.8Wh", [r[1] for r in a["rows"]])

    def test_missing_specs_are_never_estimated(self):
        _, a = result("capacity-per-kg")
        self.assertNotIn("Jackery ポータブル電源 500 New", [r[0] for r in a["rows"]])

    def test_stale_products_are_dropped(self):
        self.assertEqual(an.fresh_products(date(2028, 1, 1)), [])


class CommentaryTest(unittest.TestCase):
    def test_unverified_number_falls_back(self):
        topic, a = result("fridge-runtime")
        text = commentary.write(topic, a, FakeClient({"points": ["約999時間動きます"], "caution": "目安です"}))
        self.assertEqual(text, commentary.fallback(a))

    def test_verified_text_is_used(self):
        topic, a = result("fridge-runtime")
        draft = {"points": ["容量が大きいほど長く動き、約29時間が目安です"], "caution": "目安です"}
        self.assertEqual(commentary.write(topic, a, FakeClient(draft)), draft)

    def test_refusal_falls_back(self):
        topic, a = result("fridge-runtime")
        text = commentary.write(topic, a, FakeClient({"points": [], "caution": ""}, stop="refusal"))
        self.assertEqual(text, commentary.fallback(a))


class ReportTest(unittest.TestCase):
    def test_remaining_topics_skip_published(self):
        left = report.remaining_topics([{"slug": "fridge-runtime"}], TODAY)
        self.assertNotIn("fridge-runtime", [t["slug"] for t in left])
        self.assertEqual(len(left), len(TOPICS) - 1)

    def test_first_stale_date(self):
        self.assertEqual(report.stale_dates(TODAY)[0][0], date(2027, 5, 4))


class StaleTextTest(unittest.TestCase):
    def test_changed_table_invalidates_saved_text(self):
        _, a = result("fridge-runtime")
        changed = dict(a, rows=a["rows"][:-1])
        self.assertNotEqual(an.facts_key(a), an.facts_key(changed))


class GateTest(unittest.TestCase):
    def test_clean_article_passes(self):
        self.assertEqual(gate.check_page("a.html", article_html(), "abc-22"), [])

    def test_blocks_violations(self):
        for bad in ["12,800円", "★4.5", "最強のモデル", "実際に使ってみた"]:
            html = article_html().replace("</article>", f"<p>{bad}</p></article>")
            self.assertTrue(gate.check_page("a.html", html, "abc-22"), bad)

    def test_blocks_missing_disclosure(self):
        html = article_html().replace("は適格販売により収入を得ています", "")
        self.assertTrue(gate.check_page("a.html", html, "abc-22"))

    def test_blocks_untagged_link(self):
        html = article_html().replace("tag=abc-22", "tag=other-22")
        self.assertTrue(gate.check_page("a.html", html, "abc-22"))

    def test_blocks_duplicate_articles(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp) / "articles"
            folder.mkdir()
            (folder / "a.html").write_text(article_html(), encoding="utf-8")
            (folder / "b.html").write_text(article_html(), encoding="utf-8")
            self.assertTrue(any("too similar" in p for p in gate.check_site(tmp, "abc-22")))


class BeforeRegistrationTest(unittest.TestCase):
    def setUp(self):
        topic, analysis = result("fridge-runtime")
        self.cfg = dict(CFG, tag="")
        self.html = render.article(self.cfg, topic, analysis, commentary.fallback(analysis), "2026-11-05")

    def test_no_amazon_link_or_affiliate_claim(self):
        self.assertNotIn("amazon.co.jp", self.html)
        self.assertNotIn("適格販売", self.html)
        self.assertNotIn("プロモーション", self.html)
        self.assertEqual(gate.check_page("a.html", self.html, ""), [])

    def test_about_page_makes_no_affiliate_claim(self):
        self.assertNotIn("適格販売", render.about(self.cfg))

    def test_gate_blocks_amazon_link_without_tag(self):
        self.assertTrue(gate.check_page("a.html", article_html(), ""))


class LinkAndPostTest(unittest.TestCase):
    def test_verification_tag_only_on_home(self):
        cfg = dict(CFG, google_verification="abc123")
        self.assertIn('name="google-site-verification" content="abc123"', render.home(cfg, [], PRODUCTS))
        self.assertNotIn("google-site-verification", render.about(cfg))
        self.assertNotIn("google-site-verification", render.home(CFG, [], PRODUCTS))

    def test_home_canonical_matches_sitemap(self):
        self.assertIn('rel="canonical" href="https://example.com/"', render.home(CFG, [], PRODUCTS))

    def test_search_link_needs_no_asin(self):
        url = render.amazon_url(PRODUCTS[0], "abc-22")
        self.assertTrue(url.startswith("https://www.amazon.co.jp/s?k="))
        self.assertTrue(url.endswith("&tag=abc-22"))

    def test_post_facet_uses_byte_offsets(self):
        url = "https://example.com/articles/a.html"
        post = announce.build_post("冷蔵庫", url, "2026-11-05T00:00:00Z")
        index = post["facets"][0]["index"]
        self.assertEqual(post["text"].encode("utf-8")[index["byteStart"]:index["byteEnd"]].decode("utf-8"), url)
        self.assertTrue(post["text"].startswith("【PR】"))


if __name__ == "__main__":
    unittest.main()
