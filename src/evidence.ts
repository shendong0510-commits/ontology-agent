import type { CallRecord } from "./ontology.ts";

const decimalPattern = /^[+-]?\d+(?:\.\d+)?$/;
const iso = "\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}(?:\\.\\d+)?(?:Z|[+-]\\d{2}:\\d{2})";
const instantPattern = new RegExp(`^${iso}$`, "i");
function record(value: unknown): Record<string, unknown> | undefined {
  if (value && typeof value === "object" && !Array.isArray(value)) return value as Record<string, unknown>;
}

function decimal(value: string): string {
  const [integer, fraction = ""] = value.replace(/^[+-]/, "").split(".");
  const whole = integer.replace(/^0+(?=\d)/, "");
  const rest = fraction.replace(/0+$/, "");
  const sign = value.startsWith("-") && (whole !== "0" || rest) ? "-" : "";
  return sign + whole + (rest ? `.${rest}` : "");
}

function instant(text: string): string {
  const fraction = text.match(/\.(\d{4,})/)?.[1].slice(3).replace(/0+$/, "") ?? "";
  return `${Date.parse(text)}/${fraction}`;
}

function equivalent(key: string, claimed: unknown, actual: unknown): boolean {
  const ref = record(claimed);
  if (typeof ref?.primaryKey === "string" && typeof ref.objectType === "string") {
    const source = record(actual);
    return source?.primaryKey === ref.primaryKey && source.objectType === ref.objectType;
  }
  if (typeof claimed === "string" && typeof actual === "string") {
    if (instantPattern.test(claimed) && instantPattern.test(actual)) {
      return Number.isFinite(Date.parse(claimed)) && instant(claimed) === instant(actual);
    }
    const quantity = key.endsWith("Quantity") || key === "remainingShortage";
    if (quantity && decimalPattern.test(claimed) && decimalPattern.test(actual)) {
      return decimal(claimed) === decimal(actual);
    }
  }
  return claimed === actual;
}

export function validateEvidence(answer: unknown, calls: readonly CallRecord[]): string[] {
  const submission = record(answer);
  if (!submission) return ["答卷必须是对象。"];
  const verdict = submission.verdict;
  const issues: string[] = [];
  function checkRow(reference: unknown, path: string, check: (row: CallRecord["rows"][number], args: CallRecord["arguments"]) => void) {
    const ref = record(reference);
    const call = calls.find(call => call.id === ref?.call);
    const row = typeof ref?.row === "number" && Number.isInteger(ref.row) ? call?.rows[ref.row] : undefined;
    if (row && call) {
      check(row, call.arguments);
    } else issues.push(`${path} 找不到对应的调用返回行。`);
  }

  function checkClaim(value: unknown, path: string, topLevel = true) {
    if (Array.isArray(value)) {
      value.forEach((item, index) => checkClaim(item, `${path}.${index}`, false));
      return;
    }
    const claim = record(value);
    if (!claim || !Object.hasOwn(claim, "evidence")) return;
    const { evidence, ...fields } = claim;
    if (Array.isArray(evidence) && Array.isArray(fields.candidates)) {
      const candidates = fields.candidates;
      if (candidates.length !== evidence.length) issues.push(`${path} 的候选与引用数量不同。`);
      evidence.forEach((reference, index) => {
        checkRow(reference, `${path}.evidence.${index}`, row => {
          if (!equivalent("", candidates[index], row)) issues.push(`${path}.candidates.${index} 与所引行不符。`);
        });
      });
      return;
    }
    checkRow(evidence, `${path}.evidence`, (row, args) => {
      if (topLevel && typeof verdict === "string" && typeof row.status === "string" && verdict !== row.status) {
        issues.push(`${path} 所引行的状态与 verdict 不符。`);
      }
      for (const [key, claimed] of Object.entries(fields)) {
        if (equivalent(key, claimed, row[key])) continue;
        // Some tools return the object being examined in the call inputs only.
        const primaryKey = record(claimed)?.primaryKey;
        if (!Object.hasOwn(row, key) && typeof primaryKey === "string" && args[key] === primaryKey) continue;
        if (claimed === null && row.status === "insufficient" && verdict === row.status && key.endsWith("Quantity")) continue;
        issues.push(`${path}.${key} 与所引行不符。`);
      }
    });
  }
  for (const [key, value] of Object.entries(submission)) checkClaim(value, key);

  const recommendation = record(submission.recommendation);
  if (recommendation && Array.isArray(submission.options) && !submission.options.some(option =>
    Object.entries(recommendation).every(([key, value]) => equivalent(key, value, record(option)?.[key]))
  )) issues.push("recommendation 须指向答卷里有引用的选项。");

  return issues;
}
