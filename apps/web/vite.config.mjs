// 同源宿主分别核对工作台和受控行动构建。静态标识均不携带上下文或授权。
import { defineConfig } from 'vite'

/** 由各次构建独立记录可用入口，普通演示包不加标识。 */
function workspaceBuildMarker() {
  let enabled = false
  let actions = false
  return {
    name: 'workspace-build-marker',
    apply: 'build',
    configResolved({ env }) {
      // 与 main.tsx 使用同一份生效的构建变量。开启首问也会开启任务回看。
      enabled = env.VITE_ASK_RUN === '1' && env.VITE_ANSWER_RUN === '1' && env.VITE_REHEARSAL === '1'
      actions = enabled && env.VITE_CONTROLLED_ACTIONS === '1'
    },
    transformIndexHtml() {
      if (!enabled) return
      const tags = [{ tag: 'meta', attrs: { name: 'oa-workspace', content: 'ask-answer-rehearsal-v1' } }]
      if (actions) tags.push({ tag: 'meta', attrs: { name: 'oa-actions', content: 'controlled-actions-v1' } })
      return tags
    },
  }
}

export default defineConfig(({ mode }) => {
  // 公开示例单独构建，入口与同源宿主的构建标记必须一致。
  if (mode === 'workspace') {
    process.env.VITE_ASK_RUN = '1'
    process.env.VITE_ANSWER_RUN = '1'
    process.env.VITE_REHEARSAL = '1'
    process.env.VITE_CONTROLLED_ACTIONS = '0'
  }
  return { plugins: [workspaceBuildMarker()] }
})
