import requests
from requests.auth import HTTPBasicAuth
import configparser
import os
import csv
import sys
import time
import logging
from datetime import datetime


# 初始化日志配置（追加模式写入renewal.log）
def init_logger():
    """初始化日志，追加输出到 ../../jira/log/renewal.log 和控制台"""
    current_dir = os.path.dirname(os.path.abspath(__file__))
    log_dir = os.path.normpath(os.path.join(current_dir, '../../jira/log'))
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, 'renewal.log')  # 追加到已有日志文件

    # 配置日志（追加模式，避免覆盖原有日志）
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[
            logging.FileHandler(log_file, mode='a', encoding='utf-8'),  # mode='a' 追加模式
            logging.StreamHandler()
        ]
    )
    return logging.getLogger(__name__)


# 初始化日志实例
logger = init_logger()


def get_jira_subtasks():
    t_start = time.monotonic()
    logger.info("=" * 50)
    logger.info(f"开始执行Jira续费子任务数据查询（时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}）")

    # 1. 定义文件路径
    current_dir = os.path.dirname(os.path.abspath(__file__))
    # 子任务输出CSV文件路径
    output_csv_path = os.path.normpath(os.path.join(current_dir, '../../jira/data/jira_get_renewal_sbu_issues.csv'))
    # 配置文件路径
    config_path = os.path.normpath(os.path.join(current_dir, '../../jira/config/jira_config.ini'))
    logger.info(f"输出CSV路径：{output_csv_path}")
    logger.info(f"配置文件路径：{config_path}")

    # 2. 读取Jira配置文件
    if not os.path.exists(config_path):
        err_msg = f"配置文件不存在 - {config_path}"
        logger.error(err_msg)
        print(err_msg)
        return

    config = configparser.ConfigParser()
    try:
        config.read(config_path, encoding='utf-8')
        logger.info(f"已加载Jira配置文件：{config_path}")
    except Exception as e:
        err_msg = f"读取配置文件失败：{str(e)}"
        logger.error(err_msg)
        print(err_msg)
        return

    # 3. 初始化Jira API认证信息
    try:
        jira_domain = config.get('jira', 'domain')
        user_name = config.get('jira', 'user_name')
        access_token = config.get('jira', 'access_token')
        logger.info(f"成功读取Jira配置 - 域名：{jira_domain}，用户名：{user_name}")
    except (configparser.NoSectionError, configparser.NoOptionError) as e:
        err_msg = f"配置文件解析错误：{str(e)}"
        logger.error(err_msg)
        print(err_msg)
        return

    # 4. 全量查询所有续费明细子任务（全局JQL + 分页，不再逐父任务查询）
    # 旧实现按 parent = X 逐父任务查询，存在三个隐患：
    #   a) 单个父任务查询失败时静默跳过 → 该父任务下旧子任务从去重集合中消失 → 当轮重复建单
    #   b) 单父任务 maxResults=100 且不翻页 → 子任务超限被静默截断
    #   c) 依赖父任务CSV列表的完整性 → 父单漏查则其子任务整体不可见
    # 现改为全局 JQL 一次拉全量，以 Jira 实况作为去重依据。
    api_url = f"https://{jira_domain}/rest/api/3/search/jql"
    jql = 'type = "续费明细" AND "账号所属平台[dropdown]" = "阿里中国"'
    fields = "key,parent,customfield_10813,customfield_10487,customfield_10500,customfield_11170"
    all_subtasks = []  # 存储所有子任务数据
    page_token = None
    page_no = 0

    logger.info(f"开始全量查询：JQL={jql}，maxResults=200/page，fields={fields}")

    while True:
        page_no += 1
        params = {
            "jql": jql,
            "fields": fields,
            "maxResults": 200,
        }
        if page_token:
            params["nextPageToken"] = page_token

        t_req = time.monotonic()
        try:
            response = requests.get(
                api_url,
                params=params,
                auth=HTTPBasicAuth(user_name, access_token),
                timeout=30
            )
            response.raise_for_status()
            data = response.json()
        except Exception as e:
            err_msg = (f"全量查询续费明细子任务失败（第{page_no}页，"
                       f"耗时{time.monotonic() - t_req:.1f}s）：{str(e)}")
            logger.error(err_msg, exc_info=True)
            print(err_msg)
            # 去重依据查询失败时必须中止整条流水线（exit 1 会让 start.py 停止执行后续脚本），
            # 否则创建脚本会拿到空/过期的去重集合，批量重复建单。
            sys.exit(1)

        issues = data.get('issues', [])
        logger.info(f"第{page_no}页查询成功：本页{len(issues)}条，HTTP耗时{time.monotonic() - t_req:.1f}s，"
                    f"累计{len(all_subtasks) + len(issues)}条")

        for subtask in issues:
            subtask_key = subtask["key"]
            # 提取自定义字段（处理空值和数据类型）
            renewal_duration = subtask["fields"].get("customfield_10813") or ""  # 续费时长（月）
            renewal_method_raw = subtask["fields"].get("customfield_11170") or ""  # 续费方式
            # 兼容选择字段返回的 {"value": "..."} 结构
            renewal_method = renewal_method_raw.get("value", "") if isinstance(renewal_method_raw, dict) else renewal_method_raw
            id_value = subtask["fields"].get("customfield_10487") or ""  # ID
            expire_time = subtask["fields"].get("customfield_10500") or ""  # 到期时间
            parent_key = (subtask["fields"].get("parent") or {}).get("key", "")  # 父任务Key

            # 格式化到期时间（如果是Jira的日期格式，保留原样）
            if isinstance(expire_time, dict):
                expire_time = expire_time.get("iso8601", "")  # 兼容Jira日期字段格式

            all_subtasks.append({
                "Issue Key": subtask_key,
                "PARENT_KEY": parent_key,
                "续费时长（月）": renewal_duration,
                "ID": id_value,
                "到期时间": expire_time,
                "续费方式": renewal_method
            })

        page_token = data.get("nextPageToken")
        if not page_token:
            logger.info(f"已无nextPageToken，分页结束，共{page_no}页")
            break

    # 漏标检查：平台字段为空的续费明细不应存在；有则告警（不写入CSV，不参与去重）
    t_check = time.monotonic()
    try:
        _d = requests.get(api_url, params={"jql": 'type = "续费明细" AND "账号所属平台[dropdown]" IS EMPTY',
                                           "fields": "key", "maxResults": 50},
                          auth=HTTPBasicAuth(user_name, access_token), timeout=30)
        _d.raise_for_status()
        _untagged = [i["key"] for i in _d.json().get("issues", [])]
        if _untagged:
            logger.warning(f"发现{len(_untagged)}个未打平台字段的续费明细（未纳入去重CSV，请回填）: {_untagged[:20]}")
        else:
            logger.info("平台字段检查通过：无未打标的续费明细")
        logger.info(f"平台字段检查耗时{time.monotonic() - t_check:.1f}s")
    except Exception as e:
        logger.warning(f"平台字段漏标检查失败（不影响主流程）: {e}")

    total_subtasks = len(all_subtasks)
    logger.info(f"全量查询完成，共 {total_subtasks} 个续费明细子任务（{page_no}页）")

    # 数据质量统计：为空/缺字段的记录数（仅告警，不阻断）
    n_no_parent = sum(1 for r in all_subtasks if not r["PARENT_KEY"])
    n_no_expire = sum(1 for r in all_subtasks if not r["到期时间"])
    n_no_duration = sum(1 for r in all_subtasks if r["续费时长（月）"] in ("", None))
    n_no_method = sum(1 for r in all_subtasks if r["续费方式"] in ("", None))
    n_no_id = sum(1 for r in all_subtasks if r["ID"] in ("", None))
    dup_keys = len(all_subtasks) - len({r["Issue Key"] for r in all_subtasks})
    logger.info("数据质量统计："
                f"缺PARENT_KEY={n_no_parent}，缺到期时间={n_no_expire}，"
                f"缺续费时长={n_no_duration}，缺续费方式={n_no_method}，缺ID={n_no_id}，"
                f"重复IssueKey={dup_keys}")
    if dup_keys:
        logger.warning(f"存在重复IssueKey {dup_keys} 条，请检查Jira侧数据")
    if n_no_parent or n_no_expire or n_no_duration or n_no_method or n_no_id:
        sample_bad = [r["Issue Key"] for r in all_subtasks
                      if not r["PARENT_KEY"] or not r["到期时间"]
                      or r["续费时长（月）"] in ("", None) or r["续费方式"] in ("", None)
                      or r["ID"] in ("", None)]
        logger.warning(f"存在字段缺失的子任务（样例，最多20个）：{sample_bad[:20]}")

    # 5. 将子任务数据写入CSV文件（表头与旧版保持一致，下游脚本依赖这些列）
    if not all_subtasks:
        logger.warning("未查询到任何子任务数据，无需写入CSV")
        print("未查询到任何子任务数据")
    else:
        # 写入前抽样预览（最多3条，便于日志侧快速核对字段映射）
        for r in all_subtasks[:3]:
            logger.info(f"数据样例：{r}")
        try:
            # 确保data目录存在
            os.makedirs(os.path.dirname(output_csv_path), exist_ok=True)
            # 覆盖写入CSV
            t_write = time.monotonic()
            with open(output_csv_path, 'w', newline='', encoding='utf-8') as f:
                # 定义CSV表头
                headers = ['Issue Key', 'PARENT_KEY', '续费时长（月）', 'ID', '到期时间', '续费方式']
                writer = csv.DictWriter(f, fieldnames=headers)
                writer.writeheader()
                writer.writerows(all_subtasks)

            file_size_kb = os.path.getsize(output_csv_path) / 1024
            logger.info(f"子任务数据已写入CSV文件：{output_csv_path}，共{total_subtasks}条记录，"
                        f"文件大小{file_size_kb:.1f}KB，写入耗时{time.monotonic() - t_write:.1f}s")
            print(f"子任务数据写入完成，文件路径：{output_csv_path}，共{total_subtasks}条记录")
        except Exception as e:
            err_msg = f"写入子任务CSV文件失败：{str(e)}"
            logger.error(err_msg, exc_info=True)
            print(err_msg)
            sys.exit(1)

    # 6. 任务结束
    logger.info(f"Jira续费子任务数据查询流程结束，总耗时{time.monotonic() - t_start:.1f}s")
    logger.info("=" * 50 + "\n")


if __name__ == "__main__":
    get_jira_subtasks()
