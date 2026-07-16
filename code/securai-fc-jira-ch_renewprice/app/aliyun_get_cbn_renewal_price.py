# -*- coding: utf-8 -*-
"""
阿里云包月 云企业网-带宽包 (cbn) 开放 API 真实续费开销询价工具
功能：1. 引入官方原生 cbn20170912 强类型客户端与 DescribeCenBandwidthPackagesRequest 接口；
      2. 实时精准拉取带宽包的真实带宽值 (Bandwidth)、区域A (RegionA)、区域B (RegionB)；
      3. 【数据自愈】：自动清洗 CBN 的小写地域代码为 BSS 字典所需格式，并纠正中国大陆的槽位(RegionA 固定为 China)；
      4. 严格按照官方 ConfigList: ["Bandwidth", "RegionA", "RegionB"] 组装并发送询价。
      5. 【时间筛选增强】：自动计算并严格过滤出“下月到期”的资源进行精准询价。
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

# 引入官方 cbn 强类型产品依赖包
from alibabacloud_cbn20170912.client import Client as Cbn20170912Client
from alibabacloud_cbn20170912 import models as cbn_20170912_models

from alibabacloud_bssopenapi20171214.client import Client as BssOpenApi20171214Client
from alibabacloud_bssopenapi20171214 import models as bss_open_api_20171214_models

# ===================== 全局配置与路径定义 =====================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.normpath(os.path.join(BASE_DIR, '../../jira/config/aliyun_config.ini'))
DATA_DIR = os.path.normpath(os.path.join(BASE_DIR, '../../jira/data'))
LOG_FILE = os.path.normpath(os.path.join(BASE_DIR, '../../jira/log/cbn_renewal_price.log'))


def init_logger() -> logging.Logger:
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    log_format = logging.Formatter('%(asctime)s [%(levelname)s] [Line %(lineno)d] - %(message)s')

    file_handler = logging.FileHandler(LOG_FILE, encoding='utf-8')
    file_handler.setFormatter(log_format)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(log_format)

    logger = logging.getLogger(__name__)
    logger.setLevel(logging.DEBUG)  # 保持 Debug 级别，以输出完整的排错日志
    logger.addHandler(file_handler)
    logger.addHandler(console_handler)
    return logger


logger = init_logger()


class AliyunCbnRenewalPriceQuery:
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
        master_ak_id, master_ak_secret = AliyunCbnRenewalPriceQuery.get_master_credentials()
        config = configparser.ConfigParser()
        config.read(CONFIG_PATH, encoding='utf-8')
        role_arn = config.get(role_section, 'role_arn')
        raw_session_name = config.get(role_section, 'role_session_name')

        api_safe_session_name = AliyunCbnRenewalPriceQuery.sanitize_session_name(raw_session_name)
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
    def format_bss_region(raw_region: str) -> str:
        """
        [核心修复]：将 CBN 返回的小写地域名映射为 BSS 字典所需的驼峰大写。
        例如：'asia-pacific' -> 'Asia-Pacific', 'china' -> 'China'
        """
        mapping = {
            'china': 'China',
            'asia-pacific': 'Asia-Pacific',
            'north-america': 'North-America',
            'europe': 'Europe',
            'middle-east': 'Middle-East'
        }
        return mapping.get(raw_region.lower().strip(), raw_region.title())

    @staticmethod
    def fetch_cbn_physical_specs(cbn_client: Cbn20170912Client, instance_id: str) -> Dict[str, Any]:
        """使用官方原生强类型请求精准提取云企业网带宽包的计费属性，并纠正槽位对齐"""
        logger.info(f"   [CBN Probe] 正在调用强类型接口检索云企业网带宽包明细: {instance_id}")

        try:
            # 1. 组装标准强类型过滤请求
            request = cbn_20170912_models.DescribeCenBandwidthPackagesRequest(
                filter=[
                    cbn_20170912_models.DescribeCenBandwidthPackagesRequestFilter(
                        key="CenBandwidthPackageId",
                        value=[instance_id]
                    )
                ]
            )

            # 2. 发起请求
            response = cbn_client.describe_cen_bandwidth_packages_with_options(request, util_models.RuntimeOptions())
            res_body = response.body.to_map() if hasattr(response.body, 'to_map') else dict(response.body)

            # ================= [排错日志 - CBN 返回] =================
            try:
                debug_cbn = json.dumps(res_body, ensure_ascii=False, indent=4)
                logger.debug(f"   [排错日志 - CBN] 🔍 资源 {instance_id} 的原始 CBN 属性全览:\n{debug_cbn}")
            except Exception:
                pass
            # ========================================================

            bwp_list = res_body.get('CenBandwidthPackages', {}).get('CenBandwidthPackage', [])
            if not bwp_list:
                raise ValueError("CBN 未能返回此云企业网带宽包记录，资源可能已释放或没有权限访问。")

            bwp_info = bwp_list[0]

            # 提取原生态属性
            raw_region_a = str(bwp_info.get('GeographicRegionAId', 'China'))
            raw_region_b = str(bwp_info.get('GeographicRegionBId', 'Asia-Pacific'))

            # [强转化] 转成 BSS 要求的大小写格式
            fmt_a = AliyunCbnRenewalPriceQuery.format_bss_region(raw_region_a)
            fmt_b = AliyunCbnRenewalPriceQuery.format_bss_region(raw_region_b)

            # [槽位纠错] BSS 字典要求如果是跨境带宽，RegionA 必须是中国大陆 (China)
            if fmt_b == 'China' and fmt_a != 'China':
                fmt_a, fmt_b = fmt_b, fmt_a
                logger.debug(f"   [CBN 纠偏机制] 侦测到槽位反转，已将 RegionA 强制置换为 {fmt_a}")

            # 组装最终计费所需的指纹参数
            specs = {
                'Bandwidth': str(bwp_info.get('Bandwidth', '2')),
                'RegionA': fmt_a,
                'RegionB': fmt_b
            }
            logger.info(f"   [CBN Probe] 探测成功 -> 提取出的带宽包计费规格指纹 (已对齐BSS): {specs}")
            return specs
        except Exception as e:
            logger.error(f"   [CBN Probe] 探测崩溃: {str(e)}")
            raise

    @staticmethod
    def query_cbn_price_via_bss(
            bss_client: BssOpenApi20171214Client,
            cbn_client: Cbn20170912Client,
            item: Dict[str, str],
            period_unit: str,
            period_quantity: int
    ) -> Tuple[float, float, str, Dict[str, Any]]:
        """组合多组件进行云企业网带宽包询价"""
        instance_id = item.get('资源id', '').strip()
        region_id = item.get('地域', 'cn-hangzhou').strip()

        try:
            # 1. 获取物理计费指纹 (已经过格式与槽位清洗)
            specs = AliyunCbnRenewalPriceQuery.fetch_cbn_physical_specs(cbn_client, instance_id)

            # 2. 严格按照要求对齐 ConfigList: ["Bandwidth", "RegionA", "RegionB"] 进行组装
            module_bandwidth = bss_open_api_20171214_models.GetSubscriptionPriceRequestModuleList(
                module_code='Bandwidth',
                config=f"Bandwidth:{specs['Bandwidth']},RegionA:{specs['RegionA']},RegionB:{specs['RegionB']}"
            )

            module_list_payload = [module_bandwidth]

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
                product_code='cbn',
                product_type='cbn_bwp_pre_mkt',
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
                return -1.0, -1.0, f"BSS拒绝: [{code}] {msg} (RequestId: {req_id})", {}

        except Exception as e:
            return -1.0, -1.0, f"技术异常: {str(e)}", {}

    @staticmethod
    def main():
        logger.info("=" * 100)
        logger.info("  🚀 阿里云云企业网带宽包 (cbn) 续费询价工具 (含下月到期时间筛选)")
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

        session_to_section = AliyunCbnRenewalPriceQuery.get_session_name_to_section_map()
        duration_map = AliyunCbnRenewalPriceQuery.load_duration_mapping()

        instances_by_account = {}
        filtered_count = 0
        total_count = 0

        with open(input_csv_path, 'r', encoding='utf-8-sig') as f:
            reader = csv.DictReader(f)
            for row in reader:
                total_count += 1
                instance_id = row.get('资源id', '').strip()
                product_code = row.get('产品代码', '').lower().strip()
                product_type = row.get('产品类型', '').lower().strip()
                account = row.get('资源所属账号', '').strip()
                expire_time_raw = row.get('资源到期时间', '').strip()

                # 标准化时间格式，防止出现 '2024/08' 和 '2024-08' 匹配不上的情况
                expire_time_norm = expire_time_raw.replace('/', '-')

                # 筛选 cbn 且满足产品线规范的资源
                if product_code == 'cbn' or product_type == 'cbn_bwp_pre_mkt' or instance_id.startswith('cenbwp-'):
                    if account:
                        # 📌【新增逻辑】：仅放行以"下个月年月"开头的到期资源
                        if expire_time_norm.startswith(next_month_str):
                            if account not in instances_by_account:
                                instances_by_account[account] = []
                            instances_by_account[account].append(row)
                            filtered_count += 1

        logger.info(
            f"📊 基础过滤完成：CSV 共扫描 {total_count} 行，筛选出 {filtered_count} 个符合【云企业网带宽包 + 下月到期】条件的实例。")

        output_fields = [
            '资源id', '资源所属账号', '资源到期时间', '产品代码',
            '描述', '原价', '折扣', '货币单位', '最终价'
        ]

        file_exists = os.path.exists(output_csv_path)
        with open(output_csv_path, 'a', encoding='utf-8-sig', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=output_fields)
            if not file_exists:
                writer.writeheader()

        for account, items in instances_by_account.items():
            logger.info(f"\n🏁 账号集群: [{account}] | 待处理云企业网带宽包总数: {len(items)}")
            section = session_to_section.get(account)
            if not section:
                continue

            try:
                credentials = AliyunCbnRenewalPriceQuery.get_sts_credentials_by_role(section)
                open_config = open_api_models.Config(
                    access_key_id=credentials.access_key_id,
                    access_key_secret=credentials.access_key_secret,
                    security_token=credentials.security_token
                )

                # 使用官方统一强类型端点
                open_config.endpoint = 'cbn.aliyuncs.com'
                cbn_client = Cbn20170912Client(open_config)

                bss_config = open_api_models.Config(
                    access_key_id=credentials.access_key_id,
                    access_key_secret=credentials.access_key_secret,
                    security_token=credentials.security_token,
                    endpoint='business.aliyuncs.com'
                )
                bss_client = BssOpenApi20171214Client(bss_config)
            except Exception as e:
                logger.error(f"❌ 初始化失败: {str(e)}")
                continue

            processed_rows = []
            for item in items:
                instance_id = item.get('资源id', '').strip()

                duration_val = duration_map.get(instance_id, 1.0)
                period_unit, period_quantity = ('Year', 1) if duration_val == 12.0 else ('Month', (
                    int(duration_val) if duration_val > 0 else 1))

                trade_price, original_price, status_or_currency, applied_specs = AliyunCbnRenewalPriceQuery.query_cbn_price_via_bss(
                    bss_client, cbn_client, item, period_unit, period_quantity
                )

                out_row = {
                    '资源id': instance_id,
                    '资源所属账号': account,
                    '资源到期时间': item.get('资源到期时间', ''),
                    '产品代码': item.get('产品代码', 'cbn'),
                    '描述': '', '原价': '', '折扣': '', '货币单位': '', '最终价': ''
                }

                if trade_price >= 0:
                    out_row['最终价'] = trade_price
                    out_row['原价'] = original_price
                    out_row['货币单位'] = status_or_currency

                    discount = round(original_price - trade_price, 2)
                    out_row['折扣'] = discount if discount > 0 else 0.0

                    # 回填互通描述信息
                    bw_desc = applied_specs.get('Bandwidth', '')
                    r_a = applied_specs.get('RegionA', '')
                    r_b = applied_specs.get('RegionB', '')
                    out_row['描述'] = f"带宽:{bw_desc}Mbps | 互通:{r_a}<->{r_b}"

                    logger.info(f"   └─ ✅ 询价成功! ID: {instance_id} | 最终价: {trade_price}")
                else:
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
    AliyunCbnRenewalPriceQuery.main()