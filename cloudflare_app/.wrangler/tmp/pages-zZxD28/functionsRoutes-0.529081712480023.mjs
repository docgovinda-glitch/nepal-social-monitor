import { onRequest as __api___route___js_onRequest } from "/Users/pobpkf/.gemini/antigravity/scratch/nepal-social-monitor/cloudflare_app/functions/api/[[route]].js"

export const routes = [
    {
      routePath: "/api/:route*",
      mountPath: "/api",
      method: "",
      middlewares: [],
      modules: [__api___route___js_onRequest],
    },
  ]