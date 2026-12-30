// 连接设置在独立草稿中编辑。只有保存时才切换下一次提问所用的连接。
import { useState } from 'react'
import { Check, ChevronDown, KeyRound, Plus, Trash2, Unplug } from 'lucide-react'
import { Close, Modal } from '../../shared/ui'
import { validate, type Connection, type LevelSet } from './connection'

function emptyConnection(): Connection {
  return { id: crypto.randomUUID(), name: '', url: '', models: [{ name: '', levels: 'standard' }] }
}

export function ApiSettings({ connections, current, save, close }: {
  connections: Connection[]; current: Connection; save: (c: Connection) => void; close: () => void
}) {
  const [draft, setDraft] = useState(current)
  const [error, setError] = useState('')
  const edit = (patch: Partial<Connection>) => { setDraft({ ...draft, ...patch }); setError('') }
  const isNew = !connections.some(c => c.id === draft.id)
  function submit() {
    const message = validate(draft, connections)
    if (message) { setError(message); return }
    save({ ...draft, name: draft.name.trim(), url: draft.url.trim(),
      models: draft.models.map(m => ({ ...m, name: m.name.trim() })) })
  }
  return <Modal label="API 配置" styleName="api-dialog" onClose={close}>
    <header className="dialog-title"><h2>API 配置</h2><Close onClick={close} /></header>
    <div className="api-body">
      <div className="api-list">
        {connections.map(c => <button className="opt" key={c.id} aria-pressed={c.id === draft.id} onClick={() => edit(c)}>
          <span className="ell">{c.name}</span>{c.id === current.id && <Check size={15} aria-label="正在使用" />}</button>)}
        <button className="opt" aria-pressed={isNew} onClick={() => edit(emptyConnection())}><Plus size={15} />添加连接</button>
      </div>
      <div className="api-form" key={draft.id}>
        <div className="advice"><Unplug size={16} />本地演示，刷新后复原。不会连接服务或传输密钥。</div>
        <label>连接名称<input value={draft.name} maxLength={36} placeholder="研发网关" onChange={e => edit({ name: e.target.value })} /></label>
        <label>API 地址<input autoCapitalize="none" spellCheck={false} value={draft.url} maxLength={300} placeholder="https://example.com/v1" onChange={e => edit({ url: e.target.value })} /></label>
        <label>API 密钥<span className="locked"><KeyRound size={15} /><input disabled placeholder="原型无需密钥，请勿输入真实凭据" /></span></label>
        <div className="model-fields">
          <div className="model-row"><span>模型名称</span><span>可选推理档位</span></div>
          {draft.models.map((model, i) => <div key={i} className="model-row">
            <input aria-label={'模型名称 ' + (i + 1)} value={model.name} maxLength={64} placeholder="输入模型 ID"
              onChange={e => edit({ models: draft.models.map((m, j) => i === j ? { ...m, name: e.target.value } : m) })} />
            <div className="level-set"><select aria-label={'可选推理档位 ' + (i + 1)} value={model.levels}
              onChange={e => edit({ models: draft.models.map((m, j) => i === j ? { ...m, levels: e.target.value as LevelSet } : m) })}>
              <option value="standard">低 / 中 / 高</option>
              <option value="extended">低 / 中 / 高 / 极高</option>
              <option value="fixed">仅默认</option>
            </select><ChevronDown size={14} /></div>
            <button className="icon" disabled={draft.models.length === 1} aria-label={'删除模型 ' + (i + 1)}
              onClick={() => edit({ models: draft.models.filter((_, j) => i !== j) })}><Trash2 size={15} /></button>
          </div>)}
          <button className="add-model" onClick={() => edit({ models: [...draft.models, { name: '', levels: 'standard' }] })}><Plus size={15} />添加模型</button>
        </div>
      </div>
    </div>
    <footer className="dialog-actions">
      {error && <span role="alert">{error}</span>}
      <button className="plain" onClick={close}>取消</button><button className="primary" onClick={submit}>保存并使用</button>
    </footer>
  </Modal>
}
