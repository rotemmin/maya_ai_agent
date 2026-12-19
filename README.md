# Maya AI Agent

An AI agent that monitors new filings on [Maya](https://maya.tase.co.il), the Tel Aviv Stock Exchange (TASE) disclosure system, filters out regulatory noise, analyzes the remaining filings with Google Gemini, and sends only the material ones to Telegram as short, structured analyst notes.

Hundreds of filings are published on Maya every day, and most of them are technical or bureaucratic. The agent reads them so I don't have to, and surfaces only the ones that can actually move a company's value.

## How it works

```mermaid
flowchart LR
    A[Maya filings feed] -->|Playwright| B[New filings]
    B --> C{Seen before?}
    C -->|yes| X[Skip]
    C -->|no| D{Rule-based blacklist}
    D -->|known noise| X
    D -->|candidate| E[Fetch full filing text]
    E --> F[Batch analysis with Gemini 2.5 Flash<br/>structured JSON output]
    F --> G{Importance >= 4<br/>and not noise?}
    G -->|yes| H[Telegram alert]
    G -->|no| I[Saved to history only]
```

1. **Collect.** A headless Chromium browser (Playwright) opens the Maya feed and captures the JSON response of its reports API.
2. **Deduplicate.** Each filing ID is checked against a local history file, so nothing is analyzed or sent twice.
3. **Rule-based filter.** Titles that match a curated blacklist of known technical filing types (trustee reports, index weight changes, ETF parameters and more) are dropped before they reach the model, which saves API calls.
4. **Fetch.** The full HTML of each remaining filing is downloaded and converted to clean text with BeautifulSoup.
5. **Analyze.** All filings in the round are sent to Gemini 2.5 Flash in a single batch request. The model returns JSON that is validated against a Pydantic schema, with fields for:
   - an importance score from 1 to 5, based on explicit scoring rules in the prompt
   - a regulatory-noise flag
   - a one-sentence summary of what actually happened
   - the actor, the specific action and the financial volume
   - transaction details and the economic meaning for investors
6. **Notify.** Filings scored 4 or 5 that are not flagged as noise are sent to Telegram with a link to the full filing. Everything else is kept in the history file.

## Reliability

- **Retry with backoff** when the Gemini API is overloaded (HTTP 503).
- **Failed filings are not lost.** They are marked as failed and added to the next round's batch.
- **History cleanup.** Records older than 14 days are removed automatically, except failed ones.
- **Quiet hours.** No scanning between 01:00 and 07:00 Israel time.
- **Heartbeat messages** to Telegram report each round's result, including rounds with no new filings and errors.

## Prompt design

The analyst prompt went through several versions (see [`oldPrompts.txt`](oldPrompts.txt)). Each iteration tightened the output:

- explicit scoring rules for each importance level, instead of a general instruction
- a hard rule against inventing data: missing fields must stay empty
- a ban on generic advice and clichés in the insight field
- a schema that separates the summary, actor, action and financial volume, so the alert is easy to scan

## Example alert

```
🚨 Material filing: <Company>
📋 Subject: <what happened, in one sentence>
🔥 Importance: 4/5

👤 Actor: <who acted>
⚙️ Action: <what exactly was done>
💰 Volume: <amount or holding %>

💡 Analyst insight: <economic meaning for investors>

🏷️ Tags: <categories>
🔗 Full filing on Maya
```

Alerts are written in Hebrew, like the filings themselves.

## Tech stack

Python · Google Gemini API (`google-genai`) · Pydantic · Playwright · BeautifulSoup · Telegram Bot API · GitHub Actions

## Running it

### On GitHub Actions

The workflow in [`.github/workflows/run_bot.yml`](.github/workflows/run_bot.yml) installs the dependencies and Chromium, restores the history file from the Actions cache, runs one round and saves the cache again. The agent is designed to run on a schedule, one round per hour.

Add these repository secrets: `GEMINI_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `USER_AGENT`.

### Locally

Requires Python 3.10 or later.

```bash
git clone https://github.com/rotemmin/maya_ai_agent.git
cd maya_ai_agent
pip install -r requirements.txt
playwright install chromium
```

Create a `.env` file:

```
GEMINI_API_KEY=your_gemini_key
TELEGRAM_BOT_TOKEN=your_bot_token
TELEGRAM_CHAT_ID=your_chat_id
USER_AGENT=a_browser_user_agent_string
```

Run one round:

```bash
python hourlyBot.py
```

## Disclaimer

This is a personal project for information purposes only. It is not investment advice.
