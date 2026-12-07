"""楽天レーダー by Urushihara — 画面（tkinter）。

楽天市場の新品価格を、楽天ウェブサービスの公式APIで毎朝7時に自動収集して貯める収集専用アプリ。
処理本体は radar_core.py にあります。
"""
from __future__ import annotations

import json
import queue
import sys
import threading
import traceback
import webbrowser
from datetime import datetime
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

import radar_core as core

TICK_MS = 60_000  # 毎朝7時の判定を1分ごとに行う（スリープ復帰後もここで取り逃しを拾う）


def fmt_time(iso: str) -> str:
    if not iso:
        return "—"
    try:
        d = core.parse_iso(iso)
    except ValueError:
        return iso
    return d.strftime("%Y-%m-%d %H:%M")


def fmt_diff(diff) -> str:
    if diff is None:
        return "—"
    if diff == 0:
        return "±0"
    return ("+" if diff > 0 else "−") + f"¥{abs(int(diff)):,}"


def to_int_or_none(s: str):
    s = (s or "").strip().replace(",", "").replace("¥", "").replace("円", "")
    if not s:
        return None
    if not s.isdigit():
        raise core.RadarError("下限価格は数字で入れてください", f"入力: {s}")
    return int(s) or None


class ErrorDialog(tk.Toplevel):
    """エラーの全文と「全文をコピー」ボタン。"""

    def __init__(self, master, title: str, text: str):
        super().__init__(master)
        self.title(f"エラー — {core.APP_NAME}")
        self.geometry("760x480")
        ttk.Label(self, text=title, foreground="#b00020", font=("", 13, "bold"), wraplength=720).pack(
            anchor="w", padx=12, pady=(12, 6))
        box = ScrolledText(self, wrap="word", height=18)
        box.pack(fill="both", expand=True, padx=12)
        box.insert("1.0", text)
        box.configure(state="disabled")
        row = ttk.Frame(self)
        row.pack(fill="x", padx=12, pady=10)
        ttk.Button(row, text="全文をコピー", command=lambda: self._copy(text)).pack(side="left")
        self.copied = ttk.Label(row, text="")
        self.copied.pack(side="left", padx=8)
        ttk.Button(row, text="閉じる", command=self.destroy).pack(side="right")

    def _copy(self, text):
        self.clipboard_clear()
        self.clipboard_append(text)
        self.copied.configure(text="コピーしました")


class ProductDialog(tk.Toplevel):
    def __init__(self, master, product=None, on_save=None):
        super().__init__(master)
        self.on_save = on_save
        self.product = product
        self.title("商品を編集" if product else "監視する商品を追加")
        self.resizable(False, False)
        f = ttk.Frame(self, padding=14)
        f.pack(fill="both")
        self.vars = {}
        rows = [
            ("name", "商品名（一覧とデータ蔵での名前）", product["name"] if product else ""),
            ("keyword", "検索キーワード（空なら商品名で検索）", product["keyword"] if product else ""),
            ("model", "型番（任意・データ蔵で型番ごとにまとめたい時）", product["model"] if product else ""),
            ("ng", "除外キーワード（空白区切り）", product["ng_keyword"] if product else core.DEFAULT_NG),
            ("min", "下限価格（任意・付属品などの安すぎる物を除く）",
             str(product["min_price"] or "") if product else ""),
        ]
        for i, (k, label, val) in enumerate(rows):
            ttk.Label(f, text=label).grid(row=i * 2, column=0, sticky="w", pady=(6 if i else 0, 0))
            v = tk.StringVar(value=val)
            e = ttk.Entry(f, textvariable=v, width=52)
            e.grid(row=i * 2 + 1, column=0, sticky="we")
            self.vars[k] = v
            if i == 0:
                e.focus_set()
        ttk.Label(f, text="例：商品名「ポケモンカード テラスタルフェスex BOX」\n"
                          "　　除外「中古 ジャンク バラ」・下限価格「5000」",
                  foreground="#666").grid(row=20, column=0, sticky="w", pady=(10, 0))
        b = ttk.Frame(f)
        b.grid(row=21, column=0, sticky="e", pady=(12, 0))
        ttk.Button(b, text="やめる", command=self.destroy).pack(side="right")
        ttk.Button(b, text="保存", command=self._save).pack(side="right", padx=6)
        self.bind("<Return>", lambda e: self._save())
        self.transient(master)
        self.grab_set()

    def _save(self):
        v = {k: x.get() for k, x in self.vars.items()}
        if not v["name"].strip():
            messagebox.showwarning(core.APP_NAME, "商品名を入れてください", parent=self)
            return
        try:
            v["min"] = to_int_or_none(v["min"])
        except core.RadarError as e:
            messagebox.showwarning(core.APP_NAME, str(e), parent=self)
            return
        self.on_save(self.product, v)
        self.destroy()


class SettingsDialog(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app.root)
        self.app = app
        self.title("設定")
        self.resizable(False, False)
        s = core.load_settings()
        f = ttk.Frame(self, padding=14)
        f.pack(fill="both")
        ttk.Label(f, text="楽天ウェブサービス（無料）の情報", font=("", 13, "bold")).grid(row=0, column=0, sticky="w")
        ttk.Label(f, text="ここに入れた値はこのMacの中にだけ保存します（GitHubやチャットには出しません）。\n"
                          "楽天ウェブサービスの「アプリ情報」画面に出ている値をそのまま貼り付けてください。",
                  foreground="#666").grid(row=1, column=0, sticky="w", pady=(2, 8))
        self.app_id = tk.StringVar(value=s.get("applicationId", ""))
        self.key = tk.StringVar(value=s.get("accessKey", ""))
        self.ref = tk.StringVar(value=s.get("refererUrl", ""))
        ttk.Label(f, text="アプリケーションID（applicationId）").grid(row=2, column=0, sticky="w")
        self.e_id = ttk.Entry(f, textvariable=self.app_id, width=56, show="•")
        self.e_id.grid(row=3, column=0, sticky="we")
        ttk.Label(f, text="アクセスキー（accessKey・pk_ で始まる値）").grid(row=4, column=0, sticky="w", pady=(8, 0))
        self.e_key = ttk.Entry(f, textvariable=self.key, width=56, show="•")
        self.e_key.grid(row=5, column=0, sticky="we")
        self.show = tk.BooleanVar(value=False)
        ttk.Checkbutton(f, text="入力した値を表示する", variable=self.show, command=self._toggle).grid(
            row=6, column=0, sticky="w")
        ttk.Label(f, text="登録したサイトURL（アプリ登録の「許可されたWebサイト」に入れたURL）").grid(
            row=7, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(f, textvariable=self.ref, width=56).grid(row=8, column=0, sticky="we")
        ttk.Label(f, text="楽天APIは、登録したサイトURLが送られてこないと「REFERRER」のエラーで断ります。",
                  foreground="#666").grid(row=9, column=0, sticky="w")

        self.login = tk.BooleanVar(value=core.launch_agent_path().exists())
        if sys.platform == "darwin":
            ttk.Checkbutton(f, text="Mac にログインしたら楽天レーダーを自動で起動する（常駐用）",
                            variable=self.login).grid(row=10, column=0, sticky="w", pady=(12, 0))

        b = ttk.Frame(f)
        b.grid(row=20, column=0, sticky="we", pady=(14, 0))
        ttk.Button(b, text="接続テスト", command=self._test).pack(side="left")
        ttk.Button(b, text="やめる", command=self.destroy).pack(side="right")
        ttk.Button(b, text="保存", command=self._save).pack(side="right", padx=6)
        self.transient(app.root)
        self.grab_set()

    def _toggle(self):
        ch = "" if self.show.get() else "•"
        self.e_id.configure(show=ch)
        self.e_key.configure(show=ch)

    def _values(self):
        return {"applicationId": self.app_id.get().strip(), "accessKey": self.key.get().strip(),
                "refererUrl": self.ref.get().strip()}

    def _save(self):
        s = core.load_settings()
        s.update(self._values())
        try:
            core.save_settings(s)
            self.app.log("設定を保存しました" + ("" if not core.settings_missing(s) else
                                                 f"（まだ {'・'.join(core.settings_missing(s))} が未入力です）"))
            if sys.platform == "darwin" and self.login.get() != core.launch_agent_path().exists():
                self.app.log(core.set_login_start(self.login.get()))
        except Exception as e:
            self.app.show_error("設定の保存でエラーが起きました", e)
        self.app.log("終了")
        self.app.refresh()
        self.destroy()

    def _test(self):
        s = self._values()
        miss = core.settings_missing(s)
        if miss:
            messagebox.showwarning(core.APP_NAME, f"{'・'.join(miss)} を入れてください", parent=self)
            return
        self.app.log("接続テスト：「ポケモンカード」で1回だけ検索します（記録はしません）")

        def work():
            res = core.search(s, "ポケモンカード")
            items = res["items"]
            return f"接続テスト成功：ヒット{res.get('count')}件。最安 {core.yen(items[0]['price'])} {items[0]['shop_name']}" \
                if items else "接続テスト成功（商品は見つかりませんでした）"

        self.app.run_in_background(work, "接続テスト")


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.q: queue.Queue = queue.Queue()
        self.busy = False
        self.products = {}
        root.title(f"{core.APP_NAME}  {core.BY}  v{core.VERSION}")
        root.geometry("1240x780")
        root.minsize(900, 600)
        self._build()
        root.after(100, self._poll)
        self.log(f"{core.APP_NAME} {core.BY} v{core.VERSION} を起動しました（データ: {core.data_dir()}）")
        self.refresh()
        root.after(1500, self._tick)  # 起動直後に「今日の分が無ければ取る」

    # ------------------------------------------------------------ 画面
    def _build(self):
        top = ttk.Frame(self.root, padding=(12, 10, 12, 0))
        top.pack(fill="x")
        ttk.Label(top, text=core.APP_NAME, font=("", 20, "bold")).pack(side="left")
        ttk.Label(top, text=f"  {core.BY}  v{core.VERSION}", foreground="#666").pack(side="left", pady=(8, 0))
        self.status = ttk.Label(top, text="", foreground="#666")
        self.status.pack(side="right")

        self.banner = tk.Label(self.root, text="", bg="#fdecea", fg="#b00020", anchor="w", padx=12, pady=6,
                               font=("", 13, "bold"))

        bar = ttk.Frame(self.root, padding=(12, 8))
        bar.pack(fill="x")
        self.btn_now = ttk.Button(bar, text="今すぐ取る", command=self.fetch_now)
        self.btn_now.pack(side="left")
        ttk.Button(bar, text="＋ 商品を追加", command=self.add_product).pack(side="left", padx=(12, 0))
        ttk.Button(bar, text="編集", command=self.edit_product).pack(side="left", padx=(4, 0))
        ttk.Button(bar, text="削除", command=self.delete_product).pack(side="left", padx=(4, 0))
        ttk.Button(bar, text="設定", command=lambda: SettingsDialog(self)).pack(side="right")
        ttk.Button(bar, text="JSON読み込み", command=self.import_json).pack(side="right", padx=(0, 12))
        ttk.Button(bar, text="JSON書き出し", command=self.export_json).pack(side="right", padx=(0, 4))
        self.bar = bar

        outer = ttk.PanedWindow(self.root, orient="vertical")
        outer.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        upper = ttk.PanedWindow(outer, orient="horizontal")
        outer.add(upper, weight=3)

        left = ttk.Frame(upper)
        ttk.Label(left, text="監視している商品", font=("", 13, "bold")).pack(anchor="w")
        cols = ("name", "price", "diff", "last")
        self.tree = ttk.Treeview(left, columns=cols, show="headings", selectmode="browse")
        for c, t, w, a in (("name", "商品名", 230, "w"), ("price", "現在の最安値", 100, "e"),
                           ("diff", "前回との差", 90, "e"), ("last", "最終取得日時", 150, "w")):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor=a, stretch=(c == "name"))
        self.tree.tag_configure("down", foreground="#1b7f3b")
        self.tree.tag_configure("up", foreground="#b00020")
        self.tree.tag_configure("err", background="#fdecea")
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.show_history())
        self.tree.bind("<Double-1>", lambda e: self.edit_product())
        upper.add(left, weight=1)

        right = ttk.Frame(upper)
        self.hist_title = ttk.Label(right, text="価格の移り変わり", font=("", 13, "bold"))
        self.hist_title.pack(anchor="w")
        hcols = ("price", "diff", "postage", "shop", "item")
        self.hist = ttk.Treeview(right, columns=hcols, show="tree headings")
        self.hist.heading("#0", text="取得日時／順位")
        self.hist.column("#0", width=170, stretch=False)
        for c, t, w, a in (("price", "価格", 90, "e"), ("diff", "前回との差", 90, "e"), ("postage", "送料", 70, "w"),
                           ("shop", "ショップ", 150, "w"), ("item", "商品名（ショップの表記）", 320, "w")):
            self.hist.heading(c, text=t)
            self.hist.column(c, width=w, anchor=a, stretch=(c == "item"))
        self.hist.tag_configure("err", foreground="#b00020")
        self.hist.pack(fill="both", expand=True)
        self.hist.bind("<Double-1>", self._open_url)
        ttk.Label(right, text="▶ を開くと上位5件。行をダブルクリックで楽天の商品ページを開きます。",
                  foreground="#666").pack(anchor="w")
        upper.add(right, weight=2)
        self.root.after(50, lambda: upper.sashpos(0, 620))

        lower = ttk.Frame(outer)
        head = ttk.Frame(lower)
        head.pack(fill="x", pady=(8, 2))
        ttk.Label(head, text="処理の記録", font=("", 13, "bold")).pack(side="left")
        ttk.Button(head, text="消す", command=self._clear_log).pack(side="right")
        ttk.Button(head, text="全文をコピー", command=self._copy_log).pack(side="right", padx=4)
        self.copied = ttk.Label(head, text="", foreground="#1b7f3b")
        self.copied.pack(side="right", padx=8)
        self.logbox = ScrolledText(lower, height=10, wrap="word", font=("Menlo", 11) if sys.platform == "darwin" else None)
        self.logbox.pack(fill="both", expand=True)
        self.logbox.tag_configure("err", foreground="#b00020")
        self.logbox.tag_configure("end", foreground="#1b7f3b")
        self.logbox.configure(state="disabled")
        outer.add(lower, weight=2)

    # ------------------------------------------------------------ 記録
    def log(self, text: str):
        """別スレッドからも呼べる。"""
        self.q.put(("log", text))

    def _write_log(self, text: str):
        stamp = datetime.now().strftime("%m/%d %H:%M:%S")
        line = f"[{stamp}] {text}\n"
        tag = "err" if (("エラー" in text and "エラー 0件" not in text) or "Error" in text) else "end" if text == "終了" else None
        self.logbox.configure(state="normal")
        self.logbox.insert("end", line, tag)
        self.logbox.see("end")
        self.logbox.configure(state="disabled")
        try:
            with open(core.log_path(), "a", encoding="utf-8") as f:
                f.write(datetime.now().strftime("%Y-%m-%d ") + line)
        except OSError:
            pass

    def _copy_log(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.logbox.get("1.0", "end").strip())
        self.copied.configure(text="コピーしました")
        self.root.after(3000, lambda: self.copied.configure(text=""))

    def _clear_log(self):
        self.logbox.configure(state="normal")
        self.logbox.delete("1.0", "end")
        self.logbox.configure(state="disabled")

    def show_error(self, title: str, err: BaseException | str):
        text = err if isinstance(err, str) else core.error_text(err)
        self._write_log(f"エラー：{title}\n{text}")
        ErrorDialog(self.root, title, text)

    # ------------------------------------------------------------ 別スレッド
    def _poll(self):
        try:
            while True:
                kind, val = self.q.get_nowait()
                if kind == "log":
                    self._write_log(val)
                elif kind == "done":
                    self.busy = False
                    self.btn_now.configure(state="normal")
                    self.refresh()
                elif kind == "error":
                    title, text = val
                    self.show_error(title, text)
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    def run_in_background(self, fn, title: str):
        def worker():
            try:
                msg = fn()
                if msg:
                    self.log(msg)
            except Exception as e:
                self.q.put(("error", (f"{title}でエラーが起きました", core.error_text(e))))
            finally:
                self.log("終了")
        threading.Thread(target=worker, daemon=True).start()

    def _start_fetch(self, products, trigger):
        if self.busy:
            self.log("いま取得中です。終わってからもう一度押してください。")
            return
        self.busy = True
        self.btn_now.configure(state="disabled")
        plist = [dict(p) for p in products]

        def worker():
            try:
                res = core.run_fetch(plist, trigger, self.log)
                if res.get("error"):
                    self.log(f"エラーが {res['error']}件ありました。上の記録に全文があります（「全文をコピー」で貼り付けられます）。")
            except Exception as e:
                self.q.put(("error", ("取得の途中でエラーが起きました", core.error_text(e))))
                self.log("終了")
            finally:
                self.q.put(("done", None))
        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------ 毎朝7時
    def _tick(self):
        try:
            s = core.load_settings()
            if not self.busy and not core.settings_missing(s):
                con = core.connect()
                try:
                    due = core.products_due(con)
                finally:
                    con.close()
                if due:
                    self.log(f"今日（{datetime.now():%m/%d}）7時以降の分が無い商品が{len(due)}件あります。自動で取得します。")
                    self._start_fetch(due, "daily")
            self._update_status()
        except Exception as e:
            self.show_error("毎朝の自動取得の判定でエラーが起きました", e)
        self.root.after(TICK_MS, self._tick)

    def _update_status(self):
        now = datetime.now()
        nxt = now.replace(hour=core.DAILY_HOUR, minute=0, second=0, microsecond=0)
        txt = f"毎朝{core.DAILY_HOUR}:00に自動取得"
        if now >= nxt:
            txt += "（今日の分は取得済みか取得中）" if not self._has_due() else "（今日の分はこれから取得）"
        self.status.configure(text=txt)

    def _has_due(self) -> bool:
        con = core.connect()
        try:
            return bool(core.products_due(con))
        finally:
            con.close()

    # ------------------------------------------------------------ 一覧
    def refresh(self):
        try:
            s = core.load_settings()
            miss = core.settings_missing(s)
        except Exception as e:
            miss = ["設定ファイル"]
            self.show_error("設定を読めませんでした", e)
        if miss:
            self.banner.configure(text=f"設定が必要です：右上の「設定」で {'・'.join(miss)} を入力してください（入力するまで取得しません）")
            self.banner.pack(fill="x", before=self.bar)
        else:
            self.banner.pack_forget()
        sel = self.selected_id()
        con = core.connect()
        try:
            self.tree.delete(*self.tree.get_children())
            self.products = {}
            for p in core.list_products(con):
                self.products[p["id"]] = p
                sm = core.product_summary(con, p["id"])
                tags = []
                if sm["diff"]:
                    tags.append("down" if sm["diff"] < 0 else "up")
                last = fmt_time(sm["last_ok_at"])
                if sm["last_error"]:
                    tags.append("err")
                    last = f"エラー {fmt_time(sm['last_try_at'])}"
                price = core.yen(sm["current"]) if sm["found"] else ("見つからず" if sm["found"] == 0 else "—")
                self.tree.insert("", "end", iid=str(p["id"]), tags=tags,
                                 values=(p["name"], price, fmt_diff(sm["diff"]), last))
        finally:
            con.close()
        if sel and str(sel) in self.tree.get_children():
            self.tree.selection_set(str(sel))
        elif self.tree.get_children():
            self.tree.selection_set(self.tree.get_children()[0])
        self.show_history()
        self._update_status()

    def selected_id(self):
        sel = self.tree.selection()
        return int(sel[0]) if sel else None

    def show_history(self):
        self.hist.delete(*self.hist.get_children())
        pid = self.selected_id()
        if pid is None:
            self.hist_title.configure(text="価格の移り変わり（商品を追加してください）")
            return
        p = self.products.get(pid)
        self.hist_title.configure(text=f"価格の移り変わり：{p['name'] if p else ''}")
        con = core.connect()
        try:
            rows = con.execute("SELECT * FROM fetches WHERE product_id=? ORDER BY fetched_at DESC, id DESC",
                               (pid,)).fetchall()
            oks = [r for r in rows if r["ok"]]
            mins = {}
            for r in oks:
                m = con.execute("SELECT MIN(price) FROM observations WHERE fetch_id=?", (r["id"],)).fetchone()[0]
                mins[r["id"]] = m
            prev_of = {}
            for i, r in enumerate(oks):
                prev_of[r["id"]] = mins[oks[i + 1]["id"]] if i + 1 < len(oks) else None
            for r in rows:
                if not r["ok"]:
                    first = (r["error"] or "").splitlines()[0] if r["error"] else ""
                    self.hist.insert("", "end", text=fmt_time(r["fetched_at"]), tags=("err",),
                                     values=("エラー", "", "", "", first))
                    continue
                obs = core.observations_of(con, r["id"])
                m, pv = mins[r["id"]], prev_of[r["id"]]
                diff = m - pv if m is not None and pv is not None else None
                top = obs[0] if obs else None
                node = self.hist.insert("", "end", text=fmt_time(r["fetched_at"]),
                                        values=(core.yen(m) if obs else "見つからず", fmt_diff(diff),
                                                top["postage"] if top else "", top["shop_name"] if top else "",
                                                top["item_name"] if top else ""))
                for o in obs:
                    self.hist.insert(node, "end", iid=f"o{o['id']}", text=f"　{o['rank']}位",
                                     values=(core.yen(o["price"]), "", o["postage"], o["shop_name"], o["item_name"]))
        finally:
            con.close()

    def _open_url(self, _e=None):
        sel = self.hist.selection()
        if not sel:
            return
        iid = sel[0]
        if not iid.startswith("o"):
            kids = self.hist.get_children(iid)
            if not kids:
                return
            iid = kids[0]
        con = core.connect()
        try:
            row = con.execute("SELECT item_url FROM observations WHERE id=?", (int(iid[1:]),)).fetchone()
        finally:
            con.close()
        if row and row["item_url"]:
            webbrowser.open(row["item_url"])

    # ------------------------------------------------------------ 操作
    def fetch_now(self):
        s = core.load_settings()
        if core.settings_missing(s):
            self.log(f"設定が必要です（{'・'.join(core.settings_missing(s))} が未入力）。右上の「設定」から入力してください。")
            self.log("終了")
            return
        con = core.connect()
        try:
            ps = core.list_products(con)
        finally:
            con.close()
        if not ps:
            self.log("監視する商品がまだありません。「＋ 商品を追加」から登録してください。")
            self.log("終了")
            return
        self._start_fetch(ps, "manual")

    def add_product(self):
        def save(_p, v):
            try:
                con = core.connect()
                try:
                    pid = core.add_product(con, v["name"], v["keyword"], v["model"], v["ng"], v["min"])
                finally:
                    con.close()
                self.log(f"商品を追加しました：{v['name']}（検索キーワード：{v['keyword'].strip() or v['name']}）")
                self.log("終了")
                self.refresh()
                self.tree.selection_set(str(pid))
            except Exception as e:
                self.show_error("商品の追加でエラーが起きました", e)
        ProductDialog(self.root, None, save)

    def edit_product(self):
        pid = self.selected_id()
        if pid is None:
            return

        def save(p, v):
            try:
                con = core.connect()
                try:
                    core.update_product(con, p["id"], v["name"], v["keyword"], v["model"], v["ng"], v["min"])
                finally:
                    con.close()
                self.log(f"商品を変更しました：{v['name']}")
                self.log("終了")
                self.refresh()
            except Exception as e:
                self.show_error("商品の変更でエラーが起きました", e)
        ProductDialog(self.root, self.products[pid], save)

    def delete_product(self):
        pid = self.selected_id()
        if pid is None:
            return
        p = self.products[pid]
        if not messagebox.askyesno(core.APP_NAME, f"「{p['name']}」を監視から外しますか？\n\n"
                                   "これまでに集めた価格の履歴は消さずに残し、JSON書き出しにも含めます。"):
            return
        con = core.connect()
        try:
            core.remove_product(con, pid)
        finally:
            con.close()
        self.log(f"監視から外しました：{p['name']}（履歴は保存したままです）")
        self.log("終了")
        self.refresh()

    def export_json(self):
        dlg = tk.Toplevel(self.root)
        dlg.title("JSON書き出し")
        dlg.resizable(False, False)
        f = ttk.Frame(dlg, padding=14)
        f.pack()
        mode = tk.StringVar(value="best")
        ttk.Label(f, text="データ蔵に渡すJSONを書き出します", font=("", 13, "bold")).pack(anchor="w")
        ttk.Radiobutton(f, text="商品ごと・日ごとの最安値1件（データ蔵向け・おすすめ）", value="best",
                        variable=mode).pack(anchor="w", pady=(8, 0))
        ttk.Radiobutton(f, text="取得ごとの上位5件すべて", value="all", variable=mode).pack(anchor="w")
        ttk.Label(f, text="どちらでも、楽天レーダーの全履歴（読み込みで復元できる分）は一緒に入ります。",
                  foreground="#666").pack(anchor="w", pady=(6, 0))

        def go():
            dlg.destroy()
            desk = Path.home() / "Desktop"
            path = filedialog.asksaveasfilename(
                title="JSON書き出し", defaultextension=".json", initialfile=core.export_filename(),
                initialdir=str(desk if desk.exists() else Path.home()), filetypes=[("JSON", "*.json")])
            if not path:
                return
            try:
                con = core.connect()
                try:
                    data = core.export_data(con, all_ranks=(mode.get() == "all"))
                finally:
                    con.close()
                Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
                self.log(f"JSON書き出し：{path}\n　データ蔵向けレコード {len(data['records'])}件／"
                         f"全履歴 商品{len(data['radar']['products'])}・取得{len(data['radar']['fetches'])}・"
                         f"価格{len(data['radar']['observations'])}件")
                self.log("データ蔵では「相場」タブ →「読み込み」でこのファイルを選びます（出所は自動で「楽天」になります）。")
                self.log("終了")
            except Exception as e:
                self.show_error("JSON書き出しでエラーが起きました", e)
        b = ttk.Frame(f)
        b.pack(fill="x", pady=(12, 0))
        ttk.Button(b, text="やめる", command=dlg.destroy).pack(side="right")
        ttk.Button(b, text="書き出す…", command=go).pack(side="right", padx=6)
        dlg.transient(self.root)
        dlg.grab_set()

    def import_json(self):
        path = filedialog.askopenfilename(title="JSON読み込み", filetypes=[("JSON", "*.json"), ("すべて", "*")])
        if not path:
            return
        try:
            text = Path(path).read_text("utf-8-sig")
            try:
                obj = json.loads(text)
            except ValueError as e:
                raise core.RadarError("JSONとして読めませんでした", f"{path}\n{e}\n先頭500文字:\n{text[:500]}")
            con = core.connect()
            try:
                r = core.import_data(con, obj)
            finally:
                con.close()
            self.log(f"JSON読み込み：{path}\n　商品 新規{r['products'][0]}・重複{r['products'][1]}／"
                     f"取得 新規{r['fetches'][0]}・重複{r['fetches'][1]}／価格 新規{r['observations'][0]}・重複{r['observations'][1]}"
                     "（重複は足していません）")
            if r["skipped"]:
                self.log(f"取り込めなかった行 {len(r['skipped'])}件：\n" + "\n".join(r["skipped"]))
            self.log("終了")
            self.refresh()
        except Exception as e:
            self.show_error("JSON読み込みでエラーが起きました", e)


def main():
    root = tk.Tk()
    try:
        app = App(root)
    except Exception:
        messagebox.showerror(core.APP_NAME, "起動でエラーが起きました\n\n" + traceback.format_exc())
        raise
    root.report_callback_exception = lambda et, ev, tb: app.show_error(
        "画面の処理でエラーが起きました", "".join(traceback.format_exception(et, ev, tb)))
    root.mainloop()


if __name__ == "__main__":
    main()
