# Telegram Code-Gen Bot — Deployment & Operations Guide

> **Stack**: Google Cloud Functions (Gen2, Python 3.11) · Telegram Bot API · HuggingFace Inference API (Mistral-7B-Instruct) · PyGithub

---

## Table of Contents

1. [Architecture Overview](#1-architecture-overview)
2. [Prerequisites](#2-prerequisites)
3. [Environment Variables](#3-environment-variables)
4. [Local Setup](#4-local-setup)
5. [Deploy to Google Cloud Functions](#5-deploy-to-google-cloud-functions)
6. [Register the Telegram Webhook](#6-register-the-telegram-webhook)
7. [Usage Examples](#7-usage-examples)
8. [Smoke Test](#8-smoke-test)
9. [Operational Notes](#9-operational-notes)
10. [Troubleshooting](#10-troubleshooting)

---

## 1. Architecture Overview

```
TelegramUser
    │  /generate <password> | <instruction>
    ▼
Telegram Webhook (POST)
    │
    ▼
Cloud Function HTTP Endpoint  ──► validateCmd ──► HuggingFace Inference API
                                                        │
                                                        ▼
                                                  parseOutput
                                                        │
                                                        ▼
                                                  PyGithub (create/update file)
                                                        │
                                                        ▼
                                              Send result back to Telegram chat
```

**Data flow summary**

| Step | What happens |
|------|-------------|
| 1 | Telegram delivers a webhook POST to the Cloud Function URL |
| 2 | Function validates request shape & extracts the `/generate` command |
| 3 | Secret password is checked against `BOT_SECRET_PASSWORD` |
| 4 | Function sends a structured prompt to HuggingFace Mistral-7B-Instruct |
| 5 | Model output is parsed into `FILE_PATH`, `COMMIT_MSG`, `FILE_CONTENT` |
| 6 | Safety rules reject dangerous paths or oversized content |
| 7 | PyGithub creates or updates the file on the repo's default branch |
| 8 | Telegram receives a success message with file path + commit SHA |

---

## 2. Prerequisites

| Requirement | Notes |
|-------------|-------|
| **Google Cloud project** with billing enabled | Cloud Functions Gen2 requires billing |
| **gcloud CLI** installed & authenticated | `gcloud auth login && gcloud config set project PROJECT_ID` |
| **Telegram Bot Token** | Create via [@BotFather](https://t.me/BotFather) → `/newbot` |
| **GitHub Personal Access Token** | Needs `repo` scope (Settings → Developer settings → Tokens) |
| **HuggingFace API Token** | Free tier is sufficient; [huggingface.co/settings/tokens](https://huggingface.co/settings/tokens) |
| **Target GitHub repository** | Must already exist; note the full name e.g. `your-org/your-repo` |

---

## 3. Environment Variables

| Variable | Required | Description | Example |
|----------|----------|-------------|---------|
| `TELEGRAM_TOKEN` | ✅ | BotFather token | `123456:ABCdef…` |
| `GITHUB_TOKEN` | ✅ | GitHub PAT with `repo` scope | `ghp_abc…` |
| `REPO_NAME` | ✅ | Full `owner/repo` slug | `acme/my-project` |
| `HF_API_TOKEN` | ✅ | HuggingFace Inference API token | `hf_abc…` |
| `BOT_SECRET_PASSWORD` | ✅ | Shared secret phrase | `mypassword` |

> **Security**: Never commit real tokens to source control. Use Cloud Secret Manager
> and `--set-secrets` in production instead of `--set-env-vars`.

---

## 4. Local Setup

```bash
# Navigate to project directory
cd /path/to/your-project

# Create and activate virtual environment
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt

# Set environment variables
export TELEGRAM_TOKEN="your-telegram-token"
export GITHUB_TOKEN="your-github-token"
export REPO_NAME="owner/repo"
export HF_API_TOKEN="your-hf-token"
export BOT_SECRET_PASSWORD="mypassword"
```

### Local parse sanity check

```python
# test_local.py
from main import _parse_generate_command, _parse_model_output

text = "/generate mypassword | Add a hello function to greet.py"
pwd, instr = _parse_generate_command(text)
print(f"Password: {pwd!r}, Instruction: {instr!r}")

sample_output = """
FILE_PATH: greet.py
COMMIT_MSG: Add hello function
FILE_CONTENT:
def hello(name: str) -> str:
    return f"Hello, {name}!"
END_FILE_CONTENT
"""
path, msg, content = _parse_model_output(sample_output)
print(f"Path={path!r}, Msg={msg!r}, Content bytes={len(content.encode())}")
```

Run with: `python test_local.py`

---

## 5. Deploy to Google Cloud Functions

### One-time API enablement

```bash
gcloud services enable cloudfunctions.googleapis.com cloudbuild.googleapis.com
```

### Deploy command

```bash
gcloud functions deploy telegram-codegen-bot \
  --gen2 \
  --runtime python311 \
  --region us-central1 \
  --source . \
  --entry-point telegram_webhook \
  --trigger-http \
  --allow-unauthenticated \
  --timeout 120s \
  --memory 256Mi \
  --set-env-vars \
    TELEGRAM_TOKEN="YOUR_TELEGRAM_TOKEN",\
    GITHUB_TOKEN="YOUR_GITHUB_TOKEN",\
    REPO_NAME="owner/repo",\
    HF_API_TOKEN="YOUR_HF_TOKEN",\
    BOT_SECRET_PASSWORD="mypassword"
```

### Get the deployed function URL

```bash
gcloud functions describe telegram-codegen-bot \
  --gen2 --region us-central1 \
  --format "value(serviceConfig.uri)"
```

Copy this URL — you need it for webhook registration.

### Update a single env var without full redeploy

```bash
gcloud functions deploy telegram-codegen-bot \
  --gen2 --region us-central1 \
  --update-env-vars BOT_SECRET_PASSWORD="new-secret"
```

---

## 6. Register the Telegram Webhook

```bash
curl -s "https://api.telegram.org/bot<TELEGRAM_TOKEN>/setWebhook" \
  -d url="<FUNCTION_URL>"
```

**Verify:**

```bash
curl -s "https://api.telegram.org/bot<TELEGRAM_TOKEN>/getWebhookInfo" \
  | python -m json.tool
```

Expected: `"url"` matches your function URL, `"pending_update_count": 0`.

**Remove webhook** (switch back to polling):

```bash
curl -s "https://api.telegram.org/bot<TELEGRAM_TOKEN>/deleteWebhook"
```

---

## 7. Usage Examples

### Standard usage

```
/generate mypassword | Create a Python module called math_utils.py with add,
subtract, multiply, and divide functions, each with type hints and docstrings.
```

### Nested path

```
/generate mypassword | Add a JSON logging helper to src/utils/logger.py
```

### Expected success reply

```
✅ Committed successfully!

📄 File: math_utils.py
💬 Message: Add math utility functions
🔗 Commit: a3f92bc
```

### Wrong password

```
/generate wrongpass | do something
```
→ `🔒 Invalid password. Request denied.`

### Missing pipe separator

```
/generate mypassword do something
```
→ Usage reminder with correct format example.

---

## 8. Smoke Test

1. Open your bot in Telegram.
2. Send:
   ```
   /generate mypassword | Create a hello.py file with a function that prints "Hello, World!"
   ```
3. Expect `⏳ Generating code, please wait…` within ~2 s.
4. Expect a success reply with file path and commit SHA.
5. Confirm the commit appears in your GitHub repository.

**Check logs if anything fails:**

```bash
gcloud functions logs read telegram-codegen-bot \
  --gen2 --region us-central1 --limit 50
```

---

## 9. Operational Notes

### HuggingFace cold starts

Free-tier models can take **20–60 seconds** to load after being idle. The bot
sends an immediate acknowledgement so the user isn't left in silence. For
sub-5-second responses, upgrade to a paid HuggingFace Inference Endpoint.

### Rate limits

| Service | Free-tier limit |
|---------|----------------|
| HuggingFace Inference API | ~300 req/hour |
| Telegram Bot API | 30 msg/second |
| GitHub REST API | 5,000 req/hour per token |

### Security checklist

- [ ] Change `BOT_SECRET_PASSWORD` from `mypassword` before first deployment.
- [ ] Use a **fine-grained GitHub PAT** scoped to only the target repository.
- [ ] Restrict the HuggingFace token to inference-only.
- [ ] Consider migrating `--set-env-vars` to `--set-secrets` for all tokens.

### Path safety rules enforced by the parser

| Rule | What is rejected |
|------|-----------------|
| Path traversal | Any segment equal to `..` |
| Absolute paths | Paths starting with `/` or `C:\` |
| Git directory | Any segment equal to `.git` |
| Empty content | `FILE_CONTENT` block that is blank |
| Size cap | Content > 512 KB |

---

## 10. Troubleshooting

| Symptom | Likely cause | Fix |
|---------|-------------|-----|
| `❌ HuggingFace model is loading` | Cold start on free tier | Wait 30 s and retry |
| `❌ HuggingFace API error 401` | Bad or missing `HF_API_TOKEN` | Regenerate token and redeploy |
| `❌ GitHub commit failed: Bad credentials` | Bad `GITHUB_TOKEN` | New PAT with `repo` scope |
| `❌ GitHub commit failed: 422` | SHA mismatch (race) | Retry the command |
| `❌ Could not parse model output` | Model ignored format instructions | Rephrase and retry |
| Bot never replies | Webhook not registered or wrong URL | Run `getWebhookInfo` |
| `405` in logs | Telegram health-check ping | Safe to ignore |
| Function times out | HF inference too slow | Increase `--timeout` to 300 s |

### Real-time log streaming

```bash
gcloud functions logs read telegram-codegen-bot \
  --gen2 --region us-central1 --limit 100 --format json
```
