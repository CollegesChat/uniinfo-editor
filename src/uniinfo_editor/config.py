"""全局业务配置与类型别名"""

# 类型别名
type ID = str
type IssueId = list[str] | None

SCHOOL_QNUMS = {
    'v1': 4,  # 「您的学校全称是？」→ v1 CSV 列名 `Q4`
    'v2': 2,  # 「你的学校是全称是？」→ v2 CSV 列名 `2、你的学校是全称是？`
}

# `load` 无参数时，按模式依次尝试的默认文件名
DEFAULT_CSVS: dict[str, tuple[str, ...]] = {
    'v1': ('v1.csv', 'v1.additions.csv'),
    'v2': ('v2.csv',),
}
