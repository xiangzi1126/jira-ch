from alibabacloud_sts20150401.client import Client as StsClient
from alibabacloud_sts20150401.models import AssumeRoleRequest
from alibabacloud_tea_openapi import models as open_api_models
from alibabacloud_cms20190101.client import Client as CmsClient
from alibabacloud_cms20190101 import models as cms_models
import configparser
import os
import csv
import json
import logging
import re  # 用于清洗 RoleSessionName
from datetime import datetime, timedelta
from typing import List, Dict


def init_logger():
    log_dir = os.path.normpath(os.path.join(os.path.dirname(__file__), '../../jira/log'))
    os.makedirs(log_dir, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[
            logging.FileHandler(os.path.join(log_dir, 'ecs_disk_metrics.log'), encoding='utf-8'),
            logging.StreamHandler()
        ]
    )
    return logging.getLogger(__name__)


logger = init_logger()
DATA_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), '../../jira/data'))


def get_last_month_range():
    today = datetime.today()
    # 上月年份和月份
    year, month = (today.year, today.month - 1) if today.month > 1 else (today.year - 1, 12)
    start = datetime(year, month, 1, 0, 0, 0)
    # 上月最后一天：本月1日减1秒
    end = datetime(today.year, today.month, 1) - timedelta(seconds=1)
    billing_cycle = f'{year}-{month:02d}'
    return start.strftime('%Y-%m-%d %H:%M:%S'), end.strftime('%Y-%m-%d %H:%M:%S'), billing_cycle


def read_config():
    config_path = os.path.normpath(os.path.join(os.path.dirname(__file__), '../../jira/config/aliyun_config.ini'))
    if not os.path.exists(config_path):
        logger.error(f"配置文件不存在: {config_path}")
        raise FileNotFoundError(config_path)
    config = configparser.ConfigParser()
    config.read(config_path, encoding='utf-8')
    return config


def get_sts_credentials(config, role_section: str):
    ak_id = config.get('aliyun', 'access_key_id')
    ak_secret = config.get('aliyun', 'access_key_secret')
    role_arn = config.get(role_section, 'role_arn')
    role_session_name = config.get(role_section, 'role_session_name')
    # 清洗 RoleSessionName 以符合阿里云规范(仅字母、数字、.-_)，原始名仍用于后续展示与匹配
    api_safe_name = re.sub(r'[^a-zA-Z0-9.\-_]', '_', role_session_name)
    if len(api_safe_name) < 2:
        api_safe_name = f"Session_{api_safe_name}"
    api_safe_name = api_safe_name[:64]

    sts_cfg = open_api_models.Config(access_key_id=ak_id, access_key_secret=ak_secret)
    sts_cfg.endpoint = 'sts.aliyuncs.com'
    resp = StsClient(sts_cfg).assume_role(AssumeRoleRequest(
        role_arn=role_arn, role_session_name=api_safe_name, duration_seconds=3600
    ))
    return resp.body.credentials, role_session_name


def get_ecs_instance_info_from_op_csv(role_session_name: str) -> Dict[str, str]:
    """从 aliyun_ecs_op.csv 中提取该角色的ECS实例ID和资源名称的映射字典"""
    op_file = os.path.join(DATA_DIR, 'aliyun_ecs_op.csv')
    if not os.path.exists(op_file):
        logger.warning(f"  [跳过] ECS盘点文件不存在: {op_file}，请先执行 aliyun_get_op_ecs.py")
        return {}

    instance_info = {}
    with open(op_file, encoding='utf-8-sig') as f:
        for row in csv.DictReader(f):
            if row.get('资源所属账号') == role_session_name:
                rid = row.get('InstanceId', '').strip()
                rname = row.get('InstanceName', '').strip()

                if not rname:
                    rname = rid

                if rid and rid not in instance_info:
                    instance_info[rid] = rname

    if not instance_info:
        logger.warning(f"  [跳过] 在 aliyun_ecs_op.csv 中，未发现属于 [{role_session_name}] 的 ECS 资源记录。")
    else:
        logger.info(f"  [{role_session_name}] 从盘点文件提取到 {len(instance_info)} 个ECS实例")

    return instance_info


def load_allowed_accounts() -> set:
    """从 jira_get_op_account.csv 读取允许查询的账号(资源所属账号)集合;
    文件缺失时返回空集,调用方据此放行全部角色。"""
    op_account_file = os.path.join(DATA_DIR, 'jira_get_op_account.csv')
    if not os.path.exists(op_account_file):
        logger.warning(f"账号清单文件不存在: {op_account_file},将查询全部角色")
        return set()
    accounts = set()
    with open(op_account_file, encoding='utf-8-sig') as f:
        for row in csv.DictReader(f):
            acc = row.get('资源所属账号', '').strip()
            if acc:
                accounts.add(acc)
    logger.info(f"账号白清单: {len(accounts)} 个 -> {sorted(accounts)}")
    return accounts


def create_cms_client(creds) -> CmsClient:
    cfg = open_api_models.Config(
        access_key_id=creds.access_key_id,
        access_key_secret=creds.access_key_secret,
        security_token=creds.security_token
    )
    cfg.endpoint = 'metrics.cn-hangzhou.aliyuncs.com'
    return CmsClient(cfg)


def query_disk_metrics(cms_client: CmsClient, instance_id: str, start_time: str, end_time: str) -> List[Dict]:
    """查询单个实例的磁盘使用率，自动翻页;不传 device,返回该实例所有磁盘的数据"""
    all_datapoints = []
    cursor = None

    for _ in range(200):
        req = cms_models.DescribeMetricListRequest(
            namespace='acs_ecs_dashboard',
            metric_name='diskusage_utilization',
            period='7200',
            start_time=start_time,
            end_time=end_time,
            dimensions=json.dumps({'instanceId': instance_id}),
        )
        if cursor:
            req.cursor = cursor

        resp = cms_client.describe_metric_list(req)
        body = resp.body

        if body.code != '200':
            logger.error(f"实例 {instance_id} 查询失败: {body.message}")
            break

        datapoints = json.loads(body.datapoints or '[]')
        all_datapoints.extend(datapoints)

        cursor = body.next_token
        if not cursor:
            break

    return all_datapoints


def write_instance_csv(account_dir: str, instance_id: str, instance_name: str,
                       billing_cycle: str, role_session_name: str, datapoints: List[Dict]):
    """每个实例写一个CSV文件;文件名用实例名称(名称为空时回退用实例ID)。
    磁盘指标每条数据点带盘符(device),同一实例多个磁盘合并写入同一文件。"""
    file_key = instance_name or instance_id
    fields = ['账期', '资源所属账号', '资源id', '资源名称', '盘符', 'timestamp', 'average', 'maximum', 'minimum']
    out = os.path.join(account_dir, f'disk_{file_key}.csv')
    with open(out, 'w', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for dp in datapoints:
            writer.writerow({
                '账期': billing_cycle,
                '资源所属账号': role_session_name,
                '资源id': instance_id,
                '资源名称': instance_name,
                '盘符': dp.get('device', dp.get('diskname', '')),
                'timestamp': dp.get('timestamp', ''),
                'average': dp.get('Average', ''),
                'maximum': dp.get('Maximum', ''),
                'minimum': dp.get('Minimum', ''),
            })
    return out


def main():
    config = read_config()
    role_sections = [s for s in config.sections() if s.startswith('aliyun-')]
    start_time, end_time, billing_cycle = get_last_month_range()
    allowed = load_allowed_accounts()

    total = 0
    for role_section in role_sections:
        role_session_name = config.get(role_section, 'role_session_name', fallback='')
        if allowed and role_session_name not in allowed:
            continue
        logger.info(f"\n{'─' * 30}\n处理角色: {role_section}\n{'─' * 30}")
        try:
            creds, role_session_name = get_sts_credentials(config, role_section)
            instances = get_ecs_instance_info_from_op_csv(role_session_name)
            if not instances:
                continue

            # 文件夹：../../jira/data/监控数据_<账号>/
            account_dir = os.path.join(DATA_DIR, f'监控数据_{role_session_name}')
            os.makedirs(account_dir, exist_ok=True)

            cms_client = create_cms_client(creds)
            for instance_id, instance_name in instances.items():
                logger.info(f"  查询实例: {instance_id} ({instance_name})")
                datapoints = query_disk_metrics(cms_client, instance_id, start_time, end_time)
                out = write_instance_csv(account_dir, instance_id, instance_name, billing_cycle, role_session_name, datapoints)
                logger.info(f"    写入 {len(datapoints)} 条 -> {out}")
                total += len(datapoints)

        except Exception as e:
            logger.error(f"角色 {role_section} 处理失败: {e}", exc_info=True)

    print(f"\n✅ 处理完成！总计写入 {total} 条指标数据。")


if __name__ == '__main__':
    main()
