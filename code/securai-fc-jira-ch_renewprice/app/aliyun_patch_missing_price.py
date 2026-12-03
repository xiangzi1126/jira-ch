# -*- coding: utf-8 -*-
"""
阿里云询价遗漏资源修补工具 (aliyun_patch_missing_price.py)
功能：
1. 读取【上月】的续费账单 (aliyun_renewal_bill_YYYY-MM.csv) 和【本月】的询价结果 (aliyun_renewal_price_YYYY-MM.csv)。
2. 【按续费方式筛选】：手动续费=下月到期；自动续费=今天至下月底到期；不续费=排除。
3. 【自动修补】：找出在账单中但未被询价的资源，按续费周期从历史通用账单估算：
   - 续费 1 个月  → 查【上月】账单
   - 续费 12 个月 → 查【到期月往前推 12 个月】的账单（容错 ±1 个月）
   - 估算值仅作预算参考，非实时询价；取不到时回退为「请联络管理员」+ 最终价 0。
4. 【无损追加】：严格对齐询价结果文件的原生表头，将遗漏资源直接追加写入 aliyun_renewal_price 文件中。

⚠️ 说明：账单估算的价格是「上次花了多少」，不是「这次要花多少」。
   价格稳定时两者相同（1 个月周期实测 95% 与询价 API 一分不差），涨价时会偏低。
"""

import os
import sys
import csv
import logging
import calendar
import json
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, Tuple

# ===================== 全局配置与路径定义 =====================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.normpath(os.path.join(BASE_DIR, '../../jira/data'))
LOG_FILE = os.path.normpath(os.path.join(BASE_DIR, '../../jira/log/patch_missing_price.log'))

# 子任务快照（提供每个资源的「续费时长（月）」，决定查哪个月的账单）
SBU_CSV_NAME = 'jira_get_renewal_sbu_issues.csv'

# 取价时按顺序尝试的金额列（兼容不同版本的账单导表）
AMOUNT_COLUMNS = ('消费金额', '原价', 'PretaxAmount', 'PretaxGrossAmount', 'PaymentAmount', '最终价')

# 12 个月周期：到期月往前推的候选偏移（购买月通常是 -12，偶尔落在前后一个月）
YEARLY_CANDIDATE_OFFSETS = (-12, -13, -11)


# ===================== 日志初始化配置 =====================
def init_logger() -> logging.Logger:
    """初始化可视化日志配置"""
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    log_format = logging.Formatter('%(asctime)s [%(levelname)s] [Line %(lineno)d] - %(message)s')

    file_handler = logging.FileHandler(LOG_FILE, encoding='utf-8')
    file_handler.setFormatter(log_format)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(log_format)

    logger = logging.getLogger(__name__)
    logger.setLevel(logging.INFO)
    logger.addHandler(file_handler)
    logger.addHandler(console_handler)
    return logger


logger = init_logger()


class AliyunMissingResourcePatcher:

    # ---------------- 筛选 ----------------
    @staticmethod
    def should_include_resource(row: dict, next_month_str: str, today_str: str, next_month_end_str: str) -> bool:
        """
        根据续费方式判断资源是否纳入统计范围：
        - 不续费：排除（不会产生费用）
        - 自动续费：今天 ~ 下个月最后一天之间到期（会在这段时间内自动扣费）
        - 其他（手动续费 / 未知）：下月到期
        """
        renew_method = row.get('续费方式', '').strip()
        if renew_method == '不续费':
            return False
        expire_time = row.get('资源到期时间', '').strip().replace('/', '-')
        expire_date = expire_time[:10]
        if renew_method == '自动续费':
            return today_str <= expire_date <= next_month_end_str
        return expire_time.startswith(next_month_str)

    # ---------------- 时间推算 ----------------
    @staticmethod
    def get_next_month_str(current_date: datetime) -> str:
        """精准计算下个月的 YYYY-MM 字符串"""
        days_in_month = calendar.monthrange(current_date.year, current_date.month)[1]
        next_month_date = current_date + timedelta(days=days_in_month)
        return next_month_date.strftime("%Y-%m")

    @staticmethod
    def get_last_month_str(current_date: datetime) -> str:
        """精准计算上个月的 YYYY-MM 字符串"""
        first_day_of_current = current_date.replace(day=1)
        last_month_date = first_day_of_current - timedelta(days=1)
        return last_month_date.strftime("%Y-%m")

    @staticmethod
    def get_last_year_same_month_str(current_date: datetime) -> str:
        """精准计算去年同月的 YYYY-MM 字符串（如 2026-12 -> 2025-12）"""
        return f"{current_date.year - 1}-{current_date.month:02d}"

    @staticmethod
    def shift_month(year: int, month: int, delta: int) -> Tuple[int, int]:
        """按月平移，返回 (年, 月)"""
        total = year * 12 + (month - 1) + delta
        return total // 12, total % 12 + 1

    @staticmethod
    def build_candidate_months(expire_time: str, months: float,
                               last_month_str: str, last_year_same_month_str: str) -> list:
        """
        按续费周期给出候选账单月份（按优先级）：
        - 1 个月（及其他）：上月
        - 12 个月：到期月 −12 / −13 / −11
          原因：12 个月是预付，账单在【购买月】一次性记整笔，而购买月 ≈ 到期月 −12，
                实际偶尔落在 −13，故容错前后各一个月。
                若改用「今天的去年同月」，在补价场景下等于 到期月 −13，实测 17 条只命中 1 条。
        """
        if months != 12.0:
            return [last_month_str]

        raw = (expire_time or '').strip().replace('/', '-')
        try:
            dt = datetime.strptime(raw.replace('T', ' ').replace('Z', '')[:19], '%Y-%m-%d %H:%M:%S')
        except (ValueError, TypeError):
            logger.warning(f"   到期时间无法解析（{expire_time!r}），回退为去年同月 [{last_year_same_month_str}]")
            return [last_year_same_month_str]

        months_out = []
        for offset in YEARLY_CANDIDATE_OFFSETS:
            y, m = AliyunMissingResourcePatcher.shift_month(dt.year, dt.month, offset)
            months_out.append(f"{y}-{m:02d}")
        return months_out

    # ---------------- 续费时长 ----------------
    @staticmethod
    def load_duration_map() -> Dict[str, float]:
        """
        从子任务快照读取每个资源的续费时长（月）：资源ID -> 月数。
        缺失或解析失败按 1.0 处理（与询价脚本的兜底口径保持一致）。
        """
        path = os.path.join(DATA_DIR, SBU_CSV_NAME)
        duration_map: Dict[str, float] = {}
        if not os.path.exists(path):
            logger.warning(f"⚠️ 未找到子任务快照 {path}，所有资源按 1 个月处理")
            return duration_map

        with open(path, 'r', encoding='utf-8') as f:
            for row in csv.DictReader(f):
                res_id = (row.get('ID') or '').strip()
                if not res_id:
                    continue
                raw = (row.get('续费时长（月）') or '').strip()
                try:
                    duration_map[res_id] = float(raw) if raw else 1.0
                except ValueError:
                    duration_map[res_id] = 1.0
        logger.info(f"   └─ 已加载续费时长: {len(duration_map)} 条")
        return duration_map

    # ---------------- 历史账单取价 ----------------
    @staticmethod
    def query_one_month(res_id: str, target_month: str) -> Tuple[Optional[float], str, str]:
        """查单个月份的账单，返回 (金额 or None, 币种, 说明)。同月多条记录求和。"""
        bill_path = os.path.join(DATA_DIR, f'aliyun_bill_{target_month}.csv')
        if not os.path.exists(bill_path):
            return None, '', f'缺少 {target_month} 账单'

        total = 0.0
        currency = ''
        hit_rows = 0
        try:
            with open(bill_path, 'r', encoding='utf-8-sig') as f:
                for row in csv.DictReader(f):
                    if (row.get('资源id') or '').strip() != res_id:
                        continue
                    hit_rows += 1
                    for col in AMOUNT_COLUMNS:
                        raw = (row.get(col) or '').strip()
                        if not raw:
                            continue
                        try:
                            total += float(raw)
                            break
                        except ValueError:
                            continue
                    if not currency:
                        currency = (row.get('币种') or row.get('Currency') or '').strip()
        except Exception as e:
            logger.error(f"   读取账单 {bill_path} 异常: {str(e)}")
            return None, '', f'读取 {target_month} 账单失败'

        if hit_rows == 0:
            return None, '', f'{target_month} 账单中无此资源'
        if total <= 0:
            return None, '', f'{target_month} 账单金额为 {total:.2f}（非正数）'

        return total, (currency or 'CNY'), target_month

    @staticmethod
    def query_price_from_history_bill(res_id: str, candidate_months: list) -> Tuple[Optional[float], str, str]:
        """
        遍历候选月份，返回第一个有正金额的结果。
        返回 (金额 or None, 币种, 命中月份 或 失败原因)。
        """
        reasons = []
        for month in candidate_months:
            price, currency, detail = AliyunMissingResourcePatcher.query_one_month(res_id, month)
            if price is not None:
                return price, currency, detail
            reasons.append(detail)
        return None, '', '；'.join(reasons) if reasons else '无候选月份'

    @staticmethod
    def main():
        logger.info("════════════════════════════════════════════════════════════════════════════════")
        logger.info(" 🚀 阿里云询价遗漏资源修补工具 (Patch Missing Price)")
        logger.info("════════════════════════════════════════════════════════════════════════════════")

        # 1. 计算时间节点
        today = datetime.today()
        current_month_str = today.strftime("%Y-%m")
        last_month_str = AliyunMissingResourcePatcher.get_last_month_str(today)
        next_month_str = AliyunMissingResourcePatcher.get_next_month_str(today)
        last_year_same_month_str = AliyunMissingResourcePatcher.get_last_year_same_month_str(today)
        today_str = today.strftime("%Y-%m-%d")
        first_day_of_next = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
        days_in_next = calendar.monthrange(first_day_of_next.year, first_day_of_next.month)[1]
        next_month_end_str = f"{next_month_str}-{days_in_next:02d}"

        logger.info(
            f"📅 执行周期: 当前询价月份 [{current_month_str}] | 对比账单月份: [{last_month_str}] | 手动续费过滤: [{next_month_str}] | 自动续费过滤: [{today_str} ~ {next_month_end_str}] | 不续费=排除")
        logger.info(
            f"💰 估算口径: 续费 1 个月 → [{last_month_str}] 账单 | 续费 12 个月 → 到期月往前 12 个月（容错 ±1，回退 [{last_year_same_month_str}]）")

        # 2. 构造文件路径
        bill_csv_path = os.path.join(DATA_DIR, f'aliyun_renewal_bill_{last_month_str}.csv')
        price_csv_path = os.path.join(DATA_DIR, f'aliyun_renewal_price_{current_month_str}.csv')

        # 3. 前置文件校验
        if not os.path.exists(bill_csv_path):
            logger.error(f"❌ 致命错误: 未找到账单文件: {bill_csv_path}")
            sys.exit(1)
        if not os.path.exists(price_csv_path):
            logger.error(f"❌ 致命错误: 未找到询价结果文件: {price_csv_path}")
            sys.exit(1)

        # 4. 读取 Price 表，获取全量已询价 ID 及表头结构
        processed_ids = set()
        price_fieldnames = []
        logger.info(f"📂 正在解析现有询价池: {os.path.basename(price_csv_path)}")

        with open(price_csv_path, 'r', encoding='utf-8-sig') as f:
            reader = csv.DictReader(f)
            if reader.fieldnames:
                price_fieldnames = list(reader.fieldnames)
            for row in reader:
                res_id = row.get('资源id', '').strip()
                if res_id:
                    processed_ids.add(res_id)

        logger.info(f"   └─ 成功提取已询价实例数: {len(processed_ids)} 个 | 识别到表头字段数: {len(price_fieldnames)}")

        # 5. 读取 Bill 表，按续费方式筛选并核对遗漏
        missing_resources = []
        total_bill_rows = 0
        filtered_target_rows = 0

        logger.info(f"📂 正在深度比对账单数据: {os.path.basename(bill_csv_path)}")
        with open(bill_csv_path, 'r', encoding='utf-8-sig') as f:
            reader = csv.DictReader(f)

            for row in reader:
                total_bill_rows += 1
                res_id = row.get('资源id', '').strip()

                # 按续费方式筛选资源
                if AliyunMissingResourcePatcher.should_include_resource(row, next_month_str, today_str, next_month_end_str):
                    filtered_target_rows += 1

                    # 发现遗漏
                    if res_id and res_id not in processed_ids:
                        missing_resources.append(row)

        logger.info(
            f"   └─ 账单总扫描: {total_bill_rows} 行 | 命中目标资源: {filtered_target_rows} 个")
        logger.info(f"   └─ 检出真实遗漏未询价资源: {len(missing_resources)} 个")

        # 6. 修补与追加写入
        if missing_resources:
            logger.info("════════════════════════════════════════════════════════════════════════════════")
            logger.info(" ❖ 遗漏资源修补进程启动 ❖ ")
            logger.info("════════════════════════════════════════════════════════════════════════════════")

            duration_map = AliyunMissingResourcePatcher.load_duration_map()

            # 记录用于展示的日志结构
            debug_preview = []
            traced_count = 0
            traced_amount = 0.0
            untraced_count = 0

            # 以追加模式打开 Price CSV
            with open(price_csv_path, 'a', encoding='utf-8-sig', newline='') as f:
                # extrasaction='ignore' 确保如果 bill 里有多余字段，写入时会自动丢弃，严格防撞墙
                writer = csv.DictWriter(f, fieldnames=price_fieldnames, extrasaction='ignore')

                for res in missing_resources:
                    res_id = (res.get('资源id') or '').strip()
                    expire_time = (res.get('资源到期时间') or '').strip()

                    # 按续费周期决定候选账单月份
                    months = duration_map.get(res_id, 1.0)
                    candidates = AliyunMissingResourcePatcher.build_candidate_months(
                        expire_time, months, last_month_str, last_year_same_month_str)
                    price, currency, detail = AliyunMissingResourcePatcher.query_price_from_history_bill(
                        res_id, candidates)

                    if price is not None:
                        # 取到历史价：写入价格，描述保留“未被本次询价”并标明是估算
                        res['描述'] = f'该资源未被本次询价，已按 {detail} 账单估算（续费 {months:g} 个月，非实时询价）'
                        res['原价'] = f'{price:.2f}'
                        res['折扣'] = ''
                        res['货币单位'] = currency
                        res['最终价'] = f'{price:.2f}'
                        traced_count += 1
                        traced_amount += price
                        logger.info(
                            f"   💰 账单估算成功: {res_id} | 续费 {months:g} 个月 | 命中 {detail} | {price:.2f} {currency}")
                    else:
                        # 取不到：维持原有兜底
                        res['描述'] = '该资源未被查询，请联络管理员'
                        res['最终价'] = 0
                        untraced_count += 1
                        logger.warning(
                            f"   ⚠️ 账单估算失败: {res_id} | 续费 {months:g} 个月 | 候选 {candidates} | {detail}")

                    writer.writerow(res)

                    debug_preview.append({
                        "资源ID": res.get('资源id'),
                        "产品类型": res.get('产品类型', ''),
                        "到期时间": expire_time,
                        "续费月数": months,
                        "候选账单": candidates,
                        "命中账单": detail if price is not None else '-',
                        "最终价": res.get('最终价'),
                        "写入描述": res.get('描述')
                    })

            # 可视化打印追加的资源指纹
            logger.info("🔍 已将以下资源追加至询价结果文件:\n" + json.dumps(debug_preview, indent=4, ensure_ascii=False))
            logger.info(
                f"✅ 修补成功！{len(missing_resources)} 个遗漏资源已无缝追加至: {os.path.basename(price_csv_path)}")
            logger.info(
                f"   ↳ 账单估算取到价: {traced_count} 个，合计 {traced_amount:,.2f} 元；仍无价需人工处理: {untraced_count} 个")
        else:
            logger.info("🎉 完美！所有目标资源均已存在于询价结果中，没有任何遗漏！")

        logger.info("★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★ [STEP: EXECUTION COMPLETE] ★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★")


if __name__ == '__main__':
    AliyunMissingResourcePatcher.main()
