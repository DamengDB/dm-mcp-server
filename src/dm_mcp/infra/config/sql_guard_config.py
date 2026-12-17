from pydantic import BaseModel


class SqlGuardConfig(BaseModel):
    """SQL 只读守卫的配置：函数允许名单的扩展名单（spec 4.3.6）。

    守卫生效的名单是随包的内置函数名单与这里给出的扩展名单的并集。实例字典
    里导出的系统函数、用户自己的只读函数都经这里进入；两项默认为空，即生效
    名单等于内置名单。取值都用字符串，是为了经 Settings.to_env 同步给工作
    进程后能原样解析回来。
    """

    # 逗号分隔的函数名，两端的空白忽略
    extra_functions: str = ""
    # 名单文件路径（每行一个函数名，# 开头为注释）；空串表示不加载名单文件
    extra_allowlist_file: str = ""
