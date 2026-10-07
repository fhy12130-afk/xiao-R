import { api } from "../api/client";
import type { Approval } from "../api/types.gen";
import { renderApprovalCard } from "../ui/ApprovalCard";

export async function renderInbox(root: HTMLElement): Promise<void> {
  const data = await api.inbox();
  root.replaceChildren();
  const heading = document.createElement("h2");
  heading.textContent = `收件箱（${data.unread}）`;
  root.append(heading);
  for (const approval of data.items) {
    root.append(renderApprovalCard(approval, async (item, decision) => {
      await api.resolveApproval(item.id, decision);
      await renderInbox(root);
    }));
  }
  if (!data.items.length) {
    const empty = document.createElement("p");
    empty.textContent = "没有待处理的主动候选。";
    root.append(empty);
  }
}
