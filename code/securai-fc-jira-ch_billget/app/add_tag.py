import csv
from datetime import datetime
import os
import logging
from datetime import datetime


# ===================== 日志初始化配置 =====================
def init_logger():
    """初始化日志，输出到 ../../jira/log/reset_available.log 和控制台"""
    log_dir = os.path.normpath(os.path.join(os.path.dirname(__file__), '../../jira/log'))
    os.makedirs(log_dir, exist_ok=True)  # 自动创建log目录（若不存在）
    log_file = os.path.join(log_dir, 'reset_available.log')

    # 配置日志格式（时间戳+级别+信息），保证日志可读性
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[
            logging.FileHandler(log_file, encoding='utf-8'),  # 写入文件（追加模式，不覆盖历史）
            logging.StreamHandler()  # 同时输出到控制台，方便实时查看
        ]
    )
    return logging.getLogger(__name__)


# 初始化日志实例
logger = init_logger()


def modify_toshiba_semicon_storage_tags():
    """
    处理东芝存储账号账单CSV文件，按规则填充标签列数据
    核心逻辑：
    1. toshiba_semicon_storage账号下，资源类型为"云盘"且付费方式为"按量付费"的，标签改为tdesbs
    2. toshiba_semicon_storage账号+空标签的行，根据资源ID填充对应securai标签
    """
    # 日志记录程序启动
    logger.info("=" * 50)
    logger.info(f"开始执行CSV标签填充任务（时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}）")
    logger.info("=" * 50)

    try:
        # ===================== 步骤1：计算上月日期，构建CSV文件路径 =====================
        logger.info("步骤1：计算上月日期，构建目标CSV文件路径")
        today = datetime.today()

        # 处理跨年份场景（如1月的上月为去年12月），逻辑更清晰
        if today.month == 1:
            last_month_year = today.year - 1
            last_month = 12
        else:
            last_month_year = today.year
            last_month = today.month - 1

        # 格式化上月为"年-月"字符串（补零，保证文件名格式统一）
        last_month_str = f"{last_month_year}-{last_month:02d}"
        csv_filename = f"aliyun_bill_{last_month_str}.csv"
        csv_path = os.path.normpath(os.path.join("../../jira/data", csv_filename))

        logger.info(f"计算结果：上月为 {last_month_str}，目标CSV文件：{csv_path}")

        # 检查文件是否存在，不存在则终止任务并记录错误
        if not os.path.exists(csv_path):
            err_msg = f"目标CSV文件不存在：{csv_path}，请确认文件路径和名称是否正确"
            logger.error(err_msg)
            print(err_msg)
            return

        # ===================== 步骤2：定义配置项 =====================
        logger.info("步骤2：加载任务配置项（目标资源ID、账号规则等）")
        # 目标资源ID列表（需要填充"key:securai value:tdesrm"的资源）
        target_resource_ids = {
            "mimg-uf6h07chnvwmb46lrib8",
            "mimg-uf65qf5y4zt05ftnk40q",
            "dbs1ibhl28md44e1",
            "dbs1hr8mv83irodv"
        }
        # 定义固定配置（单独提取，后续修改无需改动业务逻辑）
        target_account = "toshiba_semicon_storage"  # 目标处理账号
        tag_tdesrm = "key:securai value:tdesrm"  # 目标资源标签
        tag_tdesbs = "key:securai value:tdesbs"  # 非目标资源标签

        # 【修改点】：追加了"资源类型"和"资源付费方式"两列的校验
        required_columns = ["资源所属账号", "标签", "资源id", "资源类型", "资源付费方式"]

        logger.info(
            f"加载完成：目标账号={target_account}，目标资源ID共{len(target_resource_ids)}个，必要列={required_columns}")

        # ===================== 步骤3：读取并验证CSV文件 =====================
        logger.info("步骤3：读取CSV文件，验证文件格式有效性")
        processed_rows = []
        modified_row_count = 0  # 统计修改的行数

        with open(csv_path, "r", encoding="utf-8", newline="") as csv_file:
            csv_reader = csv.DictReader(csv_file)

            # 验证必要列是否存在，提前拦截无效文件
            missing_columns = [col for col in required_columns if col not in csv_reader.fieldnames]
            if missing_columns:
                err_msg = f"CSV文件缺少必要列：{','.join(missing_columns)}，无法继续处理"
                logger.error(err_msg)
                print(err_msg)
                return

            logger.info(f"CSV文件格式验证通过，包含所有必要列，开始读取数据行")

            # ===================== 步骤4：遍历处理每一行数据 =====================
            logger.info("步骤4：开始遍历处理CSV数据行，按规则填充标签")
            for row_idx, row in enumerate(csv_reader, start=2):  # row_idx从2开始（表头+数据行）
                # 复制当前行，避免修改原数据字典，保证数据安全性
                current_row = row.copy()

                # 提取当前行核心数据（去空格，避免格式问题导致匹配失败）
                account = current_row["资源所属账号"].strip()
                tag = current_row["标签"].strip()
                resource_id = current_row["资源id"].strip()

                # 【修改点】：提取新增规则依赖的字段
                resource_type = current_row["资源类型"].strip()
                payment_method = current_row["资源付费方式"].strip()

                # 判断是否为目标账号
                if account == target_account:
                    # 【新增规则优先】：资源类型=云盘 且 资源付费方式=按量付费
                    if resource_type == "云盘" and payment_method == "按量付费":
                        # 判断是否已经等于目标标签，避免产生无效修改统计
                        if current_row["标签"] != tag_tdesbs:
                            current_row["标签"] = tag_tdesbs
                            modified_row_count += 1
                            logger.debug(f"行{row_idx}：匹配[云盘+按量付费]新规则，修改标签={tag_tdesbs}")

                    # 【原有规则】：如果标签为空
                    elif not tag:
                        # 按资源ID判断填充对应标签
                        if resource_id in target_resource_ids:
                            current_row["标签"] = tag_tdesrm
                            logger.debug(f"行{row_idx}：资源ID={resource_id}，填充空标签={tag_tdesrm}")
                        else:
                            current_row["标签"] = tag_tdesbs
                            logger.debug(f"行{row_idx}：资源ID={resource_id}，填充空标签={tag_tdesbs}")

                        modified_row_count += 1  # 累加修改行数统计

                # 收集处理后的行数据
                processed_rows.append(current_row)

        # ===================== 步骤5：将处理后的数据写回CSV文件 =====================
        logger.info("步骤5：将处理后的数据写回原CSV文件")
        with open(csv_path, "w", encoding="utf-8", newline="") as csv_file:
            csv_writer = csv.DictWriter(csv_file, fieldnames=csv_reader.fieldnames)
            csv_writer.writeheader()
            csv_writer.writerows(processed_rows)

        # ===================== 步骤6：输出任务完成统计 =====================
        success_msg = f"任务处理完成！✅ 目标文件：{csv_path}，共处理{len(processed_rows)}行数据，其中修改{modified_row_count}行标签"
        logger.info("=" * 50)
        logger.info(success_msg)
        logger.info("=" * 50 + "\n")
        print(success_msg)

    except Exception as e:
        # 捕获未知异常，记录详细堆栈信息便于排查
        err_msg = f"任务执行失败！❌ 发生未知异常：{str(e)}"
        logger.error(err_msg, exc_info=True)
        print(err_msg)


if __name__ == "__main__":
    modify_toshiba_semicon_storage_tags()