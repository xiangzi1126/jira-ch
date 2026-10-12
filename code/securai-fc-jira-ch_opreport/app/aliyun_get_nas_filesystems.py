# -*- coding: utf-8 -*-
"""枚举指定账号的 NAS 文件系统清单 (本地运维工具, 不进 FC start.py 链路).

用途: 为 jira/config/opreport_sap_nas.csv 提供 FileSystemId (月报 NAS 采集用).
依赖: alibabacloud_nas20170626 + alibabacloud_sts20150401 (FC 层无 NAS SDK, 仅本地跑).

用法:
    python aliyun_get_nas_filesystems.py                # 全部 aliyun-* 角色
    python aliyun_get_nas_filesystems.py unicharm_china # 仅指定 role_session_name
"""
import os
import re
import sys
import configparser

from alibabacloud_sts20150401.client import Client as StsClient
from alibabacloud_sts20150401.models import AssumeRoleRequest
from alibabacloud_tea_openapi import models as open_api_models
from alibabacloud_nas20170626.client import Client as NasClient
from alibabacloud_nas20170626 import models as nas_models

DATA_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), '../../jira/data'))

REGIONS = ['cn-hangzhou', 'cn-shanghai', 'cn-qingdao', 'cn-beijing', 'cn-shenzhen',
           'cn-zhangjiakou', 'cn-hongkong', 'ap-northeast-1', 'us-west-1']


def read_config():
    config_path = os.path.normpath(os.path.join(os.path.dirname(__file__), '../../jira/config/aliyun_config.ini'))
    config = configparser.ConfigParser()
    config.read(config_path, encoding='utf-8')
    return config


def get_sts_credentials(config, role_section: str):
    ak_id = config.get('aliyun', 'access_key_id')
    ak_secret = config.get('aliyun', 'access_key_secret')
    role_arn = config.get(role_section, 'role_arn')
    role_session_name = config.get(role_section, 'role_session_name')
    api_safe_name = re.sub(r'[^a-zA-Z0-9.\-_]', '_', role_session_name)[:64] or 'nas_probe'
    sts_cfg = open_api_models.Config(access_key_id=ak_id, access_key_secret=ak_secret)
    sts_cfg.endpoint = 'sts.aliyuncs.com'
    resp = StsClient(sts_cfg).assume_role(AssumeRoleRequest(
        role_arn=role_arn, role_session_name=api_safe_name, duration_seconds=3600))
    return resp.body.credentials


def create_nas_client(creds, region: str) -> NasClient:
    cfg = open_api_models.Config(
        access_key_id=creds.access_key_id,
        access_key_secret=creds.access_key_secret,
        security_token=creds.security_token)
    cfg.endpoint = f'nas.{region}.aliyuncs.com'
    return NasClient(cfg)


def main():
    config = read_config()
    only = sys.argv[1] if len(sys.argv) > 1 else None
    sections = [s for s in config.sections() if s.startswith('aliyun-')]
    for section in sections:
        name = config.get(section, 'role_session_name', fallback='')
        if only and name != only:
            continue
        print(f'\n===== {section} ({name}) =====')
        try:
            creds = get_sts_credentials(config, section)
        except Exception as e:
            print(f'  STS 失败: {e}')
            continue
        found_any = False
        for region in REGIONS:
            try:
                nas = create_nas_client(creds, region)
                resp = nas.describe_file_systems(nas_models.DescribeFileSystemsRequest(
                    page_number=1, page_size=100))
                fss = (resp.body.file_systems or {}).file_system or []
            except Exception:
                continue
            for fs in fss:
                found_any = True
                print(f"  [{region}] {fs.file_system_id}  type={fs.file_system_type} "
                      f"storage={fs.storage_type}  desc={fs.description!r} "
                      f"metered={getattr(fs, 'metered_size', None)}")
                try:
                    mt_resp = nas.describe_mount_targets(nas_models.DescribeMountTargetsRequest(
                        file_system_id=fs.file_system_id))
                    targets = (mt_resp.body.mount_targets or {}).mount_target or []
                    for mt in targets:
                        print(f"      mount: {mt.mount_target_domain} vsw={mt.vsw_id}")
                except Exception as e:
                    print(f'      mount targets 查询失败: {e}')
        if not found_any:
            print('  (无 NAS 文件系统)')


if __name__ == '__main__':
    main()
