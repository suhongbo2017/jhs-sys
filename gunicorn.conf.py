import os  # 导入 os 模块

# 绑定的IP和端口
bind = "0.0.0.0:8080"

# 工作进程数：必须是 1。
# PDF 翻译任务的状态存在进程内存里（pdf_translate_jobs._jobs），
# 多 worker 时任务建在 A 进程、轮询/下载落到 B 进程，进度与产物就会丢（404）。
# 并发靠 gthread 线程，不靠多进程。
workers = 1

# 工作模式：gthread（线程并发），单进程内 8 个线程
worker_class = "gthread"
threads = 8

# 最大客户端并发数量
worker_connections = 1000

# 进程名称
proc_name = "gunicorn_jhs_system"

# 超时时间：视觉模型单页最慢 300s，30s 会把正在跑的任务 worker 杀掉
timeout = 600

# 访问日志文件 (使用绝对路径)
log_dir = os.path.join(os.path.dirname(__file__), 'logs')
os.makedirs(log_dir, exist_ok=True) # 确保日志目录存在
accesslog = os.path.join(log_dir, "gunicorn_access.log")

# 错误日志文件 (使用绝对路径)
errorlog = os.path.join(log_dir, "gunicorn_error.log")

# 日志级别
loglevel = "info"
