import requests
from requests.auth import HTTPBasicAuth
import json
import configparser
import os
import csv
from datetime import datetime, timedelta
import logging


def init_logger():
    """初始化日志配置，保存到 ../../jira/log/renewal.log"""
    current_dir = os.path.dirname(os.path.abspath(__file__))
    log_dir = os.path.join(current_dir, '../../jira/log')
    log_dir = os.path.normpath(log_dir)

    # 创建日志目录（若不存在）
    os.makedirs(log_dir, exist_ok=True)

    log_file = os.path.join(log_dir, 'renewal.log')

    # 配置日志格式
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[
            logging.FileHandler(log_file, encoding='utf-8'),  # 写入文件
            logging.StreamHandler()  # 同时输出到控制台
        ]
    )
    return logging.getLogger(__name__)


def parse_endtime_to_month(endtime_str):
    """
    解析到期时间字符串，返回(年, 月)元组；解析失败返回None
    支持格式：
    - YYYY-MM-DDTHH:MM:SS.000+0800（带毫秒+时区偏移）
    - YYYY-MM-DDTHH:MM:SSZ（带Z的UTC格式，账单 EndTime 即此格式）
    - YYYY-MM-DD HH:MM:SS（带时分秒）
    - YYYY-MM-DD（仅日期）
    - 其他常见时间格式
    """
    if not endtime_str:
        return None

    time_formats = [
        "%Y-%m-%dT%H:%M:%S.%f%z",  # 带毫秒+时区（如2026-04-26T16:00:00.000+0800）
        "%Y-%m-%dT%H:%M:%SZ",  # 带Z的UTC格式（账单 EndTime，如2026-12-18T16:00:00Z）
        "%Y-%m-%d %H:%M:%S",  # 带时分秒
        "%Y-%m-%dT%H:%M:%S",  # ISO格式（无毫秒/时区）
        "%Y-%m-%d",  # 仅日期
        "%Y/%m/%d %H:%M:%S",  # 斜杠分隔日期+时分秒
        "%Y/%m/%d"  # 斜杠分隔仅日期
    ]

    for fmt in time_formats:
        try:
            time_obj = datetime.strptime(endtime_str.strip(), fmt)
            return (time_obj.year, time_obj.month)
        except ValueError:
            continue

    # 所有格式匹配失败
    logger = logging.getLogger(__name__)
    logger.warning(f"无法解析到期时间格式：{endtime_str}")
    return None


def get_last_month_bill_filename():
    """获取上月续费账单文件名，格式为 aliyun_renewal_bill_YYYY-MM.csv
    注意语义：文件名是上月，内容是 step1（aliyun_get_renewal_endtime.py）在当月运行时
    查询到的当前 EndTime 快照（QueryAvailableInstances，EndTime 为 UTC）。
    """
    today = datetime.today()
    first_day_of_current_month = datetime(today.year, today.month, 1)
    last_day_of_last_month = first_day_of_current_month - timedelta(days=1)
    last_month_str = last_day_of_last_month.strftime("%Y-%m")
    return f"aliyun_renewal_bill_{last_month_str}.csv"


def batch_update_jira_status():
    """
    【账单驱动改造版】
    决策数据源改为账单（aliyun_renewal_bill_{上月}.csv，权威值）：
      - 到期时间 / 续费方式 全部取自账单，不再依赖 Jira 字段快照
      - 账单 EndTime 为 UTC（如 2026-12-18T16:00:00Z），直接判月即可：
        旧链路 reset 减 8h 写入 Jira、fetch 按账号时区(+8)渲染回读，两者恰好抵消，
        账单原始月份与历史口径完全一致，无需做 -8h 调整
      - 子任务快照 CSV 仅作 资源ID -> Issue Key 映射（建单后不变，无时序问题）
      - 反向检测：账单中本月到期+手动续费、但快照中无对应工单的资源（漏建单）告警
    流转动作不变：本月到期 + 手动续费 -> 「等待分配」（动态匹配转换，幂等跳过）
    """
    logger = init_logger()
    current_dir = os.path.dirname(os.path.abspath(__file__))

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

        # 1.1 读取需排除的产品类型（[uprenew_filter] exclude_types）
        # 2026-12-03 恢复：该功能 2026-07-23 实现过，12-01 重写成账单驱动版时丢失。
        # 现直接取账单的「产品类型」列，不再像旧版那样逐条调 Jira API 查 customfield_10920。
        exclude_types = set()
        if config.has_option('uprenew_filter', 'exclude_types'):
            raw_types = config.get('uprenew_filter', 'exclude_types', fallback='')
            exclude_types = {t.strip() for t in raw_types.split(',') if t.strip()}
        if exclude_types:
            logger.info(f"已加载需排除的产品类型（共{len(exclude_types)}个）：{sorted(exclude_types)}")
        else:
            logger.info("未配置需排除的产品类型（[uprenew_filter] exclude_types 为空），不做产品类型过滤")

        # 2. 读取账单（决策数据源：权威的到期时间 + 续费方式）
        bill_path = os.path.normpath(os.path.join(current_dir, '../../jira/data', get_last_month_bill_filename()))
        if not os.path.exists(bill_path):
            logger.error(f"上月续费账单文件不存在 - {bill_path}（决策数据源缺失，中止）")
            return

        # 资源ID -> (到期时间, 续费方式)
        bill_map = {}
        # 资源ID -> 产品类型（单独存一个字典，避免改动 bill_map 的二元组结构影响两处解包）
        bill_product_type = {}
        with open(bill_path, 'r', encoding='utf-8-sig') as f:
            reader = csv.DictReader(f)
            required_cols = ['资源id', '资源到期时间', '续费方式']
            if not all(col in (reader.fieldnames or []) for col in required_cols):
                logger.error(f"{os.path.basename(bill_path)} 缺少必要列（资源id/资源到期时间/续费方式），实际列名：{reader.fieldnames}")
                return
            dup_count = 0
            for row in reader:
                res_id = (row.get('资源id') or '').strip()
                endtime = (row.get('资源到期时间') or '').strip()
                renew_method = (row.get('续费方式') or '').strip()
                product_type = (row.get('产品类型') or '').strip()
                if not res_id or not endtime:
                    continue
                if res_id in bill_map:
                    dup_count += 1
                    continue
                bill_map[res_id] = (endtime, renew_method)
                bill_product_type[res_id] = product_type
        logger.info(f"已加载账单：{os.path.basename(bill_path)}，共 {len(bill_map)} 个资源（重复资源ID {dup_count} 条已忽略）")

        # 3. 读取子任务快照（仅作 资源ID -> Issue Key 映射）
        jira_issue_path = os.path.join(current_dir, '../../jira/data/jira_get_renewal_sbu_issues.csv')
        jira_issue_path = os.path.normpath(jira_issue_path)
        if not os.path.exists(jira_issue_path):
            logger.error(f"Jira工作项文件不存在 - {jira_issue_path}")
            return

        # 存储符合条件的Issue：[{issue_key, endtime, endtime_month}, ...]
        target_issues = []
        # 统计本月到期但续费方式非"手动续费"而被跳过的数量
        skipped_by_renew_method = 0
        # 统计命中 [uprenew_filter] exclude_types 而被跳过的数量
        skipped_by_product_type = 0
        # 获取当前年月（用于判断是否为本月）
        current_year, current_month = datetime.today().year, datetime.today().month
        logger.info(f"当前年月：{current_year}年{current_month}月，筛选账单中到期时间为本月的Issue")

        snapshot_res_ids = set()
        with open(jira_issue_path, 'r', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            # 校验必要列
            required_fields = ['Issue Key', 'ID']
            if not all(field in reader.fieldnames for field in required_fields):
                logger.error("jira_get_renewal_sbu_issues.csv 缺少必要列（Issue Key 或 ID）")
                return

            for row in reader:
                issue_key = (row.get('Issue Key') or '').strip()
                resource_id = (row.get('ID') or '').strip()

                # 跳过空的Issue Key或资源ID
                if not issue_key or not resource_id:
                    continue
                snapshot_res_ids.add(resource_id)

                # 账单中无此资源（不在本轮续费范围），跳过
                bill_entry = bill_map.get(resource_id)
                if not bill_entry:
                    continue
                endtime_str, renew_method = bill_entry

                # 解析账单到期时间的年月（UTC，直接判月）
                endtime_month = parse_endtime_to_month(endtime_str)
                if not endtime_month:
                    logger.warning(f"Issue {issue_key} 账单到期时间格式无效（资源ID：{resource_id}），跳过")
                    continue

                endtime_year, endtime_mon = endtime_month
                # 判断是否为本月
                if endtime_year == current_year and endtime_mon == current_month:
                    # 筛选：仅处理续费方式为"手动续费"的Issue
                    if renew_method != '手动续费':
                        skipped_by_renew_method += 1
                        logger.debug(f"Issue {issue_key} 本月到期但续费方式为[{renew_method or '空'}]，非手动续费，跳过")
                        continue
                    # 产品类型命中排除清单则不推进（[uprenew_filter] exclude_types）
                    if exclude_types:
                        product_type = bill_product_type.get(resource_id, '')
                        if product_type in exclude_types:
                            skipped_by_product_type += 1
                            logger.info(f"Issue {issue_key} 产品类型[{product_type}]命中排除清单，跳过（资源ID：{resource_id}）")
                            continue
                    target_issues.append({
                        'issue_key': issue_key,
                        'endtime': endtime_str,
                        'endtime_month': f"{endtime_year}-{endtime_mon:02d}"
                    })
                    logger.debug(f"Issue {issue_key} 账单到期时间{endtime_str}为本月且手动续费，加入待处理列表")

        # 4. 反向漏建单检测：账单本月到期+手动续费，但快照中无对应工单
        bill_passing = set()
        for res_id, (endtime_str, renew_method) in bill_map.items():
            endtime_month = parse_endtime_to_month(endtime_str)
            if endtime_month and endtime_month == (current_year, current_month) and renew_method == '手动续费':
                bill_passing.add(res_id)
        missing_issues = bill_passing - snapshot_res_ids
        if missing_issues:
            sample = sorted(missing_issues)[:20]
            logger.warning(f"漏建单检测：{len(missing_issues)} 个本月到期+手动续费资源在子任务快照中无对应工单，样例：{sample}")
        else:
            logger.info("漏建单检测通过：账单中本月到期+手动续费资源均有对应工单")

        if skipped_by_renew_method:
            logger.info(f"共 {skipped_by_renew_method} 个本月到期Issue因续费方式非手动续费被跳过")
        if skipped_by_product_type:
            logger.info(f"共 {skipped_by_product_type} 个本月到期Issue因产品类型命中排除清单（[uprenew_filter]）被跳过")
        if not target_issues:
            logger.info(f"未找到账单中到期时间为{current_year}年{current_month}月且续费方式为手动续费的Jira工作项，无需执行状态修改")
            return
        logger.info(f"共筛选出 {len(target_issues)} 个账单到期时间为本月且手动续费的Jira工作项")

        # 5. 批量修改Jira工作项状态为“等待分配”
        success_count = 0
        fail_count = 0
        skipped_count = 0  # 已处于目标状态或无可达转换而跳过的数量
        fail_details = []

        for issue in target_issues:
            issue_key = issue['issue_key']
            logger.info(f"\n开始处理 Issue：{issue_key}（到期时间：{issue['endtime']}）")

            try:
                # 5.1 获取该Issue的可用状态转换
                transition_url = f"{jira_url}/rest/api/3/issue/{issue_key}/transitions"
                resp = requests.get(transition_url, headers=headers, auth=auth)
                resp.raise_for_status()
                transition_data = resp.json()

                # ===================== 动态匹配：查找目标状态为「等待分配」的转换 =====================
                target_status = '等待分配'
                transitions = transition_data.get('transitions', [])
                matched = next((t for t in transitions if t.get('to', {}).get('name') == target_status), None)

                if matched:
                    target_transition_id = matched['id']
                    logger.info(f"Issue {issue_key} 动态匹配转换ID：{target_transition_id}（{matched['name']} → {target_status}）")
                else:
                    # 无可达转换：检查是否已处于目标状态，或当前状态根本无法流转到目标状态
                    status_resp = requests.get(
                        f"{jira_url}/rest/api/3/issue/{issue_key}?fields=status",
                        headers=headers, auth=auth
                    )
                    current_status = status_resp.json().get('fields', {}).get('status', {}).get('name', '未知')
                    if current_status == target_status:
                        logger.info(f"Issue {issue_key} 已处于「{target_status}」状态，跳过")
                    else:
                        available = [f"{t['id']}:{t['name']}" for t in transitions]
                        logger.warning(
                            f"Issue {issue_key} 当前状态[{current_status}]无可达「{target_status}」的转换，"
                            f"可用转换：{available}，跳过"
                        )
                    skipped_count += 1
                    continue

                # 5.2 执行状态转换
                payload = {
                    "transition": {
                        "id": target_transition_id
                    }
                }
                resp2 = requests.post(
                    transition_url,
                    headers=headers,
                    auth=auth,
                    data=json.dumps(payload)
                )
                resp2.raise_for_status()

                # 状态码204表示成功（无返回内容）
                if resp2.status_code == 204:
                    logger.info(f"Issue {issue_key} 状态已成功修改为「等待分配」")
                    success_count += 1
                else:
                    error_msg = f"状态修改失败，状态码：{resp2.status_code}，详情：{resp2.text}"
                    logger.error(f"Issue {issue_key} - {error_msg}")
                    fail_count += 1
                    fail_details.append(f"{issue_key} - {error_msg}")

            except requests.exceptions.HTTPError as e:
                error_detail = f"HTTP请求错误：{str(e)}"
                if 'resp2' in locals() and resp2.text:
                    error_detail += f"，Jira详情：{resp2.text}"
                logger.error(f"Issue {issue_key} - {error_detail}")
                fail_count += 1
                fail_details.append(f"{issue_key} - {error_detail}")
            except Exception as e:
                error_detail = f"执行异常：{str(e)}"
                logger.error(f"Issue {issue_key} - {error_detail}")
                fail_count += 1
                fail_details.append(f"{issue_key} - {error_detail}")

        # 6. 输出汇总结果
        logger.info("\n" + "=" * 60)
        logger.info(f"Jira状态修改结果汇总（账单驱动）：")
        logger.info(f"账单资源数：{len(bill_map)}，其中本月到期+手动续费：{len(bill_passing)}")
        logger.info(f"漏建单（有账单无工单）：{len(missing_issues)}")
        logger.info(f"筛选出待处理Issue数：{len(target_issues)}")
        logger.info(f"成功修改状态数：{success_count}")
        logger.info(f"跳过数（已处于目标状态/无可达转换）：{skipped_count}")
        logger.info(f"修改失败数：{fail_count}")

        if fail_details:
            logger.info("\n失败详情：")
            for detail in fail_details:
                logger.info(f"- {detail}")

    except configparser.NoSectionError:
        logger.error("配置文件缺少 [jira] 段落")
    except configparser.NoOptionError as e:
        logger.error(f"配置文件缺少参数 - {e}")
    except Exception as e:
        logger.error(f"脚本执行错误：{str(e)}")


if __name__ == "__main__":
    batch_update_jira_status()
