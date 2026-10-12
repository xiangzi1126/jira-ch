# -*- coding: utf-8 -*-
"""jira-ch 运维月报自动生成 (中文+日文双版本).

参考 jira-int 的 make_monthly_opreport_TSIINFRA.py + DEV_WORKFLOW.md.
- 读 config/opreport_names.csv + config/opreport_hosts.csv (白名单=总评页服务器名).
- 每个东芝项目生成 中文(运维月报模板.xlsx) + 日文(运维月报模板JP.xlsx) 两份; 尤妮佳PLS仅中文.
- 白名单规则: 总评页服务器名不包含的告警/资源图表都不记录.
- 纯 openpyxl (FC 无 Excel), 模板0公式, 保留合并单元格, 定位填入+safe_insert_rows.

已知数据源缺口(v1 用 CSV 字段 best-effort, 待用户确认):
  1. 告警文案(概要/告警内容/事件汇总)人工月报是中日手写, CSV 备注/告警简述/告警原因 仅单语且不完整.
  2. TCHFABS 的 6/8 intra-mart 告警未在 jira_get_alert.csv 中.
  3. tch-prod-rds-sqlserver (RDS) 资源值无 ECS/cmd 数据源.
"""
import os
import re
import glob
import math
import calendar
import logging
import zipfile
import shutil
import pandas as pd
from openpyxl import load_workbook
from openpyxl.chart import BarChart, ScatterChart, Series, Reference
from openpyxl.chart.legend import Legend
from openpyxl.chart.axis import ChartLines
from openpyxl.chart.marker import Marker
from openpyxl.chart.layout import Layout, ManualLayout
from openpyxl.chart.shapes import GraphicalProperties
from openpyxl.chart.text import RichText
from openpyxl.chart.plotarea import DataTable
from openpyxl.drawing.line import LineProperties
from openpyxl.drawing.text import Paragraph, ParagraphProperties, CharacterProperties, RichTextProperties
from openpyxl.drawing.spreadsheet_drawing import TwoCellAnchor, AnchorMarker
from openpyxl.styles import Font, Border, Side, Alignment
from openpyxl.utils.datetime import to_excel
from datetime import datetime, timedelta
from dateutil.relativedelta import relativedelta

DATA_FONT = {
    'CN': Font(name='Microsoft YaHei', size=10),   # 中文告警插入行用微软雅黑
    'JP': Font(name='MS PGothic', size=10),
}

# 2-1 告警件数行 (字号 12)
ALERT_COUNT_FONT = {
    'CN': Font(name='Microsoft YaHei', size=12),
    'JP': Font(name='MS PGothic', size=12),
}

# 资源表数据格式 (用户要求): 所有边框 + 居中 + Microsoft YaHei UI 10
_THIN = Side(style='thin')
RES_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)
RES_ALIGN = Alignment(horizontal='center', vertical='center', wrap_text=True)
RES_FONT = Font(name='Microsoft YaHei UI', size=10)

TEMPLATE_CN = '运维月报模板.xlsx'
TEMPLATE_JP = '运维月报模板JP.xlsx'

SHEETS = {
    'CN': {'cover': '封面', 'summary': '总评1-7', 'cpu': '资源 (CPU)', 'memory': '资源 (Memory)',
           'disk': '资源 (Disk)', 'trend': '推移'},
    'JP': {'cover': '表紙', 'summary': '総評1-7', 'cpu': 'リソース (CPU)', 'memory': 'リソース (Memory)',
           'disk': 'リソース (Disk )', 'trend': '推移'},
}

# 総評 LAYOUT (当前模板固定行号; CN/JP 不同). 检测/事件/资源表在 expl(2-2説明) 下方,
# 它们的行插入不移动 alert_count/expl (在其上方), 故图表用 overview offset.
LAYOUT = {
    'CN': {
        'greeting_row': 1, 'overview_row': 4, 'alert_count_row': 7, 'expl_row': 29,
        'detection_row': 31, 'incident_row': 34, 'table_header_row': 38, 'server_row': 44,
        'env_text': '生产环境',
        'no_alert_overview': '各服务器上均未发现异常，系统整体运行稳定。',
        'no_alert_detection': '系统运行平稳，未见异常。',
        'no_alert_incident': '系统运行平稳，未见异常。',
        'alert_count_fmt': '2-1告警件数：{n}件',
    },
    'JP': {
        'greeting_row': 2, 'overview_row': 5, 'alert_count_row': 8, 'expl_row': 42,
        'detection_row': 44, 'incident_row': 47, 'table_header_row': 51, 'server_row': 57,
        'env_text': '本番環境',
        'no_alert_overview': '全体的に安定稼働しております。',
        'no_alert_detection': '特にございません。',
        'no_alert_incident': '特にございません。',
        'alert_count_fmt': '2-1アラート件数：{n}件',
    },
}

RESOURCE_TITLE_START_ROW = 3
RESOURCE_INTERVAL_ROWS = 18
RESOURCE_DATA_START_COL = 20  # T列
SYS_DISK_COLOR = '4472C4'          # 系统盘固定蓝(Disk 多线图)
DISK_WARM_COLORS = ['ED7D31', 'FFC000', 'C00000', 'FF6347', 'D2691E', 'FF7C80']  # 数据盘暖色循环
GRIDLINE_GRAY = 'D9D9D9'           # 资源图 Y 轴水平网格线浅灰


def init_logger():
    log_dir = os.path.normpath(os.path.join(os.path.dirname(__file__), '../../jira/log'))
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, 'monthly_opreport_ch.log')
    logging.basicConfig(
        level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[logging.FileHandler(log_file, encoding='utf-8'), logging.StreamHandler()])
    return logging.getLogger(__name__)


logger = init_logger()


def safe_read_csv(file_path):
    for encoding in ['utf-8-sig', 'utf-8', 'gbk', 'shift-jis', 'latin1']:
        try:
            return pd.read_csv(file_path, encoding=encoding)
        except (UnicodeDecodeError, UnicodeError):
            continue
        except Exception as e:
            logger.warning(f"读取文件 {file_path} 失败: {e}")
            continue
    raise IOError(f"无法读取文件: {file_path}")


def get_alert_circle_number(n):
    circles = '①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳'
    return circles[n - 1] if 1 <= n <= 20 else f'({n})'


def safe_insert_rows(ws, idx, n):
    if n <= 0:
        return
    affected = [(mr.min_col, mr.min_row, mr.max_col, mr.max_row)
                for mr in list(ws.merged_cells.ranges) if mr.max_row >= idx]
    for mr in list(ws.merged_cells.ranges):
        if mr.max_row >= idx:
            ws.unmerge_cells(str(mr))
    ws.insert_rows(idx, n)
    for c1, r1, c2, r2 in affected:
        new_r1 = r1 + n if r1 >= idx else r1
        ws.merge_cells(start_row=new_r1, start_column=c1, end_row=r2 + n, end_column=c2)


def parse_account_tag(tag_str):
    if not tag_str or pd.isna(tag_str) or str(tag_str).strip() in ('', 'nan'):
        return None
    s = str(tag_str).strip()
    km, vm = re.search(r'key:(\S+)', s), re.search(r'value:(\S+)', s)
    return f"{km.group(1)}:{vm.group(1)}" if km and vm else s


# --- 配置 / 数据 ---
def load_config(script_dir):
    cfg_dir = os.path.normpath(os.path.join(script_dir, '../../jira/config'))
    return (safe_read_csv(os.path.join(cfg_dir, 'opreport_names.csv')),
            safe_read_csv(os.path.join(cfg_dir, 'opreport_hosts.csv')))


def load_all_data(script_dir):
    def p(rel): return os.path.normpath(os.path.join(script_dir, rel))
    data_dir = p('../../jira/data')
    output_dir = p('../../jira/monthly_report')
    template_dir = p('../../jira/monthly_report')
    os.makedirs(output_dir, exist_ok=True)
    alert_csv = os.path.join(data_dir, 'jira_get_alert.csv')
    ecs_csv = os.path.join(data_dir, 'aliyun_ecs_op.csv')
    cmd_csv = os.path.join(data_dir, 'aliyun_op_cmd_summary.csv')
    for f in [alert_csv, ecs_csv, cmd_csv]:
        if not os.path.exists(f):
            raise FileNotFoundError(f"关键文件不存在: {f}")
    return {
        'data_dir': data_dir, 'output_dir': output_dir, 'template_dir': template_dir,
        'alert': safe_read_csv(alert_csv), 'ecs': safe_read_csv(ecs_csv),
        'cmd_summary': safe_read_csv(cmd_csv),
        'rds_op': safe_read_csv(os.path.join(data_dir, 'aliyun_rds_op.csv')) if os.path.exists(os.path.join(data_dir, 'aliyun_rds_op.csv')) else pd.DataFrame(),
        'rds_cmd': safe_read_csv(os.path.join(data_dir, 'aliyun_rds_cmd_summary.csv')) if os.path.exists(os.path.join(data_dir, 'aliyun_rds_cmd_summary.csv')) else pd.DataFrame(),
    }


def get_whitelist_hosts(hosts_df, project_key):
    sub = hosts_df[hosts_df['Project Key'] == project_key]
    return [(str(r['服务器名']), str(r['资源所属账号']), str(r.get('InstanceId', '') or ''),
             str(r.get('资源类型', 'ECS'))) for _, r in sub.iterrows()]


def get_alerts_for_project(alert_df, project_key, whitelist_names, target_year, target_month):
    proj = alert_df[alert_df['Project Key'] == project_key].copy()
    if proj.empty:
        return pd.DataFrame()
    if '备注' in proj.columns:
        proj = proj[proj['备注'].astype(str).str.strip() != '不记录月报']
    wl = set(n.lower() for n in whitelist_names)
    if '告警目标' in proj.columns:
        proj = proj[proj['告警目标'].astype(str).str.lower().isin(wl)]
    if proj.empty:
        return pd.DataFrame()
    proj['告警检测日时'] = pd.to_datetime(proj['告警检测日时'], errors='coerce', utc=True
                                     ).dt.tz_convert('Asia/Shanghai').dt.tz_localize(None)  # jira-ch 用中国时(+0800), 非JST
    proj = proj.dropna(subset=['告警检测日时'])
    start = datetime(target_year, target_month, 1)
    end = start + relativedelta(months=1) - timedelta(seconds=1)
    return proj[(proj['告警检测日时'] >= start) & (proj['告警检测日时'] <= end)].sort_values('告警检测日时')


def load_monitoring_data(data_dir, account, instance_name, metric_type, is_rds=False):
    """加载主机监控时序. ECS: {metric}_{name}.csv; RDS: rds_{metric}_{name}.csv."""
    monitor_dir = os.path.join(data_dir, f'监控数据_{account}')
    if not os.path.exists(monitor_dir):
        return pd.DataFrame()
    prefix = f'rds_{metric_type}_' if is_rds else f'{metric_type}_'
    for f in glob.glob(os.path.join(monitor_dir, f'{prefix}*.csv')):
        name = os.path.basename(f).replace(prefix, '').replace('.csv', '')
        if name.lower() == instance_name.lower():
            try:
                df = safe_read_csv(f)
                if 'timestamp' in df.columns:
                    df['datetime'] = pd.to_datetime(df['timestamp'], unit='ms')
                    df = df.sort_values('datetime')
                return df
            except Exception as e:
                logger.warning(f"读取监控数据失败 {f}: {e}")
                return pd.DataFrame()
    return pd.DataFrame()


# --- 告警文案 (best-effort, 可替换) ---
def alert_overview_text(row, lang):
    remark = row.get('备注', '')
    dt = row['告警检测日时']
    if pd.isna(remark) or not str(remark).strip() or str(remark).strip() in ('nan', '123。'):
        target = str(row.get('告警目标', ''))
        txt = f"{target}サーバのアラートを検知しました。" if lang == 'JP' else f"{target}服务器触发告警。"
        return f"{dt.month}/{dt.day}、{txt}"
    return f"{dt.month}/{dt.day}、{str(remark).strip()}"


def alert_detection_text(row, idx, lang):
    dt = row['告警检测日时']
    date_str = f"{dt.year}-{dt.month}-{dt.day} {dt.hour}:{dt.minute:02d}"
    desc = str(row.get('告警简述', '') or '').strip()
    if lang == 'JP':
        return f"アラート{get_alert_circle_number(idx + 1)}：{date_str} {desc}".strip()
    return f"告警{idx + 1}：{date_str} {desc}".strip()


def alert_incident_groups(current_alerts, lang):
    groups = {}
    for idx, (_, row) in enumerate(current_alerts.iterrows()):
        reason = row.get('告警原因', '')
        if pd.isna(reason) or not str(reason).strip() or str(reason).strip() in ('nan',):
            continue
        groups.setdefault(str(reason).strip(), []).append(idx + 1)
    return list(groups.items())


def incident_line(nums, reason, lang):
    nums_str = '、'.join(get_alert_circle_number(n) if lang == 'JP' else str(n) for n in nums)
    return f"{'アラート' if lang == 'JP' else '告警'}{nums_str}：{reason}"


# --- Sheet 填充 ---
def populate_cover(wb, lang, company, system, report_name, target_year, target_month, today):
    sn = SHEETS[lang]['cover']
    if sn not in wb.sheetnames:
        return
    ws = wb[sn]
    if lang == 'CN':
        ws.cell(3, 1).value = f"{company}　"
        ws.cell(8, 1).value = f"{system}\n{target_year}年{target_month}月　{report_name}"
        ws.cell(29, 1).value = f"\n制作日期：{today.year}/{today.month}/{today.day}\n赛客锐云计算信息技术（大连）有限公司"
    else:
        ws.cell(3, 1).value = f"{company}　御中"
        ws.cell(8, 1).value = f"{system}\n{target_year}年{target_month}月　{report_name}"
        ws.cell(29, 1).value = f"\n作成日：{today.year}/{today.month}/{today.day}\nセキュライ大連"
    logger.info(f"【{lang} 表紙】{company} / {system}")


def _set_cell(ws, row, col, value, lang='JP'):
    c = ws.cell(row=row, column=col)
    c.value = value
    c.font = DATA_FONT[lang]


def _replace_date_placeholders(ws, target_year, target_month):
    for r in range(1, 3):
        v = ws.cell(r, 1).value
        if isinstance(v, str) and ('YYYY' in v or 'M月' in v):
            ws.cell(r, 1).value = v.replace('YYYY', str(target_year)).replace('M月', f'{target_month}月')


def _is_system_disk(panfu):
    p = str(panfu).strip()
    return p.startswith('/dev/vda') or p.upper().startswith('C:')


def _to_float(v):
    try:
        return float(v) if v is not None and str(v).strip() not in ('', 'nan', '-') else 0.0
    except (ValueError, TypeError):
        return 0.0


def _ceil_int(val):
    try:
        return int(math.ceil(float(val)))
    except (ValueError, TypeError):
        return val


def _fill_resource_table(ws, lang, layout, cmd_proj, ecs_info, rds_info, whitelist, offset):
    """资源表: 模板1服务器槽 -> 插入(N-1)行, 填 D-O, 合并 B:C / A(环境). 返回新增 offset (N-1)."""
    L = layout
    server_row = L['server_row'] + offset
    n = len(whitelist)
    if n == 0:
        return 0
    if n > 1:
        safe_insert_rows(ws, server_row + 1, n - 1)
    # 环境列 A 合并 (跨所有服务器行); 模板已有 env 文本
    env_cell = ws.cell(server_row, 1)
    if env_cell.value is None or str(env_cell.value).strip() == '':
        env_cell.value = L['env_text']
    for mr in list(ws.merged_cells.ranges):
        if mr.min_col == 1 and mr.min_row == server_row:
            ws.unmerge_cells(str(mr))
    if n > 1:
        ws.merge_cells(start_row=server_row, start_column=1, end_row=server_row + n - 1, end_column=1)
    for idx, (host, account, inst_id, rtype) in enumerate(whitelist):
        r = server_row + idx
        if not any(mr.min_row == r and mr.min_col <= 2 <= mr.max_col for mr in ws.merged_cells.ranges):
            ws.merge_cells(start_row=r, start_column=2, end_row=r, end_column=3)
        ws.cell(r, 2).value = host
        rows = cmd_proj[cmd_proj['InstanceName'].astype(str).str.lower() == host.lower()] if not cmd_proj.empty else pd.DataFrame()
        if rtype == 'RDS':
            ri = rds_info.get(host.lower(), {})
            ws.cell(r, 4).value = ri.get('cpu', '-')       # D CPU核数
            ws.cell(r, 5).value = ri.get('cpu_min', '-')    # E
            ws.cell(r, 6).value = ri.get('cpu_max', '-')    # F
            ws.cell(r, 7).value = ri.get('cpu_avg', '-')    # G
            ws.cell(r, 8).value = ri.get('mem_gb', '-')     # H
            ws.cell(r, 9).value = ri.get('mem_min', '-')    # I (SQLServer RDS 无 memory -> '-')
            ws.cell(r, 10).value = ri.get('mem_max', '-')
            ws.cell(r, 11).value = ri.get('mem_avg', '-')
            ws.cell(r, 12).value = '-'                      # L 系统盘 (RDS 无)
            ws.cell(r, 13).value = '-'                      # M
            ws.cell(r, 14).value = ri.get('disk_gb', '-')   # N 数据盘
            ws.cell(r, 15).value = ri.get('disk_max', '-')  # O
            logger.info(f"  【{lang} 资源表】{host} (RDS): 填充完成")
            continue
        if rows.empty:
            for c in (12, 13):  # L,M 系统盘留 '-'
                ws.cell(r, c).value = '-'
            logger.warning(f"  【{lang} 资源表】{host}: 无 cmd 数据, 留空")
            continue
        first = rows.iloc[0]
        sys_rows = rows[rows['盘符'].astype(str).apply(_is_system_disk)]
        sys_row = sys_rows.iloc[0] if not sys_rows.empty else first
        data_cands = rows[~rows['盘符'].astype(str).apply(_is_system_disk)]
        data_row = data_cands.loc[data_cands['磁盘大小(GB)'].apply(_to_float).idxmax()] if not data_cands.empty else None
        info = ecs_info.get(host.lower(), {})
        ws.cell(r, 4).value = info.get('cpu', first.get('CPU(核)', ''))
        ws.cell(r, 5).value = first.get('CPU最小使用率(%)', '')
        ws.cell(r, 6).value = first.get('CPU最大使用率(%)', '')
        ws.cell(r, 7).value = first.get('CPU平均使用率(%)', '')
        ws.cell(r, 8).value = info.get('mem_gb', '')
        ws.cell(r, 9).value = first.get('内存最小使用率(%)', '')
        ws.cell(r, 10).value = first.get('内存最大使用率(%)', '')
        ws.cell(r, 11).value = first.get('内存平均使用率(%)', '')
        ws.cell(r, 12).value = _ceil_int(sys_row.get('磁盘大小(GB)', ''))   # L
        ws.cell(r, 13).value = sys_row.get('磁盘最大使用率（%)', '')          # M
        if data_row is not None:
            ws.cell(r, 14).value = _ceil_int(data_row.get('磁盘大小(GB)', ''))   # N
            ws.cell(r, 15).value = data_row.get('磁盘最大使用率（%)', '')         # O
        else:
            ws.cell(r, 14).value = '-'
            ws.cell(r, 15).value = '-'
    logger.info(f"【{lang} 资源表】{n}台主机")
    # 格式化资源表「数据行」(边框+居中+Microsoft YaHei UI 10). 表头行不动:
    # 模板里 总评 资源表表头是白字蓝底(theme0 + FF0070C0), 若从 table_header_row 起覆盖
    # RES_FONT(黑色) 会把白字刷成黑字. 故仅格式化 server_row 起的数据行, 表头保留模板样式.
    for r in range(server_row, server_row + n):
        for c in range(1, 16):  # A~O
            try:
                cell = ws.cell(r, c)
                cell.border = RES_BORDER
                cell.alignment = RES_ALIGN
                cell.font = RES_FONT
            except AttributeError:
                pass  # MergedCell 跳过
    return n - 1 if n > 1 else 0


def populate_summary(wb, lang, project_key, current_alerts, cmd_proj, ecs_info, rds_info,
                     whitelist, target_year, target_month, today):
    sn = SHEETS[lang]['summary']
    if sn not in wb.sheetnames:
        return
    ws = wb[sn]
    L = LAYOUT[lang]
    _replace_date_placeholders(ws, target_year, target_month)
    alert_count = len(current_alerts)
    offset = 0

    # 1、总体情况 概要 (插入行会移动下方 alert_count/expl)
    if alert_count > 0:
        _set_cell(ws, L['overview_row'], 1, None, lang)
        if alert_count > 1:
            safe_insert_rows(ws, L['overview_row'] + 1, alert_count - 1)
            offset += alert_count - 1
        for idx, (_, row) in enumerate(current_alerts.iterrows()):
            _set_cell(ws, L['overview_row'] + idx, 1, alert_overview_text(row, lang), lang)
    chart_ov = offset  # alert_count/expl 只受 overview 插入影响

    # 2-1 告警件数
    ac_row = L['alert_count_row'] + offset
    _set_cell(ws, ac_row, 1, L['alert_count_fmt'].format(n=alert_count), lang)
    ws.cell(row=ac_row, column=1).font = ALERT_COUNT_FONT[lang]

    # ■告警内容 / 検知内容 (在 expl 下方, 插入不移动 alert_count/expl)
    det_row = L['detection_row'] + offset
    if alert_count <= 0:
        _set_cell(ws, det_row, 1, L['no_alert_detection'], lang)
    else:
        _set_cell(ws, det_row, 1, None, lang)
        if alert_count > 1:
            safe_insert_rows(ws, det_row + 1, alert_count - 1)
            offset += alert_count - 1
        for idx, (_, row) in enumerate(current_alerts.iterrows()):
            _set_cell(ws, det_row + idx, 1, alert_detection_text(row, idx, lang), lang)

    # ■事件汇总 / 事象纏め
    inc_row = L['incident_row'] + offset
    groups = alert_incident_groups(current_alerts, lang)
    if alert_count <= 0 or not groups:
        _set_cell(ws, inc_row, 1, L['no_alert_incident'], lang)
    else:
        _set_cell(ws, inc_row, 1, None, lang)
        if len(groups) > 1:
            safe_insert_rows(ws, inc_row + 1, len(groups) - 1)
            offset += len(groups) - 1
        for gi, (reason, nums) in enumerate(groups):
            _set_cell(ws, inc_row + gi, 1, incident_line(nums, reason, lang), lang)

    # 资源表 (插入服务器行, 在 expl 下方, 不影响图表)
    offset += _fill_resource_table(ws, lang, L, cmd_proj, ecs_info, rds_info, whitelist, offset)

    # BarChart (alert_count+1 ~ expl-2, 用 overview offset)
    _create_alert_chart(wb, ws, lang, L['alert_count_row'] + chart_ov, L['expl_row'] + chart_ov)
    logger.info(f"【{lang} 総評】alert={alert_count} groups={len(groups)} offset={offset} chart_ov={chart_ov}")


def _create_alert_chart(wb, ws, lang, alert_count_row_1idx, expl_row_1idx):
    """BarChart: twoCellAnchor A{AC+1} ~ O{expl-2}, 引用推移 sheet."""
    trend_sn = SHEETS[lang]['trend']
    if trend_sn not in wb.sheetnames:
        return
    trend_ws = wb[trend_sn]
    max_data_row = 3
    for r in range(3, trend_ws.max_row + 1):
        if trend_ws.cell(r, 2).value:
            max_data_row = r
        else:
            break
    if max_data_row < 3:
        return
    chart = BarChart()
    chart.type = "col"
    chart.title = "全サーバアラート対応件数" if lang == 'JP' else "全服务器告警对应件数"
    chart.style = 10
    chart.add_data(Reference(trend_ws, min_col=3, min_row=2, max_col=4, max_row=max_data_row),
                   titles_from_data=True)
    chart.set_categories(Reference(trend_ws, min_col=2, min_row=3, max_row=max_data_row))
    # 去柱状默认白边: 显式填充(Excel 2007 accent1/accent2) + 无边框
    for _si, _s in enumerate(chart.series):
        _s.graphicalProperties = GraphicalProperties(
            solidFill=('4F81BD', 'C0504D')[_si % 2],
            ln=LineProperties(noFill=True))
    chart.shape = 4
    # 纵轴最大值: 单列(单月)告警最大数 <10 -> 10, >10 -> 实际最大数
    y_max = 10
    for r in range(3, max_data_row + 1):
        for c in (3, 4):
            v = trend_ws.cell(r, c).value
            if isinstance(v, (int, float)) and v > y_max:
                y_max = int(v) if float(v).is_integer() else v
    chart.y_axis.scaling.min = 0
    chart.y_axis.scaling.max = y_max
    chart.y_axis.tickLblPos = 'nextTo'
    chart.y_axis.delete = False
    chart.x_axis.tickLblPos = 'low'
    chart.x_axis.delete = False
    chart.x_axis.txPr = RichText(
        bodyPr=RichTextProperties(rot=0),
        p=[Paragraph(pPr=ParagraphProperties(defRPr=CharacterProperties(sz=900)),
                     endParaRPr=CharacterProperties(sz=900))])
    chart.plot_area.dTable = DataTable(showHorzBorder=True, showVertBorder=True, showKeys=True)
    chart.legend = None
    # 绘画区上方留白 (ManualLayout y=0.10); 设 chart.layout 而非 plot_area.layout
    chart.layout = Layout(manualLayout=ManualLayout(
        layoutTarget='inner', xMode='edge', yMode='edge', wMode='edge', hMode='edge',
        x=0.08, y=0.10, w=0.90, h=0.85))
    chart.anchor = TwoCellAnchor(
        _from=AnchorMarker(col=0, colOff=0, row=alert_count_row_1idx, rowOff=0),
        to=AnchorMarker(col=14, colOff=0, row=expl_row_1idx - 3, rowOff=0))
    ws.add_chart(chart)
    logger.info(f"【{lang} BarChart】row {alert_count_row_1idx + 1}~{expl_row_1idx - 2}")


def populate_trend(wb, lang, whitelist, current_alerts, prev_alerts):
    sn = SHEETS[lang]['trend']
    if sn not in wb.sheetnames:
        return
    ws = wb[sn]
    for mr in list(ws.merged_cells.ranges):
        if mr.max_row >= 3:
            ws.unmerge_cells(str(mr))
    for r in range(3, ws.max_row + 1):
        for c in range(1, ws.max_column + 1):
            try:
                ws.cell(r, c).value = None
            except AttributeError:
                pass
    ws.cell(2, 2).value = '対象' if lang == 'JP' else '对象'
    ws.cell(2, 3).value = '前月' if lang == 'JP' else '上月'
    ws.cell(2, 4).value = '今月' if lang == 'JP' else '本月'
    for idx, (host, _, _, _) in enumerate(whitelist):
        r = 3 + idx
        ws.cell(r, 2).value = host
        prev_c = len(prev_alerts[prev_alerts['告警目标'].astype(str).str.lower() == host.lower()]) if not prev_alerts.empty else 0
        cur_c = len(current_alerts[current_alerts['告警目标'].astype(str).str.lower() == host.lower()]) if not current_alerts.empty else 0
        ws.cell(r, 3).value = prev_c
        ws.cell(r, 4).value = cur_c
    logger.info(f"【{lang} 推移】{len(whitelist)}对象")


def _chart_x_axis(chart, target_year, target_month):
    """ScatterChart X 轴: 数值轴(日期序列号), 首尾固定 5 等分, 关竖向网格, 无标题."""
    last_day = calendar.monthrange(target_year, target_month)[1]
    x_min = to_excel(datetime(target_year, target_month, 1))
    x_max = to_excel(datetime(target_year, target_month, last_day, 23, 59, 59))
    N_SEG = 5
    x_unit = (x_max - x_min) / N_SEG * (1 + 1e-9)
    chart.x_axis.number_format = 'm月d日'
    chart.x_axis.scaling.min = x_min
    chart.x_axis.scaling.max = x_min + N_SEG * x_unit
    chart.x_axis.majorUnit = x_unit
    chart.x_axis.majorGridlines = None
    chart.x_axis.tickLblPos = 'low'
    chart.x_axis.delete = False


def _write_disk_multiline_data(ws, cur_row, data_col, pivot):
    """共享 datetime 列 + N 盘 average 列(表头=盘符, 供图例 title_from_data).
    pivot: index=datetime, columns=盘符(已按 系统盘在前 排序), values=average."""
    ws.cell(cur_row, data_col).value = 'datetime'
    for i, pf in enumerate(pivot.columns):
        ws.cell(cur_row, data_col + 1 + i).value = str(pf)
    for pi, (dt, row) in enumerate(pivot.iterrows()):
        r = cur_row + 1 + pi
        dc = ws.cell(r, data_col)
        dc.value = dt
        dc.number_format = 'm月d日'
        for i, pf in enumerate(pivot.columns):
            v = row[pf]
            ws.cell(r, data_col + 1 + i).value = (None if pd.isna(v) else float(v))


def _add_scatter_chart_multi(ws, title, cur_row, data_col, pivot, target_year, target_month):
    """多线 ScatterChart (Disk 每盘一线): 系统盘蓝/数据盘暖色, 共享X, Y轴浅灰网格.
    单盘(1 series): Excel 单系列散点图图例不显系列名而回退显首个 X 值(日期) -> 关图例、盘符附标题。
    多盘: 右图例显示各盘符(多系列图例正常)。"""
    chart = ScatterChart()
    chart.style = 10
    vals = pd.to_numeric(pd.Series(pivot.to_numpy().ravel()), errors='coerce').dropna()
    avg_max = float(vals.max()) if not vals.empty else 0.0
    avg_min = float(vals.min()) if not vals.empty else 0.0
    y_max = max(5, math.ceil(avg_max / 5) * 5)
    y_min = math.floor(avg_min / 10) * 10
    if y_max <= y_min:
        y_max = y_min + 5
    chart.y_axis.number_format = '0"%"'
    chart.y_axis.scaling.min = y_min
    chart.y_axis.scaling.max = y_max
    chart.y_axis.majorUnit = 5
    chart.y_axis.tickLblPos = 'nextTo'
    chart.y_axis.delete = False
    chart.y_axis.majorGridlines = ChartLines(spPr=GraphicalProperties(ln=LineProperties(solidFill=GRIDLINE_GRAY)))
    _chart_x_axis(chart, target_year, target_month)
    n_disks = len(pivot.columns)
    if n_disks == 1:
        # 单盘: Excel 单系列散点图图例回退显首个 X 值(日期)而非系列名 -> 关图例, 盘符附标题
        chart.title = f"{title} [{pivot.columns[0]}]"
        chart.legend = None
        chart.layout = Layout(manualLayout=ManualLayout(
            layoutTarget='inner', xMode='edge', yMode='edge', wMode='edge', hMode='edge',
            x=0.1, y=0.10, w=0.90, h=0.85))           # 无图例, 绘图区占满全宽
    else:
        chart.title = title
        chart.legend = Legend()
        chart.legend.position = 'r'                   # 右侧图例; 盘符长可改 'b'
        chart.layout = Layout(manualLayout=ManualLayout(
            layoutTarget='inner', xMode='edge', yMode='edge', wMode='edge', hMode='edge',
            x=0.08, y=0.10, w=0.85, h=0.85))
    n_pts = len(pivot)
    xvalues = Reference(ws, min_col=data_col, min_row=cur_row + 1, max_row=cur_row + n_pts)
    data_color_i = 0
    for i, pf in enumerate(pivot.columns):
        col = data_col + 1 + i
        yvalues = Reference(ws, min_col=col, min_row=cur_row, max_row=cur_row + n_pts)
        series = Series(yvalues, xvalues, title_from_data=True)
        series.marker = Marker(symbol='none')
        series.graphicalProperties = GraphicalProperties()
        if _is_system_disk(pf):
            color = SYS_DISK_COLOR
        else:
            color = DISK_WARM_COLORS[data_color_i % len(DISK_WARM_COLORS)]
            data_color_i += 1
        series.graphicalProperties.line = LineProperties(solidFill=color, w=12700)
        chart.series.append(series)
    chart.anchor = TwoCellAnchor(
        _from=AnchorMarker(col=1, colOff=0, row=cur_row, rowOff=0),
        to=AnchorMarker(col=13, colOff=0, row=cur_row + 15, rowOff=0))
    ws.add_chart(chart)


def populate_resource_sheet(wb, lang, metric_type, whitelist, data_dir, target_year, target_month):
    sn = SHEETS[lang][metric_type]
    if sn not in wb.sheetnames:
        return
    ws = wb[sn]
    label = {'cpu': 'CPU', 'memory': 'Memory', 'disk': 'Disk'}[metric_type]
    cur_row = RESOURCE_TITLE_START_ROW
    cur_data_col = RESOURCE_DATA_START_COL   # Disk 多线按盘数推进; CPU/Memory 仍用 host_idx*2
    for host_idx, (host, account, inst_id, rtype) in enumerate(whitelist):
        is_rds = (rtype == 'RDS')
        df = load_monitoring_data(data_dir, account, host, metric_type, is_rds=is_rds)
        if df.empty or 'datetime' not in df.columns:
            # 无监控数据则整台跳过(不写标题不占行) -- 如 SQLServer RDS 无 Memory
            logger.info(f"  [{sn}] {host} ({rtype}): 无{label}监控数据, 跳过")
            continue
        # 只取目标月: 监控CSV常含上月+本月(如06+07), X轴按目标月, 非目标月点落轴外不显示
        _dt = df['datetime']
        df = df[(_dt.dt.year == target_year) & (_dt.dt.month == target_month)].copy()
        if df.empty:
            logger.info(f"  [{sn}] {host} ({rtype}): 目标月{target_year}-{target_month:02d}无{label}数据, 跳过")
            continue
        # Disk 多线: 按 盘符 pivot 全盘(系统盘蓝+数据盘暖色, 共享X, 开图例); 其余单线
        if metric_type == 'disk' and '盘符' in df.columns:
            d = df.dropna(subset=['盘符']).copy()
            d['average'] = pd.to_numeric(d['average'], errors='coerce')
            pivot = (d.pivot_table(index='datetime', columns='盘符', values='average',
                                   aggfunc='mean').sort_index())
            if pivot.empty:
                logger.info(f"  [{sn}] {host}: 盘符 pivot 为空, 跳过")
                continue
            sys_p = [p for p in pivot.columns if _is_system_disk(p)]
            data_p = [p for p in pivot.columns if not _is_system_disk(p)]
            pivot = pivot[sys_p + data_p]          # 系统盘在前 -> 蓝色优先
            ws.cell(cur_row, 2).value = f"■{host}({label}使用率)"
            _write_disk_multiline_data(ws, cur_row, cur_data_col, pivot)
            _add_scatter_chart_multi(ws, f"{host} ({label}使用率)", cur_row, cur_data_col,
                                     pivot, target_year, target_month)
            cur_row += RESOURCE_INTERVAL_ROWS
            cur_data_col += 1 + len(pivot.columns)   # 1 共享 X + N 盘
            continue
        # 单线(CPU/Memory, 或 Disk 无盘符的 RDS): 用统一列游标 cur_data_col, 防与磁盘多线块撞列覆盖
        ws.cell(cur_row, 2).value = f"■{host}({label}使用率)"
        data_col = cur_data_col
        ws.cell(cur_row, data_col).value = 'datetime'
        ws.cell(cur_row, data_col + 1).value = 'average'
        for pi, (_, pt) in enumerate(df.iterrows()):
            r = cur_row + 1 + pi
            dc = ws.cell(r, data_col)
            dc.value = pt['datetime']
            dc.number_format = 'm月d日'
            ws.cell(r, data_col + 1).value = pt.get('average', 0)
        chart = ScatterChart()
        chart.title = f"{host} ({label}使用率)"
        chart.style = 10
        avg = pd.to_numeric(df['average'], errors='coerce')
        avg_max = float(avg.max()) if not pd.isna(avg.max()) else 0.0
        avg_min = float(avg.min()) if not pd.isna(avg.min()) else 0.0
        y_max = max(5, math.ceil(avg_max / 5) * 5)
        y_min = math.floor(avg_min / 10) * 10
        if y_max <= y_min:
            y_max = y_min + 5
        chart.y_axis.number_format = '0"%"'
        chart.y_axis.scaling.min = y_min
        chart.y_axis.scaling.max = y_max
        chart.y_axis.majorUnit = 5
        chart.y_axis.tickLblPos = 'nextTo'
        chart.y_axis.delete = False
        chart.y_axis.majorGridlines = ChartLines(spPr=GraphicalProperties(ln=LineProperties(solidFill=GRIDLINE_GRAY)))
        _chart_x_axis(chart, target_year, target_month)
        chart.legend = None
        chart.layout = Layout(manualLayout=ManualLayout(
            layoutTarget='inner', xMode='edge', yMode='edge', wMode='edge', hMode='edge',
            x=0.1, y=0.10, w=0.85, h=0.85))
        n_pts = len(df)
        xvalues = Reference(ws, min_col=data_col, min_row=cur_row + 1, max_row=cur_row + n_pts)
        yvalues = Reference(ws, min_col=data_col + 1, min_row=cur_row, max_row=cur_row + n_pts)
        series = Series(yvalues, xvalues, title_from_data=True)
        series.marker = Marker(symbol='none')
        series.graphicalProperties = GraphicalProperties()
        series.graphicalProperties.line = LineProperties(solidFill="4472C4", w=12700)
        chart.series.append(series)
        chart.anchor = TwoCellAnchor(
            _from=AnchorMarker(col=1, colOff=0, row=cur_row, rowOff=0),
            to=AnchorMarker(col=13, colOff=0, row=cur_row + 15, rowOff=0))
        ws.add_chart(chart)
        cur_row += RESOURCE_INTERVAL_ROWS
        cur_data_col += 2
    logger.info(f"【{lang} {sn}】{len(whitelist)}主机")


def add_above_marker(wb, lang):
    sn = SHEETS[lang]['disk']
    if sn not in wb.sheetnames:
        return
    ws = wb[sn]
    last_bullet = None
    for cell in ws['B']:
        if isinstance(cell.value, str) and '■' in cell.value:
            last_bullet = cell.row
    if last_bullet is None:
        return
    r = last_bullet + RESOURCE_INTERVAL_ROWS
    c = ws.cell(r, 13)
    c.value = "以上"
    c.font = Font(name='MS PGothic', size=12)
    logger.info(f"【{lang} Disk】以上 @ M{r}")


# --- 主逻辑 ---
def build_one(names_row, hosts_df, data, target_year, target_month, today, lang):
    pk = names_row['Project Key']
    company = names_row[f'公司名{lang}']
    system = names_row[f'系统名{lang}']
    report_name = names_row[f'月报名{lang}']
    template = names_row[f'模板{lang}']
    if pd.isna(company) or pd.isna(template) or not str(company).strip() or not str(template).strip():
        logger.info(f"项目 {pk} [{lang}] 无公司名/模板, 跳过")
        return None
    whitelist = get_whitelist_hosts(hosts_df, pk)
    if not whitelist:
        logger.warning(f"项目 {pk} 无白名单主机, 跳过")
        return None
    wl_names = [h[0] for h in whitelist]
    accounts = [a for a in str(names_row['资源所属账号']).split('|') if a]
    cmd_proj = data['cmd_summary'][data['cmd_summary']['资源所属账号'].isin(accounts)].copy() if accounts else pd.DataFrame()
    ecs_info = {}
    ecs_proj = data['ecs'][data['ecs']['资源所属账号'].isin(accounts)] if accounts else pd.DataFrame()
    for _, r in ecs_proj.iterrows():
        iname = str(r['InstanceName'])
        ecs_info[iname.lower()] = {
            'cpu': r.get('CPU(核)'),
            'mem_gb': int(r['Memory(MB)'] / 1024) if pd.notna(r.get('Memory(MB)')) else ''}
    # RDS 信息 (rds_op 规格 + rds_cmd 使用率), 按 DBInstanceDescription 匹配
    rds_info = {}
    def _v(x):
        return '-' if (x is None or (isinstance(x, float) and pd.isna(x)) or str(x).strip() in ('', 'nan', 'N/A')) else x
    if not data['rds_op'].empty and accounts:
        rds_op_proj = data['rds_op'][data['rds_op']['资源所属账号'].isin(accounts)]
        rds_cmd_proj = data['rds_cmd'][data['rds_cmd']['资源所属账号'].isin(accounts)] if not data['rds_cmd'].empty else pd.DataFrame()
        for _, r in rds_op_proj.iterrows():
            iname = str(r.get('DBInstanceDescription', '') or r.get('DBInstanceId', ''))
            cmd_row = rds_cmd_proj[rds_cmd_proj['DBInstanceDescription'].astype(str).str.lower() == iname.lower()] if not rds_cmd_proj.empty else pd.DataFrame()
            cmd = cmd_row.iloc[0] if not cmd_row.empty else pd.Series()
            rds_info[iname.lower()] = {
                'cpu': _v(r.get('CPU(核)')), 'mem_gb': _v(r.get('memory(GB)')), 'disk_gb': _v(r.get('disk(GB)')),
                'cpu_min': _v(cmd.get('CPU最小使用率(%)')), 'cpu_max': _v(cmd.get('CPU最大使用率(%)')), 'cpu_avg': _v(cmd.get('CPU平均使用率(%)')),
                'mem_min': _v(cmd.get('内存最小使用率(%)')), 'mem_max': _v(cmd.get('内存最大使用率(%)')), 'mem_avg': _v(cmd.get('内存平均使用率(%)')),
                'disk_max': _v(cmd.get('磁盘最大使用率(%)')),
            }
    current_alerts = get_alerts_for_project(data['alert'], pk, wl_names, target_year, target_month)
    prev_start = datetime(target_year, target_month, 1) - relativedelta(months=1)
    prev_alerts = get_alerts_for_project(data['alert'], pk, wl_names, prev_start.year, prev_start.month)
    logger.info(f"项目 {pk} [{lang}]: 白名单{len(wl_names)}台, 今月告警{len(current_alerts)}件, 前月{len(prev_alerts)}件")

    tpl_path = os.path.join(data['template_dir'], str(template))
    if not os.path.exists(tpl_path):
        raise FileNotFoundError(f"模板不存在: {tpl_path}")
    wb = load_workbook(tpl_path)
    populate_cover(wb, lang, str(company), str(system), str(report_name), target_year, target_month, today)
    populate_trend(wb, lang, whitelist, current_alerts, prev_alerts)
    populate_summary(wb, lang, pk, current_alerts, cmd_proj, ecs_info, rds_info, whitelist, target_year, target_month, today)
    for mt in ['cpu', 'memory', 'disk']:
        populate_resource_sheet(wb, lang, mt, whitelist, data['data_dir'], target_year, target_month)
    add_above_marker(wb, lang)

    out_dir = os.path.join(data['output_dir'], pk)
    os.makedirs(out_dir, exist_ok=True)
    ym = f"{target_year}{target_month:02d}"
    out_name = f"【{company}】{report_name}({ym}).xlsx"
    out_path = os.path.join(out_dir, out_name)
    wb.save(out_path)
    # 修复页脚: 补回 xml:space="preserve", 防止 "&P-1" 被 Excel 误解析为 页码+1 (1->21)
    _restore_footer_space_preserve(out_path)
    wb.close()
    logger.info(f"生成成功: {out_path}")
    return out_path


def _restore_footer_space_preserve(xlsx_path):
    """保存后给 headerFooter 元素补回 xml:space="preserve"（openpyxl 保存时会丢弃该属性）。
    背景: 模板页脚为 "&P-1  "（&P-number = 官方代码, 打印 页码-1, 末尾带空格）。
    openpyxl 重写后 xml:space 丢失 -> Excel 读入时 trim 末尾空格 -> "&P-1" 结尾无后续字符,
    Excel 对 &P- 的解析退化: 不再按 (页码-1) 计算, 而是渲染 "页码"+"1" (1->21, 2->31, ...)。
    补回 xml:space="preserve" 即可保留末尾空格, 页码恢复正确。"""
    tmp_path = xlsx_path + '.tmp2'
    pat = re.compile(
        r'<(oddHeader|oddFooter|evenHeader|evenFooter|firstHeader|firstFooter)>'
    )

    with zipfile.ZipFile(xlsx_path, 'r') as zin:
        with zipfile.ZipFile(tmp_path, 'w', zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if re.match(r'xl/worksheets/sheet\d+\.xml', item.filename):
                    text = data.decode('utf-8')
                    text = pat.sub(
                        lambda g: f'<{g.group(1)} xml:space="preserve">', text
                    )
                    data = text.encode('utf-8')
                zout.writestr(item, data)

    os.remove(xlsx_path)
    shutil.move(tmp_path, xlsx_path)
    logger.info("headerFooter xml:space=\"preserve\" 补回完成")


def main():
    logger.info("=" * 80)
    logger.info(f"jira-ch 运维月报生成开始: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    try:
        today = datetime.today()
        target_date = today.replace(day=1) - timedelta(days=1)
        target_year, target_month = target_date.year, target_date.month
        logger.info(f"目标月份: {target_year}年{target_month}月 (今日 {today.date()})")
        script_dir = os.path.dirname(os.path.abspath(__file__))
        names_df, hosts_df = load_config(script_dir)
        data = load_all_data(script_dir)
        for _, nrow in names_df.iterrows():
            pk = nrow['Project Key']
            logger.info(f"\n{'='*60}\n处理项目: {pk}")
            for lang in ['CN', 'JP']:
                try:
                    build_one(nrow, hosts_df, data, target_year, target_month, today, lang)
                except Exception as e:
                    logger.error(f"项目 {pk} [{lang}] 失败: {e}", exc_info=True)
        logger.info("全部完成")
    except Exception as e:
        logger.error(f"程序失败: {e}", exc_info=True)


if __name__ == "__main__":
    main()
