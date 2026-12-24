# Cloudflare Cron Trigger (Free Tier)

GitHub Actions' built-in `schedule:` cron is heavily throttled on free runners (actual observed gaps: **4–7 hours** instead of 15 min). This tiny Cloudflare Worker uses **4 of the 5 free Cron Triggers** to fire every job **on time to the minute**:

| Cron (UTC) | Action |
|---|---|
| `*/10 0-16 * * *` | Direct HTTP ping to Cloud Run `/_stcore/health` (6 AM – 10 PM NPT) |
| `*/15 * * * *` | Calls GitHub `workflow_dispatch` on `news_monitor.yml` |
| `5 0,12 * * *` | Calls GitHub `workflow_dispatch` on `apify_bilateral.yml` (05:45 AM & PM NPT) |
| `37 20 * * *` | Calls GitHub `workflow_dispatch` on `retention.yml` (02:22 AM NPT) |

## Deploy (2 minutes)
1. Create a GitHub **Fine-grained Personal Access Token** scoped ONLY to `docgovinda-glitch/nepal-social-monitor` with permission **Actions: Read and write**.
2. Run:
   ```bash
   cd cloudflare_cron
   npx wrangler login
   npx wrangler secret put GH_DISPATCH_TOKEN
   npx wrangler deploy
   ```
   *(You can then optionally remove or relax the redundant `schedule:` blocks inside the GitHub YAML files, keeping them only as backup.)*
