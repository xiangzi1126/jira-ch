# -*- coding: utf-8 -*-
"""尤妮佳SAP系统运维月报自动生成 (UNICYSAP, 仅中文).

参考 jira-int make_monthly_opreport_TSIINFRA.py + DEV_WORKFLOW.md, 以及
jira-ch make_monthly_opreport.py (同目录兄弟脚本).

与人工月报 尤妮佳SAP系统运维报告书(202606).xlsx 对比生成. SAP 月报特点:
- 10 台主机 (unicharm_china 账号, 标签 env:sap-prod/sap-dev), InstanceName 与
  报表显示名不同 (如 SAP-XI-PO-服务器1 -> SAP XI（PO）服务器1), 用 config CSV 映射.
- 用 SAP 专属模板 运维月报模板_【尤妮佳生活用品（中国）有限公司】SAP系统运维报告书.xlsx
  (人工月报清理而成): 已预建
  总评资源表(10 主机 + 多行合并 + 3 列数据盘 N总容量/O已分配/P最大使用率 + 2 环境组)、
  NAS 子表、目录、资源(NAS) sheet、【CPU】/【内存】/【磁盘】/【备份】节、推移主机清单.
  脚本定位填入(DEV_WORKFLOW 模式), 保留模板合并/边框/样式, 不 clear+rebuild.
- 资源 sheet (CPU/Memory/Disk) 用原生 ScatterChart (非人工的 PNG 图片).
  Disk 每主机 2 图 (系统盘 + 数据盘). NAS sheet 无数据源, 留模板默认(不画图).
- 封面 A8 复刻人工两行标题: 首行系统名 'SAP系统', 次行 'YYYY年M月　系统运维报告书'.
- 纯 openpyxl (FC 无 Excel), 模板0公式, 保留合并, 定位填入+safe_insert_rows.
- 2026-09-16 与 TSIWMS 对齐: 磁盘大小 L/N/O 用模板固定值不填写(只填使用率 M/P);
  图表 标题/轴/图例/整体默认 字体统一 Microsoft YaHei (_apply_chart_font).
- 2026-09-16 NAS 数据接入: 采集脚本 aliyun_get_nas_metrics.py (CMS acs_nas) 输出
  监控数据_<账号>/nas_{AlignedSize,SecondaryAlignedSize}_<CSV名>.csv,
  文件系统清单 jira/config/opreport_sap_nas.csv (aliyun_get_nas_filesystems.py 枚举).
  已使用容量(GB) = 通用(AlignedSize)+低频(SecondaryAlignedSize) 月末最后一点 /1024^3
  (与人工月报口径一致, ASCS01/ERS11 实测完全吻合); 总评 NAS 子表填 M 列合并 top-left,
  资源(NAS) sheet 每挂载点画 1 张 ScatterChart (合计 GB).

已知差异 (可接受):
  1. UNICYSAP 在 jira_get_alert.csv 中 0 件告警 (人工月报记 6/8 HANA-02 内存告警),
     按 0 件生成 (同 TCHFABS 处理); 待 CSV 补全.
  2. 资源图为原生 ScatterChart (人工为 PNG 图片).
  3. cmd_summary 刷新漂移: 资源数值与人工月报可能不同 (以当前 API 为准).
  4. 模板资源表行跨度固定(按人工数据盘数); 若某主机数据盘数变化超跨度, 截断+告警(需更新模板).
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
PROJECT_KEY = 'UNICYSAP'
COMPANY = '尤妮佳生活用品（中国）有限公司'
REPORT_NAME = 'SAP系统运维报告书'          # 报告书全名 (文件名/日志用)
SYSTEM_NAME = 'SAP系统'                    # 封面首行系统名
COVER_TITLE = '系统运维报告书'             # 封面次行标题 (YYYY年M月　系统运维报告书)
ACCOUNT = 'unicharm_china'
TEMPLATE = '运维月报模板_【尤妮佳生活用品（中国）有限公司】SAP系统运维报告书.xlsx'
LANG = 'CN'                                # 仅中文

SHEETS = {
    'CN': {'cover': '封面', 'summary': '总评1-7', 'cpu': '资源 (CPU)', 'memory': '资源 (Memory)',
           'disk': '资源 (Disk)', 'trend': '推移'},
}

# 総評 LAYOUT (标准模板 CN 固定行号; 检测/事件/资源表在 expl 下方, 插入不移动 alert_count/expl).
LAYOUT = {
    'CN': {
        'greeting_row': 1, 'overview_row': 4, 'alert_count_row': 7, 'expl_row': 29,
        'detection_row': 31, 'incident_row': 34, 'table_title_row': 37,
        'no_alert_overview': '各服务器上均未发现异常，系统整体运行稳定。',
        'no_alert_detection': '系统运行平稳，未见异常。',
        'no_alert_incident': '系统运行平稳，未见异常。',
        'alert_count_fmt': '2-1告警件数：{n}件',
    },
}

DATA_FONT = Font(name='Microsoft YaHei', size=10)        # 中文告警插入行
RES_TITLE_FONT = Font(name='Microsoft YaHei', size=12)   # 资源 sheet ■标题 (12pt)
ALERT_COUNT_FONT = Font(name='Microsoft YaHei', size=14)  # 2-1告警件数 标题行
# 资源表用 SAP 专属模板 (预建合并/边框/样式), 定位填入保留模板样式, 不再覆盖边框

RESOURCE_TITLE_START_ROW = 3
RESOURCE_INTERVAL_ROWS = 15      # CPU/Memory 每主机间隔 (图高14行 + 2行空隙 ≈1cm)
DISK_INTERVAL_ROWS = 15          # Disk 每图间隔 (图高14行 + 2行空隙 ≈1cm)
CHART_HEIGHT_ROWS = 13           # 资源页图表高度固定 14 行 (与行距 interval 解耦)
RESOURCE_DATA_START_COL = 20     # T列, 每主机独立 2 列防重叠
SYS_DISK_COLOR = '4472C4'          # 系统盘固定蓝色(沿用单线主色)
DISK_WARM_COLORS = ['ED7D31', 'FFC000', 'C00000', 'FF6347', 'D2691E', 'FF7C80']  # 数据盘暖色循环
GRIDLINE_GRAY = 'D9D9D9'        # 资源图 Y 轴水平网格线浅灰

# 资源表列号 (总评, 1-indexed)
COL_ENV = 1       # A 环境
COL_HOST = 2      # B 服务器名 (B:C 合并)
COL_CPU_CORES = 4 # D CPU核数
COL_CPU_MIN, COL_CPU_MAX, COL_CPU_AVG = 5, 6, 7      # E F G
COL_MEM_GB = 8    # H 内存容量
COL_MEM_MIN, COL_MEM_MAX, COL_MEM_AVG = 9, 10, 11   # I J K
COL_SYS_SIZE = 12 # L 系统盘容量
COL_SYS_MAX = 13  # M 系统盘最大使用率
COL_DATA_TOTAL = 14  # N 数据盘总容量 (主机级)
COL_DATA_SIZE = 15   # O 数据盘已分配容量 (每盘)
COL_DATA_MAX = 16    # P 数据盘最大使用率 (每盘)

# NAS (总评子表 / 资源(NAS) sheet)
NAS_METRIC_USED = 'AlignedSize'          # 通用型NAS数据量(不含低频/归档), Byte
NAS_METRIC_IA = 'SecondaryAlignedSize'   # 低频介质数据量, Byte
COL_NAS_USED = 13     # M 已使用容量（GB）(M:P 合并 top-left)


# --- 图表字体 (Microsoft YaHei, 2026-09-17) ---
def _chart_char_props(size=None):
    """图表文字属性: Microsoft YaHei (latin+ea 都指定, 汉字走 ea 字体)"""
    kwargs = {'latin': DrawFont(typeface='Microsoft YaHei'), 'ea': DrawFont(typeface='Microsoft YaHei')}
    if size:
        kwargs['sz'] = size
    return CharacterProperties(**kwargs)


def _chart_txpr(size=None, rot=None):
    """图表文本块 (txPr): Microsoft YaHei 默认字体; rot=0 可防轴标签旋转"""
    body = RichTextProperties(rot=rot) if rot is not None else RichTextProperties()
    return RichText(bodyPr=body, p=[Paragraph(
        pPr=ParagraphProperties(defRPr=_chart_char_props(size)),
        endParaRPr=_chart_char_props(size))])


def _apply_chart_font(chart, size=None, x_rot=None, title_size=None):
    """图表内全文本 (标题/轴刻度/图例) 统一 Microsoft YaHei。
    在 add_chart 前调用。size=None 保持原有默认字号只换字体。
    title_size: 仅覆盖标题字号 (不传则与 size 一致)。
    注意: openpyxl 3.1.5 ChartBase 无 txPr 字段(赋值不序列化), 图表"整体默认"字体
    由保存后 _apply_chartspace_default_font 注入 chart XML 实现。"""
    for ax in (chart.x_axis, chart.y_axis):
        if ax is not None:
            ax.txPr = _chart_txpr(size, rot=x_rot if ax is chart.x_axis else None)
    if chart.legend is not None:
        chart.legend.txPr = _chart_txpr(size)
    t = chart.title
    if t is not None and t.tx is not None and t.tx.rich is not None:
        _tsz = title_size if title_size is not None else size
        for p in t.tx.rich.p:
            # openpyxl 默认已生成空 defRPr(latin=None) -> 必须整体替换才生效
            if p.pPr is None:
                p.pPr = ParagraphProperties(defRPr=_chart_char_props(_tsz))
            else:
                p.pPr.defRPr = _chart_char_props(_tsz)
            for rr in (p.r or []):
                rr.rPr = _chart_char_props(_tsz)
            if p.endParaRPr is not None:
                p.endParaRPr = _chart_char_props(_tsz)


def init_logger():
    log_dir = os.path.normpath(os.path.join(os.path.dirname(__file__), '../../jira/log'))
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, 'monthly_opreport_unicysap.log')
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
    cfg = os.path.normpath(os.path.join(script_dir, '../../jira/config/opreport_sap_hosts.csv'))
    return safe_read_csv(cfg)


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
    }


def get_sap_hosts(hosts_df):
    """返回 [(display, instance, inst_id, env, account), ...] 按 config 行顺序."""
    out = []
    for _, r in hosts_df.iterrows():
        out.append((str(r['服务器名']), str(r['InstanceName']), str(r.get('InstanceId', '') or ''),
                    str(r['环境']), str(r['资源所属账号'])))
    return out


def get_alerts_for_project(alert_df, project_key, host_keys, target_year, target_month):
    """host_keys = display 与 instance 名集合 (告警目标匹配任一). jira-ch 用中国时 +0800."""
    proj = alert_df[alert_df['Project Key'] == project_key].copy() if 'Project Key' in alert_df.columns else pd.DataFrame()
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


def load_monitoring_data(data_dir, account, instance_name, metric_type):
    """加载主机监控时序 (按 InstanceName 匹配文件). ECS: {metric}_{name}.csv."""
    monitor_dir = os.path.join(data_dir, f'监控数据_{account}')
    if not os.path.exists(monitor_dir):
        return pd.DataFrame()
    prefix = f'{metric_type}_'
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


# --- NAS 数据 (CMS acs_nas, aliyun_get_nas_metrics.py 采集) ---
def load_nas_config(script_dir):
    """NAS 挂载点配置: 资源所属账号, 挂载点, CSV名, FileSystemId. 缺文件返回空 DF."""
    cfg = os.path.normpath(os.path.join(script_dir, '../../jira/config/opreport_sap_nas.csv'))
    if not os.path.exists(cfg):
        logger.warning(f"NAS 配置不存在: {cfg}, NAS 填表跳过")
        return pd.DataFrame()
    return safe_read_csv(cfg)


def load_nas_series(data_dir, account, csv_name, metric):
    """加载 NAS 时序并换算 GB 列. 返回 DataFrame(datetime, gb) 按时间排序."""
    f = os.path.join(data_dir, f'监控数据_{account}', f'nas_{metric}_{csv_name}.csv')
    if not os.path.exists(f):
        return pd.DataFrame()
    try:
        df = safe_read_csv(f)
    except Exception as e:
        logger.warning(f"读取 NAS 监控数据失败 {f}: {e}")
        return pd.DataFrame()
    if 'timestamp' not in df.columns:
        return pd.DataFrame()
    df['datetime'] = pd.to_datetime(df['timestamp'], unit='ms')
    df['gb'] = pd.to_numeric(df['average'], errors='coerce') / 1024 ** 3
    return df.sort_values('datetime')


def nas_used_gb_month_end(df, target_year, target_month):
    """目标月月末最后一点的 GB 值. df 为空返回 None."""
    if df.empty or 'datetime' not in df.columns:
        return None
    m = df[(df['datetime'].dt.year == target_year) & (df['datetime'].dt.month == target_month)]
    if m.empty:
        return None
    return round(float(m['gb'].dropna().iloc[-1]), 2)


def populate_nas_summary(ws, nas_cfg, data_dir, accounts, target_year, target_month):
    """总评 NAS 子表: 定位填入 已使用容量（GB, M 列合并 top-left).
    可用容量(H 列)为模板固定值不填写; 挂载点按 D 列与 config 挂载点 strip 匹配."""
    if nas_cfg is None or nas_cfg.empty:
        return
    nas_row = None
    for r in range(1, ws.max_row + 1):
        v = ws.cell(r, 4).value
        if isinstance(v, str) and v.strip() == 'NAS':
            nas_row = r
            break
    if nas_row is None:
        logger.warning("总评 NAS 子表未找到 (D 列 'NAS'), 跳过")
        return
    filled = 0
    r = nas_row + 1
    while r <= ws.max_row:
        v = ws.cell(r, 4).value
        if not isinstance(v, str) or not v.strip():
            break
        mount = v.strip()
        cfg_row = nas_cfg[nas_cfg['挂载点'].astype(str).str.strip() == mount]
        if cfg_row.empty:
            logger.warning(f"  NAS 子表: config 无挂载点 {mount}, 跳过")
            r += 1
            continue
        csv_name = str(cfg_row.iloc[0].get('CSV名', '') or '').strip()
        account = str(cfg_row.iloc[0].get('资源所属账号', '') or '').strip() or (accounts[0] if accounts else '')
        g_used = nas_used_gb_month_end(load_nas_series(data_dir, account, csv_name, NAS_METRIC_USED),
                                       target_year, target_month)
        g_ia = nas_used_gb_month_end(load_nas_series(data_dir, account, csv_name, NAS_METRIC_IA),
                                     target_year, target_month)
        if g_used is None:
            logger.warning(f"  NAS 子表: {mount} ({csv_name}) {target_year}-{target_month:02d} 无监控数据, 跳过")
            r += 1
            continue
        ws.cell(r, COL_NAS_USED).value = round(g_used + (g_ia or 0.0), 2)
        filled += 1
        r += 1
    logger.info(f"【总评 NAS 子表】已使用容量 填入 {filled} 挂载点 (通用+低频 月末值 GB, 可用容量=模板固定值)")


def populate_nas_sheet(wb, nas_cfg, data_dir, accounts, target_year, target_month):
    """资源(NAS) sheet: 每挂载点 1 张多线 ScatterChart (通用=蓝 + 低频=暖色, GB,
    图例右侧, 样式对齐 资源(Disk) 页)."""
    sn = '资源 (NAS)'
    if sn not in wb.sheetnames or nas_cfg is None or nas_cfg.empty:
        return
    ws = wb[sn]
    blocks = []                     # (row, mount)
    for r in range(1, ws.max_row + 1):
        v = ws.cell(r, 2).value
        if isinstance(v, str) and v.strip().startswith('/'):
            blocks.append((r, v.strip()))
    for bi, (cur_row, mount) in enumerate(blocks):
        cfg_row = nas_cfg[nas_cfg['挂载点'].astype(str).str.strip() == mount]
        if cfg_row.empty:
            logger.warning(f"  [{sn}] config 无挂载点 {mount}, 跳过")
            continue
        csv_name = str(cfg_row.iloc[0].get('CSV名', '') or '').strip()
        account = str(cfg_row.iloc[0].get('资源所属账号', '') or '').strip() or (accounts[0] if accounts else '')
        g_used = load_nas_series(data_dir, account, csv_name, NAS_METRIC_USED)
        g_ia = load_nas_series(data_dir, account, csv_name, NAS_METRIC_IA)
        if g_used.empty:
            logger.info(f"  [{sn}] {mount}: 无 NAS 监控数据, 跳过")
            continue
        # 通用/低频 两线 pivot (对齐 Disk 多线: 共享 datetime X, 每线一列, 表头=图例名)
        cols = [g_used.set_index('datetime')['gb'].rename('通用型NAS数据量')]
        if not g_ia.empty:
            cols.append(g_ia.set_index('datetime')['gb'].rename('低频介质数据量'))
        pivot = pd.concat(cols, axis=1).fillna(0.0).sort_index()
        pivot.index.name = 'datetime'
        pivot = pivot[(pivot.index.year == target_year) & (pivot.index.month == target_month)]
        if pivot.empty:
            logger.info(f"  [{sn}] {mount}: 目标月{target_year}-{target_month:02d}无 NAS 数据, 跳过")
            continue
        data_col = RESOURCE_DATA_START_COL + bi * (1 + len(pivot.columns))   # 1 共享X + N 线
        _write_disk_multiline_data(ws, cur_row, data_col, pivot)
        chart = ScatterChart()
        chart.title = f"{mount}（NAS使用量）"
        chart.style = 10
        vals = pd.Series(pd.to_numeric(pivot.to_numpy().ravel(), errors='coerce')).dropna()
        y_max = max(1.0, math.ceil(float(vals.max()) * 1.1)) if not vals.empty else 1.0
        chart.y_axis.number_format = '0"GB"'
        chart.y_axis.scaling.min = 0
        chart.y_axis.scaling.max = y_max
        chart.y_axis.majorUnit = max(1, round(y_max / 5))
        chart.y_axis.tickLblPos = 'nextTo'
        chart.y_axis.delete = False
        chart.y_axis.majorGridlines = ChartLines(spPr=GraphicalProperties(ln=LineProperties(solidFill=GRIDLINE_GRAY)))
        _chart_x_axis(chart, target_year, target_month)
        chart.legend = Legend()
        chart.legend.position = 'r'                       # 右侧图例 (对齐 Disk 多线)
        chart.layout = Layout(manualLayout=ManualLayout(
            layoutTarget='inner', xMode='edge', yMode='edge', wMode='edge', hMode='edge',
            x=0.08, y=0.10, w=0.72, h=0.85))              # 留右 0.2 给图例
        n_pts = len(pivot)
        xvalues = Reference(ws, min_col=data_col, min_row=cur_row + 1, max_row=cur_row + n_pts)
        for i, name in enumerate(pivot.columns):
            col = data_col + 1 + i
            yvalues = Reference(ws, min_col=col, min_row=cur_row, max_row=cur_row + n_pts)
            series = Series(yvalues, xvalues, title_from_data=True)
            series.marker = Marker(symbol='none')
            series.graphicalProperties = GraphicalProperties()
            if i == 0:                                    # 通用=蓝 (对齐 Disk 系统盘主色)
                color = SYS_DISK_COLOR
            else:                                         # 低频=暖色循环 (对齐 Disk 数据盘)
                color = DISK_WARM_COLORS[(i - 1) % len(DISK_WARM_COLORS)]
            series.graphicalProperties.line = LineProperties(solidFill=color, w=12700)
            chart.series.append(series)
        _apply_chart_font(chart)
        chart.anchor = TwoCellAnchor(
            _from=AnchorMarker(col=1, colOff=0, row=cur_row, rowOff=0),
            to=AnchorMarker(col=13, colOff=0, row=cur_row + CHART_HEIGHT_ROWS, rowOff=0))
        ws.add_chart(chart)
    logger.info(f"【{sn}】{len(blocks)} 挂载点")


# --- 告警文案 (CN, best-effort) ---
def alert_overview_text(row):
    remark = row.get('备注', '')
    dt = row['告警检测日时']
    if pd.isna(remark) or not str(remark).strip() or str(remark).strip() in ('nan',):
        target = str(row.get('告警目标', ''))
        return f"{dt.month}/{dt.day}、{target}服务器触发告警。"
    return f"{dt.month}/{dt.day}、{str(remark).strip()}"


def alert_detection_text(row, idx):
    dt = row['告警检测日时']
    date_str = f"{dt.year}-{dt.month}-{dt.day} {dt.hour}:{dt.minute:02d}"
    desc = str(row.get('告警简述', '') or '').strip()
    return f"告警{idx + 1}：{date_str} {desc}".strip()


def alert_incident_groups(current_alerts):
    groups = {}
    for idx, (_, row) in enumerate(current_alerts.iterrows()):
        reason = row.get('告警原因', '')
        if pd.isna(reason) or not str(reason).strip() or str(reason).strip() in ('nan',):
            continue
        groups.setdefault(str(reason).strip(), []).append(idx + 1)
    return list(groups.items())


def incident_line(nums, reason):
    return f"告警{'、'.join(str(n) for n in nums)}：{reason}"


# --- Sheet 填充 ---
def _set_cell(ws, row, col, value):
    c = ws.cell(row=row, column=col)
    c.value = value
    c.font = DATA_FONT


def _set_res_title(ws, row, display, label):
    """资源 sheet ■标题(B列): ■{display}({label}使用率), 微软雅黑12 (RES_TITLE_FONT)."""
    c = ws.cell(row, 2)
    c.value = f"■{display}({label}使用率)"
    c.font = RES_TITLE_FONT


def _replace_date_placeholders(ws, target_year, target_month):
    for r in range(1, 3):
        v = ws.cell(r, 1).value
        if isinstance(v, str) and ('YYYY' in v or 'M月' in v):
            ws.cell(r, 1).value = v.replace('YYYY', str(target_year)).replace('M月', f'{target_month}月')


def populate_cover(wb, company, target_year, target_month, today):
    sn = SHEETS[LANG]['cover']
    if sn not in wb.sheetnames:
        return
    ws = wb[sn]
    ws.cell(3, 1).value = f"{company}　"
    # 复刻人工两行标题: 首行系统名, 次行 'YYYY年M月　系统运维报告书'
    ws.cell(8, 1).value = f"{SYSTEM_NAME}\n{target_year}年{target_month}月　{COVER_TITLE}"
    ws.cell(29, 1).value = (f"\n制作日期：{today.year}/{today.month}/{today.day}\n"
                            f"赛客锐云计算信息技术（大连）有限公司")
    logger.info(f"【封面】{company} / {REPORT_NAME}")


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


def _host_disk_info(cmd_proj, instance_name, ecs_info):
    """返回 (sys_row, data_disks, ecs_specs). data_disks=[(盘符,size,max_usage)] 非系统盘按 CSV 序."""
    rows = cmd_proj[cmd_proj['InstanceName'].astype(str).str.lower() == instance_name.lower()] if not cmd_proj.empty else pd.DataFrame()
    if rows.empty:
        return None, [], ecs_info.get(instance_name.lower(), {})
    first = rows.iloc[0]
    sys_rows = rows[rows['盘符'].astype(str).apply(_is_system_disk)]
    sys_row = sys_rows.iloc[0] if not sys_rows.empty else first
    data_cands = rows[~rows['盘符'].astype(str).apply(_is_system_disk)]
    data_disks = []
    for _, dr in data_cands.iterrows():
        data_disks.append((str(dr.get('盘符', '')), dr.get('磁盘大小(GB)'), dr.get('磁盘最大使用率（%)')))
    return sys_row, data_disks, ecs_info.get(instance_name.lower(), {})


def _fill_sap_resource_table_inplace(ws, cmd_proj, ecs_info, hosts, table_title_row):
    """定位填入预建资源表 (SAP 模板已含 10 主机 + 多行合并 + 3 列数据盘 + 2 环境组).
    扫描 B 列(资源表区, 表头~NAS 子表前)定位主机显示名, 在合并 top-left 填
    D-M + P(每盘). 不清空/不插行/不改合并, 保留模板边框与样式.
    2026-09-16: 磁盘大小 L(系统盘容量)/N(数据盘总容量)/O(已分配容量) 改用模板固定值,
    脚本不填写; 只填使用率 M(系统盘最大使用率)/P(数据盘最大使用率). (与 TSIWMS 对齐)"""
    # NAS 子表起点 (col D == 'NAS'), 资源表扫描到此行前 (避免命中 NAS 子表同名服务器)
    nas_row = None
    for r in range(table_title_row + 1, ws.max_row + 1):
        v = ws.cell(r, 4).value
        if isinstance(v, str) and v.strip() == 'NAS':
            nas_row = r
            break
    scan_end = (nas_row - 1) if nas_row else ws.max_row
    host_rows = {}
    for r in range(table_title_row + 1, scan_end + 1):
        v = ws.cell(r, 2).value
        if isinstance(v, str) and v.strip():
            host_rows.setdefault(v.strip(), r)
    filled = 0
    for (display, instance, inst_id, env, account) in hosts:
        r = host_rows.get(display)
        if r is None:
            logger.warning(f"  资源表: 模板未找到主机 {display}, 跳过")
            continue
        sys_row, data_disks, info = _host_disk_info(cmd_proj, instance, ecs_info)
        # 行跨度 (B:C 合并, 决定可填数据盘行数)
        span = 1
        for mr in ws.merged_cells.ranges:
            if mr.min_row == r and mr.min_col == COL_HOST and mr.max_col == COL_HOST + 1:
                span = mr.max_row - mr.min_row + 1
                break
        ws.cell(r, COL_CPU_CORES).value = info.get('cpu', '-')
        if sys_row is not None:
            ws.cell(r, COL_CPU_MIN).value = sys_row.get('CPU最小使用率(%)', '')
            ws.cell(r, COL_CPU_MAX).value = sys_row.get('CPU最大使用率(%)', '')
            ws.cell(r, COL_CPU_AVG).value = sys_row.get('CPU平均使用率(%)', '')
            ws.cell(r, COL_MEM_GB).value = info.get('mem_gb', '-')
            ws.cell(r, COL_MEM_MIN).value = sys_row.get('内存最小使用率(%)', '')
            ws.cell(r, COL_MEM_MAX).value = sys_row.get('内存最大使用率(%)', '')
            ws.cell(r, COL_MEM_AVG).value = sys_row.get('内存平均使用率(%)', '')
            ws.cell(r, COL_SYS_MAX).value = sys_row.get('磁盘最大使用率（%)', '')
        # L(系统盘容量)/N(数据盘总容量)/O(已分配容量): 模板固定值, 脚本不填写
        # P: 模板合并(单值槽, 如 P59:P60) -> 写 max(使用率); 未合并 -> per-disk 每盘一行.
        #    写合并格 top-left, 不 unmerge 保留模板.
        p_merged = any(mr.min_row == r and mr.min_col == COL_DATA_MAX for mr in ws.merged_cells.ranges)
        if not data_disks:
            ws.cell(r, COL_DATA_MAX).value = '-'
        elif p_merged:
            ws.cell(r, COL_DATA_MAX).value = max((_to_float(dm) for _, _, dm in data_disks), default=0)
        else:
            for di, (_, _, dmax) in enumerate(data_disks[:span]):
                ws.cell(r + di, COL_DATA_MAX).value = dmax
            if len(data_disks) > span:
                logger.warning(f"  资源表: {display} 数据盘 {len(data_disks)} > 模板跨度 {span}, 截断 (需更新模板)")
        filled += 1
    logger.info(f"【总评资源表】定位填入 {filled}/{len(hosts)} 主机 (模板预建, 磁盘大小=模板固定值)")
    return 0


def populate_summary(wb, current_alerts, cmd_proj, ecs_info, hosts, target_year, target_month, today,
                     data_dir=None, nas_cfg=None):
    sn = SHEETS[LANG]['summary']
    if sn not in wb.sheetnames:
        return
    ws = wb[sn]
    L = LAYOUT[LANG]
    _replace_date_placeholders(ws, target_year, target_month)
    alert_count = len(current_alerts)
    offset = 0

    # 1、总体情况 概要
    if alert_count > 0:
        _set_cell(ws, L['overview_row'], 1, None)
        if alert_count > 1:
            safe_insert_rows(ws, L['overview_row'] + 1, alert_count - 1)
            offset += alert_count - 1
        for idx, (_, row) in enumerate(current_alerts.iterrows()):
            _set_cell(ws, L['overview_row'] + idx, 1, alert_overview_text(row), )
    chart_ov = offset

    # 2-1 告警件数
    _set_cell(ws, L['alert_count_row'] + offset, 1, L['alert_count_fmt'].format(n=alert_count))
    ws.cell(L['alert_count_row'] + offset, 1).font = ALERT_COUNT_FONT   # 12pt 覆盖 DATA_FONT

    # ■告警内容 (expl 下方, 插入不影响 alert_count/expl)
    det_row = L['detection_row'] + offset
    if alert_count <= 0:
        _set_cell(ws, det_row, 1, L['no_alert_detection'])
    else:
        _set_cell(ws, det_row, 1, None)
        if alert_count > 1:
            safe_insert_rows(ws, det_row + 1, alert_count - 1)
            offset += alert_count - 1
        for idx, (_, row) in enumerate(current_alerts.iterrows()):
            _set_cell(ws, det_row + idx, 1, alert_detection_text(row, idx))

    # ■事件汇总
    inc_row = L['incident_row'] + offset
    groups = alert_incident_groups(current_alerts)
    if alert_count <= 0 or not groups:
        _set_cell(ws, inc_row, 1, L['no_alert_incident'])
    else:
        _set_cell(ws, inc_row, 1, None)
        if len(groups) > 1:
            safe_insert_rows(ws, inc_row + 1, len(groups) - 1)
            offset += len(groups) - 1
        for gi, (reason, nums) in enumerate(groups):
            _set_cell(ws, inc_row + gi, 1, incident_line(nums, reason))

    # 资源表 (定位填入预建 SAP 模板: 10 主机 + 多行 + 3 列数据盘 + 2 环境组; 不插行)
    _fill_sap_resource_table_inplace(ws, cmd_proj, ecs_info, hosts, L['table_title_row'] + offset)

    # NAS 子表 (已使用容量 GB, M 列; 2026-09-16 新增)
    if data_dir is not None:
        populate_nas_summary(ws, nas_cfg, data_dir, list({h[4] for h in hosts}),
                             target_year, target_month)

    # BarChart (alert_count+1 ~ expl-2, 用 overview offset)
    _create_alert_chart(wb, ws, L['alert_count_row'] + chart_ov, L['expl_row'] + chart_ov)
    logger.info(f"【总评】alert={alert_count} groups={len(groups)} offset={offset} chart_ov={chart_ov}")


def _create_alert_chart(wb, ws, alert_count_row_1idx, expl_row_1idx):
    """BarChart: twoCellAnchor A{AC+1} ~ Q{expl}, 引用推移 sheet."""
    trend_sn = SHEETS[LANG]['trend']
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
    chart.title = "全服务器告警对应件数"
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
    _apply_chart_font(chart, size=900, x_rot=0, title_size=1100)   # 标题 11pt, 其余 9pt, X轴水平
    chart.plot_area.dTable = DataTable(showHorzBorder=True, showVertBorder=True, showKeys=True)
    chart.legend = None
    # manualLayout: y=0.15 顶部留出标题空间, 底边 0.95 与原一致
    chart.layout = Layout(manualLayout=ManualLayout(
        layoutTarget='inner', xMode='edge', yMode='edge', wMode='edge', hMode='edge',
        x=0.08, y=0.15, w=0.90, h=0.80))
    # 加大: 右 +2 列 (O->Q), 下 +2 行 (expl-2 -> expl)
    chart.anchor = TwoCellAnchor(
        _from=AnchorMarker(col=0, colOff=0, row=alert_count_row_1idx, rowOff=0),
        to=AnchorMarker(col=16, colOff=0, row=expl_row_1idx - 1, rowOff=0))
    ws.add_chart(chart)
    logger.info(f"【BarChart】row {alert_count_row_1idx + 1}~{expl_row_1idx} y_max={y_max}")


def populate_trend(wb, hosts, current_alerts, prev_alerts):
    sn = SHEETS[LANG]['trend']
    if sn not in wb.sheetnames:
        return
    ws = wb[sn]
    # 定位填入 (保留模板主机顺序), 覆盖模板陈旧值
    host_rows = {}
    for r in range(3, ws.max_row + 1):
        v = ws.cell(r, 2).value
        if isinstance(v, str) and v.strip():
            host_rows.setdefault(v.strip(), r)
    filled = 0
    for (display, instance, _, _, _) in hosts:
        r = host_rows.get(display)
        if r is None:
            continue
        keys = [display.lower(), instance.lower()]
        prev_c = len(prev_alerts[prev_alerts['告警目标'].astype(str).str.lower().isin(keys)]) if not prev_alerts.empty else 0
        cur_c = len(current_alerts[current_alerts['告警目标'].astype(str).str.lower().isin(keys)]) if not current_alerts.empty else 0
        ws.cell(r, 3).value = prev_c
        ws.cell(r, 4).value = cur_c
        filled += 1
    logger.info(f"【推移】定位填入 {filled}/{len(hosts)} 对象 (保留模板顺序)")


def _chart_x_axis(chart, target_year, target_month):
    """ScatterChart X 轴: 数值轴(日期序列号), 首尾固定 5 等分, 关竖向网格, 无标题."""
    last_day = calendar.monthrange(target_year, target_month)[1]
    x_min = to_excel(datetime(target_year, target_month, 1))
    x_max = to_excel(datetime(target_year, target_month, last_day, 23, 59, 59))
    N_SEG = 5
    x_unit = (x_max - x_min) / N_SEG * (1 + 1e-9)   # 微膨胀防 float 下溢致末刻度落月末前
    chart.x_axis.number_format = 'm月d日'
    chart.x_axis.scaling.min = x_min
    chart.x_axis.scaling.max = x_min + N_SEG * x_unit
    chart.x_axis.majorUnit = x_unit
    chart.x_axis.majorGridlines = None
    chart.x_axis.tickLblPos = 'low'
    chart.x_axis.delete = False


def _add_scatter_chart(ws, title, cur_row, interval, data_col, df, target_year, target_month):
    """在 cur_row 处加一张 ScatterChart (引用 data_col/data_col+1 数据)."""
    chart = ScatterChart()
    chart.title = title
    chart.style = 10
    avg = pd.to_numeric(df['average'], errors='coerce')
    avg_max = float(avg.max()) if not avg.empty and not pd.isna(avg.max()) else 0.0
    avg_min = float(avg.min()) if not avg.empty and not pd.isna(avg.min()) else 0.0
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
    _apply_chart_font(chart)                     # 全文本 Microsoft YaHei
    chart.anchor = TwoCellAnchor(
        _from=AnchorMarker(col=1, colOff=0, row=cur_row, rowOff=0),
        to=AnchorMarker(col=13, colOff=0, row=cur_row + CHART_HEIGHT_ROWS, rowOff=0))
    ws.add_chart(chart)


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


def _add_scatter_chart_multi(ws, title, cur_row, interval, data_col, pivot, target_year, target_month):
    """一张多线 ScatterChart: 每盘一条线, 系统盘蓝/数据盘暖色, 共享 X, 开图例."""
    chart = ScatterChart()
    chart.title = title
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
    chart.legend = Legend()
    chart.legend.position = 'r'                       # 右侧图例; 盘符长可改 'b'
    chart.layout = Layout(manualLayout=ManualLayout(
        layoutTarget='inner', xMode='edge', yMode='edge', wMode='edge', hMode='edge',
        x=0.08, y=0.10, w=0.72, h=0.85))              # 留右 0.2 给图例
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
    _apply_chart_font(chart)                     # 全文本 Microsoft YaHei
    chart.anchor = TwoCellAnchor(
        _from=AnchorMarker(col=1, colOff=0, row=cur_row, rowOff=0),
        to=AnchorMarker(col=13, colOff=0, row=cur_row + CHART_HEIGHT_ROWS, rowOff=0))
    ws.add_chart(chart)


def _write_series_data(ws, cur_row, data_col, df):
    """写 datetime + average 两列作图数据源 (每主机独立 2 列防重叠覆盖)."""
    ws.cell(cur_row, data_col).value = 'datetime'
    ws.cell(cur_row, data_col + 1).value = 'average'
    for pi, (_, pt) in enumerate(df.iterrows()):
        r = cur_row + 1 + pi
        dc = ws.cell(r, data_col)
        dc.value = pt['datetime']
        dc.number_format = 'm月d日'
        ws.cell(r, data_col + 1).value = pt.get('average', 0)


def populate_resource_sheet(wb, metric_type, hosts, data_dir, target_year, target_month):
    """CPU/Memory: 每主机 1 图; Disk: 每主机 1 张多线图 (系统盘蓝 + 数据盘暖色, 共享 X)."""
    sn = SHEETS[LANG][metric_type]
    if sn not in wb.sheetnames:
        return
    ws = wb[sn]
    label = {'cpu': 'CPU', 'memory': 'Memory', 'disk': 'Disk'}[metric_type]
    cur_row = RESOURCE_TITLE_START_ROW
    interval = DISK_INTERVAL_ROWS if metric_type == 'disk' else RESOURCE_INTERVAL_ROWS
    cur_data_col = RESOURCE_DATA_START_COL   # Disk 多线按盘数推进; CPU/Memory 仍用 host_idx*2
    for host_idx, (display, instance, inst_id, env, account) in enumerate(hosts):
        df = load_monitoring_data(data_dir, account, instance, metric_type)
        if df.empty or 'datetime' not in df.columns:
            logger.info(f"  [{sn}] {display} ({instance}): 无{label}监控数据, 跳过")
            continue
        # 只取目标月: 监控CSV常含上月+本月(如06+07), X轴按目标月, 非目标月点落轴外不显示
        _dt = df['datetime']
        df = df[(_dt.dt.year == target_year) & (_dt.dt.month == target_month)].copy()
        if df.empty:
            logger.info(f"  [{sn}] {display} ({instance}): 目标月{target_year}-{target_month:02d}无{label}数据, 跳过")
            continue
        if metric_type == 'disk':
            if '盘符' not in df.columns:
                # 无盘符列 -> 单线兜底(整 df 当 1 条线)
                _set_res_title(ws, cur_row, display, label)
                _write_series_data(ws, cur_row, cur_data_col, df)
                _add_scatter_chart(ws, f"{display}（{label}使用率）", cur_row, interval,
                                   cur_data_col, df, target_year, target_month)
                cur_row += interval
                cur_data_col += 2
            else:
                df = df.dropna(subset=['盘符']).copy()
                df['average'] = pd.to_numeric(df['average'], errors='coerce')
                pivot = (df.pivot_table(index='datetime', columns='盘符', values='average',
                                        aggfunc='mean').sort_index())
                if pivot.empty:
                    logger.info(f"  [{sn}] {display} ({instance}): 盘符 pivot 为空, 跳过")
                    continue
                sys_p = [p for p in pivot.columns if _is_system_disk(p)]
                data_p = [p for p in pivot.columns if not _is_system_disk(p)]
                pivot = pivot[sys_p + data_p]          # 系统盘在前 -> 蓝色优先
                _set_res_title(ws, cur_row, display, label)
                _write_disk_multiline_data(ws, cur_row, cur_data_col, pivot)
                _add_scatter_chart_multi(ws, f"{display}（{label}使用率）", cur_row, interval,
                                         cur_data_col, pivot, target_year, target_month)
                cur_row += interval
                cur_data_col += 1 + len(pivot.columns)   # 1 共享 X + N 盘
        else:
            _set_res_title(ws, cur_row, display, label)
            data_col = RESOURCE_DATA_START_COL + host_idx * 2
            _write_series_data(ws, cur_row, data_col, df)
            _add_scatter_chart(ws, f"{display}（{label}使用率）", cur_row, interval, data_col, df, target_year, target_month)
            cur_row += interval
    logger.info(f"【{sn}】{len(hosts)} 主机")


# --- 主逻辑 ---
def build_one(hosts, data, target_year, target_month, today):
    wl_names = [h[0] for h in hosts]
    wl_instances = [h[1] for h in hosts]
    host_keys = wl_names + wl_instances
    accounts = list({h[4] for h in hosts}) or [ACCOUNT]
    cmd_proj = data['cmd_summary'][data['cmd_summary']['资源所属账号'].isin(accounts)].copy()
    ecs_info = {}
    ecs_proj = data['ecs'][data['ecs']['资源所属账号'].isin(accounts)]
    for _, r in ecs_proj.iterrows():
        iname = str(r['InstanceName'])
        ecs_info[iname.lower()] = {
            'cpu': r.get('CPU(核)'),
            'mem_gb': int(r['Memory(MB)'] / 1024) if pd.notna(r.get('Memory(MB)')) else '',
        }
    current_alerts = get_alerts_for_project(data['alert'], PROJECT_KEY, host_keys, target_year, target_month)
    prev_start = datetime(target_year, target_month, 1) - relativedelta(months=1)
    prev_alerts = get_alerts_for_project(data['alert'], PROJECT_KEY, host_keys, prev_start.year, prev_start.month)
    logger.info(f"项目 {PROJECT_KEY}: 白名单 {len(wl_names)} 台, 今月告警 {len(current_alerts)} 件, 前月 {len(prev_alerts)} 件")

    tpl_path = os.path.join(data['output_dir'], TEMPLATE)
    if not os.path.exists(tpl_path):
        raise FileNotFoundError(f"模板不存在: {tpl_path}")
    wb = load_workbook(tpl_path)
    nas_cfg = load_nas_config(os.path.dirname(os.path.abspath(__file__)))
    populate_cover(wb, COMPANY, target_year, target_month, today)
    populate_trend(wb, hosts, current_alerts, prev_alerts)
    populate_summary(wb, current_alerts, cmd_proj, ecs_info, hosts, target_year, target_month, today,
                     data['data_dir'], nas_cfg)
    for mt in ['cpu', 'memory', 'disk']:
        populate_resource_sheet(wb, mt, hosts, data['data_dir'], target_year, target_month)
    populate_nas_sheet(wb, nas_cfg, data['data_dir'], list({h[4] for h in hosts}),
                       target_year, target_month)
    out_dir = os.path.join(data['output_dir'], PROJECT_KEY)
    os.makedirs(out_dir, exist_ok=True)
    ym = f"{target_year}{target_month:02d}"
    out_name = f"【{COMPANY}】{REPORT_NAME}({ym}).xlsx"
    out_path = os.path.join(out_dir, out_name)
    wb.save(out_path)
    # 修复页脚: 补回 xml:space="preserve", 防止 "&P-1" 被 Excel 误解析为 页码+1 (1->21)
    _restore_footer_space_preserve(out_path)
    # 图表整体默认字体: chartSpace 注入 Microsoft YaHei (openpyxl 不序列化 chart.txPr)
    _apply_chartspace_default_font(out_path)
    wb.close()
    logger.info(f"生成成功: {out_path}")
    return out_path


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
CHARTSPACE_TXPR = (
    '<txPr>'
    f'<a:bodyPr xmlns:a="{_A_NS}"/><a:lstStyle xmlns:a="{_A_NS}"/>'
    f'<a:p xmlns:a="{_A_NS}"><a:pPr><a:defRPr>'
    '<a:latin typeface="Microsoft YaHei"/><a:ea typeface="Microsoft YaHei"/>'
    f'</a:defRPr></a:pPr><a:endParaRPr lang="zh-CN"/></a:p></txPr>')


def _apply_chartspace_default_font(xlsx_path):
    """保存后给每个 chart XML 的 chartSpace 注入默认字体 txPr (Microsoft YaHei)。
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
                    text = pat.sub(r'\1' + CHARTSPACE_TXPR + r'\2', text, count=1)
                    data = text.encode('utf-8')
                zout.writestr(item, data)

    _atomic_replace(tmp_path, xlsx_path)
    logger.info("chartSpace 默认字体 Microsoft YaHei 注入完成")


def main():
    logger.info("=" * 80)
    logger.info(f"UNICYSAP 运维月报生成开始: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    try:
        today = datetime.today()
        target_date = today.replace(day=1) - timedelta(days=1)
        target_year, target_month = target_date.year, target_date.month
        logger.info(f"目标月份: {target_year}年{target_month}月 (今日 {today.date()})")
        script_dir = os.path.dirname(os.path.abspath(__file__))
        hosts_df = load_config(script_dir)
        hosts = get_sap_hosts(hosts_df)
        data = load_all_data(script_dir)
        build_one(hosts, data, target_year, target_month, today)
        logger.info("完成")
    except Exception as e:
        logger.error(f"程序失败: {e}", exc_info=True)


if __name__ == "__main__":
    main()
