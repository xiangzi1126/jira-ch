# -*- coding: utf-8 -*-
"""删除所有「续费明细」子任务中地域(customfield_10488)为中文的 Issue。
流程：查询锁定 → 备份 CSV → 逐条删除 → 复查确认。已获用户明确确认（44 条全删）。
"""
import requests
import configparser
import csv
import os
import re
import sys
import time
from datetime import datetime
from requests.auth import HTTPBasicAuth

CONFIG_PATH = r"D:\jira-ch\code\jira\config\jira_config.ini"
OUT_DIR = r"D:\jira-ch\outputs"
BACKUP_CSV = os.path.join(OUT_DIR, f"backup_chinese_region_deleted_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv")

config = configparser.ConfigParser()
config.read(CONFIG_PATH, encoding="utf-8")
DOMAIN = config.get("jira", "domain")
USER = config.get("jira", "user_name")
TOKEN = config.get("jira", "access_token")
AUTH = HTTPBasicAuth(USER, TOKEN)
API_SEARCH = f"https://{DOMAIN}/rest/api/3/search/jql"
FIELDS = "key,status,parent,customfield_10488,customfield_10493,customfield_10484,customfield_10813,customfield_10487"

def has_chinese(s):
    return bool(re.search(r"[\u4e00-\u9fff]", s or ""))

def search_chinese_region_rows():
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
            region = str(region).strip()
            if not has_chinese(region):
                continue
            platform_raw = f.get("customfield_10493")
            platform = platform_raw.get("value", "") if isinstance(platform_raw, dict) else str(platform_raw or "")
            rows.append({
                "Issue Key": it["key"],
                "平台": platform,
                "账号": f.get("customfield_10484") or "",
                "状态": (f.get("status") or {}).get("name", ""),
                "父任务": (f.get("parent") or {}).get("key", ""),
                "资源ID": str(f.get("customfield_10487") or "").strip(),
                "地域": region,
                "续费时长（月）": "" if f.get("customfield_10813") is None else str(f.get("customfield_10813")),
            })
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    return rows

def backup(rows):
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(BACKUP_CSV, "w", newline="", encoding="utf-8-sig") as fp:
        w = csv.DictWriter(fp, fieldnames=["Issue Key", "平台", "账号", "状态", "父任务", "资源ID", "地域", "续费时长（月）"])
        w.writeheader()
        w.writerows(rows)
    print(f"[备份] {len(rows)} 条已写入 {BACKUP_CSV}")

def delete_issue(key):
    url = f"https://{DOMAIN}/rest/api/3/issue/{key}?deleteSubtasks=true"
    resp = requests.delete(url, auth=AUTH, headers={"Accept": "application/json"}, timeout=30)
    return resp.status_code == 204, resp.status_code, resp.text[:200]

def main():
    rows = search_chinese_region_rows()
    print(f"[锁定] 地域为中文的续费明细子任务: {len(rows)} 条")
    if not rows:
        print("无可删对象，退出")
        return
    backup(rows)

    ok, fail = [], []
    for i, r in enumerate(rows, 1):
        key = r["Issue Key"]
        success, code, detail = delete_issue(key)
        if success:
            ok.append(key)
            print(f"  [{i}/{len(rows)}] ✅ 已删除 {key}")
        else:
            fail.append((key, code, detail))
            print(f"  [{i}/{len(rows)}] ❌ 删除失败 {key} 状态码={code} 详情={detail}")
        time.sleep(0.3)  # 轻微限速，避免触发 API 限流

    print(f"\n[汇总] 成功 {len(ok)} / 失败 {len(fail)}")
    if fail:
        print("失败清单:")
        for key, code, detail in fail:
            print(f"  {key} - {code} - {detail}")

    # 复查
    time.sleep(2)
    remain = search_chinese_region_rows()
    print(f"[复查] 当前地域为中文的续费明细子任务剩余: {len(remain)} 条")
    if remain:
        for r in remain:
            print(f"  残留: {r['Issue Key']} 地域={r['地域']}")
    print("DONE" if not fail and not remain else "DONE_WITH_ISSUES")

if __name__ == "__main__":
    main()
