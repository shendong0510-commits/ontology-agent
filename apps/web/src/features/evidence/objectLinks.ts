// 只核对服务端交付的完整地址。原件编号、显示文本和当前页面地址都不能用于生成链接。
const locator = '{locator}'
const address = /^https:\/\/[a-z0-9.-]+(?::[1-9][0-9]{0,4})?\/(?:[a-zA-Z0-9_-]+\/)*[a-zA-Z0-9_-]{1,128}$/

/** 每份只读详情只取一次宿主声明。缺失或重复时不采用任何一项。 */
export function objectTemplate() {
  if (typeof document === 'undefined') return
  const entries = document.head.querySelectorAll<HTMLMetaElement>('meta[name="oa-object-template"]')
  if (entries.length === 1) return entries[0].content
}

/** 固定 HTTPS 路径和单段公开别名。拒绝用户信息、重写路径、转义字符和附加参数。 */
export function objectAddress(value: unknown): value is string {
  if (typeof value !== 'string' || !address.test(value)) return false
  try {
    const url = new URL(value)
    return url.href === value && url.hostname.split('.').every(label => /^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$/.test(label))
  } catch {
    return false
  }
}

/** 唯一可信模板由同源宿主注入。比较到最后一个斜杠，避免相似主机名或路径前缀互相冒用。 */
export function platformObject(url: string | undefined, template: string | undefined) {
  if (template?.endsWith('/' + locator) && objectAddress(url)
    && url.slice(0, url.lastIndexOf('/') + 1) === template.slice(0, -locator.length)) return url
}
