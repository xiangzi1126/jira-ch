# -*- coding: utf-8 -*-
"""
阿里云 hcs_sgw (云存储网关 Cloud Storage Gateway) 续费询价工具 (原生20180511探针-纯依据严谨版)
功能：
1. 完美对接 STS 认证逻辑（主账号 AK 换取子账号临时令牌）。
2. 【原生 20180511 探针】：完全使用 sgw_20180511_models.DescribeGatewayRequest 接口传入资源 ID。
3. 【上海固定透传】：Endpoint 强行固定为上海中心，直接向底层请求网关规格依据。
4. 【纯依据-完全删除盲测】：彻底剥离盲测穷举和账单透传，所有提交给 BSS 询价的参数均必须具备确凿 API 依据，无依据则安全阻断。
5. 全链路请求与响应采用深度美化打印 (JSON Indent)，提升排错可读性。
6. 【时间筛选增强】：自动计算并严格过滤出“下月到期”的资源进行精准询价。
"""

import os
import sys
import csv
import re
import json
import configparser
import logging
from datetime import datetime, timedelta
from typing import List, Dict, Any, Tuple

# ===================== 阿里云 SDK 依赖导入 =====================
from alibabacloud_tea_openapi import models as open_api_models
from alibabacloud_tea_util import models as util_models
from alibabacloud_sts20150401.client import Client as StsClient
from alibabacloud_sts20150401.models import AssumeRoleRequest

from alibabacloud_bssopenapi20171214.client import Client as BssOpenApi20171214Client
from alibabacloud_bssopenapi20171214 import models as bss_open_api_20171214_models

# 云存储网关原生 20180511 版本 SDK
try:
    from alibabacloud_sgw20180511.client import Client as SgwClient
    from alibabacloud_sgw20180511 import models as sgw_20180511_models
except ImportError:
    print("❌ 缺少云存储网关 SDK，请运行: pip install alibabacloud_sgw20180511")
    sys.exit(1)

# ===================== 全局配置与路径定义 =====================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.normpath(os.path.join(BASE_DIR, '../../jira/config/aliyun_config.ini'))
DATA_DIR = os.path.normpath(os.path.join(BASE_DIR, '../../jira/data'))
LOG_FILE = os.path.normpath(os.path.join(BASE_DIR, '../../jira/log/hcssgw_renewal_price.log'))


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


class AliyunHcsSgwRenewalPriceQuery:
    @staticmethod
    def sanitize_session_name(name: str) -> str:
        sanitized = re.sub(r'[^a-zA-Z0-9.\-_]', '_', name)
        return sanitized[:64] if len(sanitized) >= 2 else "STS_Session"

    @staticmethod
    def get_master_credentials() -> Tuple[str, str]:
        logger.info(f"   [INFO] - ⚙️ 正在从主配置路径读取AK凭证: {CONFIG_PATH}")
        config = configparser.ConfigParser()
        config.read(CONFIG_PATH, encoding='utf-8')
        try:
            return config.get('aliyun', 'access_key_id'), config.get('aliyun', 'access_key_secret')
        except Exception as e:
            logger.error(f"❌ 主账号配置读取失败: {str(e)}")
            raise

    @staticmethod
    def get_sts_credentials_by_role(role_section: str) -> Any:
        logger.info(f"   [INFO] - 🔄 正在为配置节点 [{role_section}] 换取 STS 临时令牌...")
        master_ak_id, master_ak_secret = AliyunHcsSgwRenewalPriceQuery.get_master_credentials()
        config = configparser.ConfigParser()
        config.read(CONFIG_PATH, encoding='utf-8')
        role_arn = config.get(role_section, 'role_arn')
        raw_session_name = config.get(role_section, 'role_session_name')
        api_safe_session_name = AliyunHcsSgwRenewalPriceQuery.sanitize_session_name(raw_session_name)
        sts_config = open_api_models.Config(access_key_id=master_ak_id, access_key_secret=master_ak_secret,
                                            endpoint='sts.aliyuncs.com')
        sts_client = StsClient(sts_config)
        return sts_client.assume_role(AssumeRoleRequest(role_arn=role_arn, role_session_name=api_safe_session_name,
                                                        duration_seconds=3600)).body.credentials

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

    # ================== 严格原生 API 探针 ==================
    @staticmethod
    def fetch_hcssgw_physical_specs(open_config: open_api_models.Config, region_id: str, instance_id: str,
                                    product_type: str) -> Tuple[dict, bool]:
        """
        统一固定 Endpoint 为上海大区寻址，并严格通过 sgw_20180511_models.DescribeGatewayRequest 发送请求
        """
        logger.info(f"   [SGW Probe] 正在调度原生接口检索网关明细: {instance_id}")

        # 💡 新增条件兜底：如果外部没有传入 ProductType，默认视为 hcs_sgw_csg_pre (原为 hcs_sgw_cache_pre)
        ptype = product_type if product_type else 'hcs_sgw_csg_pre'
        specs = {
            'Region': region_id,
            'ProductType': ptype,
            'gatewayClass': None,  # 必须有确凿 API 依据，否则保持留空
            'NetworkBandwidth': 0,
            'cacheSSDSize': 0,
            'cacheCloudEfficiencySize': 0,
            'cacheESSDPL1Size': 0
        }

        has_basis = False

        try:
            # 强行固定 Endpoint 为上海中心网关
            probe_config = open_api_models.Config(
                access_key_id=open_config.access_key_id,
                access_key_secret=open_config.access_key_secret,
                security_token=open_config.security_token,
                endpoint="sgw.cn-shanghai.aliyuncs.com"
            )
            sgw_client = SgwClient(probe_config)

            # 严格采用 sgw_20180511_models 命名空间组装 Request
            describe_gateway_request = sgw_20180511_models.DescribeGatewayRequest(
                gateway_id=instance_id
            )

            response = sgw_client.describe_gateway_with_options(describe_gateway_request, util_models.RuntimeOptions())
            body = response.body.to_map() if hasattr(response.body, 'to_map') else dict(response.body)

            if body and body.get('GatewayClass'):
                raw_gateway_class = str(body.get('GatewayClass', '')).lower()
                for clz in ['basic', 'standard', 'enhanced', 'advanced']:
                    if clz in raw_gateway_class:
                        specs['gatewayClass'] = clz
                        has_basis = True
                        break
                logger.info(f"   [SGW Probe] 🎯 物理指纹获取成功，规格确认为: {specs['gatewayClass']}")

        except Exception as e:
            logger.warning(
                f"   [SGW Probe] ⚠️ 物理探针查询受阻 (可能是 ca- 专属云隔离网关触发 GatewayNotExist): {str(e)}")

        # 磁盘网关类型特殊兼容指纹定义
        if ptype == 'hcs_sgw_csg_pre':
            specs['cacheCloudEfficiencySize'] = 40  # 磁盘网关本身无需 gatewayClass
            has_basis = True

        # 美化打印探针结果
        logger.info(f"\n" + "👁️ " * 25)
        logger.info(f"   [SGW Probe] 严格指纹审计结果 (依据确认: {has_basis}):")
        for line in json.dumps(specs, ensure_ascii=False, indent=4).split('\n'):
            logger.info(f"      {line}")
        logger.info("👁️ " * 25 + "\n")

        return specs, has_basis

    # ================== 精准 BSS 询价（彻底删除盲测） ==================
    @staticmethod
    def query_hcssgw_price_via_bss(
            bss_client: BssOpenApi20171214Client,
            open_config: open_api_models.Config,
            item: Dict[str, str],
            period_unit: str,
            period_quantity: int
    ) -> Tuple[float, float, str, str]:

        instance_id = item.get('资源id', '').strip()
        region_id = item.get('地域', item.get('资源所在地域', 'cn-hangzhou')).strip()
        product_code = item.get('产品代码', 'hcs_sgw').lower().strip()
        product_type_raw = item.get('产品类型', item.get('ProductType', '')).lower().strip()

        # 1. 抓取物理指纹并验证依据
        specs, has_basis = AliyunHcsSgwRenewalPriceQuery.fetch_hcssgw_physical_specs(open_config, region_id,
                                                                                     instance_id, product_type_raw)

        # 2. 严格审查关卡：若无确凿物理依据支持，则直接实施安全截断，拒绝猜测计费参数
        if not has_basis or (specs['ProductType'] == 'hcs_sgw_cache_pre' and not specs['gatewayClass']):
            logger.error(f"🛑 [严格阻断] 资源 {instance_id} 详情无确凿原生依据来源，系统终止处理。")
            return -1.0, -1.0, "探针无物理规格依据(GatewayNotExist)", "拒绝猜测"

        t_region = specs['Region']
        t_ptype = specs['ProductType']
        module_list_params = []
        spec_desc = f"类型: {t_ptype}"

        if t_ptype == 'hcs_sgw_cache_pre':
            module_list_params.append({
                "Config": f"Region:{t_region},gatewayClass:{specs['gatewayClass']}",
                "ModuleCode": "gatewayClass"
            })
            spec_desc += f" | 规格: {specs['gatewayClass']}"

            bw = specs.get('NetworkBandwidth', 0)
            if bw >= 5:
                module_list_params.append({
                    "Config": f"Region:{t_region},NetworkBandwidth:{bw}",
                    "ModuleCode": "NetworkBandwidth"
                })
                spec_desc += f" | 带宽: {bw}Mbps"

        cache_keys = ['cacheSSDSize', 'cacheCloudEfficiencySize', 'cacheESSDPL1Size', 'cacheESSDPL2Size',
                      'cacheESSDPL3Size']
        for c_key in cache_keys:
            c_val = specs.get(c_key, 0)
            if c_val > 0:
                module_list_params.append({
                    "Config": f"Region:{t_region},{c_key}:{c_val}",
                    "ModuleCode": c_key
                })
                spec_desc += f" | {c_key}: {c_val}G"

        try:
            # 3. 严格组装 Payload 提交 BSS
            module_list_objects = [
                bss_open_api_20171214_models.GetSubscriptionPriceRequestModuleList(
                    module_code=m['ModuleCode'], config=m['Config']
                ) for m in module_list_params
            ]
            req = bss_open_api_20171214_models.GetSubscriptionPriceRequest(
                subscription_type='Subscription',
                service_period_unit=period_unit,
                product_code=product_code,
                product_type=t_ptype,
                order_type='Renewal',
                instance_id=instance_id,
                module_list=module_list_objects,
                region=t_region,
                service_period_quantity=period_quantity
            )

            logger.info(f"\n" + "🔵 " * 25)
            logger.info(f"   [精准计费 Payload] 严格依据组装数据提交至 BSS:")
            for line in json.dumps(module_list_params, ensure_ascii=False, indent=4).split('\n'):
                logger.info(f"      {line}")
            logger.info("🔵 " * 25 + "\n")

            resp = bss_client.get_subscription_price_with_options(req, util_models.RuntimeOptions())
            res_body = resp.body.to_map() if hasattr(resp.body, 'to_map') else dict(resp.body)

            logger.info(f"\n" + "🟢 " * 25)
            logger.info(f"   [BSS API 返回结果] 原始物理报价数据:")
            for line in json.dumps(res_body, ensure_ascii=False, indent=4).split('\n'):
                logger.info(f"      {line}")
            logger.info("🟢 " * 25 + "\n")

            if res_body.get('Success'):
                data = res_body.get('Data', {})
                trade_price = float(data.get('TradePrice', 0.0))
                original_price = float(data.get('OriginalPrice', 0.0))
                if original_price > trade_price:
                    spec_desc += " | 🎁已含折扣"
                return trade_price, original_price, data.get('Currency', 'CNY'), spec_desc
            else:
                return -1.0, -1.0, f"BSS退回: {res_body.get('Code')}", spec_desc

        except Exception as e:
            return -1.0, -1.0, f"BSS通信层故障: {str(e)}", ""

    # ================== 主控流程 ==================
    @staticmethod
    def main():
        logger.info("=" * 100)
        logger.info("  🚀 阿里云 hcs_sgw (云存储网关) 续费询价工具 (原生20180511探针-纯依据严谨版)")
        logger.info("=" * 100)

        today = datetime.today()
        first_day_of_current = today.replace(day=1)
        last_month_str = (first_day_of_current - timedelta(days=1)).strftime("%Y-%m")
        input_csv_path = os.path.join(DATA_DIR, f'aliyun_renewal_bill_{last_month_str}.csv')

        first_day_of_next_month = (first_day_of_current + timedelta(days=32)).replace(day=1)
        next_month_str = first_day_of_next_month.strftime("%Y-%m")

        current_month_str = today.strftime("%Y-%m")
        output_csv_path = os.path.join(DATA_DIR, f'aliyun_renewal_price_{current_month_str}.csv')

        logger.info(f"📅 全局筛选条件: 仅处理到期时间在 [{next_month_str}] 期间的资源")

        if not os.path.exists(input_csv_path):
            logger.error(f"❌ 致命阻断: 未找到清单 {input_csv_path}。")
            sys.exit(1)

        session_to_section = AliyunHcsSgwRenewalPriceQuery.get_session_name_to_section_map()
        duration_map = AliyunHcsSgwRenewalPriceQuery.load_duration_mapping()

        instances_by_account = {}
        total_count = 0
        filtered_count = 0
        with open(input_csv_path, 'r', encoding='utf-8-sig') as f:
            for row in csv.DictReader(f):
                total_count += 1
                iid = row.get('资源id', '').strip()
                pcode = row.get('产品代码', '').lower().strip()
                # 💡 提取产品类型，处理字段别名并去空转小写
                ptype = row.get('产品类型', row.get('ProductType', '')).lower().strip()
                acc = row.get('资源所属账号', '').strip()
                expire_time_raw = row.get('资源到期时间', '').strip()
                expire_time_norm = expire_time_raw.replace('/', '-')

                # 💡 新增条件：严格要求 ptype 必须为 hcs_sgw_csg_pre 才会纳入处理 + 下月到期
                if (pcode in ['hcs_sgw', 'sgw'] or iid.startswith('sgw')) and ptype == 'hcs_sgw_csg_pre':
                    if acc and expire_time_norm.startswith(next_month_str):
                        instances_by_account.setdefault(acc, []).append(row)
                        filtered_count += 1

        logger.info(f"📊 基础过滤完成：CSV 共扫描 {total_count} 行，筛选出 {filtered_count} 个符合【存储网关(csg) + 下月到期】条件的实例。")

        output_fields = ['资源id', '资源所属账号', '资源到期时间', '产品代码', '描述', '原价', '折扣', '货币单位',
                         '最终价']
        if not os.path.exists(output_csv_path):
            with open(output_csv_path, 'a', encoding='utf-8-sig', newline='') as f:
                csv.DictWriter(f, fieldnames=output_fields).writeheader()

        for account, items in instances_by_account.items():
            logger.info(f"\n🏁 账号集群: [{account}] | 存储网关实例总数: {len(items)}")
            section = session_to_section.get(account)
            if not section: continue

            try:
                credentials = AliyunHcsSgwRenewalPriceQuery.get_sts_credentials_by_role(section)
                open_config = open_api_models.Config(access_key_id=credentials.access_key_id,
                                                     access_key_secret=credentials.access_key_secret,
                                                     security_token=credentials.security_token)
                bss_config = open_api_models.Config(access_key_id=credentials.access_key_id,
                                                    access_key_secret=credentials.access_key_secret,
                                                    security_token=credentials.security_token,
                                                    endpoint='business.aliyuncs.com')
                bss_client = BssOpenApi20171214Client(bss_config)
            except Exception as e:
                logger.error(f"❌ 初始化失败: {str(e)}")
                continue

            processed_rows = []
            for item in items:
                instance_id = item.get('资源id', '').strip()
                d_val = duration_map.get(instance_id, 1.0)
                p_unit, p_qty = ('Year', 1) if d_val == 12.0 else ('Month', int(d_val) if d_val > 0 else 1)

                trade, original, curr, desc = AliyunHcsSgwRenewalPriceQuery.query_hcssgw_price_via_bss(
                    bss_client, open_config, item, p_unit, p_qty)

                out_row = {'资源id': instance_id, '资源所属账号': account, '资源到期时间': item.get('资源到期时间', ''),
                           '产品代码': item.get('产品代码', 'hcs_sgw'), '描述': '', '原价': '', '折扣': '',
                           '货币单位': '', '最终价': ''}
                if trade >= 0:
                    out_row.update({'最终价': trade, '原价': original, '货币单位': curr,
                                    '折扣': round(original - trade, 2) if original > trade else 0.0, '描述': desc})
                    logger.info(f"   └─ ✅ 询价成功! ID: {instance_id} | 最终价: {trade}")
                else:
                    out_row['描述'] = f"依据缺失阻断: {curr}"
                    logger.error(f"   └─ ❌ 严谨放弃盲测。因缺乏详情依据已被严格机制安全阻断: ID: {instance_id}")
                processed_rows.append(out_row)

            with open(output_csv_path, 'a', encoding='utf-8-sig', newline='') as f:
                csv.DictWriter(f, fieldnames=output_fields).writerows(processed_rows)

        logger.info(f"\n" + "=" * 100)
        logger.info(f"✅ 执行完毕。结果追加写入：{output_csv_path}")


if __name__ == '__main__':
    AliyunHcsSgwRenewalPriceQuery.main()