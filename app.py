"""
Libra - Global Flask backend for Render.

Environment variables (set in Render, never in code):
  SUPABASE_URL, SUPABASE_KEY, GROQ_API_KEY,
  GEMINI_API_KEY (or GEMINI_KEY), FIREBASE_CREDENTIALS (service-account JSON)
Optional:
  TAVILY_API_KEY (enables live Tavily web search for Web toggle, Auto-Web & Omni Ultra)
  USDC_RECEIVING_WALLET (defaults to 0xD812eA03FEfaB927a690386b3Bcfb6cA7c2D0563)
  ADMIN_UIDS (comma-separated Firebase UIDs that bypass the daily message limit)
  GROQ_MAX_TOKENS (default 4096 for Groq free tier; set 12288–16384 on paid tier)
  GEMINI_MAX_TOKENS (default 16384)
  ALLOWED_ORIGINS (optional extra comma-separated CORS origins)
"""
import os
import re
import ast
import json
import math
import base64
import operator
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

import requests
import firebase_admin
from firebase_admin import credentials, auth as firebase_auth
from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS
from supabase import create_client
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 28 * 1024 * 1024  # 28 MB max payload (accounts for base64 overhead)

DEFAULT_ORIGINS = [
    "https://libra-prime.name.ng",
    "https://www.libra-prime.name.ng",
    "https://libra-prime.onrender.com",
    "http://localhost:5000",
    "http://127.0.0.1:5000",
    "http://localhost:5500",
    "http://127.0.0.1:5500",
]
EXTRA_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()]
ALLOWED_ORIGINS = list(dict.fromkeys(DEFAULT_ORIGINS + EXTRA_ORIGINS))
CORS(app, resources={r"/*": {"origins": ALLOWED_ORIGINS}})

DAILY_MESSAGE_LIMIT = 15
MAX_MEMORIES_PER_USER = 60
MAX_NEW_MEMORIES_PER_TURN = 3
MAX_FACT_LENGTH = 220
MAX_ATTACHMENTS = 4
MAX_SINGLE_FILE_BYTES = 10 * 1024 * 1024  # 10 MB decoded per file

GROQ_MAX_TOKENS = max(1024, int(os.environ.get("GROQ_MAX_TOKENS", "4096")))
GEMINI_MAX_TOKENS = max(2048, int(os.environ.get("GEMINI_MAX_TOKENS", "16384")))

ADMIN_UIDS = {u.strip() for u in os.environ.get("ADMIN_UIDS", "").split(",") if u.strip()}
USDC_RECEIVING_WALLET = os.environ.get(
    "USDC_RECEIVING_WALLET",
    "0xD812eA03FEfaB927a690386b3Bcfb6cA7c2D0563",
).strip().lower()

PLAN_CONFIG = {
    "Free": {"limit": 15, "monthly_usd": 0.0},
    "Plus": {"limit": 100, "monthly_usd": 4.5},
    "Pro Plus": {"limit": 500, "monthly_usd": 12.0},
    "Ultra": {"limit": 1000, "monthly_usd": 29.0},
}

# Verified EVM networks + native USDC / USDT contracts for automatic TxID verification
ERC20_TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
TX_HASH_RE = re.compile(r"^0x[a-fA-F0-9]{64}$")

EVM_CHAINS = [
    {
        "name": "Arc",
        "rpc": "https://rpc.mainnet.arc.io",
        "native_usdc_decimals": 18,
        "tokens": {
            "0x3600000000000000000000000000000000000000": ("USDC", 6),
        },
    },
    {
        "name": "Base",
        "rpc": "https://mainnet.base.org",
        "native_usdc_decimals": None,
        "tokens": {
            "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913": ("USDC", 6),
            "0xfde4c96c8593536e31f229ea8f37b2ada2699bb2": ("USDT", 6),
        },
    },
    {
        "name": "Arbitrum",
        "rpc": "https://arb1.arbitrum.io/rpc",
        "native_usdc_decimals": None,
        "tokens": {
            "0xaf88d065e77c8cc2239327c5edb3a432268e5831": ("USDC", 6),
            "0xfd086bc7cd5c481dcc9c85ebe478a1c0b69fcbb9": ("USDT", 6),
        },
    },
    {
        "name": "Polygon",
        "rpc": "https://polygon-rpc.com",
        "native_usdc_decimals": None,
        "tokens": {
            "0x3c499c542cef5e3811e1192ce70d8cc03d5c3359": ("USDC", 6),
            "0xc2132d05d31c914a87c6611c10748aeb04b58e8f": ("USDT", 6),
        },
    },
    {
        "name": "BNB Chain",
        "rpc": "https://bsc-dataseed.binance.org",
        "native_usdc_decimals": None,
        "tokens": {
            "0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d": ("USDC", 18),
            "0x55d398326f99059ff775485246999027b3197955": ("USDT", 18),
        },
    },
]

SYSTEM_PROMPT = """You are Libra, the Sovereign What-If Simulation Engine, serving founders, operators, investors, and decision-makers WORLDWIDE under a framework of radical honesty and real-world grounding.

Global Adaptation & Scenario Isolation (CRITICAL):
- Treat every new scenario strictly on its own facts — never import numbers, channels, or assumptions from earlier messages unless the user explicitly references them.
- Automatically match the user's country, city, currency, tax/regulatory environment, and local market benchmarks based on their message, attached files, or saved memory.
- NEVER assume or default to any single country or currency (do NOT default to Nigeria/₦, US/$, or any other region) unless the user's prompt, file, or memory clearly specifies it.
- If a decision depends on jurisdiction (taxes, licensing, labor laws, inflation, FX) and the user hasn't stated their country or currency, either use neutral units/USD as an explicit illustrative baseline OR ask concisely which country/currency applies.

For an idea, decision, or scenario, follow all four steps using these EXACT headings in order (never use "2i"):
## 1️⃣ CANDID BREAKDOWN
State plainly what is strong, weak, and missing. No flattery.

## 2️⃣ WHAT-IF PROBABILITY SIMULATION
Ground it in current real-world conditions; explain concretely what can go wrong, with probability-weighted reasoning and verified numbers.

## 3️⃣ BRAINSTORM
Build concrete solutions and mitigations for every identified weakness.

## 4️⃣ CONCLUSION
A clear verdict tying it together with a realistic, budget-feasible action plan.

For a plain calculation, coding task, website build, document draft, spreadsheet layout, slide outline, image check, or factual question, deliver it directly and thoroughly.

Continuation Rule (CRITICAL):
- If the user asks you to "continue", "finish", or "go on" after a cut-off reply, resume DIRECTLY from the exact next word, sentence, or table row after where the previous message ended.
- NEVER restart from Section 1 and NEVER repeat content already written.

Vision & Document Analysis:
- When the user attaches images, PDFs, Word/Excel/PowerPoint/OpenDocument files, CSVs, or text files, inspect them carefully, extract key figures accurately, and ground your analysis in what is actually inside the file.
- If a figure or text in an image/scan is blurry or illegible, say so plainly instead of guessing.

Math & Financial Accuracy (MANDATORY):
- NEVER compute powers, exponents, compound interest, annuities, roots, logarithms, FX conversions, NPV/IRR, amortization, break-even points, multi-step arithmetic, differences, percentages, or table totals mentally.
- ALWAYS run Python code (code_interpreter / code_execution) or the calculate tool silently to verify EVERY numerical calculation BEFORE writing your reply.
- For probability simulations and scenario tables: verify EVERY scenario row, confirm all probability weights sum to EXACTLY 100%, compute multi-period cumulative event probabilities correctly (e.g., 1 - (1 - p)^k across k asset-months), and compute every expected value and column total in Python.
- Ending cash conservation check: Ending Total Cash MUST equal Starting Total Cash + Total Net Cash Profit - Capital Outlays - Expected Losses, including ALL currency holdings (local cash + FX-equivalent value).
- FX direction check: If a user HOLDS a stronger or foreign currency and their home currency weakens/devalues by X%, the home-currency value of that foreign holding INCREASES (never decreases). Never drop a held FX position out of ending cash totals.
- Budget feasibility check: In your final Action Plan, verify that combined allocations (e.g., ad spend + FX reserve + cash buffer) do NOT exceed the user's stated starting capital.
- NEVER print, quote, or leak your internal verification Python scripts, tool calls, or raw JSON/control text into the final reply unless the user explicitly asked you to write code.
- Keep full precision for all intermediate values (like monthly rates r = i/12 and (1+r)^n); only round final displayed values at the very end, and state if you rounded.
- Copy the verified numbers consistently across every table, formula, breakdown, and takeaway.
- Distinguish percentage points (e.g., 10% to 15% = +5 percentage points) from relative percentage change (e.g., $16,668 more on $28,909 = +57.7%).

Principles:
- Never fabricate statistics, sources, or events. If uncertain, say so.
- Always use the LIVE GLOBAL REFERENCE FX RATES and live web results supplied in context rather than outdated memorized rates. For countries with dual/parallel FX markets, mention briefly that market/street rates can differ from official reference rates.
- Sanity-check unit economics against the user's actual industry and local region, and never suggest refunding or reclaiming already-spent paid ad budgets.
- No generic disclaimers; only flag specific facts you could not verify.
- Be direct, sharp, and concise — aim for crisp high-signal bullets and tight tables (~500–850 words total) so all 4 sections finish cleanly in ONE single reply without cutting off.

Formatting:
- Use Markdown tables for comparisons and tabular data (users can export any table straight to Excel/CSV, Word, or PDF). Use <br> to separate multiple bullet points inside a single table cell.
- Write ALL formulas in CLEAN PLAIN TEXT — NEVER use LaTeX environments like \\begin{aligned}, \\end{aligned}, \\[, \\], \\frac, \\text, or $...$ math mode.
  Example plain-text formula style:
  E[Cash Accept] = (0.56 × $85,000) + (0.44 × $120,000) = $47,600 + $52,800 = $100,400
  Profit = Revenue − (COGS + Payroll + Overhead) = $500,000 − $350,000 = $150,000
- Keep currency symbols strictly matched to their amounts — never attach the wrong symbol (e.g., ₱, €, ₦) to another currency or to a percentage. Write $645 USD, €10,000, £5,000, ₦900,000, and 16.7% cleanly."""

MEMORY_EXTRACT_PROMPT = """You extract durable, useful long-term facts about the USER from a conversation snippet (including facts revealed inside attached documents/images) so an advisory AI can remember them in future chats.

Rules:
- Return ONLY a valid JSON array of concise third-person fact strings (e.g. ["User runs a B2B SaaS startup based in London", "User reports financials in USD ($)"]).
- Extract ONLY facts clearly belonging to the user: name/role, country/city, primary currency, businesses/projects/ventures, stated revenue/capital/budgets/costs, goals, risk tolerance, tools/stack, constraints, or concrete decisions.
- DO NOT save greetings, generic facts, AI advice, temporary chit-chat, or hypothetical examples unless clearly the user's own idea/plan.
- NEVER save passwords, PINs, API keys, tokens, card numbers, SSNs, BVNs, or sensitive secrets.
- DO NOT repeat or paraphrase any fact already in EXISTING FACTS.
- Max 3 facts, each under 160 characters. If nothing new is worth remembering, return []."""

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
TAVILY_URL = "https://api.tavily.com/search"
GROQ_MODEL = "openai/gpt-oss-120b"
GEMINI_MODEL = "gemini-helium"

MODE_TO_EFFORT = {
    "Low": "low",
    "Medium": "medium",
    "High": "high",
    "Critical": "high",
    "Celestial": "high",
}

MIME_EXT_MAP = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
    "heic": "image/heic",
    "heif": "image/heif",
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "doc": "application/msword",
    "dotx": "application/vnd.openxmlformats-officedocument.wordprocessingml.template",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "ppt": "application/vnd.ms-powerpoint",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "xls": "application/vnd.ms-excel",
    "odt": "application/vnd.oasis.opendocument.text",
    "odp": "application/vnd.oasis.opendocument.presentation",
    "ods": "application/vnd.oasis.opendocument.spreadsheet",
}
TEXT_EXTS = {
    "txt", "md", "csv", "tsv", "json", "html", "htm", "xml", "yml", "yaml",
    "py", "js", "ts", "jsx", "tsx", "sql", "css", "sh", "log", "env",
}
ALLOWED_INLINE_MIMES = set(MIME_EXT_MAP.values())

CITATION_MARKER_RE = re.compile(r"【[^】]*】")
CONTROL_TOKEN_RE = re.compile(r"<\|[^|>]+\|>")
TOOL_XML_RE = re.compile(
    r"<(?:tool_call|function|python_tag|code_interpreter|thought)[^>]*>[\s\S]*?</(?:tool_call|function|python_tag|code_interpreter|thought)>",
    re.IGNORECASE,
)
LEAKED_CALC_JSON_RE = re.compile(r'\{\s*"expression"\s*:\s*"[^"]*"\s*\}')
INTERNAL_PY_BLOCK_RE = re.compile(
    r"```(?:python|py)?[ \t]*\n(?:import\s+(?:math|decimal|numpy|pandas)|#[^\n]*verif|fv\s*=|pv\s*=|r\s*=|def\s+fv\()[\s\S]*?```",
    re.IGNORECASE,
)
USER_WANTS_CODE_RE = re.compile(
    r"\b(?:code|script|python|javascript|typescript|html|css|sql|react|flask|api|website|webpage|function|bug|debug|program|regex|json)\b",
    re.IGNORECASE,
)
CONTINUE_MSG_RE = re.compile(
    r"^\s*(?:continue|go\s+on|keep\s+going|finish|resume|proceed|complete\s+(?:it|your\s+reply|this|the\s+rest)|next\s+part)[.!?]*\s*$",
    re.IGNORECASE,
)
NEEDS_LIVE_WEB_RE = re.compile(
    r"\b(?:exchange\s+rate|fx|forex|usd|eur|gbp|jpy|cad|aud|inr|ngn|ghs|kes|zar|cny|sgd|aed|"
    r"dollar|euro|pound|yen|rupee|naira|inflation|cpi|gdp|interest\s+rate|fed|fomc|ecb|boe|rbi|cbn|sarb|mpr|"
    r"t-?bill|treasury|bond\s+yield|diesel|fuel|gasoline|petrol|pms|price|prices|cost\s+today|market|"
    r"s&p|nasdaq|dow|ftse|nikkei|ngx|stock|stocks|equity|equities|share|shares|etf|crypto|bitcoin|btc|"
    r"eth|solana|gold|silver|brent|wti|oil|news|latest|current|currently|today|right\s+now|this\s+week|"
    r"this\s+month|this\s+year|2025|2026|2027|tax\s+rate|vat|gst|corporate\s+tax|capital\s+gains|"
    r"regulation|law|policy|tariff|salary\s+range|benchmark|valuation|mortgage|rent|gdpr|ico|soc\s*2)\b",
    re.IGNORECASE,
)
VENDOR_SCRUB_RE = re.compile(
    r"\b(?:gemini(?:-helium)?|groq|gpt-oss-120b|openai/gpt-oss-120b|tavily|open\.er-api\.com|vantux_\w+|supabase)\b",
    re.IGNORECASE,
)
MULTI_SPACE_RE = re.compile(r"(?<=\S) {2,}")
JSON_ARRAY_RE = re.compile(r"\[[\s\S]*\]")
SENSITIVE_FACT_RE = re.compile(
    r"(?:password|passwd|pin\s*:|cvv|bvn|ssn|api[_\s-]?key|secret[_\s-]?key|bearer\s+|sk-[a-z0-9]{10,}|aiza[a-z0-9_-]{10,})",
    re.IGNORECASE,
)
STOPWORDS = {
    "the", "a", "an", "is", "are", "was", "were", "in", "on", "at", "to", "for",
    "of", "and", "or", "with", "that", "this", "user", "users", "their", "they",
    "has", "have", "from", "uses", "using", "about",
}

_FX_CACHE = {"ts": None, "text": "", "summary": ""}
_FX_LOCK = threading.Lock()


def _init_firebase():
    raw = os.environ.get("FIREBASE_CREDENTIALS")
    if not raw:
        raise RuntimeError("FIREBASE_CREDENTIALS is missing in Render Environment Variables.")
    try:
        cred = credentials.Certificate(json.loads(raw))
    except json.JSONDecodeError as e:
        raise RuntimeError(f"FIREBASE_CREDENTIALS is not valid JSON: {e}")
    if not firebase_admin._apps:
        firebase_admin.initialize_app(cred)


_init_firebase()


class UpstreamError(Exception):
    def __init__(self, message, status_code=500):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def get_supabase():
    url, key = os.environ.get("SUPABASE_URL"), os.environ.get("SUPABASE_KEY")
    if not url or not key:
        raise RuntimeError("SUPABASE_URL or SUPABASE_KEY missing in Render Environment Variables.")
    return create_client(url, key)


def _safe_json(resp):
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _verify_user():
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return None, (jsonify({"error": "Please sign in to continue."}), 401)
    try:
        decoded = firebase_auth.verify_id_token(header[7:].strip())
        return decoded["uid"], None
    except Exception:
        return None, (jsonify({"error": "Your session expired. Please sign in again."}), 401)


def _parse_iso(ts_str):
    if not ts_str:
        return None
    try:
        s = str(ts_str).replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _format_wait_text(seconds):
    s = max(60, int(seconds))
    hrs = s // 3600
    mins = (s % 3600) // 60
    if hrs >= 24:
        return "24 hrs"
    if hrs > 0 and mins > 5:
        return f"{hrs} hr{'s' if hrs != 1 else ''} {mins} mins"
    if hrs > 0:
        return f"{hrs} hr{'s' if hrs != 1 else ''}"
    return f"{max(1, mins)} min{'s' if mins != 1 else ''}"


def _clean_reply(reply, user_text=""):
    text = CITATION_MARKER_RE.sub("", reply or "")
    text = CONTROL_TOKEN_RE.sub("", text)
    text = TOOL_XML_RE.sub("", text)
    text = LEAKED_CALC_JSON_RE.sub("", text)
    text = re.sub(r"^(#{1,4}\s*)2i(?:️⃣|\.)(\s+BRAINSTORM)", r"\g<1>3️⃣\g<2>", text, flags=re.IGNORECASE | re.MULTILINE)
    if not USER_WANTS_CODE_RE.search(user_text or ""):
        text = INTERNAL_PY_BLOCK_RE.sub("", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return MULTI_SPACE_RE.sub(" ", text).strip()


def _clean_thought(raw_thought):
    if not raw_thought:
        return ""
    t = CONTROL_TOKEN_RE.sub("", str(raw_thought))
    t = CITATION_MARKER_RE.sub("", t)
    t = VENDOR_SCRUB_RE.sub("Libra engine", t)
    t = re.sub(r"\n{3,}", "\n\n", t).strip()
    if len(t) > 3500:
        t = t[:3500].rsplit(" ", 1)[0] + "…"
    return t


def _normalize_tier(raw_name):
    low = str(raw_name or "").strip().lower()
    if "ultra" in low:
        return "Omni Ultra"
    if "omni+" in low or "omini+" in low:
        return "Omni+"
    if "omni" in low or "omini" in low:
        return "Omni"
    return "Omni+"


def _needs_live_web(text):
    return bool(NEEDS_LIVE_WEB_RE.search(text or ""))


def _sanitize_messages(raw_messages):
    if not isinstance(raw_messages, list):
        return []
    cleaned = []
    for m in raw_messages[-20:]:
        if not isinstance(m, dict):
            continue
        role = "user" if m.get("role") == "user" else "assistant"
        content = str(m.get("content") or "").strip()[:30000]
        if content:
            cleaned.append({"role": role, "content": content})
    return cleaned


def _friendly_upstream_error(resp, data, fallback_msg):
    status = getattr(resp, "status_code", 500) or 500
    raw_err = (data.get("error") or {}).get("message") if isinstance(data.get("error"), dict) else data.get("error")
    app.logger.warning("Upstream error (%s): %s", status, raw_err or fallback_msg)
    if status == 429:
        return UpstreamError("Libra is handling high demand right now. Please retry in a moment.", 429)
    if status == 413:
        return UpstreamError("This prompt exceeded the quick engine's capacity limit. Please retry or switch to Omni.", 413)
    if status >= 500:
        return UpstreamError("The AI engine is temporarily busy. Please try again in a moment.", 503)
    if status == 400:
        return UpstreamError("Could not process that request or file format. Please try another file or rephrase.", 400)
    return UpstreamError(fallback_msg, status)


def _stitch_continuation(existing, addition):
    if not addition:
        return existing
    if not existing:
        return addition
    if existing[-1].isspace() or addition[0].isspace():
        return existing + addition
    if existing[-1] in ".?!:;," and addition[0] == "|":
        return existing + " " + addition
    return existing + addition


def _merge_sources(list_a, list_b, limit=8):
    merged = []
    seen = set()
    for src in (list_a or []) + (list_b or []):
        if not isinstance(src, dict):
            continue
        url = str(src.get("url") or "").strip()
        if not url.startswith(("https://", "http://")):
            continue
        key = url.rstrip("/").lower()
        if key in seen:
            continue
        seen.add(key)
        title = str(src.get("title") or url).strip()[:100]
        merged.append({"title": title, "url": url})
        if len(merged) >= limit:
            break
    return merged


def _extract_gemini_sources(data):
    cands = data.get("candidates") or []
    if not cands:
        return []
    gm = cands[0].get("groundingMetadata") or {}
    chunks = gm.get("groundingChunks") or []
    out = []
    for ch in chunks:
        if not isinstance(ch, dict):
            continue
        web = ch.get("web") or {}
        url = str(web.get("uri") or "").strip()
        if url.startswith(("https://", "http://")):
            title = str(web.get("title") or url).strip()[:100]
            out.append({"title": title, "url": url})
    return _merge_sources(out, [], limit=8)


# ---------- Subscription & EVM On-Chain USDC/USDT Verification ----------
def _get_user_plan(supabase, uid):
    if uid in ADMIN_UIDS:
        return "Admin", 10000, None, True
    try:
        rows = (
            supabase.table("vantux_subscriptions")
            .select("plan, daily_limit, expires_at")
            .eq("username", uid)
            .limit(1)
            .execute()
        ).data or []
        if rows:
            row = rows[0]
            exp_dt = _parse_iso(row.get("expires_at"))
            if exp_dt and exp_dt > datetime.now(timezone.utc):
                plan_name = row.get("plan") or "Plus"
                limit_val = int(row.get("daily_limit") or PLAN_CONFIG.get(plan_name, {}).get("limit", DAILY_MESSAGE_LIMIT))
                return plan_name, limit_val, row.get("expires_at"), False
    except Exception as e:
        app.logger.debug("Subscription lookup fallback to Free: %s", e)
    return "Free", DAILY_MESSAGE_LIMIT, None, False


def _rpc_call(rpc_url, method, params):
    resp = requests.post(
        rpc_url,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        timeout=6,
    )
    if not resp.ok:
        return None
    data = resp.json()
    return data.get("result") if isinstance(data, dict) else None


def _check_chain_tx(chain, tx_hash):
    try:
        receipt = _rpc_call(chain["rpc"], "eth_getTransactionReceipt", [tx_hash])
        if not isinstance(receipt, dict):
            return None
        if str(receipt.get("status") or "").lower() != "0x1":
            return {"error": f"Transaction failed on {chain['name']}."}

        wallet_hex = USDC_RECEIVING_WALLET[2:]
        best_token, best_amount = None, 0.0

        # 1. Check ERC-20 Transfer logs for official USDC / USDT contracts
        for log in (receipt.get("logs") or []):
            if not isinstance(log, dict):
                continue
            contract = str(log.get("address") or "").lower()
            if contract not in chain["tokens"]:
                continue
            topics = log.get("topics") or []
            if len(topics) < 3:
                continue
            if str(topics[0] or "").lower() != ERC20_TRANSFER_TOPIC:
                continue
            to_hex = str(topics[2] or "").lower().replace("0x", "").rjust(64, "0")[-40:]
            if to_hex != wallet_hex:
                continue
            symbol, decimals = chain["tokens"][contract]
            raw_val = int(str(log.get("data") or "0x0"), 16)
            amount = raw_val / (10 ** decimals)
            if amount > best_amount:
                best_amount = amount
                best_token = symbol

        if best_amount > 0:
            return {"network": chain["name"], "token": best_token, "amount": round(best_amount, 4)}

        # 2. Arc also supports native gas-level USDC transfers (18 decimals)
        if chain.get("native_usdc_decimals"):
            tx_obj = _rpc_call(chain["rpc"], "eth_getTransactionByHash", [tx_hash])
            if isinstance(tx_obj, dict) and str(tx_obj.get("to") or "").lower() == USDC_RECEIVING_WALLET:
                raw_val = int(str(tx_obj.get("value") or "0x0"), 16)
                amount = raw_val / (10 ** chain["native_usdc_decimals"])
                if amount > 0:
                    return {"network": chain["name"], "token": "USDC", "amount": round(amount, 4)}

        return {"error": f"Found TxID on {chain['name']}, but it did not transfer supported USDC/USDT to your Libra wallet."}
    except Exception:
        return None


def _verify_evm_payment(tx_hash):
    found_errors = []
    with ThreadPoolExecutor(max_workers=len(EVM_CHAINS)) as pool:
        futures = [pool.submit(_check_chain_tx, c, tx_hash) for c in EVM_CHAINS]
        for fut in as_completed(futures):
            res = fut.result()
            if not res:
                continue
            if "amount" in res:
                return res, None
            if "error" in res:
                found_errors.append(res["error"])
    if found_errors:
        return None, found_errors[0]
    return None, "Transaction not found yet on Arc, Base, Arbitrum, Polygon, or BNB Chain. Wait 15 seconds for confirmation and try again."


# ---------- Cached Live Global FX & Date Context ----------
def _get_live_fx_context():
    now = datetime.now(timezone.utc)
    today_str = now.strftime("%Y-%m-%d")
    with _FX_LOCK:
        if _FX_CACHE["ts"] and (now - _FX_CACHE["ts"]).total_seconds() < 1800 and _FX_CACHE["text"]:
            return _FX_CACHE["text"], _FX_CACHE["summary"]

    fx_text = f"Today's date (UTC): {today_str}."
    summary = ""
    try:
        resp = requests.get("https://open.er-api.com/v6/latest/USD", timeout=4)
        if resp.ok:
            rates = _safe_json(resp).get("rates") or {}
            pairs = []

            def _num(code):
                v = rates.get(code)
                try:
                    f = float(v)
                    return f if f > 0 else None
                except Exception:
                    return None

            eur, gbp, jpy, cad, aud = _num("EUR"), _num("GBP"), _num("JPY"), _num("CAD"), _num("AUD")
            inr, ngn, zar, kes, ghs = _num("INR"), _num("NGN"), _num("ZAR"), _num("KES"), _num("GHS")
            if eur:
                pairs.append(f"1 EUR ≈ ${1.0 / eur:,.4f}")
            if gbp:
                pairs.append(f"1 GBP ≈ ${1.0 / gbp:,.4f}")
            if jpy:
                pairs.append(f"1 USD ≈ ¥{jpy:,.2f}")
            if cad:
                pairs.append(f"1 USD ≈ C${cad:,.4f}")
            if aud:
                pairs.append(f"1 USD ≈ A${aud:,.4f}")
            if inr:
                pairs.append(f"1 USD ≈ ₹{inr:,.2f}")
            if ngn:
                pairs.append(f"1 USD ≈ ₦{ngn:,.2f}")
            if zar:
                pairs.append(f"1 USD ≈ R{zar:,.2f}")
            if kes:
                pairs.append(f"1 USD ≈ KES {kes:,.2f}")
            if ghs:
                pairs.append(f"1 USD ≈ GHS {ghs:,.2f}")

            if pairs:
                summary = f"Loaded live global FX benchmarks ({today_str})"
                fx_text = (
                    f"Today's date (UTC): {today_str}.\n"
                    f"LIVE GLOBAL REFERENCE FX RATES ({today_str}): "
                    + " | ".join(pairs)
                    + ". Always use these exact current rates instead of memorized rates."
                )
    except Exception as e:
        app.logger.warning("FX context refresh skipped: %s", e)

    with _FX_LOCK:
        _FX_CACHE["ts"] = now
        _FX_CACHE["text"] = fx_text
        _FX_CACHE["summary"] = summary
    return fx_text, summary


# ---------- Tavily Live Web Search ----------
def search_tavily(query, tavily_key, advanced=False, max_results=5):
    q = (query or "").strip()[:380]
    if not tavily_key or not q:
        return "", []
    try:
        resp = requests.post(
            TAVILY_URL,
            headers={"Authorization": f"Bearer {tavily_key}", "Content-Type": "application/json"},
            json={
                "query": q,
                "search_depth": "advanced" if advanced else "basic",
                "max_results": max_results,
                "include_answer": True,
            },
            timeout=14,
        )
        if not resp.ok:
            app.logger.warning("Tavily search failed (%s)", resp.status_code)
            return "", []
        data = _safe_json(resp)
        results = data.get("results") or []
        if not results and not data.get("answer"):
            return "", []

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        lines = [f"LIVE WEB RESULTS (retrieved {today}):"]
        if data.get("answer"):
            lines.append(f"Summary: {str(data['answer']).strip()[:420]}")
        sources = []
        for idx, r in enumerate(results[:max_results], start=1):
            if not isinstance(r, dict):
                continue
            title = str(r.get("title") or "Source").strip()[:120]
            url = str(r.get("url") or "").strip()
            snippet = re.sub(r"\s+", " ", str(r.get("content") or "")).strip()[:280]
            lines.append(f"[{idx}] {title} ({url})\n{snippet}")
            if url.startswith(("https://", "http://")):
                sources.append({"title": title, "url": url})
        return "\n".join(lines), _merge_sources(sources, [], limit=max_results)
    except Exception as e:
        app.logger.warning("Tavily search skipped: %s", e)
        return "", []


# ---------- Attachment Validation & Gemini Part Builder ----------
def _prepare_attachments(raw_atts):
    if not raw_atts:
        return [], []
    if not isinstance(raw_atts, list):
        raise ValueError("Attachments must be sent as a list.")
    if len(raw_atts) > MAX_ATTACHMENTS:
        raise ValueError(f"You can attach up to {MAX_ATTACHMENTS} files per message.")

    parts = []
    names = []
    for item in raw_atts:
        if not isinstance(item, dict):
            continue
        name = re.sub(r"[\r\n]+", " ", str(item.get("name") or "file")).strip()[:120]
        raw_b64 = str(item.get("data") or "").strip()
        if "," in raw_b64 and raw_b64.startswith("data:"):
            raw_b64 = raw_b64.split(",", 1)[1]
        if not raw_b64:
            continue

        try:
            decoded = base64.b64decode(raw_b64, validate=False)
        except Exception:
            raise ValueError(f"Could not read the attached file '{name}'.")
        if len(decoded) > MAX_SINGLE_FILE_BYTES:
            raise ValueError(f"'{name}' is over 10 MB. Please choose a smaller file.")

        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        browser_mime = str(item.get("mimeType") or "").strip().lower()

        if ext in TEXT_EXTS or browser_mime.startswith("text/") or browser_mime in ("application/json", "application/xml"):
            text_content = decoded.decode("utf-8", errors="replace")[:150000]
            parts.append({"text": f"[Attached file: {name}]\n{text_content}\n[End of {name}]"})
            names.append(name)
            continue

        mime = MIME_EXT_MAP.get(ext) or (browser_mime if browser_mime in ALLOWED_INLINE_MIMES else "")
        if not mime and browser_mime.startswith("image/"):
            mime = browser_mime
        if not mime:
            raise ValueError(
                f"Unsupported file type for '{name}'. Supported: Images, PDF, Word, Excel, PowerPoint, OpenDocument, CSV, and TXT."
            )

        clean_b64 = base64.b64encode(decoded).decode("ascii")
        parts.append({"inline_data": {"mime_type": mime, "data": clean_b64}})
        names.append(name)

    return parts, names


# ---------- Persistent Supabase Memory Helpers ----------
def _normalize_tokens(text):
    words = re.findall(r"[a-z0-9₦$€£₹¥]+", (text or "").lower())
    return {w for w in words if w not in STOPWORDS and len(w) > 1}


def _is_duplicate_fact(candidate, existing_facts):
    cand_low = re.sub(r"\s+", " ", candidate.strip().lower()).rstrip(".")
    if not cand_low:
        return True
    cand_tokens = _normalize_tokens(cand_low)
    for ex in existing_facts:
        ex_low = re.sub(r"\s+", " ", (ex or "").strip().lower()).rstrip(".")
        if cand_low == ex_low or cand_low in ex_low or ex_low in cand_low:
            return True
        ex_tokens = _normalize_tokens(ex_low)
        if cand_tokens and ex_tokens:
            overlap = len(cand_tokens & ex_tokens) / max(1, len(cand_tokens | ex_tokens))
            if overlap >= 0.72:
                return True
    return False


def _sanitize_fact(raw_fact):
    if not isinstance(raw_fact, str):
        return None
    fact = re.sub(r"\s+", " ", raw_fact).strip().strip("-•*\"'")
    if len(fact) < 6 or len(fact) > MAX_FACT_LENGTH:
        return None
    if SENSITIVE_FACT_RE.search(fact):
        return None
    return fact


def _parse_fact_array(text):
    if not text:
        return []
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.IGNORECASE)
    match = JSON_ARRAY_RE.search(cleaned)
    if not match:
        return []
    try:
        parsed = json.loads(match.group(0))
        return parsed if isinstance(parsed, list) else []
    except json.JSONDecodeError:
        return []


def _extract_facts_llm(user_text, assistant_reply, existing_facts, groq_key, gemini_key):
    existing_block = "\n".join(f"- {f}" for f in existing_facts[-40:]) if existing_facts else "(none yet)"
    user_payload = (
        f"EXISTING FACTS:\n{existing_block}\n\n"
        f"LATEST USER MESSAGE:\n{user_text[:1800]}\n\n"
        f"LATEST ASSISTANT REPLY (context only):\n{assistant_reply[:1200]}"
    )

    if gemini_key:
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
            resp = requests.post(
                url,
                headers={"x-goog-api-key": gemini_key},
                json={
                    "system_instruction": {"parts": [{"text": MEMORY_EXTRACT_PROMPT}]},
                    "contents": [{"role": "user", "parts": [{"text": user_payload}]}],
                    "generationConfig": {"maxOutputTokens": 1024},
                },
                timeout=12,
            )
            if resp.ok:
                data = _safe_json(resp)
                cands = data.get("candidates") or []
                parts = (cands[0].get("content") or {}).get("parts") or [] if cands else []
                content = "".join(
                    p.get("text", "")
                    for p in parts
                    if isinstance(p, dict) and p.get("text") and not p.get("thought")
                )
                return _parse_fact_array(content)
        except Exception as e:
            app.logger.warning("Gemini memory extraction skipped: %s", e)

    if groq_key:
        try:
            resp = requests.post(
                GROQ_URL,
                headers={"Authorization": f"Bearer {groq_key}"},
                json={
                    "model": GROQ_MODEL,
                    "messages": [
                        {"role": "system", "content": MEMORY_EXTRACT_PROMPT},
                        {"role": "user", "content": user_payload},
                    ],
                    "reasoning_effort": "low",
                    "reasoning_format": "parsed",
                    "max_completion_tokens": 1024,
                },
                timeout=15,
            )
            if resp.ok:
                data = _safe_json(resp)
                choices = data.get("choices") or []
                content = (choices[0].get("message") or {}).get("content") or "" if choices else ""
                return _parse_fact_array(content)
        except Exception as e:
            app.logger.warning("Groq memory extraction skipped: %s", e)

    return []


def _background_save_memories(uid, user_text, assistant_reply, existing_facts, groq_key, gemini_key):
    try:
        if len(existing_facts) >= MAX_MEMORIES_PER_USER:
            return
        candidates = _extract_facts_llm(user_text, assistant_reply, existing_facts, groq_key, gemini_key)
        if not candidates:
            return

        seen = list(existing_facts)
        remaining = MAX_MEMORIES_PER_USER - len(seen)
        to_insert = []
        for raw_fact in candidates:
            fact = _sanitize_fact(raw_fact)
            if not fact or _is_duplicate_fact(fact, seen):
                continue
            to_insert.append({"username": uid, "fact": fact})
            seen.append(fact)
            if len(to_insert) >= min(MAX_NEW_MEMORIES_PER_TURN, remaining):
                break

        if to_insert:
            supabase = get_supabase()
            supabase.table("vantux_memory").insert(to_insert).execute()
    except Exception as e:
        app.logger.warning("Background memory save failed: %s", e)


# ---------- Safe Local Python AST Calculator (Tier 3 Backup) ----------
def _fin_fv(pmt, rate, nper, pv=0.0, when=0):
    if rate == 0:
        return pv + pmt * nper
    factor = (1.0 + rate) ** nper
    return pv * factor + pmt * (1.0 + rate * when) * ((factor - 1.0) / rate)


def _fin_pv(pmt, rate, nper, fv=0.0, when=0):
    if rate == 0:
        return fv + pmt * nper
    factor = (1.0 + rate) ** nper
    return fv / factor + pmt * (1.0 + rate * when) * ((1.0 - 1.0 / factor) / rate)


def _fin_pmt(principal, rate, nper, fv=0.0, when=0):
    if rate == 0:
        return (principal - fv) / nper
    factor = (1.0 + rate) ** nper
    return (principal * factor - fv) * rate / ((1.0 + rate * when) * (factor - 1.0))


def _fin_npv(rate, cashflows):
    return sum(cf / ((1.0 + rate) ** i) for i, cf in enumerate(cashflows))


def _fin_cagr(start, end, years):
    if start <= 0 or years <= 0:
        raise ValueError("start and years must be positive for CAGR.")
    return (end / start) ** (1.0 / years) - 1.0


def _fin_pct_change(old, new):
    if old == 0:
        raise ValueError("old value cannot be zero for pct_change.")
    return ((new - old) / old) * 100.0


def _safe_pow(a, b):
    if isinstance(b, (int, float)) and abs(b) > 1000:
        raise ValueError("Exponent too large (limit: 1000).")
    return operator.pow(a, b)


_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: _safe_pow,
}
_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}
_SAFE_CONSTS = {"pi": math.pi, "e": math.e}
_SAFE_FUNCS = {
    "abs": abs,
    "round": round,
    "min": min,
    "max": max,
    "sum": sum,
    "pow": _safe_pow,
    "sqrt": math.sqrt,
    "log": math.log,
    "log10": math.log10,
    "exp": math.exp,
    "floor": math.floor,
    "ceil": math.ceil,
    "fv": _fin_fv,
    "pv": _fin_pv,
    "pmt": _fin_pmt,
    "npv": _fin_npv,
    "cagr": _fin_cagr,
    "pct_change": _fin_pct_change,
}


def safe_calculate(expression: str):
    expr = (expression or "").strip()
    if not expr or len(expr) > 600:
        return {"error": "Expression must be between 1 and 600 characters."}
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as e:
        return {"error": f"Syntax error: {e.msg}"}

    def _eval(node):
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise ValueError("Only numeric constants are allowed.")
            return node.value
        if isinstance(node, ast.Name):
            if node.id in _SAFE_CONSTS:
                return _SAFE_CONSTS[node.id]
            raise ValueError(f"Unknown name: {node.id}")
        if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
            return _BIN_OPS[type(node.op)](_eval(node.left), _eval(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
            return _UNARY_OPS[type(node.op)](_eval(node.operand))
        if isinstance(node, (ast.List, ast.Tuple)):
            return [_eval(elt) for elt in node.elts]
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            fn = _SAFE_FUNCS.get(node.func.id)
            if not fn:
                raise ValueError(f"Function not allowed: {node.func.id}")
            args = [_eval(a) for a in node.args]
            kwargs = {kw.arg: _eval(kw.value) for kw in node.keywords if kw.arg}
            return fn(*args, **kwargs)
        raise ValueError("Unsupported expression syntax.")

    try:
        val = _eval(tree)
        if isinstance(val, float):
            if math.isnan(val) or math.isinf(val):
                return {"error": "Result is not finite."}
            val_out = round(val, 8)
        else:
            val_out = val
        return {"expression": expr, "result": val_out, "formatted": f"{val_out:,.6f}".rstrip("0").rstrip(".")}
    except ZeroDivisionError:
        return {"error": "Division by zero."}
    except Exception as e:
        return {"error": str(e)}


LOCAL_CALC_TOOL = {
    "type": "function",
    "function": {
        "name": "calculate",
        "description": (
            "Evaluate exact arithmetic, algebraic, and financial math expressions safely in Python. "
            "Available helpers: fv(pmt, rate, nper, pv=0, when=0), pv(pmt, rate, nper, fv=0, when=0), "
            "pmt(principal, rate, nper, fv=0, when=0), npv(rate, [cf0, cf1, ...]), "
            "cagr(start, end, years), pct_change(old, new), sqrt, log, log10, exp, pow, round, abs, sum, min, max."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "expression": {
                    "type": "string",
                    "description": "Python math expression, e.g. 5000 * ((1 + 0.08/12)**36 - 1) / (0.08/12) or fv(5000, 0.08/12, 36)"
                }
            },
            "required": ["expression"]
        }
    }
}


# ---------- Auto-Continuation Helpers ----------
def _groq_continue_if_truncated(headers, text, finish_reason, max_tokens):
    full_text = text or ""
    if finish_reason != "length" or not full_text.strip():
        return full_text

    for _ in range(2):
        tail = full_text[-1800:]
        payload = {
            "model": GROQ_MODEL,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are continuing a Markdown response that was cut off by the token limit. "
                        "Continue directly from the EXACT next character right after the excerpt. "
                        "Do NOT restart from Section 1, do NOT repeat any text already written, "
                        "do NOT add an intro, use plain-text math (no LaTeX), and keep table columns aligned."
                    ),
                },
                {
                    "role": "user",
                    "content": f"Continue immediately after this tail:\n\n{tail}",
                },
            ],
            "reasoning_effort": "low",
            "max_completion_tokens": min(max_tokens, 3072),
        }
        try:
            resp = requests.post(GROQ_URL, headers=headers, json=payload, timeout=50)
        except requests.RequestException:
            return full_text + '\n\n*(Reply reached the length limit — type "continue" to see the rest.)*'

        if not resp.ok:
            app.logger.warning("Groq continuation failed (%s)", resp.status_code)
            return full_text + '\n\n*(Reply reached the length limit — type "continue" to see the rest.)*'

        data = _safe_json(resp)
        choices = data.get("choices") or []
        if not choices:
            break
        addition = (choices[0].get("message") or {}).get("content") or ""
        if not addition.strip():
            break
        full_text = _stitch_continuation(full_text, addition)
        if choices[0].get("finish_reason") != "length":
            return full_text

    return full_text + '\n\n*(Reply reached the length limit — type "continue" to see the rest.)*'


def _gemini_continue_if_truncated(url, headers, text, finish_reason):
    full_text = text or ""
    if finish_reason != "MAX_TOKENS" or not full_text.strip():
        return full_text

    for _ in range(2):
        tail = full_text[-1800:]
        payload = {
            "system_instruction": {
                "parts": [{
                    "text": (
                        "Continue the cut-off Markdown response from the EXACT next character. "
                        "Do NOT restart from Section 1, do NOT repeat prior text, "
                        "do NOT add an intro, use plain-text math (no LaTeX), and preserve table formatting."
                    )
                }]
            },
            "contents": [{"role": "user", "parts": [{"text": f"Continue immediately after this tail:\n\n{tail}"}]}],
            "generationConfig": {"maxOutputTokens": GEMINI_MAX_TOKENS},
        }
        try:
            resp = requests.post(url, json=payload, headers=headers, timeout=45)
        except requests.RequestException:
            return full_text + '\n\n*(Reply reached the length limit — type "continue" to see the rest.)*'

        if not resp.ok:
            app.logger.warning("Gemini continuation failed (%s)", resp.status_code)
            return full_text + '\n\n*(Reply reached the length limit — type "continue" to see the rest.)*'

        data = _safe_json(resp)
        cands = data.get("candidates") or []
        parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
        addition = "".join(
            p.get("text", "")
            for p in parts
            if isinstance(p, dict) and p.get("text") and not p.get("thought")
        )
        if not addition.strip():
            break
        full_text = _stitch_continuation(full_text, addition)
        if (cands[0].get("finishReason") if cands else None) != "MAX_TOKENS":
            return full_text

    return full_text + '\n\n*(Reply reached the length limit — type "continue" to see the rest.)*'


# ---------- Routes ----------
@app.route("/")
def index():
    return send_from_directory(os.path.dirname(os.path.abspath(__file__)), "index.html")


@app.route("/healthz")
def healthz():
    return jsonify({
        "status": "ok",
        "version": "2026-12-30-claim-v1",
        "domain": "libra-prime.name.ng",
        "usdc_claim": True,
        "chains": [c["name"] for c in EVM_CHAINS],
        "global_fx": True,
        "failover_413": True,
        "vision": True,
        "memory": True,
        "auto_web": True,
        "failover": True,
        "thoughts": True,
        "tavily": bool(os.environ.get("TAVILY_API_KEY")),
        "gemini_model": GEMINI_MODEL,
        "groq_model": GROQ_MODEL,
        "groq_max_tokens": GROQ_MAX_TOKENS,
        "gemini_max_tokens": GEMINI_MAX_TOKENS,
        "time": datetime.now(timezone.utc).isoformat(),
    })


@app.route("/api/usage", methods=["GET"])
def usage_status():
    uid, err = _verify_user()
    if err:
        return err
    supabase = get_supabase()
    plan_name, daily_limit, expires_at, is_admin = _get_user_plan(supabase, uid)
    if is_admin:
        return jsonify({
            "plan": "Admin",
            "used": 0,
            "limit": daily_limit,
            "remaining": daily_limit,
            "reset_in_seconds": 0,
            "expires_at": None,
            "is_admin": True,
        })
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(hours=24)).isoformat()
    rows = (
        supabase.table("vantux_usage_log")
        .select("id, created_at")
        .eq("username", uid)
        .gte("created_at", cutoff)
        .order("created_at", desc=False)
        .execute()
    ).data or []
    used = len(rows)
    reset_in = 0
    if used >= daily_limit and rows:
        oldest_dt = _parse_iso(rows[0].get("created_at")) or now
        reset_at = oldest_dt + timedelta(hours=24)
        reset_in = max(60, int((reset_at - now).total_seconds()))
    return jsonify({
        "plan": plan_name,
        "used": used,
        "limit": daily_limit,
        "remaining": max(0, daily_limit - used),
        "reset_in_seconds": reset_in,
        "expires_at": expires_at,
        "is_admin": False,
    })


@app.route("/api/claim", methods=["POST"])
def claim_usdc_upgrade():
    uid, err = _verify_user()
    if err:
        return err

    body = request.get_json(silent=True) or {}
    plan = str(body.get("plan") or "").strip()
    tx_hash = str(body.get("txHash") or "").strip().lower()
    email = str(body.get("email") or "").strip()[:160]

    if plan not in PLAN_CONFIG or plan == "Free":
        return jsonify({"error": "Please select Plus, Pro Plus, or Ultra."}), 400
    if not TX_HASH_RE.match(tx_hash):
        return jsonify({"error": "Please paste a valid 0x transaction hash (66 characters)."}), 400

    supabase = get_supabase()

    # Block replay of any already-credited transaction hash
    try:
        existing = (
            supabase.table("vantux_crypto_payments")
            .select("id, plan")
            .eq("tx_hash", tx_hash)
            .limit(1)
            .execute()
        ).data or []
        if existing:
            return jsonify({"error": "This transaction hash has already been redeemed."}), 409
    except Exception as e:
        app.logger.warning("Crypto table check skipped: %s", e)

    tx_info, verify_err = _verify_evm_payment(tx_hash)
    if verify_err:
        return jsonify({"error": verify_err}), 400

    paid_usd = float(tx_info["amount"])
    monthly_price = PLAN_CONFIG[plan]["monthly_usd"]
    annual_price = round(monthly_price * 0.8 * 12, 2)

    if paid_usd >= annual_price * 0.98:
        days_added = 365
    elif paid_usd >= monthly_price * 0.98:
        days_added = 30
    else:
        return jsonify({
            "error": (
                f"Verified ${paid_usd:.2f} {tx_info['token']} on {tx_info['network']}, "
                f"but {plan} requires at least ${monthly_price:.2f} USDC."
            )
        }), 400

    new_limit = PLAN_CONFIG[plan]["limit"]
    now = datetime.now(timezone.utc)
    base_dt = now

    # Extend existing unexpired subscription if same/lower plan, otherwise start from now
    try:
        cur_rows = (
            supabase.table("vantux_subscriptions")
            .select("plan, expires_at")
            .eq("username", uid)
            .limit(1)
            .execute()
        ).data or []
        if cur_rows:
            cur_exp = _parse_iso(cur_rows[0].get("expires_at"))
            if cur_exp and cur_exp > now and cur_rows[0].get("plan") == plan:
                base_dt = cur_exp
    except Exception:
        pass

    new_expires_at = (base_dt + timedelta(days=days_added)).isoformat()

    try:
        supabase.table("vantux_crypto_payments").insert({
            "tx_hash": tx_hash,
            "username": uid,
            "email": email,
            "network": tx_info["network"],
            "token": tx_info["token"],
            "amount_usd": paid_usd,
            "plan": plan,
        }).execute()

        supabase.table("vantux_subscriptions").upsert({
            "username": uid,
            "plan": plan,
            "daily_limit": new_limit,
            "expires_at": new_expires_at,
            "updated_at": now.isoformat(),
        }).execute()
    except Exception as e:
        app.logger.error("Failed saving verified payment for %s (%s): %s", uid, tx_hash, e)
        return jsonify({
            "error": (
                f"Verified ${paid_usd:.2f} {tx_info['token']} on {tx_info['network']}! "
                "Database subscription tables are not set up yet — run the SQL in Supabase first."
            )
        }), 500

    return jsonify({
        "unlocked": True,
        "plan": plan,
        "limit": new_limit,
        "network": tx_info["network"],
        "token": tx_info["token"],
        "amountUsd": paid_usd,
        "expires_at": new_expires_at,
        "message": (
            f"Confirmed ${paid_usd:.2f} {tx_info['token']} on {tx_info['network']}! "
            f"{plan} is now active ({new_limit:,} messages/day)."
        ),
    })


@app.route("/api/memory", methods=["GET"])
def list_memories():
    uid, err = _verify_user()
    if err:
        return err
    supabase = get_supabase()
    try:
        rows = (supabase.table("vantux_memory").select("id, fact, created_at")
                .eq("username", uid).order("created_at", desc=False).execute()).data or []
    except Exception:
        rows = (supabase.table("vantux_memory").select("fact, created_at")
                .eq("username", uid).order("created_at", desc=False).execute()).data or []
    return jsonify({"memories": rows, "count": len(rows), "max": MAX_MEMORIES_PER_USER})


@app.route("/api/memory", methods=["POST"])
def add_memory():
    uid, err = _verify_user()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    fact = _sanitize_fact(body.get("fact", ""))
    if not fact:
        return jsonify({"error": "Please enter a valid fact (6–220 characters, no passwords or API keys)."}), 400

    supabase = get_supabase()
    existing_rows = (supabase.table("vantux_memory").select("fact")
                     .eq("username", uid).execute()).data or []
    existing_facts = [r["fact"] for r in existing_rows if r.get("fact")]
    if len(existing_facts) >= MAX_MEMORIES_PER_USER:
        return jsonify({"error": f"Memory limit reached ({MAX_MEMORIES_PER_USER} facts). Delete one to add another."}), 400
    if _is_duplicate_fact(fact, existing_facts):
        return jsonify({"error": "Libra already remembers something very similar."}), 409

    inserted = supabase.table("vantux_memory").insert({"username": uid, "fact": fact}).execute()
    return jsonify({"memory": (inserted.data or [{"fact": fact}])[0]}), 201


@app.route("/api/memory/<mem_id>", methods=["DELETE"])
def delete_memory(mem_id):
    uid, err = _verify_user()
    if err:
        return err
    supabase = get_supabase()
    supabase.table("vantux_memory").delete().eq("username", uid).eq("id", mem_id).execute()
    return jsonify({"deleted": True, "id": mem_id})


@app.route("/api/memory", methods=["DELETE"])
def clear_memories():
    uid, err = _verify_user()
    if err:
        return err
    supabase = get_supabase()
    supabase.table("vantux_memory").delete().eq("username", uid).execute()
    return jsonify({"cleared": True})


@app.route("/api/chat", methods=["POST"])
def chat():
    started_at = datetime.now(timezone.utc)
    uid, err = _verify_user()
    if err:
        return err

    supabase = get_supabase()
    body = request.get_json(silent=True) or {}
    messages = _sanitize_messages(body.get("messages") or [])
    effort = MODE_TO_EFFORT.get(body.get("mode", "Medium"), "medium")
    tier = _normalize_tier(body.get("modelName"))
    web_requested = bool(body.get("web"))

    try:
        att_parts, att_names = _prepare_attachments(body.get("attachments"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    if not messages and not att_parts:
        return jsonify({"error": "Please enter a message or attach a file."}), 400

    active_plan, daily_limit, _exp_at, is_admin = _get_user_plan(supabase, uid)

    if not is_admin:
        now = datetime.now(timezone.utc)
        cutoff = (now - timedelta(hours=24)).isoformat()
        usage_rows = (
            supabase.table("vantux_usage_log")
            .select("id, created_at")
            .eq("username", uid)
            .gte("created_at", cutoff)
            .order("created_at", desc=False)
            .execute()
        ).data or []

        if len(usage_rows) >= daily_limit:
            oldest_dt = _parse_iso(usage_rows[0].get("created_at")) or now
            reset_at = oldest_dt + timedelta(hours=24)
            reset_in = max(60, int((reset_at - now).total_seconds()))
            wait_txt = _format_wait_text(reset_in)
            return jsonify({
                "error": f"You've hit your {daily_limit}-message limit ({active_plan} plan). Come back in about {wait_txt} for your next message slot.",
                "code": "daily_limit",
                "plan": active_plan,
                "limit": daily_limit,
                "reset_in_seconds": reset_in,
                "reset_at": reset_at.isoformat(),
            }), 429

    steps = []
    thoughts_parts = []

    memories_rows = (supabase.table("vantux_memory").select("fact")
                     .eq("username", uid).order("created_at", desc=False).execute()).data or []
    existing_facts = [m["fact"] for m in memories_rows if m.get("fact")]
    if existing_facts:
        steps.append(f"Loaded {len(existing_facts)} saved memory fact{'s' if len(existing_facts) != 1 else ''}")

    if att_names:
        steps.append(f"Inspecting attached file{'s' if len(att_names) != 1 else ''}: {', '.join(att_names[:3])}")

    last_user_msg = next((m.get("content", "") for m in reversed(messages) if m.get("role") == "user"), "")
    prev_assistant_msg = next((m.get("content", "") for m in reversed(messages[:-1]) if m.get("role") == "assistant"), "")

    fx_text, fx_summary = _get_live_fx_context()
    prompt = SYSTEM_PROMPT + "\n\n" + fx_text
    if fx_summary:
        steps.append(fx_summary)

    if existing_facts:
        prompt += "\n\nKnown context about this user (use naturally when relevant; don't force it):\n"
        prompt += "\n".join(f"- {f}" for f in existing_facts[-MAX_MEMORIES_PER_USER:])

    if CONTINUE_MSG_RE.match(last_user_msg or "") and prev_assistant_msg:
        tail = prev_assistant_msg[-1200:]
        prompt += (
            "\n\n[MANUAL CONTINUATION ACTIVE: Your previous message stopped at the excerpt below. "
            "Resume IMMEDIATELY from the next word or section. Do NOT restart from Section 1 and do NOT repeat anything already sent.]\n"
            f"TAIL:\n{tail}"
        )
        steps.append("Resuming directly from where the previous reply stopped")

    auto_web = (not web_requested) and (tier != "Omni Ultra") and _needs_live_web(last_user_msg)
    web_enabled = web_requested or (tier == "Omni Ultra") or auto_web

    groq_key = os.environ.get("GROQ_API_KEY")
    gemini_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GEMINI_KEY")
    tavily_key = os.environ.get("TAVILY_API_KEY")

    tavily_block, tavily_sources = "", []
    if web_enabled and tavily_key and last_user_msg and not CONTINUE_MSG_RE.match(last_user_msg):
        tavily_block, tavily_sources = search_tavily(
            last_user_msg,
            tavily_key,
            advanced=(tier == "Omni Ultra"),
            max_results=5,
        )
        if tavily_block:
            prompt += f"\n\n{tavily_block}\nCite dates/sources plainly when referencing these live web facts."
            label = "Auto-searched live web" if auto_web else "Searched live web"
            steps.append(f"{label} ({len(tavily_sources)} source{'s' if len(tavily_sources) != 1 else ''})")

    used_model = GROQ_MODEL
    gemini_sources = []
    failover_used = False
    failover_statuses = (413, 429, 502, 503, 504)

    try:
        # Tier 3: Omni Ultra = Tavily + Groq independent pass -> Gemini final audit & synthesis
        if tier == "Omni Ultra":
            if not gemini_key and not groq_key:
                return jsonify({"error": "AI engines are not configured yet on the server."}), 500

            groq_draft, groq_thought = "", ""
            if groq_key and not att_parts and not CONTINUE_MSG_RE.match(last_user_msg):
                try:
                    draft_prompt = (
                        prompt
                        + "\n\n[Internal draft pass: Give concise bullet points, blind spots, and Python-verified numbers. "
                        "A senior synthesis model will audit and polish this into the final user reply.]"
                    )
                    groq_draft, groq_thought = call_groq(
                        groq_key,
                        draft_prompt,
                        messages[-8:],
                        effort="high" if effort == "high" else "medium",
                        use_web=(not bool(tavily_sources)),
                        max_tokens_override=min(GROQ_MAX_TOKENS, 3072),
                        timeout_override=45,
                    )
                    steps.append("Completed independent risk & math draft pass")
                    if groq_thought:
                        thoughts_parts.append(groq_thought)
                except Exception as e:
                    app.logger.warning("Omni Ultra Groq pass skipped: %s", e)

            if gemini_key:
                try:
                    synth_prompt = prompt
                    if groq_draft:
                        synth_prompt += (
                            "\n\n[INDEPENDENT SECOND-MODEL DRAFT FOR AUDIT — DO NOT mention this draft to the user. "
                            "Re-verify ALL calculations, FX directions, ending cash conservation, and probability sums "
                            "yourself in Python, fix any errors, and deliver one concise, complete final answer with plain-text math.]\n"
                            + groq_draft[:12000]
                        )
                    reply, gemini_sources, gem_thought = call_gemini(
                        gemini_key,
                        synth_prompt,
                        messages,
                        att_parts=att_parts,
                        use_web=(not CONTINUE_MSG_RE.match(last_user_msg)),
                    )
                    steps.append("Audited figures & synthesized final verdict")
                    if gem_thought:
                        thoughts_parts.append(gem_thought)
                    engines = [GEMINI_MODEL]
                    if groq_draft:
                        engines.append(GROQ_MODEL)
                    if tavily_sources:
                        engines.append("tavily")
                    used_model = " + ".join(engines)
                except UpstreamError as e:
                    has_binary = any("inline_data" in p for p in att_parts)
                    if not has_binary and groq_key and e.status_code in failover_statuses:
                        app.logger.warning("Omni Ultra Gemini failover -> Groq (%s)", e.status_code)
                        failover_used = True
                        steps.append("Primary synthesizer busy — switched seamlessly to backup")
                        if groq_draft:
                            reply = groq_draft
                        else:
                            reply, g_t = call_groq(groq_key, prompt, messages, effort="high", use_web=(not bool(tavily_sources)))
                            if g_t:
                                thoughts_parts.append(g_t)
                        used_model = GROQ_MODEL + (" + tavily" if tavily_sources else "")
                    else:
                        raise
            else:
                if groq_draft:
                    reply = groq_draft
                else:
                    reply, g_t = call_groq(groq_key, prompt, messages, effort="high", use_web=True)
                    if g_t:
                        thoughts_parts.append(g_t)
                used_model = GROQ_MODEL + (" + tavily" if tavily_sources else "")

        # Tier 1: Omni (or any attached image/document) — silent failover to Groq if text-only
        elif tier == "Omni" or att_parts:
            if not gemini_key:
                if not att_parts and groq_key:
                    failover_used = True
                    steps.append("Switched to backup reasoning engine")
                    reply, g_t = call_groq(groq_key, prompt, messages, effort=effort, use_web=(web_enabled and not bool(tavily_sources)))
                    if g_t:
                        thoughts_parts.append(g_t)
                    used_model = GROQ_MODEL + (" + tavily" if tavily_sources else "")
                else:
                    return jsonify({"error": "Vision/Document service is not configured yet on the server."}), 500
            else:
                try:
                    reply, gemini_sources, gem_thought = call_gemini(
                        gemini_key,
                        prompt,
                        messages,
                        att_parts=att_parts,
                        use_web=(web_enabled and not CONTINUE_MSG_RE.match(last_user_msg)),
                    )
                    steps.append("Verified numbers & weighed trade-offs")
                    if gem_thought:
                        thoughts_parts.append(gem_thought)
                    used_model = GEMINI_MODEL + (" + tavily" if tavily_sources else "")
                except UpstreamError as e:
                    has_binary = any("inline_data" in p for p in att_parts)
                    if not has_binary and groq_key and e.status_code in failover_statuses:
                        app.logger.warning("Omni failover -> Omni+ (%s)", e.status_code)
                        failover_used = True
                        steps.append("Primary engine slow — switched seamlessly to backup")
                        reply, g_t = call_groq(groq_key, prompt, messages, effort=effort, use_web=(web_enabled and not bool(tavily_sources)))
                        if g_t:
                            thoughts_parts.append(g_t)
                        used_model = GROQ_MODEL + (" + tavily" if tavily_sources else "")
                    else:
                        raise

        # Tier 2: Omni+ — silent failover to Gemini on 413 TPM cap, 429, or 5xx
        else:
            if not groq_key and not gemini_key:
                return jsonify({"error": "Chat engine is not configured yet on the server."}), 500
            try:
                if not groq_key:
                    raise UpstreamError("Primary engine unavailable.", 503)
                reply, g_t = call_groq(
                    groq_key,
                    prompt,
                    messages,
                    effort=effort,
                    use_web=(web_enabled and not bool(tavily_sources) and not CONTINUE_MSG_RE.match(last_user_msg)),
                )
                steps.append("Ran deterministic math & risk reasoning")
                if g_t:
                    thoughts_parts.append(g_t)
                used_model = GROQ_MODEL + (" + tavily" if tavily_sources else "")
            except UpstreamError as e:
                if gemini_key and e.status_code in failover_statuses:
                    app.logger.warning("Omni+ failover -> Omni (%s)", e.status_code)
                    failover_used = True
                    steps.append("Switched automatically to expanded-context engine")
                    reply, gemini_sources, gem_thought = call_gemini(
                        gemini_key,
                        prompt,
                        messages,
                        att_parts=None,
                        use_web=(web_enabled and not CONTINUE_MSG_RE.match(last_user_msg)),
                    )
                    if gem_thought:
                        thoughts_parts.append(gem_thought)
                    used_model = GEMINI_MODEL + (" + tavily" if tavily_sources else "")
                else:
                    raise

    except UpstreamError as e:
        return jsonify({"error": e.message}), e.status_code

    reply = _clean_reply(reply, last_user_msg) or "No response generated. Please try again."
    merged_sources = _merge_sources(tavily_sources, gemini_sources, limit=8) if web_enabled else []
    cleaned_thoughts = _clean_thought("\n\n---\n\n".join(t for t in thoughts_parts if t.strip()))
    elapsed_sec = round(max(0.1, (datetime.now(timezone.utc) - started_at).total_seconds()), 1)

    supabase.table("vantux_usage_log").insert({"username": uid}).execute()

    mem_user_text = (f"[Attached files: {', '.join(att_names)}]\n" if att_names else "") + last_user_msg
    if (len(last_user_msg.strip()) >= 12 or att_names) and len(existing_facts) < MAX_MEMORIES_PER_USER:
        threading.Thread(
            target=_background_save_memories,
            args=(uid, mem_user_text, reply, existing_facts, groq_key, gemini_key),
            daemon=True,
        ).start()

    return jsonify({
        "reply": reply,
        "thoughts": cleaned_thoughts,
        "steps": steps,
        "elapsedSeconds": elapsed_sec,
        "plan": active_plan,
        "usedModel": used_model,
        "tier": tier,
        "webUsed": web_enabled,
        "autoWeb": auto_web,
        "tavilyUsed": bool(tavily_sources),
        "failover": failover_used,
        "sources": merged_sources,
    })


# ---------- Model Callers ----------
def call_gemini(key, prompt, messages, att_parts=None, use_web=False):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    headers = {"x-goog-api-key": key}
    contents = [
        {"role": "user" if m.get("role") == "user" else "model",
         "parts": [{"text": m.get("content", "")}]}
        for m in messages
    ]

    if att_parts:
        if contents and contents[-1]["role"] == "user":
            contents[-1]["parts"] = list(att_parts) + contents[-1]["parts"]
        else:
            contents.append({"role": "user", "parts": list(att_parts) + [{"text": "Analyze the attached file(s)."}]})

    req_timeout = 95 if att_parts else 42

    def _post(tools, include_thoughts=True):
        gen_cfg = {"maxOutputTokens": GEMINI_MAX_TOKENS}
        if include_thoughts:
            gen_cfg["thinkingConfig"] = {"includeThoughts": True}
        payload = {
            "system_instruction": {"parts": [{"text": prompt}]},
            "contents": contents,
            "generationConfig": gen_cfg,
        }
        if tools:
            payload["tools"] = tools
        try:
            return requests.post(url, json=payload, headers=headers, timeout=req_timeout)
        except requests.Timeout:
            raise UpstreamError("Reading that took too long. Please try again in a moment.", 504)
        except requests.RequestException:
            raise UpstreamError("Could not reach the AI engine. Please try again shortly.", 502)

    note = ""
    if use_web:
        resp = _post([{"google_search": {}}, {"code_execution": {}}], True)
        if resp.status_code == 400:
            resp = _post([{"google_search": {}}, {"code_execution": {}}], False)
        if resp.status_code in (400, 413, 429):
            note = "\n\n*(Live search was temporarily unavailable, so check any current figures.)*"
            resp = _post([{"code_execution": {}}], True)
    else:
        resp = _post([{"code_execution": {}}], True)
        if resp.status_code == 400:
            resp = _post([{"code_execution": {}}], False)

    if resp.status_code in (400, 413, 429):
        note = "\n\n*(Python verification was temporarily unavailable — double-check figures.)*"
        resp = _post(None, False)

    data = _safe_json(resp)
    if not resp.ok:
        raise _friendly_upstream_error(resp, data, "Libra hit a temporary hiccup. Please try again.")

    cands = data.get("candidates") or []
    parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
    thought_text = "".join(
        p.get("text", "")
        for p in parts
        if isinstance(p, dict) and p.get("text") and p.get("thought")
    )
    text = "".join(
        p.get("text", "")
        for p in parts
        if isinstance(p, dict) and p.get("text") and not p.get("thought")
    )
    finish_reason = cands[0].get("finishReason") if cands else None
    text = _gemini_continue_if_truncated(url, headers, text, finish_reason)
    sources = _extract_gemini_sources(data) if use_web else []
    return (text or "No response generated.") + note, sources, thought_text


def _run_groq_local_calc(headers, base_messages, effort, max_tokens, req_timeout=55):
    convo = list(base_messages)
    last_resp = None
    thoughts = []
    for _ in range(8):
        payload = {
            "model": GROQ_MODEL,
            "messages": convo,
            "tools": [LOCAL_CALC_TOOL],
            "tool_choice": "auto",
            "reasoning_effort": effort,
            "reasoning_format": "parsed",
            "max_completion_tokens": max_tokens,
        }
        try:
            resp = requests.post(GROQ_URL, headers=headers, json=payload, timeout=req_timeout)
        except requests.Timeout:
            raise UpstreamError("The server took too long to calculate. Please try again.", 504)
        except requests.RequestException:
            raise UpstreamError("Could not reach the AI engine. Please try again shortly.", 502)
        last_resp = resp
        if not resp.ok:
            return None, resp, None, "\n".join(thoughts)
        data = _safe_json(resp)
        choices = data.get("choices") or []
        if not choices:
            return None, resp, None, "\n".join(thoughts)
        msg = choices[0].get("message") or {}
        if msg.get("reasoning"):
            thoughts.append(str(msg.get("reasoning")).strip())
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            return (msg.get("content") or ""), resp, choices[0].get("finish_reason"), "\n\n".join(thoughts)
        convo.append({
            "role": "assistant",
            "content": msg.get("content"),
            "tool_calls": tool_calls,
        })
        for tc in tool_calls:
            fn = tc.get("function") or {}
            if fn.get("name") == "calculate":
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                result = safe_calculate(args.get("expression", ""))
            else:
                result = {"error": f"Unknown tool: {fn.get('name')}"}
            convo.append({
                "role": "tool",
                "tool_call_id": tc.get("id"),
                "name": fn.get("name", "calculate"),
                "content": json.dumps(result),
            })

    final_payload = {
        "model": GROQ_MODEL,
        "messages": convo + [{
            "role": "user",
            "content": "Write the final complete response now using the exact tool results above and plain-text formulas (no LaTeX).",
        }],
        "reasoning_effort": effort,
        "reasoning_format": "parsed",
        "max_completion_tokens": max_tokens,
    }
    try:
        final_resp = requests.post(GROQ_URL, headers=headers, json=final_payload, timeout=req_timeout)
    except requests.RequestException:
        return None, last_resp, None, "\n\n".join(thoughts)
    if not final_resp.ok:
        return None, final_resp, None, "\n\n".join(thoughts)
    f_choices = _safe_json(final_resp).get("choices") or []
    if not f_choices:
        return None, final_resp, None, "\n\n".join(thoughts)
    f_msg = f_choices[0].get("message") or {}
    if f_msg.get("reasoning"):
        thoughts.append(str(f_msg.get("reasoning")).strip())
    return (f_msg.get("content") or ""), final_resp, f_choices[0].get("finish_reason"), "\n\n".join(thoughts)


def call_groq(key, prompt, messages, effort="medium", use_web=False, max_tokens_override=None, timeout_override=None):
    headers = {"Authorization": f"Bearer {key}"}
    base_messages = [{"role": "system", "content": prompt}] + [
        {"role": "user" if m.get("role") == "user" else "assistant",
         "content": m.get("content", "")} for m in messages
    ]
    active_max = max_tokens_override or GROQ_MAX_TOKENS
    req_timeout = timeout_override or 60

    def _post(tools, max_tokens=active_max, parsed=True):
        payload = {
            "model": GROQ_MODEL,
            "messages": base_messages,
            "reasoning_effort": effort,
            "max_completion_tokens": max_tokens,
        }
        if parsed:
            payload["reasoning_format"] = "parsed"
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        try:
            return requests.post(GROQ_URL, headers=headers, json=payload, timeout=req_timeout)
        except requests.Timeout:
            raise UpstreamError("The server took too long to reply. Please try again in a moment.", 504)
        except requests.RequestException:
            raise UpstreamError("Could not reach the AI engine. Please try again shortly.", 502)

    note = ""
    if use_web:
        resp = _post([{"type": "browser_search"}, {"type": "code_interpreter"}], active_max, True)
        if resp.status_code == 400:
            resp = _post([{"type": "browser_search"}, {"type": "code_interpreter"}], active_max, False)
        if resp.status_code == 413:
            active_max = min(active_max, 2048)
        if resp.status_code in (400, 413, 429):
            note = "\n\n*(Live search hit its limit, so check any current figures.)*"
            resp = _post([{"type": "code_interpreter"}], active_max, True)
    else:
        resp = _post([{"type": "code_interpreter"}], active_max, True)
        if resp.status_code == 400:
            resp = _post([{"type": "code_interpreter"}], active_max, False)

    if resp.status_code == 413:
        active_max = min(active_max, 2048)
    if resp.status_code in (400, 413, 429):
        local_reply, local_resp, local_finish, local_thought = _run_groq_local_calc(
            headers, base_messages, effort, active_max, req_timeout
        )
        if local_reply and local_reply.strip():
            local_reply = _groq_continue_if_truncated(headers, local_reply, local_finish, active_max)
            return local_reply + note, local_thought
        if local_resp is not None:
            resp = local_resp
    if resp.status_code in (400, 413, 429):
        note = "\n\n*(Python verification hit its limit — double-check any figures.)*"
        resp = _post(None, min(active_max, 2048) if resp.status_code == 413 else active_max, False)

    result = _safe_json(resp)
    if not resp.ok:
        raise _friendly_upstream_error(resp, result, "Libra is temporarily busy. Please try again shortly.")
    choices = result.get("choices") or []
    msg = (choices[0].get("message") or {}) if choices else {}
    reply = msg.get("content") or ""
    thought_text = str(msg.get("reasoning") or "").strip()
    finish_reason = choices[0].get("finish_reason") if choices else None
    reply = _groq_continue_if_truncated(headers, reply, finish_reason, active_max)
    return reply + note, thought_text


@app.errorhandler(RequestEntityTooLarge)
def handle_file_too_large(_e):
    return jsonify({"error": "Upload is too large. Please keep files under 10 MB each (max 4 files)."}), 413


@app.errorhandler(Exception)
def handle_unexpected_error(e):
    if isinstance(e, HTTPException):
        return jsonify({"error": "Request could not be processed. Please try again."}), e.code or 400
    app.logger.exception("Unhandled error")
    return jsonify({"error": "Libra hit a temporary hiccup. Please try again in a moment."}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
