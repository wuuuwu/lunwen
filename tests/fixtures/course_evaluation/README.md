# 《人工智能导论》评分流程验收

v0.4.0-development-sample.json 保存 2026 年 11 月 27 日的匿名数值记录。该轮从开发集
40 篇中抽取 30 篇，29 篇完整出分，178 个分项通过。教师评分按同一篇论文匹配。
分差以评测计算总分减教师原分，缺少总分的样本留空。30 篇批次的比较使用当轮的
29 对有效成绩，平均分差 −1.45，平均绝对分差约 4.82，18 对相差不超过 5 分。

批次待复核样本的后续试验单列在 targeted_follow_up。该试验临时用本地核对的论文
标题作为教师评语的结束边界，得到 83.90 分，建议 84 分。复测成绩单列用于验证
原文读取。样本编号仅在本文件内用于关联。

[构造案例](../course_constructed_cases.json) 可用于回归。评分回归的运行命令如下。

    python -m pytest tests/integration/test_course_workflow.py tests/unit/test_course_anchored_ratings.py tests/unit/test_course_extraction.py tests/unit/test_course_benchmark_cli.py
