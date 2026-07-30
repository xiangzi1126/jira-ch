import requests
from requests.auth import HTTPBasicAuth
import json
import configparser
import os
import csv
from datetime import datetime
import logging
import pandas as pd
# 导入附件上传函数
from jira_upload_attachment import upload_jira_attachment


def init_logger():
    """初始化日志配置，保存到 ../../jira/log/upstat_confirm_balance.log"""
    current_dir = os.path.dirname(os.path.abspath(__file__))
    log_dir = os.path.join(current_dir, '../../jira/log')
    log_dir = os.path.normpath(log_dir)
    os.makedirs(log_dir, exist_ok=True)

    log_file = os.path.join(log_dir, 'upstat_confirm_balance.log')

    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[
            logging.FileHandler(log_file, encoding='utf-8'),
            logging.StreamHandler()
        ]
    )
    return logging.getLogger(__name__)


def clean_amount_to_string(value):
    """
    将金额转为带有千分位、保留两位小数的字符串
    例如输出 -> "0.00", "47,741.13"
    """
    if pd.isna(value) or value is None or value == "":
        return "0.00"

    try:
        if isinstance(value, (int, float)):
            return "{:,.2f}".format(value)

        if isinstance(value, str):
            val = value.replace(',', '').strip()
            if val == "":
                return "0.00"
            return "{:,.2f}".format(float(val))
    except (ValueError, TypeError):
        return "0.00"

    return "0.00"


def parse_amount(value):
    """将金额字符串（可能带千分位）解析为浮点数，解析失败返回 0.0"""
    if value is None or value == "":
        return 0.0
    try:
        return float(str(value).replace(',', '').strip())
    except (ValueError, TypeError):
        return 0.0


def clean_query_time(original_time):
    """严格参照要求处理时间格式"""
    if pd.isna(original_time) or original_time is None:
        return None

    original_time = str(original_time).strip()
    if original_time == "":
        return None

    if 'T' in original_time and '+' in original_time:
        return original_time

    try:
        return datetime.strptime(original_time, '%Y-%m-%d %H:%M:%S').strftime('%Y-%m-%dT%H:%M:%S.000+0800')
    except ValueError:
        try:
            return datetime.strptime(original_time, '%Y-%m-%d %H:%M').strftime('%Y-%m-%dT%H:%M:%S.000+0800')
        except ValueError:
            return original_time


def batch_update_confirm_balance_status():
    logger = init_logger()
    current_dir = os.path.dirname(os.path.abspath(__file__))

    logger.info("=" * 60)
    logger.info(f"开始执行 Jira 确认余额工单状态更新（时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}）")
    logger.info("=" * 60)

    # 1. 读取Jira配置文件
    config_path = os.path.join(current_dir, '../../jira/config/jira_config.ini')
    config_path = os.path.normpath(config_path)
    if not os.path.exists(config_path):
        logger.error(f"配置文件不存在 - {config_path}")
        return

    config = configparser.ConfigParser()
    config.read(config_path, encoding='utf-8')
    logger.info(f"已加载配置文件：{config_path}")

    try:
        jira_domain = config.get('jira', 'domain')
        username = config.get('jira', 'user_name')
        api_token = config.get('jira', 'access_token')
        jira_url = f"https://{jira_domain}"
        auth = HTTPBasicAuth(username, api_token)
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json"
        }

        # 2. 读取确认余额工单CSV文件（取得Issue Key）
        data_dir = os.path.normpath(os.path.join(current_dir, '../../jira/data'))
        jira_issue_path = os.path.join(data_dir, 'jira_get_confirm_balance_issue.csv')
        if not os.path.exists(jira_issue_path):
            logger.error(f"确认余额工单文件不存在 - {jira_issue_path}")
            return

        issue_keys = []
        with open(jira_issue_path, 'r', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            if 'Issue Key' not in (reader.fieldnames or []):
                logger.error("jira_get_confirm_balance_issue.csv 缺少 Issue Key 列")
                return
            for row in reader:
                key = row['Issue Key'].strip()
                if key:
                    issue_keys.append(key)

        if not issue_keys:
            logger.info("未找到任何待处理的 Issue Key，流程结束")
            return
        logger.info(f"从CSV读取到 {len(issue_keys)} 个待处理Issue Key")

        # 3. 读取本月续费询价清单，计算每个账号的最新总续费费用
        today = datetime.now()
        target_month = f"{today.year}-{today.month:02d}"
        renewal_file = os.path.join(data_dir, f"aliyun_renewal_price_{target_month}.csv")
        renewal_totals = {}  # {账号: 总续费费用}
        renewal_df = pd.DataFrame()

        if os.path.exists(renewal_file):
            renewal_df = pd.read_csv(renewal_file, encoding='utf-8-sig')
            renewal_df.columns = renewal_df.columns.str.strip()
            renewal_df['最终价_Num'] = pd.to_numeric(
                renewal_df['最终价'].astype(str).str.replace(',', ''), errors='coerce'
            ).fillna(0.0)
            renewal_df = renewal_df.dropna(subset=['资源所属账号'])
            renewal_totals = renewal_df.groupby('资源所属账号')['最终价_Num'].sum().to_dict()
            logger.info(f"成功加载本月续费询价清单 ({len(renewal_df)}条资源, {len(renewal_totals)}个账号)")
        else:
            logger.warning(f"续费询价文件不存在: {renewal_file}，将无法计算月末总续费费用")

        # 3.1 读取余额数据（balance.csv），用于更新余额查询时间、可用信用额度、可用现金余额
        balance_path = os.path.join(data_dir, 'balance.csv')
        balance_df = pd.DataFrame()
        if os.path.exists(balance_path):
            balance_df = pd.read_csv(balance_path, encoding='utf-8-sig', dtype=str)
            balance_df.columns = balance_df.columns.str.strip()
            logger.info(f"成功加载余额数据 ({len(balance_df)}条记录)")
        else:
            logger.warning(f"余额文件不存在: {balance_path}，将跳过余额相关字段更新")

        # 4. 逐个处理Issue：更新月末字段 → 对比 → 转换状态
        success_count = 0
        fail_count = 0
        skipped_count = 0
        fail_details = []

        for issue_key in issue_keys:
            logger.info(f"\n{'─' * 40}")
            logger.info(f"▶️ 开始处理 Issue：{issue_key}")

            try:
                # 4.1 获取Issue的资源所属账号和总续费费用_月前
                issue_url = f"{jira_url}/rest/api/3/issue/{issue_key}?fields=summary,customfield_10484,customfield_11162"
                resp = requests.get(issue_url, headers=headers, auth=auth)
                resp.raise_for_status()
                issue_fields = resp.json().get('fields', {})

                # 优先从 customfield_10484 取账号；为空则从 summary 提取（格式：【确认余额】YYYY-MM - 账号名）
                resource_account = issue_fields.get('customfield_10484') or ""
                if not resource_account:
                    summary = issue_fields.get('summary') or ""
                    if ' - ' in summary:
                        resource_account = summary.split(' - ', 1)[1].strip()
                        logger.info(f"   ↳ 从summary提取账号: {resource_account}")

                amount_before_str = issue_fields.get('customfield_11162') or "0.00"
                amount_before = parse_amount(amount_before_str)
                logger.info(f"   ↳ 资源所属账号: {resource_account}")
                logger.info(f"   ↳ 总续费费用_月前 (customfield_11162): {amount_before_str}")

                # 4.2 计算总续费费用_月末
                if resource_account and resource_account in renewal_totals:
                    amount_after = renewal_totals[resource_account]
                else:
                    logger.warning(f"   ↳ ⚠️ 未在续费清单中找到账号 [{resource_account}] 的数据，月末费用使用 0.00")
                    amount_after = 0.0

                amount_after_str = clean_amount_to_string(amount_after)
                logger.info(f"   ↳ 总续费费用_月末 (customfield_11164): {amount_after_str}")

                # 4.3 匹配余额数据
                balance_info = {}
                if not balance_df.empty and resource_account:
                    match_balance = balance_df[balance_df['role_session_name'] == resource_account]
                    if not match_balance.empty:
                        balance_info = match_balance.iloc[0].dropna().to_dict()
                        logger.info(f"   ↳ [余额匹配成功] 账号: {resource_account}")
                    else:
                        logger.warning(f"   ↳ ⚠️ 未在余额表找到账号 [{resource_account}] 的信息")

                # 4.4 更新 customfield_11164（总续费费用_月末）+ 余额相关字段
                update_url = f"{jira_url}/rest/api/3/issue/{issue_key}"
                update_fields = {
                    "customfield_11164": amount_after_str
                }

                # 可用现金余额 (customfield_10498)
                if balance_info.get('available_cash_amount'):
                    update_fields["customfield_10498"] = clean_amount_to_string(balance_info['available_cash_amount'])

                # 可用信用额度 (customfield_10499)
                if balance_info.get('available_amount'):
                    update_fields["customfield_10499"] = clean_amount_to_string(balance_info['available_amount'])

                # 余额查询时间 (customfield_10497)
                query_time_val = clean_query_time(balance_info.get('query_time'))
                if query_time_val is not None:
                    update_fields["customfield_10497"] = query_time_val

                update_payload = {
                    "fields": update_fields
                }
                resp_update = requests.put(
                    update_url,
                    headers=headers,
                    auth=auth,
                    data=json.dumps(update_payload)
                )
                resp_update.raise_for_status()
                logger.info(f"   ↳ ✅ 已更新字段: {json.dumps(update_fields, ensure_ascii=False)}")

                # 4.5 上传月末续费明细附件
                if not renewal_df.empty and resource_account:
                    account_renewal_df = renewal_df[renewal_df['资源所属账号'] == resource_account].copy()
                    if not account_renewal_df.empty:
                        export_df = account_renewal_df.drop(columns=['最终价_Num'], errors='ignore')
                        temp_file_name = f"Renewal_Details_{resource_account}_{target_month}_EndOfMonth.xlsx".replace(" ", "_")
                        temp_file_path = os.path.join(current_dir, temp_file_name)
                        export_df.to_excel(temp_file_path, index=False)

                        logger.info(f"   ↳ 正在向 {issue_key} 上传月末附件: {temp_file_name} ...")
                        upload_status = upload_jira_attachment(
                            jira_domain, issue_key, temp_file_path,
                            username, api_token
                        )
                        if upload_status:
                            logger.info(f"   ↳ ✅ 附件上传成功: {temp_file_name} -> {issue_key}")
                        else:
                            logger.error(f"   ↳ ❌ 附件上传失败: {temp_file_name} -> {issue_key}")
                        # 清理临时文件
                        if os.path.exists(temp_file_path):
                            os.remove(temp_file_path)

                # 4.4 对比：总续费费用_月末 > 总续费费用_月前 → 转换状态到"等待分配"
                amount_after_rounded = round(amount_after, 2)
                amount_before_rounded = round(amount_before, 2)
                if amount_after_rounded > amount_before_rounded:
                    logger.info(f"   ↳ 📈 月末({amount_after_rounded:.2f}) > 月前({amount_before_rounded:.2f})，执行状态转换")

                    transition_url = f"{jira_url}/rest/api/3/issue/{issue_key}/transitions"
                    # 使用硬编码 transition id = 8（等待分配）
                    target_transition_id = "8"
                    payload = {
                        "transition": {
                            "id": target_transition_id
                        }
                    }
                    resp_trans = requests.post(
                        transition_url,
                        headers=headers,
                        auth=auth,
                        data=json.dumps(payload)
                    )
                    resp_trans.raise_for_status()

                    if resp_trans.status_code == 204:
                        logger.info(f"   ↳ ✅ Issue {issue_key} 状态已成功转换为「等待分配」")
                        success_count += 1
                    else:
                        error_msg = f"状态转换返回非预期状态码：{resp_trans.status_code}"
                        logger.error(f"   ↳ ❌ {error_msg}")
                        fail_count += 1
                        fail_details.append(f"{issue_key} - {error_msg}")
                else:
                    logger.info(f"   ↳ ⏭️ 月末({amount_after_rounded:.2f}) <= 月前({amount_before_rounded:.2f})，无需转换状态")
                    skipped_count += 1

            except requests.exceptions.HTTPError as e:
                error_detail = f"HTTP请求错误：{str(e)}"
                if hasattr(e, 'response') and e.response is not None:
                    error_detail += f"，详情：{e.response.text}"
                logger.error(f"   ↳ ❌ Issue {issue_key} - {error_detail}")
                fail_count += 1
                fail_details.append(f"{issue_key} - {error_detail}")
            except Exception as e:
                error_detail = f"执行异常：{str(e)}"
                logger.error(f"   ↳ ❌ Issue {issue_key} - {error_detail}", exc_info=True)
                fail_count += 1
                fail_details.append(f"{issue_key} - {error_detail}")

        # 5. 输出汇总结果
        logger.info(f"\n{'=' * 60}")
        logger.info("📊 Jira确认余额工单状态更新汇总：")
        logger.info(f"{'=' * 60}")
        logger.info(f"待处理Issue总数：{len(issue_keys)}")
        logger.info(f"✅ 成功转换状态数：{success_count}")
        logger.info(f"⏭️ 无需转换（月末<=月前）：{skipped_count}")
        logger.info(f"❌ 处理失败数：{fail_count}")

        if fail_details:
            logger.info("\n失败详情：")
            for detail in fail_details:
                logger.info(f"  - {detail}")

        logger.info("=" * 60)
        print("\nJira确认余额工单状态更新流程执行完毕！详细记录请看日志。")

    except configparser.NoSectionError:
        logger.error("配置文件缺少 [jira] 段落")
    except configparser.NoOptionError as e:
        logger.error(f"配置文件缺少参数 - {e}")
    except Exception as e:
        logger.error(f"脚本执行错误：{str(e)}", exc_info=True)


if __name__ == "__main__":
    batch_update_confirm_balance_status()
