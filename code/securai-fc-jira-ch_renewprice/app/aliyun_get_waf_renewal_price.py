# -*- coding: utf-8 -*-
"""
阿里云 WAF (Web Application Firewall) 真实续费开销询价工具 (BSS字典精准组装版)
功能：
1. 账单路由：根据 csv 的 ProductType 自动分发 WAF 2.0 / 3.0 原生探针。
2. 深度翻译：【WAF 3.0 专属】将探针查出的复杂 Details 字段，完美翻译为 BSS 计费引擎所需的全套积木参数。
3. 【大小写极客修复】：严格对齐 BSS 字典，将 PackageCode 转换为首字母大写 (Enterprise, Pro)。
4. 【强校验无兜底】：移除 PackageCode 与 ProductType 的默认值，探针失败或规格缺失直接抛出异常。
5. 【时间筛选增强】：自动计算并严格过滤出“下月到期”的资源进行精准询价。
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

# WAF 3.0 SDK
try:
    from alibabacloud_waf_openapi20211001.client import Client as Waf3Client
    from alibabacloud_waf_openapi20211001 import models as waf3_models
except ImportError:
    print("❌ 缺少 WAF 3.0 SDK，请运行: pip install alibabacloud_waf-openapi20211001")
    sys.exit(1)

# WAF 2.0 SDK
try:
    from alibabacloud_waf_openapi20190910.client import Client as Waf2Client
    from alibabacloud_waf_openapi20190910 import models as waf2_models
except ImportError:
    print("❌ 缺少 WAF 2.0 SDK，请运行: pip install alibabacloud_waf-openapi20190910")
    sys.exit(1)

# ===================== 全局配置与路径定义 =====================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.normpath(os.path.join(BASE_DIR, '../../jira/config/aliyun_config.ini'))
DATA_DIR = os.path.normpath(os.path.join(BASE_DIR, '../../jira/data'))
LOG_FILE = os.path.normpath(os.path.join(BASE_DIR, '../../jira/log/waf_renewal_price.log'))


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


class AliyunWafRenewalPriceQuery:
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
        master_ak_id, master_ak_secret = AliyunWafRenewalPriceQuery.get_master_credentials()
        config = configparser.ConfigParser()
        config.read(CONFIG_PATH, encoding='utf-8')
        role_arn = config.get(role_section, 'role_arn')
        raw_session_name = config.get(role_section, 'role_session_name')
        api_safe_session_name = AliyunWafRenewalPriceQuery.sanitize_session_name(raw_session_name)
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

    @staticmethod
    def load_waf_module_overrides() -> Dict[str, Dict[str, str]]:
        """加载手动配置的 WAF 实例增值服务模块（包年包月实例 API 无法查询，需手动维护）"""
        override_csv_path = os.path.normpath(os.path.join(BASE_DIR, '../../jira/config/waf_instance_modules.csv'))
        overrides = {}
        if not os.path.exists(override_csv_path):
            logger.info(f"   [INFO] - 未找到 WAF 实例增值模块配置文件，跳过手动装配。")
            return overrides
        try:
            with open(override_csv_path, 'r', encoding='utf-8-sig') as f:
                reader = csv.DictReader(f)
                for row in reader:
                    instance_id = row.get('instance_id', '').strip()
                    if not instance_id:
                        continue
                    modules = {}
                    for key, value in row.items():
                        if key == 'instance_id':
                            continue
                        if value and value.strip():
                            modules[key.strip()] = value.strip()
                    if modules:
                        overrides[instance_id] = modules
            logger.info(f"   [INFO] - 📋 已加载 {len(overrides)} 个 WAF 实例的手动增值模块配置。")
        except Exception as e:
            logger.error(f"❌ 读取 WAF 增值模块配置失败: {str(e)}")
        return overrides

    # ================== 核心：WAF 底层探针与 BSS 字典映射 ==================
    @staticmethod
    def fetch_waf_physical_specs(open_config: open_api_models.Config, region_id: str, instance_id: str,
                                 product_type: str) -> dict:
        waf_api_region = 'ap-southeast-1' if str(region_id).startswith('ap-') else 'cn-hangzhou'
        open_config.endpoint = f'wafopenapi.{waf_api_region}.aliyuncs.com'

        if not product_type:
            raise ValueError("CSV 数据中缺少 ProductType 字段，无法判断调用 WAF 2.0 还是 3.0 的探针。")

        specs = {
            'Region': waf_api_region,
            'ProductType': product_type,
            'IsWaf3': False
        }

        if product_type in ['waf_v3prepaid_public_cn', 'waf_v3']:
            specs['IsWaf3'] = True
            logger.info(f"   [WAF Probe] ➡️ 调度 WAF 3.0 API 探测底层规格...")
            try:
                waf3_client = Waf3Client(open_config)
                req3 = waf3_models.DescribeInstanceRequest()
                req3.instance_id = instance_id
                req3.region_id = waf_api_region

                resp3 = waf3_client.describe_instance_with_options(req3, util_models.RuntimeOptions())
                body3 = resp3.body.to_map() if hasattr(resp3.body, 'to_map') else dict(resp3.body)

                if not body3:
                    raise ValueError("WAF 3.0 DescribeInstance API 返回体为空。")

                edition = body3.get('Edition', '')
                if not edition:
                    raise ValueError("WAF 3.0 API 返回的数据中不包含 Edition (PackageCode) 信息。")

                # 💡 【核心修复】：WAF 3.0 的 BSS PackageCode 取值为首字母大写规范名
                #   (经 DescribePricingModule 核实：Basic/Pro/Enterprise/Ultimate)。
                #   早期使用 version_3/version_4/version_5 是 WAF 2.0 的编码，对 3.0 无效，
                #   会导致 BSS 报 PRICE.PRICING_PLAN_RESULT_NOT_FOUND。
                edition_lower = edition.lower()
                edition_pkg_map = {
                    'basic': 'Basic',
                    'pro': 'Pro',
                    'enterprise': 'Enterprise',
                    'ultimate': 'Ultimate',
                }
                if edition_lower in edition_pkg_map:
                    specs['PackageCode'] = edition_pkg_map[edition_lower]
                else:
                    raise ValueError(f"WAF 3.0 未知的 Edition 值: [{edition}]，无法映射为 BSS PackageCode。")

                # 💡 【WAF 3.0 增值模块翻译】(经 DescribePricingModule 核实合法模块码)
                #   合法布尔模块: botWeb / botApp / apisec / WafGslb ，取值 True/False(首字母大写)
                #   合法数量模块: LogStorage(3-300) / ExtDomainPackage(0-50) 等
                #   注意：
                #     1) DescribeInstance 的 Details 不返回 LogStorage 容量，日志存储需经
                #        waf_instance_modules.csv 手动装配，探针不擅自塞值；
                #     2) 未开通的布尔模块必须整条省略(不能传 False)，否则 BSS 报 InvalidConfigCode；
                #     3) 仅记录已开通项，装配阶段据此加入 ModuleList。
                details = body3.get('Details', {})

                def _is_on(v):
                    return str(v).lower() == 'true' if v is not None else False

                if details:
                    if _is_on(details.get('BotWeb')):
                        specs['botWeb'] = 'True'
                    if _is_on(details.get('BotApp')):
                        specs['botApp'] = 'True'
                    if _is_on(details.get('ApiSec')):
                        specs['apisec'] = 'True'
                    if _is_on(details.get('Gslb')):
                        specs['WafGslb'] = 'True'
                    # 标记日志服务是否开通，供装配阶段提示(不直接计价)
                    specs['_LogServiceOn'] = _is_on(details.get('LogService'))

                logger.info(f"   [WAF Probe] WAF 3.0 翻译完毕 -> BSS计费指纹: {specs}")
                return specs
            except Exception as e:
                raise ValueError(f"WAF 3.0 探针执行失败: {str(e)}")

        elif product_type in ['waf', 'waf-cas']:
            logger.info(f"   [WAF Probe] ➡️ 调度 WAF 2.0 API 探测底层规格...")
            try:
                waf2_client = Waf2Client(open_config)
                req2 = waf2_models.DescribeInstanceInfoRequest()
                req2.instance_id = instance_id

                resp2 = waf2_client.describe_instance_info_with_options(req2, util_models.RuntimeOptions())
                body2 = resp2.body.to_map() if hasattr(resp2.body, 'to_map') else dict(resp2.body)

                if not body2 or not body2.get('InstanceInfo'):
                    raise ValueError("WAF 2.0 DescribeInstanceInfo API 返回体为空。")

                info = body2.get('InstanceInfo', {})
                version_code = info.get('Version', '')
                if not version_code:
                    raise ValueError("WAF 2.0 API 返回的数据中不包含 Version (PackageCode) 信息。")

                # WAF 2.0 的 version 通常是小写
                specs['PackageCode'] = version_code.lower()

                logger.info(f"   [WAF Probe] WAF 2.0 提取成功 -> BSS计费指纹: {specs}")
                return specs
            except Exception as e:
                raise ValueError(f"WAF 2.0 探针执行失败: {str(e)}")
        else:
            raise ValueError(f"未知的 ProductType: [{product_type}]，系统无法路由对应的 WAF 探针。")

    # ================== 精准 BSS 询价逻辑 ==================
    @staticmethod
    def query_waf_price_via_bss(
            bss_client: BssOpenApi20171214Client,
            open_config: open_api_models.Config,
            item: Dict[str, str],
            period_unit: str,
            period_quantity: int
    ) -> Tuple[float, float, str, str]:

        instance_id = item.get('资源id', '').strip()
        region_id = item.get('地域', item.get('资源所在地域', 'cn-hangzhou')).strip()
        product_code = item.get('产品代码', 'waf').lower().strip()

        # 补全容错逻辑，防止旧版账单未带 ProductType
        product_type = item.get('产品类型', item.get('ProductType', '')).lower().strip()
        if not product_type:
            if product_code == 'waf_v3':
                product_type = 'waf_v3prepaid_public_cn'
            elif product_code == 'waf':
                product_type = 'waf'

        try:
            specs = AliyunWafRenewalPriceQuery.fetch_waf_physical_specs(open_config, region_id, instance_id,
                                                                        product_type)

            target_region = specs['Region']
            target_pkg_code = specs['PackageCode']
            target_prod_type = specs['ProductType']

            # 初始化基础模块（PackageCode 为必填模块，Config 格式: PackageCode:version_X,Region:xxx）
            module_list_params = [
                {"Config": f"PackageCode:{target_pkg_code},Region:{target_region}", "ModuleCode": "PackageCode"}
            ]

            spec_desc = f"架构: {target_prod_type} | 版本: {target_pkg_code}"

            # 💡 【核心：WAF 增值模块装配】
            # 优先使用手动配置（包年包月实例 API 无法查询增值服务），其次使用 API 探针结果
            manual_modules = AliyunWafRenewalPriceQuery.load_waf_module_overrides().get(instance_id, {})
            if manual_modules:
                logger.info(f"   [手动装配] 实例 {instance_id} 使用配置文件指定的增值模块: {manual_modules}")
                for mod_code, mod_val in manual_modules.items():
                    module_list_params.append({"Config": f"{mod_code}:{mod_val}", "ModuleCode": mod_code})
                    spec_desc += f" | {mod_code}: {mod_val}"
            elif specs.get('IsWaf3'):
                # WAF 3.0 增值模块装配(经 DescribePricingModule 核实合法码)
                #   布尔模块: botWeb / botApp / apisec / WafGslb ，取值 True/False
                #   ⚠️ 未开通的布尔模块必须整条省略，不能传 False，否则 BSS 报 InvalidConfigCode。
                for bss_code in ['botWeb', 'botApp', 'apisec', 'WafGslb', 'ExtDomainPackage']:
                    if bss_code not in specs:
                        continue
                    val = specs[bss_code]
                    if bss_code == 'ExtDomainPackage':
                        # 数量型模块，>0 才装配
                        try:
                            if int(val) <= 0:
                                continue
                        except (ValueError, TypeError):
                            continue
                    else:
                        # 布尔型增值模块，仅 True 才装配
                        if str(val) != 'True':
                            continue
                    module_list_params.append({"Config": f"{bss_code}:{val}", "ModuleCode": bss_code})
                    spec_desc += f" | {bss_code}: {val}"
                # 日志服务已开通但 API 不返回 LogStorage 容量 → 提示需手动配置，避免静默少计价
                if specs.get('_LogServiceOn') and 'LogStorage' not in manual_modules:
                    logger.warning(
                        f"   [提示] 实例 {instance_id} 已开通日志服务，但 DescribeInstance 不返回 LogStorage 容量，"
                        f"本次询价未含日志存储费用。如需精确计价，请在 waf_instance_modules.csv 补充该实例的 LogStorage。")
                    spec_desc += " | [未含LogStorage-需手动配置]"

            module_list_objects = [
                bss_open_api_20171214_models.GetSubscriptionPriceRequestModuleList(
                    module_code=m['ModuleCode'], config=m['Config']
                ) for m in module_list_params
            ]

            request = bss_open_api_20171214_models.GetSubscriptionPriceRequest()
            request.subscription_type = 'Subscription'
            request.service_period_unit = period_unit
            request.product_code = product_code
            request.product_type = target_prod_type
            request.order_type = 'Renewal'
            request.instance_id = instance_id
            request.module_list = module_list_objects
            request.region = target_region
            request.service_period_quantity = period_quantity

            # 打印最终发给 BSS 的 Payload
            logger.info(f"\n" + "🔵 " * 25)
            logger.info(f"   [精准计费 Payload] 提交至 BSS 引擎:")
            logger.info(f"      ProductCode : {product_code}")
            logger.info(f"      ProductType : {target_prod_type}")
            for line in json.dumps(module_list_params, ensure_ascii=False, indent=4).split('\n'):
                logger.info(f"      {line}")
            logger.info("🔵 " * 25 + "\n")

            response = bss_client.get_subscription_price_with_options(request, util_models.RuntimeOptions())
            res_body = response.body.to_map() if hasattr(response.body, 'to_map') else dict(response.body)

            if res_body.get('Success'):
                data = res_body.get('Data', {})
                trade_price = float(data.get('TradePrice', 0.0))
                original_price = float(data.get('OriginalPrice', 0.0))

                if original_price > trade_price:
                    spec_desc += " | 🎁已含系统折扣"

                return trade_price, original_price, data.get('Currency', 'CNY'), spec_desc
            else:
                msg = res_body.get('Message', 'API 询价失败')
                code = res_body.get('Code', '')

                logger.error(f"\n🛑 [排错日志 - 拦截详情] ID: {instance_id} | 报错: [{code}] {msg}\n")
                return -1.0, -1.0, f"BSS拒绝: [{code}] {msg}", spec_desc

        except Exception as e:
            logger.error(f"   [询价异常] 探针执行失败: {str(e)}")
            return -1.0, -1.0, f"探针崩溃: {str(e)}", ""

    @staticmethod
    def main():
        logger.info("=" * 100)
        logger.info("  🚀 阿里云 WAF (Web Application Firewall) 续费询价工具 (含下月到期时间筛选)")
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

        session_to_section = AliyunWafRenewalPriceQuery.get_session_name_to_section_map()
        duration_map = AliyunWafRenewalPriceQuery.load_duration_mapping()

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

                if pcode in ['waf', 'waf-cas', 'waf_v3'] or iid.startswith('waf-') or iid.startswith('waf_'):
                    if acc:
                        # 📌【新增逻辑】：仅放行以"下个月年月"开头的到期资源
                        if expire_time_norm.startswith(next_month_str):
                            instances_by_account.setdefault(acc, []).append(row)
                            filtered_count += 1

        logger.info(
            f"📊 基础过滤完成：CSV 共扫描 {total_count} 行，筛选出 {filtered_count} 个符合【WAF(Web应用防火墙) + 下月到期】条件的实例。")

        output_fields = ['资源id', '资源所属账号', '资源到期时间', '产品代码', '描述', '原价', '折扣', '货币单位',
                         '最终价']
        if not os.path.exists(output_csv_path):
            with open(output_csv_path, 'a', encoding='utf-8-sig', newline='') as f:
                csv.DictWriter(f, fieldnames=output_fields).writeheader()

        for account, items in instances_by_account.items():
            logger.info(f"\n🏁 账号集群: [{account}] | 待处理 WAF 实例总数: {len(items)}")
            section = session_to_section.get(account)
            if not section: continue

            try:
                credentials = AliyunWafRenewalPriceQuery.get_sts_credentials_by_role(section)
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

                trade, original, curr, desc = AliyunWafRenewalPriceQuery.query_waf_price_via_bss(bss_client,
                                                                                                 open_config, item,
                                                                                                 p_unit, p_qty)

                out_row = {'资源id': instance_id, '资源所属账号': account, '资源到期时间': item.get('资源到期时间', ''),
                           '产品代码': item.get('产品代码', 'waf'), '描述': '', '原价': '', '折扣': '', '货币单位': '',
                           '最终价': ''}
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
    AliyunWafRenewalPriceQuery.main()