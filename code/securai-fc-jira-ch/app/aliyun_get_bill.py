# -*- coding: utf-8 -*-
"""
阿里云多角色账单查询工具
功能：批量查询多个阿里云角色的账单明细，支持中文SessionName展示，API调用自动清洗非法字符
"""
import re
import sys
import csv
import os
import logging
from typing import List, Dict, Any
from datetime import datetime, timedelta

# 阿里云SDK相关导入
from alibabacloud_sts20150401.client import Client as StsClient
from alibabacloud_sts20150401.models import AssumeRoleRequest
from alibabacloud_bssopenapi20171214.client import Client as BssOpenApi20171214Client
from alibabacloud_tea_openapi import models as open_api_models
from alibabacloud_bssopenapi20171214 import models as bss_open_api_20171214_models
from alibabacloud_tea_util import models as util_models

# 配置文件解析
import configparser

# ===================== 全局配置 =====================
# 路径配置
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.normpath(os.path.join(BASE_DIR, '../../jira/config/aliyun_config.ini'))
DATA_DIR = os.path.normpath(os.path.join(BASE_DIR, '../../jira/data'))
LOG_DIR = os.path.normpath(os.path.join(BASE_DIR, '../../jira/log'))

# 全局变量
OUTPUT_FILE_PATH = ""
logger = None


# ===================== 日志初始化 =====================
def init_logger():
    """初始化日志系统，输出到 ../../jira/log/create_issue.log"""
    global logger

    # 创建日志目录
    os.makedirs(LOG_DIR, exist_ok=True)
    log_file = os.path.join(LOG_DIR, 'create_issue.log')

    # 配置日志格式
    log_format = '%(asctime)s - %(levelname)s - %(module)s:%(lineno)d - %(message)s'
    logging.basicConfig(
        level=logging.INFO,
        format=log_format,
        handlers=[
            logging.FileHandler(log_file, encoding='utf-8'),  # 文件输出
            logging.StreamHandler()  # 控制台输出
        ]
    )

    logger = logging.getLogger(__name__)
    logger.info("=" * 80)
    logger.info(f"日志系统初始化完成，日志文件路径：{log_file}")
    logger.info("=" * 80)


# ===================== 工具类 =====================
class AliyunBillTool:
    """阿里云账单查询工具类，封装所有核心逻辑"""

    @staticmethod
    def sanitize_session_name(name: str) -> str:
        """
        清洗RoleSessionName以符合阿里云API规范
        规则：仅允许字母、数字、. _ -，长度2-64位
        """
        if not name:
            return "STS_DefaultSession"

        # 替换非法字符为下划线
        sanitized = re.sub(r'[^a-zA-Z0-9.\-_]', '_', name)

        # 确保长度合规
        if len(sanitized) < 2:
            sanitized = f"STS_{sanitized}"
        if len(sanitized) > 64:
            sanitized = sanitized[:64]

        logger.debug(f"SessionName清洗完成：原名称={name} → 清洗后={sanitized}")
        return sanitized

    @staticmethod
    def get_config_value(section: str, option: str) -> str:
        """安全读取配置文件值"""
        config = configparser.ConfigParser()
        config.read(CONFIG_PATH, encoding='utf-8')

        if not config.has_section(section):
            raise ValueError(f"配置文件中不存在[{section}]段落")
        if not config.has_option(section, option):
            raise ValueError(f"配置文件[{section}]段落中不存在{option}配置项")

        value = config.get(section, option).strip()
        if not value:
            raise ValueError(f"配置项[{section}].{option}值为空")

        return value

    @staticmethod
    def get_all_role_sections() -> List[str]:
        """获取所有aliyun-开头的角色配置段落"""
        config = configparser.ConfigParser()
        config.read(CONFIG_PATH, encoding='utf-8')

        role_sections = [section for section in config.sections() if section.startswith('aliyun-')]

        if not role_sections:
            logger.warning("配置文件中未找到任何aliyun-开头的角色配置段落")
            raise ValueError("未检测到任何阿里云角色配置")

        logger.info(f"检测到{len(role_sections)}个阿里云角色配置：{role_sections}")
        return role_sections

    @staticmethod
    def get_master_credentials() -> tuple[str, str]:
        """获取主账号AK/SK"""
        try:
            ak_id = AliyunBillTool.get_config_value('aliyun', 'access_key_id')
            ak_secret = AliyunBillTool.get_config_value('aliyun', 'access_key_secret')
            logger.info("主账号AK/SK读取成功（已脱敏）")
            return ak_id, ak_secret
        except Exception as e:
            logger.error(f"读取主账号凭证失败：{str(e)}")
            raise

    @staticmethod
    def create_bss_client(role_section: str) -> tuple[BssOpenApi20171214Client, str]:
        """
        创建BSS OpenAPI客户端
        返回：(BSS客户端实例, 原始role_session_name)
        """
        logger.info(f"\n{'=' * 60}")
        logger.info(f"开始初始化角色[{role_section}]的BSS客户端")
        logger.info(f"{'=' * 60}")

        # 1. 获取主账号凭证
        master_ak_id, master_ak_secret = AliyunBillTool.get_master_credentials()

        # 2. 获取角色配置
        try:
            role_arn = AliyunBillTool.get_config_value(role_section, 'role_arn')
            original_session_name = AliyunBillTool.get_config_value(role_section, 'role_session_name')
        except Exception as e:
            logger.error(f"读取角色[{role_section}]配置失败：{str(e)}")
            raise

        # 3. 清洗SessionName（API调用专用）
        api_session_name = AliyunBillTool.sanitize_session_name(original_session_name)

        # 4. 初始化STS客户端
        sts_config = open_api_models.Config(
            access_key_id=master_ak_id,
            access_key_secret=master_ak_secret,
            endpoint='sts.aliyuncs.com'
        )
        sts_client = StsClient(sts_config)

        # 5. 申请临时凭证
        try:
            assume_role_request = AssumeRoleRequest(
                role_arn=role_arn,
                role_session_name=api_session_name,
                duration_seconds=3600
            )
            logger.info(f"角色[{role_section}]：申请临时访问凭证（SessionName={api_session_name}）")
            response = sts_client.assume_role(assume_role_request)

            if not response.body.credentials:
                raise Exception("临时凭证获取失败，响应中无credentials字段")

            credentials = response.body.credentials
            logger.info(f"角色[{role_section}]：临时凭证获取成功")

        except Exception as e:
            logger.error(f"角色[{role_section}]：临时凭证申请失败：{str(e)}")
            raise

        # 6. 创建BSS客户端
        bss_config = open_api_models.Config(
            access_key_id=credentials.access_key_id,
            access_key_secret=credentials.access_key_secret,
            security_token=credentials.security_token,
            endpoint="business.aliyuncs.com"
        )
        bss_client = BssOpenApi20171214Client(bss_config)

        logger.info(f"角色[{role_section}]：BSS客户端初始化完成")
        return bss_client, original_session_name

    @staticmethod
    def get_billing_cycle(manual_cycle: str = None) -> str:
        """
        获取账单周期
        :param manual_cycle: 手动指定周期（YYYY-MM）
        :return: 账单周期字符串
        """
        if manual_cycle:
            # 验证手动输入的周期格式
            if not re.match(r'^\d{4}-\d{2}$', manual_cycle):
                raise ValueError(f"账单周期格式错误，应为YYYY-MM，当前值：{manual_cycle}")
            logger.info(f"使用手动指定的账单周期：{manual_cycle}")
            return manual_cycle

        # 自动计算上个月
        today = datetime.today()
        first_day_of_current = today.replace(day=1)
        last_day_of_last = first_day_of_current - timedelta(days=1)
        auto_cycle = last_day_of_last.strftime("%Y-%m")

        logger.info(f"自动计算账单周期（上个月）：{auto_cycle}")
        return auto_cycle

    @staticmethod
    def query_bill_data(bss_client: BssOpenApi20171214Client, billing_cycle: str) -> List[Dict[str, Any]]:
        """
        查询账单数据（支持分页）
        :return: 原始账单明细列表
        """
        logger.info(f"开始查询账单数据，周期：{billing_cycle}")

        all_items = []
        next_token = None
        page_num = 1

        # 分页查询（最多100页防死循环）
        for _ in range(100):
            try:
                # 构建请求参数
                request_kwargs = {
                    'billing_cycle': billing_cycle,
                    'max_results': 300,
                    'is_billing_item':True
                }
                if next_token:
                    request_kwargs['next_token'] = next_token

                # 发送请求
                query_request = bss_open_api_20171214_models.DescribeInstanceBillRequest(**request_kwargs)
                response = bss_client.describe_instance_bill_with_options(
                    query_request,
                    util_models.RuntimeOptions()
                )
                res_body = response.body.to_map()

                # 检查请求是否成功
                if not res_body.get('Success'):
                    logger.error(f"账单查询失败：{res_body.get('Message', '未知错误')}")
                    break

                # 提取数据
                data = res_body.get('Data', {})
                items = data.get('Items', [])
                if isinstance(items, dict):
                    items = [items]
                elif not isinstance(items, list):
                    items = []

                all_items.extend(items)
                logger.info(f"第{page_num}页查询完成，获取{len(items)}条记录，累计{len(all_items)}条")

                # 检查是否有下一页
                next_token = data.get('NextToken') or data.get('next_token')
                if not next_token:
                    break

                page_num += 1

            except Exception as e:
                logger.error(f"第{page_num}页查询失败：{str(e)}")
                break

        logger.info(f"账单查询完成，共获取{len(all_items)}条原始记录")
        return all_items

    @staticmethod
    def process_bill_data(raw_items: List[Dict[str, Any]], billing_cycle: str, original_session_name: str) -> List[
        Dict[str, Any]]:
        """
        处理原始账单数据，按实例ID分组合并
        :return: 处理后的明细列表
        """
        logger.info(f"开始处理账单数据，原始记录数：{len(raw_items)}")

        instance_group = {}

        for item in raw_items:
            # 基础字段提取
            instance_id = item.get('InstanceID', '').strip()
            if not instance_id:
                logger.debug("跳过无效记录：缺失 InstanceID")
                continue

            # 字段提取
            product_code = item.get('ProductCode', '').strip()
            product_type = item.get('ProductType', '').strip()
            product_detail = item.get('ProductDetail', '').strip()
            nick_name = item.get('NickName', '').strip() or '无'
            pretax_amount = round(float(item.get('PretaxAmount', 0)), 5)

            # --- 新增详细处理日志 ---
            logger.info(
                f"  [处理中] 实例: {instance_id} | 产品: {product_detail} | 名称: {nick_name} | 本次金额: {pretax_amount}")

            # 标签处理
            tags_str = item.get('Tag', '').strip()
            tag_list = [part.strip() for part in tags_str.split('|') if part.strip()]
            formatted_tags = ' | '.join(list(set(tag_list)))

            # 初始化实例数据
            if instance_id not in instance_group:
                instance_group[instance_id] = {
                    '账期': billing_cycle,
                    '资源所属账号': item.get('BillAccountName', ''),
                    'ProductCode': product_code,  # <--- 新增
                    'ProductType': product_type,  # <--- 新增
                    '资源类型': product_detail,
                    '资源id': instance_id,
                    '资源名称': nick_name,
                    '资源所在地域': item.get('Region', '').strip(),
                    '资源付费方式': set(),
                    '消费金额': 0.0,
                    '币种': item.get('Currency', 'CNY').strip(),
                    '标签': formatted_tags,
                    '描述': str(item.get('InstanceConfig', ''))[:100]
                }

            # 累加金额
            instance_group[instance_id]['消费金额'] += pretax_amount

            # 付费方式处理
            sub_type = item.get('SubscriptionType', '').strip()
            pay_type = '包年包月' if sub_type == 'Subscription' else (
                '按量付费' if sub_type == 'PayAsYouGo' else (sub_type or '未知'))
            instance_group[instance_id]['资源付费方式'].add(pay_type)

        # 格式化最终数据并记录合并后的结果
        processed_data = []
        logger.info(f"--- 实例数据合并完成，汇总统计 ---")
        for instance_id, data in instance_group.items():
            data['资源付费方式'] = '/'.join(data['资源付费方式']) or '未知'
            data['消费金额'] = round(data['消费金额'], 5)
            processed_data.append(data)

            # --- 新增结果汇总日志 ---
            logger.info(f"  [汇总完成] 实例: {instance_id} | 最终合并金额: {data['消费金额']} {data['币种']}")

        logger.info(f"账单数据处理完成，总计 {len(raw_items)} 条原始记录合并为 {len(processed_data)} 条有效实例明细")
        return processed_data

    @staticmethod
    def init_output_file(billing_cycle: str):
        """初始化输出CSV文件"""
        global OUTPUT_FILE_PATH
        OUTPUT_FILE_PATH = os.path.join(DATA_DIR, f'aliyun_bill_{billing_cycle}.csv')

        # 创建数据目录
        os.makedirs(DATA_DIR, exist_ok=True)

        # 定义CSV字段
        csv_fields = [
            '账期', '资源所属账号', 'ProductCode', 'ProductType','资源类型', '资源id', '资源名称',
            '资源所在地域', '资源付费方式', '消费金额', '币种', '标签', '描述'
        ]

        # 写入表头
        with open(OUTPUT_FILE_PATH, 'w', encoding='utf-8-sig', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=csv_fields)
            writer.writeheader()

        logger.info(f"输出文件初始化完成：{OUTPUT_FILE_PATH}")

    @staticmethod
    def write_bill_data(detail_list: List[Dict[str, Any]]):
        """将处理后的账单数据写入CSV文件"""
        if not detail_list:
            logger.warning("无有效账单数据可写入")
            return

        csv_fields = [
            '账期', '资源所属账号', 'ProductCode', 'ProductType','资源类型', '资源id', '资源名称',
            '资源所在地域', '资源付费方式', '消费金额', '币种', '标签', '描述'
        ]

        with open(OUTPUT_FILE_PATH, 'a', encoding='utf-8-sig', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=csv_fields)
            writer.writerows(detail_list)

        logger.info(f"成功写入{len(detail_list)}条账单明细到CSV文件")


# ===================== 主程序 =====================
def main(args: List[str]):
    """
    主程序入口
    :param args: 命令行参数列表
    """
    # 初始化日志
    init_logger()

    # 解析命令行参数
    import argparse
    parser = argparse.ArgumentParser(description='阿里云多角色账单明细查询工具')
    parser.add_argument('-r', '--role', type=str, help='指定单个角色分组名（如 aliyun-skyarch）')
    parser.add_argument('-c', '--cycle', type=str, help='指定账单周期（格式：YYYY-MM），默认上个月')
    parsed_args = parser.parse_args(args)

    logger.info(f"\n{'=' * 80}")
    logger.info(f"阿里云多角色账单查询工具启动 - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info(f"命令行参数：role={parsed_args.role or '全部'}, cycle={parsed_args.cycle or '自动'}")
    logger.info(f"{'=' * 80}")

    try:
        # 1. 确定查询范围和周期
        if parsed_args.role:
            role_sections = [parsed_args.role]
        else:
            role_sections = AliyunBillTool.get_all_role_sections()

        billing_cycle = AliyunBillTool.get_billing_cycle(parsed_args.cycle)

        # 2. 初始化输出文件
        AliyunBillTool.init_output_file(billing_cycle)

        # 3. 批量查询每个角色的账单
        total_records = 0
        failed_roles = []

        for role in role_sections:
            try:
                # 创建BSS客户端
                bss_client, original_session_name = AliyunBillTool.create_bss_client(role)

                # 查询原始账单数据
                raw_items = AliyunBillTool.query_bill_data(bss_client, billing_cycle)

                # 处理账单数据
                processed_data = AliyunBillTool.process_bill_data(raw_items, billing_cycle, original_session_name)

                # 写入CSV文件
                AliyunBillTool.write_bill_data(processed_data)

                # 统计
                total_records += len(processed_data)
                logger.info(f"\n角色[{role}]处理完成，有效明细数：{len(processed_data)}")

            except Exception as e:
                logger.error(f"\n角色[{role}]处理失败：{str(e)}", exc_info=True)
                failed_roles.append(role)

        # 4. 输出最终统计
        logger.info(f"\n{'=' * 80}")
        logger.info(f"批量查询完成汇总：")
        logger.info(f"├── 账单周期：{billing_cycle}")
        logger.info(f"├── 处理角色数：{len(role_sections)}")
        logger.info(f"├── 成功角色数：{len(role_sections) - len(failed_roles)}")
        logger.info(f"├── 失败角色数：{len(failed_roles)} {f'({failed_roles})' if failed_roles else ''}")
        logger.info(f"├── 总有效明细数：{total_records}")
        logger.info(f"└── 输出文件路径：{OUTPUT_FILE_PATH}")
        logger.info(f"{'=' * 80}")

        # 控制台友好输出
        print(f"\n{'=' * 80}")
        print(f"✅ 阿里云账单查询完成！")
        print(f"📅 账单周期：{billing_cycle}")
        print(
            f"👥 处理角色：{len(role_sections)} 个（成功：{len(role_sections) - len(failed_roles)} 个，失败：{len(failed_roles)} 个）")
        print(f"📊 有效明细：{total_records} 条")
        print(f"📁 输出文件：{OUTPUT_FILE_PATH}")
        if failed_roles:
            print(f"❌ 失败角色：{failed_roles}")
        print(f"{'=' * 80}")

    except Exception as e:
        logger.error(f"程序执行失败：{str(e)}", exc_info=True)
        print(f"\n❌ 程序执行失败：{str(e)}")
        sys.exit(1)


if __name__ == '__main__':
    main(sys.argv[1:])