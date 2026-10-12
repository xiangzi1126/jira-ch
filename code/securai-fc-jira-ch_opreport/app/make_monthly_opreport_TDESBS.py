"""TDESBS(东芝电子元件) 运维月报自动生成 (中文+日文双版本).

参考 make_monthly_opreport_UNICYSAP.py / make_monthly_opreport_TTBCBS.py (同目录).
模板: 运维月报模板_【东芝电子元件（上海）有限公司】系统运维报告书.xlsx (CN)
      运维月报模板JP_【東芝電子元件（上海）有限公司】月次報告書.xlsx (JP)
注意: 服务器显示名与 InstanceName 部分不同 (TDESMETIS01->TDESMetisApp 等), 监控/告警
      均按两者匹配 (opreport_hosts.csv 映射).
模板已预建: 总评资源表(固定服务器名+固定磁盘容量L/N), 资源sheet ■标题行, Disk页「以上」.
脚本行为 (2026-09-16 与 TSIWMS 对齐):
- 服务器名固定: 资源表按模板 B 列定位填入, 不插行不改名.
- 磁盘大小 L/N 使用模板固定值, 脚本不填写; 只填使用率 M/O.
- 图表 标题/轴/图例/整体默认 字体: CN=Microsoft YaHei / JP=MS PGothic (_apply_chart_font).
- 纯 openpyxl (FC 无 Excel), 保留模板合并/样式, 定位填入+safe_insert_rows(仅告警区).
"""
import os
import re
import glob
import math
import time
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
from openpyxl.drawing.text import (Paragraph, ParagraphProperties, CharacterProperties,
                                   RichTextProperties, Font as DrawFont)
from openpyxl.drawing.spreadsheet_drawing import TwoCellAnchor, AnchorMarker
from openpyxl.styles import Font, Border, Side, Alignment
from openpyxl.utils.datetime import to_excel
from datetime import datetime, timedelta
from dateutil.relativedelta import relativedelta

# --- 项目常量 ---
PROJECT_KEY = 'TDESBS'
LOG_FILE = 'monthly_opreport_tdesbs.log'

LANGS = ['CN', 'JP']
COMPANY = {
    'CN': '东芝电子元件（上海）有限公司',
    'JP': '東芝電子元件（上海）有限公司',
}
SYSTEM_NAME = {
    'CN': 'TDES公司内部业务系统',
    'JP': 'TDES様社内業務システム',
}
REPORT_NAME = {
    'CN': '系统运维报告书',
    'JP': '月次報告書',
}
TEMPLATE = {
    'CN': '运维月报模板_【东芝电子元件（上海）有限公司】系统运维报告书.xlsx',
    'JP': '运维月报模板JP_【東芝電子元件（上海）有限公司】月次報告書.xlsx',
}
COVER_SIGN = {
    'CN': '\n制作日期：{d}\n赛客锐云计算信息技术（大连）有限公司',
    'JP': '\n作成日：{d}\nセキュライ大連',
}

SHEETS = {
    'CN': {'cover': '封面', 'summary': '总评1-7', 'cpu': '资源 (CPU)', 'memory': '资源 (Memory)',
           'disk': '资源 (Disk)', 'trend': '推移'},
    'JP': {'cover': '表紙', 'summary': '総評1-7', 'cpu': 'リソース (CPU)', 'memory': 'リソース (Memory)',
           'disk': 'リソース (Disk )', 'trend': '推移'},
}

# 総評 LAYOUT (本模板固定行号; CN/JP 不同). 检测/事件/资源表在 expl 下方,
# 插入行不移动 alert_count/expl (在其上方), 故图表用 overview offset.
LAYOUT = {
    'CN': {
        'overview_row': 4, 'alert_count_row': 7, 'expl_row': 29,
        'detection_row': 31, 'incident_row': 34, 'table_header_row': 38,
        'no_alert_overview': '各服务器上均未发现异常，系统整体运行稳定。',
        'no_alert_detection': '系统运行平稳，未见异常。',
        'no_alert_incident': '系统运行平稳，未见异常。',
        'alert_count_fmt': '2-1告警件数：{n}件',
    },
    'JP': {
        'overview_row': 5, 'alert_count_row': 8, 'expl_row': 42,
        'detection_row': 44, 'incident_row': 47, 'table_header_row': 51,
        'no_alert_overview': '全体的に安定稼働しております。',
        'no_alert_detection': '特にございません。',
        'no_alert_incident': '特にございません。',
        'alert_count_fmt': '2-1アラート件数：{n}件',
    },
}

DATA_FONT = {
    'CN': Font(name='Microsoft YaHei', size=10),   # 中文告警插入行
    'JP': Font(name='MS PGothic', size=10),
}

# 2-1 告警件数行 (字号 12)
ALERT_COUNT_FONT = {
    'CN': Font(name='Microsoft YaHei', size=12),
    'JP': Font(name='MS PGothic', size=12),
}

# 资源表数据格式: 所有边框 + 居中 (仅用于脚本填入的单元格)
_THIN = Side(style='thin')
RES_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)
RES_ALIGN = Alignment(horizontal='center', vertical='center', wrap_text=True)
RES_FONT = {
    'CN': Font(name='Microsoft YaHei UI', size=10),
    'JP': Font(name='MS PGothic', size=10),
}

SYS_DISK_COLOR = '4472C4'          # 系统盘固定蓝(Disk 多线图)
DISK_WARM_COLORS = ['ED7D31', 'FFC000', 'C00000', 'FF6347', 'D2691E', 'FF7C80']  # 数据盘暖色循环
GRIDLINE_GRAY = 'D9D9D9'           # 资源图 Y 轴水平网格线浅灰
CHART_HEIGHT_ROWS = 15             # 资源页图表高度(行), 图顶在 ■标题行下一行


def init_logger():
    log_dir = os.path.normpath(os.path.join(os.path.dirname(__file__), '../../jira/log'))
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, LOG_FILE)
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
    """替代 ws.insert_rows: 修 openpyxl 3.1.5 插入行后合并错乱 (旧合并不清留副本)."""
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


# --- 配置 / 数据 ---
def load_config(script_dir):
    cfg_dir = os.path.normpath(os.path.join(script_dir, '../../jira/config'))
    return safe_read_csv(os.path.join(cfg_dir, 'opreport_hosts.csv'))


def load_all_data(script_dir):
    def p(rel): return os.path.normpath(os.path.join(script_dir, rel))
    data_dir = p('../../jira/data')
    output_dir = p('../../jira/monthly_report')
    os.makedirs(output_dir, exist_ok=True)
    alert_csv = os.path.join(data_dir, 'jira_get_alert.csv')
    ecs_csv = os.path.join(data_dir, 'aliyun_ecs_op.csv')
    cmd_csv = os.path.join(data_dir, 'aliyun_op_cmd_summary.csv')
    for f in [alert_csv, ecs_csv, cmd_csv]:
        if not os.path.exists(f):
            raise FileNotFoundError(f"关键文件不存在: {f}")
    return {
        'data_dir': data_dir, 'output_dir': output_dir,
        'alert': safe_read_csv(alert_csv), 'ecs': safe_read_csv(ecs_csv),
        'cmd_summary': safe_read_csv(cmd_csv),
        'rds_op': safe_read_csv(os.path.join(data_dir, 'aliyun_rds_op.csv')) if os.path.exists(os.path.join(data_dir, 'aliyun_rds_op.csv')) else pd.DataFrame(),
        'rds_cmd': safe_read_csv(os.path.join(data_dir, 'aliyun_rds_cmd_summary.csv')) if os.path.exists(os.path.join(data_dir, 'aliyun_rds_cmd_summary.csv')) else pd.DataFrame(),
    }


def get_hosts(hosts_df):
    """白名单 [(display 服务器名, account, inst_id, rtype, instance InstanceName), ...] 按CSV行序."""
    sub = hosts_df[hosts_df['Project Key'] == PROJECT_KEY]
    out = []
    for _, r in sub.iterrows():
        out.append((str(r['服务器名']), str(r['资源所属账号']), str(r.get('InstanceId', '') or ''),
                    str(r.get('资源类型', 'ECS')), str(r.get('InstanceName', '') or '')))
    return out


def get_alerts_for_project(alert_df, host_keys, target_year, target_month):
    """host_keys = display 与 instance 名集合 (告警目标匹配任一). jira-ch 用中国时(+0800)."""
    proj = alert_df[alert_df['Project Key'] == PROJECT_KEY].copy() if 'Project Key' in alert_df.columns else pd.DataFrame()
    if proj.empty:
        return pd.DataFrame()
    if '备注' in proj.columns:
        proj = proj[proj['备注'].astype(str).str.strip() != '不记录月报']
    keys = set(k.lower() for k in host_keys)
    if '告警目标' in proj.columns:
        proj = proj[proj['告警目标'].astype(str).str.lower().isin(keys)]
    if proj.empty:
        return pd.DataFrame()
    proj['告警检测日时'] = pd.to_datetime(proj['告警检测日时'], errors='coerce', utc=True
                                     ).dt.tz_convert('Asia/Shanghai').dt.tz_localize(None)
    proj = proj.dropna(subset=['告警检测日时'])
    start = datetime(target_year, target_month, 1)
    end = start + relativedelta(months=1) - timedelta(seconds=1)
    return proj[(proj['告警检测日时'] >= start) & (proj['告警检测日时'] <= end)].sort_values('告警检测日时')


def load_monitoring_data(data_dir, account, instance_names, metric_type, is_rds=False):
    """加载主机监控时序. 文件按 InstanceName 命名: {metric}_{name}.csv / rds_{metric}_{name}.csv.
    instance_names: 候选名列表 (InstanceName 优先, 服务器名兜底)."""
    monitor_dir = os.path.join(data_dir, f'监控数据_{account}')
    if not os.path.exists(monitor_dir):
        return pd.DataFrame()
    prefix = f'rds_{metric_type}_' if is_rds else f'{metric_type}_'
    for candidate in instance_names:
        if not candidate:
            continue
        f = os.path.join(monitor_dir, f'{prefix}{candidate}.csv')
        if os.path.exists(f):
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


def alert_incident_groups(current_alerts):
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


# --- 图表字体 (CN=Microsoft YaHei / JP=MS PGothic, 2026-09-17) ---
CHART_FONT = {'CN': 'Microsoft YaHei', 'JP': 'MS PGothic'}


def _chart_char_props(size=None, lang='CN'):
    """图表文字属性: 按 lang 取字体 (latin+ea 都指定, 假名/汉字走 ea 字体)"""
    face = CHART_FONT[lang]
    kwargs = {'latin': DrawFont(typeface=face), 'ea': DrawFont(typeface=face)}
    if size:
        kwargs['sz'] = size
    return CharacterProperties(**kwargs)


def _chart_txpr(size=None, rot=None, lang='CN'):
    """图表文本块 (txPr): 按 lang 默认字体; rot=0 可防轴标签旋转"""
    body = RichTextProperties(rot=rot) if rot is not None else RichTextProperties()
    return RichText(bodyPr=body, p=[Paragraph(
        pPr=ParagraphProperties(defRPr=_chart_char_props(size, lang)),
        endParaRPr=_chart_char_props(size, lang))])


def _apply_chart_font(chart, size=None, x_rot=None, lang='CN'):
    """图表内全文本 (标题/轴刻度/图例) 按 lang 统一字体 (2026-09-17)。
    在 add_chart 前调用。size=None 保持原有默认字号只换字体。
    注意: openpyxl 3.1.5 ChartBase 无 txPr 字段(赋值不序列化), 图表"整体默认"字体
    由保存后 _apply_chartspace_default_font 注入 chart XML 实现。"""
    for ax in (chart.x_axis, chart.y_axis):
        if ax is not None:
            ax.txPr = _chart_txpr(size, rot=x_rot if ax is chart.x_axis else None, lang=lang)
    if chart.legend is not None:
        chart.legend.txPr = _chart_txpr(size, lang=lang)
    t = chart.title
    if t is not None and t.tx is not None and t.tx.rich is not None:
        for p in t.tx.rich.p:
            # openpyxl 默认已生成空 defRPr(latin=None) -> 必须整体替换才生效
            if p.pPr is None:
                p.pPr = ParagraphProperties(defRPr=_chart_char_props(size, lang))
            else:
                p.pPr.defRPr = _chart_char_props(size, lang)
            for rr in (p.r or []):
                rr.rPr = _chart_char_props(size, lang)
            if p.endParaRPr is not None:
                p.endParaRPr = _chart_char_props(size, lang)


# --- Sheet 填充 ---
def _replace_date_placeholders(ws, target_year, target_month, max_row=10):
    for r in range(1, max_row + 1):
        v = ws.cell(r, 1).value
        if isinstance(v, str) and ('YYYY' in v or 'M月' in v):
            ws.cell(r, 1).value = v.replace('YYYY', str(target_year)).replace('M月', f'{target_month}月')


def populate_cover(wb, lang, target_year, target_month, today):
    """封面: 模板已固定公司名/系统名, 仅替换 YYYY/M月 占位 + 填制作日期."""
    sn = SHEETS[lang]['cover']
    if sn not in wb.sheetnames:
        return
    ws = wb[sn]
    _replace_date_placeholders(ws, target_year, target_month, max_row=10)
    d = f"{today.year}/{today.month}/{today.day}"
    ws.cell(29, 1).value = COVER_SIGN[lang].format(d=d)
    logger.info(f"【{lang} 表紙】{COMPANY[lang]} / {SYSTEM_NAME[lang]}")


def _set_cell(ws, row, col, value, lang):
    c = ws.cell(row=row, column=col)
    c.value = value
    c.font = DATA_FONT[lang]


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


def _res_cell(ws, r, c, value, lang):
    """资源表数据单元格填入 + 边框/居中/字体 (仅脚本填入的格子)."""
    cell = ws.cell(r, c)
    try:
        cell.value = value
        cell.border = RES_BORDER
        cell.alignment = RES_ALIGN
        cell.font = RES_FONT[lang]
    except AttributeError:
        pass  # MergedCell 跳过


def _fill_resource_table(ws, lang, layout, cmd_proj, ecs_info, rds_info, hosts, offset):
    """资源表: 服务器名固定 (模板 B 列定位), 磁盘大小 L/N 用模板固定值不填写.
    填: D CPU核 / E-G CPU min-max-avg / H 内存GB / I-K Mem min-max-avg / M 系统盘max / O 数据盘max."""
    L = layout
    cpu_row = None
    for r in range(L['table_header_row'] + 1, ws.max_row + 1):
        v = ws.cell(r, 1).value
        if isinstance(v, str) and v.strip().startswith('【CPU】'):
            cpu_row = r
            break
    scan_end = (cpu_row - 1) if cpu_row else ws.max_row
    host_rows = {}
    for r in range(L['table_header_row'] + 1, scan_end + 1):
        v = ws.cell(r, 2).value
        if isinstance(v, str) and v.strip():
            host_rows.setdefault(v.strip().lower(), r)
    filled = 0
    for (host, account, inst_id, rtype, instance) in hosts:
        r = host_rows.get(host.lower())
        if r is None:
            logger.warning(f"  【{lang} 资源表】模板未找到主机 {host}, 跳过")
            continue
        if rtype == 'RDS':
            ri = rds_info.get(host.lower(), {})
            _res_cell(ws, r, 4, ri.get('cpu', '-'), lang)        # D CPU核数
            _res_cell(ws, r, 5, ri.get('cpu_min', '-'), lang)    # E
            _res_cell(ws, r, 6, ri.get('cpu_max', '-'), lang)    # F
            _res_cell(ws, r, 7, ri.get('cpu_avg', '-'), lang)    # G
            _res_cell(ws, r, 8, ri.get('mem_gb', '-'), lang)     # H
            _res_cell(ws, r, 9, ri.get('mem_min', '-'), lang)    # I (SQLServer RDS 无 -> '-')
            _res_cell(ws, r, 10, ri.get('mem_max', '-'), lang)
            _res_cell(ws, r, 11, ri.get('mem_avg', '-'), lang)
            # L/M/N: 模板固定值('-'), 不填写;  O 数据盘最大使用率
            _res_cell(ws, r, 15, ri.get('disk_max', '-'), lang)
            filled += 1
            logger.info(f"  【{lang} 资源表】{host} (RDS): 填充完成")
            continue
        rows = cmd_proj[cmd_proj['InstanceName'].astype(str).str.lower() == host.lower()] if not cmd_proj.empty else pd.DataFrame()
        if rows.empty and instance and instance.lower() != host.lower():
            rows = cmd_proj[cmd_proj['InstanceName'].astype(str).str.lower() == instance.lower()] if not cmd_proj.empty else pd.DataFrame()
        info = ecs_info.get(host.lower(), {}) or ecs_info.get((instance or '').lower(), {})
        if rows.empty:
            # 无 cmd 数据: 仅填规格 (D/H), 使用率留模板
            _res_cell(ws, r, 4, info.get('cpu', ''), lang)
            _res_cell(ws, r, 8, info.get('mem_gb', ''), lang)
            logger.warning(f"  【{lang} 资源表】{host}: 无 cmd 数据, 使用率留模板")
            continue
        first = rows.iloc[0]
        sys_rows = rows[rows['盘符'].astype(str).apply(_is_system_disk)]
        sys_row = sys_rows.iloc[0] if not sys_rows.empty else first
        data_cands = rows[~rows['盘符'].astype(str).apply(_is_system_disk)]
        data_row = data_cands.loc[data_cands['磁盘大小(GB)'].apply(_to_float).idxmax()] if not data_cands.empty else None
        _res_cell(ws, r, 4, info.get('cpu', first.get('CPU(核)', '')), lang)      # D
        _res_cell(ws, r, 5, first.get('CPU最小使用率(%)', ''), lang)               # E
        _res_cell(ws, r, 6, first.get('CPU最大使用率(%)', ''), lang)               # F
        _res_cell(ws, r, 7, first.get('CPU平均使用率(%)', ''), lang)               # G
        _res_cell(ws, r, 8, info.get('mem_gb', ''), lang)                         # H
        _res_cell(ws, r, 9, first.get('内存最小使用率(%)', ''), lang)               # I
        _res_cell(ws, r, 10, first.get('内存最大使用率(%)', ''), lang)              # J
        _res_cell(ws, r, 11, first.get('内存平均使用率(%)', ''), lang)              # K
        # L/N 磁盘大小: 模板固定值, 脚本不填写
        _res_cell(ws, r, 13, sys_row.get('磁盘最大使用率（%)', ''), lang)           # M 系统盘max
        if data_row is not None:
            _res_cell(ws, r, 15, data_row.get('磁盘最大使用率（%)', ''), lang)      # O 数据盘max
        else:
            _res_cell(ws, r, 15, '-', lang)
        filled += 1
    logger.info(f"【{lang} 资源表】定位填入 {filled}/{len(hosts)} 台 (服务器名/磁盘大小=模板固定)")


def populate_summary(wb, lang, current_alerts, cmd_proj, ecs_info, rds_info, hosts,
                     target_year, target_month, today):
    sn = SHEETS[lang]['summary']
    if sn not in wb.sheetnames:
        return
    ws = wb[sn]
    L = LAYOUT[lang]
    _replace_date_placeholders(ws, target_year, target_month, max_row=2)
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

    # ■告警内容 / 検知内容 (在 expl 下方, 插入不影响 alert_count/expl)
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
    groups = alert_incident_groups(current_alerts)
    if alert_count <= 0 or not groups:
        _set_cell(ws, inc_row, 1, L['no_alert_incident'], lang)
    else:
        _set_cell(ws, inc_row, 1, None, lang)
        if len(groups) > 1:
            safe_insert_rows(ws, inc_row + 1, len(groups) - 1)
            offset += len(groups) - 1
        for gi, (reason, nums) in enumerate(groups):
            _set_cell(ws, inc_row + gi, 1, incident_line(nums, reason, lang), lang)

    # 资源表 (服务器名固定定位填入, 不插行, 不影响图表)
    _fill_resource_table(ws, lang, L, cmd_proj, ecs_info, rds_info, hosts, offset)

    # BarChart (alert_count+1 ~ expl-2, 用 overview offset)
    _create_alert_chart(wb, ws, lang, L['alert_count_row'] + chart_ov, L['expl_row'] + chart_ov)
    logger.info(f"【{lang} 総評】alert={alert_count} groups={len(groups)} offset={offset} chart_ov={chart_ov}")


def _create_alert_chart(wb, ws, lang, alert_count_row_1idx, expl_row_1idx):
    """BarChart: twoCellAnchor A{AC+1} ~ O{expl-2}, 引用推移 sheet. 全文本按 lang."""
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
    _apply_chart_font(chart, size=900, x_rot=0, lang=lang)   # X轴水平 + 全文本按 lang
    chart.plot_area.dTable = DataTable(showHorzBorder=True, showVertBorder=True, showKeys=True)
    chart.legend = None
    # 绘画区上方留白 (ManualLayout y=0.10); 设 chart.layout 而非 plot_area.layout
    chart.layout = Layout(manualLayout=ManualLayout(
        layoutTarget='inner', xMode='edge', yMode='edge', wMode='edge', hMode='edge',
        x=0.08, y=0.10, w=0.90, h=0.80))
    chart.anchor = TwoCellAnchor(
        _from=AnchorMarker(col=0, colOff=0, row=alert_count_row_1idx, rowOff=0),
        to=AnchorMarker(col=14, colOff=0, row=expl_row_1idx - 3, rowOff=0))
    ws.add_chart(chart)
    logger.info(f"【{lang} BarChart】row {alert_count_row_1idx + 1}~{expl_row_1idx - 2}")


def populate_trend(wb, lang, hosts, current_alerts, prev_alerts):
    """推移: 仅维护第一块 (对象/上月/本月, 首个空行止), 模板第二块(监视对象)不动.
    主机数 > 模板第一块行数时在块尾插入行 (safe_insert_rows 同步推移第二块合并)."""
    sn = SHEETS[lang]['trend']
    if sn not in wb.sheetnames:
        return
    ws = wb[sn]
    # 第一块结束行 = 第一个 B 列为空的行
    block_end = ws.max_row + 1
    for r in range(3, ws.max_row + 1):
        v = ws.cell(r, 2).value
        if v is None or str(v).strip() == '':
            block_end = r
            break
    block_size = max(0, block_end - 3)
    if len(hosts) > block_size:
        safe_insert_rows(ws, block_end, len(hosts) - block_size)
    n_rows = len(hosts)
    region_end = 3 + n_rows  # 清空/写入区域: rows 3 .. region_end-1
    # 解除区域内相交合并
    for mr in list(ws.merged_cells.ranges):
        if mr.min_row < region_end and mr.max_row >= 3:
            ws.unmerge_cells(str(mr))
    for r in range(3, region_end):
        for c in range(1, ws.max_column + 1):
            try:
                ws.cell(r, c).value = None
            except AttributeError:
                pass
    # 表头 (row2) 模板已固定 (対象/前月/今月 或 对象/上月/本月), 不改
    host_keys = {}
    for (host, _, _, _, instance) in hosts:
        host_keys[host] = [k for k in {host.lower(), (instance or '').lower()} if k]
    for idx, (host, _, _, _, _) in enumerate(hosts):
        r = 3 + idx
        ws.cell(r, 2).value = host
        keys = host_keys[host]
        prev_c = len(prev_alerts[prev_alerts['告警目标'].astype(str).str.lower().isin(keys)]) if not prev_alerts.empty else 0
        cur_c = len(current_alerts[current_alerts['告警目标'].astype(str).str.lower().isin(keys)]) if not current_alerts.empty else 0
        ws.cell(r, 3).value = prev_c
        ws.cell(r, 4).value = cur_c
    logger.info(f"【{lang} 推移】{n_rows}对象 (第一块重写{'' if n_rows <= block_size else f', 插入{n_rows - block_size}行'}, 第二块保留模板)")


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
    """共享 datetime 列 + N 盘 average 列(表头=盘符, 供图例 title_from_data)."""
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


def _calc_y_range(vals):
    """Y 轴范围: max 向上取5的倍数(最小5), min 向下取10的倍数."""
    vals = pd.to_numeric(pd.Series(vals), errors='coerce').dropna()
    avg_max = float(vals.max()) if not vals.empty else 0.0
    avg_min = float(vals.min()) if not vals.empty else 0.0
    y_max = max(5, math.ceil(avg_max / 5) * 5)
    y_min = math.floor(avg_min / 10) * 10
    if y_max <= y_min:
        y_max = y_min + 5
    return y_min, y_max


def _base_scatter_chart(title, y_min, y_max, target_year, target_month):
    """ScatterChart 公共设置 (轴/网格/字体). 图例/布局由调用方按单线/多线补."""
    chart = ScatterChart()
    chart.title = title
    chart.style = 10
    chart.y_axis.number_format = '0"%"'
    chart.y_axis.scaling.min = y_min
    chart.y_axis.scaling.max = y_max
    chart.y_axis.majorUnit = 5
    chart.y_axis.tickLblPos = 'nextTo'
    chart.y_axis.delete = False
    chart.y_axis.majorGridlines = ChartLines(spPr=GraphicalProperties(ln=LineProperties(solidFill=GRIDLINE_GRAY)))
    _chart_x_axis(chart, target_year, target_month)
    return chart


def _anchor_rows(title_row):
    """图表锚: 顶=■标题行下一行(0-indexed=title_row), 底=+CHART_HEIGHT_ROWS."""
    return title_row, title_row + CHART_HEIGHT_ROWS


def _add_scatter_chart_single(ws, title, title_row, data_col, df, target_year, target_month, lang='CN'):
    """单线 ScatterChart (CPU/Memory, 或 Disk 无盘符): 无图例."""
    y_min, y_max = _calc_y_range(df['average'])
    chart = _base_scatter_chart(title, y_min, y_max, target_year, target_month)
    chart.legend = None
    chart.layout = Layout(manualLayout=ManualLayout(
        layoutTarget='inner', xMode='edge', yMode='edge', wMode='edge', hMode='edge',
        x=0.1, y=0.10, w=0.85, h=0.85))
    n_pts = len(df)
    xvalues = Reference(ws, min_col=data_col, min_row=title_row + 1, max_row=title_row + n_pts)
    yvalues = Reference(ws, min_col=data_col + 1, min_row=title_row, max_row=title_row + n_pts)
    series = Series(yvalues, xvalues, title_from_data=True)
    series.marker = Marker(symbol='none')
    series.graphicalProperties = GraphicalProperties()
    series.graphicalProperties.line = LineProperties(solidFill=SYS_DISK_COLOR, w=12700)
    chart.series.append(series)
    _apply_chart_font(chart, lang=lang)          # 全文本按 lang
    r0, r1 = _anchor_rows(title_row)
    chart.anchor = TwoCellAnchor(
        _from=AnchorMarker(col=1, colOff=0, row=r0, rowOff=0),
        to=AnchorMarker(col=13, colOff=0, row=r1, rowOff=0))
    ws.add_chart(chart)


def _add_scatter_chart_multi(ws, title, title_row, data_col, pivot, target_year, target_month, lang='CN'):
    """多线 ScatterChart (Disk 每盘一线): 系统盘蓝/数据盘暖色, 共享X, 右图例.
    单盘(1 series): Excel 单系列散点图图例回退显首个 X 值(日期) -> 关图例、盘符附标题."""
    y_min, y_max = _calc_y_range(pivot.to_numpy().ravel())
    n_disks = len(pivot.columns)
    if n_disks == 1:
        chart = _base_scatter_chart(f"{title} [{pivot.columns[0]}]", y_min, y_max, target_year, target_month)
        chart.legend = None
        chart.layout = Layout(manualLayout=ManualLayout(
            layoutTarget='inner', xMode='edge', yMode='edge', wMode='edge', hMode='edge',
            x=0.1, y=0.10, w=0.90, h=0.85))
    else:
        chart = _base_scatter_chart(title, y_min, y_max, target_year, target_month)
        chart.legend = Legend()
        chart.legend.position = 'r'
        chart.layout = Layout(manualLayout=ManualLayout(
            layoutTarget='inner', xMode='edge', yMode='edge', wMode='edge', hMode='edge',
            x=0.08, y=0.10, w=0.85, h=0.85))
    n_pts = len(pivot)
    xvalues = Reference(ws, min_col=data_col, min_row=title_row + 1, max_row=title_row + n_pts)
    data_color_i = 0
    for i, pf in enumerate(pivot.columns):
        col = data_col + 1 + i
        yvalues = Reference(ws, min_col=col, min_row=title_row, max_row=title_row + n_pts)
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
    _apply_chart_font(chart, lang=lang)          # 全文本按 lang
    r0, r1 = _anchor_rows(title_row)
    chart.anchor = TwoCellAnchor(
        _from=AnchorMarker(col=1, colOff=0, row=r0, rowOff=0),
        to=AnchorMarker(col=13, colOff=0, row=r1, rowOff=0))
    ws.add_chart(chart)


def _find_res_title_rows(ws, label):
    """扫描资源 sheet B 列 ■ 标题, 返回 [(title_row, host), ...]. 标题格式: ■{host}({label}使用率)"""
    out = []
    suffix = f'({label}使用率)'
    for cell in ws['B']:
        v = cell.value
        if isinstance(v, str) and v.strip().startswith('■') and v.strip().endswith(suffix):
            host = v.strip()[1:-len(suffix)]
            out.append((cell.row, host))
    return out


def populate_resource_sheet(wb, lang, metric_type, hosts, data_dir, target_year, target_month):
    """资源 sheet: 模板已预建 ■ 标题 (服务器名固定), 按标题行定位画图, 不写标题不改名."""
    sn = SHEETS[lang][metric_type]
    if sn not in wb.sheetnames:
        return
    ws = wb[sn]
    label = {'cpu': 'CPU', 'memory': 'Memory', 'disk': 'Disk'}[metric_type]
    title_rows = _find_res_title_rows(ws, label)
    if not title_rows:
        logger.warning(f"  [{sn}] 模板无 ■ 标题, 跳过")
        return
    # display/instance -> (host, account, rtype, instance) 查找表
    lookup = {}
    for (host, account, inst_id, rtype, instance) in hosts:
        lookup[host.lower()] = (host, account, rtype, instance)
        if instance:
            lookup.setdefault(instance.lower(), (host, account, rtype, instance))
    cur_data_col = 20  # T列起, Disk 多线按盘数推进
    n_drawn = 0
    for title_row, host in title_rows:
        entry = lookup.get(host.lower())
        if entry is None:
            logger.warning(f"  [{sn}] ■标题 {host} 不在白名单, 跳过")
            continue
        host, account, rtype, instance = entry
        is_rds = (rtype == 'RDS')
        df = load_monitoring_data(data_dir, account, [instance, host], metric_type, is_rds=is_rds)
        if df.empty or 'datetime' not in df.columns:
            logger.info(f"  [{sn}] {host}: 无{label}监控数据, 跳过画图")
            continue
        # 只取目标月: 监控CSV常含上月+本月, X轴按目标月
        _dt = df['datetime']
        df = df[(_dt.dt.year == target_year) & (_dt.dt.month == target_month)].copy()
        if df.empty:
            logger.info(f"  [{sn}] {host}: 目标月{target_year}-{target_month:02d}无{label}数据, 跳过画图")
            continue
        if metric_type == 'disk' and '盘符' in df.columns:
            d = df.dropna(subset=['盘符']).copy()
            d['average'] = pd.to_numeric(d['average'], errors='coerce')
            pivot = (d.pivot_table(index='datetime', columns='盘符', values='average',
                                   aggfunc='mean').sort_index())
            if pivot.empty:
                logger.info(f"  [{sn}] {host}: 盘符 pivot 为空, 跳过画图")
                continue
            sys_p = [p for p in pivot.columns if _is_system_disk(p)]
            data_p = [p for p in pivot.columns if not _is_system_disk(p)]
            pivot = pivot[sys_p + data_p]          # 系统盘在前 -> 蓝色优先
            _write_disk_multiline_data(ws, title_row, cur_data_col, pivot)
            _add_scatter_chart_multi(ws, f"{host} ({label}使用率)", title_row, cur_data_col,
                                     pivot, target_year, target_month, lang=lang)
            cur_data_col += 1 + len(pivot.columns)   # 1 共享 X + N 盘
        else:
            # 单线 (CPU/Memory, 或 Disk 无盘符的 RDS)
            data_col = cur_data_col
            ws.cell(title_row, data_col).value = 'datetime'
            ws.cell(title_row, data_col + 1).value = 'average'
            for pi, (_, pt) in enumerate(df.iterrows()):
                r = title_row + 1 + pi
                dc = ws.cell(r, data_col)
                dc.value = pt['datetime']
                dc.number_format = 'm月d日'
                ws.cell(r, data_col + 1).value = pt.get('average', 0)
            _add_scatter_chart_single(ws, f"{host} ({label}使用率)", title_row, data_col,
                                      df, target_year, target_month, lang=lang)
            cur_data_col += 2
        n_drawn += 1
    logger.info(f"【{lang} {sn}】画图 {n_drawn}/{len(title_rows)} 标题")


# --- 主逻辑 ---
def _v(x):
    return '-' if (x is None or (isinstance(x, float) and pd.isna(x)) or str(x).strip() in ('', 'nan', 'N/A')) else x


def build_one(hosts, data, target_year, target_month, today, lang):
    wl_names = [h[0] for h in hosts]
    wl_instances = [h[4] for h in hosts]
    host_keys = list(dict.fromkeys([k for k in wl_names + wl_instances if k]))
    accounts = sorted({h[1] for h in hosts})
    cmd_proj = data['cmd_summary'][data['cmd_summary']['资源所属账号'].isin(accounts)].copy() if accounts else pd.DataFrame()
    ecs_info = {}
    ecs_proj = data['ecs'][data['ecs']['资源所属账号'].isin(accounts)] if accounts else pd.DataFrame()
    for _, r in ecs_proj.iterrows():
        iname = str(r['InstanceName'])
        ecs_info[iname.lower()] = {
            'cpu': r.get('CPU(核)'),
            'mem_gb': int(r['Memory(MB)'] / 1024) if pd.notna(r.get('Memory(MB)')) else '',
        }
    # RDS 信息 (rds_op 规格 + rds_cmd 使用率), 按 DBInstanceDescription 匹配
    rds_info = {}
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
    current_alerts = get_alerts_for_project(data['alert'], host_keys, target_year, target_month)
    prev_start = datetime(target_year, target_month, 1) - relativedelta(months=1)
    prev_alerts = get_alerts_for_project(data['alert'], host_keys, prev_start.year, prev_start.month)
    logger.info(f"{PROJECT_KEY} [{lang}]: 白名单{len(hosts)}台, 今月告警{len(current_alerts)}件, 前月{len(prev_alerts)}件")

    tpl_path = os.path.join(data['output_dir'], TEMPLATE[lang])
    if not os.path.exists(tpl_path):
        raise FileNotFoundError(f"模板不存在: {tpl_path}")
    wb = load_workbook(tpl_path)
    populate_cover(wb, lang, target_year, target_month, today)
    populate_trend(wb, lang, hosts, current_alerts, prev_alerts)
    populate_summary(wb, lang, current_alerts, cmd_proj, ecs_info, rds_info, hosts, target_year, target_month, today)
    for mt in ['cpu', 'memory', 'disk']:
        populate_resource_sheet(wb, lang, mt, hosts, data['data_dir'], target_year, target_month)

    out_dir = os.path.join(data['output_dir'], PROJECT_KEY)
    os.makedirs(out_dir, exist_ok=True)
    ym = f"{target_year}{target_month:02d}"
    out_name = f"【{COMPANY[lang]}】{REPORT_NAME[lang]}({ym}).xlsx"
    out_path = os.path.join(out_dir, out_name)
    wb.save(out_path)
    # 修复页脚: 补回 xml:space="preserve", 防止 "&P-1" 被 Excel 误解析为 页码+1 (1->21)
    _restore_footer_space_preserve(out_path)
    # 图表整体默认字体: chartSpace 注入 lang 对应字体 (openpyxl 不序列化 chart.txPr)
    _apply_chartspace_default_font(out_path, lang)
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
                    # 页脚文本本身无尾随空格时 (如 TTBCBS/TCHFABS 模板 "&C&P-1"),
                    # Excel 对结尾 "&P-1" 解析退化 (1->21), 统一补尾空格兜底
                    text = re.sub(
                        r'&amp;P-1(?=</(?:odd|even|first)Footer>)',
                        '&amp;P-1  ', text)
                    data = text.encode('utf-8')
                zout.writestr(item, data)

    _atomic_replace(tmp_path, xlsx_path)
    logger.info("headerFooter xml:space=\"preserve\" 补回完成")


# chartSpace 级默认字体 txPr (整体默认: 数据表/数据标签等未显式指定字体的文本).
# openpyxl 输出的 chart XML 用默认命名空间(无 c: 前缀), a: 命名空间需逐元素内联声明.
_A_NS = 'http://schemas.openxmlformats.org/drawingml/2006/main'


def _chartspace_txpr(lang):
    """chartSpace 级默认字体 txPr: 按 lang (CN=Microsoft YaHei / JP=MS PGothic)."""
    face = CHART_FONT[lang]
    endlang = 'zh-CN' if lang == 'CN' else 'ja-JP'
    return (
        '<txPr>'
        f'<a:bodyPr xmlns:a="{_A_NS}"/><a:lstStyle xmlns:a="{_A_NS}"/>'
        f'<a:p xmlns:a="{_A_NS}"><a:pPr><a:defRPr>'
        f'<a:latin typeface="{face}"/><a:ea typeface="{face}"/>'
        f'</a:defRPr></a:pPr><a:endParaRPr lang="{endlang}"/></a:p></txPr>')


def _atomic_replace(src, dst, retries=5, wait=0.8):
    """os.replace 带重试: 新写入的 xlsx 可能被杀毒/索引器瞬时锁定 (WinError 5)。
    重试耗尽后降级为直接覆写 dst (Excel 打开文件时 os.replace 被拒但允许写入),
    保证页脚/chartSpace 后处理不因文件占用而整体失败。"""
    for i in range(retries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == retries - 1:
                with open(src, 'rb') as fsrc:
                    payload = fsrc.read()
                with open(dst, 'wb') as fdst:
                    fdst.write(payload)
                try:
                    os.remove(src)
                except OSError:
                    pass  # tmp 删除失败不影响结果
                return
            time.sleep(wait)


def _apply_chartspace_default_font(xlsx_path, lang):
    """保存后给每个 chart XML 的 chartSpace 注入默认字体 txPr (按 lang)。
    openpyxl 3.1.5 ChartBase 无 txPr 字段 (赋值不序列化), 只能后处理 XML。
    注入位置: </chart> 之后 (schema 顺序 chart -> spPr? -> txPr; 本脚本图表无 chartSpace spPr)。"""
    tmp_path = xlsx_path + '.tmp3'
    pat = re.compile(r'(</chart>)(</chartSpace>)')
    with zipfile.ZipFile(xlsx_path, 'r') as zin:
        with zipfile.ZipFile(tmp_path, 'w', zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if re.match(r'xl/charts/chart\d+\.xml', item.filename):
                    text = data.decode('utf-8')
                    text = pat.sub(r'\1' + _chartspace_txpr(lang) + r'\2', text, count=1)
                    data = text.encode('utf-8')
                zout.writestr(item, data)

    _atomic_replace(tmp_path, xlsx_path)
    logger.info(f"chartSpace 默认字体 {CHART_FONT[lang]} 注入完成")


def main():
    logger.info("=" * 80)
    logger.info(f"{PROJECT_KEY} 运维月报生成开始: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    try:
        today = datetime.today()
        target_date = today.replace(day=1) - timedelta(days=1)
        target_year, target_month = target_date.year, target_date.month
        logger.info(f"目标月份: {target_year}年{target_month}月 (今日 {today.date()})")
        script_dir = os.path.dirname(os.path.abspath(__file__))
        hosts_df = load_config(script_dir)
        hosts = get_hosts(hosts_df)
        if not hosts:
            logger.warning(f"{PROJECT_KEY} 无白名单主机, 结束")
            return
        data = load_all_data(script_dir)
        for lang in LANGS:
            try:
                build_one(hosts, data, target_year, target_month, today, lang)
            except Exception as e:
                logger.error(f"{PROJECT_KEY} [{lang}] 失败: {e}", exc_info=True)
        logger.info("完成")
    except Exception as e:
        logger.error(f"程序失败: {e}", exc_info=True)


if __name__ == "__main__":
    main()
