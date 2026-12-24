/**
 * Cloudflare Worker Cron Trigger for Nepal Social Monitor (free tier).
 *
 * Replaces throttled GitHub Actions `schedule:` crons (which lag 4-7 hours on free runners)
 * with exact-minute dispatches via GitHub REST API (`workflow_dispatch`) and direct
 * Cloud Run keep-warm pings.
 *
 * Required Wrangler secret:
 *   wrangler secret put GH_DISPATCH_TOKEN   (fine-grained PAT with Actions: Read & write on this repo)
 */

const DEFAULT_REPO = "docgovinda-glitch/nepal-social-monitor";
const DEFAULT_HEALTH_URL = "https://nepal-social-monitor-xbqjedjxpq-uc.a.run.app/_stcore/health";

async function dispatchWorkflow(env, workflowFile, inputs = {}) {
  const repo = env.GITHUB_REPO || DEFAULT_REPO;
  const url = `https://api.github.com/repos/${repo}/actions/workflows/${workflowFile}/dispatches`;
  const resp = await fetch(url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.GH_DISPATCH_TOKEN}`,
      Accept: "application/vnd.github+json",
      "Content-Type": "application/json",
      "User-Agent": "nepal-monitor-cron-worker",
      "X-GitHub-Api-Version": "2022-11-28",
    },
    body: JSON.stringify({ ref: "main", inputs }),
  });
  console.log(`dispatch ${workflowFile} -> HTTP ${resp.status}`);
  return resp.status;
}

async function pingCloudRun(env) {
  const url = env.CLOUD_RUN_HEALTH_URL || DEFAULT_HEALTH_URL;
  const resp = await fetch(url, { method: "GET" });
  console.log(`keep-warm ping -> HTTP ${resp.status}`);
  return resp.status;
}

export default {
  async scheduled(event, env, ctx) {
    const cron = event.cron;
    const tasks = [];

    // 1. Keep Cloud Run warm every 10 min, 06:00-22:00 NPT (00:15-16:15 UTC)
    if (cron === "*/10 0-16 * * *") {
      tasks.push(pingCloudRun(env));
    }

    // 2. Dispatch news + free social monitor every 15 min
    if (cron === "*/15 * * * *" && env.GH_DISPATCH_TOKEN) {
      tasks.push(dispatchWorkflow(env, "news_monitor.yml"));
    }

    // 3. Dispatch budget-guarded Apify 5-axis bilateral sync twice daily (00:05 & 12:05 UTC)
    if (cron === "5 0,12 * * *" && env.GH_DISPATCH_TOKEN) {
      tasks.push(dispatchWorkflow(env, "apify_bilateral.yml"));
    }

    // 4. Dispatch nightly DB retention at 02:22 AM NPT (20:37 UTC)
    if (cron === "37 20 * * *" && env.GH_DISPATCH_TOKEN) {
      tasks.push(dispatchWorkflow(env, "retention.yml", { dry_run: "false", days: "90" }));
    }

    ctx.waitUntil(Promise.allSettled(tasks));
  },

  async fetch() {
    return new Response("Nepal Social Monitor cron worker OK", { status: 200 });
  },
};
