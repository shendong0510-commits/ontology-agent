import type { CallRecord } from "./ontology.ts";

export interface ActionReference { call: string }
export interface ChatAction { label: string; actionType: string; href: string; unprefilled: string[] }

export function actionFromReceipt(reference: ActionReference, calls: readonly CallRecord[]): ChatAction | undefined {
  const call = calls.find(item => item.id === reference.call);
  if (!call || call.tool !== "preview_action" || call.error || !call.readContext || !call.requestId) return;
  const preview = call.rows[0];
  if (!preview || typeof preview.displayName !== "string" || typeof preview.actionType !== "string"
      || typeof preview.submitHref !== "string" || !Array.isArray(preview.unprefilledParameters)
      || !preview.unprefilledParameters.every((name: unknown) => typeof name === "string")) return;
  return { label: [...preview.displayName].slice(0, 100).join(""), actionType: preview.actionType,
    href: preview.submitHref, unprefilled: [...preview.unprefilledParameters] };
}

export const actionNotice = "尚未执行，需要在平台核对后提交。";
