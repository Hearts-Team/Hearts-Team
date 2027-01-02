// 세션의 첫 메시지와 대화 압축 뒤의 첫 메시지를 보낼 때 나에게 온 미처리 PR 요청을 에이전트에게 보여준다.
// Claude Code는 .claude/settings.json, Codex는 .codex/hooks.json이 같은 스크립트를 실행한다.
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";

export default function prInbox(pi: ExtensionAPI): void {
	let shown = false;
	const reset = (): void => {
		shown = false;
	};
	pi.on("session_switch", reset);
	pi.on("session_clear", reset);
	pi.on("session_compact", reset);

	pi.on("before_agent_start", async (_event, ctx) => {
		if (shown || ctx.agent.kind !== "main") return;
		shown = true;
		const args = ["run", "--no-project", "python", "-m", "tools.pr_inbox"];
		const result = await pi.exec("uv", args, { cwd: ctx.cwd, timeout: 30_000 });
		const content = result.code === 0 ? result.stdout.trim() : `PR 요청 확인 실패: ${result.stderr.trim()}`;
		if (content) return { message: { customType: "pr-inbox", content, display: true } };
	});
}
