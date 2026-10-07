import type { Approval } from "../api/types.gen";

export type ApprovalAction = (approval: Approval, decision: "approve" | "reject" | "edit") => void;

/** Safe DOM card:正文通过 textContent 写入，敏感内容只显示标题和风险提示。 */
export function renderApprovalCard(approval: Approval, act: ApprovalAction): HTMLElement {
  const card = document.createElement("article");
  card.className = `approval-card risk-${approval.risk}`;
  const title = document.createElement("h3");
  title.textContent = approval.title;
  card.append(title);
  const reason = document.createElement("p");
  reason.className = "approval-reason";
  reason.textContent = approval.reason;
  card.append(reason);
  if (approval.risk === "high" || approval.risk === "critical") {
    const warning = document.createElement("p");
    warning.className = "approval-warning";
    warning.textContent = "高风险内容需要明确点击确认，按回车不会确认。";
    card.append(warning);
  } else {
    const detail = document.createElement("p");
    detail.textContent = approval.detail;
    card.append(detail);
  }
  const actions = document.createElement("div");
  actions.className = "approval-actions";
  for (const [label, decision] of [["保存", "approve"], ["忽略", "reject"]] as const) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label;
    button.onclick = () => act(approval, decision);
    actions.append(button);
  }
  card.append(actions);
  return card;
}
