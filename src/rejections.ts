type LegacyVerificationReason = "TIME_CONSTRAINT" | "OBJECT_MISMATCH" | "EVIDENCE_MISMATCH" | "VERIFICATION_FAILED";

export type VerificationReason = LegacyVerificationReason | "SUBMISSION_REJECTED" |
  "INVALID_WINDOW" | "INVALID_FIELD" | "WINDOW_MISMATCH" | "OUTSIDE_WINDOW" |
  "EVIDENCE_INSUFFICIENT" | "INVALID_SOURCE" | "SOURCE_CONTEXT_MISMATCH" |
  "INVALID_CLARIFICATION" | "CANDIDATES_PENDING" | "PRIMARY_KEY_NOT_FOUND";

export type ReportVerification = (reason: VerificationReason, legacy?: LegacyVerificationReason) => void;

export function rejectVerification(report: ReportVerification | undefined, reason: VerificationReason,
  message: string, legacy?: LegacyVerificationReason): string[] {
  report?.(reason, legacy);
  return [message];
}

export type ToolReason = "INVALID_FIELD" | "INVALID_RELATION_PATH" | "INVALID_OBJECT_TYPE" |
  "INVALID_FILTER" | "QUERY_SCOPE_TOO_LARGE" | "INVALID_LOOKUP_TERM" | "CANDIDATES_PENDING" |
  "PRIMARY_KEY_INVALID" | "PRIMARY_KEY_NOT_FOUND" | "PRIMARY_KEY_NOT_UNIQUE" | "PRIMARY_KEY_CHECK_INCOMPLETE" |
  "AS_OF_MISMATCH" | "INVALID_TIME_ARGUMENT" | "READ_CONTEXT_CHANGED" | "CREDENTIAL_IN_ARGUMENTS" |
  "CALL_PENDING" | "DUPLICATE_CALL" | "CALL_NOT_RETRYABLE" | "CALL_RETRY_LIMIT" |
  "STOP_REQUESTED" | "ANSWER_ALREADY_ACCEPTED" | "TOOL_LIMIT_REACHED" | "SUBMISSION_ALREADY_ATTEMPTED";

export class ToolRejection extends Error {
  readonly reasonCode: ToolReason;

  constructor(reasonCode: ToolReason, message: string) {
    super(message);
    this.reasonCode = reasonCode;
  }
}
