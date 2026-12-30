// 只在用户主动发起后准备草稿。回到原问答或切换任务即销毁这次命令，不自动重发。
import { useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { Close, Modal } from '../../shared/ui'
import { prepareAction, type Origin, type Prepare } from './session'
import type { ActionRef } from './contract'

const notice = {
  sending: '正在核对可用行动和输入…',
  unknown: '暂时无法确认草稿是否已创建。查证时可能补建草稿，请在关闭对话框或离开页面前查证。',
  missing: '这份回答或所选记录已无法复核。请刷新原任务，或从新问题手选起草。',
  conflict: '回答依据已变化，请刷新后重新核对。',
  invalid: '请核对输入的内容和当前范围。',
  paused: '已暂停新写入。仍可从原行动页面查看和查证结果。',
}

/** 同一页面的入口共用提交锁。只将受理位置传给下一页，不在导航历史中保存原话或引用之外的内容。 */
export function Preparation({ children, context, accepted, denied }: {
  children: (prepare: Prepare) => ReactNode; context: Readonly<Record<string, string>>
  accepted: (ref: ActionRef) => void; denied: () => void
}) {
  const [phase, setPhase] = useState<keyof typeof notice>()
  const command = useRef<ReturnType<typeof prepareAction>>(undefined)
  const active = useRef<AbortController>(undefined)

  function clear() {
    active.current?.abort()
    active.current = command.current = undefined
  }
  useLayoutEffect(() => clear, [])
  function close() {
    clear()
    setPhase(undefined)
  }
  async function prepare(origin?: Origin) {
    if (active.current || origin && command.current) return
    if (origin) command.current = prepareAction(origin, context)
    if (!command.current) return
    const address = location.href
    active.current = new AbortController()
    const { signal } = active.current
    setPhase('sending')
    const result = await command.current(signal)
    if (signal.aborted || location.href !== address) return
    if (typeof result !== 'string') return accepted(result)
    if (result === 'denied') return denied()
    active.current = undefined
    if (result !== 'unknown') command.current = undefined
    setPhase(result)
  }

  return <>
    {children(prepare)}
    {phase && <Modal label="准备行动" onClose={close}>
      <header className="dialog-title"><h2>准备行动</h2><Close onClick={close} /></header>
      <div className="scope-info">
        <p role="status">{notice[phase]}</p>
        {phase === 'unknown' && <button className="primary answer-note" onClick={() => void prepare()}>查证草稿创建结果</button>}
      </div>
    </Modal>}
  </>
}
