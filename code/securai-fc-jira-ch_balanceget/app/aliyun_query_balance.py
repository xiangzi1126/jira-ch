from alibabacloud_sts20150401.client import Client as StsClient
from alibabacloud_sts20150401.models import AssumeRoleRequest
from alibabacloud_bssopenapi20171214.client import Client as BssOpenApi20171214Client
from alibabacloud_tea_openapi import models as open_api_models
from alibabacloud_tea_util import models as util_models
import configparser
import os
import argparse
import csv
import logging
import datetime
import sys
import re  # 导入正则模块
from typing import List, Dict, Any
from prettytable import PrettyTable

# 确保data目录存在
DATA_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), '../../jira/data'))
current_date = datetime.datetime.now().strftime('%Y%m%d')
BALANCE_FILE = os.path.join(DATA_DIR, f'balance.csv')


def init_logger():
    log_dir = os.path.normpath(os.path.join(os.path.dirname(__file__), '../../jira/log'))
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, 'reset_available.log')
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[logging.FileHandler(log_file, encoding='utf-8'), logging.StreamHandler()]
    )
    return logging.getLogger(__name__)


logger = init_logger()


class AliyunBalanceQuery:
    CONFIG_PATH = os.path.normpath(os.path.join(os.path.dirname(__file__), '../../jira/config/aliyun_config.ini'))

    @staticmethod
    def sanitize_session_name(name: str) -> str:
        """
        清洗 RoleSessionName 以符合阿里云规范：
        只允许英文字母、数字、句点(.)、下划线(_)、短划线(-)
        """
        # 将非允许字符替换为下划线
        sanitized = re.sub(r'[^a-zA-Z0-9.\-_]', '_', name)
        # 确保长度在 2-64 之间
        if len(sanitized) < 2:
            sanitized = f"Session_{sanitized}"
        return sanitized[:64]

    @staticmethod
    def get_all_role_sections() -> List[str]:
        config = configparser.ConfigParser()
        if not os.path.exists(AliyunBalanceQuery.CONFIG_PATH):
            logger.error(f"配置文件不存在：{AliyunBalanceQuery.CONFIG_PATH}")
            raise FileNotFoundError(f"配置文件不存在：{AliyunBalanceQuery.CONFIG_PATH}")
        config.read(AliyunBalanceQuery.CONFIG_PATH, encoding='utf-8')
        return [section for section in config.sections() if section.startswith('aliyun-')]

    @staticmethod
    def get_master_credentials() -> tuple[str, str]:
        config = configparser.ConfigParser()
        config.read(AliyunBalanceQuery.CONFIG_PATH, encoding='utf-8')
        try:
            return config.get('aliyun', 'access_key_id'), config.get('aliyun', 'access_key_secret')
        except Exception as e:
            logger.error(f"主账号配置缺失：{e}")
            raise ValueError(f"主账号配置缺失：{e}")

    @staticmethod
    def create_client_by_role(role_section: str) -> tuple:
        """根据指定角色分组创建BSS OpenAPI客户端"""
        logger.info(f"\n开始初始化角色{role_section}的客户端...")
        master_ak_id, master_ak_secret = AliyunBalanceQuery.get_master_credentials()

        config = configparser.ConfigParser()
        config.read(AliyunBalanceQuery.CONFIG_PATH, encoding='utf-8')

        try:
            role_arn = config.get(role_section, 'role_arn')
            original_role_session_name = config.get(role_section, 'role_session_name')

            # 【核心修改点】：清洗用于 API 调用的 SessionName，去除中文
            api_safe_session_name = AliyunBalanceQuery.sanitize_session_name(original_role_session_name)

        except Exception as e:
            logger.error(f"角色{role_section}配置错误：{e}")
            raise ValueError(f"角色{role_section}配置错误：{e}")

        sts_config = open_api_models.Config(
            access_key_id=master_ak_id,
            access_key_secret=master_ak_secret,
            endpoint='sts.aliyuncs.com'
        )
        sts_client = StsClient(sts_config)

        # 申请临时访问凭证（这里传入清洗后的名称）
        assume_role_request = AssumeRoleRequest(
            role_arn=role_arn,
            role_session_name=api_safe_session_name,
            duration_seconds=3600
        )
        logger.info(f"角色{role_section}：发起临时凭证申请 (API使用名称: {api_safe_session_name})...")
        response = sts_client.assume_role(assume_role_request)

        # 用临时凭证创建BSS客户端
        credentials = response.body.credentials
        bss_config = open_api_models.Config(
            access_key_id=credentials.access_key_id,
            access_key_secret=credentials.access_key_secret,
            security_token=credentials.security_token,
            endpoint='business.aliyuncs.com'
        )

        client = BssOpenApi20171214Client(bss_config)
        logger.info(f"✅ 角色{role_section}：认证成功")
        # 返回客户端和【原始】会话名，以便后续 CSV 写入原始中文名
        return client, original_role_session_name


def init_data_file():
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(BALANCE_FILE, 'w', encoding='utf-8-sig', newline='') as f:  # 使用 utf-8-sig 确保 Excel 打开中文不乱码
        writer = csv.writer(f)
        writer.writerow(['query_time', 'role_session_name', 'available_amount', 'available_cash_amount', 'currency'])


def write_balance_data(data: dict):
    with open(BALANCE_FILE, 'a', encoding='utf-8-sig', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(
            [data['query_time'], data['role_session_name'], data['available_amount'], data['available_cash_amount'],
             data['currency']])


def read_balance_data():
    if not os.path.exists(BALANCE_FILE): return
    table = PrettyTable(['查询时间', '角色会话名', '可用余额', '可用现金金额', '货币单位'])
    table.align = 'l'
    with open(BALANCE_FILE, 'r', encoding='utf-8-sig') as f:
        reader = csv.reader(f)
        next(reader)
        for row in reader:
            if len(row) == 5: table.add_row(row)
    print(f"\n=== {current_date} 余额历史数据 ===")
    print(table)


def query_account_balance(role_section: str = None, show_history: bool = False) -> None:
    logger.info("🚀 开始执行余额查询")
    init_data_file()
    if show_history:
        read_balance_data()
        if role_section is None: sys.exit(0)

    try:
        role_sections = [role_section] if role_section else AliyunBalanceQuery.get_all_role_sections()
    except Exception as e:
        print(f"❌ 角色列表获取失败: {e}");
        return

    result_table = PrettyTable(['查询时间', '角色会话名', '可用余额', '可用现金金额', '货币单位'])
    result_table.align = 'l'

    for section in role_sections:
        try:
            # client 获取的是认证后的客户端，session_display 是原始中文名
            client, session_display = AliyunBalanceQuery.create_client_by_role(role_section=section)
            query_time = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')

            runtime = util_models.RuntimeOptions()
            response = client.query_account_balance_with_options(runtime)

            if response.body.success:
                data = response.body.data
                res_dict = {
                    'query_time': query_time,
                    'role_session_name': session_display,  # 这里写入原始中文名
                    'available_amount': data.available_amount,
                    'available_cash_amount': data.available_cash_amount,
                    'currency': data.currency
                }
                result_table.add_row(
                    [query_time, session_display, data.available_amount, data.available_cash_amount, data.currency])
                write_balance_data(res_dict)
            else:
                result_table.add_row([query_time, session_display, f"失败:{response.body.code}", "", ""])
        except Exception as e:
            logger.error(f"❌ {section} 异常: {e}")
            result_table.add_row(
                [datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'), section, "认证失败/异常", "", ""])

    print("\n✨ 本次查询结果 ✨")
    print(result_table)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('-r', '--role', type=str, help='指定角色')
    parser.add_argument('-H', '--history', action='store_true', help='显示历史')
    args = parser.parse_args()
    query_account_balance(role_section=args.role, show_history=args.history)