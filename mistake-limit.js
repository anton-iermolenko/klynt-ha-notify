import { spawn } from "node:child_process";

let cli = false;

export default {
  name: "cline-ha-notify-mistake-limit",
  manifest: { capabilities: ["hooks"] },

  setup(_api, context) {
    cli = context?.client?.name === "cline-cli";
  },

  hooks: {
    async afterRun({ snapshot, result }) {
      if (!cli || snapshot.parentAgentId || result.status !== "aborted") return;
      // The file-hook dispatcher drops the abort reason from the run result.
      // The current runtime snapshot still carries it.
      const reason = snapshot.lastError || result.error?.message;
      if (!reason) return;

      const payload = {
        hookName: "session_shutdown",
        reason,
        taskId: snapshot.conversationId || result.runId,
      };

      await new Promise((resolve) => {
        try {
          const child = spawn("cline-ha-notify", [], {
            stdio: ["pipe", "ignore", "ignore"],
            timeout: 4500,
          });
          child.once("error", resolve);
          child.once("close", resolve);
          child.stdin.on("error", () => {});
          child.stdin.end(JSON.stringify(payload));
        } catch {
          resolve();
        }
      });
    },
  },
};
