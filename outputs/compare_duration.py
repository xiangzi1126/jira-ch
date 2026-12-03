# -*- coding: utf-8 -*-
"""对比新旧数据的续费时长：备份(删除前) vs 重建清单(删除后)"""
import csv

BACKUP_CSV = r"D:\jira-ch\outputs\backup_chinese_region_deleted_20261105_100045.csv"
REBUILT_CSV = r"D:\jira-ch\outputs\rebuilt_subtasks_20261105_104700.csv"


def norm(v):
    """'1.0' -> '1'，空 -> '-'"""
    v = (v or "").strip()
    if not v:
        return "-"
    try:
        return str(int(float(v)))
    except ValueError:
        return v


def main():
    # 备份：资源ID -> 旧时长集合
    old_map = {}
    with open(BACKUP_CSV, "r", encoding="utf-8-sig") as fp:
        for r in csv.DictReader(fp):
            old_map.setdefault(r["资源ID"].strip(), set()).add(norm(r["续费时长（月）"]))

    rows = []
    with open(REBUILT_CSV, "r", encoding="utf-8-sig") as fp:
        for r in csv.DictReader(fp):
            rid = r["资源ID"].strip()
            old_set = old_map.get(rid, set())
            old_str = "/".join(sorted(old_set)) if old_set else "-"
            new_str = norm(r["新续费时长（月）"])
            same = old_set == {new_str} if old_set else None
            rows.append({
                "资源ID": rid,
                "账号": r["账号"],
                "旧Issue Key": r["旧Issue Key"],
                "旧时长(月)": old_str,
                "新Issue Key": r["新Issue Key"],
                "新时长(月)": new_str,
                "是否一致": "✅ 一致" if same else ("❌ 变化" if same is False else "⚠️ 旧值缺失"),
            })

    same_cnt = sum(1 for x in rows if x["是否一致"] == "✅ 一致")
    diff_cnt = sum(1 for x in rows if x["是否一致"] == "❌ 变化")

    print(f"对比 {len(rows)} 个重建资源ID：时长一致 {same_cnt}，发生变化 {diff_cnt}\n")

    print("--- 时长发生变化的 ---")
    for x in rows:
        if x["是否一致"] == "❌ 变化":
            print(f"  {x['账号']}  {x['资源ID']}  旧={x['旧时长(月)']} → 新={x['新时长(月)']}  ({x['旧Issue Key']} → {x['新Issue Key']})")

    print("\n--- 时长一致的 ---")
    for x in rows:
        if x["是否一致"] == "✅ 一致":
            print(f"  {x['账号']}  {x['资源ID']}  时长={x['新时长(月)']}  ({x['新Issue Key']})")

    # 汇总分布
    from collections import Counter
    print("\n新时长分布:", dict(Counter(x["新时长(月)"] for x in rows)))
    print("旧时长分布(按资源ID去重后取并集):", dict(Counter("/".join(sorted(s)) for s in old_map.values())))


if __name__ == "__main__":
    main()
