// 默认构建只使用本地演示。接入构建只认受信入口，错误链接不能回落到示例业务数据。
import { StrictMode } from 'react'
import { flushSync } from 'react-dom'
import { createRoot } from 'react-dom/client'
import { App } from './app/App'
import { ActionView } from './app/ActionView'
import { askAccess, AskView } from './app/AskView'
import { RunView } from './app/RunView'
import { Preparation } from './features/decisions/Preparation'
import { actionId, trustedDesktop, type Prepare } from './features/decisions/session'
import type { ActionRef } from './features/decisions/contract'
import { canAskAt } from './features/runs/ask'
import { taskId, type AccessFailure, type ReadOrigin, type RunRef } from './features/runs/read'
import { Workspace, type Desktop } from './features/sessions/Workspace'
import { hasSessions } from './features/sessions/directory'
import { Mark } from './shared/ui'
import './app/base.css'
import './features/runs/conversation.css'
import './features/evidence/evidence.css'
import './features/settings/settings.css'
import './features/decisions/actions.css'

const root = createRoot(document.getElementById('root')!)
const ask = import.meta.env.VITE_ASK_RUN === '1'
const answer = ask && import.meta.env.VITE_ANSWER_RUN === '1'
const read = ask || import.meta.env.VITE_READ_RUN === '1'
// 只标识整个隔离部署的演练用途，不赋予任何读取或提交能力。
const rehearsal = import.meta.env.VITE_REHEARSAL === '1'
const actions = answer && rehearsal && import.meta.env.VITE_CONTROLLED_ACTIONS === '1'
// 公开服务名只供在线演练输入框说明去向，不参与入口判定或请求。
const modelService = ask && rehearsal ? import.meta.env.VITE_MODEL_SERVICE?.trim() : undefined
type Transfer = {
  sent?: { receipt: RunRef; question: string }; revise?: string; action?: ActionRef; origin?: ReadOrigin; floor?: RunRef
}
let expired: AccessFailure | undefined
let currentAddress: string
let visit = 0

/** 新问题有独立的历史位置。访问失效后须重新加载宿主页，不能靠切换片段复用旧条件。 */
function start(revise?: string) {
  if (expired) {
    history.replaceState(null, '', '/')
    location.reload()
    return
  }
  if (location.hash !== '#ask' || !canAskAt(location)) history.pushState(null, '', '/#ask')
  // 原话只传给这次编辑，普通新问题和历史导航都从空白开始。
  render({ revise })
}

function expire(reason: AccessFailure = 'denied') {
  expired = reason
  if (ask) document.querySelectorAll('script#oa-run-context').forEach(node => { node.textContent = '' })
}

function denied(reason?: AccessFailure) {
  // 单任务查看由当前视图收回内容，不能在拒绝后重新挂载并自动再读。
  if (!ask) return
  expire(reason)
  render()
}

function accepted(receipt: RunRef, question: string, origin: ReadOrigin) {
  if (expired || location.href !== currentAddress) return
  // 历史只记任务号。本页原话仅传给刚受理的视图，刷新后由获准快照恢复。
  const address = '/#run=' + receipt.runId
  if (origin.parentRunId) history.pushState(null, '', address)
  else history.replaceState(null, '', address)
  render({ sent: { receipt, question }, origin })
}

/** 选取历史轮次时固定会话和读取下界。标题、原问与历史所选的名称均须从快照重取。 */
const openRun: Desktop['open'] = item => {
  if (expired || location.href !== currentAddress) return
  const { sessionId } = item
  const runId = 'runId' in item ? item.runId : item.latestRunId
  if (taskId(location) !== runId) history.pushState(null, '', '/#run=' + runId)
  if ('runId' in item) {
    const { status, version, lastEventId, parentRunId, profile } = item
    render({ origin: { sessionId, parentRunId, profileId: profile?.profileId },
      floor: { runId, sessionId, status, version, lastEventId } })
  } else render({ origin: { sessionId } })
}

/** 行动有独立的历史位置。回到只读回答时，重新核对当时的任务，不带本次编辑内容。 */
function prepared(action: ActionRef) {
  if (expired || location.href !== currentAddress) return
  history.pushState(null, '', '/#action=' + action.runId)
  render({ action })
}

/** 演示、查看、提问和行动互斥。恢复地址时只拿到任务号，不从历史记录复用原话。 */
function workspace({ sent, revise, action, origin, floor }: Transfer = {}) {
  if (!read) return <App />
  const id = taskId(location)
  const access = ask && !expired ? askAccess(rehearsal) : undefined
  const entry = ask ? { label: expired ? '重新打开入口' : '新问题', open: start, canRevise: !!access && !access.blocked } : undefined
  const key = ++visit
  // 构建、宿主标记和演练应用条件均通过才装入行动入口。片段和普通任务的状态不能提升权限。
  const actionContext = actions && access?.context && !access.blocked && trustedDesktop(location, document, window.top === window)
    ? access.context : undefined
  if (actionContext) {
    const target = actionId(location)
    if (target) return <ActionView id={target} key={target} receipt={action} denied={denied} start={start} />
  }
  // 失权时连同列表、查证键和原对话一起卸载。浏览器回退不得只凭旧任务片段重新启用。
  if (!(expired && ask) && (id || access && canAskAt(location))) {
    function page(desktop?: Desktop) {
      function conversation(prepare?: Prepare) {
        const common = { rehearsal, modelService, denied, entry, prepare, desktop }
        if (id) return <RunView {...common} id={id} key={key} allowRunning={ask} allowAnswer={answer}
          sent={sent} origin={origin} floor={floor} ask={desktop && access ? { access, accepted } : undefined} />
        if (access) return <AskView {...common} key={key} accepted={accepted} access={access}
          original={access.blocked ? undefined : revise} />
      }
      return actionContext ? <Preparation key={key} context={actionContext}
        accepted={prepared} denied={denied}>{conversation}</Preparation> : conversation()
    }
    return access && !access.blocked && hasSessions(document) ? <Workspace open={openRun}>{page}</Workspace> : page()
  }
  return <div className="shell"><main className="starting">
    <div className="welcome entry-error">
      <Mark welcome />
      <h1>{expired === 'missing' ? '任务不存在或当前不可见' : expired && ask ? '当前访问已失效' : '无法打开任务'}</h1>
      <p role="status">{expired && ask ? '请重新打开入口，获取当前可用的提问条件。'
        : '请从原入口打开有效的任务链接。'}</p>
      {entry && <button className="primary" onClick={() => entry.open()}>{entry.label}</button>}
    </div>
  </main></div>
}

function render(transfer?: Transfer) {
  currentAddress = location.href
  root.render(<StrictMode>{workspace(transfer)}</StrictMode>)
}

if (read) {
  // 同一轮后退可能同时触发两种事件。路径或参数单独改变时只有 popstate。
  const restore = () => { if (location.href !== currentAddress) flushSync(() => render()) }
  window.addEventListener('popstate', restore)
  window.addEventListener('hashchange', restore)
  window.addEventListener('pagehide', () => {
    // 浏览器可能把整页存入往返缓存，离开前先卸载原文、选择和详情，并中止在途请求。
    expire()
    flushSync(() => root.render(null))
  })
  window.addEventListener('pageshow', event => { if (event.persisted) render() })
}
render()
