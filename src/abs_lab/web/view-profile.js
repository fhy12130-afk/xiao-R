// 画像：秘书从你明确说过的话和你对提醒的反应里总结出的习惯。每一条都要你确认才生效。
import { del, get, patch, post } from "./api.js";
import { confirmDialog } from "./dialog.js";
import { DOMAIN } from "./format.js";
import { changed, dedupeCards, on } from "./store.js";
import { btn, busy, empty, h, pageHead, toast } from "./ui.js";

export async function mount(root) {
  const pause = h("input", { type: "checkbox", class: "switch", role: "switch", id: "learn-pause" });
  const body = h("div", { class: "page-body" });
  root.append(pageHead("画像", h("span", { class: "grow" }),
    h("label", { class: "set-inline", for: "learn-pause" }, h("span", { text: "暂停学习" }), pause)), body);

  pause.addEventListener("change", async () => {
    try {
      await post("/profile/pause", { paused: pause.checked });
      toast(pause.checked ? "已暂停学习，不会再提出新的画像建议。" : "已恢复学习。");
    } catch (error) {
      pause.checked = !pause.checked;
      toast(error.message, { tone: "error" });
    }
  });

  async function render() {
    const [profile, inbox] = await Promise.all([get("/profile"), get("/inbox")]);
    pause.checked = Boolean(profile.learning_paused);
    const proposals = dedupeCards(inbox.items.filter((c) => c.kind === "profile"));
    const traits = profile.items.filter((t) => ["active", "paused"].includes(t.status));
    const out = [];
    if (proposals.length) out.push(h("section", { class: "stack" }, h("h2", { class: "group-title", text: "等你确认的建议" }),
      proposals.map(proposal)));
    const domains = [...new Set(traits.map((t) => t.domain))];
    for (const d of domains) out.push(h("section", {}, h("h2", { class: "group-title", text: DOMAIN[d] || d }),
      traits.filter((t) => t.domain === d).map(trait)));
    body.replaceChildren(h("div", { class: "stack narrow" }, out.length ? out
      : empty("秘书还没有总结出你的习惯", "它只从你明确说过的话、你对提醒的反应里学习。每条建议都要你确认后才会影响提醒时间和说话方式。"),
    h("p", { class: "note", text: "画像不会推断健康、宗教、政治倾向、性取向、民族和财务这些类别。" })));
  }

  function proposal(c) {
    const slip = h("section", { class: "slip" }, h("p", { class: "slip-title", text: c.detail }),
      h("p", { class: "slip-why", text: c.reason }),
      h("div", { class: "slip-foot" }, h("div", { class: "row-actions" },
        btn("采纳", busy(() => decide(c, "approve")), { kind: "primary" }), btn("不采纳", busy(() => decide(c, "reject"))))));
    return slip;
  }

  async function decide(c, decision) {
    await post(`/approvals/${c.id}`, { decision });
    toast(decision === "approve" ? "已采纳。" : "不采纳。30 天内不会再提同样的建议。");
    await changed();
  }

  function trait(t) {
    const origin = t.origin === "explicit" ? "你明确说过" : `根据行为推断，把握 ${Math.round(t.confidence * 100)}%`;
    return h("div", { class: "row plain trait" },
      h("div", { class: "stack", style: null }, h("span", { class: "row-title", text: t.statement }),
        h("span", { class: "row-sub" }, h("span", { text: origin }), t.status === "paused" ? h("span", { text: "已暂停" }) : null)),
      h("div", { class: "row-actions" },
        btn(t.status === "paused" ? "恢复" : "暂停", busy(async () => {
          if (t.status === "paused") await patch(`/profile/traits/${t.id}`, { status: "active" });
          else await post(`/profile/traits/${t.id}/pause`);
          await changed();
        })),
        btn("删除", busy(async () => {
          const ok = await confirmDialog({ title: "删除这条画像？", confirmLabel: "删除", danger: true,
            body: `「${t.statement}」\n\n删除后，它对提醒时间和说话方式的影响会一起消失。` });
          if (!ok) return;
          await del(`/profile/traits/${t.id}`);
          toast("已删除。");
          await changed();
        }), { kind: "danger" })));
  }

  await render();
  return { unmount: on("data", render) };
}
