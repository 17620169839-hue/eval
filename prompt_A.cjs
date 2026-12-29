const fs = require('fs');
const path = require('path');

module.exports = async ({ vars }) => {
  // 读取设备参数表，转成给模型看的 Markdown 表格
  const raw = fs
    .readFileSync(path.join(__dirname, '设备参数表.csv'), 'utf8')
    .replace(/^\uFEFF/, '');
  const rows = raw.trim().split(/\r?\n/).map((line) => line.split(','));
  const header = rows[0].map((h) => h.trim());
  const idx = (name) => header.indexOf(name);
  const iCat = idx('category'), iModel = idx('model'), iHeight = idx('height_m'),
        iLoad = idx('load_kg'), iDaily = idx('daily_price'), iEff = idx('efficiency'),
        iUnit = idx('efficiency_unit');

  const lines = [
    '| 品类 | 型号 | 作业高度(m) | 额定载重(kg) | 日单价 | 效率 | 效率单位 |',
    '| --- | --- | --- | --- | --- | --- | --- |',
  ];
  for (let r = 1; r < rows.length; r++) {
    const c = rows[r];
    const cell = (i) => (i >= 0 && c[i] ? c[i].trim() : '-');
    lines.push(
      `| ${cell(iCat)} | ${cell(iModel)} | ${cell(iHeight)} | ${cell(iLoad)} | ${cell(iDaily)} | ${cell(iEff)} | ${cell(iUnit)} |`
    );
  }
  const specTable = lines.join('\n');

  const area = Number(vars.area_sqm) || 0;
  const duration = Math.max(1, Number(vars.duration_days) || 1);
  const category = vars.category || '';

  // 让模型只做“选型号 + 安全提示”，台数交给明确公式，避免模型用“通常 1 台”偷懒。
  let workload, workloadUnit, workloadNote;
  if (category === '高空车') {
    workload = area; workloadUnit = '㎡'; workloadNote = '高空车用有效效率 100 ㎡/天';
  } else if (category === '挖掘机') {
    workload = area; workloadUnit = '方'; workloadNote = '面积按土方量占位';
  } else if (category === '吊车') {
    workload = Math.max(1, Math.ceil(area / 500)); workloadUnit = '吊次'; workloadNote = '缺吊次字段，按面积/500估算';
  } else if (category === '旋挖钻') {
    workload = Math.max(1, Math.ceil(area / 100)); workloadUnit = '延米'; workloadNote = '缺桩长字段，按面积/100估算';
  } else if (category === '搅拌车') {
    workload = area * 0.2; workloadUnit = '方'; workloadNote = '混凝土量按面积×0.2m³估算';
  } else if (category === '电动重卡') {
    workload = Math.max(1, Math.ceil(area / 1000)); workloadUnit = '趟'; workloadNote = '缺运量字段，按面积/1000估算';
  } else {
    workload = area; workloadUnit = '㎡'; workloadNote = '';
  }
  const prompt = `你是工程设备选型与报价助手。请严格按下面的规则推理，最终只输出一个 JSON 对象：第一个字符必须是 { ，最后一个字符必须是 } ，不要任何解释文字、Markdown 或代码块。

## 设备参数表（型号、额定载重、日单价、效率只能从这张表取，禁止编造型号）
${specTable}

## 一、选型号
1. 高空车：选「作业高度 >= 需求高度」中米数最小的档；最高 12 米，需求高度 > 10 米时一律选 JCPT1212。
   4米→JCPT0407，6米→JCPT0607，8米→JCPT0807，10米→JCPT1008，12米(含11/12/15米)→JCPT1212
2. 挖掘机：作业面积 < 10000 平方米选 XE60；作业面积 >= 10000 平方米选 XE200。
3. 吊车（吊装作业）：固定选 QY50K。
4. 搅拌车：12方搅拌车；旋挖钻：SR235；电动重卡：31吨纯电重卡。

## 二、算台数（结果必须向上取整）
本单工作量 workload = ${workload} ${workloadUnit}（${workloadNote}）。
台数 = ceil( workload / (工期 × 所选型号“效率”) )，最少 1 台。
- 高空车：不使用表内 120/100 等值，统一按有效效率 100 ㎡/天计算。
- 挖掘机/吊车/搅拌车/旋挖钻/电动重卡：效率取所选型号在参数表里的“效率”列，单位与 workload 对齐。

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
品类：${vars.category}
工作类型：${vars.work_type}
作业面积：${vars.area_sqm} 平方米
工期：${vars.duration_days} 天
作业高度：${vars.height_m} 米
需求载重：${vars.load_kg} 千克`;

  return prompt;
};
