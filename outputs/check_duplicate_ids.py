# -*- coding: utf-8 -*-
"""检查所有续费明细子任务，列出资源ID(customfield_10487)重复的"""
import requests
import configparser
import csv
import os
from collections import defaultdict
from datetime import datetime
from requests.auth import HTTPBasicAuth

CONFIG_PATH = r"D:\jira-ch\code\jira\config\jira_config.ini"
OUT_CSV = os.path.join(r"D:\jira-ch\outputs", f"duplicate_resource_ids_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv")

config = configparser.ConfigParser()
config.read(CONFIG_PATH, encoding="utf-8")
DOMAIN = config.get("jira", "domain")
AUTH = HTTPBasicAuth(config.get("jira", "user_name"), config.get("jira", "access_token"))
API_SEARCH = f"https://{DOMAIN}/rest/api/3/search/jql"
FIELDS = "key,status,parent,customfield_10488,customfield_10493,customfield_10484,customfield_10813,customfield_10487"


def main():
    all_rows = []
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
            all_rows.append({
                "资源ID": str(f.get("customfield_10487") or "").strip(),
                "Issue Key": it["key"],
                "平台": platform,
                "账号": f.get("customfield_10484") or "",
                "状态": (f.get("status") or {}).get("name", ""),
                "父任务": (f.get("parent") or {}).get("key", ""),
                "地域": str(region).strip(),
                "续费时长（月）": "" if duration is None else str(duration),
            })
        page_token = data.get("nextPageToken")
        if not page_token:
            break

    print(f"续费明细子任务总数: {len(all_rows)}")

    groups = defaultdict(list)
    for r in all_rows:
        if r["资源ID"]:
            groups[r["资源ID"]].append(r)

    dup_groups = {k: v for k, v in groups.items() if len(v) > 1}
    dup_rows = [r for v in dup_groups.values() for r in v]
    empty_cnt = sum(1 for r in all_rows if not r["资源ID"])

    print(f"资源ID重复: {len(dup_groups)} 个ID，涉及 {len(dup_rows)} 条工单  |  资源ID为空: {empty_cnt} 条\n")

    if dup_groups:
        for rid, items in sorted(dup_groups.items(), key=lambda kv: -len(kv[1])):
            print(f"资源ID: {rid}  （{len(items)} 条）")
            for r in items:
                print(f"    {r['Issue Key']}  平台={r['平台'] or '(空)'}  账号={r['账号']}  状态={r['状态']}  地域={r['地域'] or '(空)'}  时长={r['续费时长（月）'] or '(空)'}")

        with open(OUT_CSV, "w", newline="", encoding="utf-8-sig") as fp:
            w = csv.DictWriter(fp, fieldnames=["资源ID", "Issue Key", "平台", "账号", "状态", "父任务", "地域", "续费时长（月）"])
            w.writeheader()
            w.writerows(dup_rows)
        print(f"\n重复清单已写入: {OUT_CSV}")
    else:
        print("✅ 无资源ID重复的子任务")


if __name__ == "__main__":
    main()
