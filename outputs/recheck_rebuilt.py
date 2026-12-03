# -*- coding: utf-8 -*-
"""对比删除前备份与 Jira 现状：按资源ID找出被重建的子任务"""
import requests
import configparser
import csv
import os
from datetime import datetime
from requests.auth import HTTPBasicAuth

CONFIG_PATH = r"D:\jira-ch\code\jira\config\jira_config.ini"
BACKUP_CSV = r"D:\jira-ch\outputs\backup_chinese_region_deleted_20261105_100045.csv"
OUT_CSV = os.path.join(r"D:\jira-ch\outputs", f"rebuilt_subtasks_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv")

config = configparser.ConfigParser()
config.read(CONFIG_PATH, encoding="utf-8")
DOMAIN = config.get("jira", "domain")
AUTH = HTTPBasicAuth(config.get("jira", "user_name"), config.get("jira", "access_token"))
API_SEARCH = f"https://{DOMAIN}/rest/api/3/search/jql"
FIELDS = "key,status,parent,customfield_10488,customfield_10493,customfield_10484,customfield_10813,customfield_10487"


def load_backup():
    with open(BACKUP_CSV, "r", encoding="utf-8-sig") as fp:
        rows = list(csv.DictReader(fp))
    # 资源ID → [备份行]（备份里有 6 条重复单，同 ID 可能 2 行）
    id_map = {}
    for r in rows:
        id_map.setdefault(r["资源ID"].strip(), []).append(r)
    return rows, id_map


def search_current():
    rows = []
    page_token = None
    while True:
        params = {"jql": 'type = "续费明细"', "fields": FIELDS, "maxResults": 200}
        if page_token:
            params["nextPageToken"] = page_token
        resp = requests.get(API_SEARCH, params=params, auth=AUTH, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        for it in data.get("issues", []):
            f = it.get("fields", {}) or {}
            region = f.get("customfield_10488") or ""
            if isinstance(region, dict):
                region = region.get("value", "")
            platform_raw = f.get("customfield_10493")
            platform = platform_raw.get("value", "") if isinstance(platform_raw, dict) else str(platform_raw or "")
            duration = f.get("customfield_10813")
            rows.append({
                "资源ID": str(f.get("customfield_10487") or "").strip(),
                "新Issue Key": it["key"],
                "账号": f.get("customfield_10484") or "",
                "状态": (f.get("status") or {}).get("name", ""),
                "父任务": (f.get("parent") or {}).get("key", ""),
                "新地域": str(region).strip(),
                "新续费时长（月）": "" if duration is None else str(duration),
            })
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    return rows


def main():
    backup_rows, backup_id_map = load_backup()
    print(f"[备份] 删除前共 {len(backup_rows)} 条，去重后 {len(backup_id_map)} 个资源ID")

    current = search_current()
    current_by_id = {}
    for c in current:
        current_by_id.setdefault(c["资源ID"], []).append(c)
    print(f"[现状] 当前续费明细子任务共 {len(current)} 条")

    rebuilt, not_rebuilt = [], []
    for rid, bk_rows in backup_id_map.items():
        hits = current_by_id.get(rid, [])
        if hits:
            for h in hits:
                rebuilt.append({
                    "资源ID": rid,
                    "旧Issue Key": "、".join(b["Issue Key"] for b in bk_rows),
                    "新Issue Key": h["新Issue Key"],
                    "账号": h["账号"],
                    "状态": h["状态"],
                    "父任务": h["父任务"],
                    "旧地域": bk_rows[0]["地域"],
                    "新地域": h["新地域"],
                    "新续费时长（月）": h["新续费时长（月）"] or "(空)",
                })
        else:
            not_rebuilt.append({"资源ID": rid, "旧Issue Key": "、".join(b["Issue Key"] for b in bk_rows), "账号": bk_rows[0]["账号"], "旧地域": bk_rows[0]["地域"]})

    print(f"\n[结果] 已重建 {len(rebuilt)} 条（覆盖 {len({r['资源ID'] for r in rebuilt})} 个资源ID）；未重建 {len(not_rebuilt)} 个资源ID")

    if rebuilt:
        print("\n已重建明细:")
        for r in rebuilt:
            print(f"  {r['新Issue Key']}  账号={r['账号']}  状态={r['状态']}  资源ID={r['资源ID']}  旧地域={r['旧地域']}→新地域={r['新地域'] or '(空)'}  时长={r['新续费时长（月）']}")

    if not_rebuilt:
        print("\n未重建清单（资源已不在当前续费账单/被过滤）:")
        for r in not_rebuilt:
            print(f"  资源ID={r['资源ID']}  账号={r['账号']}  旧地域={r['旧地域']}")

    with open(OUT_CSV, "w", newline="", encoding="utf-8-sig") as fp:
        w = csv.DictWriter(fp, fieldnames=["资源ID", "旧Issue Key", "新Issue Key", "账号", "状态", "父任务", "旧地域", "新地域", "新续费时长（月）"])
        w.writeheader()
        w.writerows(rebuilt)
    print(f"\n已重建清单已写入: {OUT_CSV}")


if __name__ == "__main__":
    main()
