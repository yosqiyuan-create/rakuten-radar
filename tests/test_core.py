"""楽天レーダーの処理本体のテスト（楽天APIには実際にはつながず、応答を模擬します）。

実行: python3 -m unittest discover -s tests -v
"""
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import radar_core as core  # noqa: E402

SAMPLE = {
    "count": 123, "page": 1, "hits": 5,
    "items": [
        {"itemName": "【新品未開封】テラスタルフェスex BOX", "itemPrice": 15800, "itemUrl": "https://item.rakuten.co.jp/a/1/",
         "shopName": "A店", "shopCode": "a", "itemCode": "a:1", "postageFlag": 1, "availability": 1},
        {"itemName": "テラスタルフェスex BOX シュリンク付", "itemPrice": 14980, "itemUrl": "https://item.rakuten.co.jp/b/2/",
         "shopName": "B店", "shopCode": "b", "itemCode": "b:2", "postageFlag": 0, "availability": 1},
        {"itemName": "テラスタルフェスex 1BOX", "itemPrice": 16500, "itemUrl": "https://item.rakuten.co.jp/c/3/",
         "shopName": "C店", "shopCode": "c", "itemCode": "c:3", "postageFlag": 0, "availability": 1},
    ],
}
SETTINGS = {"applicationId": "11111111-2222-3333-4444-555555555555", "accessKey": "pk_secretsecret", "refererUrl": "https://example.com/"}


class FakeRes(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["RAKUTEN_RADAR_HOME"] = self.tmp.name
        self.con = core.connect()

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()


class TestSearch(Base):
    def test_request_and_parse(self):
        seen = {}

        def opener(req):
            seen["url"] = req.full_url
            seen["headers"] = dict(req.header_items())
            return FakeRes(json.dumps(SAMPLE).encode())

        res = core.search(SETTINGS, "テラスタルフェスex BOX", "中古 ジャンク", 5000, opener=opener)
        self.assertTrue(seen["url"].startswith(core.RAKUTEN_ENDPOINT + "?"))
        for part in ("applicationId=", "accessKey=pk_secretsecret", "sort=%2BitemPrice", "hits=5", "availability=1",
                     "NGKeyword=", "minPrice=5000", "formatVersion=2"):
            self.assertIn(part, seen["url"])
        self.assertEqual(seen["headers"].get("Referer"), "https://example.com/")
        self.assertEqual([x["price"] for x in res["items"]], [14980, 15800, 16500])  # 安い順
        self.assertEqual(res["items"][0]["postage"], "送料込み")
        self.assertEqual(res["items"][1]["postage"], "送料別")
        self.assertEqual(res["count"], 123)

    def test_http_error_is_full_text_and_masked(self):
        def opener(req):
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {},
                                         io.BytesIO(b'{"errors":{"errorCode":403,"errorMessage":"HTTP_REFERRER_NOT_ALLOWED"}}'))
        with self.assertRaises(core.RadarError) as cm:
            core.search(SETTINGS, "x", opener=opener)
        self.assertIn("HTTP 403", str(cm.exception))
        self.assertIn("HTTP_REFERRER_NOT_ALLOWED", cm.exception.detail)
        self.assertIn("登録したサイトURL", cm.exception.detail)
        self.assertNotIn("pk_secretsecret", cm.exception.detail)

    def test_api_error_json(self):
        body = {"error": "wrong_parameter", "error_description": "specify valid applicationId"}
        with self.assertRaises(core.RadarError) as cm:
            core.search(SETTINGS, "x", opener=lambda r: FakeRes(json.dumps(body).encode()))
        self.assertIn("wrong_parameter", str(cm.exception))


class TestRun(Base):
    def test_missing_settings_does_not_fetch(self):
        core.add_product(self.con, "テスト")
        logs = []
        res = core.run_fetch(core.list_products(self.con), "daily", logs.append, settings={"applicationId": "", "accessKey": ""},
                             search_fn=lambda *a: self.fail("呼ばれてはいけない"))
        self.assertTrue(res["skipped"])
        self.assertIn("設定が必要です", logs[0])
        self.assertEqual(logs[-1], "終了")

    def test_run_records_top5_and_history(self):
        pid = core.add_product(self.con, "テラスタルフェスex BOX")
        p2 = core.add_product(self.con, "壊れる商品")
        logs = []

        def fake(settings, kw, ng, mn):
            if kw == "壊れる商品":
                raise core.RadarError("楽天APIがエラーを返しました（HTTP 429 Too Many Requests）", "too_many_requests")
            return core.search(settings, kw, ng, mn, opener=lambda r: FakeRes(json.dumps(SAMPLE).encode()))

        r = core.run_fetch(core.list_products(self.con), "manual", logs.append, SETTINGS, fake, sleep=lambda s: None)
        self.assertEqual((r["ok"], r["error"]), (1, 1))
        self.assertEqual(logs[-1], "終了")
        self.assertTrue(any("HTTP 429" in l for l in logs))
        sm = core.product_summary(self.con, pid)
        self.assertEqual(sm["current"], 14980)
        self.assertIsNone(sm["diff"])
        self.assertTrue(core.product_summary(self.con, p2)["last_error"])
        # 2回目は値下がり → 前回との差。上書きせず履歴が積まれる
        cheaper = json.loads(json.dumps(SAMPLE))
        cheaper["items"][1]["itemPrice"] = 13900
        core.run_fetch([core.list_products(self.con)[0]], "manual", logs.append, SETTINGS,
                       lambda s, kw, ng, mn: core.search(s, kw, opener=lambda r: FakeRes(json.dumps(cheaper).encode())),
                       sleep=lambda s: None)
        sm = core.product_summary(self.con, pid)
        self.assertEqual((sm["current"], sm["previous"], sm["diff"]), (13900, 14980, -1080))
        self.assertEqual(len(core.ok_fetches(self.con, pid)), 2)
        n = self.con.execute("SELECT COUNT(*) FROM observations WHERE product_id=?", (pid,)).fetchone()[0]
        self.assertEqual(n, 6)


class TestDue(Base):
    def _fetch_at(self, pid, when, ok=True):
        p = self.con.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        core.record_fetch(self.con, None, p, {"count": 1, "items": []} if ok else None,
                          error="" if ok else "x", at=when.isoformat(timespec="seconds"))

    def test_daily_rules(self):
        pid = core.add_product(self.con, "A")
        tz = datetime.now().astimezone().tzinfo
        d = datetime(2026, 12, 8, 6, 59, tzinfo=tz)
        self.assertEqual(core.products_due(self.con, d), [])                       # 7時前は取らない
        self.assertEqual(len(core.products_due(self.con, d.replace(hour=7, minute=0))), 1)  # 7時で対象
        # 前日の夜に取っていても、今日の7時以降の分が無ければ対象（スリープ明け・起動時の取り逃し）
        self._fetch_at(pid, datetime(2026, 12, 7, 22, 0, tzinfo=tz))
        self.assertEqual(len(core.products_due(self.con, datetime(2026, 12, 8, 13, 0, tzinfo=tz))), 1)
        # 今日7時前の「今すぐ取る」は今日の分に数えない
        self._fetch_at(pid, datetime(2026, 12, 8, 6, 30, tzinfo=tz))
        self.assertEqual(len(core.products_due(self.con, datetime(2026, 12, 8, 13, 0, tzinfo=tz))), 1)
        # 失敗した直後は30分あける
        self._fetch_at(pid, datetime(2026, 12, 8, 13, 0, tzinfo=tz), ok=False)
        self.assertEqual(core.products_due(self.con, datetime(2026, 12, 8, 13, 10, tzinfo=tz)), [])
        self.assertEqual(len(core.products_due(self.con, datetime(2026, 12, 8, 13, 31, tzinfo=tz))), 1)
        # 成功したら今日はもう取らない
        self._fetch_at(pid, datetime(2026, 12, 8, 13, 31, tzinfo=tz))
        self.assertEqual(core.products_due(self.con, datetime(2026, 12, 8, 23, 0, tzinfo=tz)), [])
        # 監視から外した商品は対象外
        core.remove_product(self.con, pid)
        self.assertEqual(core.products_due(self.con, datetime(2026, 12, 9, 8, 0, tzinfo=tz)), [])


class TestJson(Base):
    def _fill(self):
        pid = core.add_product(self.con, "テラスタルフェスex BOX", model="SV8a")
        p = self.con.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        res = {"count": 3, "items": core.parse_items(SAMPLE)}
        tz = datetime.now().astimezone().tzinfo
        core.record_fetch(self.con, None, p, res, at=datetime(2026, 12, 7, 7, 0, tzinfo=tz).isoformat())
        core.record_fetch(self.con, None, p, res, at=datetime(2026, 12, 7, 15, 0, tzinfo=tz).isoformat())
        core.record_fetch(self.con, None, p, res, at=datetime(2026, 12, 8, 7, 0, tzinfo=tz).isoformat())
        return pid

    def test_export_matches_datagura_market_record(self):
        self._fill()
        data = core.export_data(self.con)
        self.assertEqual(data["app"], "rakuten-radar")
        self.assertNotIn("formatName", data)  # datagura にすると丸ごと復元扱いになるため付けない
        recs = data["records"]
        self.assertEqual(len(recs), 2)  # 日ごとに最安値1件
        r = recs[0]
        for k in ("id", "source", "name", "model", "price", "sold", "firstSeen", "soldDate", "seller", "url"):
            self.assertIn(k, r)
        self.assertEqual((r["source"], r["name"], r["model"], r["price"], r["sold"], r["firstSeen"], r["seller"]),
                         ("楽天", "テラスタルフェスex BOX", "SV8a", 14980, False, "2026-12-07", "B店"))
        self.assertEqual(len(core.export_data(self.con, all_ranks=True)["records"]), 9)

    def test_roundtrip_import(self):
        self._fill()
        data = json.loads(json.dumps(core.export_data(self.con)))
        os.environ["RAKUTEN_RADAR_HOME"] = tempfile.mkdtemp(dir=self.tmp.name)
        con2 = core.connect()
        r = core.import_data(con2, data)
        self.assertEqual((r["products"], r["fetches"], r["observations"]), ([1, 0], [3, 0], [9, 0]))
        r = core.import_data(con2, data)  # 2回目は全部重複
        self.assertEqual((r["products"], r["fetches"], r["observations"]), ([0, 1], [0, 3], [0, 9]))
        pid = core.list_products(con2)[0]["id"]
        self.assertEqual(core.product_summary(con2, pid)["current"], 14980)
        con2.close()

    def test_import_records_only(self):
        recs = [{"id": "x1", "source": "楽天", "name": "商品X", "price": 1200, "firstSeen": "2026-12-01", "seller": "S"},
                {"id": "x2", "source": "メルカリ売れた", "name": "商品X", "price": 900, "firstSeen": "2026-12-01"}]
        r = core.import_data(self.con, {"records": recs})
        self.assertEqual(r["observations"], [1, 0])
        self.assertEqual(len(r["skipped"]), 1)
        # 時差の無い日時でも、毎朝の判定が落ちない
        core.add_product(self.con, "Y")
        core.products_due(self.con)


class TestSettings(Base):
    def test_save_is_private(self):
        core.save_settings(SETTINGS)
        self.assertEqual(core.load_settings()["accessKey"], "pk_secretsecret")
        self.assertEqual(oct(core.settings_path().stat().st_mode & 0o777), "0o600")
        self.assertEqual(core.settings_missing({"applicationId": "a", "accessKey": ""}), ["アクセスキー"])


if __name__ == "__main__":
    unittest.main()
