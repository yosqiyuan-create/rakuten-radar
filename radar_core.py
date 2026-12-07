"""楽天レーダー by Urushihara — 画面以外の処理（保存・楽天API・定時判定・JSON）。

画面（tkinter）を使わないので、Mac 以外でもテストできます。
取得は楽天ウェブサービスの公式API（楽天市場商品検索API）だけを使います。
"""
from __future__ import annotations

import json
import os
import sqlite3
import ssl
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

APP_NAME = "楽天レーダー"
APP_ID = "rakuten-radar"
VERSION = "1.0.0"
BY = "by Urushihara"

RAKUTEN_ENDPOINT = "https://openapi.rakuten.co.jp/ichibams/api/IchibaItem/Search/20260701"
TOP_N = 5                 # 1商品につき記録する件数（安い順）
DAILY_HOUR = 7            # 毎日の取得時刻（朝7時）
REQUEST_INTERVAL = 1.2    # 楽天APIへの連続アクセスの間隔（秒）。無料枠は1秒1回が目安
AUTO_RETRY_MINUTES = 30   # 自動取得が失敗した商品を、次に自動で試すまでの間隔
DEFAULT_NG = "中古 ジャンク"


# ------------------------------------------------------------------ 保存場所
def data_dir() -> Path:
    """データの保存場所。Mac では ~/Library/Application Support/RakutenRadar。
    テスト用に環境変数 RAKUTEN_RADAR_HOME で差し替えられます。"""
    env = os.environ.get("RAKUTEN_RADAR_HOME")
    if env:
        p = Path(env)
    elif sys.platform == "darwin":
        p = Path.home() / "Library" / "Application Support" / "RakutenRadar"
    else:
        p = Path.home() / ".rakuten-radar"
    p.mkdir(parents=True, exist_ok=True)
    return p


def db_path() -> Path:
    return data_dir() / "radar.sqlite3"


def settings_path() -> Path:
    return data_dir() / "settings.json"


def log_path() -> Path:
    return data_dir() / "radar.log"


# ------------------------------------------------------------------ エラー
class RadarError(Exception):
    """画面に全文を出すためのエラー。detail に詳しい内容を入れる。"""

    def __init__(self, message: str, detail: str = ""):
        super().__init__(message)
        self.detail = detail


def error_text(err: BaseException) -> str:
    t = f"{type(err).__name__}: {err}"
    detail = getattr(err, "detail", "")
    if detail:
        t += "\n\n--- 詳細 ---\n" + detail
    tb = "".join(traceback.format_exception(type(err), err, err.__traceback__))
    if tb.strip():
        t += "\n\n--- スタック ---\n" + tb
    return t


# ------------------------------------------------------------------ 設定
DEFAULT_SETTINGS = {
    "applicationId": "",
    "accessKey": "",
    "refererUrl": "",
}


def load_settings() -> dict:
    s = dict(DEFAULT_SETTINGS)
    p = settings_path()
    if p.exists():
        try:
            s.update(json.loads(p.read_text("utf-8")))
        except Exception as e:  # 壊れていても落とさない
            raise RadarError("設定ファイルが読めませんでした", f"{p}\n{e}")
    return s


def save_settings(s: dict) -> None:
    p = settings_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, ensure_ascii=False, indent=2), "utf-8")
    os.chmod(tmp, 0o600)  # 本人だけが読める
    tmp.replace(p)


def settings_missing(s: dict) -> list[str]:
    """未設定の項目名。空なら取得できる状態。"""
    miss = []
    if not str(s.get("applicationId", "")).strip():
        miss.append("アプリケーションID")
    if not str(s.get("accessKey", "")).strip():
        miss.append("アクセスキー")
    return miss


# ------------------------------------------------------------------ データベース
SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  uid TEXT UNIQUE NOT NULL,
  name TEXT NOT NULL,
  keyword TEXT NOT NULL,
  model TEXT NOT NULL DEFAULT '',
  ng_keyword TEXT NOT NULL DEFAULT '',
  min_price INTEGER,
  active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  trigger TEXT NOT NULL,            -- manual / daily
  started_at TEXT NOT NULL,
  finished_at TEXT,
  ok_count INTEGER NOT NULL DEFAULT 0,
  error_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS fetches (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  uid TEXT UNIQUE NOT NULL,
  run_id INTEGER,
  product_id INTEGER NOT NULL REFERENCES products(id),
  fetched_at TEXT NOT NULL,
  ok INTEGER NOT NULL,
  total_count INTEGER,              -- 楽天側のヒット件数
  error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS observations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  uid TEXT UNIQUE NOT NULL,
  fetch_id INTEGER NOT NULL REFERENCES fetches(id),
  product_id INTEGER NOT NULL REFERENCES products(id),
  fetched_at TEXT NOT NULL,
  rank INTEGER NOT NULL,
  item_name TEXT NOT NULL,
  price INTEGER NOT NULL,
  postage TEXT NOT NULL DEFAULT '',  -- 送料込み / 送料別 / ''（不明）
  shop_name TEXT NOT NULL DEFAULT '',
  shop_code TEXT NOT NULL DEFAULT '',
  item_code TEXT NOT NULL DEFAULT '',
  item_url TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_fetches_product ON fetches(product_id, fetched_at);
CREATE INDEX IF NOT EXISTS idx_obs_fetch ON observations(fetch_id);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(db_path(), timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript(SCHEMA)
    con.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('schema', '1')")
    con.commit()
    return con


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def parse_iso(s: str) -> datetime:
    d = datetime.fromisoformat(s)
    return d if d.tzinfo else d.astimezone()  # 時差の書かれていない日時は、このMacの時刻として扱う


def new_uid() -> str:
    return uuid.uuid4().hex


def add_product(con, name: str, keyword: str = "", model: str = "",
                ng_keyword: str = DEFAULT_NG, min_price: int | None = None) -> int:
    name = name.strip()
    keyword = (keyword or name).strip()
    if not name:
        raise RadarError("商品名が空です")
    if len(keyword.encode("utf-8")) > 384:
        raise RadarError("検索キーワードが長すぎます", "楽天APIのキーワードは短め（全角40文字程度まで）にしてください。")
    cur = con.execute(
        "INSERT INTO products(uid, name, keyword, model, ng_keyword, min_price, created_at) VALUES(?,?,?,?,?,?,?)",
        (new_uid(), name, keyword, model.strip(), (ng_keyword or "").strip(), min_price, now_iso()))
    con.commit()
    return cur.lastrowid


def update_product(con, pid: int, name: str, keyword: str, model: str, ng_keyword: str, min_price: int | None):
    con.execute("UPDATE products SET name=?, keyword=?, model=?, ng_keyword=?, min_price=? WHERE id=?",
                (name.strip(), (keyword or name).strip(), model.strip(), ng_keyword.strip(), min_price, pid))
    con.commit()


def remove_product(con, pid: int) -> None:
    """一覧から外す。集めた履歴は消さずに残す（JSON書き出しにも含まれる）。"""
    con.execute("UPDATE products SET active=0 WHERE id=?", (pid,))
    con.commit()


def list_products(con, active_only: bool = True):
    q = "SELECT * FROM products" + (" WHERE active=1" if active_only else "") + " ORDER BY id"
    return con.execute(q).fetchall()


def ok_fetches(con, pid: int, limit: int | None = None):
    q = ("SELECT f.*, (SELECT MIN(price) FROM observations o WHERE o.fetch_id=f.id) AS min_price, "
         "(SELECT COUNT(*) FROM observations o WHERE o.fetch_id=f.id) AS n "
         "FROM fetches f WHERE f.product_id=? AND f.ok=1 ORDER BY f.fetched_at DESC, f.id DESC")
    if limit:
        q += f" LIMIT {int(limit)}"
    return con.execute(q, (pid,)).fetchall()


def product_summary(con, pid: int) -> dict:
    """一覧用：現在の最安値・前回との差・最終取得日時。"""
    fs = ok_fetches(con, pid, 2)
    last_any = con.execute("SELECT * FROM fetches WHERE product_id=? ORDER BY fetched_at DESC, id DESC LIMIT 1",
                           (pid,)).fetchone()
    cur = fs[0]["min_price"] if fs else None
    prev = fs[1]["min_price"] if len(fs) > 1 else None
    diff = cur - prev if cur is not None and prev is not None else None
    return {
        "current": cur, "previous": prev, "diff": diff,
        "last_ok_at": fs[0]["fetched_at"] if fs else "",
        "last_try_at": last_any["fetched_at"] if last_any else "",
        "last_error": (last_any["error"] if last_any and not last_any["ok"] else ""),
        "found": (fs[0]["n"] if fs else None),
    }


def observations_of(con, fetch_id: int):
    return con.execute("SELECT * FROM observations WHERE fetch_id=? ORDER BY rank", (fetch_id,)).fetchall()


# ------------------------------------------------------------------ 楽天API
def ssl_context() -> ssl.SSLContext:
    # PyInstaller で固めたアプリでは証明書の場所が分からなくなることがあるため certifi を優先
    try:
        import certifi  # type: ignore
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def build_params(settings: dict, keyword: str, ng_keyword: str = "", min_price: int | None = None) -> dict:
    p = {
        "applicationId": settings["applicationId"].strip(),
        "accessKey": settings["accessKey"].strip(),
        "keyword": keyword,
        "sort": "+itemPrice",       # 安い順
        "hits": str(TOP_N),
        "availability": "1",        # 在庫ありのみ
        "formatVersion": "2",
        "elements": "count,itemName,itemPrice,itemUrl,shopName,shopCode,itemCode,postageFlag,availability",
    }
    if ng_keyword.strip():
        p["NGKeyword"] = ng_keyword.strip()
    if min_price:
        p["minPrice"] = str(int(min_price))
    return p


def mask(text: str, settings: dict) -> str:
    """ログやエラーにアクセスキーを出さない（アプリIDも後ろ4桁以外隠す）。"""
    for key in ("accessKey", "applicationId"):
        v = str(settings.get(key, "")).strip()
        if len(v) >= 6:
            text = text.replace(v, "***" + v[-4:])
            text = text.replace(urllib.parse.quote(v, safe=""), "***" + v[-4:])
    return text


def search(settings: dict, keyword: str, ng_keyword: str = "", min_price: int | None = None,
           opener=None) -> dict:
    """楽天市場商品検索APIを1回呼ぶ。戻り値 {"count": 総ヒット数, "items": [...安い順]}"""
    params = build_params(settings, keyword, ng_keyword, min_price)
    url = RAKUTEN_ENDPOINT + "?" + urllib.parse.urlencode(params)
    headers = {"User-Agent": f"RakutenRadar/{VERSION}", "Accept": "application/json"}
    ref = str(settings.get("refererUrl", "")).strip()
    if ref:
        headers["Referer"] = ref
        o = urllib.parse.urlsplit(ref)
        if o.scheme and o.netloc:
            headers["Origin"] = f"{o.scheme}://{o.netloc}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    open_ = opener or (lambda r: urllib.request.urlopen(r, timeout=30, context=ssl_context()))
    try:
        with open_(req) as res:
            body = res.read().decode("utf-8", "replace")
            status = getattr(res, "status", 200)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace") if e.fp else ""
        hint = ""
        if e.code == 429:
            hint = "\n\n【ヒント】楽天APIの回数制限です。少し時間をおいてから取り直してください。"
        elif "REFERR" in body.upper() or e.code == 403:
            hint = ("\n\n【ヒント】設定の「登録したサイトURL」に、楽天ウェブサービスのアプリ登録で"
                    "入れたURL（許可されたWebサイト）と同じ物を入れてください。")
        elif e.code in (400, 401):
            hint = "\n\n【ヒント】アプリケーションID・アクセスキーが正しいか、設定画面で確認してください。"
        raise RadarError(f"楽天APIがエラーを返しました（HTTP {e.code} {e.reason}）",
                         mask(f"URL: {url}\n応答本文:\n{body}{hint}", settings)) from None
    except urllib.error.URLError as e:
        raise RadarError("楽天APIにつながりませんでした（ネットワーク）",
                         mask(f"URL: {url}\n理由: {e.reason}", settings)) from None
    try:
        data = json.loads(body)
    except ValueError as e:
        raise RadarError("楽天APIの応答をJSONとして読めませんでした",
                         mask(f"HTTP {status}\n{e}\n応答本文:\n{body[:3000]}", settings)) from None
    if isinstance(data, dict) and data.get("error"):
        raise RadarError(f"楽天APIエラー: {data.get('error')} {data.get('error_description', '')}",
                         mask(json.dumps(data, ensure_ascii=False, indent=2), settings))
    return {"count": (data or {}).get("count"), "items": parse_items(data)}


def parse_items(data) -> list[dict]:
    raw = (data or {}).get("items") or (data or {}).get("Items") or []
    out = []
    for it in raw:
        if isinstance(it, dict) and ("item" in it or "Item" in it):
            it = it.get("item") or it.get("Item")
        if not isinstance(it, dict) or it.get("itemPrice") is None:
            continue
        try:
            price = int(it["itemPrice"])
        except (TypeError, ValueError):
            continue
        pf = it.get("postageFlag")
        postage = "送料込み" if pf in (0, "0") else "送料別" if pf in (1, "1") else ""
        out.append({
            "item_name": str(it.get("itemName", "")),
            "price": price,
            "postage": postage,
            "shop_name": str(it.get("shopName", "")),
            "shop_code": str(it.get("shopCode", "")),
            "item_code": str(it.get("itemCode", "")),
            "item_url": str(it.get("itemUrl", "")),
        })
    out.sort(key=lambda x: x["price"])
    return out[:TOP_N]


# ------------------------------------------------------------------ 取得の実行
def record_fetch(con, run_id, product, result: dict | None, error: str = "", at: str | None = None) -> int:
    at = at or now_iso()
    cur = con.execute(
        "INSERT INTO fetches(uid, run_id, product_id, fetched_at, ok, total_count, error) VALUES(?,?,?,?,?,?,?)",
        (new_uid(), run_id, product["id"], at, 0 if error else 1,
         (result or {}).get("count"), error))
    fid = cur.lastrowid
    for rank, it in enumerate((result or {}).get("items", []), 1):
        con.execute(
            "INSERT INTO observations(uid, fetch_id, product_id, fetched_at, rank, item_name, price, postage, "
            "shop_name, shop_code, item_code, item_url) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (new_uid(), fid, product["id"], at, rank, it["item_name"], it["price"], it["postage"],
             it["shop_name"], it["shop_code"], it["item_code"], it["item_url"]))
    con.commit()
    return fid


def yen(n) -> str:
    return "—" if n is None else f"¥{int(n):,}"


def run_fetch(products, trigger: str, log, settings: dict | None = None, search_fn=None,
              sleep=time.sleep, should_stop=lambda: False) -> dict:
    """products を順番に取得して記録する。log(文字列) に処理の記録を流す。"""
    settings = settings if settings is not None else load_settings()
    search_fn = search_fn or search
    miss = settings_missing(settings)
    label = {"manual": "今すぐ取る", "daily": "毎朝の自動取得"}.get(trigger, trigger)
    if miss:
        log(f"[{label}] 設定が必要です（{'・'.join(miss)} が未入力）。取得しませんでした。")
        log("終了")
        return {"ok": 0, "error": 0, "skipped": True}
    con = connect()
    try:
        run_id = con.execute("INSERT INTO runs(trigger, started_at) VALUES(?,?)", (trigger, now_iso())).lastrowid
        con.commit()
        log(f"[{label}] 開始：{len(products)}商品を楽天市場APIで検索します（安い順に上位{TOP_N}件を記録）")
        ok = err = 0
        for i, p in enumerate(products, 1):
            if should_stop():
                log("中止しました")
                break
            if i > 1:
                sleep(REQUEST_INTERVAL)
            head = f"({i}/{len(products)}) {p['name']}"
            try:
                res = search_fn(settings, p["keyword"], p["ng_keyword"], p["min_price"])
                record_fetch(con, run_id, p, res)
                ok += 1
                if res["items"]:
                    tops = " / ".join(f"{yen(x['price'])} {x['shop_name']}" for x in res["items"])
                    log(f"{head}：{len(res['items'])}件記録（ヒット{res.get('count') or '?'}件）最安 {tops}")
                else:
                    log(f"{head}：見つかりませんでした（0件として記録）")
            except Exception as e:  # 1商品の失敗で全体を止めない
                err += 1
                text = error_text(e) if not isinstance(e, RadarError) else f"{e}\n{e.detail}"
                record_fetch(con, run_id, p, None, error=text)
                log(f"{head}：エラー\n{text}")
        con.execute("UPDATE runs SET finished_at=?, ok_count=?, error_count=? WHERE id=?",
                    (now_iso(), ok, err, run_id))
        con.commit()
        log(f"[{label}] 結果：成功 {ok}件・エラー {err}件")
        log("終了")
        return {"ok": ok, "error": err, "skipped": False}
    finally:
        con.close()


# ------------------------------------------------------------------ 毎朝7時の判定
def daily_threshold(now: datetime) -> datetime:
    return now.replace(hour=DAILY_HOUR, minute=0, second=0, microsecond=0)


def products_due(con, now: datetime | None = None) -> list:
    """今日の分（今日7時以降の成功した取得）が無い商品。7時前は空。

    スリープ等で7時に動けなかった場合も、起動後・復帰後の判定で
    「今日の分が無ければ取る」ので、取り逃しを後から取得します。
    失敗した商品は AUTO_RETRY_MINUTES 分あけて再挑戦します。"""
    now = now or datetime.now().astimezone()
    th = daily_threshold(now)
    if now < th:
        return []
    due = []
    for p in list_products(con):
        last_ok = con.execute("SELECT MAX(fetched_at) AS t FROM fetches WHERE product_id=? AND ok=1",
                              (p["id"],)).fetchone()["t"]
        if last_ok and parse_iso(last_ok) >= th:
            continue
        last_try = con.execute("SELECT MAX(fetched_at) AS t FROM fetches WHERE product_id=?",
                               (p["id"],)).fetchone()["t"]
        if last_try and parse_iso(last_try) >= th and now - parse_iso(last_try) < timedelta(minutes=AUTO_RETRY_MINUTES):
            continue
        due.append(p)
    return due


# ------------------------------------------------------------------ JSON 書き出し・読み込み
def _day(iso: str) -> str:
    return iso[:10]


def export_data(con, all_ranks: bool = False) -> dict:
    """データ蔵に渡す JSON を作る。

    records … データ蔵の相場レコード（出所「楽天」）と同じ項目名。データ蔵の「相場」タブ→「読み込み」で取り込める。
              既定は 商品ごと・日ごとに最安値1件（データ蔵が自分で楽天を取る時と同じ粒度）。
              all_ranks=True なら毎回の上位5件すべて。
    radar   … 楽天レーダー自身の全データ（商品・取得・観測）。楽天レーダーの「読み込み」で復元に使う。"""
    products = {p["id"]: p for p in list_products(con, active_only=False)}
    obs = con.execute("SELECT o.*, f.uid AS fetch_uid FROM observations o JOIN fetches f ON f.id=o.fetch_id "
                      "ORDER BY o.fetched_at, o.rank").fetchall()
    records = []
    if all_ranks:
        chosen = obs
    else:
        best = {}
        # その日の最後の取得の最安値（その日の終わり時点の新品価格）
        for o in obs:
            if o["rank"] != 1:
                continue
            best[(o["product_id"], _day(o["fetched_at"]))] = o
        chosen = sorted(best.values(), key=lambda o: (o["fetched_at"], o["product_id"]))
    for o in chosen:
        p = products[o["product_id"]]
        records.append({
            "id": "rakuten-radar:" + o["uid"],
            "source": "楽天",
            "name": p["name"],
            "model": p["model"],
            "price": o["price"],
            "sold": False,
            "firstSeen": _day(o["fetched_at"]),
            "soldDate": "",
            "seller": o["shop_name"],
            "url": o["item_url"],
            "rakutenItemName": o["item_name"],
            "rank": o["rank"],
            "shipping": o["postage"],
            "fetchedAt": o["fetched_at"],
            "keyword": p["keyword"],
            "shopCode": o["shop_code"],
            "itemCode": o["item_code"],
        })
    fetches = con.execute("SELECT f.*, p.uid AS product_uid FROM fetches f JOIN products p ON p.id=f.product_id "
                          "ORDER BY f.fetched_at").fetchall()
    fetch_uid = {f["id"]: f["uid"] for f in fetches}
    return {
        "app": APP_ID,
        "appName": APP_NAME,
        "appVersion": VERSION,
        "exportedAt": now_iso(),
        "source": "楽天",
        "kind": "新品価格",
        "note": ("records＝データ蔵の相場レコード形式（出所「楽天」・新品ショップ価格、円・税込）。"
                 + ("取得ごとの上位5件すべて。" if all_ranks else "商品ごと・日ごとの最安値1件。")
                 + " radar＝楽天レーダーの全履歴（楽天レーダーで読み込むと復元できます）。"),
        "records": records,
        "radar": {
            "products": [{k: p[k] for k in ("uid", "name", "keyword", "model", "ng_keyword", "min_price",
                                             "active", "created_at")} for p in products.values()],
            "fetches": [{"uid": f["uid"], "product_uid": f["product_uid"], "fetched_at": f["fetched_at"],
                         "ok": f["ok"], "total_count": f["total_count"], "error": f["error"]} for f in fetches],
            "observations": [{"uid": o["uid"], "fetch_uid": fetch_uid[o["fetch_id"]],
                              **{k: o[k] for k in ("fetched_at", "rank", "item_name", "price", "postage",
                                                   "shop_name", "shop_code", "item_code", "item_url")}}
                             for o in obs],
        },
    }


def export_filename(now: datetime | None = None) -> str:
    now = now or datetime.now()
    return f"rakuten-radar-{now:%Y%m%d-%H%M}.json"


def import_data(con, obj) -> dict:
    """楽天レーダーの書き出しファイル（radar 付き）を読み込む。同じ物（uid）は重複として数えるだけで足さない。
    radar が無い場合は、データ蔵形式の records（出所「楽天」）を価格履歴として取り込む。"""
    res = {"products": [0, 0], "fetches": [0, 0], "observations": [0, 0], "skipped": []}
    if isinstance(obj, dict) and isinstance(obj.get("radar"), dict):
        r = obj["radar"]
        pid_by_uid = {p["uid"]: p["id"] for p in list_products(con, active_only=False)}
        for p in r.get("products", []):
            if p.get("uid") in pid_by_uid:
                res["products"][1] += 1
                continue
            cur = con.execute("INSERT INTO products(uid, name, keyword, model, ng_keyword, min_price, active, created_at) "
                              "VALUES(?,?,?,?,?,?,?,?)",
                              (p["uid"], p["name"], p.get("keyword") or p["name"], p.get("model", ""),
                               p.get("ng_keyword", ""), p.get("min_price"), int(p.get("active", 1)),
                               p.get("created_at") or now_iso()))
            pid_by_uid[p["uid"]] = cur.lastrowid
            res["products"][0] += 1
        fid_by_uid = {f["uid"]: (f["id"], f["product_id"]) for f in con.execute("SELECT id, uid, product_id FROM fetches")}
        for f in r.get("fetches", []):
            if f.get("uid") in fid_by_uid:
                res["fetches"][1] += 1
                continue
            pid = pid_by_uid.get(f.get("product_uid"))
            if pid is None:
                res["skipped"].append(f"取得 {f.get('uid')}: 商品が見つかりません")
                continue
            cur = con.execute("INSERT INTO fetches(uid, run_id, product_id, fetched_at, ok, total_count, error) "
                              "VALUES(?,?,?,?,?,?,?)",
                              (f["uid"], None, pid, f["fetched_at"], int(f.get("ok", 1)), f.get("total_count"),
                               f.get("error", "")))
            fid_by_uid[f["uid"]] = (cur.lastrowid, pid)
            res["fetches"][0] += 1
        have = {row[0] for row in con.execute("SELECT uid FROM observations")}
        for o in r.get("observations", []):
            if o.get("uid") in have:
                res["observations"][1] += 1
                continue
            ref = fid_by_uid.get(o.get("fetch_uid"))
            if ref is None:
                res["skipped"].append(f"観測 {o.get('uid')}: 取得記録が見つかりません")
                continue
            con.execute("INSERT INTO observations(uid, fetch_id, product_id, fetched_at, rank, item_name, price, postage, "
                        "shop_name, shop_code, item_code, item_url) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (o["uid"], ref[0], ref[1], o["fetched_at"], int(o["rank"]), o.get("item_name", ""),
                         int(o["price"]), o.get("postage", ""), o.get("shop_name", ""), o.get("shop_code", ""),
                         o.get("item_code", ""), o.get("item_url", "")))
            have.add(o["uid"])
            res["observations"][0] += 1
        con.commit()
        return res

    # データ蔵形式の records だけのファイル
    recs = obj if isinstance(obj, list) else (obj or {}).get("records") or (obj or {}).get("market")
    if not isinstance(recs, list):
        raise RadarError("読み込めるデータが見つかりませんでした",
                         "楽天レーダーの書き出しファイル（radar 付き）か、records 配列を持つJSONを選んでください。")
    products = {p["name"]: p for p in list_products(con, active_only=False)}
    have = {row[0] for row in con.execute("SELECT uid FROM observations")}
    for i, rec in enumerate(recs, 1):
        if not isinstance(rec, dict):
            res["skipped"].append(f"{i}件目: 形が違います")
            continue
        if rec.get("source") not in (None, "", "楽天"):
            res["skipped"].append(f"{i}件目: 出所が「楽天」ではありません（{rec.get('source')}）")
            continue
        name = str(rec.get("name") or rec.get("model") or "").strip()
        try:
            price = int(float(str(rec.get("price")).replace(",", "").replace("¥", "")))
        except (TypeError, ValueError):
            price = 0
        if not name or price <= 0:
            res["skipped"].append(f"{i}件目: 商品名か価格がありません")
            continue
        uid = str(rec.get("id") or "").removeprefix("rakuten-radar:") or f"rec-{name}-{price}-{rec.get('firstSeen')}"
        if uid in have:
            res["observations"][1] += 1
            continue
        if name not in products:
            pid = add_product(con, name, name, str(rec.get("model") or ""), "")
            con.execute("UPDATE products SET active=0 WHERE id=?", (pid,))  # 履歴だけの商品は一覧に出さない
            products[name] = con.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
            res["products"][0] += 1
        p = products[name]
        at = rec.get("fetchedAt") or (str(rec.get("firstSeen") or "")[:10] + "T07:00:00")
        try:
            parse_iso(at)
        except ValueError:
            res["skipped"].append(f"{i}件目: 日付が読めません（{rec.get('firstSeen')}）")
            continue
        cur = con.execute("INSERT INTO fetches(uid, run_id, product_id, fetched_at, ok, total_count, error) "
                          "VALUES(?,?,?,?,1,NULL,'')", (new_uid(), None, p["id"], at))
        con.execute("INSERT INTO observations(uid, fetch_id, product_id, fetched_at, rank, item_name, price, postage, "
                    "shop_name, shop_code, item_code, item_url) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (uid, cur.lastrowid, p["id"], at, int(rec.get("rank") or 1),
                     str(rec.get("rakutenItemName") or name), price, str(rec.get("shipping") or ""),
                     str(rec.get("seller") or ""), str(rec.get("shopCode") or ""), str(rec.get("itemCode") or ""),
                     str(rec.get("url") or "")))
        have.add(uid)
        res["fetches"][0] += 1
        res["observations"][0] += 1
    con.commit()
    return res


# ------------------------------------------------------------------ ログイン時の自動起動（Mac）
LAUNCH_AGENT_LABEL = "local.urushihara.rakuten-radar"


def launch_agent_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCH_AGENT_LABEL}.plist"


def app_bundle_path() -> Path | None:
    """PyInstaller で固めた .app の中から動いている時、その .app の場所。"""
    exe = Path(sys.executable).resolve()
    for parent in exe.parents:
        if parent.suffix == ".app":
            return parent
    return None


def set_login_start(enabled: bool) -> str:
    import plistlib
    p = launch_agent_path()
    if not enabled:
        if p.exists():
            p.unlink()
        return "ログイン時の自動起動を止めました"
    app = app_bundle_path()
    if app is None:
        raise RadarError("自動起動は、インストールした .app から起動している時だけ設定できます",
                         f"今のプログラムの場所: {sys.executable}")
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "wb") as f:
        plistlib.dump({"Label": LAUNCH_AGENT_LABEL,
                       "ProgramArguments": ["/usr/bin/open", "-g", str(app)],
                       "RunAtLoad": True}, f)
    return f"次回ログイン時から自動で起動します（{p}）"
