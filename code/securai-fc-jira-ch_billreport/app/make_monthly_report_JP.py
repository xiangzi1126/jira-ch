import os
import re
import glob
import pandas as pd
from openpyxl import load_workbook
from openpyxl.styles import Alignment, Border, Side  # 新增 Border, Side 导入
from datetime import datetime
from dateutil.relativedelta import relativedelta
import logging
from decimal import Decimal, ROUND_HALF_UP


# 辅助函数：严格财务四舍五入
def strict_round(value, places=2):
    """
    标准的财务四舍五入 (0.5 进位)
    places: 保留小数位数
    """
    if pd.isna(value) or value is None:
        return 0.0
    return float(Decimal(str(value)).quantize(
        Decimal('1.' + '0' * places) if places > 0 else Decimal('1'),
        rounding=ROUND_HALF_UP
    ))


# 初始化日志配置
def init_logger():
    """初始化日志，输出到 ../../jira/log/monthly_report.log 和控制台"""
    script_dir = os.path.dirname(os.path.abspath(__file__))
    log_dir = os.path.normpath(os.path.join(script_dir, '../../jira/log'))
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, 'monthly_report.log')

    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[
            logging.FileHandler(log_file, encoding='utf-8'),
            logging.StreamHandler()
        ]
    )
    return logging.getLogger(__name__)


# 初始化日志实例
logger = init_logger()


# 辅助函数：安全写入单元格（兼容合并单元格，避免程序崩溃）
def safe_write_cell(ws, row_num, column, value):
    try:
        ws.cell(row=row_num, column=column).value = value
    except AttributeError as e:
        if 'MergedCell' in str(e):
            coord = ws.cell(row=row_num, column=column).coordinate
            logger.warning(f"跳过写入单元格 {coord} (R{row_num}C{column})：位于合并区域内，非左上角单元格")
        else:
            raise


def main():
    logger.info("=" * 80)
    logger.info(f"开始执行课金月报生成程序（时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}）")

    # 常量定义：税率
    DEFAULT_TAX_RATE = 0.10
    tax_rate_str = f"{DEFAULT_TAX_RATE * 100:.0f}%"
    today = datetime.today()  # 当天日期，用于作成日

    try:
        # ---------------------- 1. 路径定义与校验 ----------------------
        script_dir = os.path.dirname(os.path.abspath(__file__))

        def get_absolute_path(rel_path):
            return os.path.normpath(os.path.join(script_dir, rel_path))

        # 路径配置（完全兼容原有目录结构）
        template_path = get_absolute_path("../../jira/monthly_report/课金月报模板JP.xlsx")
        resale_csv = get_absolute_path("../../jira/data/resale_business_details.csv")
        jira_csv = get_absolute_path("../../jira/data/jira_get_account.csv")
        aliyun_bill_dir = get_absolute_path("../../jira/data")
        aliyun_bill_pattern = os.path.join(aliyun_bill_dir, "aliyun_bill_*.csv")
        output_dir = get_absolute_path("../../jira/monthly_report")
        os.makedirs(output_dir, exist_ok=True)

        # 路径日志输出
        logger.info(f"模板文件路径：{template_path}")
        logger.info(f"转售数据路径：{resale_csv}")
        logger.info(f"Jira账号数据路径：{jira_csv}")
        logger.info(f"阿里云账单匹配模式：{aliyun_bill_pattern}")
        logger.info(f"报表输出根目录：{output_dir}")

        # 关键文件存在性校验
        for path in [template_path, resale_csv, jira_csv]:
            if not os.path.exists(path):
                error_msg = f"关键文件不存在：{path}"
                logger.error(error_msg)
                raise FileNotFoundError(error_msg)

        # ---------------------- 2. 日期周期处理 ----------------------
        # 目标月份：上个月
        target_date = today.replace(day=1) - relativedelta(days=1)
        last_month_year = target_date.year
        last_month = target_date.month
        end_period = f"{last_month_year}-{last_month:02d}"
        # 账单文件筛选起点：12个月前（含首尾共13个月；注意与月报只填12行的口径不同）
        start_date = target_date - relativedelta(months=12)
        start_period = f"{start_date.year}-{start_date.month:02d}"

        # 报表日期范围
        first_day_last_month = datetime(last_month_year, last_month, 1).strftime("%Y/%m/%d")
        last_day_last_month_dt = datetime(last_month_year, last_month, 1) + relativedelta(months=1) - relativedelta(
            days=1)
        last_day_last_month = last_day_last_month_dt.strftime("%Y/%m/%d")
        date_range = f"{first_day_last_month}～{last_day_last_month}"

        # 文件名用年月格式：2026年X月
        year_month_for_filename = target_date.strftime("%Y年%m月")

        logger.info(f"数据处理周期：{start_period} 至 {end_period}")
        logger.info(f"报表账单日期范围：{date_range}")

        # ---------------------- 3. 源数据读取与预处理 ----------------------
        # 读取转售业务数据
        logger.info("开始读取转售业务数据...")
        try:
            resale_df = pd.read_csv(resale_csv, encoding='utf-8')
        except UnicodeDecodeError:
            try:
                resale_df = pd.read_csv(resale_csv, encoding='gbk')
            except:
                resale_df = pd.read_csv(resale_csv, encoding='shift-jis')
        logger.info(f"转售数据加载完成，共 {len(resale_df)} 条记录")

        # 代行费率格式化（百分比转浮点数）
        resale_df['代行费率'] = resale_df['代行费率'].apply(
            lambda x: float(str(x).strip().strip('%')) / 100 if pd.notna(x) and str(x).strip().endswith('%') else 0.0
        )

        # 客户公司名称提取与格式化（保留原始纯名称用于文件名）
        def extract_company_name(project_name):
            match = re.search(r'【(.*?)】', str(project_name))
            return match.group(1) if match else str(project_name)

        resale_df['纯客户公司名称'] = resale_df['Project Name'].apply(extract_company_name)
        resale_df['客户公司名称'] = resale_df['纯客户公司名称'] + '   御中'

        # 读取Jira账号映射数据
        logger.info("开始读取Jira账号映射数据...")
        try:
            jira_df = pd.read_csv(jira_csv, encoding='utf-8')
        except UnicodeDecodeError:
            try:
                jira_df = pd.read_csv(jira_csv, encoding='gbk')
            except:
                jira_df = pd.read_csv(jira_csv, encoding='shift-jis')

        jira_df['标签'] = jira_df['标签'].astype(str).replace('nan', '', regex=False).str.strip()
        logger.info(f"Jira数据加载完成，共 {len(jira_df)} 条记录")

        # 数据合并与清洗
        merged_df = pd.merge(resale_df, jira_df, on='Project Key', how='left')
        merged_df['资源所属账号'] = merged_df['资源所属账号'].fillna('未知账号')
        merged_df['Project Key'] = merged_df['Project Key'].fillna('未知项目')
        merged_df['标签'] = merged_df['标签'].astype(str).replace('nan', '', regex=False).str.strip()
        merged_df = merged_df[merged_df['资源所属账号'] != '未知账号']

        logger.info(f"数据合并完成，共 {len(merged_df)} 条有效记录")

        # 读取阿里云账单月度明细
        logger.info("开始读取阿里云账单数据...")
        aliyun_bills_by_period = {}
        bill_files = glob.glob(aliyun_bill_pattern)
        logger.info(f"发现 {len(bill_files)} 个阿里云账单文件")

        for bill_file in bill_files:
            basename = os.path.basename(bill_file)
            match = re.search(r'aliyun_bill_(\d{4})-?(\d{2})\.csv', basename)
            if match:
                year = match.group(1)
                month = match.group(2)
                period = f"{year}-{month}"
                # 仅加载目标周期内的账单
                if start_period <= period <= end_period:
                    logger.info(f"加载账单明细 {period}: {bill_file}")
                    try:
                        df = pd.read_csv(bill_file, encoding='utf-8')
                    except UnicodeDecodeError:
                        try:
                            df = pd.read_csv(bill_file, encoding='gbk')
                        except:
                            df = pd.read_csv(bill_file, encoding='shift-jis')

                    # 必要列校验
                    required_cols = ['资源所属账号', '标签', '消费金额', 'ProductCode', '资源id']
                    if not all(col in df.columns for col in required_cols):
                        logger.warning(f"账单 {period} 缺少必要列，跳过该文件")
                        continue

                    # 数据规范化
                    df['资源所属账号'] = df['资源所属账号'].astype(str).str.strip()
                    df['标签'] = df['标签'].astype(str).replace('nan', '', regex=False).str.strip()
                    df['消费金额'] = pd.to_numeric(df['消费金额'], errors='coerce').fillna(0)
                    aliyun_bills_by_period[period] = df
                    logger.info(f"账单 {period} 加载完成，共 {len(df)} 条明细")
            else:
                logger.warning(f"跳过不符合命名规范的文件：{basename}")

        if not aliyun_bills_by_period:
            logger.warning("未找到符合周期的阿里云账单数据")

        # ---------------------- 4. Excel模板处理与报表生成 ----------------------
        logger.info(f"开始批量生成月报，共 {len(merged_df)} 条数据需要处理")

        for idx, row in merged_df.iterrows():
            logger.info(f"\n--- 处理第 {idx + 1}/{len(merged_df)} 条数据 ---")

            # 行数据提取
            account = row['资源所属账号']
            agent_rate = row.get('代行费率', 0.0)
            project_key = row.get('Project Key', '未知项目')
            pure_company_name = row.get('纯客户公司名称', '未知公司')  # 用于文件名
            company_name = row.get('客户公司名称', '未知公司')  # 用于模板填充
            current_tag = str(row.get('标签', '')).strip() if pd.notna(row.get('标签')) else ''
            agent_rate_str = f"{agent_rate * 100:.0f}%"

            # 标签清洗（用于文件夹名）
            filename_suffix = ""
            clean_tag = ""
            if current_tag:
                clean_tag = re.sub(r'[^\w\s-]', '_', current_tag).strip()
                filename_suffix = clean_tag
                logger.info(f"项目带标签，将按标签过滤数据：{current_tag}")

            logger.info(f"项目：{project_key}，客户：{pure_company_name}，账号：{account}，代行费率：{agent_rate * 100}%")

            # 月度数据汇总（按账号+标签过滤）
            monthly_summary = {}
            monthly_details = {}
            for period, full_df in aliyun_bills_by_period.items():
                # 账号过滤
                account_df = full_df[full_df['资源所属账号'] == account].copy()
                # 标签过滤
                if current_tag:
                    filtered_df = account_df[account_df['标签'].str.contains(current_tag, na=False, regex=False)].copy()
                else:
                    filtered_df = account_df.copy()

                # 数据汇总
                if not filtered_df.empty:
                    total_amount = filtered_df['消费金额'].sum()
                    monthly_summary[period] = total_amount
                    monthly_details[period] = filtered_df[['资源所属账号', 'ProductCode', '资源id', '消费金额']]
                else:
                    monthly_summary[period] = 0.0
                    monthly_details[period] = pd.DataFrame()

                logger.debug(f"周期 {period} 筛选后消费金额: {monthly_summary[period]:.2f}")

            # 上月核心数据提取
            last_month_key = end_period
            total_amount = monthly_summary.get(last_month_key, 0.0)
            account_details = monthly_details.get(last_month_key, pd.DataFrame())
            logger.info(f"上月（{last_month_key}）最终消费金额：{total_amount:.2f} CNY")

            # 全周期0消费跳过生成
            if total_amount == 0.0 and all(v == 0.0 for k, v in monthly_summary.items()):
                logger.info(f"全周期消费金额均为0，跳过生成 {account}{filename_suffix} 的月报")
                continue

            # 加载Excel模板
            try:
                current_wb = load_workbook(template_path)
            except Exception as e:
                logger.error(f"加载模板失败：{str(e)}，跳过该记录", exc_info=True)
                continue

            # ====================== 【表紙】Sheet 处理 ======================
            if '表紙' in current_wb.sheetnames:
                cover_sheet = current_wb['表紙']
                # 原有日期范围、客户名称替换
                for cell in cover_sheet.iter_rows(values_only=False):
                    for c in cell:
                        if isinstance(c.value, str):
                            if '年月日' in c.value:
                                c.value = c.value.replace('年月日', date_range)
                            if '客户公司名称' in c.value:
                                c.value = c.value.replace('客户公司名称', company_name)
                # D34单元格写入作成日（当天日期）
                create_date_str = f"作成日：{today.year}/{today.month}/{today.day}"
                safe_write_cell(cover_sheet, 34, 4, create_date_str)
                logger.info(f"【表紙】作成日已写入：{create_date_str}")
                logger.debug("【表紙】Sheet 处理完成")
            else:
                logger.warning("模板中未找到【表紙】Sheet，跳过处理")

            # ====================== 【総評】Sheet 核心处理 ======================
            if '総評' in current_wb.sheetnames:
                summary_sheet = current_wb['総評']

                # 1. 全局占位符替换（AAA/BBB）
                logger.info(f"开始替换【総評】Sheet 占位符：AAA→{tax_rate_str}，BBB→{agent_rate_str}")
                for row_data in summary_sheet.iter_rows(values_only=False):
                    for cell in row_data:
                        if isinstance(cell.value, str):
                            if 'AAA' in cell.value:
                                cell.value = cell.value.replace('AAA', tax_rate_str)
                            if 'BBB' in cell.value:
                                cell.value = cell.value.replace('BBB', agent_rate_str)
                logger.info("【総評】Sheet 占位符替换完成")

                # 2. 原有基础信息填充（账号信息）
                safe_write_cell(summary_sheet, 16, 8, account + (f" ({current_tag})" if current_tag else ""))
                logger.debug("【総評】账号基础信息填充完成")

                # 3. 12个月滑动数据填充（D27-AK49）
                # 生成12个月周期：11个月前 → 上个月
                month_list = []
                for i in range(12, 0, -1):
                    dt = target_date - relativedelta(months=i - 1)
                    month_list.append(dt.strftime("%Y-%m"))

                # 填充行配置：D27-AK49 奇数行，共12行（27,29...49）
                fill_rows = list(range(27, 50, 2))
                logger.info(f"开始填充【総評】12个月数据，行范围：{fill_rows[0]}-{fill_rows[-1]}")

                # 逐行填充数据（列映射：原A-AH → 现D-AK，列号+3偏移）
                for row_no, period in zip(fill_rows, month_list):
                    amt = monthly_summary.get(period, 0.0)
                    rounded_amt = strict_round(amt, 2)
                    agent_fee = strict_round(rounded_amt * agent_rate, 2)
                    total_amt = strict_round(rounded_amt * (1 + agent_rate), 2)

                    # D列（第4列）：年月 → 对应原A列
                    safe_write_cell(summary_sheet, row_no, 4, period)
                    # G列（第7列）：消费金额 → 对应原D列
                    safe_write_cell(summary_sheet, row_no, 7, rounded_amt)
                    # V列（第22列）：代行费 → 对应原S列
                    safe_write_cell(summary_sheet, row_no, 22, agent_fee)
                    # AK列（第37列）：合计金额 → 对应原AH列
                    safe_write_cell(summary_sheet, row_no, 37, total_amt)

                logger.info("【総評】12个月滑动数据填充完成（D27-AK49）")

                # 4. 上月明细行插入逻辑（起始行已改为 57）
                insert_start_row = 57
                if not account_details.empty:
                    num_rows = len(account_details)
                    summary_sheet.insert_rows(insert_start_row, amount=num_rows)
                    center_align = Alignment(horizontal='center', vertical='center', wrap_text=True)

                    # 定义边框样式：细边框
                    thin = Side(style='thin')
                    thin_border = Border(left=thin, right=thin, top=thin, bottom=thin)

                    for row_idx, (_, detail_row) in enumerate(account_details.iterrows(), start=insert_start_row):
                        # G列：产品编码
                        safe_write_cell(summary_sheet, row_idx, 7, detail_row.get('ProductCode', ''))
                        # V列：资源ID
                        safe_write_cell(summary_sheet, row_idx, 22, detail_row.get('资源id', ''))
                        # AK列：消费金额（保留5位小数）
                        safe_write_cell(summary_sheet, row_idx, 37, strict_round(detail_row.get('消费金额', 0.0), 5))

                        # 合并单元格（完全兼容原有逻辑）
                        summary_sheet.merge_cells(start_row=row_idx, start_column=7, end_row=row_idx, end_column=21)
                        summary_sheet.merge_cells(start_row=row_idx, start_column=22, end_row=row_idx, end_column=36)
                        summary_sheet.merge_cells(start_row=row_idx, start_column=37, end_row=row_idx, end_column=49)

                        # 单元格格式设置 (对齐 + 边框)
                        # 注意：因为有合并单元格，我们需要遍历该行所有涉及的列来设置边框，或者只设置左上角单元格
                        # 这里为了确保边框显示完整，遍历 G(7) 到 AX(49) 列
                        for col_idx in range(7, 50):
                            cell = summary_sheet.cell(row=row_idx, column=col_idx)
                            cell.alignment = center_align
                            cell.border = thin_border

                    logger.info(f"【総評】上月消费明细填充完成，共{num_rows}行（起始行：{insert_start_row}）")
                else:
                    logger.warning(f"未找到账号{account}的上月明细数据，不插入明细行")

                logger.debug("【総評】Sheet 全量处理完成")
            else:
                logger.warning("模板中未找到【総評】Sheet，跳过处理")

            # ---------------------- 5. 报表文件保存（按新结构输出） ----------------------
            # 1. 创建文件夹：账号-标签（无标签则仅账号）
            folder_name = f"{account}-{clean_tag}" if clean_tag else account
            folder_path = os.path.join(output_dir, folder_name)
            os.makedirs(folder_path, exist_ok=True)

            # 2. 生成文件名：【客户公司名称様向け】アリババクラウド課金代行請求明細_年月.xlsx
            output_filename = f"【{pure_company_name}様向け】アリババクラウド課金代行請求明細_{year_month_for_filename}.xlsx"
            output_path = os.path.join(folder_path, output_filename)

            try:
                current_wb.save(output_path)
                current_wb.close()
                logger.info(f"✅ 报表生成成功：{output_path}")
                print(f"已生成：{output_path}（项目：{project_key}，账号：{account}，标签：{current_tag or '无'}）")
            except Exception as e:
                logger.error(f"❌ 保存报表失败：{output_path}，错误：{str(e)}", exc_info=True)

        # 程序执行完成日志
        logger.info("\n" + "=" * 80)
        logger.info(f"课金月报生成程序执行完成（时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}）")
        logger.info(f"总处理记录数：{len(merged_df)}")
        logger.info("=" * 80 + "\n")

    except Exception as e:
        logger.error(f"程序执行失败：{str(e)}", exc_info=True)


if __name__ == "__main__":
    main()