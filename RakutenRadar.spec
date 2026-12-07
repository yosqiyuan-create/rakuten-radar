# -*- mode: python ; coding: utf-8 -*-
# 楽天レーダー by Urushihara — PyInstaller の設定（build.sh から使います）
from PyInstaller.utils.hooks import collect_data_files

a = Analysis(["rakuten_radar.py"], datas=collect_data_files("certifi"),
             hiddenimports=["certifi", "radar_core"])
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="RakutenRadar",
          console=False)
coll = COLLECT(exe, a.binaries, a.datas, name="RakutenRadar")
app = BUNDLE(
    coll,
    name="RakutenRadar.app",
    bundle_identifier="local.urushihara.rakuten-radar",
    info_plist={
        "CFBundleName": "楽天レーダー",
        "CFBundleDisplayName": "楽天レーダー",
        "CFBundleShortVersionString": "1.0.0",
        "CFBundleVersion": "1.0.0",
        "NSHighResolutionCapable": True,
        # 常駐して朝7時に動くため、App Nap（裏に回ったアプリの省電力停止）を使わない
        "NSAppSleepDisabled": True,
    },
)
