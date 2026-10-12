# -*- coding: utf-8 -*-
"""NAS 容量指标采集 (云监控 CMS, 按文件系统逐个查询).

与 aliyun_get_ecs_disk_metrics.py 同构: STS AssumeRole + CMS DescribeMetricList.
指标 (Namespace=acs_nas, 维度 fileSystemId, 单位 Byte):
  - AlignedSize           通用型NAS数据量(不含低频/归档)  == 控制台"通用NAS数据量"
  - SecondaryAlignedSize  低频介质数据量
文件系统清单来自 jira/config/opreport_sap_nas.csv (由 aliyun_get_nas_filesystems.py 枚举后填入).

输出: ../../jira/data/监控数据_<账号>/nas_<指标名>_<CSV名>.csv
字段: 账期, 资源所属账号, FileSystemId, 挂载点, timestamp, average, maximum, minimum
依赖: alibabacloud_cms20190101 + alibabacloud_sts20150401 (与既有 FC 层一致, 无需新增包)
"""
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
import re
import pandas as pd
from datetime import datetime, timedelta

NAS_METRICS = ['AlignedSize', 'SecondaryAlignedSize']   # 单位 Byte


def init_logger():
    log_dir = os.path.normpath(os.path.join(os.path.dirname(__file__), '../../jira/log'))
    os.makedirs(log_dir, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[
            logging.FileHandler(os.path.join(log_dir, 'nas_metrics.log'), encoding='utf-8'),
            logging.StreamHandler()
        ]
    )
    return logging.getLogger(__name__)


logger = init_logger()
DATA_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), '../../jira/data'))


def get_last_month_range():
    today = datetime.today()
    year, month = (today.year, today.month - 1) if today.month > 1 else (today.year - 1, 12)
    start = datetime(year, month, 1, 0, 0, 0)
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


def load_nas_config() -> 'pd.DataFrame':
    """NAS 文件系统配置: 资源所属账号, 挂载点, CSV名, FileSystemId."""
    cfg = os.path.join(DATA_DIR, '..', 'config', 'opreport_sap_nas.csv')
    cfg = os.path.normpath(cfg)
    if not os.path.exists(cfg):
        logger.warning(f"NAS 配置不存在: {cfg}, 跳过 NAS 采集")
        return pd.DataFrame()
    df = pd.read_csv(cfg, encoding='utf-8-sig')
    df = df.dropna(subset=['FileSystemId'])
    df = df[df['FileSystemId'].astype(str).str.strip() != '']
    logger.info(f"NAS 配置: {len(df)} 条挂载点")
    return df


def create_cms_client(creds) -> CmsClient:
    cfg = open_api_models.Config(
        access_key_id=creds.access_key_id,
        access_key_secret=creds.access_key_secret,
        security_token=creds.security_token
    )
    cfg.endpoint = 'metrics.cn-hangzhou.aliyuncs.com'
    return CmsClient(cfg)


def query_nas_metrics(cms_client: CmsClient, file_system_id: str, metric_name: str,
                      start_time: str, end_time: str) -> list:
    """查询单个文件系统的 NAS 容量指标, 自动翻页."""
    all_datapoints = []
    cursor = None
    for _ in range(200):
        req = cms_models.DescribeMetricListRequest(
            namespace='acs_nas',
            metric_name=metric_name,
            period='7200',
            start_time=start_time,
            end_time=end_time,
            dimensions=json.dumps({'fileSystemId': file_system_id}),
        )
        if cursor:
            req.cursor = cursor
        resp = cms_client.describe_metric_list(req)
        body = resp.body
        if body.code != '200':
            logger.error(f"文件系统 {file_system_id} {metric_name} 查询失败: {body.message}")
            break
        datapoints = json.loads(body.datapoints or '[]')
        all_datapoints.extend(datapoints)
        cursor = body.next_token
        if not cursor:
            break
    return all_datapoints


def dp_value(dp: dict) -> str:
    """NAS 容量指标 Statistics=Value; 兼容 Average 字段."""
    v = dp.get('Value', dp.get('Average', ''))
    return '' if v is None else v


def write_nas_csv(account_dir: str, role_session_name: str, row: dict, metric_name: str,
                  billing_cycle: str, datapoints: list) -> str:
    """每个 (挂载点, 指标) 写一个 CSV: nas_{metric}_{CSV名}.csv"""
    csv_name = str(row.get('CSV名', '') or '').strip() or str(row['FileSystemId'])
    fields = ['账期', '资源所属账号', 'FileSystemId', '挂载点', 'timestamp', 'average', 'maximum', 'minimum']
    out = os.path.join(account_dir, f'nas_{metric_name}_{csv_name}.csv')
    with open(out, 'w', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for dp in datapoints:
            writer.writerow({
                '账期': billing_cycle,
                '资源所属账号': role_session_name,
                'FileSystemId': row['FileSystemId'],
                '挂载点': row.get('挂载点', ''),
                'timestamp': dp.get('timestamp', ''),
                'average': dp_value(dp),
                'maximum': dp.get('Maximum', ''),
                'minimum': dp.get('Minimum', ''),
            })
    return out


def main():
    config = read_config()
    start_time, end_time, billing_cycle = get_last_month_range()
    nas_cfg = load_nas_config()
    if nas_cfg.empty:
        print('⚠️ NAS 配置为空, 无采集任务。')
        return

    total = 0
    for role_section in [s for s in config.sections() if s.startswith('aliyun-')]:
        role_session_name = config.get(role_section, 'role_session_name', fallback='')
        rows = nas_cfg[nas_cfg['资源所属账号'].astype(str).str.strip() == role_session_name]
        if rows.empty:
            continue
        logger.info(f"\n{'─' * 30}\n处理角色: {role_section} ({len(rows)} 挂载点)\n{'─' * 30}")
        try:
            creds, role_session_name = get_sts_credentials(config, role_section)
            account_dir = os.path.join(DATA_DIR, f'监控数据_{role_session_name}')
            os.makedirs(account_dir, exist_ok=True)
            cms_client = create_cms_client(creds)
            for _, row in rows.iterrows():
                fsid = str(row['FileSystemId']).strip()
                mount = str(row.get('挂载点', '') or '').strip()
                for metric in NAS_METRICS:
                    datapoints = query_nas_metrics(cms_client, fsid, metric, start_time, end_time)
                    out = write_nas_csv(account_dir, role_session_name, row, metric, billing_cycle, datapoints)
                    logger.info(f"  {mount} ({fsid}) {metric}: {len(datapoints)} 条 -> {out}")
                    total += len(datapoints)
        except Exception as e:
            logger.error(f"角色 {role_section} 处理失败: {e}", exc_info=True)

    print(f"\n✅ 处理完成！总计写入 {total} 条 NAS 指标数据。")


if __name__ == '__main__':
    main()
