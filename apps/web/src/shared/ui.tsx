// 统一弹层的关闭、键盘焦点和窄屏行为，让用户返回时仍能找到原控件。
import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { X } from 'lucide-react'

/** 导航和欢迎页各用一档尺寸，按钮的可点击范围仍由外层控件决定。 */
export function Mark({ welcome = false }: { welcome?: boolean }) {
  const size = welcome ? 38 : 21
  return <img src="/mark.svg" alt="" width={size} height={size} />
}

export function useNarrow(query: string) {
  const [matches, setMatches] = useState(() => matchMedia(query).matches)
  useEffect(() => {
    const media = matchMedia(query)
    const sync = () => setMatches(media.matches)
    sync()
    media.addEventListener('change', sync)
    return () => media.removeEventListener('change', sync)
  }, [query])
  return matches
}

/** 可编辑的设置或小屏详情独占焦点，桌面并排的证据区继续用普通侧栏。 */
export function Modal({ label, children, onClose, styleName = '' }: {
  label: string; children: ReactNode; onClose: () => void; styleName?: string
}) {
  const modal = useRef<HTMLDialogElement>(null)
  // 在节点移出文档前关闭，浏览器才能把键盘焦点还给打开弹窗的控件。
  useLayoutEffect(() => {
    const el = modal.current!
    el.showModal()
    return () => el.close()
  }, [])
  return <dialog aria-label={label} className={styleName} ref={modal}
    onCancel={e => { e.preventDefault(); onClose() }}
    onClick={e => { if (e.target === e.currentTarget) onClose() }}>
    <div className="dialog-inner">{children}</div>
  </dialog>
}

export function Close({ label = '关闭', onClick }: { label?: string; onClick: () => void }) {
  return <button className="icon" aria-label={label} title={label} onClick={onClick}><X size={18} /></button>
}

/** 输入框弹出菜单始终锚定在操作区。关闭菜单时不干扰其他刚获得焦点的控件。 */
export function Picker({ title, trigger, children, align = 'end', activeClass = '' }: {
  title: string; trigger: ReactNode; children: (close: () => void) => ReactNode
  align?: 'end' | 'start'; activeClass?: string
}) {
  const [show, setShow] = useState(false)
  const root = useRef<HTMLDivElement>(null)
  const control = useRef<HTMLButtonElement>(null)
  const close = () => { setShow(false); control.current?.focus() }
  useEffect(() => {
    if (!show) return
    function outside(e: Event) {
      if (!root.current?.contains(e.target as Node)) setShow(false)
    }
    document.addEventListener('pointerdown', outside)
    document.addEventListener('focusin', outside)
    return () => {
      document.removeEventListener('pointerdown', outside)
      document.removeEventListener('focusin', outside)
    }
  }, [show])
  return <div className={'picker ' + activeClass} ref={root} onKeyDown={event => {
    if (show && event.key === 'Escape') { event.stopPropagation(); close() }
  }}>
    <button className="control" ref={control} type="button" title={title} aria-label={title}
      aria-expanded={show} onClick={() => setShow(v => !v)}>{trigger}</button>
    {show && <div className={'popover ' + align} role="group" aria-label={title}>{children(close)}</div>}
  </div>
}
