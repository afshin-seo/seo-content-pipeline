"""Single LLM entry point for every pipeline step: complete(system, prompt) -> text.

Order: the Anthropic Messages API (ANTHROPIC_API_KEY) first; if the key is missing, out of credit or rate-limited,
the Claude Code CLI (`claude -p`, token from `claude setup-token` in CLAUDE_CODE_OAUTH_TOKEN). When Claude hits a
usage limit the call raises ClaudeLimitError and the job STOPS (resumable) - no other model ever writes the text.

Configuration: environment variables, or a .env file in the repository root / this package folder.
Optional env: CLAUDE_API_MODEL, CLAUDE_CLI_PATH, CLAUDE_CLI_MODEL (e.g. sonnet / opus), CLAUDE_CLI_TIMEOUT (seconds),
CLAUDE_CLI_DISABLE=1, CLAUDE_API_FIRST=0 (CLI only), CLAUDE_API_DISABLE=1.
"""
import glob
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
_ENV_FILES = [os.path.join(HERE, ".env"), os.path.join(os.path.dirname(HERE), ".env")]
_TOKEN_SOURCES = _ENV_FILES
CALLS = 0          # successful CLI completions in this process (handy for tests / logging)
_cache = {}

# Design rule: text is written by Claude only, never by a cheaper fallback model. When Claude hits its
# session/usage limit the job must STOP (resumable state), not switch to another model and not spin.
NO_FALLBACK = True
_LIMIT_RE = re.compile(r"session limit|usage limit|rate limit|hit your limit|limit reached|resets? (?:at|in|\d)|too many requests|overloaded|429|529", re.I)


class ClaudeLimitError(RuntimeError):
    """The Claude subscription is out of quota (or rate-limited). Callers stop the run; nothing else writes."""


def is_limit(exc_or_text):
    return bool(_LIMIT_RE.search(str(exc_or_text)))


def _token():
    if "token" in _cache:
        return _cache["token"]
    tok = (os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or "").strip()
    if not tok:
        for p in _TOKEN_SOURCES:
            try:
                m = re.search(r"^CLAUDE_CODE_OAUTH_TOKEN=(.*)$", open(p, encoding="utf-8-sig").read(), re.M)
            except OSError:
                continue
            if m and m.group(1).strip():
                tok = m.group(1).strip().strip("\"'")
                break
    _cache["token"] = tok
    return tok


def _find_cli():
    if "cli" in _cache:
        return _cache["cli"]
    p = (os.environ.get("CLAUDE_CLI_PATH") or "").strip()
    if not (p and os.path.exists(p)):
        p = shutil.which("claude") or ""
    if not p:
        hits = glob.glob(os.path.join(os.environ.get("LOCALAPPDATA", ""), "Claude-Data", "*", "claude-code", "*", "*", "claude.exe"))
        p = max(hits, key=os.path.getmtime) if hits else ""
    _cache["cli"] = p
    return p


def cli_available():
    """True when the CLI exists and a subscription token is configured."""
    if os.environ.get("CLAUDE_CLI_DISABLE") == "1" or _cache.get("broken"):
        return False
    return bool(_find_cli()) and bool(_token())


# ------------------------------------------------------------------------------------------------ API FIRST
# Use the Anthropic API key FIRST; when its credit is exhausted / the key is rejected / the API is rate-limited or down,
# switch to the Claude Code CLI. If the CLI then hits its limit -> ClaudeLimitError (stop, no other model).
# Switches: CLAUDE_API_FIRST=0 (CLI only), CLAUDE_API_DISABLE=1. Token usage is appended to api_usage.log (git-ignored).
_API_KEY_SOURCES = _ENV_FILES
API_URL = "https://api.anthropic.com/v1/messages"
API_CALLS = 0
_MODEL_MAP = {"sonnet": "claude-sonnet-5-5", "opus": "claude-opus-5-5", "haiku": "claude-haiku-5-5", "fable": "claude-fable-5-1"}
_API_DEAD_RE = re.compile(r"credit balance|billing|insufficient|payment|quota|purchase credits|plans & billing", re.I)


class _ApiUnavailable(RuntimeError):
    pass


def _api_key():
    if "api_key" in _cache:
        return _cache["api_key"]
    k = (os.environ.get("ANTHROPIC_API_KEY") or "").strip()
    if not k:
        for p in _API_KEY_SOURCES:
            try:
                m = re.search(r"^ANTHROPIC_API_KEY=(.*)$", open(p, encoding="utf-8-sig").read(), re.M)
            except OSError:
                continue
            if m and m.group(1).strip():
                k = m.group(1).strip().strip("\"'")
                break
    _cache["api_key"] = k
    return k


def api_available():
    if os.environ.get("CLAUDE_API_FIRST", "1") == "0" or os.environ.get("CLAUDE_API_DISABLE") == "1" or _cache.get("api_dead"):
        return False
    if _cache.get("api_cooldown_until", 0) > time.time():
        return False
    return bool(_api_key())


def available():
    """True when either the Anthropic API key or the Claude CLI (+ subscription token) can be used."""
    return api_available() or cli_available()


def _api_model(model):
    m = (model or os.environ.get("CLAUDE_API_MODEL") or os.environ.get("CLAUDE_CLI_MODEL") or "claude-sonnet-5-5").strip()
    return _MODEL_MAP.get(m.lower(), m)


def _log_usage(model, usage):
    try:
        with open(os.path.join(HERE, "api_usage.log"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "proc": os.path.basename(os.getcwd()) or "?", "model": model,
                                "in": usage.get("input_tokens"), "out": usage.get("output_tokens")}) + "\n")
    except OSError:
        pass


def _api_complete(system, prompt, model=None, timeout=None):
    """One Anthropic Messages API call. Raises _ApiUnavailable when key/credit/rate limit mean 'use the CLI instead'."""
    global API_CALLS
    body = {"model": _api_model(model), "max_tokens": int(os.environ.get("CLAUDE_API_MAX_TOKENS", "32000")),
            "messages": [{"role": "user", "content": prompt or system or ""}]}
    if system:
        body["system"] = system
    if os.environ.get("CLAUDE_API_THINKING", "").lower() == "off":
        body["thinking"] = {"type": "disabled"}          # fewer tokens, no thinking-only replies (CLAUDE_API_THINKING=off)
    req_data = json.dumps(body).encode("utf-8")
    headers = {"x-api-key": _api_key(), "anthropic-version": "2023-06-01", "content-type": "application/json"}
    last = ""
    for attempt in range(3):
        try:
            req = urllib.request.Request(API_URL, data=req_data, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout or int(os.environ.get("CLAUDE_API_TIMEOUT", "900"))) as r:
                j = json.loads(r.read().decode("utf-8"))
            text = "".join(b.get("text", "") for b in j.get("content", []) if b.get("type") == "text").strip()
            if j.get("stop_reason") == "max_tokens" and body["max_tokens"] < 64000:
                # the reply was cut off (or empty): ask again with a bigger output budget instead of returning a truncated article
                body["max_tokens"] = min(64000, body["max_tokens"] * 2)
                req_data = json.dumps(body).encode("utf-8")
                _log_usage(body["model"], j.get("usage", {}))
                continue
            if not text:
                raise _ApiUnavailable(f"empty API reply (stop_reason={j.get('stop_reason')})")
            API_CALLS += 1
            _log_usage(body["model"], j.get("usage", {}))
            return text
        except urllib.error.HTTPError as e:
            msg = e.read().decode("utf-8", "replace")[:300]
            last = f"HTTP {e.code}: {msg}"
            if e.code == 400 and "between_tools" in msg and isinstance(body.get("thinking"), dict) and body["thinking"].get("type") == "disabled":
                body["thinking"] = {"type": "between_tools"}      # newer models: 'disabled' is rejected, this is how thinking is turned off
                req_data = json.dumps(body).encode("utf-8")
                continue
            if e.code in (401, 403, 404) or (e.code == 400 and _API_DEAD_RE.search(msg)):
                _cache["api_dead"] = True                 # key rejected / credit exhausted / model missing: no more API calls in this process
                raise _ApiUnavailable(last)
            if e.code in (429, 500, 502, 503, 504, 529):
                if attempt < 2:
                    time.sleep(6 * (attempt + 1))
                    continue
                _cache["api_cooldown_until"] = time.time() + 600   # rate-limited / overloaded: CLI for the next 10 minutes
                raise _ApiUnavailable(last)
            raise RuntimeError(f"Anthropic API error {last}")      # a real request problem: the CLI would not fix it either
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = f"network: {e}"
            if attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            _cache["api_cooldown_until"] = time.time() + 300
            raise _ApiUnavailable(last)
    raise _ApiUnavailable(last)


def complete(system, prompt, *, model=None, timeout=None):
    """Claude's text reply: Anthropic API first, then the Claude Code CLI. Raises ClaudeLimitError when the CLI is out of quota,
    RuntimeError for anything else (callers stop; no other model writes)."""
    if api_available():
        try:
            return _api_complete(system, prompt, model, timeout)
        except _ApiUnavailable as exc:
            if not cli_available():
                raise RuntimeError(f"Anthropic API unavailable ({str(exc)[:160]}) and the Claude CLI is not configured")
            if not _cache.get("announced"):
                _cache["announced"] = True
                print(f"    Anthropic API unavailable ({str(exc)[:110]}) - switching to the Claude CLI", flush=True)
    return _cli_complete(system, prompt, model=model, timeout=timeout)


def _cli_complete(system, prompt, *, model=None, timeout=None):
    """Return Claude's text reply via the Claude Code CLI. Raises RuntimeError on any failure (callers then fall back)."""
    global CALLS
    exe = _find_cli()
    tok = _token()
    if not exe or not tok:
        raise RuntimeError("Claude CLI not configured (no claude.exe or no CLAUDE_CODE_OAUTH_TOKEN)")
    env = dict(os.environ)
    env.pop("ANTHROPIC_API_KEY", None)       # make sure the subscription is used, never the API
    env.pop("ANTHROPIC_AUTH_TOKEN", None)
    env["CLAUDE_CODE_OAUTH_TOKEN"] = tok
    stdin = prompt or ""
    cmd = [exe, "-p", "--output-format", "text", "--tools=", "--max-turns", "1"]
    m = model or (os.environ.get("CLAUDE_CLI_MODEL") or "").strip()
    if m:
        cmd += ["--model", m]
    if system:
        if len(system) <= 12000:               # Windows command lines are limited; long systems go via stdin
            cmd += ["--append-system-prompt", system]
        else:
            stdin = "INSTRUCTIONS (follow strictly):\n" + system + "\n\n---\n\n" + stdin
    try:
        with tempfile.TemporaryDirectory() as tmp:   # neutral cwd: no project CLAUDE.md/settings leak into the text
            proc = subprocess.run(cmd, input=stdin, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                  timeout=timeout or int(os.environ.get("CLAUDE_CLI_TIMEOUT", "900")), env=env, cwd=tmp)
    except subprocess.TimeoutExpired:
        raise RuntimeError("Claude CLI timed out")
    except OSError as exc:
        raise RuntimeError(f"Claude CLI could not start: {exc}")
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    head = (out or err)[:200]
    if "Not logged in" in head or "Please run /login" in head or "Invalid API key" in head or "expired" in head.lower():
        _cache["broken"] = True              # stop trying in this process; callers use their fallbacks
        raise RuntimeError("Claude CLI not logged in / token invalid -- re-run `claude setup-token`")
    if proc.returncode != 0 or not out:
        if _LIMIT_RE.search(head):
            raise ClaudeLimitError(f"Claude limit reached - STOP (no fallback model): {head}")
        raise RuntimeError(f"Claude CLI failed (exit {proc.returncode}): {head}")
    if proc.returncode == 0 and len(out) < 300 and _LIMIT_RE.search(out) and "limit" in out.lower():
        # some CLI builds print the limit notice on stdout with exit 0
        raise ClaudeLimitError(f"Claude limit reached - STOP (no fallback model): {out[:200]}")
    CALLS += 1
    return out


if __name__ == "__main__":
    print("cli:", _find_cli() or "NOT FOUND")
    print("token configured:", bool(_token()))
    print("available:", available())
    if available():
        print("reply:", repr(complete("You are terse.", "Reply with exactly: OK")))
