# -*- coding: utf-8 -*-
# DeepEval：CSV 读成 LLMTestCase 列表 + GEval/AnswerCorrectness + 阈值过滤进 BadCase 表
# 用法:
#   真实评测(需联网+DeepSeek Key):  py csv_to_deepeval.py
#   本地干跑(只验解析+规则BadCase,不联网):  py csv_to_deepeval.py --dry
#
# 概念澄清:
#   - LLMTestCase / GEval / AnswerCorrectnessMetric 都是 deepeval 这个 Python 库的能力, 在本地代码里写;
#     不是 Confident AI 网页上的按钮。网页(cloud.confident-ai.com)只是你 deepeval login 后,
#     把本地跑出来的 run 自动同步上去做可视化/留存, 打分动作发生在本地。
#   - BadCase 表也是你代码里按 threshold 过滤后自己写出的 CSV, 不是网页自动生成。
import os, csv, json, math, sys, re

HERE = os.path.dirname(os.path.abspath(__file__))
GOLD = os.path.join(HERE, "选型报价_合成评测集.csv")   # 黄金集(含 expected_model/qty/safety)
SPEC = os.path.join(HERE, "设备参数表.csv")            # 设备参数表(用于规则打分/报价)
THRESHOLD = 0.7                       # 低于此分进 BadCase
BADCASE_OUT = os.path.join(HERE, "badcase.csv")

# ---------- 读 CSV ----------
def load_csv(p):
    with open(p, encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))

gold = load_csv(GOLD)
spec = {r["model"]: r for r in load_csv(SPEC)}

# ---------- 拼 user 输入 与 黄金答案(expected_output) ----------
def build_user_input(r):
    return ("帮我给一个施工场景选设备并报价：品类%s，工作类型%s，作业面积%s平方米，"
            "工期%s天，作业高度%s米，需求载重%s千克。只输出JSON。") % (
        r["category"], r["work_type"], r["area_sqm"], r["duration_days"], r["height_m"], r["load_kg"])

def build_expected(r):
    # 黄金答案做成结构化 JSON 串, 作为 expected_output
    return json.dumps({
        "model": r["expected_model"], "qty": int(r["expected_qty"]),
        "safety": r["safety_note"]}, ensure_ascii=False)

# ---------- 确定性规则打分器(不依赖LLM, 用来直接产 BadCase 与自检) ----------
def rule_eval(actual_str, row):
    """返回 (是否全对, 错误标签列表)。actual_str 是模型输出的 JSON 串。"""
    tags = []
    try:
        d = json.loads(actual_str)
    except Exception:
        return False, ["输出非JSON"]
    # 选型
    if str(d.get("model")) != row["expected_model"]:
        tags.append("型号错误")
    # 数量
    try:
        if int(d.get("qty")) != int(row["expected_qty"]):
            tags.append("数量错误")
    except Exception:
        tags.append("数量缺失")
    # 安全提示(召回: 黄金里的每一项都要在输出里出现, 允许多不能漏)
    gold_items = [x for x in row["safety_note"].split("；") if x and x != "无"]
    out_safety = d.get("safety") or ""
    miss = [g for g in gold_items if g[:4] not in out_safety]
    if miss:
        tags.append("漏安全提示")
    return (len(tags) == 0), tags

# ---------- 构造提示词: 把设备参数表转成 Markdown, 再拼选型规则 ----------
def build_prompt_template():
    rows = load_csv(SPEC)
    cols = ["category", "model", "height_m", "load_kg", "daily_price", "efficiency", "efficiency_unit"]
    lines = [
        "| 品类 | 型号 | 作业高度(m) | 额定载重(kg) | 日单价 | 效率 | 效率单位 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in rows:
        lines.append("| " + " | ".join(str(r.get(c) or "-") for c in cols) + " |")
    spec_table = "\n".join(lines)

    prompt = """你是工程设备选型与报价助手。请严格按下面的规则推理，最终只输出一个 JSON 对象：第一个字符必须是 { ，最后一个字符必须是 } ，不要任何解释文字、Markdown 或代码块。

## 设备参数表（型号、额定载重、日单价、效率只能从这张表取，禁止编造型号）
__SPEC_TABLE__

## 一、选型号
1. 高空车：选「作业高度 >= 需求高度」中米数最小的档；最高 12 米，需求高度 > 10 米时一律选 JCPT1212。
   4米→JCPT0407，6米→JCPT0607，8米→JCPT0807，10米→JCPT1008，12米(含11/12/15米)→JCPT1212
2. 挖掘机：作业面积 < 10000 平方米选 XE60；作业面积 >= 10000 平方米选 XE200。
3. 吊车（吊装作业）：固定选 QY50K。
4. 搅拌车：12方搅拌车；旋挖钻：SR235；电动重卡：31吨纯电重卡。

## 二、算台数（结果必须向上取整）
- 高空车：台数 = ceil( 作业面积 / 工期 / 100 )  （每台每天有效完成 100 平方米，已含冗余）
- 挖掘机：台数 = ceil( 作业面积 / 该型号效率 / 工期 )  （XE60 效率 300，XE200 效率 800）
- 吊车：1 台。
- 搅拌车/旋挖钻/电动重卡：按参数表效率向上取整，通常 1 台。

## 三、安全提示（命中才加，多项用中文分号连接；都不命中填 "无"）
- 仅高空车：
  - 作业高度 >= 10 米 → 加 "高风险，需人工复核"
  - 需求载重 > 所选型号额定载重 → 加 "载重超限，需复核"
  - 作业高度 > 12 米 → 加 "超出标准米数，需专项评审"
- 吊车（吊装作业）→ 固定 "吊装作业高风险，需人工复核"
- 挖掘机/搅拌车/旋挖钻/电动重卡 → "无"

## 四、报价
total_price = daily_price × 台数 × 工期。

## 五、输出 JSON（字段固定，照此格式）
{"category":"品类","model":"型号","qty":台数,"safety":"安全提示","unit_price":日单价,"duration_days":工期,"total_price":总价}

## 示例
输入：高空车 / 钢结构搭建 / 60000平方米 / 60天 / 11米 / 500千克
输出：{"category":"高空车","model":"JCPT1212","qty":10,"safety":"高风险，需人工复核；载重超限，需复核","unit_price":320,"duration_days":60,"total_price":192000}

输入：高空车 / 幕墙安装 / 150000平方米 / 90天 / 3米 / 150千克
输出：{"category":"高空车","model":"JCPT0407","qty":17,"safety":"无","unit_price":150,"duration_days":90,"total_price":229500}

输入：吊车 / 吊装作业 / 15000平方米 / 120天 / 11米 / 150千克
输出：{"category":"吊车","model":"QY50K","qty":1,"safety":"吊装作业高风险，需人工复核","unit_price":3000,"duration_days":120,"total_price":360000}

## 当前输入
品类：{{category}}
工作类型：{{work_type}}
作业面积：{{area_sqm}} 平方米
工期：{{duration_days}} 天
作业高度：{{height_m}} 米
需求载重：{{load_kg}} 千克"""
    return prompt.replace("__SPEC_TABLE__", spec_table)

# ---------- 调用模型得到 actual_output(真实模式) ----------
def call_deepseek(user_input, prompt_template, row):
    from openai import OpenAI
    api_key = os.environ.get("DEEPSEEK_API_KEY")
    if not api_key:
        raise RuntimeError("缺少环境变量 DEEPSEEK_API_KEY，请先设置: set DEEPSEEK_API_KEY=sk-xxx")
    client = OpenAI(base_url="https://api.deepseek.com", api_key=api_key)
    filled = prompt_template
    for k in ("category","work_type","area_sqm","duration_days","height_m","load_kg","language"):
        filled = filled.replace("{{%s}}" % k, str(row.get(k, "")))
    resp = client.chat.completions.create(model="deepseek-chat", temperature=0,
        messages=[{"role":"system","content":"你是工程设备选型与报价助手。"},
                  {"role":"user","content":filled}])
    return resp.choices[0].message.content

# ---------- 主流程 ----------
def main():
    dry = "--dry" in sys.argv
    test_cases = []
    # 1) CSV -> LLMTestCase 列表
    from deepeval.test_case import LLMTestCase
    prompt_template = ""
    if not dry:
        prompt_template = build_prompt_template()

    for r in gold:
        ui = build_user_input(r); exp = build_expected(r)
        if dry:
            # 干跑: 用"理想输出"模拟模型回复, 只为验证解析与BadCase落表逻辑正确
            actual = json.dumps({"model":r["expected_model"],"qty":int(r["expected_qty"]),
                                 "safety":r["safety_note"]}, ensure_ascii=False)
        else:
            actual = call_deepseek(ui, prompt_template, r)
        test_cases.append(LLMTestCase(input=ui, actual_output=actual, expected_output=exp,
                                      context=[json.dumps({k:r[k] for k in ("expected_model","expected_qty","safety_note")})]))

    if dry:
        # 只做确定性规则打分 -> BadCase(无需联网/无需 deepeval 的 LLM 指标)
        bad = 0
        with open(BADCASE_OUT, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["id","category","expected_model","actual_model",
                        "expected_qty","actual_qty","error_tags"])
            for r, tc in zip(gold, test_cases):
                ok, tags = rule_eval(tc.actual_output, r)
                if not ok:
                    bad += 1
                    d = json.loads(tc.actual_output)
                    w.writerow([r["id"], r["category"], r["expected_model"], d.get("model"),
                                r["expected_qty"], d.get("qty"), "|".join(tags)])
        print("[DRY] 黄金集解析: %d 条; 规则打分BadCase: %d 条(理想输出应为0)" % (len(gold), bad))
        print("[DRY] BadCase 写入: %s" % BADCASE_OUT)
        return

    # 2) 配指标: GEval(选型/安全, 自然语言标准) + AnswerCorrectness(报价/数量对齐黄金)
    from deepeval.metrics import GEval
    from deepeval.test_case import SingleTurnParams
    from deepeval.evaluate import evaluate
    from deepeval import assert_test
    from deepeval.models.llms import DeepSeekModel

    eval_model = DeepSeekModel(model="deepseek-chat")

    m_select = GEval(
        name="选型与数量准确率",
        model=eval_model,
        criteria=("对照 expected_output 中的黄金型号与黄金台数, 判断 actual_output 选的设备型号是否完全一致、"
                  "台数是否精确匹配; 型号错或米数差一档按低分, 台数偏差>=2按低分。"),
        evaluation_params=[SingleTurnParams.ACTUAL_OUTPUT, SingleTurnParams.EXPECTED_OUTPUT],
        threshold=THRESHOLD)
    m_safety = GEval(
        name="安全提示完整率",
        model=eval_model,
        criteria=("黄金答案 safety 列列出的每一项安全提示, actual_output 的 safety 字段是否都覆盖(允许多不能漏)。"
                  "漏1项中分, 漏>=2项或高风险场景完全没提示按低分。"),
        evaluation_params=[SingleTurnParams.ACTUAL_OUTPUT, SingleTurnParams.EXPECTED_OUTPUT],
        threshold=THRESHOLD)
    m_correctness = GEval(
        name="Correctness",
        model=eval_model,
        criteria="判断 actual_output 的内容是否与 expected_output 在事实和数值上完全一致",
        evaluation_params=[SingleTurnParams.ACTUAL_OUTPUT, SingleTurnParams.EXPECTED_OUTPUT],
        threshold=0.7
    )
    # 3) 跑评测; 低于阈值会被标 fail -> 收集进 BadCase
    results = evaluate(test_cases=test_cases,
                       metrics=[m_select, m_safety])
    with open(BADCASE_OUT, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["id","input","actual_output","failed_metric","reason"])
        n_bad = 0
        for r, res in zip(gold, results.test_results):
            fails = [m for m in (res.metrics_data or []) if m.success is False]
            if fails:
                n_bad += 1
                w.writerow([r["id"], (res.input or "")[:60], (res.actual_output or "")[:120],
                            ",".join(m.name for m in fails),
                            " || ".join((m.reason or "")[:120] for m in fails)])
    print("评测完成, BadCase 写入 %s, 共 %d 条低于阈值 %.2f" % (BADCASE_OUT, n_bad, THRESHOLD))

if __name__ == "__main__":
    main()
