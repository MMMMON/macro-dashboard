'use strict';

window.__LIQUIDITY_RUNTIME_READY__ = true;

const $ = id => document.getElementById(id);
const nf = (value, digits = 2) => Number.isFinite(value) ? new Intl.NumberFormat('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits }).format(value) : '—';
const COLORS = { q: '#315f8a', g: '#24756f', p: '#9d2933', gold: '#a97513', gray: '#776f67', ink: '#25211d' };
const RANGE_DAYS = { '1M': 31, '3M': 93, '6M': 186, '1Y': 366, ALL: Infinity };
const OIS_TERMS = [
  { key: 'ois_1m', label: '1M' }, { key: 'ois_3m', label: '3M' }, { key: 'ois_6m', label: '6M' },
  { key: 'ois_1y', label: '1Y' }, { key: 'ois_2y', label: '2Y' }, { key: 'ois_10y', label: '10Y' },
  { key: 'ois_30y', label: '30Y' },
];
let liquidity; let currentRange = '6M'; const chartViews = [];

function el(tag, className, text) { const node = document.createElement(tag); if (className) node.className = className; if (text !== undefined) node.textContent = text; return node; }
function validSeries(item) { return Array.isArray(item?.data) ? item.data.filter(p => /^\d{4}-\d{2}-\d{2}$/.test(p.time) && Number.isFinite(p.value)) : []; }
function series(key) { return validSeries(liquidity.series[key]); }
function latest(points) { return points.length ? points.at(-1) : null; }
function sameDay(left, right, operation) { const map = new Map(right.map(p => [p.time, p.value])); return left.filter(p => map.has(p.time)).map(p => ({ time: p.time, value: operation(p.value, map.get(p.time)) })); }
function changeByRows(points, rows, multiplier = 1) { return points.slice(rows).map((p, i) => ({ time: p.time, value: (p.value - points[i].value) * multiplier })); }
function sumCommon(items) { if (!items.length || items.some(a => !a.length)) return []; const maps = items.slice(1).map(a => new Map(a.map(p => [p.time, p.value]))); return items[0].filter(p => maps.every(m => m.has(p.time))).map(p => ({ time: p.time, value: p.value + maps.reduce((sum, m) => sum + m.get(p.time), 0) })); }
function meanCommon(items) { const summed = sumCommon(items); return summed.map(p => ({ time: p.time, value: p.value / items.length })); }
function pairedWindowChange(left, right, rows = 20) {
  const rightMap = new Map(right.map(p => [p.time, p.value]));
  const paired = left.filter(p => rightMap.has(p.time)).map(p => ({ time: p.time, left: p.value, right: rightMap.get(p.time) }));
  if (paired.length <= rows) return null;
  const end = paired.at(-1); const start = paired.at(-1 - rows);
  return { start: start.time, end: end.time, left: end.left - start.left, right: end.right - start.right, observations: rows + 1 };
}
function freshness(item) { return !item || item.status === 'unavailable' ? '数据不足' : item.stale ? '数据延迟' : item.status === 'cached' ? '使用缓存' : '已更新'; }
function isFresh(key) { const item = liquidity.series[key]; return Boolean(item && item.status !== 'unavailable' && !item.stale); }
function consecutive(points, predicate) { let count = 0; for (let i = points.length - 1; i >= 0 && predicate(points[i].value); i--) count += 1; return count; }

function prepareDerived() {
  const qTotal = sameDay(series('reserves'), series('on_rrp'), (a, b) => a + b);
  const q4w = changeByRows(qTotal, 4);
  const qAccel = changeByRows(q4w, 1);
  const tgaChange = changeByRows(series('tga'), 1);
  const spread = sameDay(series('sofr'), series('iorb'), (a, b) => (a - b) * 100);
  const tips20 = changeByRows(series('tips_10y'), 20);
  const directOisKeys = ['ois_3m', 'ois_6m', 'ois_1y', 'ois_2y'];
  const termSofrKeys = ['term_sofr_1m', 'term_sofr_3m', 'term_sofr_6m', 'term_sofr_1y'];
  const oisShortCenter = meanCommon(directOisKeys.map(series));
  const termSofrCenter = meanCommon(termSofrKeys.map(series));
  const directLayer = directOisKeys.every(isFresh) ? pairedWindowChange(oisShortCenter, series('tips_10y'), 20) : null;
  const termLayer = termSofrKeys.every(isFresh) ? pairedWindowChange(termSofrCenter, series('tips_10y'), 20) : null;
  const firstLayer = directLayer || termLayer;
  const firstLayerSource = directLayer ? 'direct-ois' : termLayer ? 'term-sofr' : null;
  const oisSlopeShort = sameDay(series('ois_1y'), series('ois_1m'), (a, b) => (a - b) * 100);
  const oisSlopeMid = sameDay(series('ois_10y'), series('ois_1y'), (a, b) => (a - b) * 100);
  const oisSlopeLong = sameDay(series('ois_30y'), series('ois_10y'), (a, b) => (a - b) * 100);
  const curve2s10s = sameDay(series('dgs10'), series('dgs2'), (a, b) => (a - b) * 100);
  const curve5s30s = sameDay(series('dgs30'), series('dgs5'), (a, b) => (a - b) * 100);
  const assets = series('fed_assets');
  const qtActual = assets.slice(4).map((p, i) => ({ time: p.time, value: Math.max(0, assets[i].value - p.value) }));
  const rrpBuffer = sameDay(series('on_rrp'), qtActual, (rrp, qt) => rrp - qt);
  const repo = liquidity.repo_series || {};
  const repoTotal = sumCommon(['repo_dvp_total', 'repo_gcf_total', 'repo_tri_total'].map(k => validSeries(repo[k])));
  return { qTotal, q4w, qAccel, tgaChange, spread, tips20, oisShortCenter, termSofrCenter, firstLayer, firstLayerSource, oisSlopeShort, oisSlopeMid, oisSlopeLong, curve2s10s, curve5s30s, qtActual, rrpBuffer, repoTotal };
}

function inferState(d) {
  const q = latest(d.q4w);
  const qState = !q ? 'unknown' : q.value > .02 ? 'loose' : q.value < -.02 ? 'tight' : 'flat';
  const spreadNow = latest(d.spread); const spreadDays = consecutive(d.spread, value => value > 0);
  const srfNow = latest(series('srf'));
  const repoWindow = d.repoTotal.slice(-21); const repoBase = repoWindow.length > 1 ? repoWindow.slice(0, -1).reduce((sum, p) => sum + p.value, 0) / (repoWindow.length - 1) : null;
  const repoSignal = Number.isFinite(repoBase) && d.repoTotal.at(-1).value > repoBase * 1.1;
  const gState = !spreadNow ? 'unknown' : spreadDays >= 3 && ((srfNow?.value || 0) > 0 || repoSignal) ? 'tight' : spreadNow.value <= 0 && !(srfNow?.value > 0) ? 'clear' : 'watch';
  const ois = series('ois_1y1y'); const oisNow = latest(ois); const tips = latest(d.tips20); let ois20 = null;
  let pState = 'unknown';
  if (ois.length > 20 && tips) { ois20 = ois.at(-1).value - ois.at(-21).value; pState = ois20 > .05 && tips.value > .05 ? 'tight' : ois20 < -.05 && tips.value < -.05 ? 'loose' : 'split'; }
  return { q: qState, g: gState, p: pState, qPoint: q, spread: spreadNow, spreadDays, srf: srfNow, repoSignal, tips, oisNow, ois20, oisCount: ois.length };
}

function statusLabel(state) { return ({ loose: '已观察到扩张', tight: '已观察到收紧', flat: '尚未观察到方向', clear: '尚未观察到管道压力', watch: '证据待确认', split: '短长端分歧', unknown: '数据不足' })[state] || '待确认'; }
function statusClass(state) { return ['loose', 'clear'].includes(state) ? 'positive' : state === 'tight' ? 'negative' : state === 'unknown' ? 'pending' : 'watch'; }

const SCENARIOS = [
  { code: '①', name: '全面转松', p: 'down', q: 'up', g: 'better', meaning: '价格、数量、融资传导同时改善', plain: '钱更便宜、缓冲更多、也更容易拿到', mistake: '金融条件改善，不等于企业盈利已经改善' },
  { code: '②', name: '放水但传导不畅', p: 'down', q: 'up', g: 'worse', meaning: '总量支持增加，但融资渠道仍有堵点', plain: '水便宜了，也加水了，但有些管道堵着', mistake: '看到扩表或降息，就认为所有资产都受益' },
  { code: '③', name: '降价减量，但尚顺畅', p: 'down', q: 'down', g: 'better', meaning: '资金价格下降，数量缓冲减少，但尚未明显妨碍融资', plain: '水少了一些，不过更便宜、输送也正常', mistake: '仅凭 Q 减少就判断流动性危机' },
  { code: '④', name: '降价也难缓解缺钱', p: 'down', q: 'down', g: 'worse', meaning: '利率下降与数量、分配压力并存；也可能是政策正在应对压力', plain: '借钱标价降了，但可用缓冲更少、借起来更难', mistake: '把降息直接理解为风险解除' },
  { code: '⑤', name: '钱多但贵，管道顺畅', p: 'up', q: 'up', g: 'better', meaning: '数量缓冲增加，但利率条件趋紧', plain: '不缺水、送得到，只是用水更贵', mistake: '把“有流动性”误当成“估值没有压力”' },
  { code: '⑥', name: '钱多但贵，且分配不畅', p: 'up', q: 'up', g: 'worse', meaning: '总量增加未能消除融资摩擦，利率又形成额外压力', plain: '池子变大，但水贵，部分地方仍缺水', mistake: '看到 Q 增加就忽略局部融资困难' },
  { code: '⑦', name: '价量收紧，但运行正常', p: 'up', q: 'down', g: 'better', meaning: '利率更高、数量缓冲更少，但市场传导仍正常', plain: '水贵了、少了，但管道仍通畅', mistake: '把金融条件收紧直接等同于市场失灵' },
  { code: '⑧', name: '多重压力叠加', p: 'up', q: 'down', g: 'worse', meaning: '成本、缓冲和融资可得性同时承压', plain: '水更贵、更少，也更难拿到', mistake: '只当成估值调整，忽略再融资与杠杆压力' },
];

function scenarioSignals(state) {
  return {
    p: state.p === 'loose' ? 'down' : state.p === 'tight' ? 'up' : null,
    q: state.q === 'loose' ? 'up' : state.q === 'tight' ? 'down' : null,
    g: state.g === 'clear' ? 'better' : state.g === 'tight' ? 'worse' : null,
  };
}

function renderScenarioMatrix(state) {
  const signals = scenarioSignals(state); const known = Object.values(signals).filter(Boolean).length;
  const ranked = SCENARIOS.map(item => { const dimensions = ['p', 'q', 'g']; const matches = dimensions.filter(key => signals[key] && signals[key] === item[key]).length; const conflicts = dimensions.filter(key => signals[key] && signals[key] !== item[key]).length; return { item, matches, conflicts }; });
  let candidates = ranked.filter(row => row.conflicts === 0 && row.matches === known);
  if (!candidates.length) { const best = Math.max(...ranked.map(row => row.matches - row.conflicts)); candidates = ranked.filter(row => row.matches - row.conflicts === best); }
  const exact = known === 3 && candidates.length === 1; const candidateCodes = new Set(candidates.map(row => row.item.code));
  const verdict = $('scenario-verdict'); verdict.replaceChildren(); verdict.className = `scenario-verdict ${exact ? 'exact' : 'partial'}`;
  verdict.append(el('small', '', exact ? '当前可能情景' : known ? '当前候选情景' : '暂不归类'), el('strong', '', exact ? `${candidates[0].item.code} ${candidates[0].item.name}` : known ? candidates.map(row => `${row.item.code} ${row.item.name}`).join(' ／ ') : '关键数据不足'), el('span', '', exact ? '三项信号已形成唯一组合' : `已确认 ${known}/3 项；其余维度等待确认`));

  const signalRoot = $('scenario-signals'); signalRoot.replaceChildren();
  const signalRows = [
    ['P', signals.p === 'down' ? '↓ 价格下降' : signals.p === 'up' ? '↑ 价格上升' : '↔ 尚未形成单向', state.ois20 === null ? '1Y1Y 路径观察不足' : `1Y1Y 20日 ${state.ois20 >= 0 ? '+' : ''}${nf(state.ois20, 3)} pct；实际利率 ${state.tips ? `${state.tips.value >= 0 ? '+' : ''}${nf(state.tips.value, 3)} pct` : '不足'}`],
    ['Q', signals.q === 'up' ? '↑ 水量增加' : signals.q === 'down' ? '↓ 水量减少' : '↔ 变化未过阈值', state.qPoint ? `四周净变化 ${state.qPoint.value >= 0 ? '+' : ''}${nf(state.qPoint.value, 3)} T` : '共同日期不足'],
    ['g', signals.g === 'better' ? '改善 · 管道顺畅' : signals.g === 'worse' ? '恶化 · 压力已确认' : '观察 · 证据未闭合', state.spread ? `SOFR−IORB ${nf(state.spread.value, 1)} bp；连续正值 ${state.spreadDays} 个观测` : '同日数据不足'],
  ];
  signalRows.forEach(([key, label, detail]) => { const signal = signals[key.toLowerCase()]; const card = el('article', `scenario-signal ${key.toLowerCase()} ${signal ? 'decided' : 'undecided'}`); card.append(el('b', '', key), el('strong', '', label), el('span', '', detail)); signalRoot.append(card); });

  const body = $('scenario-table-body'); body.replaceChildren();
  SCENARIOS.forEach(item => { const highlighted = candidateCodes.has(item.code); const row = el('tr', exact && highlighted ? 'is-current' : highlighted ? 'is-candidate' : ''); const title = el('th'); title.scope = 'row'; title.append(el('span', 'scenario-code', item.code), el('strong', '', item.name)); if (highlighted) title.append(el('em', 'scenario-match', exact ? '当前' : '候选')); row.append(title, el('td', 'scenario-direction', item.p === 'up' ? '↑' : '↓'), el('td', 'scenario-direction', item.q === 'up' ? '↑' : '↓'), el('td', 'scenario-pipe', item.g === 'better' ? '改善' : '恶化'), el('td', '', item.meaning), el('td', '', item.plain), el('td', 'scenario-mistake', item.mistake)); body.append(row); });
}

function renderEvidence(d, state) {
  const specs = [
    { key: 'p', icon: '♨', title: 'P · 钱的价格', status: state.oisNow && state.p === 'unknown' ? '已有读数，方向待确认' : null, note: state.oisNow ? `1Y1Y SOFR 远期代理 ${nf(state.oisNow.value, 3)}%（${state.oisNow.time}）；目前累计 ${state.oisCount} 个观测。` : '短端预期路径缺失，长端不能替代整条曲线。', next: state.oisNow && state.p === 'unknown' ? '下一步：累计至少 20 个交易日后，再与 10Y 实际利率判断方向。' : '下一步：OIS 路径与 10Y 实际利率同向确认。' },
    { key: 'q', icon: '◆', title: 'Q · 钱的数量', note: state.qPoint ? `准备金＋ON RRP 四周净变化 ${nf(state.qPoint.value, 3)} T。` : '共同日期不足，暂不计算合计变化。', next: '下一步：看二阶变化和 ON RRP 缓冲。' },
    { key: 'g', icon: '⌁', title: 'g · 资金管道', note: state.spread ? `SOFR−IORB ${nf(state.spread.value, 1)} bp；连续正值 ${state.spreadDays} 个观测。` : '同日 SOFR 与 IORB 数据不足。', next: '下一步：必须由工具响应或 Repo 量价扩散确认。' },
  ];
  const root = $('evidence-summary'); root.replaceChildren();
  specs.forEach(spec => { const card = el('article', `evidence-card ${statusClass(state[spec.key])}`); card.append(el('span', 'factor-icon', spec.icon), el('h3', '', spec.title), el('strong', 'evidence-status', spec.status || statusLabel(state[spec.key])), el('p', '', spec.note), el('small', '', spec.next)); root.append(card); });
}

const PANELS = [
  { section: 'q', icon: '◆', title: 'Q · 钱的数量', intro: '先看水位，再看边际；Q 的变化二阶比静态水平更重要。', panels: [
    { id: 'q-level', title: '准备金、ON RRP 与有效流动性代理', unit: '万亿美元', lines: d => [{ name: '准备金', data: series('reserves'), color: '#315f8a' }, { name: 'ON RRP', data: series('on_rrp'), color: '#85a9c7' }, { name: '合计', data: d.qTotal, color: '#19252e', width: 3 }], what: '准备金是银行体系水位，ON RRP 是非银蓄水池；两者合计是本页的有效市场流动性代理。', how: '合计持续下降表示水量收缩；ON RRP 接近耗尽后，同样的抽水更直接消耗准备金。', mistake: '合计不是 M2，也不是社融；TGA 已通过负债端影响准备金，不能从合计里再扣一次。' },
    { id: 'q-corridor', title: '联储操作利率走廊', unit: '%', band: { upper: 'discount_rate', lower: 'on_rrp_rate', color: 'rgba(49,95,138,.14)' }, lines: () => [{ name: 'ON RRP 利率', data: series('on_rrp_rate'), color: '#24756f', width: 2, steps: true }, { name: 'IORB', data: series('iorb'), color: '#315f8a', width: 3, steps: true }, { name: 'SOFR', data: series('sofr'), color: '#a97513', width: 3 }, { name: '贴现率（主要信贷）', data: series('discount_rate'), color: '#9d2933', width: 2, steps: true }], what: '三项管理利率连接不同交易对手，SOFR 则是市场实际成交形成的担保隔夜融资利率。ON RRP 面向货币基金、GSE 与其他合格对手方，IORB 直接作用于银行准备金，贴现窗口主要信贷利率是银行向联储借款的后备价格。', how: '蓝色阴影覆盖 ON RRP 利率到贴现窗口主要信贷利率之间的操作走廊；IORB 是银行体系的基准回报，金色 SOFR 显示市场融资价格实际落在走廊的什么位置。三项管理利率同步移动代表政策利率中枢变化，SOFR 相对 IORB 的偏离用于观察市场压力。', mistake: '利率走廊不是 Q 的数量加总；SOFR 高于 IORB 一天不能单独确认融资压力。贴现率是后备工具价格，不是每笔市场融资的硬天花板；ON RRP 利率也不能替代 ON RRP 余额。' },
    { id: 'q-momentum', title: '四周净变化与变化的变化', unit: '万亿美元', lines: d => [{ name: '四周净变化', data: d.q4w, color: '#315f8a', width: 3 }, { name: '二阶变化', data: d.qAccel, color: '#a97513' }], what: '四周净变化看抽水或灌水；二阶变化看抽水是否正在加速。', how: '净变化为负且二阶继续为负，收缩在加速；二阶转正只代表压力缓和。', mistake: '水平仍高但下降速度放缓，不等于已经重新宽松。' },
    { id: 'q-tga', title: 'TGA 财政吞吐', unit: '万亿美元', lines: d => [{ name: 'TGA 余额', data: series('tga'), color: '#315f8a', width: 3 }, { name: '周变化', data: d.tgaChange, color: '#a97513', scale: 'left' }], what: 'TGA 是美国财政部在联储的账户。本页使用 H.4.1 周三余额。', how: 'TGA 上升通常从市场吸走资金，下降通常向市场释放资金；应和发债结构一起看。', mistake: 'TGA 单周变化有强烈日历性，不能单独定义趋势。' },
    { id: 'q-buffer', title: 'ON RRP 缓冲与实际缩表代理', unit: '万亿美元', zero: true, lines: d => [{ name: 'ON RRP', data: series('on_rrp'), color: '#315f8a', width: 3 }, { name: 'Fed 总资产四周实际下降', data: d.qtActual, color: '#9d2933' }, { name: '海绵差值：ON RRP − 四周实际下降', data: d.rrpBuffer, color: '#24756f', width: 3 }], what: '用 Fed 总资产四周实际下降观察真实抽水节奏；再用 ON RRP 减去该抽水量，直接衡量海绵还剩多少。', how: '海绵差值为正，表示 ON RRP 仍覆盖近期四周实际抽水；等于或低于零，表示按这个代理口径缓冲已不足，新增缩表更可能直接落在准备金。', mistake: '这是实际缩表代理，不是计划 QT 上限；QT 停止或总资产受其他科目扰动时，差值不能机械解释。' },
  ]},
  { section: 'g', icon: '⌁', title: 'g · 资金管道', intro: '水量够不代表不缺氧。g 是阈值变量，要看价格、工具和非银渠道是否扩散。', panels: [
    { id: 'g-spread', title: 'SOFR − IORB', unit: '基点', zero: true, lines: d => [{ name: 'SOFR−IORB', data: d.spread, color: '#24756f', width: 3 }], what: '担保隔夜融资利率与银行准备金利率之差，反映回购融资相对准备金价格的压力。', how: '持续高于零值得关注，还要结合 Fed 回购投放和 Repo 量价确认。', mistake: '季末、缴税或发债缴款附近的一次跳升，不足以认定结构性恶化。' },
    { id: 'g-srf', title: 'Fed 回购投放（SRF 工具响应代理）', unit: '万亿美元', lines: () => [{ name: '回购投放余额', data: series('srf'), color: '#24756f', width: 3 }], what: 'FRED 的临时回购余额用于观察 Fed 是否向市场提供担保融资，作为 SRF 工具响应代理。', how: '从零星转为连续动用，才构成管道压力升级的证据。', mistake: '工具没有动用不能单独证明没有压力；本序列也不把 SRF 设定利率误当使用量。' },
    { id: 'g-repo', title: 'Repo 成交量与资金价格', unit: '量：万亿美元 / 价：%', lines: d => [{ name: 'Repo 总成交量', data: d.repoTotal, color: '#24756f', width: 3 }, { name: 'SOFR', data: series('sofr'), color: '#9d2933', scale: 'left' }], what: 'OFR 三类 Repo 成交量与 SOFR 上下对齐，观察资金量和融资价格是否共同变化。', how: '价格上行同时伴随结构或成交异常，比单看价格更接近扩散证据。', mistake: '成交量上升可能只是正常融资需求，不等于缺钱。' },
  ]},
  { section: 'p', icon: '♨', title: 'P · 钱的价格', intro: '短端看水平与预期路径，长端看实际利率和期限溢价的变化。', panels: [
    { id: 'p-ois', title: '美国 OIS 历史期限曲线 · MacroMicro', unit: '%', lines: d => [
      { name: '1M', data: series('ois_1m'), color: '#8d281f' }, { name: '3M', data: series('ois_3m'), color: '#b45b31' },
      { name: '6M', data: series('ois_6m'), color: '#c48a24' }, { name: '1Y', data: series('ois_1y'), color: '#24756f', width: 3 },
      { name: '2Y', data: series('ois_2y'), color: '#315f8a', width: 3 }, { name: '10Y', data: series('ois_10y'), color: '#65508f' },
      { name: '30Y', data: series('ois_30y'), color: '#776f67' }, { name: '短端路径中枢', data: d.oisShortCenter, color: '#19252e', width: 4 }],
      what: '隔夜指数掉期的固定端利率，按 1M、3M、6M、1Y、2Y、10Y、30Y 分列，反映市场对未来隔夜利率及期限补偿的定价。',
      reference: { label: 'MacroMicro · 美国隔夜指数掉期原图', url: 'https://sc.macromicro.me/charts/115044/us-overnight-indexed-swaps' },
      how: '短端路径中枢取 3M、6M、1Y、2Y 在共同观测日的等权平均。第一层要求它与 10Y 实际利率在同一个 20 个交易日窗口内同时上移，形成 2 项独立确认。',
      mistake: '这些是即期起息期限，并不等于 1Y1Y 远期 OIS；曲线倒挂或变陡也不能单独证明流动性宽松或紧张。' },
    { id: 'p-ois-steep', title: 'OIS 陡峭度（期限价差）', unit: '基点', zero: true, zeroWidth: 2, lines: d => [
      { name: '1Y−1M 短端', data: d.oisSlopeShort, color: '#9d2933', width: 3 },
      { name: '10Y−1Y 中段', data: d.oisSlopeMid, color: '#65508f', width: 2 },
      { name: '30Y−10Y 长端', data: d.oisSlopeLong, color: '#a97513', width: 2 }],
      what: '上图七条 OIS 曲线压成三段斜率，单位基点：短端 1Y−1M、中段 10Y−1Y、长端 30Y−10Y。水平告诉你钱现在多贵，斜率告诉你市场押它接下来更贵还是更便宜。',
      how: '只看短端线的正负：为正 = 市场在押加息或高位更久，分母还要涨；为负 = 市场在押降息，分母见顶回落；变号就是路径预期转向。中段为负，说明高利率被当作阶段性的；长端主要读期限溢价与财政压力，是慢变量。',
      mistake: '中段和长端不能按加息/降息读；价差是市场定价不是承诺，单日跳动也不等于转向，要看它是否持续穿过零线。' },
    { id: 'p-kalshi-fed', title: 'Kalshi 美联储会议概率', unit: '%（归一化）', lines: () => kalshiHistoryLines(),
      what: 'Kalshi 预测市场 KXFEDDECISION 合约：每次 FOMC 会议五档互斥结果（降息 >25bp／降息 25bp／维持／加息 25bp／加息 >25bp），按美联储公布结果结算。上方横条是下两次会议当前概率，下方曲线是下次会议各档概率的日频走势。',
      reference: { label: 'Kalshi 合约条款（结算定义）', url: 'https://assets.kalshi.com/contract_terms/FEDDECISION.pdf' },
      how: '先看最高档和第二档的差距，再看曲线斜率：概率快速迁移说明预期在重定价；与上方 OIS 短端（1M）方向对照，两边同向才算分母预期确认，分叉时先查流动性和结算定义。',
      mistake: '价格含交易费用与风险溢价，归一化概率不等于真实概率；低流动性档位（价差宽或 24h 量薄）已标注，其读数噪声大。会议取消时按合约条款「维持」结算。' },
    { id: 'p-term-sofr', title: 'CME Term SOFR · 短端路径代理', unit: '%', lines: d => [
      { name: '1M Term SOFR', data: series('term_sofr_1m'), color: '#8d281f' },
      { name: '3M Term SOFR', data: series('term_sofr_3m'), color: '#b45b31' },
      { name: '6M Term SOFR', data: series('term_sofr_6m'), color: '#c48a24' },
      { name: '12M Term SOFR', data: series('term_sofr_1y'), color: '#315f8a', width: 3 },
      { name: '代理路径中枢', data: d.termSofrCenter, color: '#19252e', width: 4 }],
      what: 'CME 官方前瞻性 Term SOFR，提供 1M、3M、6M、12M 日度历史。直接 OIS 历史不足时，本页用四个期限的共同日期等权平均作为短端路径代理。',
      how: '代理中枢与 10Y 实际利率在同一个 20 个交易日窗口内都上移，才形成第一层的代理 2/2 确认；直接 OIS 数据充分且新鲜时会自动优先使用直接 OIS。',
      mistake: 'Term SOFR 由 SOFR 衍生品隐含预期生成，不是场外 OIS 平价掉期报价，也不能替代 2Y 以上的 OIS 曲线。' },
    { id: 'p-short', title: '短端利率与预期路径', unit: '%', lines: () => [{ name: 'IORB', data: series('iorb'), color: '#776f67' }, { name: 'SOFR', data: series('sofr'), color: '#9d2933', width: 3 }, { name: '1Y1Y SR3 代理', data: series('ois_1y1y'), color: '#315f8a' }], what: 'IORB 和 SOFR 是已实现短端；1Y1Y SR3 代理用于读取未来第 13—24 个月的预期中枢。', how: '预期路径与长端实际利率同向，P 的方向才更强。缺失时图表明确留空。', mistake: '降息动作或一天的期货跳动，不等于 P 已经转松。' },
    { id: 'p-real', title: '10Y 实际利率与 20 日变化', unit: '% / pct', lines: d => [{ name: '10Y 实际利率', data: series('tips_10y'), color: '#9d2933', width: 3 }, { name: '20 日变化', data: d.tips20, color: '#a97513', scale: 'left' }], what: '10Y TIPS 是长端实际贴现率；20 个交易日变化显示边际方向。', how: '水平决定约束底线，变化率决定边际压力。', mistake: '名义 10Y、CPI 或短端降息次数都不能替代实际利率。' },
    { id: 'p-curve', title: '收益率曲线、斜率与 10Y ACM 参考', unit: '% / bp', lines: d => [{ name: '2Y', data: series('dgs2'), color: '#9d2933' }, { name: '5Y', data: series('dgs5'), color: '#c26b70' }, { name: '10Y', data: series('dgs10'), color: '#315f8a', width: 3 }, { name: '30Y', data: series('dgs30'), color: '#19252e' }, { name: '2s10s', data: d.curve2s10s, color: '#24756f', scale: 'left' }, { name: '5s30s', data: d.curve5s30s, color: '#72a9a4', scale: 'left' }, { name: '10Y ACM 期限溢价', data: series('acm_10y'), color: '#a97513' }], what: '四个期限描述整条曲线；斜率用基点表示。10Y ACM 是模型估算的期限溢价参考。', how: '熊陡且期限溢价同步上升，才提示长端可能从增长定价切向财政供给定价。', mistake: '10Y ACM 不能冒充 30Y 期限溢价；财政主导仍需人工结合供给与通胀确认。' },
  ]},
];

const KALSHI_COLORS = { C26: '#24756f', C25: '#53a8a0', H0: '#776f67', H25: '#9d2933', H26: '#5c1a20' };
function kalshiData() { return liquidity?.kalshi_fed || null; }
function kalshiHistoryLines() {
  const meeting = kalshiData()?.meetings?.[0];
  if (!meeting?.history) return [];
  return meeting.buckets.map(bucket => ({
    name: bucket.label,
    data: validSeries({ data: meeting.history[bucket.key] || [] }),
    color: KALSHI_COLORS[bucket.key] || '#64748b',
    width: bucket.key === 'H25' || bucket.key === 'H0' ? 3 : 2,
  })).filter(line => line.data.length);
}
function kalshiWeekday(dateText) {
  return ['周日', '周一', '周二', '周三', '周四', '周五', '周六'][new Date(`${dateText}T12:00:00Z`).getUTCDay()];
}
function renderKalshiBars(visual) {
  const kalshi = kalshiData();
  const wrap = el('section', 'kalshi-fed');
  if (!kalshi || kalshi.status === 'unavailable' || !kalshi.meetings?.length) {
    wrap.append(el('p', 'ois-history-status', `Kalshi 数据未接通${kalshi?.message ? `：${kalshi.message}` : ''}`));
    visual.insertBefore(wrap, visual.querySelector('.explain-plot'));
    return;
  }
  const fetched = kalshi.fetched_at ? new Date(kalshi.fetched_at) : null;
  const ageHours = fetched ? (Date.now() - fetched.getTime()) / 3600000 : Infinity;
  const stale = kalshi.status === 'cached' || ageHours > 48;
  const status = el('p', `kalshi-status${stale ? ' is-stale' : ''}`);
  status.setAttribute('role', 'status');
  status.textContent = `${stale ? '⚠ 数据过期/沿用上期 · ' : ''}Kalshi KXFEDDECISION · 抓取 ${fetched ? fetched.toLocaleString('zh-CN', { timeZone: 'Europe/Berlin', hour12: false }) : '未知'} 柏林时间 · 结算源：美联储公布结果${kalshi.message ? ` · ${kalshi.message}` : ''}`;
  wrap.append(status);
  kalshi.meetings.forEach((meeting, index) => {
    const block = el('div', 'kalshi-meeting');
    block.append(el('h4', 'kalshi-meeting-title', `${index === 0 ? '下次会议' : '再下次会议'} · ${meeting.meeting_date}（${kalshiWeekday(meeting.meeting_date)}）· 五档 mid 合计 ${nf(meeting.mid_sum, 3)}`));
    meeting.buckets.forEach(bucket => {
      const row = el('div', 'kalshi-row');
      const barWrap = el('div', 'kalshi-bar-wrap');
      const bar = el('div', 'kalshi-bar');
      bar.style.width = `${Math.max(bucket.prob, 0.4)}%`;
      bar.style.background = KALSHI_COLORS[bucket.key] || '#64748b';
      barWrap.append(bar);
      row.append(
        el('span', 'kalshi-label', bucket.label),
        barWrap,
        el('strong', 'kalshi-prob', `${nf(bucket.prob, 1)}%`),
        el('span', 'kalshi-meta', `mid ${nf(bucket.mid, 3)} · 价差 ${nf(bucket.spread_cents, 0)}¢ · 24h量 ${nf(bucket.volume_24h, 0)} · 未平仓 ${nf(bucket.open_interest, 0)}${bucket.low_liquidity ? ' · 低流动性' : ''}`),
      );
      block.append(row);
    });
    wrap.append(block);
  });
  const historyDays = kalshi.meetings[0]?.history?.H25?.length || 0;
  wrap.append(el('p', 'kalshi-note', `口径：prob = 各档 Yes 买卖中值 mid ÷ 五档 mid 合计（归一化到 100%）；价格含费用与风险溢价，不等于真实概率。下方曲线为下次会议各档归一化概率日频走势（Kalshi 日线 bid/ask 收盘中值，${historyDays} 个共同观测日，缺日不补值）。`));
  visual.insertBefore(wrap, visual.querySelector('.explain-plot'));
}

function createChart(container, panel, d) {
  if (!window.LightweightCharts) {
    container.append(el('p', 'ois-history-status', '图表组件暂时无法加载；数据、图例和读图说明仍可查看。'));
    return { chart: null, created: [], panel, container };
  }
  if (panel.id === 'p-ois') {
    const data = panel.lines(d).flatMap(line => line.data);
    const dates = [...new Set(data.map(point => point.time))].sort();
    const note = el('p', 'ois-history-status');
    note.setAttribute('role', 'status');
    note.textContent = dates.length < 2
      ? `历史数据未接通 · ${dates.length ? `目前只有 ${dates[0]} 单日快照` : '暂无有效观测'}，无法形成历史曲线。`
      : `历史覆盖 ${dates[0]} — ${dates.at(-1)} · ${dates.length} 个观测日 · 缺失日期不补值`;
    container.before(note);
  }
  const chart = LightweightCharts.createChart(container, { autoSize: true, layout: { background: { type: 'solid', color: '#fffefb' }, textColor: '#6f6a63', fontSize: 11, attributionLogo: true }, grid: { vertLines: { color: '#eee9df' }, horzLines: { color: '#e7e0d5', style: 2 } }, rightPriceScale: { borderVisible: false }, leftPriceScale: { visible: true, borderVisible: false }, timeScale: { borderVisible: false, rightOffset: 1 }, crosshair: { vertLine: { color: '#aaa096' }, horzLine: { color: '#aaa096' } }, handleScroll: { vertTouchDrag: false }, localization: { locale: 'zh-CN' } });
  const lines = panel.lines(d); const created = [];
  if (panel.band) {
    const upperData = series(panel.band.upper); const lowerData = series(panel.band.lower);
    const upper = chart.addSeries(LightweightCharts.AreaSeries, { lineVisible: false, lineType: LightweightCharts.LineType.WithSteps, topColor: panel.band.color, bottomColor: panel.band.color, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false });
    const mask = chart.addSeries(LightweightCharts.AreaSeries, { lineVisible: false, lineType: LightweightCharts.LineType.WithSteps, topColor: '#fffefb', bottomColor: '#fffefb', priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false });
    upper.setData(upperData); mask.setData(lowerData); created.push({ line: upper, spec: { name: '操作走廊上沿', data: upperData } }, { line: mask, spec: { name: '操作走廊下沿', data: lowerData } });
  }
  lines.forEach((spec, index) => { const line = chart.addSeries(LightweightCharts.LineSeries, { color: spec.color, lineWidth: spec.width || 2, lineType: spec.steps ? LightweightCharts.LineType.WithSteps : LightweightCharts.LineType.Simple, priceScaleId: spec.scale || 'right', priceLineVisible: false, lastValueVisible: true, crosshairMarkerRadius: 3, title: spec.name }); line.setData(spec.data); if (panel.zero && index === 0) line.createPriceLine({ price: 0, color: '#9d2933', lineWidth: panel.zeroWidth || 1, lineStyle: 2, axisLabelVisible: true, title: '零线' }); created.push({ line, spec }); });
  const view = { chart, created, panel, container };
  if (window.ChartAnnotations && created.length) {
    const byId = id => created.find((entry, index) => `${panel.id}-${index}` === id);
    const offset = () => ({ x: 0, y: 0, width: container.clientWidth, height: container.clientHeight });
    view.annotations = window.ChartAnnotations.registerChart({
      id: `liquidity-${panel.id}`,
      root: container,
      adapter: {
        getPlotRect: offset,
        getSeries: () => created.map((entry, index) => ({ id: `${panel.id}-${index}`, label: entry.spec.name, axisId: entry.spec.scale || 'right', color: entry.spec.color || '#64748b' })),
        getPoints: id => byId(id)?.spec.data || [],
        screenToData: (point, id) => { const entry = byId(id), time = chart.timeScale().coordinateToTime(point.x), value = entry?.line.coordinateToPrice(point.y); return entry && time != null && Number.isFinite(value) ? { time, value } : null; },
        dataToScreen: (anchor, id) => { const entry = byId(id), x = chart.timeScale().timeToCoordinate(anchor.time), y = entry?.line.priceToCoordinate(anchor.value); return entry && x != null && y != null ? { x, y } : null; },
        subscribeGeometryChange: callback => { chart.timeScale().subscribeVisibleLogicalRangeChange(callback); return () => chart.timeScale().unsubscribeVisibleLogicalRangeChange(callback); },
      },
    });
  }
  return view;
}

function oisCurveSnapshots() {
  const maps = OIS_TERMS.map(term => new Map(series(term.key).map(point => [point.time, point.value])));
  if (maps.some(map => !map.size)) return [];
  const commonDates = [...maps[0].keys()].filter(date => maps.slice(1).every(map => map.has(date))).sort();
  if (!commonDates.length) return [];
  const latestDate = commonDates.at(-1);
  const latestTime = Date.parse(`${latestDate}T00:00:00Z`);
  const definitions = [
    { label: '最新', offset: 0, color: '#9d2933' },
    { label: '一周前', offset: 7, color: '#315f8a' },
    { label: '一个月前', offset: 30, color: '#a97513' },
  ];
  return definitions.map(definition => {
    const target = latestTime - definition.offset * 86400000;
    const date = [...commonDates].reverse().find(item => Date.parse(`${item}T00:00:00Z`) <= target);
    return date ? { ...definition, date, values: maps.map(map => map.get(date)) } : null;
  }).filter(Boolean);
}

function renderOisTermStructures(container) {
  const snapshots = oisCurveSnapshots();
  const section = el('section', 'ois-term-structures');
  const heading = el('div', 'ois-term-heading');
  heading.append(el('div', '', '期限结构截面'), el('span', '', '横坐标：期限 · 纵坐标：OIS（%）· 三期共用尺度'));
  section.append(heading);
  if (!snapshots.length) {
    section.append(el('p', 'ois-history-status', '共同观测日不足，暂时无法生成期限结构截面。'));
    container.append(section);
    return;
  }
  const allValues = snapshots.flatMap(item => item.values);
  const rawMin = Math.min(...allValues); const rawMax = Math.max(...allValues);
  const padding = Math.max((rawMax - rawMin) * .14, .05);
  const yMin = rawMin - padding; const yMax = rawMax + padding;
  const card = el('article', 'ois-term-card');
  const legend = el('div', 'ois-term-legend');
  snapshots.forEach(snapshot => {
    const item = el('span'); item.style.setProperty('--series-color', snapshot.color);
    item.append(el('strong', '', snapshot.label), el('small', '', snapshot.date)); legend.append(item);
  });
  const chartWrap = el('div', 'ois-term-chart');
  const tooltip = el('div', 'ois-term-tooltip'); tooltip.hidden = true;
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 720 250'); svg.setAttribute('role', 'img');
  svg.setAttribute('aria-label', snapshots.map(snapshot => `${snapshot.label} ${snapshot.date}`).join('、') + ' 美国 OIS 期限结构对比');
  const left = 48, right = 18, top = 18, bottom = 36, width = 720 - left - right, height = 250 - top - bottom;
  const x = index => left + width * index / (OIS_TERMS.length - 1);
  const y = value => top + (yMax - value) / (yMax - yMin) * height;
  const addSvg = (tag, attributes, text) => {
    const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
    Object.entries(attributes).forEach(([key, value]) => node.setAttribute(key, value));
    if (text !== undefined) node.textContent = text;
    svg.append(node); return node;
  };
  [0, .5, 1].forEach(ratio => {
    const value = yMax - (yMax - yMin) * ratio; const py = top + height * ratio;
    addSvg('line', { x1: left, y1: py, x2: left + width, y2: py, class: 'ois-term-gridline' });
    addSvg('text', { x: left - 9, y: py + 4, class: 'ois-term-y-label', 'text-anchor': 'end' }, nf(value, 2));
  });
  OIS_TERMS.forEach((term, index) => addSvg('text', { x: x(index), y: 241, class: 'ois-term-x-label', 'text-anchor': 'middle' }, term.label));
  snapshots.forEach(snapshot => {
    const path = snapshot.values.map((value, index) => `${index ? 'L' : 'M'} ${x(index)} ${y(value)}`).join(' ');
    addSvg('path', { d: path, class: 'ois-term-line', stroke: snapshot.color });
    snapshot.values.forEach((value, index) => {
      const point = addSvg('circle', { cx: x(index), cy: y(value), r: 4.5, class: 'ois-term-point', fill: snapshot.color, tabindex: '0' });
      const show = event => {
        tooltip.hidden = false;
        tooltip.textContent = `${snapshot.label} · ${snapshot.date} · ${OIS_TERMS[index].label} · ${nf(value, 3)}%`;
        const bounds = chartWrap.getBoundingClientRect(); const source = event.touches?.[0] || event;
        const pointerEvent = event.type.startsWith('pointer') && Number.isFinite(source.clientX) && Number.isFinite(source.clientY);
        const clientX = pointerEvent ? source.clientX : bounds.left + x(index) / 720 * bounds.width;
        const clientY = pointerEvent ? source.clientY : bounds.top + y(value) / 250 * bounds.height;
        tooltip.style.left = `${Math.min(Math.max(clientX - bounds.left, 100), bounds.width - 100)}px`;
        tooltip.style.top = `${Math.max(clientY - bounds.top - 38, 4)}px`;
      };
      point.addEventListener('pointerenter', show); point.addEventListener('pointermove', show);
      point.addEventListener('focus', show); point.addEventListener('pointerleave', () => { tooltip.hidden = true; });
      point.addEventListener('blur', () => { tooltip.hidden = true; });
    });
  });
  chartWrap.append(svg, tooltip); card.append(legend, chartWrap);
  section.append(card, el('p', 'ois-term-note', `共同观测日口径 · 最新截面 ${snapshots[0].date}；一周前和一个月前均取目标日之前最近的完整观测。`));
  container.append(section);
}

function lastReading(panel, d) {
  if (panel.id === 'p-kalshi-fed') {
    const meeting = kalshiData()?.meetings?.[0];
    if (!meeting) return 'Kalshi 数据未接通。';
    const ranked = [...meeting.buckets].sort((a, b) => b.prob - a.prob);
    return `${meeting.meeting_date}（${kalshiWeekday(meeting.meeting_date)}）会议：${ranked[0].label} ${nf(ranked[0].prob, 1)}% 居首，${ranked[1].label} ${nf(ranked[1].prob, 1)}% 次之；五档归一化合计 100%。`;
  } const available = panel.lines(d).filter(line => line.data.length).map(line => `${line.name} ${nf(line.data.at(-1).value, line.name.includes('bp') || panel.unit === '基点' ? 1 : 3)}（${line.data.at(-1).time}）`); if (!available.length) return '数据不足，等待下一次有效更新。'; if (panel.id === 'q-buffer' && d.rrpBuffer.length) { const point = d.rrpBuffer.at(-1); return `${available.slice(0, 3).join(' · ')}。海绵判定：${point.value > 0 ? '正值，缓冲仍在' : '零或负值，缓冲不足'}。`; } return available.slice(0, 3).join(' · '); }
function firstLayerReading(d) {
  if (!d.firstLayer) return { state: 'pending', text: '数据不足：直接 OIS 或 CME Term SOFR 代理与 10Y 实际利率尚无同一窗口的 21 个新鲜共同观测，暂不能计算 20 个交易日变化。' };
  const oisUp = d.firstLayer.left > 0; const realUp = d.firstLayer.right > 0; const confirmations = Number(oisUp) + Number(realUp);
  const state = confirmations === 2 ? 'achieved' : 'not-achieved';
  const verdict = confirmations === 2 ? '已达成' : '未达成';
  const source = d.firstLayerSource === 'direct-ois' ? '直接 OIS' : 'CME Term SOFR 代理';
  return { state, text: `${verdict}（${confirmations}/2 项确认，来源：${source}）：${d.firstLayer.start} 至 ${d.firstLayer.end}，短端路径中枢 ${d.firstLayer.left >= 0 ? '+' : ''}${nf(d.firstLayer.left, 3)} pct；10Y 实际利率 ${d.firstLayer.right >= 0 ? '+' : ''}${nf(d.firstLayer.right, 3)} pct。` };
}
function renderDashboard(d) {
  chartViews.forEach(view => view.chart?.remove());
  const root = $('dashboard-sections'); root.replaceChildren(); chartViews.length = 0;
  PANELS.forEach(group => { const section = el('section', `factor-section factor-${group.section}`); const head = el('div', 'factor-heading'); head.append(el('span', 'factor-icon large', group.icon), el('div')); head.lastChild.append(el('p', 'eyebrow', `LAYER / ${group.section.toUpperCase()}`), el('h2', '', group.title), el('p', '', group.intro)); section.append(head);
    group.panels.forEach(panel => { const article = el('article', 'explain-panel'); const visual = el('div', 'panel-visual'); const heading = el('div', 'panel-title'); heading.append(el('div', '', panel.title), el('span', '', panel.unit)); const legend = el('div', 'panel-legend'); panel.lines(d).forEach(line => { const point = latest(line.data); const item = el('span', '', point ? `${line.name} ${nf(point.value, panel.unit === '基点' ? 1 : 3)} · ${point.time}` : `${line.name} · 暂无数据`); item.style.setProperty('--series-color', line.color); legend.append(item); }); const plot = el('div', 'explain-plot'); visual.append(heading, legend, plot); if (panel.id === 'p-ois') renderOisTermStructures(visual); if (panel.id === 'p-kalshi-fed') renderKalshiBars(visual); const explainer = el('aside', 'chart-explainer'); explainer.append(el('h3', '', '读图说明'), explanation('是什么', panel.what)); if (panel.reference) explainer.append(referenceLink(panel.reference)); explainer.append(explanation('怎么看', panel.how)); if (panel.id === 'q-corridor') explainer.append(rateCorridorGuide()); if (panel.id === 'p-ois') { const verdict = firstLayerReading(d); const row = explanation('第一层判定', verdict.text); row.className = `layer-verdict ${verdict.state}`; explainer.append(row); } explainer.append(explanation('本次变化', lastReading(panel, d)), explanation('不能据此认定', panel.mistake), formula(panel)); article.append(visual, explainer); section.append(article); chartViews.push(createChart(plot, panel, d)); }); root.append(section); });
  applyRange();
  // Charts mount in detached panels; wait for autoSize before setting the date window.
  requestAnimationFrame(() => requestAnimationFrame(applyRange));
}
function explanation(label, value) { const p = el('p'); p.append(el('strong', '', `${label}：`), document.createTextNode(value)); return p; }
function referenceLink(reference) { const p = el('p'); const a = el('a', 'method-link', `${reference.label} ↗`); a.href = reference.url; a.target = '_blank'; a.rel = 'noopener noreferrer'; p.append(el('strong', '', '参考链接：'), a); return p; }
function rateCorridorGuide() {
  const guide = el('div', 'rate-corridor-guide');
  [
    ['floor', 'ON RRP 利率', '货币基金、部分银行、GSE 等', '非银可把资金隔夜借给联储', '给市场利率设“地板”'],
    ['anchor', 'IORB · 准备金利息', '银行', '银行把准备金放在联储可获得无风险收益', '给银行一个“基准回报”'],
    ['market', 'SOFR · 市场成交利率', '银行与非银回购市场参与者', '以美债等担保品进行隔夜融资', '显示市场价格在走廊中的实际位置'],
    ['ceiling', '贴现率 · 主要信贷', '银行', '银行可通过贴现窗口向联储借款', '给融资压力提供“天花板”式后备'],
  ].forEach(([tone, name, audience, action, analogy]) => { const row = el('div', `corridor-row ${tone}`); row.append(el('span', 'corridor-dot'), el('div', 'corridor-copy')); row.lastChild.append(el('strong', '', name), el('small', '', `作用对象：${audience}`), el('span', '', action), el('em', '', analogy)); guide.append(row); });
  return guide;
}
function formula(panel) { const details = el('details', 'formula'); details.append(el('summary', '', '展开计算口径'), el('p', '', panel.id === 'q-level' ? '只在准备金与 ON RRP 具有相同观测日期时相加。' : panel.id === 'q-corridor' ? '下沿使用 FRED RRPONTSYAWARD，上沿使用 DPCREDIT，管理利率中间线使用 IORB，市场成交线使用 SOFR；四者均保留日频原始值，不做前向填充。色带只表达操作利率走廊，不参与 Q 数量计算。' : panel.id === 'q-buffer' ? '海绵差值 = 同一观测日 ON RRP − max（四周前 Fed 总资产 − 当前 Fed 总资产，0）。只使用共同日期。' : panel.id === 'g-spread' ? '(SOFR − IORB) × 100，单位为基点。' : panel.id === 'p-ois' ? '直接 OIS 中枢 =（3M + 6M + 1Y + 2Y）÷ 4；若直接数据不足，则使用 CME Term SOFR 代理中枢 =（1M + 3M + 6M + 12M）÷ 4。只使用各组四条曲线与 10Y 实际利率都有值的共同交易日；直接 OIS 新鲜且完整时优先。以第 21 个共同观测减第 1 个共同观测，得到 20 个交易日变化；两项变化都大于 0 才算 2/2 独立确认。' : panel.id === 'p-ois-steep' ? '短端 =（1Y − 1M）× 100，中段 =（10Y − 1Y）× 100，长端 =（30Y − 10Y）× 100，单位为基点；只在两个期限同日都有观测时计算，缺失日期不补值，与上图同一历史覆盖。' : panel.id === 'p-term-sofr' ? '代理路径中枢 =（1M + 3M + 6M + 12M CME Term SOFR）÷ 4，只在四个期限具有共同观测日时计算。' : panel.id === 'p-real' ? '当前值减 20 个有效交易日前的值。' : panel.id === 'p-kalshi-fed' ? '每档 mid =（Yes 买价 + Yes 卖价）÷ 2；归一化概率 = mid ÷ 五档 mid 合计 × 100。历史曲线用 Kalshi 日线 bid/ask 收盘中值同法逐日归一化，只取五档都有报价的共同日。价差 >5¢ 或 24h 成交量 <1000 张标低流动性。': '原始频率保留；不对休市日或缺失日做前向填充。')); return details; }

function applyRange() { const days = RANGE_DAYS[currentRange]; chartViews.forEach(view => { const all = view.created.flatMap(x => x.spec.data); if (!all.length) return; const end = new Date(`${all.map(p => p.time).sort().at(-1)}T00:00:00Z`); if (Number.isFinite(days)) { const start = new Date(end); start.setUTCDate(start.getUTCDate() - days); view.chart.timeScale().setVisibleRange({ from: start.toISOString().slice(0, 10), to: end.toISOString().slice(0, 10) }); } else view.chart.timeScale().fitContent(); }); }

const COMBOS = [
  ['A', '全面宽松', { p: 'loose', q: 'loose', g: 'clear' }, '估值扩张主导；成长与久期受益，但低波＋高杠杆仍要警惕。'],
  ['B', '保守主义复位', { p: 'loose', q: 'tight', g: 'tight' }, '降息只是缓冲；缩短久期，向确定性现金流与链主收缩。'],
  ['C', 'PQ 双紧＋g 恶化', { p: 'tight', q: 'tight', g: 'tight' }, '美元与确定性资产虹吸；外圈、高杠杆和纯估值资产承压。'],
  ['D', '央行紧、财政灌', { p: 'loose', q: 'tight', g: 'clear' }, '行政对冲主导节奏；高敏感资产只适合条件式观察。'],
  ['E', '财政主导的通胀型', { p: 'tight', q: 'flat', g: 'tight' }, '长端熊陡与期限溢价主导；久期承压，黄金与硬资产相对受益。'],
  ['F', '隐性紧缩', { p: 'split', q: 'flat', g: 'tight' }, '表面平静、底层缺氧；低波不能用作安全证明。'],
  ['H', 'K 型流动性', { p: 'split', q: 'flat', g: 'watch' }, '总量中性但结构极端分化；按标的现金流与融资渠道选，不按指数选。'],
];
function renderCombinations(state) { const root = $('combination-grid'); root.replaceChildren(); COMBOS.forEach(([code, name, target, impact]) => { const matches = Object.keys(target).filter(k => state[k] === target[k]); const conflicts = Object.keys(target).filter(k => state[k] !== 'unknown' && state[k] !== target[k]); const pending = Object.keys(target).filter(k => state[k] === 'unknown'); const card = el('article', `combo-card ${matches.length >= 2 && !conflicts.length ? 'candidate' : ''}`); card.append(el('span', 'combo-code', code), el('h3', '', name), el('p', 'combo-state', `P ${labelShort(target.p)} / Q ${labelShort(target.q)} / g ${labelShort(target.g)}`), comboLine('支持', matches), comboLine('冲突', conflicts), comboLine('待补', pending), el('p', 'combo-impact', impact)); root.append(card); });
  const impact = $('asset-impact'); impact.replaceChildren(); impact.append(el('h3', '', '资产传导怎么读'), el('p', '', '若 Q 收缩并由 g 的工具响应确认，先看美元融资、信用和高波动资产；若 P 的长端由期限溢价抬升主导，实际利率和久期具有否决权。当前任一关键维度为“数据不足”时，只展示条件，不给仓位或买卖结论。'));
}
function labelShort(value) { return ({ loose: '松', tight: '紧', clear: '通', flat: '平', split: '分歧', watch: '分化' })[value] || '待核验'; }
function comboLine(label, keys) { const p = el('p', `combo-evidence ${label === '支持' ? 'support' : label === '冲突' ? 'conflict' : 'pending'}`); p.append(el('b', '', `${label}：`), document.createTextNode(keys.length ? keys.map(k => k.toUpperCase()).join('、') : '无')); return p; }

function renderChecklist(d, state) {
  const rows = [
    ['01', 'ON RRP 缓冲', latest(series('on_rrp')), '余额需与实际月度抽水量比较；QT 为零时比例不适用。'],
    ['02', '准备金＋工具响应', state.srf, '回购投放从零星转持续，才说明压力进入工具层。'],
    ['03', 'SOFR−IORB', state.spread, `连续正值 ${state.spreadDays} 个观测；单日跳升不能确认。`],
    ['04', '短端预期路径', latest(series('ois_1y1y')), '当前为 SR3 推导代理；累计至少 20 个交易日后再判断方向。'],
    ['05', '10Y 实际利率', latest(series('tips_10y')), state.tips ? `20 日变化 ${nf(state.tips.value)} pct。` : '20 日变化不足。'],
    ['06', '曲线＋期限溢价', latest(series('acm_10y')), '10Y ACM 仅参考；财政主导需人工确认。'],
    ['07', 'TGA＋发债结构', latest(series('tga')), 'TGA 有数据；Bill/Coupon 结构仍需结合财政看板人工判断。'],
    ['08', '波动与信用', null, 'MOVE、原油 IV、VIX 期限结构与高收益利差不在本页，保留人工核验。'],
  ]; const root = $('checklist'); root.replaceChildren(); rows.forEach(([num, name, point, note]) => { const item = el('article', 'check-item'); const stateText = point ? '已观察到' : '数据不足'; item.append(el('span', 'check-number', num), el('div', 'check-main'), el('span', `check-state ${point ? 'observed' : 'pending'}`, stateText)); item.querySelector('.check-main').append(el('h3', '', name), el('p', '', point ? `${nf(point.value, 3)} · ${point.time}。${note}` : note)); root.append(item); });
}

function renderSources() { const root = $('pqg-sources'); root.replaceChildren(); const all = { ...liquidity.series, ...liquidity.repo_series, tbill_events: liquidity.tbill_events }; Object.values(all).forEach(source => { const row = el('div', 'source-item'); const link = el('a', '', `${source.name} ↗`); link.href = source.source_url; link.target = '_blank'; link.rel = 'noopener noreferrer'; row.append(link, el('div', '', `${source.source} · ${source.unit} · ${source.frequency}${source.proxy ? ' · 代理指标' : ''}`), el('div', '', `最新 ${source.last_date || '无数据'} · ${freshness(source)}`), el('div', '', source.note || ''), el('div', '', source.message || '')); root.append(row); }); }

function validate(data) { const value = data?.liquidity_pqg; if (!Number.isInteger(data?.schema_version) || data.schema_version < 2 || !value?.series) throw new Error('流动性快照格式不正确'); return value; }
async function load() {
  try {
    const response = await fetch('./data.json', { cache: 'no-store', signal: AbortSignal.timeout(20000) });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const snapshot = await response.json(); liquidity = validate(snapshot);
    const d = prepareDerived(); const state = inferState(d);
    renderScenarioMatrix(state); renderEvidence(d, state); renderDashboard(d);
    renderCombinations(state); renderChecklist(d, state); renderSources();
    const generated = new Date(snapshot.generated_at).toLocaleString('zh-CN', { timeZone: 'Europe/Berlin', hour12: false });
    $('pqg-update-status').textContent = `快照生成 ${generated} 柏林时间 · 最新观测 ${liquidity.as_of || '待核验'}`;
    $('pqg-error').hidden = true;
    if (!window.LightweightCharts) chartLoadNotice(false);
  } catch (error) {
    $('pqg-error').hidden = false;
    $('pqg-error').textContent = `读取流动性快照失败：${error.message}${liquidity ? '；继续显示上次成功读取的数据。' : ''}`;
    $('pqg-update-status').textContent = '数据读取失败';
  }
}

function chartLoadNotice(retrying) {
  const notice = $('pqg-error'); notice.hidden = false; notice.replaceChildren();
  notice.append(document.createTextNode(retrying
    ? '图表组件暂未加载，正在自动重试；文字和数据不受影响。'
    : '图表组件加载失败；情景矩阵、数据和说明仍可查看。请重试，或检查网络及浏览器拦截设置。'));
  if (!retrying) {
    const button = el('button', 'dashboard-action', '重试加载图表');
    button.type = 'button'; button.id = 'retry-charts';
    button.addEventListener('click', recoverCharts); notice.append(document.createTextNode(' '), button);
  }
}

let chartRecovery = null;
function recoverCharts() {
  if (chartRecovery) return chartRecovery;
  chartRecovery = (async () => {
    chartLoadNotice(true);
    for (let attempt = 0; attempt < 2 && !window.LightweightCharts; attempt += 1) {
      await new Promise(resolve => {
        const script = document.createElement('script');
        script.src = `/liquidity-runtime.js?v=20261016-1&retry=${Date.now()}-${attempt}`;
        script.async = true;
        const finish = () => { clearTimeout(timer); script.onload = script.onerror = null; script.remove(); resolve(); };
        const timer = setTimeout(finish, 10000);
        script.onload = script.onerror = finish;
        document.head.append(script);
      });
    }
    if (window.LightweightCharts) await load();
    else chartLoadNotice(false);
  })().finally(() => { chartRecovery = null; });
  return chartRecovery;
}

document.querySelectorAll('#range-control button').forEach(button => button.addEventListener('click', () => { currentRange = button.dataset.range; document.querySelectorAll('#range-control button').forEach(item => item.setAttribute('aria-pressed', String(item === button))); applyRange(); }));
load().then(() => { if (!window.LightweightCharts) recoverCharts(); });
setInterval(() => { if (!document.hidden) load(); }, 15 * 60 * 1000);
