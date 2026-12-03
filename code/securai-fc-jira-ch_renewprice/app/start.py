import subprocess
import sys
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
import json

# ===================== 核心配置 =====================
SERVER_PORT = 1000
SERVER_HOST = "0.0.0.0"


def run_script(script_name):
    """执行单个 Python 脚本"""
    print(f"\n{'=' * 20} 正在开始执行: {script_name} {'=' * 20}")
    try:
        subprocess.run(
            [sys.executable, script_name],
            check=True,
            text=True
        )
        print(f"✅ 执行成功: {script_name}")
        return True
    except Exception as e:
        print(f"❌ 执行失败: {script_name}, 错误: {str(e)}")
        return False


def check_confirm_balance_csv_has_data():
    """检查 jira_get_confirm_balance_issue.csv 是否有数据行（除表头外）"""
    import csv
    current_dir = os.path.dirname(os.path.abspath(__file__))
    csv_path = os.path.normpath(os.path.join(current_dir, '../../jira/data/jira_get_confirm_balance_issue.csv'))

    if not os.path.exists(csv_path):
        return False

    try:
        with open(csv_path, 'r', encoding='utf-8') as f:
            reader = csv.reader(f)
            next(reader, None)  # 跳过表头
            for row in reader:
                if row and any(cell.strip() for cell in row):
                    return True
    except Exception:
        return False

    return False


def remove_current_month_renewal_price(current_dir=None):
    """删除本月的续费询价文件（重新生成最新数据用于对比）

    注意：这是每次运行的第一步，【创建流程】与【更新状态流程】两条分支都会执行，
    不能只在其中一条分支里删除。
    """
    from datetime import datetime as _dt
    if current_dir is None:
        current_dir = os.path.dirname(os.path.abspath(__file__))

    target_month = f"{_dt.now().year}-{_dt.now().month:02d}"
    data_dir = os.path.normpath(os.path.join(current_dir, '../../jira/data'))
    renewal_csv = os.path.join(data_dir, f'aliyun_renewal_price_{target_month}.csv')

    print(f"🔍 检查本月续费询价文件: {renewal_csv}")
    try:
        if os.path.exists(renewal_csv):
            os.remove(renewal_csv)
            print(f"🗑️ 已删除旧续费询价文件: {renewal_csv}")
        else:
            print(f"ℹ️ 文件不存在，无需删除: {renewal_csv}")
    except Exception as e:
        print(f"⚠️ 删除文件失败: {renewal_csv}, 错误: {str(e)}")


def task_logic():

    current_dir = os.path.dirname(os.path.abspath(__file__))

    # 第一步：无论走哪条流程分支，都先删除本月旧的续费询价文件
    remove_current_month_renewal_price(current_dir)

    # 再执行确认余额工单查询
    get_confirm_balance_script = os.path.join(current_dir, "jira_get_confirm_balance_issue.py")
    if not os.path.exists(get_confirm_balance_script):
        return {"code": 500, "msg": f"找不到脚本: {get_confirm_balance_script}"}
    if not run_script(get_confirm_balance_script):
        return {"code": 500, "msg": f"脚本执行中断: {get_confirm_balance_script}"}

    # 根据查询结果判断分支
    has_data = check_confirm_balance_csv_has_data()

    if has_data:
        # 本月已有确认余额工单 → 走更新状态流程
        print("📋 检测到本月已存在确认余额工单，执行更新状态流程...")
        scripts_to_run = [
            os.path.join(current_dir, "jira_get_resale_business_details.py"),
            os.path.join(current_dir, "jira_get_account.py"),
            os.path.join(current_dir, "jira_get_request_type.py"),
            os.path.join(current_dir, "aliyun_query_balance.py"),
            os.path.join(current_dir, "aliyun_get_renewal_endtime.py"),
            os.path.join(current_dir, "jira_get_renewal_issues.py"),
            os.path.join(current_dir, "jira_get_renewal_sub_issues.py"),
            os.path.join(current_dir, "jira_create_renewal_issue.py"),
            os.path.join(current_dir, "jira_get_renewal_issues.py"),
            os.path.join(current_dir, "jira_get_renewal_sub_issues.py"),
            os.path.join(current_dir, "aliyun_get_ecs_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_rds_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_kvstore_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_oss_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_slb_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_eip_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_cbs_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_cbn_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_vpn_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_waf_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_sas_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_cmj_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_hcssgw_cache_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_idaas_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_dbaudit_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_pconn_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_bastionhost_renewal_price.py"),
            os.path.join(current_dir, "aliyun_patch_missing_price.py"),
        #    os.path.join(current_dir, "jira_upstat_confirm_balance_issue.py")
        ]
    else:
        # 本月无确认余额工单 → 走创建流程
        print("📋 本月暂无确认余额工单，执行创建流程...")
        scripts_to_run = [
            os.path.join(current_dir, "jira_get_resale_business_details.py"),
            os.path.join(current_dir, "jira_get_account.py"),
            os.path.join(current_dir, "jira_get_request_type.py"),
            os.path.join(current_dir, "aliyun_query_balance.py"),
            os.path.join(current_dir, "aliyun_get_renewal_endtime.py"),
            os.path.join(current_dir, "jira_get_renewal_issues.py"),
            os.path.join(current_dir, "jira_get_renewal_sub_issues.py"),
            os.path.join(current_dir, "jira_create_renewal_issue.py"),
            os.path.join(current_dir, "jira_get_renewal_issues.py"),
            os.path.join(current_dir, "jira_get_renewal_sub_issues.py"),
            os.path.join(current_dir, "aliyun_get_ecs_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_rds_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_kvstore_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_oss_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_slb_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_eip_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_cbs_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_cbn_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_vpn_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_waf_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_sas_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_cmj_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_hcssgw_cache_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_idaas_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_dbaudit_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_pconn_renewal_price.py"),
            os.path.join(current_dir, "aliyun_get_bastionhost_renewal_price.py"),
            os.path.join(current_dir, "aliyun_patch_missing_price.py"),
        #    os.path.join(current_dir, "jira_create_confirm_balance_issue.py")
        ]

    for script in scripts_to_run:
        if not os.path.exists(script):
            return {"code": 500, "msg": f"找不到脚本: {script}"}
        if not run_script(script):
            return {"code": 500, "msg": f"脚本执行中断: {script}"}

    return {"code": 200, "msg": "所有任务执行成功"}


# ===================== HTTP Server 逻辑 =====================
class RequestHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        """处理健康检查"""
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"status": "ok"}).encode())

    def do_POST(self):
        """FC 触发器调用时执行"""
        print("📥 收到触发请求，开始执行任务...")
        result = task_logic()

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(result).encode())


def start_server():
    server = HTTPServer((SERVER_HOST, SERVER_PORT), RequestHandler)
    print(f"📡 Server started on port {SERVER_PORT}...")
    server.serve_forever()


if __name__ == "__main__":
    start_server()