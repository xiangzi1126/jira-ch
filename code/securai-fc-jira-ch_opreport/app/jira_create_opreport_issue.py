import requests
from requests.auth import HTTPBasicAuth
import configparser
import os
import logging
from datetime import datetime
import pandas as pd
import numpy as np
import json


# 增强：处理 JSON 序列化及通用字段转换（修复pandas类型判断错误）
def clean_json_value(value):
    if pd.isna(value) or value is None:
        return ""
    # 处理pandas扩展数值类型（改用numpy类型判断）
    elif isinstance(value, (pd.Int64Dtype, pd.Float64Dtype)):
        val = value.item() if not pd.isna(value) else ""
        return str(val)  # 转为字符串
    # 处理numpy数值类型
    elif isinstance(value, (np.int64, np.int32, np.int16)):
        return str(int(value))  # 转为字符串
    elif isinstance(value, (np.float64, np.float32)):
        return str(float(value))  # 转为字符串
    # 基础数值类型：统一转为字符串（关键修改）
    elif isinstance(value, (float, int)):
        return str(value)
    # 避免pandas数据结构
    elif isinstance(value, (pd.Series, pd.DataFrame)):
        return str(value)
    # 布尔类型特殊处理（保持布尔值）
    elif isinstance(value, bool):
        return value
    # 其他类型转为字符串
    else:
        return str(value)


# 初始化日志配置
def init_logger():
    current_dir = os.path.dirname(os.path.abspath(__file__))
    log_dir = os.path.normpath(os.path.join(current_dir, '../../jira/log'))
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, 'create_opreport_issue.log')
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[logging.FileHandler(log_file, encoding='utf-8'), logging.StreamHandler()]
    )
    return logging.getLogger(__name__)


logger = init_logger()


# 上传附件函数（支持单文件上传，批量循环调用即可；内置瞬时5xx自动重试）
def upload_jira_attachment(jira_domain, issue_key, file_path, api_user, api_token, max_retries=3):
    """调用Jira API上传附件到指定issue，5xx瞬时错误自动重试"""
    attachment_url = f"https://{jira_domain}/rest/api/3/issue/{issue_key}/attachments"
    headers = {"X-Atlassian-Token": "no-check"}

    if not os.path.exists(file_path):
        logger.error(f"附件文件不存在：{file_path}")
        return False

    for attempt in range(1, max_retries + 1):
        try:
            with open(file_path, 'rb') as file:
                files = {'file': (os.path.basename(file_path), file)}
                response = requests.post(
                    attachment_url,
                    headers=headers,
                    files=files,
                    auth=HTTPBasicAuth(api_user, api_token),
                    timeout=120
                )
                response.raise_for_status()
                logger.info(f"附件上传成功：{os.path.basename(file_path)} -> {issue_key}")
                return True
        except requests.exceptions.HTTPError as e:
            status_code = response.status_code if 'response' in locals() else '未知'
            resp_body = response.text[:300] if 'response' in locals() else '无'
            logger.error(f"附件上传失败（{issue_key}）第{attempt}/{max_retries}次尝试："
                         f"HTTP {status_code}，响应体：{resp_body}")
            # 4xx为客户端/权限问题，重试无意义，直接失败
            if isinstance(status_code, int) and 400 <= status_code < 500:
                return False
            if attempt < max_retries:
                import time
                time.sleep(10 * attempt)  # 10s/20s 退避
        except Exception as e:
            logger.error(f"附件上传异常（{issue_key}）第{attempt}/{max_retries}次尝试：{str(e)}")
            if attempt < max_retries:
                import time
                time.sleep(10 * attempt)

    logger.error(f"附件上传最终失败（{issue_key}）：已重试{max_retries}次")
    return False


def create_monthly_opreport_issue():
    logger.info("=" * 50)
    logger.info(f"开始执行运维月报类Jira工作项创建操作（时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}）")

    # 写死固定配置
    ISSUE_TYPE_NAME = "月报：运维"
    REQUEST_TYPE_NAME = "月报：运维"
    logger.info(f"使用固定配置 - 问题类型：{ISSUE_TYPE_NAME}，请求类型：{REQUEST_TYPE_NAME}")

    # 读取配置文件
    current_dir = os.path.dirname(os.path.abspath(__file__))
    config_path = os.path.normpath(os.path.join(current_dir, '../../jira/config/jira_config.ini'))
    if not os.path.exists(config_path):
        err_msg = f"配置文件不存在 - {config_path}"
        logger.error(err_msg)
        print(err_msg)
        return

    config = configparser.ConfigParser()
    try:
        config.read(config_path, encoding='utf-8')
        jira_domain = config.get('jira', 'domain')
        api_user = config.get('jira', 'user_name')
        api_token = config.get('jira', 'access_token')
        logger.info(f"已加载Jira配置：域名={jira_domain}，用户名={api_user}")
    except Exception as e:
        err_msg = f"读取配置文件失败：{str(e)}"
        logger.error(err_msg)
        print(err_msg)
        return

    try:
        # 计算上个月的年月（用于匹配报表文件）
        today = datetime.now()
        if today.month == 1:
            last_month_year = today.year - 1
            last_month = 12
        else:
            last_month_year = today.year
            last_month = today.month - 1
        target_month = f"{last_month_year}-{last_month:02d}"  # YYYY-MM格式
        target_month_short = f"{last_month_year}{last_month:02d}"  # YYYYMM格式（用于文件名）
        logger.info(f"目标账期：{target_month}（文件名格式：{target_month_short}）")

        # 读取运维业务详情文件（用于判断是否有月报，并获取项目清单）
        resale_file_path = os.path.normpath(os.path.join(current_dir, '../../jira/data/op_resale_business_details.csv'))
        if not os.path.exists(resale_file_path):
            err_msg = f"运维业务详情文件不存在 - {resale_file_path}"
            logger.error(err_msg)
            print(err_msg)
            return
        resale_df = pd.read_csv(resale_file_path)

        # 检查运维业务详情文件的必要列
        required_resale_cols = ['Project Key', 'Project Name', '是否有月报']
        if not all(col in resale_df.columns for col in required_resale_cols):
            err_msg = f"运维业务详情文件缺少必要列：{required_resale_cols}"
            logger.error(err_msg)
            print(err_msg)
            return

        # 清洗列值（去除空格，统一大小写）
        resale_df['Project Key'] = resale_df['Project Key'].astype(str).str.strip()
        resale_df['Project Name'] = resale_df['Project Name'].astype(str).str.strip()
        resale_df['是否有月报'] = resale_df['是否有月报'].astype(str).str.strip()

        # 过滤出有月报的项目（运维月报以 Project Key 为单位，每个项目创建一个issue）
        projects_df = resale_df[resale_df['是否有月报'] == '有'][['Project Key', 'Project Name']].drop_duplicates(
            subset=['Project Key'])
        if projects_df.empty:
            logger.info("没有找到需要创建issue的项目（所有项目都没有月报）")
            print("没有找到需要创建issue的项目（所有项目都没有月报）")
            return
        logger.info(f"过滤后，需要处理的运维月报项目数：{len(projects_df)}（原记录数：{len(resale_df)}）")

        # 读取请求类型映射文件（匹配Request TypeID）
        request_type_file_path = os.path.normpath(os.path.join(current_dir, '../../jira/data/jira_request_type.csv'))
        if not os.path.exists(request_type_file_path):
            err_msg = f"请求类型映射文件不存在 - {request_type_file_path}"
            logger.error(err_msg)
            print(err_msg)
            return
        request_type_df = pd.read_csv(request_type_file_path)
        required_request_type_cols = ['项目键', 'Request Type名称', 'Request TypeID']
        if not all(col in request_type_df.columns for col in required_request_type_cols):
            err_msg = f"请求类型文件缺少必要列：{required_request_type_cols}"
            logger.error(err_msg)
            print(err_msg)
            return
        logger.info(f"成功读取请求类型映射文件，共 {len(request_type_df)} 条记录")

        total_success = 0
        total_fail = 0
        total_skip = 0
        all_fail_records = []
        all_skip_records = []

        # 遍历每个有月报的项目创建issue（运维月报以 Project Key 为单位）
        for _, row in projects_df.iterrows():
            project_key = row['Project Key']
            project_name = row['Project Name']

            logger.info(f"\n{'=' * 30} 开始处理项目：{project_key}（{project_name}） {'=' * 30}")

            # ================ 先确认当月报表是否已生成（无报表则跳过，不建空工单） ================
            # 运维月报按 Project Key 归档，与 make_monthly_opreport 输出目录一致
            folder_path = os.path.normpath(os.path.join(current_dir, '../../jira/monthly_report', project_key))
            logger.info(f"匹配附件文件夹路径：{folder_path}")

            file_list = []
            if os.path.isdir(folder_path):
                for item in os.listdir(folder_path):
                    # 跳过系统隐藏文件（.DS_Store、Thumbs.db等）和子目录
                    if item.startswith('.'):
                        continue
                    item_full_path = os.path.join(folder_path, item)
                    if not os.path.isfile(item_full_path):
                        continue
                    # 仅上传当月报表（文件名含账期 YYYYMM），避免历史月份报表累积误传
                    if target_month_short in item:
                        file_list.append(item_full_path)
                    else:
                        logger.info(f"跳过非当月({target_month_short})报表文件：{item}")

            if not file_list:
                # 无当月报表：项目未纳入报表生成（如 TCHWAF）或当月生成失败，跳过 issue 创建
                skip_msg = (f"项目 {project_key} 附件文件夹无当月({target_month_short})报表"
                            f"（文件夹{'不存在' if not os.path.isdir(folder_path) else '无匹配文件'}），跳过 issue 创建")
                logger.warning(skip_msg)
                print(f"⚠️  {skip_msg}")
                total_skip += 1
                all_skip_records.append(skip_msg)
                continue

            # 匹配Request TypeID
            match_request_type = request_type_df[
                (request_type_df['项目键'] == project_key) &
                (request_type_df['Request Type名称'] == REQUEST_TYPE_NAME)
                ]
            if match_request_type.empty:
                err_msg = f"项目 {project_key} 未找到请求类型 '{REQUEST_TYPE_NAME}' 对应的ID"
                logger.warning(err_msg)
                total_fail += 1
                all_fail_records.append(f"项目 {project_key} - {err_msg}")
                continue
            request_type_id = match_request_type['Request TypeID'].values[0]
            logger.info(f"匹配到Request TypeID：{request_type_id}")

            # 构造Issue摘要（运维月报以 Project Key + 账期 唯一标识）
            summary = f"运维月报_{project_key}_{target_month_short}"
            logger.info(f"创建issue摘要：{summary}")

            # 构造Jira请求数据
            create_url = f"https://{jira_domain}/rest/api/3/issue"
            headers = {
                "Accept": "application/json",
                "Content-Type": "application/json"
            }
            issue_data = {
                "fields": {
                    "project": {"key": project_key},
                    "summary": summary,
                    "description": {
                        "type": "doc",
                        "version": 1,
                        "content": [
                            {
                                "type": "paragraph",
                                "content": [
                                    {
                                        "type": "text",
                                        "text": f"自动创建的{target_month}运维月报. 项目: {project_name}"
                                    }
                                ]
                            }
                        ]
                    },
                    "issuetype": {"name": ISSUE_TYPE_NAME},
                    "customfield_10010": clean_json_value(request_type_id)  # Request TypeID字段
                }
            }
            # 输出issue_data完整内容（控制台+日志）
            logger.info(
                f"项目 {project_key} 待创建的issue_data：\n{json.dumps(issue_data, ensure_ascii=False, indent=2)}")
            print(f"\n项目 {project_key} 待创建的issue_data：")
            print(json.dumps(issue_data, ensure_ascii=False, indent=2))

            # 发送创建issue请求
            try:
                response = requests.post(
                    create_url,
                    json=issue_data,
                    headers=headers,
                    auth=HTTPBasicAuth(api_user, api_token)
                )
                response.raise_for_status()
                issue_key = response.json()["key"]
                logger.info(f"项目 {project_key} 的issue创建成功，工单号：{issue_key}")
                print(f"\n项目 {project_key} - 创建成功，工单号：{issue_key}")

                # ================ 批量上传当月报表（CN/JP 同文件夹内全部当月文件） ================
                logger.info(f"找到 {len(file_list)} 个当月待上传文件，开始批量上传")
                print(f"找到 {len(file_list)} 个当月待上传文件，开始上传：")
                upload_success = 0
                upload_fail = 0

                for file_path in file_list:
                    file_name = os.path.basename(file_path)
                    # 调用原有上传函数，单文件逐个上传
                    if upload_jira_attachment(jira_domain, issue_key, file_path, api_user, api_token):
                        upload_success += 1
                        print(f"  ✅ {file_name} 上传成功")
                    else:
                        upload_fail += 1
                        print(f"  ❌ {file_name} 上传失败")

                # 输出本次批量上传结果
                logger.info(f"项目 {project_key} 附件批量上传完成：成功{upload_success}个，失败{upload_fail}个")
                print(f"\n📦 附件上传完成：成功{upload_success}个，失败{upload_fail}个")
                # ================ 批量上传逻辑结束 ================

                total_success += 1

            except requests.exceptions.HTTPError as e:
                resp_text = response.text if 'response' in locals() else '无'
                err_msg = f"HTTP错误：{e}，响应：{resp_text[:100]}..."
                logger.error(f"项目 {project_key} 创建失败：{err_msg}")
                print(f"\n项目 {project_key} - 创建失败：{err_msg}")
                total_fail += 1
                all_fail_records.append(f"项目 {project_key} - {err_msg}")
            except Exception as e:
                err_msg = f"处理异常：{str(e)}"
                logger.error(f"项目 {project_key} 创建失败：{err_msg}", exc_info=True)
                print(f"\n项目 {project_key} - 创建失败：{err_msg}")
                total_fail += 1
                all_fail_records.append(f"项目 {project_key} - {err_msg}")

        # 输出总体处理结果
        logger.info("\n" + "=" * 50)
        logger.info(f"所有项目处理汇总：")
        logger.info(f"总项目数：{len(projects_df)}")
        logger.info(f"成功创建数：{total_success}")
        logger.info(f"创建失败数：{total_fail}")
        logger.info(f"跳过数（无当月报表）：{total_skip}")
        if all_fail_records:
            logger.info("失败详情：")
            for idx, detail in enumerate(all_fail_records, 1):
                logger.info(f"{idx}. {detail}")
        if all_skip_records:
            logger.info("跳过详情：")
            for idx, detail in enumerate(all_skip_records, 1):
                logger.info(f"{idx}. {detail}")

        print("\n" + "=" * 50)
        print(f"所有项目处理汇总：")
        print(f"总项目数：{len(projects_df)}")
        print(f"成功创建数：{total_success}")
        print(f"创建失败数：{total_fail}")
        print(f"跳过数（无当月报表）：{total_skip}")
        if all_fail_records:
            print("失败详情：")
            for idx, detail in enumerate(all_fail_records, 1):
                print(f"{idx}. {detail}")
        if all_skip_records:
            print("跳过详情：")
            for idx, detail in enumerate(all_skip_records, 1):
                print(f"{idx}. {detail}")

    except Exception as e:
        err_msg = f"全局处理异常：{str(e)}"
        logger.error(err_msg, exc_info=True)
        print(err_msg)
    finally:
        logger.info("运维月报类Jira工作项创建操作流程结束")
        logger.info("=" * 50 + "\n")


if __name__ == "__main__":
    create_monthly_opreport_issue()
