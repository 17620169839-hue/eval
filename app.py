# -*- coding: utf-8 -*-
"""机械星球 · AI 工作流 Web 界面（Gradio）。

包含两条链路：
  1. Text2SQL：自然语言 -> 生成SQL -> 安全校验 -> 执行(CSV数据) -> 解读
  2. 选型报价：自然语言 -> 抽取字段 -> 规则选型 -> 报价 + 安全提示

数据全部从外部 CSV 读取；模型用 DeepSeek（环境变量 DEEPSEEK_API_KEY），
未设置 key 时 Text2SQL 走规则兜底，选型报价的解析会提示需要 key。

启动：python app.py  然后在浏览器打开输出里的本地地址。
"""
import csv
import json
import math
import os
import re
import sqlite3
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = HERE  # CSV 与 app.py 同目录

DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"
DEEPSEEK_MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")


def deepseek_chat(messages):
    key = os.environ.get("DEEPSEEK_API_KEY")
    if not key:
        return None
    body = json.dumps({"model": DEEPSEEK_MODEL, "messages": messages, "temperature": 0}).encode("utf-8")
    req = urllib.request.Request(
        DEEPSEEK_URL, data=body, method="POST",
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))["choices"][0]["message"]["content"]


def has_key():
    return bool(os.environ.get("DEEPSEEK_API_KEY"))


def load_csv(name):
    with open(os.path.join(OUT, name), encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


# ---------------------------------------------------------------- 选型报价
WORK_TYPE_CATEGORY = {
    "钢结构搭建": "高空车", "幕墙安装": "高空车", "保温施工": "高空车", "室内安装": "高空车",
    "土方开挖": "挖掘机", "吊装作业": "吊车", "道路施工": "压路机", "混凝土运输": "搅拌车",
    "桩基施工": "旋挖钻", "物料运输": "电动重卡",
}


def load_catalog():
    rows = load_csv("设备参数表.csv")
    for r in rows:
        for k in ("height_m", "ton", "load_kg", "daily_price", "efficiency"):
            r[k] = float(r[k]) if r[k] not in ("", None) else None
    return rows


def estimate_workload(category, model, area, duration, height, load):
    """返回 (工作量, 单台效率)；缺失真实工作量字段的品类用面积做占位估算。"""
    duration = max(1, duration)
    if category == "高空车":
        return area, 100.0  # 有效效率 100 ㎡/天，已含冗余
    if category == "挖掘机":
        return area, (model["efficiency"] or 800)  # area 按土方量占位
    if category == "吊车":
        return max(1.0, math.ceil(area / 500.0)), (model["efficiency"] or 15)  # 缺吊次字段
    if category == "旋挖钻":
        return max(1.0, math.ceil(area / 100.0)), (model["efficiency"] or 120)  # 缺桩长字段
    if category == "搅拌车":
        return area * 0.2, (model["efficiency"] or 240)  # 混凝土量按面积×0.2m³估算
    if category == "电动重卡":
        return max(1.0, math.ceil(area / 1000.0)), (model["efficiency"] or 4)  # 缺运量字段
    if category == "压路机":
        return area, (model["efficiency"] or 800)
    return 0.0, 1.0


def compute_qty(category, model, area, duration, height, load):
    workload, eff = estimate_workload(category, model, area, duration, height, load)
    return max(1, int(math.ceil(workload / (max(1, duration) * eff))))


def parse_inquiry(text):
    prompt = (
        "把用户的工程机械租赁需求抽成JSON，字段：work_type(作业内容)、area(面积㎡,数字)、"
        "duration(工期天,数字)、height(作业高度米,数字,没有填0)、load(载重公斤,数字,没有填0)。"
        "只输出JSON，不要解释。"
    )
    out = deepseek_chat([{"role": "system", "content": prompt}, {"role": "user", "content": text}])
    if not out:
        return None
    m = re.search(r"\{.*\}", out, re.S)
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


def select_equipment(rows, work_type, area, duration, height, load):
    category = WORK_TYPE_CATEGORY.get(work_type)
    if not category:
        return None
    duration = max(1, duration)
    notes = []
    if category == "高空车":
        items = sorted([r for r in rows if r["category"] == "高空车" and r["height_m"]], key=lambda r: r["height_m"])
        model = next((r for r in items if r["height_m"] >= height), items[-1])
        qty = compute_qty(category, model, area, duration, height, load)
        if height >= 10:
            notes.append("高风险需复核")
        if height > 12:
            notes.append("超标准米数需专项评审")
        if load and model["load_kg"] and load > model["load_kg"]:
            notes.append("载重超限需复核")
    elif category == "挖掘机":
        ton = 6 if area < 10000 else (20 if area < 30000 else 37)
        items = sorted([r for r in rows if r["category"] == "挖掘机" and r["ton"]], key=lambda r: r["ton"])
        model = next((r for r in items if r["ton"] >= ton), items[-1])
        qty = compute_qty(category, model, area, duration, height, load)
    elif category == "吊车":
        load_ton = (load or 0) / 1000.0  # 载重从公斤转吨，避免拿 5000kg 去选 100 吨吊车
        items = sorted([r for r in rows if r["category"] == "吊车" and r["ton"] and "汽车吊" in (r.get("spec") or "")], key=lambda r: r["ton"])
        if not items:
            items = sorted([r for r in rows if r["category"] == "吊车" and r["ton"]], key=lambda r: r["ton"])
        model = next((r for r in items if r["ton"] >= load_ton), items[-1])
        qty = compute_qty(category, model, area, duration, height, load)
        notes.append("吊装高风险需复核")
    elif category == "搅拌车":
        model = next((r for r in rows if r["category"] == "搅拌车" and r["model"] == "12方搅拌车"),
                    [r for r in rows if r["category"] == "搅拌车"][0])
        qty = compute_qty(category, model, area, duration, height, load)
    elif category in ("旋挖钻", "电动重卡", "压路机"):
        if category == "压路机":
            ton = 13 if area < 30000 else 22
            items = sorted([r for r in rows if r["category"] == "压路机" and r["ton"]], key=lambda r: r["ton"])
            model = next((r for r in items if r["ton"] >= ton), items[-1])
        else:
            model = [r for r in rows if r["category"] == category][0]
        qty = compute_qty(category, model, area, duration, height, load)
    total = qty * duration * (model["daily_price"] or 0)
    return model, qty, total, notes


def answer_selection(text):
    if not has_key():
        return "（未设置 DEEPSEEK_API_KEY，自然语言解析不可用。请设置环境变量后重启。）"
    d = parse_inquiry(text)
    if not d:
        return "需求解析失败，请换一种说法，例如：\"钢结构搭建，面积15万平米，工期180天，高度15米\"。"
    fields = json.dumps(d, ensure_ascii=False)
    res = select_equipment(load_catalog(), d.get("work_type", ""), float(d.get("area", 0) or 0),
                           int(float(d.get("duration", 0) or 0)), float(d.get("height", 0) or 0),
                           float(d.get("load", 0) or 0) or None)
    if not res:
        return "无法识别作业内容，请确认需求里的工种描述。"
    model, qty, total, notes = res
    return (
        f"解析字段：{fields}\n"
        f"推荐：{model['model']}（{model['spec']}）× {qty} 台\n"
        f"报价（示例）：合计 {total} 元\n"
        f"安全提示：{'；'.join(notes) if notes else '无'}"
    )


# ---------------------------------------------------------------- Text2SQL
SCHEMA_TEXT = (
    "设备表(设备ID, 型号, 品类, 日租金, 状态)\n"
    "订单表(订单ID, 客户, 设备ID, 租赁天数, 金额, 日期)\n"
    "客户表(客户ID, 名称, 信用等级, 地区)"
)


def build_db():
    conn = sqlite3.connect(":memory:")
    cur = conn.cursor()
    cur.execute("CREATE TABLE 设备表 (设备ID INTEGER, 型号 TEXT, 品类 TEXT, 日租金 REAL, 状态 TEXT)")
    cur.execute("CREATE TABLE 订单表 (订单ID INTEGER, 客户 TEXT, 设备ID INTEGER, 租赁天数 INTEGER, 金额 REAL, 日期 TEXT)")
    cur.execute("CREATE TABLE 客户表 (客户ID INTEGER, 名称 TEXT, 信用等级 TEXT, 地区 TEXT)")
    for r in load_csv("设备表.csv"):
        cur.execute("INSERT INTO 设备表 VALUES (?,?,?,?,?)", (int(r["设备ID"]), r["型号"], r["品类"], float(r["日租金"]), r["状态"]))
    for r in load_csv("订单表.csv"):
        cur.execute("INSERT INTO 订单表 VALUES (?,?,?,?,?,?)", (int(r["订单ID"]), r["客户"], int(r["设备ID"]), int(r["租赁天数"]), float(r["金额"]), r["日期"]))
    for r in load_csv("客户表.csv"):
        cur.execute("INSERT INTO 客户表 VALUES (?,?,?,?)", (int(r["客户ID"]), r["名称"], r["信用等级"], r["地区"]))
    return conn


def rule_sql(question):
    if "最贵" in question or "最高租金" in question:
        return "SELECT 型号, 日租金 FROM 设备表 ORDER BY 日租金 DESC LIMIT 1;"
    if "多少台" in question or "设备数" in question:
        return "SELECT COUNT(*) AS 设备数 FROM 设备表;"
    if "总金额" in question or "总收入" in question or "汇总" in question:
        return "SELECT SUM(金额) AS 总金额 FROM 订单表;"
    if "平均" in question:
        return "SELECT AVG(金额) AS 平均金额 FROM 订单表;"
    if "在租" in question:
        return "SELECT 型号, 品类, 日租金 FROM 设备表 WHERE 状态 = '在租';"
    return "SELECT 型号, 品类, 日租金 FROM 设备表;"


def gen_sql(question):
    prompt = (
        "你是SQL专家。根据表结构把用户问题转成一条SQL。只允许SELECT，禁止写操作。"
        "只输出SQL本身，不要解释、不要代码块。\n表结构：\n" + SCHEMA_TEXT
    )
    out = deepseek_chat([{"role": "system", "content": prompt}, {"role": "user", "content": question}])
    if out:
        sql = out.strip().replace("```sql", "").replace("```", "").strip()
        if sql.lower().startswith("select"):
            return sql.rstrip(";") + ";"
    return rule_sql(question)


def safe(sql):
    low = sql.lower().lstrip()
    return low.startswith("select") and not any(k in low for k in ["delete", "update", "drop", "insert", "alter", "truncate"])


def answer_text2sql(question):
    engine = "DeepSeek" if has_key() else "规则模板"
    sql = gen_sql(question)
    if not safe(sql):
        return f"引擎：{engine}\n生成SQL：{sql}\n安全校验：已拦截（仅允许 SELECT）"
    conn = build_db()
    try:
        cur = conn.execute(sql)
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
    except Exception as e:
        return f"引擎：{engine}\n生成SQL：{sql}\n执行失败：{e}"
    finally:
        conn.close()
    data_text = json.dumps({"columns": cols, "rows": rows[:20]}, ensure_ascii=False)
    interp = deepseek_chat([
        {"role": "system", "content": "用简洁中文回答用户问题，不要编造。"},
        {"role": "user", "content": f"问题：{question}\n结果：{data_text}"},
    ])
    if not interp:
        interp = "；".join("，".join(str(c) for c in row) for row in rows) or "无结果"
    return f"引擎：{engine}\n生成SQL：{sql}\n结果解读：{interp}"


# ---------------------------------------------------------------- Gradio UI
import gradio as gr

with gr.Blocks(title="机械星球 AI 工作流") as demo:
    gr.Markdown("# 机械星球 AI 工作流\n两条链路，数据来自外部 CSV，模型走 DeepSeek（未设 key 时 Text2SQL 用规则兜底）。")
    with gr.Tab("Text2SQL 数据分析"):
        q1 = gr.Textbox(label="输入查询问题", placeholder="例如：所有订单的总金额是多少？")
        b1 = gr.Button("运行")
        o1 = gr.Textbox(label="结果", lines=10)
        b1.click(answer_text2sql, inputs=q1, outputs=o1)
    with gr.Tab("智能选型报价"):
        q2 = gr.Textbox(label="输入租赁需求", placeholder="例如：钢结构搭建，面积15万平米，工期180天，作业高度15米")
        b2 = gr.Button("运行")
        o2 = gr.Textbox(label="结果", lines=10)
        b2.click(answer_selection, inputs=q2, outputs=o2)


if __name__ == "__main__":
    demo.launch(server_name="127.0.0.1", server_port=7860)
