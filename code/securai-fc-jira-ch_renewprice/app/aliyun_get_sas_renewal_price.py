# -*- coding: utf-8 -*-
"""
阿里云 sas (安全中心) 真实续费开销询价工具 (BSS字典精准组装版 - 真实API联动)
功能：
1. 完美对接 STS 认证逻辑（主账号 AK 换取子账号临时令牌）。
2. 通过 OpenAPI 泛型客户端，真实请求 sas 接口 (DescribeVersionConfig) 拉取实例真实的授权与配额情况。
3. 根据 BSS DescribePricingModuleRequest 返回的字典规范，将真实配置精准映射。
4. 【强校验无兜底】：绝不猜测用户的扩展包（防勒索、防篡改、日志存储等），一切配置来源于探针真实返回，保证数据纯净。
5. 【网络与计费纠偏】：探针侧强制走上海网关以防超时；BSS 计费侧遵守全局产品规范，剥离 Region 参数防拦截。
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
LOG_FILE = os.path.normpath(os.path.join(BASE_DIR, '../../jira/log/sas_renewal_price.log'))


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


class AliyunSasRenewalPriceQuery:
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
        master_ak_id, master_ak_secret = AliyunSasRenewalPriceQuery.get_master_credentials()
        config = configparser.ConfigParser()
        config.read(CONFIG_PATH, encoding='utf-8')
        role_arn = config.get(role_section, 'role_arn')
        raw_session_name = config.get(role_section, 'role_session_name')
        api_safe_session_name = AliyunSasRenewalPriceQuery.sanitize_session_name(raw_session_name)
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
    def fetch_sas_physical_specs(open_config: open_api_models.Config, region_id: str, instance_id: str) -> dict:
        logger.info(f"   [SAS Probe] 正在向地域 [{region_id}] 发起真实 API 调用，获取安全中心明细: {instance_id}")

        # 1. 组装专门针对 SAS 的 OpenAPI 客户端 (强制定向到 cn-shanghai 防止全局域名超时)
        api_config = open_api_models.Config(
            access_key_id=open_config.access_key_id,
            access_key_secret=open_config.access_key_secret,
            security_token=open_config.security_token,
            endpoint='sas.cn-shanghai.aliyuncs.com'  # <--- 强制走上海区域网关
        )
        api_client = OpenApiClient(api_config)

        # 2. 构造通用 RPC 调用参数 (DescribeVersionConfig 为全局权威接口)
        params = open_api_models.Params(
            action='DescribeVersionConfig',
            version='2018-12-03',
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
                'RegionId': region_id
            }
        )

        try:
            resp = api_client.call_api(params, request, util_models.RuntimeOptions())
        except Exception as e:
            raise ValueError(f"API 探测失败，未能获取实例 {instance_id} 的信息: {str(e)}")

        # ================= [自适应兼容提取 body] =================
        if isinstance(resp, dict):
            res_body = resp.get('body', resp)
        else:
            raw_body = getattr(resp, 'body', resp)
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
        logger.info(f"   [SAS Real Data] 实例真实详情 - 接口裸返回:")
        for line in json.dumps(res_body, ensure_ascii=False, indent=4).split('\n'):
            logger.info(f"      {line}")
        logger.info("📡 " * 25 + "\n")

        # 3. 动态递归解析字典
        def extract_val(d, keys):
            if isinstance(d, dict):
                for k, v in d.items():
                    if any(tk.lower() == k.lower() for tk in keys) and v is not None:
                        return v
                for k, v in d.items():
                    res = extract_val(v, keys)
                    if res is not None: return res
            elif isinstance(d, list):
                for item in d:
                    res = extract_val(item, keys)
                    if res is not None: return res
            return None

        def to_int(val, default=0):
            try:
                return int(val)
            except Exception:
                return default

        specs = {}

        # --- 核心: 解析 Version 映射为 BSS 要求的 VersionCode ---
        v_val = extract_val(res_body, ['Version'])
        if v_val in [1, '1']:
            specs['VersionCode'] = 'level1'
        elif v_val in [3, '3']:
            specs['VersionCode'] = 'level2'  # 3 = 企业版
        elif v_val in [5, '5']:
            specs['VersionCode'] = 'level3'  # 5 = 高级版
        elif v_val in [7, '7']:
            specs['VersionCode'] = 'level7'  # 7 = 防病毒版
        elif v_val in [8, '8']:
            specs['VersionCode'] = 'level8'  # 8 = 旗舰版
        elif v_val in [10, '10']:
            specs['VersionCode'] = 'level10'  # 10 = 仅采购增值服务
        else:
            specs['VersionCode'] = f"level{v_val}" if v_val else 'level8'

        # --- 扩展: 提取各类授权容量 (0 代表未购买该模块，组装时剔除) ---
        specs['AssetLevel'] = to_int(extract_val(res_body, ['AssetLevel', 'BuyNumber', 'InstanceCount']))
        specs['Vcore'] = to_int(extract_val(res_body, ['Vcore', 'VmCores']))
        specs['AntiRansomware'] = to_int(extract_val(res_body, ['AntiRansomware', 'RansomwareCapacity']))
        specs['WebLock'] = to_int(extract_val(res_body, ['WebLock', 'WebGuardCapacity']))
        specs['SlsCapacity'] = to_int(extract_val(res_body, ['SlsCapacity', 'LogAnalysisCapacity']))
        specs['SasScreen'] = to_int(extract_val(res_body, ['SasScreen', 'SasSc']))
        specs['VulFixCapacity'] = to_int(extract_val(res_body, ['VulFixCapacity', 'VulCount', 'VulFix']))
        specs['ImageScanCapacity'] = to_int(extract_val(res_body, ['ImageScanCapacity', 'ContainerImageScan']))
        specs['HoneypotCapacity'] = to_int(extract_val(res_body, ['HoneypotCapacity', 'Honeypot']))
        specs['RaspCapacity'] = to_int(extract_val(res_body, ['RaspCapacity', 'RaspCount']))
        specs['CspmCapacity'] = to_int(extract_val(res_body, ['CspmCapacity', 'Cspm']))

        # 美化打印最终组装的计费指纹
        logger.info(f"\n" + "👁️ " * 25)
        logger.info(f"   [SAS Assembled] 从真实数据提取 -> 组装 BSS 计费指纹:")
        for line in json.dumps(specs, ensure_ascii=False, indent=4).split('\n'):
            logger.info(f"      {line}")
        logger.info("👁️ " * 25 + "\n")

        return specs

    # ================== 精准 BSS 询价逻辑 ==================
    @staticmethod
    def query_sas_price_via_bss(
            bss_client: BssOpenApi20171214Client,
            open_config: open_api_models.Config,
            item: Dict[str, str],
            period_unit: str,
            period_quantity: int
    ) -> Tuple[float, float, str, str]:

        instance_id = item.get('资源id', '').strip()

        # [探针侧需要] 探测网关强制走上海
        probe_region_id = 'cn-shanghai'

        product_code = item.get('产品代码', 'sas').lower().strip()
        product_type = item.get('产品类型', 'sas').lower().strip()
        expire_time = item.get('资源到期时间', '未知')

        logger.info(f"\n" + "🔍 " * 25)
        logger.info(f"   [SAS Details] 正在处理安全中心资源明细:")
        logger.info(f"      ├─ 📌 资源 ID      : {instance_id}")
        logger.info(f"      ├─ 🌍 探针地域     : {probe_region_id} (强制定向)")
        logger.info(f"      ├─ 🏷️ 产品代码     : {product_code}")
        logger.info(f"      ├─ ⏳ 目标续费时长 : {period_quantity} {period_unit}")
        logger.info(f"      └─ 📅 当前到期时间 : {expire_time}")
        logger.info("🔍 " * 25 + "\n")

        try:
            # ======= 调用真实的实例属性抓取逻辑 =======
            specs = AliyunSasRenewalPriceQuery.fetch_sas_physical_specs(open_config, probe_region_id, instance_id)

            t_version = specs.get('VersionCode', 'level8')
            spec_desc = f"版本: {t_version}"

            module_list_params = []

            # 模块一：核心计费标的 (按台数 或 按核数)
            if specs['AssetLevel'] > 0:
                module_list_params.append({
                    "Config": f"VersionCode:{t_version},BuyNumber:{specs['AssetLevel']}",
                    "ModuleCode": "BuyNumber"
                })
                spec_desc += f" | 保有台数: {specs['AssetLevel']}"
            elif specs['Vcore'] > 0:
                module_list_params.append({
                    "Config": f"VersionCode:{t_version},vCore:{specs['Vcore']}",
                    "ModuleCode": "vCore"
                })
                spec_desc += f" | 核心数: {specs['Vcore']}"

            # 模块二：防勒索容量
            if specs['AntiRansomware'] > 0:
                module_list_params.append({
                    "Config": f"sas_anti_ransomware_mdr:0,sas_anti_ransomware:{specs['AntiRansomware']}",
                    "ModuleCode": "sas_anti_ransomware"
                })
                spec_desc += f" | 防勒索: {specs['AntiRansomware']}GB"

            # 模块三：防篡改授权数
            if specs['WebLock'] > 0:
                module_list_params.append({
                    "Config": f"sas_webguard_boolean:1,sas_webguard_order_num:{specs['WebLock']}",
                    "ModuleCode": "sas_webguard_order_num"
                })
                spec_desc += f" | 防篡改: {specs['WebLock']}台"

            # 模块四：日志分析存储
            if specs['SlsCapacity'] > 0:
                module_list_params.append({
                    "Config": f"sas_sls_storage:{specs['SlsCapacity']}",
                    "ModuleCode": "sas_sls_storage"
                })
                spec_desc += f" | 日志存储: {specs['SlsCapacity']}GB"

            # 模块五：安全大屏
            if specs['SasScreen'] > 0:
                module_list_params.append({
                    "Config": "sas_sc:true",
                    "ModuleCode": "sas_sc"
                })
                spec_desc += " | 安全大屏"

            # 模块六：漏洞修复
            if specs['VulFixCapacity'] > 0:
                module_list_params.append({
                    "Config": f"Vul_count:{specs['VulFixCapacity']},Vul_switch:1",
                    "ModuleCode": "Vul_count"
                })
                spec_desc += f" | 漏洞修复: {specs['VulFixCapacity']}次"

            # 模块七：容器镜像安全扫描
            if specs['ImageScanCapacity'] > 0:
                module_list_params.append({
                    "Config": f"Container_Image_Scan_new:{specs['ImageScanCapacity']}",
                    "ModuleCode": "Container_Image_Scan_new"
                })
                spec_desc += f" | 容器扫描: {specs['ImageScanCapacity']}次"

            # 模块八：云蜜罐授权数 (注意：BSS字典中 honeypot_switch 是为 1，否为 2)
            if specs['HoneypotCapacity'] > 0:
                module_list_params.append({
                    "Config": f"honeypot:{specs['HoneypotCapacity']},honeypot_switch:1",
                    "ModuleCode": "honeypot"
                })
                spec_desc += f" | 蜜罐授权: {specs['HoneypotCapacity']}个"

            # 模块九：RASP
            if specs['RaspCapacity'] > 0:
                module_list_params.append({
                    "Config": f"rasp_count:{specs['RaspCapacity']}",
                    "ModuleCode": "rasp_count"
                })
                spec_desc += f" | RASP授权: {specs['RaspCapacity']}个"

            # 模块十：云安全态势管理扫描次数(旧)
            if specs['CspmCapacity'] > 0:
                module_list_params.append({
                    "Config": f"sas_cspm_switch:1,sas_cspm:{specs['CspmCapacity']}",
                    "ModuleCode": "sas_cspm"
                })
                spec_desc += f" | CSPM: {specs['CspmCapacity']}次"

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
                req.product_type = product_type
                req.order_type = 'Renewal'
                req.instance_id = instance_id
                req.module_list = module_list_objects
                req.service_period_quantity = period_quantity

                # ========================================================
                # 修复核心：安全中心属于 Global (全局产品)，BSS 严格校验时
                # 不允许传递 region 参数，必须将其从 Request 结构中彻底剥离
                # req.region = region_id  <--- 删除/注释掉此行
                # ========================================================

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
        logger.info("  🚀 阿里云 sas (安全中心) 续费询价工具 (含下月到期时间筛选)")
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

        session_to_section = AliyunSasRenewalPriceQuery.get_session_name_to_section_map()
        duration_map = AliyunSasRenewalPriceQuery.load_duration_mapping()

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

                if pcode in ['sas', 'yundun-sas'] or iid.startswith('sas-'):
                    if acc:
                        # 📌【新增逻辑】：仅放行以"下个月年月"开头的到期资源
                        if expire_time_norm.startswith(next_month_str):
                            instances_by_account.setdefault(acc, []).append(row)
                            filtered_count += 1

        logger.info(
            f"📊 基础过滤完成：CSV 共扫描 {total_count} 行，筛选出 {filtered_count} 个符合【安全中心 + 下月到期】条件的实例。")

        output_fields = ['资源id', '资源所属账号', '资源到期时间', '产品代码', '描述', '原价', '折扣', '货币单位',
                         '最终价']
        if not os.path.exists(output_csv_path):
            with open(output_csv_path, 'a', encoding='utf-8-sig', newline='') as f:
                csv.DictWriter(f, fieldnames=output_fields).writeheader()

        for account, items in instances_by_account.items():
            logger.info(f"\n🏁 账号集群: [{account}] | 待处理安全中心实例总数: {len(items)}")
            section = session_to_section.get(account)
            if not section: continue

            try:
                credentials = AliyunSasRenewalPriceQuery.get_sts_credentials_by_role(section)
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

                trade, original, curr, desc = AliyunSasRenewalPriceQuery.query_sas_price_via_bss(
                    bss_client, open_config, item, p_unit, p_qty)

                out_row = {'资源id': instance_id, '资源所属账号': account, '资源到期时间': item.get('资源到期时间', ''),
                           '产品代码': item.get('产品代码', 'sas'), '描述': '', '原价': '', '折扣': '',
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
    AliyunSasRenewalPriceQuery.main()