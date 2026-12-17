"""有监督的管理循环：裁判报修 -> 修代码 -> 测试 -> 验证局 -> 指标关卡 -> 提交或回滚。

机械部分见 reports.py / metrics.py / gate.py / whitelist.py / driver.py；
流程与规则见 LOOP.md；fixer 的工作模板见 fixer_prompt.md。
"""
