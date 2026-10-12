"""ECS CMD 运维指标月度聚合 -> aliyun_op_cmd_summary.csv

数据来源分工（2026-09 改版）：
- CPU/内存/磁盘 使用率(min/max/avg)及磁盘最大使用率(%)
    <- 读取 aliyun_get_ecs_cpu/memory/disk_metrics.py 的产物
      监控数据_<账号>/{cpu,memory,disk}_<实例名或实例ID>.csv
      （diskusage_utilization 等百分比指标，2 小时粒度，与月报图表同源同口径；
        读取时校验账期，文件缺失或账期不匹配记 N/A，不做任何兜底换算）
- 磁盘大小(GB)/磁盘剩余大小(GB)
    <- 仍调 CMS API 查 diskusage_used/free/total（字节，本地换算 GB；total 缺失时回退 used+free）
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
            logging.FileHandler(os.path.join(log_dir, 'aliyun_op_cmd.log'), encoding='utf-8'),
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
    config = configparser.ConfigParser()
    if not os.path.exists(config_path):
        logger.error(f"严重错误: 找不到配置文件 {config_path}")
    else:
        logger.info(f"成功加载配置文件: {config_path}")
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


def read_ecs_instances_from_op_csv() -> Dict[str, List[Dict]]:
    """读取 aliyun_ecs_op.csv，按账号分组存储实例信息"""
    op_file = os.path.join(DATA_DIR, 'aliyun_ecs_op.csv')
    accounts_instances = {}

    if not os.path.exists(op_file):
        logger.error(f"找不到ECS盘点文件: {op_file}，请先执行 aliyun_get_op_ecs.py")
        return accounts_instances

    with open(op_file, 'r', encoding='utf-8-sig') as f:
        reader = csv.DictReader(f)
        for row in reader:
            account = row.get('资源所属账号', '').strip()
            if not account:
                continue
            if account not in accounts_instances:
                accounts_instances[account] = []
            accounts_instances[account].append({
                'InstanceId': row.get('InstanceId', '').strip(),
                'InstanceName': row.get('InstanceName', '').strip()
            })

    total_instances = sum(len(v) for v in accounts_instances.values())
    logger.info(f"从 CSV 成功加载 {len(accounts_instances)} 个账号的 {total_instances} 台 ECS 实例。")
    return accounts_instances


def create_cms_client(creds) -> CmsClient:
    cfg = open_api_models.Config(
        access_key_id=creds.access_key_id,
        access_key_secret=creds.access_key_secret,
        security_token=creds.security_token
    )
    cfg.endpoint = 'metrics.cn-hangzhou.aliyuncs.com'
    return CmsClient(cfg)


def _split_range(start_time: str, end_time: str, days: int = 10) -> List[tuple]:
    """把查询窗口切成 <=days 天的子窗口 (2026-09-15, 与 int 版 aliyun_get_ecs_cmd.py 同步)。
    整月 300s×5盘 ≈ 4.5 万点, 远超 CMS 单次/翻页上限, 尾部盘符会被整段截断;
    配合 3600s 粒度 (10天×24点×N盘) 彻底避开截断。"""
    s = datetime.strptime(start_time, '%Y-%m-%d %H:%M:%S')
    e = datetime.strptime(end_time, '%Y-%m-%d %H:%M:%S')
    out = []
    cur = s
    while cur <= e:
        nxt = min(cur + timedelta(days=days) - timedelta(seconds=1), e)
        out.append((cur.strftime('%Y-%m-%d %H:%M:%S'), nxt.strftime('%Y-%m-%d %H:%M:%S')))
        cur = nxt + timedelta(seconds=1)
    return out


def query_metric_all_pages(cms_client: CmsClient, instance_id: str, metric_name: str, start_time: str, end_time: str, period: str = '300') -> \
List[Dict]:
    """查询指定指标的给定间隔数据，自动翻页直到取完全月数据"""
    all_datapoints = []
    cursor = None

    for _ in range(20):
        req = cms_models.DescribeMetricListRequest(
            namespace='acs_ecs_dashboard',
            metric_name=metric_name,
            period=period,
            length='1000',
            start_time=start_time,
            end_time=end_time,
            dimensions=json.dumps({'instanceId': instance_id}),
        )
        if cursor:
            req.cursor = cursor

        try:
            resp = cms_client.describe_metric_list(req)
            if resp.body.code != '200':
                logger.debug(f"实例 {instance_id} 查询指标 {metric_name} 失败/无数据: {resp.body.message}")
                break

            datapoints = json.loads(resp.body.datapoints or '[]')
            all_datapoints.extend(datapoints)

            cursor = resp.body.next_token
            if not cursor:
                break
        except Exception as e:
            logger.debug(f"API 请求异常 ({metric_name}): {e}")
            break

    return all_datapoints


def read_metrics_csv(account_dir: str, prefix: str, file_key: str, billing_cycle: str) -> List[Dict]:
    """读取 aliyun_get_ecs_*_metrics.py 的产物监控 CSV，过滤出目标账期的数据行。

    jira-ch 侧 metrics 脚本的文件名规则：<prefix>_<实例名或实例ID>.csv（不做非法字符清洗）。
    文件缺失或无目标账期数据 -> 返回 []（调用方记 N/A，不做 API 兜底）。
    """
    path = os.path.join(account_dir, f'{prefix}_{file_key}.csv')

    if not os.path.exists(path):
        logger.warning(f"监控数据文件不存在: {path}，该指标将记为 N/A"
                       f"（请确认已先执行 aliyun_get_ecs_*_metrics.py 且实例名一致）")
        return []

    rows = []
    with open(path, encoding='utf-8-sig') as f:
        for r in csv.DictReader(f):
            if (r.get('账期') or '').strip() == billing_cycle:
                rows.append(r)

    if not rows:
        logger.warning(f"监控数据文件 {path} 中没有账期 {billing_cycle} 的数据（可能是旧月文件），该指标将记为 N/A")
    return rows


def stats_from_rows(rows: List[Dict]) -> tuple:
    """从监控数据行计算 (最小, 最大, 平均) 使用率，保留 2 位小数；无有效数据记 N/A。

    各行 maximum/minimum 是 CMS 窗口内真实极值（7200s 窗口），
    月度极值 = 各行极值的极值，与 300s 粒度口径等价（窗口覆盖完整时）。
    """
    if not rows:
        return 'N/A', 'N/A', 'N/A'

    def _collect(col):
        vals = []
        for r in rows:
            raw = (r.get(col) or '').strip()
            try:
                v = float(raw)
            except ValueError:
                continue
            if v < 0:
                # 负值为 CMS agent 浮点噪声(非真实百分比), 统计时忽略, 不钳0不参与极值/均值
                continue
            vals.append(v)
        return vals

    mins, maxs, avgs = _collect('minimum'), _collect('maximum'), _collect('average')
    mn = f"{min(mins):.2f}" if mins else 'N/A'
    mx = f"{max(maxs):.2f}" if maxs else 'N/A'
    av = f"{sum(avgs) / len(avgs):.2f}" if avgs else 'N/A'
    return mn, mx, av


def disk_util_map_from_rows(rows: List[Dict]) -> Dict[str, float]:
    """从 disk_*.csv 按盘符聚合最大使用率(%)：取各行 maximum 的最大值。"""
    util = {}
    for r in rows:
        dev = (r.get('盘符') or '').strip() or 'unknown'
        try:
            v = float((r.get('maximum') or '').strip())
        except ValueError:
            continue
        util[dev] = max(util.get(dev, 0), v)
    return util


def aggregate_disk_stats(used_dps: List[Dict], free_dps: List[Dict], total_dps: List[Dict],
                         util_map: Dict[str, float]) -> Dict:
    """按盘符 (device) 聚合整月的磁盘状态。

    - SizeGB/FreeGB：**取上月最后一天的字节值** (时间戳最新的点, 2026-09-15 口径变更,
      与 int 版 aliyun_get_ecs_cmd.py 同步; 原为整月 used 最大/free 最小 -> 月末快照)。
      total 缺失时回退 used+free; 最后一天缺点的盘自动回退到最后一个有点的时刻
    - UsedPercent：来自 util_map（disk_*.csv 的 diskusage_utilization，与图表同源同口径），
      盘符不在 util_map 中记 'N/A'，不做字节比值兜底
      （Windows 实例上 agent 字节类指标可能上报异常，如 TDESMETIS01 E:\）
    """
    disk_map = {}

    def _ensure(dev):
        if dev not in disk_map:
            disk_map[dev] = {'used_ts': -1, 'used': 0, 'free_ts': -1,
                             'free': 0, 'total_ts': -1, 'total': 0}

    # 各指标分别取时间戳最新的点 (= 上月最后一天的快照)
    for dp in used_dps:
        dev = dp.get('device', dp.get('diskname', 'unknown'))
        _ensure(dev)
        ts = dp.get('timestamp', 0) or 0
        if ts >= disk_map[dev]['used_ts']:
            disk_map[dev]['used_ts'] = ts
            disk_map[dev]['used'] = dp.get('Maximum', dp.get('Average', dp.get('Minimum', 0))) or 0

    for dp in free_dps:
        dev = dp.get('device', dp.get('diskname', 'unknown'))
        _ensure(dev)
        ts = dp.get('timestamp', 0) or 0
        if ts >= disk_map[dev]['free_ts']:
            disk_map[dev]['free_ts'] = ts
            disk_map[dev]['free'] = dp.get('Maximum', dp.get('Average', dp.get('Minimum', 0))) or 0

    for dp in total_dps:
        dev = dp.get('device', dp.get('diskname', 'unknown'))
        _ensure(dev)
        ts = dp.get('timestamp', 0) or 0
        if ts >= disk_map[dev]['total_ts']:
            disk_map[dev]['total_ts'] = ts
            disk_map[dev]['total'] = dp.get('Maximum', dp.get('Average', dp.get('Minimum', 0))) or 0

    formatted_disks = {}
    for dev, stats in disk_map.items():
        used_gb = stats['used'] / (1024 ** 3)
        free_gb = stats['free'] / (1024 ** 3)
        total_gb = stats['total'] / (1024 ** 3) if stats['total_ts'] >= 0 else used_gb + free_gb

        # 【修改点】最大使用率 = disk_*.csv 中该盘符的整月 Maximum，不做字节比值兜底
        if dev in util_map:
            used_percent = f"{util_map[dev]:.2f}"
        else:
            used_percent = 'N/A'
            logger.warning(f"盘符 {dev} 在 disk_*.csv 中无使用率数据，最大使用率记为 N/A（不做字节比值兜底）")

        formatted_disks[dev] = {
            'SizeGB': f"{total_gb:.2f}",
            'FreeGB': f"{free_gb:.2f}",
            'UsedPercent': used_percent
        }

    return formatted_disks


def main():
    logger.info("=" * 40)
    logger.info("🚀 开始执行 全局 ECS [CMD运维指标] (上月5分钟间隔) 拉取聚合任务...")

    config = read_config()
    start_time, end_time, billing_cycle = get_last_month_range()

    logger.info(f"📅 统计账期为: {billing_cycle}")
    logger.info(f"⏰ 查询时间范围: {start_time} 至 {end_time}")

    accounts_instances = read_ecs_instances_from_op_csv()
    if not accounts_instances:
        logger.error("🛑 无任何待处理实例，脚本终止。")
        return

    # 【修改点】更新输出 CSV 表头
    out_file = os.path.join(DATA_DIR, 'aliyun_op_cmd_summary.csv')
    fields = [
        '账期', '资源所属账号', 'InstanceId', 'InstanceName',
        'CPU最小使用率(%)', 'CPU最大使用率(%)', 'CPU平均使用率(%)',
        '内存最小使用率(%)', '内存最大使用率(%)', '内存平均使用率(%)',
        '盘符', '磁盘大小(GB)', '磁盘剩余大小(GB)', '磁盘最大使用率（%)'
    ]

    with open(out_file, 'w', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()

        role_sections = [s for s in config.sections() if s.startswith('aliyun-')]
        for role_section in role_sections:
            target_account = config.get(role_section, 'role_session_name', fallback='')
            if target_account not in accounts_instances:
                continue

            logger.info(
                f"\n{'─' * 30}\n🔍 正在处理账号: {target_account} (共 {len(accounts_instances[target_account])} 台)\n{'─' * 30}")
            try:
                creds, role_session_name = get_sts_credentials(config, role_section)
                cms_client = create_cms_client(creds)

                for inst in accounts_instances[target_account]:
                    iid = inst['InstanceId']
                    iname = inst['InstanceName']
                    logger.info(f"  📊 聚合数据中 -> {iname} ({iid})")

                    # ---- 使用率(min/max/avg)及磁盘最大使用率：读 aliyun_get_ecs_*_metrics.py 产物 ----
                    account_dir = os.path.join(DATA_DIR, f'监控数据_{target_account}')
                    # jira-ch metrics 脚本文件名规则：实例名为空回退用实例ID，不做非法字符清洗
                    file_key = iname or iid

                    cpu_rows = read_metrics_csv(account_dir, 'cpu', file_key, billing_cycle)
                    c_min, c_max, c_avg = stats_from_rows(cpu_rows)

                    mem_rows = read_metrics_csv(account_dir, 'memory', file_key, billing_cycle)
                    m_min, m_max, m_avg = stats_from_rows(mem_rows)

                    disk_rows = read_metrics_csv(account_dir, 'disk', file_key, billing_cycle)
                    util_map = disk_util_map_from_rows(disk_rows)

                    # ---- 磁盘大小/剩余大小：仍调字节指标 API（本地换算 GB） ----
                    # 2026-09-15: 改 3600s 粒度 + 10天分段 (与 int 版同步)。
                    # 原 300s 整月一次查询数据量超 CMS 上限, 尾部盘符被截断 -> 'N/A'/NaN。
                    disk_used_dps, disk_free_dps, disk_total_dps = [], [], []
                    for ds, de in _split_range(start_time, end_time, 10):
                        disk_used_dps += query_metric_all_pages(cms_client, iid, 'diskusage_used', ds, de, period='3600')
                        disk_free_dps += query_metric_all_pages(cms_client, iid, 'diskusage_free', ds, de, period='3600')
                        disk_total_dps += query_metric_all_pages(cms_client, iid, 'diskusage_total', ds, de, period='3600')

                    disk_stats = aggregate_disk_stats(disk_used_dps, disk_free_dps, disk_total_dps, util_map)

                    # 补齐只在 disk_*.csv 中出现的盘符（字节指标缺失但使用率有数据的盘）
                    for dev, v in util_map.items():
                        if dev not in disk_stats:
                            disk_stats[dev] = {'SizeGB': 'N/A', 'FreeGB': 'N/A', 'UsedPercent': f"{v:.2f}"}

                    if not disk_stats:
                        writer.writerow({
                            '账期': billing_cycle, '资源所属账号': target_account,
                            'InstanceId': iid, 'InstanceName': iname,
                            'CPU最小使用率(%)': c_min, 'CPU最大使用率(%)': c_max, 'CPU平均使用率(%)': c_avg,
                            '内存最小使用率(%)': m_min, '内存最大使用率(%)': m_max, '内存平均使用率(%)': m_avg,
                            '盘符': 'N/A', '磁盘大小(GB)': 'N/A', '磁盘剩余大小(GB)': 'N/A', '磁盘最大使用率（%)': 'N/A'
                        })
                    else:
                        for dev, stat in disk_stats.items():
                            writer.writerow({
                                '账期': billing_cycle, '资源所属账号': target_account,
                                'InstanceId': iid, 'InstanceName': iname,
                                'CPU最小使用率(%)': c_min, 'CPU最大使用率(%)': c_max, 'CPU平均使用率(%)': c_avg,
                                '内存最小使用率(%)': m_min, '内存最大使用率(%)': m_max, '内存平均使用率(%)': m_avg,
                                '盘符': dev,
                                '磁盘大小(GB)': stat['SizeGB'],
                                '磁盘剩余大小(GB)': stat['FreeGB'],
                                '磁盘最大使用率（%)': stat['UsedPercent']
                            })

            except Exception as e:
                logger.error(f"账号 {target_account} 处理失败: {e}", exc_info=True)

    logger.info(f"\n✅ 聚合任务处理完成！汇总数据已保存至: {out_file}")


if __name__ == '__main__':
    main()