// 只读演示快照。每项显示值均独立给出，不解析自由提问，也不把样例作为模型上下文。
import type { Answer, Conversation, Evidence, Source } from '../shared/model'

export const scope = { ontology: '入厂物流', plant: '北京一期整车厂', asOf: '2026-12-20 15:40', zone: '北京时间' }

// 共享组件也会被接入入口导入。构造只读快照没有副作用，未使用示例时可整段移除，避免顶层索引取值保留记录。
export const examples = /* @__PURE__ */ createExamples()

/** 演示问题与依据共用这一份静态快照，不读取页面或宿主状态。 */
function createExamples() {
  const link = (text: string, ref: string) => ({ text, ref })
  const demand: Source = {
    id: 'DEM-1220-1600', title: '一线要货单', value: '200 套',
    details: [['物料', '主驾座椅总成'], ['物料编号', 'MAT-SEAT-09'], ['交付地点', '总装一线备料区'], ['要货时间', '2026-12-20 16:00']],
  }

  // 两次收货共用一笔装载。分别保留行号、入账和交接时间，供用户逐笔复核。
  function receipt(id: string, trip: string, load: string, value: string, booked: string, time: string): Source {
    return { id, title: trip + ' · ' + time + ' 交接', value, details: [
      ['车次', trip], ['装载行', load], ['入账时间', booked], ['交接时间', time],
      ['验收结果', '合格'], ['供货顺序', '已核对'], ['关联要货', demand.id],
    ] }
  }
  const receipts = [
    receipt('GR-1220-116', 'P1', 'ASN-L-897', '60 套', '13:30', '13:50'),
    receipt('GR-1220-117', 'P2', 'ASN-L-898', '40 套', '14:43', '14:58'),
    receipt('GR-1220-118', 'P2', 'ASN-L-898', '20 套', '14:52', '15:05'),
  ]
  const unloading: Source = {
    id: 'ASN-L-901', title: 'A1 · 卸货中', value: '20 套',
    details: [['车次', 'TRIP-1220-A1'], ['月台', 'D01'], ['关联要货', demand.id], ['交接', '尚未交接']],
  }
  const waiting: Source = {
    id: 'ASN-L-903', title: 'A3 · 排队待卸', value: '25 套',
    details: [['车次', 'TRIP-1220-A3'], ['签到', '15:35'], ['月台', 'D03'], ['关联要货', demand.id]],
  }
  const inTransit: Source = {
    id: 'ASN-L-902', title: 'A2 · 运输途中', value: '35 套',
    details: [['车次', 'TRIP-1220-A2'], ['预计到厂', '16:40'], ['关联要货', demand.id], ['承运商', '干线承运商乙']],
  }
  const stock: Record<string, Evidence> = {
    demand: { label: '需求总量', value: '200 套', rule: '按总装一线、物料和 16:00 截止时间定位到一笔要货。', records: [demand] },
    available: {
      label: '已确认可用', value: '120 套', formula: '60 + 40 + 20 = 120 套',
      rule: '只计入合格、已入账、已交接且供货顺序核对通过的收货行。按收货行去重。',
      records: receipts, related: ['demand', 'gap'], limit: 'P2 分两次交接，分别对应 40 套和 20 套。A1 上另有 20 套尚未交接，未计入。',
    },
    gap: {
      label: '尚缺数量', value: '80 套', formula: '200 − 120 = 80 套',
      rule: '需求总量减去已确认可用量。以下三条装载记录对应尚未交接的部分。', records: [unloading, waiting, inTransit],
      related: ['demand', 'available'], limit: '到厂、卸货和可用是不同状态。预计到厂时间不等于交接时间。',
    },
    unload: { label: '正在卸货', value: '20 套', rule: '已到 D01 月台，仍需完成验收、入账和交接。', records: [unloading], related: ['gap'] },
    queue: { label: '等待卸货', value: '25 套', rule: '已签到，在 D03 月台排队。', records: [waiting], related: ['gap'] },
    road: { label: '运输途中', value: '35 套', rule: 'A2 预计 16:40 到厂，比要货时间晚 40 分钟。实际交接时间尚不确定。', records: [inTransit], related: ['gap'] },
  }

  const mainAnswer: Answer = {
    summary: '已核对要货单、交接记录和缺口',
    steps: [
      { name: '定位要货', durationMs: 600, summary: '按一线、主驾座椅和 16:00 查到一笔要货，需求 200 套。', ref: 'demand' },
      { name: '核对交接', durationMs: 2100, summary: '核对 5 条装载记录和 3 笔交接，按收货行去重。', ref: 'available' },
      { name: '复核缺口', durationMs: 1100, summary: '对照需求和可用量，逐项核实尚未交接的 80 套。', ref: 'gap' },
    ],
    lead: ['截至 15:40，可用 ', link('120 套', 'available'), '，还差 ', link('80 套', 'gap'), '。'],
    table: {
      caption: '三笔收货都已验收、入账并交接。剩余座椅分布在以下三辆车上。',
      columns: ['车次', '当前状态', '最新进展', '数量'],
      rows: [
        { cells: ['A1', '卸货中', 'D01 月台', '20 套'], ref: 'unload' },
        { cells: ['A3', '排队待卸', '15:35 签到，在 D03 排队', '25 套'], ref: 'queue' },
        { cells: ['A2', '运输中', '预计 16:40 到厂', '35 套'], ref: 'road' },
      ],
    },
    note: ['建议先跟进 ', link('A2', 'road'), '。这车预计 16:40 才到厂，比要货时间晚 40 分钟。'],
    evidence: stock,
    next: { question: '这 120 套是哪几笔交接的？', answer: {
      steps: [{ name: '核对收货行', durationMs: 1200, summary: '按交接时间核对三笔独立收货行。', ref: 'available' }],
      lead: ['P1 交接了 60 套，P2 分两次交接了 40 套和 20 套，合计 ', link('120 套', 'available'), '。'],
      note: ['三笔交接时间分别是 13:50、14:58 和 15:05。'], evidence: stock,
    } },
  }

  const checkin: Answer = {
    steps: [{ name: '匹配当日车次', summary: '按当前工厂和当天的车次尾号匹配到 A3。', durationMs: 500 },
      { name: '核对门禁', summary: '对照预约时间窗和实际签到时间。', durationMs: 1100, ref: 'gate' }],
    lead: ['A3 在 ', link('15:35', 'gate'), ' 签到，没有迟到。'],
    note: ['预约时间为 15:30 至 15:45。截至 15:40，仍在 D03 月台排队。'],
    evidence: { gate: { label: '门岗签到', value: '15:35', rule: '实际签到在预约时间窗内，截止时刻也算窗内。',
      records: [{ id: 'CHK-1220-31', title: '当日门禁记录', value: '已签到', details: [['车次', 'TRIP-1220-A3'], ['预约窗口', '15:30 – 15:45'], ['实际签到', '15:35']] }] } },
  }
  const inventory: Answer = {
    steps: [{ name: '确认仓库范围', summary: '限定本厂周边 VMI 仓和主驾座椅。', durationMs: 900 },
      { name: '复核余额', summary: '读取 15:30 的库存，排除旧快照和在车货物。', durationMs: 1500, ref: 'balance' }],
    lead: ['周边 VMI 仓可用的主驾座椅有 ', link('25 套', 'balance'), '。'],
    note: ['库存数据截至 15:30。调拨资格和到线时间还没有核实。'],
    evidence: { balance: { label: '可用库存', value: '25 套', formula: '15 + 10 = 25 套', rule: '按最新库存快照汇总可用余额，排除冻结、占用等不可用数量。', asOf: '2026-12-20 15:30',
      records: [{ id: 'STK-BJ1-SEAT09-V01', title: 'V01 · 周边仓', value: '25 套', details: [['库位 L01', '15 套'], ['库位 L02', '10 套'], ['物料', 'MAT-SEAT-09']] }] } },
  }
  const partial: Answer = {
    summary: '已检查交接记录，明细不全',
    steps: [{ name: '定位要货', summary: '找到目标要货。', durationMs: 600, ref: 'demand' },
      { name: '检查覆盖', summary: '仅收到部分交接记录，无法确认总量。', durationMs: 2000, ref: 'part' }],
    lead: ['目前能核实 ', link('60 套', 'part'), ' 已交接，完整可用量未知。'],
    note: ['后续明细暂不可用，无法核算完整缺口。'],
    evidence: { part: { label: '已核实部分', value: '60 套', rule: '只统计当前可核实的收货行。', records: [receipts[0]], limit: '本次演示模拟缺页。未读取的数量未知。', related: ['demand'] }, demand: stock.demand },
  }

  // 演示由用户选择的快照触发，不用文本、题号或业务键匹配预设答案。
  return [
    { id: 'delivery', title: '一线主驾座椅到料核对', question: '一线 16 点要的 200 套主驾座椅，现在能用多少？', answer: mainAnswer },
    { id: 'arrival', title: 'A3 车次签到情况', question: 'A3 这趟车签到迟到了吗？', answer: checkin },
    { id: 'inventory', title: '周边仓主驾座椅库存', question: '周边 VMI 仓还有多少主驾座椅？', answer: inventory },
    { id: 'partial', title: '交接记录缺页核查', question: '有一部分交接明细读不到，现在能核实多少？', answer: partial },
  ]
}

/** 每个演示入口均有独立历史，不将前一个会话的来源带给下一次回答。 */
export function opening(): Conversation[] {
  return examples.map(({ id, title, question, answer }, index) => ({
    id, title, pinned: index === 0,
    turns: [{ id, question, answer, status: 'completed', stage: answer.steps.length,
      choice: { connection: 'OpenAI', model: 'GPT-5.4', effort: '中' } }],
  }))
}
