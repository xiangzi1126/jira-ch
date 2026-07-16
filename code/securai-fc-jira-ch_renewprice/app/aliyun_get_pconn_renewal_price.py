# -*- coding: utf-8 -*-
"""
阿里云包月 高速通道-物理专线 (pconn) 开放 API 真实续费开销询价工具
功能：1. 调用 VPC 接口 DescribePhysicalConnections 实时拉取专线物理规格 (Spec)；
      2. 组合复合商品 ModuleList 提交给 BSS 费用中心；
      3. 【终极修正版】：严格按照官方 ConfigList: ["Region", "Spec"] 组装，移除多余的 PortType。
      4. 【时间筛选增强】：自动计算并严格过滤出“下月到期”的资源进行精准询价。
"""
import os
import sys
import csv
import re
import configparser
import logging
import json
from datetime import datetime, timedelta
from typing import List, Dict, Any, Tuple

# ===================== 阿里云 SDK 依赖导入 =====================
from alibabacloud_sts20150401.client import Client as StsClient
from alibabacloud_sts20150401.models import AssumeRoleRequest
from alibabacloud_tea_openapi import models as open_api_models
from alibabacloud_tea_util import models as util_models

from alibabacloud_bssopenapi20171214.client import Client as BssOpenApi20171214Client
from alibabacloud_bssopenapi20171214 import models as bss_open_api_20171214_models

from alibabacloud_vpc20160428.client import Client as Vpc20160428Client
from alibabacloud_vpc20160428 import models as vpc_20160428_models

# ===================== 全局配置与路径定义 =====================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.normpath(os.path.join(BASE_DIR, '../../jira/config/aliyun_config.ini'))
DATA_DIR = os.path.normpath(os.path.join(BASE_DIR, '../../jira/data'))
LOG_FILE = os.path.normpath(os.path.join(BASE_DIR, '../../jira/log/pconn_renewal_price.log'))


def init_logger() -> logging.Logger:
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    log_format = logging.Formatter('%(asctime)s [%(levelname)s] [Line %(lineno)d] - %(message)s')

    file_handler = logging.FileHandler(LOG_FILE, encoding='utf-8')
    file_handler.setFormatter(log_format)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(log_format)

    logger = logging.getLogger(__name__)
    logger.setLevel(logging.DEBUG)  # 保持 Debug 级别，以输出排错日志
    logger.addHandler(file_handler)
    logger.addHandler(console_handler)
    return logger


logger = init_logger()


class AliyunPconnRenewalPriceQuery:
    @staticmethod
    def sanitize_session_name(name: str) -> str:
        sanitized = re.sub(r'[^a-zA-Z0-9.\-_]', '_', name)
        return sanitized[:64] if len(sanitized) >= 2 else "STS_Session"

    @staticmethod
    def get_master_credentials() -> Tuple[str, str]:
        logger.info(f"⚙️ 正在从主配置路径读取AK凭证: {CONFIG_PATH}")
        config = configparser.ConfigParser()
        config.read(CONFIG_PATH, encoding='utf-8')
        try:
            return config.get('aliyun', 'access_key_id'), config.get('aliyun', 'access_key_secret')
        except Exception as e:
            logger.error(f"❌ 主账号配置读取失败: {str(e)}")
            raise

    @staticmethod
    def get_sts_credentials_by_role(role_section: str) -> Any:
        logger.info(f"🔄 正在为配置节点 [{role_section}] 换取 STS 临时令牌...")
        master_ak_id, master_ak_secret = AliyunPconnRenewalPriceQuery.get_master_credentials()
        config = configparser.ConfigParser()
        config.read(CONFIG_PATH, encoding='utf-8')
        role_arn = config.get(role_section, 'role_arn')
        raw_session_name = config.get(role_section, 'role_session_name')

        api_safe_session_name = AliyunPconnRenewalPriceQuery.sanitize_session_name(raw_session_name)
        sts_config = open_api_models.Config(access_key_id=master_ak_id, access_key_secret=master_ak_secret,
                                            endpoint='sts.aliyuncs.com')
        sts_client = StsClient(sts_config)

        assume_role_request = AssumeRoleRequest(role_arn=role_arn, role_session_name=api_safe_session_name,
                                                duration_seconds=3600)
        return sts_client.assume_role(assume_role_request).body.credentials

    @staticmethod
    def get_session_name_to_section_map() -> Dict[str, str]:
        config = configparser.ConfigParser()
        config.read(CONFIG_PATH, encoding='utf-8')
        mapping = {}
        for section in config.sections():
            if section.startswith('aliyun-') and config.has_option(section, 'role_session_name'):
                session_name = config.get(section, 'role_session_name').strip()
                if session_name:
                    mapping[session_name] = section
        return mapping

    @staticmethod
    def load_duration_mapping() -> Dict[str, float]:
        sbu_csv_path = os.path.join(DATA_DIR, 'jira_get_renewal_sbu_issues.csv')
        duration_map = {}
        if not os.path.exists(sbu_csv_path):
            logger.warning(f"⚠️ 警告: 未找到 Jira 周期工单文件 {sbu_csv_path}，所有资源将默认按 1.0 个月进行询价。")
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
            logger.error(f"❌ 读取工单失败: {str(e)}")
        return duration_map

    @staticmethod
    def fetch_pconn_physical_specs(vpc_client: Vpc20160428Client, region_id: str, instance_id: str) -> Dict[str, Any]:
        """调用 VPC 接口精准提取物理专线 (pconn) 的所有计费强关联属性"""
        logger.info(f"   [VPC Probe] 正在向地域 [{region_id}] 检索专线规格明细: {instance_id}")
        try:
            # 物理专线的查询接口为 DescribePhysicalConnections
            request = vpc_20160428_models.DescribePhysicalConnectionsRequest(
                region_id=region_id,
                filter=[
                    vpc_20160428_models.DescribePhysicalConnectionsRequestFilter(
                        key="PhysicalConnectionId",
                        value=[instance_id]
                    )
                ]
            )
            response = vpc_client.describe_physical_connections_with_options(request, util_models.RuntimeOptions())
            res_body = response.body.to_map() if hasattr(response.body, 'to_map') else dict(response.body)

            # 结构通常为 PhysicalConnectionSet -> PhysicalConnectionType
            pconn_list = res_body.get('PhysicalConnectionSet', {}).get('PhysicalConnectionType', [])
            if not pconn_list:
                raise ValueError("VPC 未能返回此物理专线实例记录，资源可能已释放或没有权限访问。")

            pconn_info = pconn_list[0]

            # ================= [排错日志 - VPC 返回] =================
            try:
                debug_vpc = json.dumps(pconn_info, ensure_ascii=False, indent=4)
                logger.debug(f"   [排错日志 - VPC] 🔍 资源 {instance_id} 的原始 VPC 属性全览:\n{debug_vpc}")
            except Exception:
                pass
            # ========================================================

            # 提取物理专线计费的核心组件 Spec
            specs = {
                'Spec': str(pconn_info.get('Spec', '10G'))
            }
            logger.info(f"   [VPC Probe] 探测成功 -> 提取出的专线计费规格指纹: {specs}")
            return specs
        except Exception as e:
            logger.error(f"   [VPC Probe] 探测崩溃: {str(e)}")
            raise

    @staticmethod
    def query_pconn_price_via_bss(
            bss_client: BssOpenApi20171214Client,
            vpc_client: Vpc20160428Client,
            item: Dict[str, str],
            period_unit: str,
            period_quantity: int
    ) -> Tuple[float, float, str, Dict[str, Any]]:
        """组合多组件进行询价"""
        instance_id = item.get('资源id', '').strip()
        region_id = item.get('地域', '').strip()

        try:
            # 1. 获取物理专线的核心计费指纹
            specs = AliyunPconnRenewalPriceQuery.fetch_pconn_physical_specs(vpc_client, region_id, instance_id)

            # 2. 严格按照官网要求的 ConfigList: ["Region", "Spec"] 进行组装，删除 PortType
            module_region = bss_open_api_20171214_models.GetSubscriptionPriceRequestModuleList(
                module_code='Region', config=f"Region:{region_id}"
            )
            module_spec = bss_open_api_20171214_models.GetSubscriptionPriceRequestModuleList(
                module_code='Spec', config=f"Spec:{specs['Spec']}"
            )

            module_list_payload = [module_region, module_spec]

            # ================= [排错日志 - Payload] =================
            try:
                debug_payload = json.dumps([m.to_map() for m in module_list_payload], ensure_ascii=False, indent=4)
                logger.debug(f"   [排错日志 - Payload] 🔍 提交至 BSS 的组装参数:\n{debug_payload}")
            except Exception:
                pass
            # ========================================================

            # 3. 发送询价请求
            request = bss_open_api_20171214_models.GetSubscriptionPriceRequest(
                subscription_type='Subscription',
                service_period_unit=period_unit,
                product_code='pconn',
                order_type='Renewal',
                instance_id=instance_id,
                module_list=module_list_payload,
                region=region_id,
                service_period_quantity=period_quantity
            )

            response = bss_client.get_subscription_price_with_options(request, util_models.RuntimeOptions())
            res_body = response.body.to_map() if hasattr(response.body, 'to_map') else dict(response.body)

            # ================= [排错日志 - BSS 响应] =================
            try:
                debug_bss = json.dumps(res_body, ensure_ascii=False, indent=4)
                logger.debug(f"   [排错日志 - BSS返回] 🔍 BSS 询价接口原始返回结果:\n{debug_bss}")
            except Exception:
                pass
            # ========================================================

            is_success = res_body.get('Success')
            req_id = res_body.get('RequestId', 'N/A')

            if is_success:
                data = res_body.get('Data', {})
                trade_price = float(data.get('TradePrice', 0.0))
                original_price = float(data.get('OriginalPrice', 0.0))
                currency = data.get('Currency', 'CNY')
                return trade_price, original_price, currency, specs
            else:
                msg = res_body.get('Message', 'API 询价失败')
                code = res_body.get('Code', '')
                logger.warning(f"   [API 拦截透出] 阿里云 BSS 网关拒绝: [{code}] {msg}")

                # ⭐ 【探针启动】：如果组件不匹配，调用 DescribePricingModule 获取底层计费字典
                if 'INVALID_COMPONENT' in code:
                    logger.warning(f"   [探针启动] 正在调用 DescribePricingModule 获取 pconn 底层计费字典...")
                    try:
                        probe_req = bss_open_api_20171214_models.DescribePricingModuleRequest(
                            subscription_type='Subscription',
                            product_code='pconn',
                            product_type=''
                        )
                        probe_res = bss_client.describe_pricing_module_with_options(probe_req,
                                                                                    util_models.RuntimeOptions())
                        probe_map = probe_res.body.to_map()
                        try:
                            debug_probe = json.dumps(probe_map, ensure_ascii=False, indent=4)
                            logger.error(f"   [排错日志 - 探针字典] 🚨 BSS 当前要求的全量组件架构如下:\n{debug_probe}")
                        except Exception:
                            logger.error(f"   [排错日志 - 探针字典] 🚨 BSS 当前要求的全量组件架构: {probe_map}")
                    except Exception as probe_e:
                        logger.error(f"   [排错日志 - 探针错误] 探针获取失败: {str(probe_e)}")

                return -1.0, -1.0, f"BSS拒绝: [{code}] {msg} (RequestId: {req_id})", {}

        except Exception as e:
            return -1.0, -1.0, f"技术异常: {str(e)}", {}

    @staticmethod
    def main():
        logger.info("=" * 100)
        logger.info("  🚀 阿里云物理专线 (pconn) 续费询价工具 (含下月到期时间筛选)")
        logger.info("=" * 100)

        today = datetime.today()
        # 计算上个月时间用于读取对应的账单文件
        first_day_of_current = today.replace(day=1)
        last_month_str = (first_day_of_current - timedelta(days=1)).strftime("%Y-%m")
        input_csv_path = os.path.join(DATA_DIR, f'aliyun_renewal_bill_{last_month_str}.csv')

        # 📌【新增逻辑】：利用 datetime 计算下个月的字符串，无缝处理跨年及大小月
        first_day_of_next_month = (first_day_of_current + timedelta(days=32)).replace(day=1)
        next_month_str = first_day_of_next_month.strftime("%Y-%m")

        current_month_str = today.strftime("%Y-%m")
        output_csv_path = os.path.join(DATA_DIR, f'aliyun_renewal_price_{current_month_str}.csv')

        logger.info(f"📅 全局筛选条件: 仅处理到期时间在 [{next_month_str}] 期间的资源")

        if not os.path.exists(input_csv_path):
            logger.error(f"❌ 致命阻断: 未找到前置到期数据清单 {input_csv_path}。")
            sys.exit(1)

        session_to_section = AliyunPconnRenewalPriceQuery.get_session_name_to_section_map()
        duration_map = AliyunPconnRenewalPriceQuery.load_duration_mapping()

        instances_by_account = {}
        filtered_count = 0
        total_count = 0

        with open(input_csv_path, 'r', encoding='utf-8-sig') as f:
            reader = csv.DictReader(f)
            for row in reader:
                total_count += 1
                instance_id = row.get('资源id', '').strip()
                product_code = row.get('产品代码', '').lower().strip()
                account = row.get('资源所属账号', '').strip()
                expire_time_raw = row.get('资源到期时间', '').strip()

                # 标准化时间格式，防止出现 '2026/07' 和 '2026-07' 匹配不上的情况
                expire_time_norm = expire_time_raw.replace('/', '-')

                # 提取 pconn 和 pc- 开头的资源
                if product_code == 'pconn' or instance_id.startswith('pc-'):
                    if account:
                        # 📌【新增逻辑】：仅放行以"下个月年月"开头的到期资源
                        if expire_time_norm.startswith(next_month_str):
                            if account not in instances_by_account:
                                instances_by_account[account] = []
                            instances_by_account[account].append(row)
                            filtered_count += 1

        logger.info(f"📊 基础过滤完成：CSV 共扫描 {total_count} 行，筛选出 {filtered_count} 个符合【物理专线(pconn) + 下月到期】条件的实例。")

        output_fields = [
            '资源id', '资源所属账号', '资源到期时间', '产品代码',
            '描述', '原价', '折扣', '货币单位', '最终价'
        ]

        file_exists = os.path.exists(output_csv_path)
        with open(output_csv_path, 'a', encoding='utf-8-sig', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=output_fields)
            if not file_exists:
                writer.writeheader()

        total_processed, total_success, total_failed = 0, 0, 0

        for account, items in instances_by_account.items():
            logger.info(f"\n🏁 账号集群: [{account}] | 物理专线总数: {len(items)}")
            section = session_to_section.get(account)
            if not section:
                continue

            try:
                credentials = AliyunPconnRenewalPriceQuery.get_sts_credentials_by_role(section)
                open_config = open_api_models.Config(
                    access_key_id=credentials.access_key_id,
                    access_key_secret=credentials.access_key_secret,
                    security_token=credentials.security_token
                )

                # 物理专线接口同属于 vpc.aliyuncs.com
                open_config.endpoint = 'vpc.aliyuncs.com'
                vpc_client = Vpc20160428Client(open_config)

                open_config.endpoint = 'business.aliyuncs.com'
                bss_client = BssOpenApi20171214Client(open_config)
            except Exception as e:
                logger.error(f"❌ 初始化失败: {str(e)}")
                continue

            processed_rows = []
            for item in items:
                total_processed += 1
                instance_id = item.get('资源id', '').strip()

                duration_val = duration_map.get(instance_id, 1.0)
                period_unit, period_quantity = ('Year', 1) if duration_val == 12.0 else ('Month', (
                    int(duration_val) if duration_val > 0 else 1))

                trade_price, original_price, status_or_currency, applied_specs = AliyunPconnRenewalPriceQuery.query_pconn_price_via_bss(
                    bss_client, vpc_client, item, period_unit, period_quantity
                )

                out_row = {
                    '资源id': instance_id,
                    '资源所属账号': account,
                    '资源到期时间': item.get('资源到期时间', ''),
                    '产品代码': item.get('产品代码', 'pconn'),
                    '描述': '', '原价': '', '折扣': '', '货币单位': '', '最终价': ''
                }

                if trade_price >= 0:
                    total_success += 1
                    out_row['最终价'] = trade_price
                    out_row['原价'] = original_price
                    out_row['货币单位'] = status_or_currency

                    discount = round(original_price - trade_price, 2)
                    out_row['折扣'] = discount if discount > 0 else 0.0

                    # 回填描述，仅展示规格
                    spec_desc = applied_specs.get('Spec', '')
                    out_row['描述'] = f"规格:{spec_desc}"

                    logger.info(f"   └─ ✅ 询价成功! ID: {instance_id} | 最终价: {trade_price}")
                else:
                    total_failed += 1
                    out_row['描述'] = f"API受阻: {status_or_currency}"
                    logger.error(f"   └─ ❌ API拒绝: ID: {instance_id} | {status_or_currency}")

                processed_rows.append(out_row)

            # 追加写入
            with open(output_csv_path, 'a', encoding='utf-8-sig', newline='') as f:
                writer = csv.DictWriter(f, fieldnames=output_fields)
                writer.writerows(processed_rows)

        logger.info(f"\n" + "=" * 100)
        logger.info(f"✅ 执行完毕。结果已完美对齐表头并追加写入：{output_csv_path}")


if __name__ == '__main__':
    AliyunPconnRenewalPriceQuery.main()