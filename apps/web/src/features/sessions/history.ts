// 区分启动页、未发出的草稿和已经有消息的会话，导航和搜索共用同一份列表。
import type { Conversation } from '../../shared/model'

/** 新建时不复制已打开会话的消息和引用。 */
export function blankSession(): Conversation {
  return { id: crypto.randomUUID(), title: '新对话', turns: [] }
}

/** 空白页由“新建对话”表示。离开时只保留有内容的草稿，不改写原始输入。 */
export function historyFor(sessions: Conversation[], active: string): Conversation[] {
  return sessions.flatMap(c => {
    if (c.turns.length) return [c]
    const draft = c.draft?.trim()
    return c.id !== active && draft ? [{ ...c, title: '草稿 · ' + draft }] : []
  })
}
