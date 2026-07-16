# -*- coding: utf-8 -*-
"""
阿里云 OSS (对象存储/资源包) 真实续费开销询价工具 (账单溯源版)
功能：
1. 【核心机制变更】：因 OSS 资源包不支持 OpenAPI 接口询价，本脚本彻底放弃 BSS 探针调用。
2. 【账单溯源】：通过实例 ID，根据所需的续费周期（1个月/12个月），自动反查历史真实消费账单（上月或去年同月）获取最终价。
3. 【表头自适应】：完美兼容历史账单中的 `消费金额`、`原价` 等多种表头字段变体，精准提取消费数据。
4. 【精准过滤】：新增只处理“下个月到期”的 OSS 实例逻辑，排除不需要当期处理的冗余数据。
"""

import os
import sys
import csv
import re
import logging
from datetime import datetime, timedelta
from typing import Dict, Any, Tuple, Optional

# ===================== 全局配置与路径定义 =====================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.normpath(os.path.join(BASE_DIR, '../../jira/data'))
LOG_FILE = os.path.normpath(os.path.join(BASE_DIR, '../../jira/log/oss_renewal_price.log'))


def init_logger() -> logging.Logger:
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


class AliyunOssRenewalPriceQuery:

    @staticmethod
    def load_duration_mapping() -> Dict[str, float]:
        """从 Jira 工单中加载每个资源的所需续费时长（月）"""
        sbu_csv_path = os.path.join(DATA_DIR, 'jira_get_renewal_sbu_issues.csv')
        duration_map = {}
        if not os.path.exists(sbu_csv_path):
            logger.warning(f"⚠️ 未找到 Jira 周期工单文件 {sbu_csv_path}，默认按 1.0 个月处理。")
            return duration_map
        try:
            with open(sbu_csv_path, 'r', encoding='utf-8') as f:
                reader = csv.DictReader(f)
                for row in reader:
                    instance_id = row.get('ID', '').strip()
                    duration_str = row.get('续费时长（月）', '1.0').strip()
                    if instance_id:
                        try:
                            duration_map[instance_id] = float(duration_str)
                        except ValueError:
                            duration_map[instance_id] = 1.0
        except Exception as e:
            logger.error(f"❌ 读取续费时长失败: {str(e)}")
        return duration_map

    @staticmethod
    def calculate_target_bill_month(expire_time_str: str, duration_months: float) -> Optional[str]:
        """
        根据资源的到期时间和续费周期，推算出应该去查哪个月的历史账单。
        格式期望：'2027-01-17T07:00:00Z' -> 返回 'YYYY-MM'
        """
        if not expire_time_str or expire_time_str == '未知':
            return None

        try:
            # 清洗并解析阿里云的标准 ISO 时间字符串
            clean_time_str = expire_time_str.replace('T', ' ').replace('Z', '').strip()
            expire_dt = datetime.strptime(clean_time_str, "%Y-%m-%d %H:%M:%S")

            # 推算账单月
            if duration_months == 12.0:
                # 查去年同期
                target_year = expire_dt.year - 1
                target_month = expire_dt.month
            else:
                # 查上个月
                if expire_dt.month == 1:
                    target_year = expire_dt.year - 1
                    target_month = 12
                else:
                    target_year = expire_dt.year
                    target_month = expire_dt.month - 1

            return f"{target_year}-{target_month:02d}"
        except Exception as e:
            logger.error(f"   [时间解析] 无法解析到期时间 {expire_time_str}: {str(e)}")
            return None

    @staticmethod
    def query_price_from_history_bill(instance_id: str, target_month_str: str) -> Tuple[float, float, str, str]:
        """
        核心：打开对应的 aliyun_bill_YYYY-MM.csv 寻找实例的购买金额。
        """
        bill_path = os.path.join(DATA_DIR, f'aliyun_bill_{target_month_str}.csv')

        if not os.path.exists(bill_path):
            logger.warning(f"   [账单溯源] 历史账单文件不存在: {bill_path}")
            return -1.0, -1.0, "API受阻", f"缺少历史账单 ({target_month_str})"

        logger.debug(f"   [账单溯源] 正在扫描历史账单: {bill_path}")

        try:
            with open(bill_path, 'r', encoding='utf-8-sig') as f:
                reader = csv.DictReader(f)
                for row in reader:
                    # 匹配实例 ID
                    if row.get('实例ID', '').strip() == instance_id or row.get('资源id', '').strip() == instance_id:
                        # 尝试获取账单上的原价、最终价和币种
                        try:
                            # [修复点]：深度兼容不同的账单导出版本表头，优先提取“消费金额”
                            pretax_amount = row.get('原价', row.get('PretaxAmount', row.get('PretaxGrossAmount',
                                                                                            row.get('消费金额', 0))))
                            payment_amount = row.get('最终价', row.get('PaymentAmount', row.get('消费金额', 0)))
                            currency = row.get('币种', row.get('Currency', 'CNY'))

                            original_price = float(pretax_amount) if pretax_amount else 0.0
                            trade_price = float(payment_amount) if payment_amount else 0.0

                            # 如果从账单中提取到了有效数据
                            if trade_price > 0 or original_price > 0:
                                return trade_price, original_price, currency, f"依据 {target_month_str} 账单溯源"
                        except ValueError:
                            continue

            # 循环结束未找到
            return -1.0, -1.0, "API受阻", f"在 {target_month_str} 账单中未找到支付记录"

        except Exception as e:
            logger.error(f"   [账单溯源] 读取账单 {bill_path} 异常: {str(e)}")
            return -1.0, -1.0, "技术异常", f"读取账单失败: {str(e)}"

    # ================== 主控流程 ==================
    @staticmethod
    def main():
        logger.info("=" * 100)
        logger.info("  🚀 阿里云 OSS (对象存储/资源包) 续费估价工具 (历史账单金额溯源版)")
        logger.info("=" * 100)

        # 确定当前的输入清单（通常为上个月的待续费清单）
        today = datetime.today()
        first_day_of_current = today.replace(day=1)
        last_month_str = (first_day_of_current - timedelta(days=1)).strftime("%Y-%m")
        input_csv_path = os.path.join(DATA_DIR, f'aliyun_renewal_bill_{last_month_str}.csv')

        # 确定输出文件
        current_month_str = today.strftime("%Y-%m")
        output_csv_path = os.path.join(DATA_DIR, f'aliyun_renewal_price_{current_month_str}.csv')

        # 【新增逻辑】：计算“下个月”的年月字符串，用于只过滤下个月到期的实例
        if today.month == 12:
            target_expire_year = today.year + 1
            target_expire_month = 1
        else:
            target_expire_year = today.year
            target_expire_month = today.month + 1
        next_month_str = f"{target_expire_year}-{target_expire_month:02d}"

        logger.info(f"  📌 过滤条件启用: 本次仅处理到期时间处于下个月 ({next_month_str}) 的 OSS 资源。")
        logger.info("-" * 100)

        if not os.path.exists(input_csv_path):
            logger.error(f"❌ 致命阻断: 未找到前置待续费数据清单 {input_csv_path}。")
            sys.exit(1)

        duration_map = AliyunOssRenewalPriceQuery.load_duration_mapping()

        # 按账号归类 OSS 资源
        instances_by_account = {}
        with open(input_csv_path, 'r', encoding='utf-8-sig') as f:
            for row in csv.DictReader(f):
                iid = row.get('资源id', '').strip()
                pcode = row.get('产品代码', '').lower().strip()
                ptype = row.get('产品类型', '').lower().strip()
                acc = row.get('资源所属账号', '').strip()
                expire_time = row.get('资源到期时间', '').strip()

                # 【新增逻辑】：过滤只保留下个月到期的实例
                # 兼容类似 "2026-08-17T07:00:00Z" 或 "2026/08/17" 的结构
                match = re.search(r'(\d{4})[-/](\d{2})', expire_time)
                expire_ym = f"{match.group(1)}-{match.group(2)}" if match else ""

                if expire_ym != next_month_str:
                    continue  # 不属于下个月到期的，跳过

                # 筛选 OSS 及相关资源包 (oss_rc_dp_cn, oss_rc_sp_cn 等)
                if pcode == 'oss' or ptype.startswith('oss_rc_') or iid.startswith('oss-') or iid.startswith('oss_rc_'):
                    if acc:
                        instances_by_account.setdefault(acc, []).append(row)

        # 准备输出 CSV 表头
        output_fields = ['资源id', '资源所属账号', '资源到期时间', '产品代码', '描述', '原价', '折扣', '货币单位',
                         '最终价']
        if not os.path.exists(output_csv_path):
            with open(output_csv_path, 'a', encoding='utf-8-sig', newline='') as f:
                csv.DictWriter(f, fieldnames=output_fields).writeheader()

        if not instances_by_account:
            logger.warning(f"⚠️ 没有在清单中发现到期时间为 {next_month_str} 的 OSS 资源，程序正常退出。")
            return

        for account, items in instances_by_account.items():
            logger.info(f"\n🏁 账号集群: [{account}] | 符合条件的 OSS 实例总数: {len(items)}")

            processed_rows = []
            for item in items:
                instance_id = item.get('资源id', '').strip()
                expire_time = item.get('资源到期时间', '').strip()

                # 获取该实例需要的续费时长 (决定查哪个月)
                duration_months = duration_map.get(instance_id, 1.0)

                logger.info(f"\n" + "🔍 " * 25)
                logger.info(f"   [OSS Details] 正在溯源对象存储资源包明细:")
                logger.info(f"      ├─ 📌 资源 ID      : {instance_id}")
                logger.info(f"      ├─ ⏳ 目标续费时长 : {duration_months} 个月")
                logger.info(f"      └─ 📅 当前到期时间 : {expire_time}")

                # 推算目标历史账单月份
                target_bill_month = AliyunOssRenewalPriceQuery.calculate_target_bill_month(expire_time, duration_months)

                trade, original, curr, desc = -1.0, -1.0, "API受阻", "无法计算目标账单月份"

                if target_bill_month:
                    logger.info(f"      => 📡 溯源指向     : 目标历史账单 [aliyun_bill_{target_bill_month}.csv]")
                    trade, original, curr, desc = AliyunOssRenewalPriceQuery.query_price_from_history_bill(instance_id,
                                                                                                           target_bill_month)

                # 组装结果行
                out_row = {
                    '资源id': instance_id,
                    '资源所属账号': account,
                    '资源到期时间': expire_time,
                    '产品代码': item.get('产品代码', 'oss'),
                    '描述': '', '原价': '', '折扣': '',
                    '货币单位': '', '最终价': ''
                }

                if trade >= 0:
                    out_row.update({
                        '最终价': trade,
                        '原价': original,
                        '货币单位': curr,
                        '折扣': round(original - trade, 2) if original > trade else 0.0,
                        '描述': desc
                    })
                    logger.info(f"   └─ ✅ 溯源成功! ID: {instance_id} | 最终账单价: {trade} {curr}")
                else:
                    out_row['描述'] = f"无历史账单: {desc}"
                    logger.error(f"   └─ ❌ 溯源失败: ID: {instance_id} | {desc}")

                processed_rows.append(out_row)

            # 追加写入本账号的所有结果
            with open(output_csv_path, 'a', encoding='utf-8-sig', newline='') as f:
                csv.DictWriter(f, fieldnames=output_fields).writerows(processed_rows)

        logger.info(f"\n" + "=" * 100)
        logger.info(f"✅ 执行完毕。结果追加写入：{output_csv_path}")


if __name__ == '__main__':
    AliyunOssRenewalPriceQuery.main()