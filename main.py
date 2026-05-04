"""
telegram_webhook — Flask Web App (Render / Railway / Fly.io compatible)

Accepts Telegram webhook updates, validates /generate commands,
calls HuggingFace Mistral-7B-Instruct for code generation, parses
the model output into a single-file change contract, and commits
the result to a fixed GitHub repository via PyGithub.
"""

import json
import logging
import os
import re

import requests
from flask import Flask, request as flask_request
from github import Github, GithubException, UnknownObjectException

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
)
log = logging.getLogger("telegram_webhook")

# ---------------------------------------------------------------------------
# Environment Variables (set these in Cloud Function configuration)
# ---------------------------------------------------------------------------
TELEGRAM_TOKEN: str = os.environ.get("TELEGRAM_TOKEN", "")
GITHUB_TOKEN: str = os.environ.get("GITHUB_TOKEN", "")
REPO_NAME: str = os.environ.get("REPO_NAME", "")          # e.g. "owner/repo"
HF_API_TOKEN: str = os.environ.get("HF_API_TOKEN", "")
BOT_SECRET_PASSWORD: str = os.environ.get("BOT_SECRET_PASSWORD", "mypassword")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
HF_MODEL_ID = "mistralai/Mistral-7B-Instruct-v0.3"
HF_API_URL = f"https://api-inference.huggingface.co/models/{HF_MODEL_ID}/v1/chat/completions"
MAX_CONTENT_BYTES = 512_000          # 512 KB safety cap on generated content
TELEGRAM_API_BASE = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"

# ---------------------------------------------------------------------------
# Entry Point
# ---------------------------------------------------------------------------

def telegram_webhook(request):
    """Gen2-compatible Cloud Function HTTP handler."""
    # Only accept POST
    if request.method != "POST":
        log.warning("Rejected non-POST request: %s", request.method)
        return ("Method Not Allowed", 405)

    # Parse JSON body
    try:
        update = request.get_json(force=True, silent=True)
        if not update:
            raise ValueError("Empty or non-JSON body")
    except Exception as exc:
        log.error("Failed to parse request body: %s", exc)
        return ("Bad Request", 400)

    log.info("Received update: %s", json.dumps(update)[:500])

    # Extract message
    message = update.get("message") or update.get("edited_message")
    if not message:
        log.info("Update contains no message — ignoring.")
        return ("OK", 200)

    chat_id: int = message.get("chat", {}).get("id")
    text: str = (message.get("text") or "").strip()

    if not chat_id:
        log.warning("Could not determine chat_id from update.")
        return ("OK", 200)

    # Route the message
    if text.startswith("/generate"):
        _handle_generate(chat_id, text)
    else:
        log.info("Ignoring non-/generate message from chat %s.", chat_id)

    return ("OK", 200)


# ---------------------------------------------------------------------------
# Command Handler
# ---------------------------------------------------------------------------

def _handle_generate(chat_id: int, text: str) -> None:
    """Parse, validate, generate, commit, and reply."""
    log.info("Handling /generate for chat %s", chat_id)

    # ── 1. Parse command ─────────────────────────────────────────────────
    password, instruction = _parse_generate_command(text)

    if password is None:
        _send_message(
            chat_id,
            "⚠️ *Malformed command.*\n\n"
            "Usage:\n`/generate <password> | <change request>`\n\n"
            "Example:\n`/generate mypassword | Add a hello world function to utils.py`",
        )
        return

    # ── 2. Validate secret ───────────────────────────────────────────────
    if password != BOT_SECRET_PASSWORD:
        log.warning("Invalid password attempt from chat %s.", chat_id)
        _send_message(chat_id, "🔒 Invalid password. Request denied.")
        return

    # ── 3. Call HuggingFace ──────────────────────────────────────────────
    _send_message(chat_id, "⏳ Generating code, please wait…")
    try:
        raw_output = _call_huggingface(instruction)
    except Exception as exc:
        log.error("HuggingFace call failed: %s", exc)
        _send_message(chat_id, f"❌ Code generation failed:\n`{exc}`")
        return

    # ── 4. Parse model output ────────────────────────────────────────────
    try:
        file_path, commit_msg, file_content = _parse_model_output(raw_output)
    except ValueError as exc:
        log.error("Model output parsing failed: %s", exc)
        _send_message(
            chat_id,
            f"❌ Could not parse model output: {exc}\n\n"
            "The AI response did not follow the expected format. Please refine your request.",
        )
        return

    # ── 5. Apply to GitHub ───────────────────────────────────────────────
    try:
        sha = _apply_to_github(file_path, commit_msg, file_content)
    except Exception as exc:
        log.error("GitHub apply failed: %s", exc)
        _send_message(chat_id, f"❌ GitHub commit failed:\n`{exc}`")
        return

    # ── 6. Success reply ─────────────────────────────────────────────────
    short_sha = sha[:7] if sha else "unknown"
    _send_message(
        chat_id,
        f"✅ *Committed successfully!*\n\n"
        f"📄 File: `{file_path}`\n"
        f"💬 Message: _{commit_msg}_\n"
        f"🔗 Commit: `{short_sha}`",
    )
    log.info("Committed %s (SHA %s) for chat %s.", file_path, short_sha, chat_id)


# ---------------------------------------------------------------------------
# Parsing Helpers
# ---------------------------------------------------------------------------

def _parse_generate_command(text: str):
    """
    Parse: /generate <password> | <instruction>

    Returns (password, instruction) or (None, None) on failure.
    """
    # Strip command prefix and optional bot username (@BotName)
    body = re.sub(r"^/generate(?:@\w+)?\s*", "", text, flags=re.IGNORECASE).strip()

    if "|" not in body:
        log.warning("No pipe separator found in command.")
        return None, None

    parts = body.split("|", 1)
    password = parts[0].strip()
    instruction = parts[1].strip()

    if not password or not instruction:
        log.warning("Empty password or instruction after split.")
        return None, None

    return password, instruction


def _parse_model_output(raw: str):
    """
    Extract a structured single-file change from model output.

    Expected format anywhere in the output:

        FILE_PATH: path/to/file.py
        COMMIT_MSG: Short description of change
        FILE_CONTENT:
        <full file content here>
        END_FILE_CONTENT

    Raises ValueError with a human-readable reason on any problem.
    """
    # Attempt to locate the structured block
    path_match = re.search(r"FILE_PATH:\s*(.+)", raw)
    msg_match = re.search(r"COMMIT_MSG:\s*(.+)", raw)
    content_match = re.search(
        r"FILE_CONTENT:\s*\n(.*?)END_FILE_CONTENT", raw, re.DOTALL
    )

    if not path_match:
        raise ValueError("Missing FILE_PATH in model output.")
    if not msg_match:
        raise ValueError("Missing COMMIT_MSG in model output.")
    if not content_match:
        raise ValueError("Missing FILE_CONTENT / END_FILE_CONTENT block in model output.")

    file_path = path_match.group(1).strip()
    commit_msg = msg_match.group(1).strip()
    file_content = content_match.group(1)

    # ── Safety checks ────────────────────────────────────────────────────
    _validate_path(file_path)

    if not file_content.strip():
        raise ValueError("FILE_CONTENT is empty.")

    if len(file_content.encode("utf-8")) > MAX_CONTENT_BYTES:
        raise ValueError(
            f"FILE_CONTENT exceeds maximum allowed size ({MAX_CONTENT_BYTES} bytes)."
        )

    if not commit_msg:
        raise ValueError("COMMIT_MSG is empty.")

    return file_path, commit_msg, file_content


def _validate_path(path: str) -> None:
    """
    Raise ValueError if the path is unsafe.

    Rejects:
      - absolute paths  (starts with / or drive letter like C:\\)
      - path traversal  (..)
      - .git references
      - empty string
    """
    if not path:
        raise ValueError("File path is empty.")
    if ".." in path.split("/") or ".." in path.split("\\"):
        raise ValueError(f"Path traversal detected in: {path!r}")
    if path.startswith("/") or re.match(r"^[A-Za-z]:[/\\]", path):
        raise ValueError(f"Absolute path not allowed: {path!r}")
    if ".git" in path.replace("\\", "/").split("/"):
        raise ValueError(f"Path must not reference .git: {path!r}")


# ---------------------------------------------------------------------------
# HuggingFace Call
# ---------------------------------------------------------------------------

def _call_huggingface(instruction: str) -> str:
    """
    Send instruction to Mistral-7B-Instruct via the new OpenAI-compatible
    HuggingFace Inference API and return the generated text.

    Raises an exception on HTTP errors or unexpected response shapes.
    """
    system_msg = (
        "You are a precise code-generation assistant. "
        "Respond ONLY with the following structured format and nothing else:\n\n"
        "FILE_PATH: <relative file path, e.g. src/utils.py>\n"
        "COMMIT_MSG: <one-line commit message>\n"
        "FILE_CONTENT:\n"
        "<complete replacement file content>\n"
        "END_FILE_CONTENT"
    )

    headers = {
        "Authorization": f"Bearer {HF_API_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": HF_MODEL_ID,
        "messages": [
            {"role": "system", "content": system_msg},
            {"role": "user", "content": instruction},
        ],
        "max_tokens": 1024,
        "temperature": 0.2,
    }

    log.info("Calling HuggingFace API for model %s.", HF_MODEL_ID)
    response = requests.post(HF_API_URL, headers=headers, json=payload, timeout=120)

    if response.status_code == 503:
        raise RuntimeError(
            "HuggingFace model is loading (cold start). Retry in 20–60 s."
        )
    if not response.ok:
        raise RuntimeError(
            f"HuggingFace API error {response.status_code}: {response.text[:300]}"
        )

    data = response.json()
    log.debug("HuggingFace raw response: %s", str(data)[:500])

    # OpenAI-compatible response: choices[0].message.content
    if isinstance(data, dict) and "choices" in data:
        choices = data["choices"]
        if choices and "message" in choices[0]:
            return choices[0]["message"]["content"]

    if isinstance(data, dict) and "error" in data:
        raise RuntimeError(f"HuggingFace error: {data['error']}")

    raise RuntimeError(f"Unexpected HuggingFace response shape: {str(data)[:300]}")


# ---------------------------------------------------------------------------
# GitHub Apply
# ---------------------------------------------------------------------------

def _apply_to_github(file_path: str, commit_msg: str, content: str) -> str:
    """
    Create or update `file_path` on the default branch of REPO_NAME.

    Returns the commit SHA string.
    """
    if not GITHUB_TOKEN:
        raise RuntimeError("GITHUB_TOKEN environment variable is not set.")
    if not REPO_NAME:
        raise RuntimeError("REPO_NAME environment variable is not set.")

    gh = Github(GITHUB_TOKEN)
    repo = gh.get_repo(REPO_NAME)
    branch = repo.default_branch
    encoded = content.encode("utf-8")

    log.info("Applying %s to %s (branch: %s).", file_path, REPO_NAME, branch)

    try:
        existing = repo.get_contents(file_path, ref=branch)
        # File exists → update
        result = repo.update_file(
            path=file_path,
            message=commit_msg,
            content=encoded,
            sha=existing.sha,
            branch=branch,
        )
        log.info("Updated existing file %s.", file_path)
    except UnknownObjectException:
        # File does not exist → create
        result = repo.create_file(
            path=file_path,
            message=commit_msg,
            content=encoded,
            branch=branch,
        )
        log.info("Created new file %s.", file_path)
    except GithubException as exc:
        raise RuntimeError(f"PyGithub error: {exc.status} {exc.data}") from exc

    return result["commit"].sha


# ---------------------------------------------------------------------------
# Telegram Messaging
# ---------------------------------------------------------------------------

def _send_message(chat_id: int, text: str) -> None:
    """Send a Markdown-formatted message to a Telegram chat."""
    if not TELEGRAM_TOKEN:
        log.error("TELEGRAM_TOKEN is not set — cannot send message.")
        return

    url = f"{TELEGRAM_API_BASE}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "Markdown",
    }

    try:
        resp = requests.post(url, json=payload, timeout=15)
        if not resp.ok:
            log.error(
                "Telegram sendMessage failed (%s): %s",
                resp.status_code,
                resp.text[:200],
            )
    except requests.RequestException as exc:
        log.error("Telegram sendMessage request error: %s", exc)


# ---------------------------------------------------------------------------
# Flask App (for Render / Railway / Fly.io)
# ---------------------------------------------------------------------------

app = Flask(__name__)


@app.route("/webhook", methods=["POST"])
def webhook():
    """Flask route that delegates to the existing telegram_webhook handler."""
    return telegram_webhook(flask_request)


@app.route("/setup", methods=["GET"])
def setup():
    """Have the Render server register the webhook with Telegram."""
    if not TELEGRAM_TOKEN:
        return ("TELEGRAM_TOKEN is missing", 500)
    
    # The URL of this Render app's webhook route
    webhook_url = flask_request.url_root.replace("http://", "https://") + "webhook"
    
    # Call Telegram from the Render server
    tg_url = f"{TELEGRAM_API_BASE}/setWebhook"
    try:
        resp = requests.post(tg_url, json={"url": webhook_url}, timeout=10)
        return (resp.text, resp.status_code)
    except Exception as e:
        return (str(e), 500)

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port, debug=False)
