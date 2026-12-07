"""一条命令的升级，和存在参数库里的部署输入。

入口是 ``integration/deploy/lpcoa-deploy``。它自己只做四件事：读写参数库里这个环境自己那条路径下的
部署输入、经 Systems Manager 的命令通道在两台主机上启动和查看作业、读两个栈的输出（找主机）、问一次
调用者身份。其余每一步都是已有的下层工具做的（``lpcoa-preflight``、``buildhost.py``、``deploy.sh``、
``cn_data_protection.py``、``host-update.sh``），本工具只按顺序调用它们、记下结果、失败就停。
"""

TOOL = "lpcoa-deploy"

EXIT_OK = 0
EXIT_FAILED = 1  # 某一步没过；下层工具的输出已原样打出
EXIT_REFUSED = 2  # 拒绝运行：输入不对、状态文件对不上、前置条件没确认
EXIT_ERROR = 3  # 调用出错
