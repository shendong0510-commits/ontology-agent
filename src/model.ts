import { resolve } from "node:path";
import { pathToFileURL } from "node:url";
import {
  createModels, createProvider, envApiKeyAuth, fauxAssistantMessage, fauxProvider, fauxToolCall, type FauxResponseStep,
} from "@earendil-works/pi-ai";
import { openAICompletionsApi } from "@earendil-works/pi-ai/api/openai-completions.lazy";
import { deepseekProvider } from "@earendil-works/pi-ai/providers/deepseek";
import type { ThinkingLevel } from "@earendil-works/pi-agent-core";

const defaultModel = "deepseek/deepseek-v4-flash";

export function configuredModel(override?: string): string {
  return override ?? process.env.ONTOLOGY_AGENT_MODEL ?? defaultModel;
}

export function installedModels() {
  const provider = deepseekProvider();
  return provider.getModels().map(model => ({
    id: `${provider.id}/${model.id}`,
    name: model.name,
  }));
}

export async function selectModel(spec: string, effort?: ThinkingLevel) {
  const slash = spec.indexOf("/");
  if (slash < 1 || slash === spec.length - 1) throw new Error("模型格式应为 提供方/模型。");
  const provider = spec.slice(0, slash);
  const id = spec.slice(slash + 1);
  const models = createModels();
  const streamFn = models.streamSimple.bind(models);

  if (provider === "fake") {
    const { default: script } = await import(pathToFileURL(resolve(id)).href);
    const steps: FauxResponseStep[] = typeof script === "function"
      ? script({ fauxAssistantMessage, fauxToolCall })
      : script;
    if (!Array.isArray(steps)) throw new Error("faux 脚本应导出响应数组或返回响应数组的函数。");
    const faux = fauxProvider();
    faux.setResponses(steps);
    models.setProvider(faux.provider);
    return { model: faux.getModel(), streamFn };
  }

  if (provider === "openaiCompatible") {
    const baseUrl = process.env.ONTOLOGY_AGENT_GATEWAY_URL;
    if (!baseUrl || !process.env.ONTOLOGY_AGENT_GATEWAY_KEY) throw new Error("缺少兼容网关的服务地址或密钥。");
    const gateway = createProvider({
      id: provider, name: "OpenAI 兼容接口", baseUrl,
      auth: { apiKey: envApiKeyAuth("问答网关密钥", ["ONTOLOGY_AGENT_GATEWAY_KEY"]) },
      api: openAICompletionsApi(),
      models: [{
        id, name: id, provider, baseUrl, api: "openai-completions" as const,
        input: ["text"], reasoning: effort !== undefined, contextWindow: 32768, maxTokens: 4096,
        ...(effort !== undefined && { thinkingLevelMap: { off: "none", xhigh: "xhigh", max: "max" } }),
        cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
        // Gateways may implement the original chat protocol without newer optional parameters.
        compat: { supportsDeveloperRole: false, supportsStore: false, supportsReasoningEffort: effort !== undefined,
          ...(effort !== undefined && { thinkingFormat: "openai" as const }),
          supportsUsageInStreaming: false, maxTokensField: "max_tokens" },
      }],
    });
    models.setProvider(gateway);
    return { model: gateway.getModels()[0], streamFn };
  }
  if (provider !== "deepseek") throw new Error("不支持的问答模型提供方。");
  models.setProvider(deepseekProvider());
  // Older profiles name V4 Flash explicitly. pi-ai 1.7 registers Flash under its rolling ID.
  const model = models.getModel(provider, id)
    ?? (id === "deepseek-v4-flash" ? models.getModel(provider, "deepseek-flash") : undefined);
  if (!model) throw new Error("pi-ai 未登记这个 DeepSeek 模型。用 node src/cli.ts models 查看可用 ID。");
  // DeepSeek added low effort to V4 Pro after pi-ai 1.7 froze its catalog.
  // Without this override Pi silently promotes a low request to high.
  return { model: model.id === "deepseek-v4-pro"
    ? { ...model, thinkingLevelMap: { ...model.thinkingLevelMap, low: "low" } } : model, streamFn };
}
