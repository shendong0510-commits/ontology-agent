// 提问框只提交用户原话和本轮选择。模型能力跟随连接，历史回答保留原始选择。
import { useRef, type ReactNode, type Ref } from 'react'
import { ArrowUp, MessageSquareText, Plus, Check, ChevronDown, LockKeyhole, Settings2, Square } from 'lucide-react'
import { examples } from '../../demo/records'
import type { Source } from '../../shared/model'
import { Picker } from '../../shared/ui'
import { select, levels, type Connection, type Selection } from '../settings/connection'

/** 首问、续问和待澄清的完整改写在各自的范围弹窗中共用同一份披露。 */
export function ModelNotice({ service }: { service: string }) {
  return <p id="model-notice" className="model-notice">
    请只输入模拟问题。原始记录和凭据留在本机。<br />
    {service} 可能收到问题原话、可见定义及必要说明、只读工具信息和脱敏的模拟结果摘要。
  </p>
}

/** 演示和受控首问共用输入与发送操作。工具、校验和实际发送由所在视图提供。 */
export function QuestionBox({ input, draft, setDraft, placeholder, send, stop, disabled, describedBy, children }: {
  input: Ref<HTMLTextAreaElement>; draft: string; setDraft: (s: string) => void; placeholder: string
  send?: () => void; stop?: () => void; disabled?: boolean; describedBy?: string; children: ReactNode
}) {
  const composing = useRef(false)
  function submit() {
    if (!composing.current && !disabled && !stop && draft.trim()) send?.()
  }
  const label = stop ? '停止演示' : '发送问题'
  return <div className="composer">
    <textarea aria-label="输入问题" aria-describedby={describedBy} ref={input} placeholder={placeholder} disabled={disabled} autoComplete="off"
      rows={1} value={draft} onChange={e => setDraft(e.target.value)}
      onCompositionStart={() => { composing.current = true }} onCompositionEnd={() => { composing.current = false }}
      onKeyDown={e => {
        // 中文输入法选词也会发送 Enter，不能提前提交半句。
        if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing && e.keyCode !== 229) {
          e.preventDefault()
          submit()
        }
      }} />
    <div className="composer-tools">
      {children}
      <button className="submit" aria-label={label} title={label}
        disabled={disabled || (!stop && (!send || !draft.trim()))} onClick={stop ?? submit}>
        {stop ? <Square size={13} fill="currentColor" /> : <ArrowUp size={20} strokeWidth={2.25} />}
      </button>
    </div>
  </div>
}

export function Composer({ example, draft, setDraft, sources, connections, selection, choose, settings, running, send, stop }: {
  example?: (item: typeof examples[number]) => void
  draft: string; setDraft: (s: string) => void; sources: Source[]; connections: Connection[]
  selection: Selection; choose: (s: Selection) => void; settings: () => void
  running: boolean; send: () => void; stop: () => void
}) {
  const input = useRef<HTMLTextAreaElement>(null)
  const { model, connection, effort } = selection
  const options = levels[model.levels]
  return <QuestionBox input={input} draft={draft} setDraft={setDraft} send={send} stop={running ? stop : undefined}
    placeholder={sources.length ? '继续提问，或引用对象' : '输入你的业务问题'}>
      {example && <Picker title="示例问题" align="start" activeClass="example-picker"
        trigger={<><MessageSquareText size={16} /><span>示例问题</span><ChevronDown size={13} /></>}>
        {close => <><h3>选择一个问题，演示核对过程</h3>
          {examples.map(e => <button key={e.id} className="opt" onClick={() => {
            close()
            example(e)
          }}>{e.question}</button>)}</>}
      </Picker>}
      {sources.length > 0 && <Picker title="引用对象" align="start" activeClass="object-picker" trigger={<Plus size={20} />}>
        {close => <><h3>引用本次会话的对象</h3>
          {sources.map(r => <button className="opt" key={r.id} onClick={() => {
            const field = input.current!
            const start = field.selectionStart
            const insert = '@' + r.id + ' '
            setDraft(draft.slice(0,start) + insert + draft.slice(field.selectionEnd))
            close()
            field.focus()
            requestAnimationFrame(() => field.setSelectionRange(start + insert.length, start + insert.length))
          }}><span>{r.title}<small>{r.id}</small></span><b>{r.value}</b></button>)}</>}
      </Picker>}
      {!example && <span className="read-mode"><LockKeyhole size={14} />只读演示</span>}
      <Picker title={'选择模型，当前 ' + connection.name + ' · ' + model.name} activeClass="model-picker"
        trigger={<><span className="ell">{model.name}</span><ChevronDown size={13} /></>}>
        {close => <>{connections.map(c => <div key={c.id}><h3>{c.name}</h3>
          {c.models.map(m => <button className="opt" key={m.name}
            aria-pressed={c.id === connection.id && m.name === model.name}
            onClick={() => { choose(select(c, m, effort)); close() }}>
            <span>{m.name}</span>{c.id === connection.id && m.name === model.name && <Check size={15} />}
          </button>)}</div>)}
          <button className="opt config-shortcut" onClick={() => {close(); settings()}}><Settings2 size={15} />API 配置</button></>}
      </Picker>
      <Picker title={'推理档位，当前' + effort} activeClass="effort-picker"
        trigger={<><span><span className="level-label">推理 </span>{effort === '中' ? '中等' : effort}</span><ChevronDown size={13} /></>}>
        {close => <><h3>推理档位</h3>
          {options.map(level => <button key={level} className="opt" aria-pressed={level === effort}
            onClick={() => { choose({ ...selection, effort: level }); close() }}>
            {level}{level === effort && <Check size={15} />}</button>)}
          {options.length === 1 && <p>此模型未配置其他档位。</p>}</>}
      </Picker>
  </QuestionBox>
}
