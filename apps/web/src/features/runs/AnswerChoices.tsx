// 选项和完整改写共用一次确认与查证。输入或切换选项仅更新本页，不触发提交。
import { validAnswer } from './ask'
import { Scope } from '../sessions/Choices'
import type { Waiting } from './read'

const messages = {
  sending: '正在提交答复…',
  invalid: '这个选项未通过校验，请核对后重新选择。',
  unknown: '尚未确认是否已收到答复。可刷新任务查看进度。',
  conflict: '两次提交的答复不一致，请刷新任务后核对。',
  checkInvalid: '查证未通过，仍无法确认答复是否已送达。',
}
export type AnswerState = { value?: string; phase?: keyof typeof messages }

export function AnswerPrompt({ question, original, modelService, ontology, answer, edit, confirm }: {
  question: Waiting['pending']; original?: string; modelService?: string; ontology?: string
  answer: AnswerState; edit: (value: string) => void
  confirm: (value: string) => void
}) {
  const { phase } = answer
  const { choices } = question
  const value = answer.value ?? (choices ? '' : original ?? '')
  const locked = !!phase && phase !== 'invalid'
  const checking = locked && phase !== 'sending'
  // 同键异参仍须锁定原提交，但已查明的冲突只提示核对，不预告丢失查证信息。
  const unresolved = phase === 'unknown' || phase === 'checkInvalid'
  const blocked = !crypto.randomUUID
  const service = !locked && !blocked && modelService
  const notice = phase === 'invalid' && !choices ? '问题未通过校验，请检查是否已完整改写。' : phase && messages[phase]
  return <div className="answer-choices">
    <fieldset disabled={locked || blocked}>
      <legend>{question.prompt}</legend>
      {choices ? choices.map(item => <label key={item.choiceId}>
        <input type="radio" name="answer" autoComplete="off" checked={value === item.choiceId}
          onChange={() => edit(item.choiceId)} />
        <span>{item.label}</span>
      </label>) : <>
        <p id="restate-hint" className="process">请写出完整问题。我会按新问法重新核对，沿用原观察时点。</p>
        <div className="composer">
          <textarea rows={3} autoComplete="off" aria-label="改写问题" aria-describedby="restate-hint"
            placeholder="输入改写后的完整问题" value={value} onChange={e => edit(e.target.value)} />
        </div>
        {/* 改写沿用原任务时间，不能引入下一问的宿主条件。 */}
        {service && <div className="caption ask-context"><Scope ontology={ontology} service={service} /></div>}
      </>}
    </fieldset>
    <p role="status" className="process">{blocked ? '当前环境无法安全提交答复。' : notice}</p>
    {unresolved && <p className="process">查证会重发原答复。离开或刷新页面后，将无法查证这次提交。</p>}
    {/* 查证沿用原键和原正文，当前投影即使收回某个选项，也不能代选或改交另一项。 */}
    <button className="primary" disabled={blocked || (!checking && !validAnswer(question, value, original)) || phase === 'sending'}
      onClick={() => confirm(value)}>
      {checking ? '查证提交结果' : choices ? '确认选择' : '确认改写'}
    </button>
  </div>
}
