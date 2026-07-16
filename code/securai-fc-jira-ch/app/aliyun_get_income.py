from alibabacloud_sts20150401.client import Client as StsClient
from alibabacloud_sts20150401.models import AssumeRoleRequest
import configparser
import os
import sys
import re
from typing import List, Dict, Any
from alibabacloud_bssopenapi20171214.client import Client as BssOpenApiClient
from alibabacloud_tea_openapi import models as open_api_models
from alibabacloud_bssopenapi20171214 import models as bss_open_api_20171214_models
from alibabacloud_tea_util import models as util_models
import logging
import csv
import argparse
from datetime import datetime, timedelta

# ===================== 全局配置与常量 =====================
# 路径配置
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.normpath(os.path.join(BASE_DIR, '../../jira/config/aliyun_config.ini'))
DATA_DIR = os.path.normpath(os.path.join(BASE_DIR, '../../jira/data'))
LOG_DIR = os.path.normpath(os.path.join(BASE_DIR, '../../jira/log'))
LOG_FILE = os.path.join(LOG_DIR, 'reset_income.log')

# 日志配置常量
LOG_FORMAT = '%(asctime)s - %(levelname)s - %(message)s'
LOG_LEVEL = logging.INFO


# ===================== 日志初始化 =====================
def init_logger() -> logging.Logger:
    """初始化日志系统，输出到文件和控制台"""
    # 创建日志目录
    os.makedirs(LOG_DIR, exist_ok=True)

    # 配置日志
    logger = logging.getLogger(__name__)
    logger.setLevel(LOG_LEVEL)

    # 避免重复添加处理器
    if logger.handlers:
        return logger

    # 文件处理器
    file_handler = logging.FileHandler(LOG_FILE, encoding='utf-8')
    file_handler.setFormatter(logging.Formatter(LOG_FORMAT))

    # 控制台处理器
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(logging.Formatter(LOG_FORMAT))

    # 添加处理器
    logger.addHandler(file_handler)
    logger.addHandler(console_handler)

    return logger


# 初始化日志实例
logger = init_logger()


# ===================== 工具类 =====================
class AliyunUtil:
    """阿里云通用工具类"""

    @staticmethod
    def sanitize_session_name(name: str) -> str:
        """
        清洗RoleSessionName以符合阿里云规范：
        - 仅允许英文字母、数字、句点(.)、下划线(_)、短划线(-)
        - 长度限制2-64字符
        """
        # 替换非法字符为下划线
        sanitized = re.sub(r'[^a-zA-Z0-9.\-_]', '_', name.strip())

        # 处理长度问题
        if len(sanitized) < 2:
            sanitized = f"STS_{sanitized}" if sanitized else "STS_DefaultSession"

        # 截断超长名称
        return sanitized[:64]

    @staticmethod
    def get_date_range(last_month: bool = True) -> tuple[str, str, str]:
        """
        获取日期范围
        :param last_month: 是否获取上月范围（True），否则获取今日
        :return: (开始日期, 结束日期, 账期)
        """
        today = datetime.today()

        if last_month:
            # 上月第一天和最后一天
            first_day_current = today.replace(day=1)
            last_day_last = first_day_current - timedelta(days=1)
            first_day_last = last_day_last.replace(day=1)

            start_date = first_day_last.strftime("%Y-%m-%d")
            end_date = last_day_last.strftime("%Y-%m-%d")
            billing_cycle = last_day_last.strftime("%Y-%m")
        else:
            # 今日范围
            start_date = end_date = today.strftime("%Y-%m-%d")
            billing_cycle = today.strftime("%Y-%m")

        return start_date, end_date, billing_cycle

    @staticmethod
    def format_utc_time(utc_time_str: str) -> str:
        """格式化UTC时间为本地时间字符串"""
        if not utc_time_str:
            return '未知时间'

        # 移除Z后缀
        clean_time = utc_time_str[:-1] if utc_time_str.endswith('Z') else utc_time_str

        try:
            # 转换为本地时间并格式化
            utc_datetime = datetime.fromisoformat(clean_time)
            local_datetime = utc_datetime.astimezone()
            return local_datetime.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            logger.warning(f"时间格式转换失败：{utc_time_str}")
            return utc_time_str


# ===================== 配置管理类 =====================
class AliyunConfigManager:
    """阿里云配置管理类"""

    def __init__(self):
        self.config = configparser.ConfigParser()
        self._load_config()

    def _load_config(self):
        """加载配置文件"""
        if not os.path.exists(CONFIG_PATH):
            error_msg = f"配置文件不存在：{CONFIG_PATH}"
            logger.error(error_msg)
            raise FileNotFoundError(error_msg)

        try:
            self.config.read(CONFIG_PATH, encoding='utf-8')
            logger.info(f"成功加载配置文件：{CONFIG_PATH}")
        except Exception as e:
            error_msg = f"读取配置文件失败：{str(e)}"
            logger.error(error_msg)
            raise Exception(error_msg)

    def get_master_credentials(self) -> tuple[str, str]:
        """获取主账号AK/SK"""
        try:
            ak_id = self.config.get('aliyun', 'access_key_id')
            ak_secret = self.config.get('aliyun', 'access_key_secret')

            if not all([ak_id, ak_secret]):
                raise ValueError("AK/SK不能为空")

            logger.info("成功读取主账号凭证（已脱敏）")
            return ak_id, ak_secret
        except Exception as e:
            error_msg = f"获取主账号凭证失败：{str(e)}"
            logger.error(error_msg)
            raise ValueError(error_msg)

    def get_role_sections(self, specific_role: str = None) -> List[str]:
        """获取角色分组列表"""
        # 获取所有aliyun-开头的角色
        all_roles = [section for section in self.config.sections() if section.startswith('aliyun-')]

        if not all_roles:
            error_msg = "配置文件中未找到aliyun-开头的角色分组"
            logger.error(error_msg)
            raise ValueError(error_msg)

        # 过滤指定角色
        if specific_role:
            if specific_role not in all_roles:
                error_msg = f"指定角色{specific_role}不存在，可用角色：{all_roles}"
                logger.error(error_msg)
                raise ValueError(error_msg)
            roles = [specific_role]
            logger.info(f"使用指定角色：{roles}")
        else:
            roles = all_roles
            logger.info(f"自动识别角色数量：{len(roles)}个")

        return roles

    def get_role_config(self, role_section: str) -> tuple[str, str]:
        """获取指定角色的配置"""
        try:
            role_arn = self.config.get(role_section, 'role_arn')
            session_name = self.config.get(role_section, 'role_session_name')

            if not all([role_arn, session_name]):
                raise ValueError("RoleARN和SessionName不能为空")

            logger.info(f"读取角色{role_section}配置成功")
            return role_arn, session_name
        except Exception as e:
            error_msg = f"获取角色{role_section}配置失败：{str(e)}"
            logger.error(error_msg)
            raise ValueError(error_msg)


# ===================== 核心业务类 =====================
class AliyunIncomeQuery:
    """阿里云收入明细查询核心类"""

    def __init__(self):
        self.config_manager = AliyunConfigManager()
        self.output_file_path = ""
        self.total_records = 0

    def create_sts_client(self) -> StsClient:
        """创建STS客户端"""
        ak_id, ak_secret = self.config_manager.get_master_credentials()

        sts_config = open_api_models.Config(
            access_key_id=ak_id,
            access_key_secret=ak_secret,
            endpoint='sts.aliyuncs.com'
        )

        return StsClient(sts_config)

    def get_temp_credentials(self, role_section: str) -> dict:
        """获取临时凭证"""
        # 获取角色配置
        role_arn, raw_session_name = self.config_manager.get_role_config(role_section)

        # 清洗session名称
        safe_session_name = AliyunUtil.sanitize_session_name(raw_session_name)
        logger.info(f"角色{role_section}：原始SessionName={raw_session_name}，清洗后={safe_session_name}")

        # 创建STS客户端
        sts_client = self.create_sts_client()

        # 申请临时凭证
        request = AssumeRoleRequest(
            role_arn=role_arn,
            role_session_name=safe_session_name,
            duration_seconds=3600
        )

        try:
            response = sts_client.assume_role(request)
            credentials = response.body.credentials

            if not credentials:
                raise Exception("未获取到临时凭证")

            logger.info(f"角色{role_section}：临时凭证获取成功")
            return {
                'access_key_id': credentials.access_key_id,
                'access_key_secret': credentials.access_key_secret,
                'security_token': credentials.security_token
            }
        except Exception as e:
            error_msg = f"角色{role_section}获取临时凭证失败：{str(e)}"
            logger.error(error_msg, exc_info=True)
            raise Exception(error_msg)

    def create_bss_client(self, role_section: str) -> BssOpenApiClient:
        """创建BSS OpenAPI客户端"""
        # 获取临时凭证
        temp_credentials = self.get_temp_credentials(role_section)

        # 创建BSS配置
        bss_config = open_api_models.Config(
            access_key_id=temp_credentials['access_key_id'],
            access_key_secret=temp_credentials['access_key_secret'],
            security_token=temp_credentials['security_token'],
            endpoint='business.aliyuncs.com'
        )

        return BssOpenApiClient(bss_config)

    def query_income_data(self, role_section: str, start_date: str, end_date: str) -> List[Dict[str, Any]]:
        """查询单个角色的收入数据"""
        logger.info(f"\n{'=' * 50}")
        logger.info(f"开始查询角色：{role_section}")
        logger.info(f"查询时间范围：{start_date} 至 {end_date}")
        logger.info(f"{'=' * 50}")

        try:
            # 创建BSS客户端
            client = self.create_bss_client(role_section)

            # 构建查询请求
            request = bss_open_api_20171214_models.QueryAccountTransactionsRequest(
                create_time_start=start_date,
                create_time_end=end_date,
                transaction_flow='Income',
                page_size=100
            )

            # 发送请求
            response = client.query_account_transactions_with_options(
                request,
                util_models.RuntimeOptions()
            )

            # 转换响应数据
            response_body = response.body.to_map() if hasattr(response.body, 'to_map') else dict(response.body)

            # 获取原始session名称（用于CSV显示）
            _, original_session_name = self.config_manager.get_role_config(role_section)

            # 处理响应数据
            return self.process_income_data(response_body, start_date[:7], original_session_name)

        except Exception as e:
            logger.error(f"角色{role_section}查询失败：{str(e)}", exc_info=True)
            return []

    def process_income_data(self, response_body: Dict[str, Any], billing_cycle: str, session_name: str) -> List[
        Dict[str, Any]]:
        """处理收入数据，过滤退款记录"""
        # 校验响应数据
        if not response_body.get('Success') or not response_body.get('Data'):
            logger.warning("响应数据为空或查询失败")
            return []

        # 提取收入记录
        data = response_body['Data']
        income_items = data.get('AccountTransactionsList', {}).get('AccountTransactionsList', [])
        income_items = income_items if isinstance(income_items, list) else [income_items] if income_items else []

        logger.info(f"原始收入记录数：{len(income_items)}")

        # 处理每条记录
        processed_data = []
        for item in income_items:
            # 过滤退款记录
            transaction_type = item.get('TransactionType', '未知')
            if transaction_type == 'Refund':
                logger.debug(f"过滤退款记录：{item}")
                continue

            # 构建处理后的记录
            processed_record = {
                '资源所属账号': session_name,
                '账期': item.get('BillingCycle', billing_cycle),
                '交易时间': AliyunUtil.format_utc_time(item.get('TransactionTime', '')),
                '交易渠道': item.get('TransactionChannel', '未知'),
                '消费金额': round(float(item.get('Amount', 0)), 5),
                '交易类型': transaction_type,
                '资金形式': item.get('FundType', '未知')
            }
            processed_data.append(processed_record)

        logger.info(f"过滤后有效记录数：{len(processed_data)}")
        return processed_data

    def init_output_file(self, billing_cycle: str):
        """初始化输出CSV文件"""
        # 创建数据目录
        os.makedirs(DATA_DIR, exist_ok=True)

        # 设置输出文件路径
        self.output_file_path = os.path.join(DATA_DIR, f'aliyun_income_{billing_cycle}.csv')

        # 定义CSV字段
        fields = ['资源所属账号', '账期', '交易时间', '交易渠道', '消费金额', '交易类型', '资金形式']

        # 写入表头
        with open(self.output_file_path, 'w', encoding='utf-8-sig', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=fields)
            writer.writeheader()

        logger.info(f"初始化输出文件成功：{self.output_file_path}")

    def append_to_csv(self, data: List[Dict[str, Any]]):
        """追加数据到CSV文件"""
        if not data:
            return

        fields = ['资源所属账号', '账期', '交易时间', '交易渠道', '消费金额', '交易类型', '资金形式']

        with open(self.output_file_path, 'a', encoding='utf-8-sig', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=fields)
            writer.writerows(data)

        self.total_records += len(data)
        logger.info(f"成功写入{len(data)}条记录到CSV")

    def run(self, args: List[str]):
        """主执行方法"""
        # 程序启动日志
        logger.info("\n" + "=" * 80)
        logger.info("阿里云多角色收入明细查询工具 - 启动")
        logger.info(f"启动时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        logger.info("=" * 80)

        # 解析命令行参数
        parser = self._parse_arguments(args)
        args = parser.parse_args()

        try:
            # 1. 确定查询角色
            role_sections = self.config_manager.get_role_sections(args.role)

            # 2. 确定查询时间范围
            if args.start and args.end:
                start_date = args.start
                end_date = args.end
                billing_cycle = start_date[:7]
                logger.info(f"使用指定时间范围：{start_date} 至 {end_date}")
            else:
                start_date, end_date, billing_cycle = AliyunUtil.get_date_range(last_month=True)
                logger.info(f"使用默认时间范围（上月）：{start_date} 至 {end_date}")

            # 3. 初始化输出文件
            self.init_output_file(billing_cycle)

            # 4. 批量查询所有角色
            for role in role_sections:
                income_data = self.query_income_data(role, start_date, end_date)
                self.append_to_csv(income_data)

            # 5. 输出汇总信息
            self._print_summary(role_sections, billing_cycle)

        except Exception as e:
            logger.error(f"程序执行失败：{str(e)}", exc_info=True)
            sys.exit(1)

    def _parse_arguments(self, args: List[str]):
        """解析命令行参数"""
        parser = argparse.ArgumentParser(description='阿里云多角色收入明细查询工具')
        parser.add_argument('-r', '--role', type=str, help='指定单个角色分组名（如 aliyun-skyarch）')
        parser.add_argument('-s', '--start', type=str, help='查询开始日期（格式：YYYY-MM-DD）')
        parser.add_argument('-e', '--end', type=str, help='查询结束日期（格式：YYYY-MM-DD）')
        return parser

    def _print_summary(self, roles: List[str], billing_cycle: str):
        """打印汇总信息"""
        summary = f"""
{'=' * 80}
查询完成！汇总信息：
- 账期：{billing_cycle}
- 查询角色数：{len(roles)}
- 总有效记录数：{self.total_records}
- 输出文件：{self.output_file_path}
{'=' * 80}
"""
        logger.info(summary)
        print(summary)


# ===================== 主程序入口 =====================
def main():
    """程序主入口"""
    try:
        query_tool = AliyunIncomeQuery()
        query_tool.run(sys.argv[1:])
    except Exception as e:
        logger.critical(f"程序异常退出：{str(e)}", exc_info=True)
        sys.exit(1)


if __name__ == '__main__':
    main()