import os
import smtplib
import configparser
from email.mime.text import MIMEText
from email.header import Header
from datetime import datetime


def load_email_config(config_path=None):
    """从配置文件加载邮件配置"""
    # 确定配置文件路径
    if not config_path:
        current_dir = os.path.dirname(os.path.abspath(__file__))
        config_path = os.path.normpath(os.path.join(current_dir, '../../jira/config/email_config.ini'))

    print(f"[DEBUG] 尝试加载邮件配置文件: {config_path}")

    # 检查配置文件是否存在
    if not os.path.exists(config_path):
        error_msg = f"邮件配置文件不存在: {config_path}"
        print(f"[ERROR] {error_msg}")
        raise FileNotFoundError(error_msg)

    # 读取配置文件
    config = configparser.ConfigParser()
    try:
        config.read(config_path, encoding='utf-8')
        print(f"[DEBUG] 配置文件读取成功")
    except Exception as e:
        error_msg = f"读取邮件配置失败: {str(e)}"
        print(f"[ERROR] {error_msg}")
        raise Exception(error_msg)

    # 验证配置字段完整性
    required_fields = ['smtp_server', 'smtp_port', 'sender_email', 'sender_password']
    for field in required_fields:
        if not config.has_section('email') or not config.has_option('email', field):
            error_msg = f"配置文件缺少必填字段: [email] section 的 {field}"
            print(f"[ERROR] {error_msg}")
            raise ValueError(error_msg)

    # 解析配置
    email_config = {
        'smtp_server': config.get('email', 'smtp_server'),
        'smtp_port': config.getint('email', 'smtp_port'),
        'sender_email': config.get('email', 'sender_email'),
        'sender_password': config.get('email', 'sender_password')
    }

    # 输出配置信息（隐藏密码）
    print(f"[DEBUG] 邮件配置加载完成:")
    print(f"[DEBUG] SMTP服务器: {email_config['smtp_server']}:{email_config['smtp_port']}")
    print(f"[DEBUG] 发送者邮箱: {email_config['sender_email']}")
    print(f"[DEBUG] 密码长度: {'*' * len(email_config['sender_password'])} (已隐藏)")

    return email_config


def read_logs(log_dir):
    """读取日志目录下的所有文件，提取包含ERROR或WARNING的行"""
    print(f"[DEBUG] 开始读取日志目录: {log_dir}")
    error_lines = []

    # 检查日志目录是否存在
    if not os.path.exists(log_dir):
        print(f"[ERROR] 日志目录不存在: {log_dir}")
        return []

    # 遍历日志目录下的所有文件
    file_count = 0
    for filename in os.listdir(log_dir):
        file_path = os.path.join(log_dir, filename)
        file_count += 1

        # 只处理文件，跳过目录
        if os.path.isfile(file_path):
            try:
                print(f"[DEBUG] 正在读取日志文件: {filename}")
                with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
                    error_in_file = 0
                    for line_num, line in enumerate(f, 1):
                        if 'ERROR' in line or 'WARNING' in line:
                            error_lines.append(f"文件: {filename} (行号: {line_num})\n{line.strip()}\n")
                            error_in_file += 1
                    print(f"[DEBUG] 文件 {filename} 处理完成，发现 {error_in_file} 条错误/警告")
            except Exception as e:
                print(f"[ERROR] 读取文件 {filename} 时出错: {str(e)}")

    print(f"[DEBUG] 日志文件处理完成，共处理 {file_count} 个文件")
    return error_lines


def send_email(content, recipient, email_config):
    """发送邮件通知"""
    print(f"[DEBUG] 准备发送邮件到: {recipient}")

    # 邮件内容
    subject = f'课金脚本报错通知 - {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}'
    print(f"[DEBUG] 邮件主题: {subject}")

    try:
        msg = MIMEText(content, 'plain', 'utf-8')
        msg['From'] = Header(email_config['sender_email'], 'utf-8')
        msg['To'] = Header(recipient, 'utf-8')
        msg['Subject'] = Header(subject, 'utf-8')

        # 连接SMTP服务器并发送邮件
        print(f"[DEBUG] 尝试连接到SMTP服务器: {email_config['smtp_server']}:{email_config['smtp_port']}")

        # 根据端口选择合适的连接方式
        if email_config['smtp_port'] == 465:
            server = smtplib.SMTP_SSL(email_config['smtp_server'], email_config['smtp_port'])
            print(f"[DEBUG] 使用SSL连接到SMTP服务器")
        else:
            server = smtplib.SMTP(email_config['smtp_server'], email_config['smtp_port'])
            server.starttls()  # 启用TLS加密
            print(f"[DEBUG] 使用TLS连接到SMTP服务器")

        # 登录并发送邮件
        server.login(email_config['sender_email'], email_config['sender_password'])
        print(f"[DEBUG] SMTP服务器登录成功")

        server.sendmail(email_config['sender_email'], recipient, msg.as_string())
        print(f"[DEBUG] 邮件发送成功")

        server.quit()
        print("[DEBUG] SMTP连接已关闭")
        return True

    except Exception as e:
        print(f"[ERROR] 邮件发送失败: {str(e)}")
        return False


def main():
    print(f"===== 日志错误邮件通知脚本启动 =====")
    print(f"[DEBUG] 启动时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

    try:
        # 加载邮件配置
        email_config = load_email_config()

        # 配置参数
        log_directory = '../../jira/log/'
        recipient_email = 'dengqingyu@securai.cn'

        print(f"[DEBUG] 日志目录: {log_directory}")
        print(f"[DEBUG] 接收邮件地址: {recipient_email}")

        # 读取错误和警告信息
        error_lines = read_logs(log_directory)

        if not error_lines:
            print("[INFO] 没有发现ERROR或WARNING信息，无需发送邮件")
            return

        print(f"[DEBUG] 发现 {len(error_lines)} 条错误/警告信息")

        # 构建邮件内容
        email_content = f"日志错误/警告汇总 ({datetime.now().strftime('%Y-%m-%d %H:%M:%S')}):\n\n"
        email_content += "\n".join(error_lines)

        # 限制邮件内容长度，避免过大
        if len(email_content) > 10000:
            email_content = email_content[:10000] + "\n\n[内容已截断，完整信息请查看日志文件]"
            print("[DEBUG] 邮件内容过长，已截断")

        # 发送邮件
        send_result = send_email(email_content, recipient_email, email_config)

        if send_result:
            print("[INFO] 操作完成，邮件已成功发送")
        else:
            print("[ERROR] 操作完成，但邮件发送失败")

    except Exception as e:
        print(f"[CRITICAL] 脚本执行失败: {str(e)}")

    finally:
        print(f"===== 日志错误邮件通知脚本结束 =====")


if __name__ == "__main__":
    main()
