// 连接和模型是本地演示元数据。表单没有密钥持久化字段，也不构造任何网络请求。
export const levels = {
  standard: ['低', '中', '高'],
  extended: ['低', '中', '高', '极高'],
  fixed: ['默认'],
}
export type LevelSet = keyof typeof levels
export interface Model { name: string; levels: LevelSet }
export interface Connection { id: string; name: string; url: string; models: Model[] }
export interface Selection { connection: Connection; model: Model; effort: string }

export const preset: Connection[] = [
  { id: 'openai', name: 'OpenAI', url: 'https://api.openai.com/v1', models: [
    { name: 'GPT-5.4', levels: 'extended' }, { name: 'GPT-5 mini', levels: 'standard' },
  ] },
  { id: 'local', name: '本地服务', url: 'http://localhost:11434/v1', models: [
    { name: 'Qwen3', levels: 'fixed' },
  ] },
]

/** 更换模型或连接后只保留双方共有的推理档位。 */
export function select(connection: Connection, model = connection.models[0], effort = '中'): Selection {
  const options = levels[model.levels]
  const fallback = options.includes('中') ? '中' : options[0]
  return { connection, model, effort: options.includes(effort) ? effort : fallback }
}

/** 不在 URL 中夹带用户信息、访问令牌参数或片段。 */
export function validate(item: Connection, existing: Connection[]) {
  if (!item.name.trim()) return '请填写连接名称。'
  if (existing.some(c => c.id !== item.id && c.name.toLowerCase() === item.name.trim().toLowerCase()))
    return '连接名称已存在，请换一个名称。'
  try {
    const url = new URL(item.url)
    if (!['https:', 'http:'].includes(url.protocol) || url.username || url.password || url.search || url.hash)
      return '请使用不含账号、参数或片段的 HTTP 或 HTTPS 地址。'
  } catch { return '请填写完整的 API 地址，包含 http:// 或 https://。' }
  const names = item.models.map(m => m.name.trim().toLowerCase())
  if (!names.length || names.includes('')) return '请填写每一行的模型名称。'
  if (names.length !== new Set(names).size) return '同一连接下的模型名称不能重复。'
}
