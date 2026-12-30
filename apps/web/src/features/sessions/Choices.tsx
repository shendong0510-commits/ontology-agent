// 选择下一问的获准组合并展示新任务的宿主条件。历史任务的选择不参与菜单。
import { useState } from 'react'
import { Boxes, Check, ChevronDown } from 'lucide-react'
import { Close, Modal, Picker } from '../../shared/ui'
import { ModelNotice } from '../runs/Composer'
import { contextPreview } from '../runs/displayTime'
import type { Profile } from '../runs/read'
import { forModel } from './directory'
import type { History } from './Workspace'

const levels = new Map([
  ['none', '关闭'], ['minimal', '最低'], ['low', '低'], ['medium', '中等'], ['high', '高'], ['xhigh', '极高'],
])
const level = (effort: string) => levels.get(effort) ?? effort

export function profileLabel(profile: Profile) {
  return profile.model + ' · 推理 ' + level(profile.effort)
}

/** 模型和档位只改变同一个公开标识。只有一项时也能展开核对当前选择。 */
export function ProfileChoices({ history }: { history: NonNullable<History> }) {
  const { menu, profile, choose } = history
  const profiles = menu?.profiles
  if (!profiles || !profile) return null
  const models = [...new Set(profiles.map(p => p.model))]
  const efforts = profiles.filter(p => p.model === profile.model)
  function pick(p: Profile, close: () => void) { choose(p.profileId); close() }
  const effort = '推理 ' + level(profile.effort)
  return <>
    <Picker title={'选择模型，当前 ' + profile.model} activeClass="model-picker"
      trigger={<><span className="ell">{profile.model}</span><ChevronDown size={13} /></>}>
      {close => <><h3>模型</h3>
        {models.map(name => <button key={name} className="opt" aria-pressed={name === profile.model}
          onClick={() => pick(forModel(profiles, name, profile.effort, menu.defaultProfileId), close)}>
          <span>{name}</span>{name === profile.model && <Check size={15} />}
        </button>)}
        {models.length === 1 && <p>没有其他可选模型。</p>}
      </>}
    </Picker>
    <Picker title={'推理档位，当前 ' + level(profile.effort)} activeClass="effort-picker"
      trigger={<><span className="ell">{effort}</span><ChevronDown size={13} /></>}>
      {close => <><h3>推理档位</h3>
        {efforts.map(p => <button key={p.profileId} className="opt"
          aria-pressed={p.profileId === profile.profileId} onClick={() => pick(p, close)}>
          {level(p.effort)}{p.profileId === profile.profileId && <Check size={15} />}
        </button>)}
        {efforts.length === 1 && <p>此模型没有其他档位。</p>}
      </>}
    </Picker>
  </>
}

/** 只显示调用处提供的条件。澄清时没有新任务时间，仍可单独查看模型外发范围。 */
export function Scope({ ontology, context = {}, rehearsal = false, service }: {
  ontology?: string; context?: Readonly<Record<string, string>>; rehearsal?: boolean; service?: string
}) {
  const [open, setOpen] = useState(false)
  const conditions = contextPreview(context, rehearsal)
  // 旧宿主或目录读取失败时仍需提供入口，不从模型服务名猜测本体。
  if (!ontology && !conditions.length && !service) return null
  const time = conditions.find(c => c.name === 'asOf')
  return <>
    <button className="scope-pill" title="查看本体与数据范围" aria-haspopup="dialog"
      aria-description={service ? '含模型外发说明' : undefined} onClick={() => setOpen(true)}>
      <Boxes size={14} /><span className="ell">{ontology ?? '本次范围'}</span><ChevronDown size={13} />
    </button>
    {time && <span className="as-of">{time.text}</span>}
    {open && <Modal label="本体与数据范围" styleName="scope-dialog" onClose={() => setOpen(false)}>
      <header className="dialog-title"><h2>本体与数据范围</h2><Close onClick={() => setOpen(false)} /></header>
      <div className="scope-info">
        {ontology && <strong><Boxes size={19} />{ontology}</strong>}
        {conditions.map(c => <p key={c.name}>{c.text}</p>)}
        {service && <ModelNotice service={service} />}
      </div>
    </Modal>}
  </>
}
