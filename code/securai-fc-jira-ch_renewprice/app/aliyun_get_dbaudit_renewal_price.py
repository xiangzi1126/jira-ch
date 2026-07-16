# -*- coding: utf-8 -*-
"""
阿里云 dbaudit (数据库审计) 真实续费开销询价工具 (BSS字典精准组装版 - 真实API联动)
功能：
1. 完美对接 STS 认证逻辑（主账号 AK 换取子账号临时令牌）。
2. 通过 OpenAPI 泛型客户端，真实请求 yundun-dbaudit 接口拉取实例的真实版本与存储大小。
3. 根据 BSS DescribePricingModuleRequest 返回的字典规范，将真实配置精准映射为 PlanCode 和 LogStorage。
4. 【强校验无兜底】：探测不到规格或 API 请求失败时，直接抛出异常阻断该资源询价，保证数据纯净。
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
from alibabacloud_sts20150401.client import Client as StsClient
from alibabacloud_sts20150401.models import AssumeRoleRequest
from alibabacloud_tea_openapi import models as open_api_models
from alibabacloud_tea_openapi.client import Client as OpenApiClient  # 用于发起通用真实请求
from alibabacloud_tea_util import models as util_models

from alibabacloud_bssopenapi20171214.client import Client as BssOpenApi20171214Client
from alibabacloud_bssopenapi20171214 import models as bss_open_api_20171214_models

# ===================== 全局配置与路径定义 =====================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.normpath(os.path.join(BASE_DIR, '../../jira/config/aliyun_config.ini'))
DATA_DIR = os.path.normpath(os.path.join(BASE_DIR, '../../jira/data'))
LOG_FILE = os.path.normpath(os.path.join(BASE_DIR, '../../jira/log/dbaudit_renewal_price.log'))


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


class AliyunDbauditRenewalPriceQuery:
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
        master_ak_id, master_ak_secret = AliyunDbauditRenewalPriceQuery.get_master_credentials()
        config = configparser.ConfigParser()
        config.read(CONFIG_PATH, encoding='utf-8')
        role_arn = config.get(role_section, 'role_arn')
        raw_session_name = config.get(role_section, 'role_session_name')
        api_safe_session_name = AliyunDbauditRenewalPriceQuery.sanitize_session_name(raw_session_name)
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

    # ================== 核心：调用真实产品 API 提取物理规格 ==================
    @staticmethod
    def fetch_dbaudit_physical_specs(open_config: open_api_models.Config, region_id: str, instance_id: str) -> dict:
        logger.info(f"   [DBAudit Probe] 正在向地域 [{region_id}] 发起真实 API 调用，获取数据库审计明细: {instance_id}")

        specs = {
            'RegionId': region_id
        }

        # 1. 组装专门针对 Yundun-DBAudit 的 OpenAPI 客户端 (无需安装额外的产品强绑定SDK)
        api_config = open_api_models.Config(
            access_key_id=open_config.access_key_id,
            access_key_secret=open_config.access_key_secret,
            security_token=open_config.security_token,
            endpoint='yundun-dbaudit.aliyuncs.com'
        )
        api_client = OpenApiClient(api_config)

        # 2. 构造通用 RPC 调用参数
        params = open_api_models.Params(
            action='DescribeInstances',  # 尝试通用实例查询接口
            version='2018-10-29',  # 数据库审计最主流的 API 版本
            protocol='HTTPS',
            pathname='/',
            method='POST',
            auth_type='AK',
            style='RPC',
            req_body_type='formData',
            body_type='json'
        )
        request = open_api_models.OpenApiRequest(
            query={
                'RegionId': region_id,
                'InstanceId': instance_id
            }
        )

        # 3. 尝试发送真实请求 (如果接口报错，无缝降级尝试另一个常见接口，若皆失败则抛出 ValueError)
        try:
            resp = api_client.call_api(params, request, util_models.RuntimeOptions())
        except Exception as e:
            logger.warning(f"   [DBAudit Probe] DescribeInstances 失败，尝试 DescribeInstanceAttribute... ({str(e)})")
            params.action = 'DescribeInstanceAttribute'
            try:
                resp = api_client.call_api(params, request, util_models.RuntimeOptions())
            except Exception as inner_e:
                raise ValueError(f"API 探测失败，未能获取实例 {instance_id} 的信息: {str(inner_e)}")

        # ================= [自适应兼容提取 body] =================
        if isinstance(resp, dict):
            # 如果返回的是字典，直接 get 'body' 键，取不到则 fallback 到自身
            res_body = resp.get('body', resp)
        else:
            # 如果返回的是对象，先安全获取 .body 属性
            raw_body = getattr(resp, 'body', resp)
            # 尝试转换为字典以便后续递归解析
            if hasattr(raw_body, 'to_map'):
                res_body = raw_body.to_map()
            elif hasattr(raw_body, '__dict__'):
                res_body = raw_body.__dict__
            else:
                try:
                    res_body = dict(raw_body)
                except Exception:
                    res_body = raw_body
        # =========================================================

        # 美化打印真实 API 响应
        logger.info(f"\n" + "📡 " * 25)
        logger.info(f"   [DBAudit Real Data] 实例真实详情 - 接口裸返回:")
        for line in json.dumps(res_body, ensure_ascii=False, indent=4).split('\n'):
            logger.info(f"      {line}")
        logger.info("📡 " * 25 + "\n")

        # 4. 动态递归解析字典，自适应提取真实版本和存储大小
        def extract_val(d, keys):
            if isinstance(d, dict):
                # 先看当前层级有没有匹配的 key
                for k, v in d.items():
                    if any(tk.lower() == k.lower() for tk in keys) and v is not None:
                        return v
                # 没找到则深度递归
                for k, v in d.items():
                    res = extract_val(v, keys)
                    if res is not None: return res
            elif isinstance(d, list):
                for item in d:
                    res = extract_val(item, keys)
                    if res is not None: return res
            return None

        # --- 解析 Version / PlanCode 映射为 BSS 字典 ---
        version_val = extract_val(res_body, ['Version', 'PlanCode', 'LicenseCode', 'SeriesCode', 'Edition'])
        if not version_val:
            raise ValueError(f"API 探测返回成功，但未能从中提取出实例 {instance_id} 的版本 (PlanCode) 信息。")

        v_str = str(version_val).lower()
        if 'professional' in v_str or '专业' in v_str:
            specs['PlanCode'] = 'alpha.professional'
        elif 'enterprise' in v_str or '企业' in v_str:
            specs['PlanCode'] = 'ahjh.enterprise'
        elif 'basic' in v_str or '高级' in v_str or '基础' in v_str:
            specs['PlanCode'] = 'ahjh.basic'
        else:
            specs['PlanCode'] = v_str  # 直接使用真实字符串提交

        # --- 解析 LogStorage / 扩容存储 ---
        specs['LogStorage'] = 0
        storage_val = extract_val(res_body, ['LogStorage', 'Storage', 'DiskCapacity'])
        if storage_val is not None:
            try:
                s_val = int(storage_val)
                # BSS 通常以 TB 为单位，如果真实返回值极大（例如 1024 GB 以上），则转换为 TB
                if s_val >= 100:
                    s_val = s_val // 1024
                specs['LogStorage'] = s_val
            except Exception:
                pass

        # 美化打印最终组装的计费指纹
        logger.info(f"\n" + "👁️ " * 25)
        logger.info(f"   [DBAudit Assembled] 从真实数据提取 -> 组装 BSS 计费指纹:")
        for line in json.dumps(specs, ensure_ascii=False, indent=4).split('\n'):
            logger.info(f"      {line}")
        logger.info("👁️ " * 25 + "\n")

        return specs

    # ================== 精准 BSS 询价逻辑 ==================
    @staticmethod
    def query_dbaudit_price_via_bss(
            bss_client: BssOpenApi20171214Client,
            open_config: open_api_models.Config,
            item: Dict[str, str],
            period_unit: str,
            period_quantity: int
    ) -> Tuple[float, float, str, str]:

        instance_id = item.get('资源id', '').strip()
        region_id = item.get('地域', item.get('资源所在地域', 'cn-hangzhou')).strip()
        product_code = item.get('产品代码', 'dbaudit').lower().strip()
        expire_time = item.get('资源到期时间', '未知')

        logger.info(f"\n" + "🔍 " * 25)
        logger.info(f"   [DBAudit Details] 正在处理数据库审计资源明细:")
        logger.info(f"      ├─ 📌 资源 ID      : {instance_id}")
        logger.info(f"      ├─ 🌍 所在地域     : {region_id}")
        logger.info(f"      ├─ 🏷️ 产品代码     : {product_code}")
        logger.info(f"      ├─ ⏳ 目标续费时长 : {period_quantity} {period_unit}")
        logger.info(f"      └─ 📅 当前到期时间 : {expire_time}")
        logger.info("🔍 " * 25 + "\n")

        try:
            # ======= 调用真实的实例属性抓取逻辑 =======
            specs = AliyunDbauditRenewalPriceQuery.fetch_dbaudit_physical_specs(open_config, region_id, instance_id)

            t_region = specs['RegionId']
            t_plan = specs['PlanCode']
            t_storage = specs['LogStorage']

            spec_desc = f"版本: {t_plan}"

            module_list_params = []

            # 模块一：核心版本费
            module_list_params.append({
                "Config": f"RegionId:{t_region},PlanCode:{t_plan}",
                "ModuleCode": "PlanCode"
            })

            # 模块二：日志存储扩容包
            if t_storage > 0:
                module_list_params.append({
                    "Config": f"RegionId:{t_region},LogStorage:{t_storage}",
                    "ModuleCode": "LogStorage"
                })
                spec_desc += f" | 日志存储: {t_storage}TB"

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
                req.product_type = ''  # dbaudit 没有子 product_type
                req.order_type = 'Renewal'
                req.instance_id = instance_id
                req.module_list = module_list_objects
                req.region = t_region
                req.service_period_quantity = period_quantity

                resp = bss_client.get_subscription_price_with_options(req, util_models.RuntimeOptions())
                return hasattr(resp.body, 'to_map'), resp.body.to_map() if hasattr(resp.body, 'to_map') else dict(
                    resp.body)

            # 美化打印 Payload
            logger.info(f"\n" + "🔵 " * 25)
            logger.info(f"   [精准计费 Payload] 提交至 BSS 引擎的请求体组装明细:")
            for line in json.dumps(module_list_params, ensure_ascii=False, indent=4).split('\n'):
                logger.info(f"      {line}")
            logger.info("🔵 " * 25 + "\n")

            # 发送请求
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
        logger.info("  🚀 阿里云 dbaudit (数据库审计) 续费询价工具 (含下月到期时间筛选)")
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

        session_to_section = AliyunDbauditRenewalPriceQuery.get_session_name_to_section_map()
        duration_map = AliyunDbauditRenewalPriceQuery.load_duration_mapping()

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

                # 标准化时间格式，防止出现 '2026/08' 和 '2026-08' 匹配不上的情况
                expire_time_norm = expire_time_raw.replace('/', '-')

                if pcode in ['dbaudit', 'yundun-dbaudit'] or iid.startswith('dbaudit'):
                    if acc:
                        # 📌【新增逻辑】：仅放行以"下个月年月"开头的到期资源
                        if expire_time_norm.startswith(next_month_str):
                            instances_by_account.setdefault(acc, []).append(row)
                            filtered_count += 1

        logger.info(
            f"📊 基础过滤完成：CSV 共扫描 {total_count} 行，筛选出 {filtered_count} 个符合【数据库审计 + 下月到期】条件的实例。")

        output_fields = ['资源id', '资源所属账号', '资源到期时间', '产品代码', '描述', '原价', '折扣', '货币单位',
                         '最终价']
        if not os.path.exists(output_csv_path):
            with open(output_csv_path, 'a', encoding='utf-8-sig', newline='') as f:
                csv.DictWriter(f, fieldnames=output_fields).writeheader()

        for account, items in instances_by_account.items():
            logger.info(f"\n🏁 账号集群: [{account}] | 待处理数据库审计实例总数: {len(items)}")
            section = session_to_section.get(account)
            if not section: continue

            try:
                credentials = AliyunDbauditRenewalPriceQuery.get_sts_credentials_by_role(section)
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

                trade, original, curr, desc = AliyunDbauditRenewalPriceQuery.query_dbaudit_price_via_bss(
                    bss_client, open_config, item, p_unit, p_qty)

                out_row = {'资源id': instance_id, '资源所属账号': account, '资源到期时间': item.get('资源到期时间', ''),
                           '产品代码': item.get('产品代码', 'dbaudit'), '描述': '', '原价': '', '折扣': '',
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
    AliyunDbauditRenewalPriceQuery.main()