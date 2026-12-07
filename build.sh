#!/bin/bash
# 楽天レーダー by Urushihara — ビルドスクリプト
# PyInstaller で .app を作り、GatePass に渡す zip をデスクトップに置きます。
# 管理者パスワード（sudo）はどこでも使いません。
set -euo pipefail

say() { printf '\n==> %s\n' "$1"; }
fail() { printf '\n[エラー] %s\n' "$1" >&2; exit 1; }

[ "$(uname)" = "Darwin" ] || fail "このスクリプトは Mac 専用です。"

WORK="$(cd "$(dirname "$0")" && pwd)"
cd "$WORK"
[ -f rakuten_radar.py ] && [ -f radar_core.py ] && [ -f RakutenRadar.spec ] || fail "rakuten_radar.py・radar_core.py・RakutenRadar.spec が見つかりません。build.sh と同じフォルダに置いてください。"

APPVER="$(grep -m1 '^VERSION' radar_core.py | cut -d\" -f2)"
APPNAME="楽天レーダー"

# ---------------------------------------------------------------- Python
say "tkinter（画面部品）が使える Python を探しています"
has_tk() { "$1" -c 'import sys, tkinter, sqlite3; tkinter.Tcl(); sys.exit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1; }

PY=""
CANDIDATES=(/opt/homebrew/bin/python3 /usr/local/bin/python3)
command -v python3 >/dev/null 2>&1 && CANDIDATES+=("$(command -v python3)")
xcode-select -p >/dev/null 2>&1 && CANDIDATES+=(/usr/bin/python3)
for c in "${CANDIDATES[@]}"; do
  if [ -x "$c" ] && has_tk "$c"; then PY="$c"; break; fi
done

if [ -z "$PY" ]; then
  BREW=""
  for b in /opt/homebrew/bin/brew /usr/local/bin/brew "$(command -v brew || true)"; do [ -x "$b" ] && BREW="$b" && break; done
  if [ -n "$BREW" ]; then
    BPY="$("$BREW" --prefix)/bin/python3"
    if [ -x "$BPY" ]; then
      VER="$("$BPY" -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")')"
      say "Homebrew で python-tk@$VER を入れます（管理者パスワードは不要です）"
      "$BREW" install "python-tk@$VER"
      has_tk "$BPY" && PY="$BPY"
    fi
  fi
fi
[ -n "$PY" ] || fail "tkinter が使える Python が見つかりませんでした。
Homebrew の Python を入れてから、もう一度実行してください:
  brew install python python-tk"
echo "使う Python: $PY ($("$PY" --version 2>&1))"

# ---------------------------------------------------------------- テスト
say "処理本体のテストをしています（楽天APIにはつながりません）"
"$PY" -m unittest discover -s tests || fail "テストが失敗しました。上の内容を確認してください。"

# ---------------------------------------------------------------- venv
say "専用の Python 環境を作り、PyInstaller と certifi を入れています"
rm -rf .venv
"$PY" -m venv .venv
.venv/bin/python -m pip install --upgrade pip -q
.venv/bin/python -m pip install -q -r requirements.txt

# ---------------------------------------------------------------- build
say "PyInstaller で .app を作っています（1〜2分かかります）"
rm -rf build dist
.venv/bin/pyinstaller --noconfirm --clean RakutenRadar.spec
[ -d dist/RakutenRadar.app ] || fail "dist/RakutenRadar.app が作られませんでした。上のログを確認してください。"

# ---------------------------------------------------------------- 完成品
STAGE="$(mktemp -d)"
/usr/bin/ditto dist/RakutenRadar.app "$STAGE/$APPNAME.app"
ZIP="$HOME/Desktop/$APPNAME-$APPVER.zip"
rm -f "$ZIP"
( cd "$STAGE" && /usr/bin/ditto -c -k --sequesterRsrc --keepParent "$APPNAME.app" "$ZIP" )
rm -rf "$STAGE"

say "完成しました"
echo "  完成品 : $ZIP"
echo "  次の手順: この zip を GatePass（ゲートパス）にドラッグ＆ドロップすると「アプリケーション」に入ります。"
echo "  作業フォルダ: $WORK"
open -R "$ZIP" 2>/dev/null || true
