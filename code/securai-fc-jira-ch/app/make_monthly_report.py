import os
import re
import glob
import pandas as pd
from openpyxl import load_workbook
from openpyxl.utils.dataframe import dataframe_to_rows
from openpyxl.styles import Alignment, Border, Side  # 新增 Border, Side
from datetime import datetime
from dateutil.relativedelta import relativedelta
import logging
from decimal import Decimal, ROUND_HALF_UP  # 引入精确计算模块


# 辅助函数：严格四舍五入
def strict_round(value, places=2):
    """
    标准的财务四舍五入 (0.5 进位)。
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
    # 确保路径是绝对路径，以便在任何执行环境下都能正确找到
    script_dir = os.path.dirname(os.path.abspath(__file__))
    log_dir = os.path.normpath(os.path.join(script_dir, '../../jira/log'))
    os.makedirs(log_dir, exist_ok=True)  # 自动创建log目录
    log_file = os.path.join(log_dir, 'monthly_report.log')

    # 配置日志格式（时间戳+级别+信息）
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[
            logging.FileHandler(log_file, encoding='utf-8'),  # 写入文件（追加模式）
            logging.StreamHandler()  # 同时输出到控制台
        ]
    )
    return logging.getLogger(__name__)


# 初始化日志实例
logger = init_logger()


# 辅助函数，用于安全写入单元格
def safe_write_data_sheet(data_sheet, row_num, column, value):
    """
    尝试写入单元格。
    openpyxl 只能写入合并区域的左上角单元格。
    如果遇到 MergedCell 错误，则记录警告并跳过，避免程序崩溃。
    """
    try:
        # 直接尝试写入
        data_sheet.cell(row=row_num, column=column).value = value
    except AttributeError as e:
        if 'MergedCell' in str(e):
            coord = data_sheet.cell(row=row_num, column=column).coordinate
            # 仅记录警告，不中断程序
            logger.warning(
                f"跳过写入单元格 {coord} (R{row_num}C{column})：它位于合并区域内或不是左上角。请检查模板对应sheet。"
            )
        else:
            # 其他 AttributeError 仍然抛出
            raise


def main():
    logger.info("=" * 80)
    logger.info(f"开始执行课金月报生成程序（时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}）")

    # 定义常量：税率（假设，因为原代码中未定义）
    # 假设税率为 10%
    DEFAULT_TAX_RATE = 0.10
    tax_rate_str = f"{DEFAULT_TAX_RATE * 100:.0f}%"  # 格式化为 10%

    try:
        # ---------------------- 1. 路径定义 ----------------------
        # 使用 os.path.abspath(__file__) 获取当前脚本目录，确保相对路径的正确性
        script_dir = os.path.dirname(os.path.abspath(__file__))

        # 统一路径处理
        def get_absolute_path(rel_path):
            return os.path.normpath(os.path.join(script_dir, rel_path))

        template_path = get_absolute_path("../../jira/monthly_report/课金月报模板.xlsx")
        resale_csv = get_absolute_path("../../jira/data/resale_business_details.csv")
        jira_csv = get_absolute_path("../../jira/data/jira_get_account.csv")
        # glob 模式需要特殊处理，但我们只需要知道它的路径前缀
        aliyun_bill_dir = get_absolute_path("../../jira/data")
        aliyun_bill_pattern = os.path.join(aliyun_bill_dir, "aliyun_bill_*.csv")
        output_base_dir = get_absolute_path("../../jira/monthly_report")
        os.makedirs(output_base_dir, exist_ok=True)

        logger.info(f"模板文件路径：{template_path}")
        logger.info(f"转售数据路径：{resale_csv}")
        logger.info(f"Jira账号数据路径：{jira_csv}")
        logger.info(f"阿里云账单匹配模式：{aliyun_bill_pattern}")
        logger.info(f"报表输出根目录：{output_base_dir}")

        # 检查关键文件是否存在
        for path in [template_path, resale_csv, jira_csv]:
            if not os.path.exists(path):
                error_msg = f"关键文件不存在：{path}"
                logger.error(error_msg)
                raise FileNotFoundError(error_msg)

        # ---------------------- 2. 日期处理 ----------------------
        today = datetime.today()
        # 目标月份是上个月
        target_date = today.replace(day=1) - relativedelta(days=1)
        last_month_year = target_date.year
        last_month = target_date.month

        end_period = f"{last_month_year}-{last_month:02d}"
        # 一年前的起始日期 (用于筛选账单文件范围，保持不变)
        start_date = datetime(last_month_year, last_month, 1) - relativedelta(years=1)
        start_period = f"{start_date.year}-{start_date.month:02d}"

        first_day_last_month = datetime(last_month_year, last_month, 1).strftime("%Y/%m/%d")
        # 使用 relativedelta 准确获取月末日期
        last_day_last_month_dt = datetime(last_month_year, last_month, 1) + relativedelta(months=1) - relativedelta(
            days=1)
        last_day_last_month = last_day_last_month_dt.strftime("%Y/%m/%d")
        date_range = f"{first_day_last_month}～{last_day_last_month}"

        # 获取当天日期（用于【表紙】作成日期）
        today_str = today.strftime("%Y/%m/%d")
        # 【新增】年月格式：2026年X月（用于文件名）
        year_month_str = f"{last_month_year}年{last_month}月"

        logger.info(f"账单文件筛选周期：{start_period} 至 {end_period}")
        logger.info(f"报表日期范围：{date_range}")
        logger.info(f"作成日期：{today_str}")
        logger.info(f"文件年月标识：{year_month_str}")

        # ---------------------- 3. 读取CSV数据 ----------------------
        # 读取转售数据
        logger.info("开始读取转售数据...")
        try:
            resale_df = pd.read_csv(resale_csv, encoding='utf-8')
        except UnicodeDecodeError:
            try:
                resale_df = pd.read_csv(resale_csv, encoding='gbk')
            except:
                resale_df = pd.read_csv(resale_csv, encoding='shift-jis')

        logger.info(f"转售数据加载完成，共 {len(resale_df)} 条记录")

        # 处理代行费率
        logger.info("处理代行费率（百分比转浮点数）...")
        resale_df['代行费率'] = resale_df['代行费率'].apply(
            lambda x: float(str(x).strip().strip('%')) / 100 if pd.notna(x) and str(x).strip().endswith('%') else 0.0
        )

        # 提取客户公司名称
        logger.info("提取客户公司名称...")
        resale_df['客户公司名称'] = resale_df['Project Name'].apply(
            lambda x: re.search(r'【(.*?)】', str(x)).group(1) if re.search(r'【(.*?)】', str(x)) else str(x)
        )

        # 读取Jira账号数据并合并
        logger.info("读取Jira账号数据并合并...")
        try:
            jira_df = pd.read_csv(jira_csv, encoding='utf-8')
        except UnicodeDecodeError:
            try:
                jira_df = pd.read_csv(jira_csv, encoding='gbk')
            except:
                jira_df = pd.read_csv(jira_csv, encoding='shift-jis')

        # 确保 Jira 标签是字符串并处理 NaN
        jira_df['标签'] = jira_df['标签'].astype(str).replace('nan', '', regex=False).str.strip()
        logger.info(f"Jira数据加载完成，共 {len(jira_df)} 条记录")

        # 合并数据。
        merged_df = pd.merge(resale_df, jira_df, on='Project Key', how='left')

        # 确保关键列非空，如果合并失败，给默认值
        merged_df['资源所属账号'] = merged_df['资源所属账号'].fillna('未知账号')
        merged_df['Project Key'] = merged_df['Project Key'].fillna('未知项目')
        merged_df['标签'] = merged_df['标签'].astype(str).replace('nan', '', regex=False).str.strip()

        # 清理合并后的数据
        merged_df = merged_df[merged_df['资源所属账号'] != '未知账号']

        logger.info(f"数据合并完成，共 {len(merged_df)} 条记录需要处理（包含标签拆分后的记录）")

        # 读取阿里云账单并保存原始明细数据
        logger.info("读取阿里云账单数据...")
        aliyun_bills_by_period = {}  # 存储月度明细数据，Key: YYYY-MM
        bill_files = glob.glob(aliyun_bill_pattern)
        logger.info(f"发现 {len(bill_files)} 个阿里云账单文件")

        for bill_file in bill_files:
            basename = os.path.basename(bill_file)
            match = re.search(r'aliyun_bill_(\d{4})-?(\d{2})\.csv', basename)
            if match:
                year = match.group(1)
                month = match.group(2)
                period = f"{year}-{month}"
                # 注意：这里仍然筛选过去13个月的账单文件，保证数据充足
                if start_period <= period <= end_period:
                    logger.info(f"加载账单明细 {period}: {bill_file}")
                    # 读取完整明细数据
                    try:
                        df = pd.read_csv(bill_file, encoding='utf-8')
                    except UnicodeDecodeError:
                        try:
                            df = pd.read_csv(bill_file, encoding='gbk')
                        except:
                            df = pd.read_csv(bill_file, encoding='shift-jis')

                    # 确保关键列存在且非空
                    required_cols = ['资源所属账号', '标签', '消费金额', '资源类型', '资源id']
                    if not all(col in df.columns for col in required_cols):
                        logger.warning(f"账单 {period} 缺少必要的列 ({', '.join(required_cols)})，跳过")
                        continue

                    # 清理和规范化数据
                    df['资源所属账号'] = df['资源所属账号'].astype(str).str.strip()
                    df['标签'] = df['标签'].astype(str).replace('nan', '', regex=False).str.strip()
                    df['消费金额'] = pd.to_numeric(df['消费金额'], errors='coerce').fillna(0)

                    # 保存明细数据
                    aliyun_bills_by_period[period] = df
                    logger.info(f"账单 {period} 加载完成，共 {len(df)} 条记录")
            else:
                logger.warning(f"跳过不符合命名规范的文件：{basename}")

        if not aliyun_bills_by_period:
            logger.warning("未找到符合周期的阿里云账单数据")

        # ---------------------- 4. 处理Excel模板 ----------------------
        logger.info(f"开始生成月报，共 {len(merged_df)} 条数据需要处理")

        for idx, row in merged_df.iterrows():
            logger.info(f"\n--- 处理第 {idx + 1}/{len(merged_df)} 条数据 ---")

            account = row['资源所属账号']
            agent_rate = row.get('代行费率', 0.0)
            project_key = row.get('Project Key', '未知项目')
            company_name = row.get('客户公司名称', '未知公司')
            # 获取当前处理行的标签。如果为空，则为 None
            current_tag = str(row.get('标签', '')).strip() if pd.notna(row.get('标签')) else ''

            # 【新增】用于文件夹命名的账号-标签组合
            clean_tag = ""
            folder_name = account  # 默认文件夹名只有账号
            if current_tag:
                # 标签可能包含特殊字符，将其简化
                clean_tag = re.sub(r'[^\w\s-]', '_', current_tag).strip()
                folder_name = f"{account}-{clean_tag}"

            # 【新增】创建输出文件夹
            output_dir = os.path.join(output_base_dir, folder_name)
            os.makedirs(output_dir, exist_ok=True)
            logger.info(f"输出文件夹：{output_dir}")

            logger.info(f"项目：{project_key}，客户：{company_name}，账号：{account}，代行费率：{agent_rate * 100}%")

            # 用于存储一个项目（账号+标签）在过去13个月（start_period 到 end_period）的所有账单数据
            monthly_summary = {}  # Key: YYYY-MM, Value: 总消费金额
            monthly_details = {}  # Key: YYYY-MM, Value: 筛选后的明细 DataFrame

            # 遍历周期内的所有月份
            for period, full_df in aliyun_bills_by_period.items():

                # 1. 筛选账号
                account_df = full_df[full_df['资源所属账号'] == account].copy()

                # 2. 筛选标签
                if current_tag:
                    # 如果有标签，进一步筛选标签列包含current_tag的记录（包含匹配）
                    filtered_df = account_df[account_df['标签'].str.contains(current_tag, na=False, regex=False)].copy()

                else:
                    # 如果没有标签，使用所有账号数据
                    filtered_df = account_df.copy()

                if not filtered_df.empty:
                    total_amount = filtered_df['消费金额'].sum()
                    monthly_summary[period] = total_amount
                    # 只保存需要的列，防止内存占用过多
                    monthly_details[period] = filtered_df[['资源所属账号', '资源类型', '资源id', '消费金额']]
                else:
                    monthly_summary[period] = 0.0
                    monthly_details[period] = pd.DataFrame()

                logger.debug(
                    f"周期 {period} 筛选后金额: {monthly_summary[period]:.2f}，明细记录数: {len(monthly_details[period])}")

            # 获取上月（目标月份）的总消费金额和明细数据
            last_month_key = end_period
            total_amount = monthly_summary.get(last_month_key, 0.0)
            account_details = monthly_details.get(last_month_key, pd.DataFrame())
            currency = 'CNY'
            logger.info(
                f"上月（{last_month_key}）最终消费金额：{total_amount:.2f} {currency}，明细记录数：{len(account_details)}")

            # 如果上个月消费金额为 0 且没有明细，且没有历史数据，可以选择跳过生成文件
            if total_amount == 0.0 and all(v == 0.0 for k, v in monthly_summary.items()):
                logger.info(f"所有周期消费金额均为 0，跳过生成 {account}{clean_tag} 的月报")
                continue

            # 加载模板
            try:
                current_wb = load_workbook(template_path)
            except Exception as e:
                logger.error(f"加载模板失败：{str(e)}，跳过该记录", exc_info=True)
                continue

            # ================== 【表紙】Sheet 处理逻辑 START ==================
            if '表紙' in current_wb.sheetnames:
                cover_sheet = current_wb['表紙']
                # 原有逻辑：替换年月日和客户公司名称
                for cell in cover_sheet.iter_rows(values_only=False):
                    for c in cell:
                        if isinstance(c.value, str):
                            if '年月日' in c.value:
                                c.value = c.value.replace('年月日', date_range)
                            if '客户公司名称' in c.value:
                                c.value = c.value.replace('客户公司名称', company_name)

                # D34 填写作成日期：当天
                # D列是第4列，行34
                creation_date_str = f"作成日期：{today_str}"
                safe_write_data_sheet(cover_sheet, 34, 4, creation_date_str)
                logger.info(f"【表紙】D34 填写作成日期：{creation_date_str}")

                logger.debug("【表紙】sheet处理完成")
            else:
                logger.warning("模板中未找到【表紙】sheet，跳过处理")
            # ================== 【表紙】Sheet 处理逻辑 END ==================

            # ================== 【総評】Sheet 完整处理逻辑 START ==================
            if '総評' in current_wb.sheetnames:
                summary_sheet = current_wb['総評']
                # --- 原有逻辑1：基础账号信息填充 ---
                summary_sheet.cell(row=19, column=6).value = account + (f" ({current_tag})" if current_tag else "")
                logger.debug("【総評】sheet基础账号数据填充完成")

                # --- 全局占位符（AAA/BBB）全量替换到【総評】Sheet ---
                agent_rate_str = f"{agent_rate * 100:.0f}%"
                logger.info(f"开始替换【総評】sheet全局占位符：AAA(税率:{tax_rate_str})、BBB(代行费率:{agent_rate_str})")

                # 遍历【総評】Sheet所有单元格进行全量替换
                for row in summary_sheet.iter_rows(values_only=False):
                    for cell in row:
                        if isinstance(cell.value, str):
                            if 'AAA' in cell.value:
                                cell.value = cell.value.replace('AAA', tax_rate_str)
                                logger.debug(f"替换 {cell.coordinate} 中的 AAA 为 {tax_rate_str}")
                            if 'BBB' in cell.value:
                                cell.value = cell.value.replace('BBB', agent_rate_str)
                                logger.debug(f"替换 {cell.coordinate} 中的 BBB 为 {agent_rate_str}")

                # --- 【修改需求】上个月账单明细插入（59行开始） ---
                insert_row = 59  # 从63行改为59行

                # 【新增】定义边框样式：细黑框
                thin_side = Side(style='thin', color='000000')
                border_all = Border(
                    left=thin_side,
                    right=thin_side,
                    top=thin_side,
                    bottom=thin_side
                )

                if not account_details.empty:
                    # 在第59行上方插入足够的空行
                    num_rows = len(account_details)
                    summary_sheet.insert_rows(insert_row, amount=num_rows)
                    logger.debug(f"在【総評】sheet第{insert_row}行插入{num_rows}行明细数据")

                    # 设置对齐方式
                    center_align = Alignment(horizontal='center', vertical='center', wrap_text=True)

                    # 填充数据
                    for row_idx, (_, detail_row) in enumerate(account_details.iterrows(), start=insert_row):
                        # G列：资源类型
                        summary_sheet.cell(row=row_idx, column=7).value = detail_row.get('资源类型', '')
                        # V列：资源ID
                        summary_sheet.cell(row=row_idx, column=22).value = detail_row.get('资源id', '')
                        # AK列：消费金额（AK是第37列）
                        summary_sheet.cell(row=row_idx, column=37).value = strict_round(detail_row.get('消费金额', 0.0),
                                                                                        5)

                        # 合并单元格：G-U（7-21列）
                        summary_sheet.merge_cells(start_row=row_idx, start_column=7, end_row=row_idx, end_column=21)
                        # 合并单元格：V-AJ（22-36列）
                        summary_sheet.merge_cells(start_row=row_idx, start_column=22, end_row=row_idx, end_column=36)
                        # 合并单元格：AK-AW（37-49列）
                        summary_sheet.merge_cells(start_row=row_idx, start_column=37, end_row=row_idx, end_column=49)

                        # 设置合并单元格的对齐方式（居中）
                        summary_sheet.cell(row=row_idx, column=7).alignment = center_align
                        summary_sheet.cell(row=row_idx, column=22).alignment = center_align
                        summary_sheet.cell(row=row_idx, column=37).alignment = center_align

                        # 【新增】给当前行的数据区域（G列到AW列）加上边框
                        # 区域1: G-U (7-21)
                        for col in range(7, 22):
                            cell = summary_sheet.cell(row=row_idx, column=col)
                            cell.border = border_all
                        # 区域2: V-AJ (22-36)
                        for col in range(22, 37):
                            cell = summary_sheet.cell(row=row_idx, column=col)
                            cell.border = border_all
                        # 区域3: AK-AW (37-49)
                        for col in range(37, 50):
                            cell = summary_sheet.cell(row=row_idx, column=col)
                            cell.border = border_all

                    logger.info(f"【総評】sheet明细数据填充完成，共{num_rows}行")
                else:
                    logger.warning(f"未找到账号{account}的上月明细数据，不插入明细行")

                # --- 【核心逻辑】D30-AK52 滚动12个月数据填充 ---
                logger.info("开始填充【総評】sheet D30-AK52 滚动月度数据")

                # 1. 定义区域映射规则（原【数据】→ 现【総評】的偏移量）
                # 原【数据】A5-AH27 → 现【総評】D30-AK52
                ROW_OFFSET = 25  # 行偏移：原行号 +25 = 目标行号（5+25=30，27+25=52）
                COL_OFFSET = 3  # 列偏移：原列号 +3 = 目标列号（A(1)+3=D(4)，AH(34)+3=AK(37)）

                # 2. 生成滚动12个月的时间列表（13个月前 → 上个月，共12个月）
                start_month_date = target_date - relativedelta(months=11)
                month_list = []
                for i in range(12):
                    current_month_date = start_month_date + relativedelta(months=i)
                    month_list.append(f"{current_month_date.year}-{current_month_date.month:02d}")

                # 3. 原数据行号列表（对应【数据】的5,7...27，共12行）
                source_rows = list(range(5, 29, 2))
                logger.info(f"滚动数据时间范围：{month_list[0]} 至 {month_list[-1]}")

                # 4. 遍历填充数据
                for source_row, period in zip(source_rows, month_list):
                    # 计算目标行号和列号
                    target_row = source_row + ROW_OFFSET
                    # 原A列(1) → 目标D列(1+3=4)：写入年月
                    safe_write_data_sheet(summary_sheet, target_row, 1 + COL_OFFSET, period)

                    # 获取当月消费金额并四舍五入
                    d_value = monthly_summary.get(period, 0.0)
                    rounded_d = strict_round(d_value, 2)

                    # 原D列(4) → 目标G列(4+3=7)：写入消费金额
                    safe_write_data_sheet(summary_sheet, target_row, 4 + COL_OFFSET, rounded_d)

                    # 原S列(19) → 目标V列(19+3=22)：写入代行费
                    s_value = rounded_d * agent_rate if rounded_d != 0 else 0.0
                    safe_write_data_sheet(summary_sheet, target_row, 19 + COL_OFFSET, strict_round(s_value, 2))

                    # 原AH列(34) → 目标AK列(34+3=37)：写入总计
                    ah_value = rounded_d * (1 + agent_rate) if rounded_d != 0 else 0.0
                    safe_write_data_sheet(summary_sheet, target_row, 34 + COL_OFFSET, strict_round(ah_value, 2))

                    logger.debug(f"【総評】{period} 填充到 R{target_row}：消费={rounded_d:.2f}")

                # 5. 清理目标区域内非数据行的旧内容（可选，防止旧数据残留）
                logger.info("清理【総評】D30-AK52区域内非数据行的残留内容")
                for clean_row in range(30, 53):
                    # 仅清理偶数行（对应原模板的空行/公式行），如需全量清理可修改判断
                    if clean_row % 2 == 1:
                        safe_write_data_sheet(summary_sheet, clean_row, 4, None)  # D列
                        safe_write_data_sheet(summary_sheet, clean_row, 7, None)  # G列
                        safe_write_data_sheet(summary_sheet, clean_row, 22, None)  # V列
                        safe_write_data_sheet(summary_sheet, clean_row, 37, None)  # AK列

                logger.info("【総評】sheet 处理完成")

            else:
                logger.warning("模板中未找到【総評】sheet，跳过处理")
            # ================== 【総評】Sheet 完整处理逻辑 END ==================

            # --- 【数据】Sheet 处理逻辑已完全移除，可直接删除模板中的【数据】Sheet ---

            # 【修改需求】保存输出文件
            # 文件名格式：阿里云资源利用费用结算报告书_客户公司名称_年月.xlsx
            output_filename = f"阿里云资源利用费用结算报告书_{company_name}_{year_month_str}.xlsx"
            output_path = os.path.join(output_dir, output_filename)

            try:
                current_wb.save(output_path)
                logger.info(f"✅ 报表生成成功：{output_path}")
                print(
                    f"已生成：{output_path}（项目：{project_key}，客户：{company_name}，账号：{account}，标签：{current_tag if current_tag else '无'}，金额：{total_amount:.2f}）")
            except Exception as e:
                logger.error(f"❌ 保存报表失败：{output_path}，错误：{str(e)}", exc_info=True)

        logger.info("\n" + "=" * 80)
        logger.info(f"课金月报生成程序执行完成（时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}）")
        logger.info(f"总处理记录数：{len(merged_df)}")
        logger.info("=" * 80 + "\n")

    except Exception as e:
        logger.error(f"程序执行失败：{str(e)}", exc_info=True)


if __name__ == "__main__":
    main()