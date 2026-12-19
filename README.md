# Sunshine Watch Data Feed

Automated weekly public-records snapshot feed for **Sunshine Watch** (`com.laszloindustries.floridawatch`), covering:
- **Escambia County** Board of County Commissioners (votes via CivicClerk, budgets via OpenGov & MyEscambia budget books)
- **City of Pensacola** City Council (votes via CivicClerk/Legistar, budgets via OpenGov & City of Pensacola budget books)

## Live Feed (GitHub Pages)
- Index: `https://tttlllbbb111-ship-it.github.io/sunshine-watch-data/index.json`
- Escambia Votes: `https://tttlllbbb111-ship-it.github.io/sunshine-watch-data/escambia.votes.json`
- Escambia Budget: `https://tttlllbbb111-ship-it.github.io/sunshine-watch-data/escambia.budget.json`
- Pensacola Votes: `https://tttlllbbb111-ship-it.github.io/sunshine-watch-data/pensacola.votes.json`
- Pensacola Budget: `https://tttlllbbb111-ship-it.github.io/sunshine-watch-data/pensacola.budget.json`

## Automation
GitHub Actions (`.github/workflows/update-data.yml`) runs every Monday at 09:00 UTC (03:00 AM CT) and can also be triggered manually via **Actions -> Update Sunshine Watch Data -> Run workflow**.
