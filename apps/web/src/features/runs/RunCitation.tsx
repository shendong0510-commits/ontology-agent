// 脚注只预览已获准的快照字段。点击整句、明细行或索引才通过原入口复核依据。
import { useLayoutEffect, useState, type RefObject } from 'react'
import {
  autoUpdate, flip, FloatingPortal, offset, safePolygon, shift, useDelayGroup, useDismiss,
  useFloating, useHover, useInteractions, useRole,
} from '@floating-ui/react'
import { displayTime } from './displayTime'
import type { Claim } from './read'
import type { Citation } from './resultLayout'

export type Trace = {
  label: string; disabled: boolean; selected?: Claim
  trigger: RefObject<HTMLButtonElement | null>
  inspect: (claim: Claim, number: number, button: HTMLButtonElement) => void
}

/** 预览直接从当前结论渲染。没有结构化字段时保留原句，不猜测数字的含义。 */
function Preview({ claim, label }: { claim: Claim; label: string }) {
  const { row } = claim
  return <>
    {row ? <>
      <b>{displayTime(row.subject)}</b>
      {row.fields.slice(0, 2).map(({ name, value }) =>
        <p key={name}><span>{name}</span> {displayTime(value)}</p>)}
    </> : <p>{displayTime(claim.text)}</p>}
    <small>{label} {displayTime(claim.asOf)}（北京时间）</small>
  </>
}

/** 悬停锚定小序号，避免浏览长句和横向滚动表格时频繁弹出。键盘仍聚焦整条可操作记录。 */
export function RunCitation({ entry: { claim, number }, trace, variant = 'line', children }: {
  entry: Citation; trace: Trace; variant?: 'line' | 'summary' | 'row' | 'index'; children?: string
}) {
  const { disabled, selected, trigger, inspect, label } = trace
  const [open, setOpen] = useState(false)
  const { refs, floatingStyles, context, isPositioned } = useFloating({
    open, onOpenChange: setOpen, placement: 'top', strategy: 'fixed', whileElementsMounted: autoUpdate,
    middleware: [offset(9), flip({ padding: 12 }), shift({ padding: 12 })],
  })
  const { delay } = useDelayGroup(context)
  const hover = useHover(context, {
    enabled: !disabled, delay, move: false, handleClose: safePolygon({ requireIntent: false }),
  })
  // 在外层工作台处理 Esc 之前收起预览，保留已经打开的证据栏。
  const dismiss = useDismiss(context, { capture: { escapeKey: true }, bubbles: { escapeKey: false }, ancestorScroll: true })
  const role = useRole(context, { role: 'tooltip' })
  const { getReferenceProps, getFloatingProps } = useInteractions([hover, dismiss, role])
  const { onOpenChange } = context
  useLayoutEffect(() => { onOpenChange(false) }, [claim, disabled, selected, onOpenChange])

  const name = children ?? displayTime(claim.row?.subject ?? claim.text)
  const mark = <sup ref={refs.setReference}>{number}</sup>
  return <>
    <button className={variant === 'row' ? 'row-claim' : 'inline-claim'} data-variant={variant}
      data-kind={variant === 'line' ? claim.kind : undefined} disabled={disabled}
      aria-pressed={selected === claim} aria-label={name + ' 查看依据 ' + number}
      {...getReferenceProps({
        onFocus(e) {
          // 关闭证据后，工作台会把焦点送回原按钮。这次回焦不再弹出预览。
          if (!selected && trigger.current === e.currentTarget) trigger.current = null
          else if (e.currentTarget.matches(':focus-visible')) onOpenChange(true, e.nativeEvent, 'focus')
        },
        onBlur() { onOpenChange(false) },
        onClick(e) {
          onOpenChange(false, e.nativeEvent, 'reference-press')
          const button = e.currentTarget as HTMLButtonElement
          trigger.current = button
          inspect(claim, number, button)
        },
      })}>
      {variant === 'index' ? <>{mark}<span>{children}</span></> : <>{children}{mark}</>}
    </button>
    {open && <FloatingPortal>
      <div ref={refs.setFloating} className="claim-preview" style={{ ...floatingStyles, visibility: isPositioned ? 'visible' : 'hidden' }}
        {...getFloatingProps()}><Preview claim={claim} label={label} /></div>
    </FloatingPortal>}
  </>
}
