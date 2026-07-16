# -*- coding: utf-8 -*-
from alibabacloud_sts20150401.client import Client as StsClient
from alibabacloud_sts20150401.models import AssumeRoleRequest
from alibabacloud_rds20140815.client import Client as RdsClient
from alibabacloud_rds20140815 import models as rds_models
from alibabacloud_tea_openapi import models as open_api_models

import configparser
import os
import sys
import re
import csv
import argparse
import logging
import json  # 新增：用于格式化打印复杂的字典结构
from typing import List, Dict, Any
from datetime import datetime, timedelta

# ===================== 全局配置与常量定义 =====================
# 数据目录配置
DATA_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), '../../jira/data'))
# 日志文件路径
LOG_FILE = os.path.normpath(os.path.join(os.path.dirname(__file__), '../../jira/log/actual_renewal_price.log'))


# ===================== 日志初始化配置 =====================
def init_logger() -> logging.Logger:
    """初始化日志配置，输出到文件和控制台"""
    log_dir = os.path.dirname(LOG_FILE)
    os.makedirs(log_dir, exist_ok=True)

    log_format = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')

    file_handler = logging.FileHandler(LOG_FILE, encoding='utf-8')
    file_handler.setFormatter(log_format)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(log_format)

    logger = logging.getLogger('rds_renewal')
    logger.setLevel(logging.INFO)
    # 避免重复添加handler
    if not logger.handlers:
        logger.addHandler(file_handler)
        logger.addHandler(console_handler)

    return logger


logger = init_logger()


# ===================== 核心业务类 =====================
class AliyunRdsRenewalPriceQuery:
    """阿里云RDS续费价格查询工具类"""

    @staticmethod
    def _get_config_path() -> str:
        return os.path.normpath(os.path.join(os.path.dirname(__file__), '../../jira/config/aliyun_config.ini'))

    @staticmethod
    def sanitize_session_name(name: str) -> str:
        """清洗 RoleSessionName 以符合阿里云规范"""
        sanitized = re.sub(r'[^a-zA-Z0-9.\-_]', '_', name)
        if len(sanitized) < 2:
            sanitized = f"STS_{sanitized}" if sanitized else "STS_Session"
        return sanitized[:64]

    @staticmethod
    def get_master_credentials() -> tuple[str, str]:
        """从配置文件读取主账号AK/SK"""
        config_path = AliyunRdsRenewalPriceQuery._get_config_path()
        config = configparser.ConfigParser()
        config.read(config_path, encoding='utf-8')

        master_ak_id = config.get('aliyun', 'access_key_id')
        master_ak_secret = config.get('aliyun', 'access_key_secret')
        return master_ak_id, master_ak_secret

    @staticmethod
    def build_account_role_map() -> Dict[str, str]:
        """建立 账号名(role_session_name) 到 role_arn 的映射字典"""
        config_path = AliyunRdsRenewalPriceQuery._get_config_path()
        config = configparser.ConfigParser()
        config.read(config_path, encoding='utf-8')

        account_map = {}
        for section in config.sections():
            if section.startswith('aliyun-'):
                try:
                    role_arn = config.get(section, 'role_arn')
                    role_session_name = config.get(section, 'role_session_name')
                    account_map[role_session_name] = role_arn
                except Exception:
                    pass
        return account_map

    @staticmethod
    def create_rds_client_by_role(role_arn: str, raw_session_name: str) -> RdsClient:
        """根据指定的 ARN 创建 RDS OpenAPI 客户端"""
        master_ak_id, master_ak_secret = AliyunRdsRenewalPriceQuery.get_master_credentials()
        api_safe_session_name = AliyunRdsRenewalPriceQuery.sanitize_session_name(raw_session_name)

        # 1. 初始化STS客户端
        sts_config = open_api_models.Config(
            access_key_id=master_ak_id,
            access_key_secret=master_ak_secret,
            endpoint='sts.aliyuncs.com'
        )
        sts_client = StsClient(sts_config)

        # 2. 申请临时凭证
        assume_role_request = AssumeRoleRequest(
            role_arn=role_arn,
            role_session_name=api_safe_session_name,
            duration_seconds=3600
        )
        response = sts_client.assume_role(assume_role_request)

        # 3. 创建RDS客户端
        credentials = response.body.credentials
        rds_config = open_api_models.Config(
            access_key_id=credentials.access_key_id,
            access_key_secret=credentials.access_key_secret,
            security_token=credentials.security_token,
            endpoint='rds.aliyuncs.com'
        )
        return RdsClient(rds_config)

    @staticmethod
    def get_time_periods() -> tuple[str, str, str]:
        """获取上个月、当前月、下个月的年月字符串 (YYYY-MM)"""
        today = datetime.today()
        first_day_of_current = today.replace(day=1)

        # 上个月
        last_day_of_last = first_day_of_current - timedelta(days=1)
        last_month = last_day_of_last.strftime("%Y-%m")

        # 当前月
        this_month = today.strftime("%Y-%m")

        # 下个月
        next_month_date = (first_day_of_current + timedelta(days=32)).replace(day=1)
        next_month = next_month_date.strftime("%Y-%m")

        return last_month, this_month, next_month

    @staticmethod
    def load_renewal_params() -> Dict[str, Dict[str, Any]]:
        """从 jira_get_renewal_sbu_issues.csv 读取续费时长参数"""
        jira_csv_path = os.path.join(DATA_DIR, 'jira_get_renewal_sbu_issues.csv')
        renew_params = {}

        if not os.path.exists(jira_csv_path):
            logger.warning(f"Jira 参数文件不存在: {jira_csv_path}，将跳过参数读取")
            return renew_params

        with open(jira_csv_path, 'r', encoding='utf-8-sig') as f:
            reader = csv.DictReader(f)
            for row in reader:
                instance_id = row.get('ID', '').strip()
                duration_str = row.get('续费时长（月）', '1.0').strip()

                if not instance_id:
                    continue

                try:
                    duration = float(duration_str)
                    if duration == 12.0:
                        renew_params[instance_id] = {'PriceUnit': 'Year', 'Period': 1}
                    elif 1.0 <= duration <= 9.0:
                        renew_params[instance_id] = {'PriceUnit': 'Month', 'Period': int(duration)}
                    else:
                        renew_params[instance_id] = {'PriceUnit': 'Month', 'Period': 1}  # 异常值兜底
                except ValueError:
                    renew_params[instance_id] = {'PriceUnit': 'Month', 'Period': 1}

        logger.info(f"成功加载 {len(renew_params)} 条 Jira 续费参数配置")
        return renew_params

    @staticmethod
    def fetch_rds_price(client: RdsClient, target: Dict[str, Any]) -> Dict[str, Any]:
        """调用API获取单个RDS资源的续费价格"""
        try:
            # RDS API 询价时，对应参数为 db_instance_id, time_type, used_time
            request = rds_models.DescribeRenewalPriceRequest(
                region_id=target.get('地域'),
                dbinstance_id=target.get('资源id'),
                time_type=target.get('PriceUnit'),
                used_time=target.get('Period')
            )

            response = client.describe_renewal_price(request)

            # 通过 to_map() 转换为字典，严格按照官方 JSON 结构安全解析
            body_map = response.body.to_map() if hasattr(response.body, 'to_map') else {}
            price_info = body_map.get('PriceInfo', {})

            # ================= 追加排错调试日志 =================
            try:
                # 将原始的 PriceInfo 字典转成带缩进的 JSON 字符串打印出来
                debug_json = json.dumps(price_info, ensure_ascii=False, indent=4)
                logger.info(f"🔍 资源 {target.get('资源id')} 的 PriceInfo 原始结构:\n{debug_json}")
            except Exception:
                logger.info(f"🔍 资源 {target.get('资源id')} 的 PriceInfo: {price_info}")
            # ====================================================

            # 提取价格
            original_price = price_info.get('OriginalPrice', '')
            discount_price = price_info.get('DiscountPrice', '')
            trade_price = price_info.get('TradePrice', '')
            currency = price_info.get('Currency', 'CNY')

            # 提取描述信息 (PriceInfo -> Rules -> Rule -> Description / Name)
            description = ""
            rules_obj = price_info.get('Rules', {})
            if isinstance(rules_obj, dict):
                rule_list = rules_obj.get('Rule', [])
                if isinstance(rule_list, list):
                    desc_list = []
                    for r in rule_list:
                        if isinstance(r, dict):
                            # 优先取 Description，如果没有则取 Name
                            desc = r.get('Description', '') or r.get('Name', '')
                            if desc:
                                desc_list.append(str(desc))
                    description = " | ".join(desc_list)

            # 额外加一行提示
            if not description:
                logger.info(f"⚠️ 资源 {target.get('资源id')} 解析出的描述为空。请对照上方的原始 JSON 结构确认原因。")

            return {
                '原价': original_price,
                '折扣': discount_price,
                '货币单位': currency,
                '最终价': trade_price,
                '描述': description
            }

        except Exception as e:
            logger.error(f"❌ 资源 {target.get('资源id')} 询价失败: {str(e)}")
            return {
                '原价': '', '折扣': '', '货币单位': '', '最终价': '', '描述': f'Error: {str(e)}'
            }

    @staticmethod
    def main():
        logger.info("=" * 80)
        logger.info("程序启动：RDS到期实例询价工具")
        logger.info("=" * 80)

        last_month, this_month, next_month = AliyunRdsRenewalPriceQuery.get_time_periods()
        logger.info(f"时间周期推算: 上月={last_month}, 当月={this_month}, 下月到期条件={next_month}")

        # 1. 加载参数
        renew_params = AliyunRdsRenewalPriceQuery.load_renewal_params()
        account_map = AliyunRdsRenewalPriceQuery.build_account_role_map()

        # 2. 读取上月账单数据，并筛选出下月到期的RDS资源
        bill_csv_path = os.path.join(DATA_DIR, f'aliyun_renewal_bill_{last_month}.csv')
        if not os.path.exists(bill_csv_path):
            logger.error(f"找不到账单文件: {bill_csv_path}")
            sys.exit(1)

        target_resources = []
        with open(bill_csv_path, 'r', encoding='utf-8-sig') as f:
            reader = csv.DictReader(f)
            for row in reader:
                # 条件1: 产品代码为 rds
                if row.get('产品代码', '').lower() != 'rds':
                    continue
                # 条件2: 资源到期时间为下月
                if not row.get('资源到期时间', '').startswith(next_month):
                    continue

                res_id = row.get('资源id', '').strip()

                # 条件3: 必须在 jira 参数表中有对应的 ID (关联条件)
                if res_id in renew_params:
                    target = {
                        '资源id': res_id,
                        '资源所属账号': row.get('资源所属账号', '').strip(),
                        '资源到期时间': row.get('资源到期时间', ''),
                        '产品代码': row.get('产品代码', ''),
                        '产品类型': row.get('产品类型', ''),
                        '地域': row.get('地域', ''),
                        'PriceUnit': renew_params[res_id]['PriceUnit'],
                        'Period': renew_params[res_id]['Period']
                    }
                    target_resources.append(target)

        logger.info(f"筛选完成，共匹配到 {len(target_resources)} 个下月到期的 RDS 资源需要询价")

        # 3. 按账号分组资源
        grouped_targets = {}
        for target in target_resources:
            acc = target['资源所属账号']
            grouped_targets.setdefault(acc, []).append(target)

        results = []

        # 4. 遍历账号进行 API 询价
        for account, instances in grouped_targets.items():
            if account not in account_map:
                logger.warning(f"账号 {account} 在 aliyun_config.ini 中未找到映射，跳过其下的 {len(instances)} 个资源")
                continue

            role_arn = account_map[account]
            logger.info(f"开始处理账号: {account} (资源数: {len(instances)})")

            try:
                # 获取该账号的客户端
                client = AliyunRdsRenewalPriceQuery.create_rds_client_by_role(role_arn, account)

                for target in instances:
                    logger.info(f"正在询价 -> 资源ID: {target['资源id']} ({target['Period']} {target['PriceUnit']})")
                    price_result = AliyunRdsRenewalPriceQuery.fetch_rds_price(client, target)

                    final_row = {
                        '资源id': target['资源id'],
                        '资源所属账号': target['资源所属账号'],
                        '资源到期时间': target['资源到期时间'],
                        '产品代码': target['产品代码'],
                        '描述': price_result['描述'],
                        '原价': price_result['原价'],
                        '折扣': price_result['折扣'],
                        '货币单位': price_result['货币单位'],
                        '最终价': price_result['最终价']
                    }
                    results.append(final_row)

            except Exception as e:
                logger.error(f"处理账号 {account} 时发生异常: {str(e)}")

        # 5. 输出到 CSV (使用追加模式 'a')
        output_csv_path = os.path.join(DATA_DIR, f'aliyun_renewal_price_{this_month}.csv')
        output_fields = ['资源id', '资源所属账号', '资源到期时间', '产品代码', '描述', '原价', '折扣', '货币单位',
                         '最终价']

        file_exists = os.path.exists(output_csv_path)

        with open(output_csv_path, 'a', encoding='utf-8-sig', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=output_fields)
            if not file_exists:
                writer.writeheader()  # 只有文件第一次创建时才写入表头
            writer.writerows(results)

        logger.info("=" * 80)
        logger.info(f"查询并生成完成！成功询价 {len(results)} 条数据。")
        logger.info(f"输出文件路径: {output_csv_path} (追加模式)")
        logger.info("=" * 80)


if __name__ == '__main__':
    AliyunRdsRenewalPriceQuery.main()