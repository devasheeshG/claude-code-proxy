# Current model rollout

- [x] Check official provider model IDs, access requirements, and prices.
- [x] Update model catalogs, dashboard options, environment examples, and API-equivalent pricing.
- [x] Verify routing, model permissions, defaults, failover, and accounting.
- [x] Commit and push the tested changes.
- [x] Deploy with blue-green promotion and independent availability probes.
- [x] Verify live model options and deployed health.

Validation: full backend suite 224 passed; 13 new-model regressions passed (including two cache-write boundary cases added after the full suite was collected). Frontend lint and production build passed; changed Python files pass Ruff checks and formatting.

Deployment: source commit `544c732` pushed to `origin/main`, then promoted green with `scripts/blue-green.sh`. Public API health and frontend both returned 200 from green; authenticated model options include all four new IDs; anonymous access remains 401. The independent probe recorded 249 requests with 10 failures (short DNS/connect/request timeouts); the final checks were healthy. The deployment script reported 231 probes with 8 failures, ending at 200. Production Claude inference remains unverified because its pool has no accounts.
