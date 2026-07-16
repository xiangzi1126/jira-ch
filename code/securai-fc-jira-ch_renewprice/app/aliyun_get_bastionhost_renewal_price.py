# -*- coding: utf-8 -*-
"""
阿里云 Bastionhost (堡垒机) 真实续费开销询价工具 (BSS字典精准组装版 + 探针深度排错)
功能：
1. 完美对接 STS 认证逻辑（主账号 AK 换取子账号临时令牌）。
2. 【原生探针】：调用 yundun-bastionhost 原生接口 DescribeInstances。
3. 【SDK 极客修复】：修复 instance_id 必须为列表的传参限制，修复 BandWidth 驼峰大小写解析。
4. 【Endpoint 修复】：修正堡垒机 API 的全局网关域名，解决 DNS 解析失败问题。
5. 【强校验无兜底】：探测不到规格、实例不存在或 API 失败时，直接抛出异常阻断该资源询价，保证数据纯净。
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
from alibabacloud_sts20150401.client import Client as StsClient
from alibabacloud_sts20150401.models import AssumeRoleRequest
from alibabacloud_tea_openapi import models as open_api_models
from alibabacloud_tea_util import models as util_models

from alibabacloud_bssopenapi20171214.client import Client as BssOpenApi20171214Client
from alibabacloud_bssopenapi20171214 import models as bss_open_api_20171214_models

# Bastionhost 原生 SDK
try:
    from alibabacloud_yundun_bastionhost20191209.client import Client as BastionhostClient
    from alibabacloud_yundun_bastionhost20191209 import models as bh_models
except ImportError:
    print("❌ 缺少 堡垒机 SDK，请运行: pip install alibabacloud_yundun-bastionhost20191209")
    sys.exit(1)

# ===================== 全局配置与路径定义 =====================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.normpath(os.path.join(BASE_DIR, '../../jira/config/aliyun_config.ini'))
DATA_DIR = os.path.normpath(os.path.join(BASE_DIR, '../../jira/data'))
LOG_FILE = os.path.normpath(os.path.join(BASE_DIR, '../../jira/log/bastionhost_renewal_price.log'))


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


class AliyunBastionhostRenewalPriceQuery:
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
        master_ak_id, master_ak_secret = AliyunBastionhostRenewalPriceQuery.get_master_credentials()
        config = configparser.ConfigParser()
        config.read(CONFIG_PATH, encoding='utf-8')
        role_arn = config.get(role_section, 'role_arn')
        raw_session_name = config.get(role_section, 'role_session_name')
        api_safe_session_name = AliyunBastionhostRenewalPriceQuery.sanitize_session_name(raw_session_name)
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

    # ================== 核心：堡垒机 底层探针 ==================
    @staticmethod
    def fetch_bastionhost_physical_specs(open_config: open_api_models.Config, region_id: str, instance_id: str) -> dict:
        """调用堡垒机 DescribeInstances API 探测实例参数"""
        logger.info(f"   [BH Probe] 正在向地域 [{region_id}] 检索堡垒机明细: {instance_id}")

        # 💡 【核心修复】：堡垒机 API 统一使用全局网关域名，不要拼 region_id
        open_config.endpoint = 'yundun-bastionhost.aliyuncs.com'

        try:
            bh_client = BastionhostClient(open_config)

            req = bh_models.DescribeInstancesRequest()
            # 堡垒机的 instance_id 要求传入数组 (List)
            req.instance_id = [instance_id]

            logger.info(f"   [BH Probe - 请求发送] Endpoint: {open_config.endpoint} | InstanceId: {instance_id}")
            resp = bh_client.describe_instances_with_options(req, util_models.RuntimeOptions())
            body = resp.body.to_map() if hasattr(resp.body, 'to_map') else dict(resp.body)
        except Exception as e:
            raise ValueError(f"API 请求失败: {str(e)}")

        # 🚨 裸数据打印，排错专用
        logger.info(f"\n" + "👁️ " * 25)
        logger.info(f"   [API 原始返回裸数据] - 堡垒机 DescribeInstances")
        for line in json.dumps(body, ensure_ascii=False, indent=4).split('\n'):
            logger.info(f"      {line}")
        logger.info("👁️ " * 25 + "\n")

        instances = body.get('Instances', [])
        if not instances:
            raise ValueError(f"探针返回为空，未找到实例 {instance_id} 的信息")

        target_instance = None
        for inst in instances:
            if inst.get('InstanceId') == instance_id:
                target_instance = inst
                break

        if not target_instance:
            raise ValueError(f"API 返回的数据列表中，未匹配到目标实例 {instance_id}")

        specs = {
            'RegionId': region_id,
            'Bandwidth': 0,
            'Storage': 0
        }

        # 提取核心版本
        plan_code = target_instance.get('PlanCode')
        if not plan_code:
            raise ValueError(f"探针数据中缺失核心计费项 PlanCode")
        specs['PlanCode'] = str(plan_code)

        # 提取资产规模规格
        license_code = target_instance.get('LicenseCode')
        if not license_code:
            raise ValueError(f"探针数据中缺失资产规格项 LicenseCode")
        specs['LicenseCode'] = str(license_code)

        # 提取附加项
        if target_instance.get('BandWidth') is not None:
            specs['Bandwidth'] = int(target_instance.get('BandWidth'))

        if target_instance.get('Storage') is not None:
            specs['Storage'] = int(target_instance.get('Storage'))

        logger.info(f"   [BH Probe] 探针提取成功 -> 待组装参数: {specs}")
        return specs

    # ================== 精准 BSS 询价逻辑 ==================
    @staticmethod
    def query_bastionhost_price_via_bss(
            bss_client: BssOpenApi20171214Client,
            open_config: open_api_models.Config,
            item: Dict[str, str],
            period_unit: str,
            period_quantity: int
    ) -> Tuple[float, float, str, str]:

        instance_id = item.get('资源id', '').strip()
        region_id = item.get('地域', item.get('资源所在地域', 'cn-hangzhou')).strip()
        product_code = item.get('产品代码', 'bastionhost').lower().strip()
        expire_time = item.get('资源到期时间', '未知')

        logger.info(f"\n" + "🔍 " * 25)
        logger.info(f"   [DBAudit Details] 正在处理堡垒机资源明细:")
        logger.info(f"      ├─ 📌 资源 ID      : {instance_id}")
        logger.info(f"      ├─ 🌍 所在地域     : {region_id}")
        logger.info(f"      ├─ 🏷️ 产品代码     : {product_code}")
        logger.info(f"      ├─ ⏳ 目标续费时长 : {period_quantity} {period_unit}")
        logger.info(f"      └─ 📅 当前到期时间 : {expire_time}")
        logger.info("🔍 " * 25 + "\n")

        try:
            # 1. 探针收集数据
            specs = AliyunBastionhostRenewalPriceQuery.fetch_bastionhost_physical_specs(open_config, region_id,
                                                                                        instance_id)

            t_region = specs['RegionId']
            t_plan = specs['PlanCode']
            t_license = specs['LicenseCode']
            t_bw = specs['Bandwidth']
            t_storage = specs['Storage']

            spec_desc = f"版本: {t_plan} | 资产规格: {t_license}"

            # 2. 组装 BSS 模块
            module_list_params = []

            # 模块一：核心版本费 (PlanCode)
            module_list_params.append({
                "Config": f"RegionId:{t_region},PlanCode:{t_plan},LicenseCode:{t_license}",
                "ModuleCode": "PlanCode"
            })

            # 模块二：带宽扩容包 (Bandwidth)
            if t_bw > 0:
                module_list_params.append({
                    "Config": f"RegionId:{t_region},Bandwidth:{t_bw}",
                    "ModuleCode": "Bandwidth"
                })
                spec_desc += f" | 带宽: {t_bw}Mbps"

            # 模块三：存储扩容包 (Storage)
            if t_storage > 0:
                module_list_params.append({
                    "Config": f"RegionId:{t_region},Storage:{t_storage}",
                    "ModuleCode": "Storage"
                })
                spec_desc += f" | 存储: {t_storage}TB"

            def fire_bss_request(modules: list) -> Tuple[bool, dict]:
                module_list_objects = [
                    bss_open_api_20171214_models.GetSubscriptionPriceRequestModuleList(
                        module_code=m['ModuleCode'], config=m['Config']
                    ) for m in modules
                ]
                req = bss_open_api_20171214_models.GetSubscriptionPriceRequest()
                req.subscription_type = 'Subscription'
                req.service_period_unit = period_unit
                req.product_code = product_code
                req.product_type = product_code
                req.order_type = 'Renewal'
                req.instance_id = instance_id
                req.module_list = module_list_objects
                req.region = t_region
                req.service_period_quantity = period_quantity

                resp = bss_client.get_subscription_price_with_options(req, util_models.RuntimeOptions())
                return hasattr(resp.body, 'to_map'), resp.body.to_map() if hasattr(resp.body, 'to_map') else dict(
                    resp.body)

            # 打印 Payload
            logger.info(f"\n" + "🔵 " * 25)
            logger.info(f"   [精准计费 Payload] 提交至 BSS 引擎:")
            for line in json.dumps(module_list_params, ensure_ascii=False, indent=4).split('\n'):
                logger.info(f"      {line}")
            logger.info("🔵 " * 25 + "\n")

            # 3. 发送请求
            _, res_body = fire_bss_request(module_list_params)

            if res_body.get('Success'):
                data = res_body.get('Data', {})
                trade_price = float(data.get('TradePrice', 0.0))
                original_price = float(data.get('OriginalPrice', 0.0))
                if original_price > trade_price:
                    spec_desc += " | 🎁已含折扣"
                return trade_price, original_price, data.get('Currency', 'CNY'), spec_desc

            else:
                msg = res_body.get('Message', 'API 询价失败')
                code = res_body.get('Code', '')
                logger.error(f"\n🛑 [排错日志 - 拦截详情] ID: {instance_id} | 报错: [{code}] {msg}\n")
                return -1.0, -1.0, f"BSS拒绝: [{code}] {msg}", spec_desc

        except Exception as e:
            logger.error(f"   [询价异常] 探针执行失败: {str(e)}")
            return -1.0, -1.0, f"探针崩溃: {str(e)}", ""

    # ================== 主控流程 ==================
    @staticmethod
    def main():
        logger.info("=" * 100)
        logger.info("  🚀 阿里云 Bastionhost (堡垒机) 续费询价工具 (含下月到期时间筛选)")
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

        session_to_section = AliyunBastionhostRenewalPriceQuery.get_session_name_to_section_map()
        duration_map = AliyunBastionhostRenewalPriceQuery.load_duration_mapping()

        instances_by_account = {}
        filtered_count = 0
        total_count = 0

        with open(input_csv_path, 'r', encoding='utf-8-sig') as f:
            for row in csv.DictReader(f):
                total_count += 1
                iid = row.get('资源id', '').strip()
                pcode = row.get('产品代码', '').lower().strip()
                acc = row.get('资源所属账号', '').strip()
                expire_time_raw = row.get('资源到期时间', '').strip()

                # 标准化时间格式，防止出现 '2024/08' 和 '2024-08' 匹配不上的情况
                expire_time_norm = expire_time_raw.replace('/', '-')

                # 产品与账号过滤
                if pcode in ['bastionhost', 'yundun-bastionhost'] or iid.startswith('bastionhost'):
                    if acc:
                        # 📌【新增逻辑】：仅放行以"下个月年月"开头的到期资源
                        if expire_time_norm.startswith(next_month_str):
                            instances_by_account.setdefault(acc, []).append(row)
                            filtered_count += 1

        logger.info(
            f"📊 基础过滤完成：CSV 共扫描 {total_count} 行，筛选出 {filtered_count} 个符合【堡垒机 + 下月到期】条件的实例。")

        output_fields = ['资源id', '资源所属账号', '资源到期时间', '产品代码', '描述', '原价', '折扣', '货币单位',
                         '最终价']
        if not os.path.exists(output_csv_path):
            with open(output_csv_path, 'a', encoding='utf-8-sig', newline='') as f:
                csv.DictWriter(f, fieldnames=output_fields).writeheader()

        for account, items in instances_by_account.items():
            logger.info(f"\n🏁 账号集群: [{account}] | 待处理堡垒机总数: {len(items)}")
            section = session_to_section.get(account)
            if not section: continue

            try:
                credentials = AliyunBastionhostRenewalPriceQuery.get_sts_credentials_by_role(section)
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

                trade, original, curr, desc = AliyunBastionhostRenewalPriceQuery.query_bastionhost_price_via_bss(
                    bss_client, open_config, item, p_unit, p_qty)

                out_row = {'资源id': instance_id, '资源所属账号': account, '资源到期时间': item.get('资源到期时间', ''),
                           '产品代码': item.get('产品代码', 'bastionhost'), '描述': '', '原价': '', '折扣': '',
                           '货币单位': '', '最终价': ''}
                if trade >= 0:
                    out_row.update({'最终价': trade, '原价': original, '货币单位': curr,
                                    '折扣': round(original - trade, 2) if original > trade else 0.0, '描述': desc})
                    logger.info(f"   └─ ✅ 询价成功! ID: {instance_id} | 最终价: {trade}")
                else:
                    out_row['描述'] = f"API受阻: {curr}"
                    logger.error(f"   └─ ❌ API拒绝: ID: {instance_id}")
                processed_rows.append(out_row)

            with open(output_csv_path, 'a', encoding='utf-8-sig', newline='') as f:
                csv.DictWriter(f, fieldnames=output_fields).writerows(processed_rows)

        logger.info(f"\n" + "=" * 100)
        logger.info(f"✅ 执行完毕。结果追加写入：{output_csv_path}")


if __name__ == '__main__':
    AliyunBastionhostRenewalPriceQuery.main()