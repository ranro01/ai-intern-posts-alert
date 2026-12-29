# ai-intern-posts-alert

Automated alert bot for **public LinkedIn hiring posts** (`linkedin.com/posts/...`) and **high-paying AI/ML internships** (Bengaluru/India onsite, Remote, and Global) running every 6 hours on GitHub Actions.

- Uses **Serper.dev** (2,500 free Google searches, no credit card) to index recent public LinkedIn hiring posts from the past 24 hours (`tbs: "qdr:d"`), without risking your LinkedIn account.
- Uses **python-jobspy** across India and Global Remote boards, filtering out unpaid roles and structured India stipends under ₹30,000/month.
- Emails a single HTML digest (LinkedIn posts highlighted at the top) via Gmail SMTP and deduplicates via `seen_jobs.json`.

## Setup (4 GitHub Secrets)

### 1. Get Your Free Serper API Key
1. Go to [https://serper.dev](https://serper.dev) and sign up (free tier includes **2,500 queries**, no credit card required).
2. Copy your **API Key** from the dashboard.

### 2. Add Secrets in GitHub Settings
Open your repository **Settings → Secrets and variables → Actions → New repository secret** and add:
- `SERPER_API_KEY` — Your Serper.dev API key
- `EMAIL_USER` — Your dedicated sender Gmail address
- `EMAIL_PASS` — Your 16-character Gmail App Password
- `EMAIL_TO` — Your personal email address to receive alerts

### 3. Run & Schedule
Go to the **Actions** tab → **AI Intern Posts & High-Pay Alert** → **Run workflow** to test immediately. Runs automatically every 6 hours (`cron: "0 */6 * * *"`), using ~12 Serper credits/day (~208 days on the free tier).
