# -*- coding: utf-8 -*-
"""只读检查：列出所有续费明细子任务中，地域(customfield_10488)为中文的记录"""
import requests
import configparser
import csv
import os
import re
from requests.auth import HTTPBasicAuth

CONFIG_PATH = r"D:\jira-ch\code\jira\config\jira_config.ini"
OUT_DIR = r"D:\jira-ch\outputs"
OUT_CSV = os.path.join(OUT_DIR, "renewal_subtasks_chinese_region.csv")

config = configparser.ConfigParser()
config.read(CONFIG_PATH, encoding="utf-8")
DOMAIN = config.get("jira", "domain")
USER = config.get("jira", "user_name")
TOKEN = config.get("jira", "access_token")
AUTH = HTTPBasicAuth(USER, TOKEN)

API = f"https://{DOMAIN}/rest/api/3/search/jql"
JQL = 'type = "续费明细"'
FIELDS = "key,status,parent,customfield_10488,customfield_10493,customfield_10484,customfield_10813,customfield_10487"

def has_chinese(s: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", s or ""))

def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    all_rows = []
    page_token = None
    page_no = 0
    while True:
        page_no += 1
        params = {"jql": JQL, "fields": FIELDS, "maxResults": 200}
        if page_token:
            params["nextPageToken"] = page_token
        resp = requests.get(API, params=params, auth=AUTH, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        issues = data.get("issues", [])
        for it in issues:
            f = it.get("fields", {}) or {}
            region = f.get("customfield_10488") or ""
            if isinstance(region, dict):
                region = region.get("value", "")
            platform_raw = f.get("customfield_10493")
            platform = platform_raw.get("value", "") if isinstance(platform_raw, dict) else str(platform_raw or "")
            parent_key = (f.get("parent") or {}).get("key", "")
            duration = f.get("customfield_10813")
            res_id = f.get("customfield_10487") or ""
            all_rows.append({
                "Issue Key": it["key"],
                "平台": platform,
                "账号": f.get("customfield_10484") or "",
                "状态": (f.get("status") or {}).get("name", ""),
                "父任务": parent_key,
                "资源ID": str(res_id).strip(),
                "地域": str(region).strip(),
                "续费时长（月）": "" if duration is None else str(duration),
            })
        page_token = data.get("nextPageToken")
        if not page_token:
            break

    total = len(all_rows)
    cn_rows = [r for r in all_rows if has_chinese(r["地域"])]
    other_rows = [r for r in all_rows if r["地域"] and not has_chinese(r["地域"])]
    empty_rows = [r for r in all_rows if not r["地域"]]

    print(f"续费明细子任务总数: {total}")
    print(f"地域为中文: {len(cn_rows)}  |  地域为英文/region id: {len(other_rows)}  |  地域为空: {len(empty_rows)}")

    if cn_rows:
        # 按地域值统计
        from collections import Counter
        cnt = Counter(r["地域"] for r in cn_rows)
        print("\n中文地域值分布:")
        for val, c in cnt.most_common():
            print(f"  {val}: {c} 条")

        print("\n明细（最多展示 200 条）:")
        for r in cn_rows[:200]:
            print(f"  {r['Issue Key']}  账号={r['账号']}  状态={r['状态']}  资源ID={r['资源ID'] or '(空)'}  地域={r['地域']}  续费时长={r['续费时长（月）'] or '(空)'}")

        # 写 CSV
        with open(OUT_CSV, "w", newline="", encoding="utf-8-sig") as fp:
            w = csv.DictWriter(fp, fieldnames=["Issue Key", "平台", "账号", "状态", "父任务", "资源ID", "地域", "续费时长（月）"])
            w.writeheader()
            w.writerows(cn_rows)
        print(f"\n中文地域清单已写入: {OUT_CSV}")

if __name__ == "__main__":
    main()
