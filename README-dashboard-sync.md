# Fuxian dashboard sync scripts

Pull daily sales / ads from Shopee, TikTok, Lazada and Facebook and push them to the
Fuxian dashboard (https://fuxian-dashboard-delta.vercel.app, repo `fuxian-dashboard`).

Lives in `~/Fahsai/automation/` on the Mac mini and runs from launchd
(copies of the jobs in `dashboard-launchd/`, live ones in `~/Library/LaunchAgents/`).
Only these files are tracked; the rest of `automation/` is ignored on purpose.
Secrets are read at runtime (`sync_security.py`) and are not in this repo.
