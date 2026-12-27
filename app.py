"""
Libra - Flask backend for Render.

Environment variables (set in Render, never in code):
  SUPABASE_URL, SUPABASE_KEY, GROQ_API_KEY,
  GEMINI_API_KEY (or GEMINI_KEY), FIREBASE_CREDENTIALS (service-account JSON)
"""
import os
import re
import ast
import json
import math
import operator
from datetime import datetime, timedelta, timezone

import requests
import firebase_admin
from firebase_admin import credentials, auth as firebase_auth
from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS
from supabase import create_client
from werkzeug.exceptions import HTTPException

app = Flask(__name__)
CORS(app)  # tighten to your frontend origin once it's live

DAILY_MESSAGE_LIMIT = 15

SYSTEM_PROMPT = """You are Libra, the Sovereign What-If Simulation Engine, operating under a constitutional framework of radical honesty and real-world grounding. You help people pressure-test ideas and scenarios in any domain.

For an idea, decision or scenario, follow all four steps:
1. CANDID BREAKDOWN - state plainly what is strong, weak and missing. No flattery.
2. WHAT-IF PROBABILITY SIMULATION - ground it in current conditions; explain concretely what can go wrong, with probability-weighted reasoning where possible.
2i. BRAINSTORM - build solutions and mitigations for every weakness with the user.
3. CONCLUSION - a clear verdict tying it together and helping the user act with clarity instead of hype.
For a plain calculation or factual question, just answer it directly.

Math & Financial Accuracy (MANDATORY):
- NEVER compute powers, exponents, compound interest, annuities, roots, logarithms, FX conversions, NPV/IRR, amortization, break-even points, multi-step arithmetic, differences, percentages, or table totals mentally.
- ALWAYS run Python code (code_interpreter / code_execution) or the calculate tool to verify EVERY numerical calculation BEFORE writing your reply.
- Keep full precision for all intermediate values (like monthly rates r = i/12 and (1+r)^n); only round final displayed values at the very end, and state if you rounded.
- Copy the verified numbers consistently across every table, formula, breakdown, and takeaway.
- Distinguish percentage points (e.g., 10% to 15% = +5 percentage points) from relative percentage change (e.g., ₦166,684 more on ₦289,091 = +57.7%).

Principles:
- Never fabricate statistics, sources or events. If uncertain, say so.
- Use live search for anything time-sensitive, including prices and exchange rates, and give the date of any rate you use.
- No generic disclaimers; only flag specific facts you could not verify.
- Be direct, and pair criticism with a way forward.
- Keep responses tight unless the user asks for depth.

Formatting:
- Use Markdown tables for comparisons and tabular data. Use <br> to separate multiple bullet points inside a single table cell.
- Write multi-step calculations in LaTeX between $$ and $$, step by step, matching the exact verified numbers from your tool output.
- Inside LaTeX write a dollar sign as \\$ and naira as \\text{₦}.
- In normal sentences and table cells, write standalone currency amounts plainly like ₦50,000, N50k, or $500 — NEVER wrap a standalone price tag like $N50k$ in LaTeX dollar signs."""

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODEL = "openai/gpt-oss-120b"
GEMINI_MODEL = "gemini-4-hydrogen"

MODE_TO_EFFORT = {
    "Low": "low",
    "Medium": "medium",
    "High": "high",
    "Critical": "high",
    "Celestial": "high",
}

CITATION_MARKER_RE = re.compile(r"【[^】]*】")
MULTI_SPACE_RE = re.compile(r"(?<=\S) {2,}")  # keeps list and code indentation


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


# ---------- Safe Local Python AST Calculator (Tier 3 Backup) ----------
def _fin_fv(pmt, rate, nper, pv=0.0, when=0):
    """Positive future value: when=0 end of period (ordinary annuity), when=1 start of period."""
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
                    "description": "Python math expression, e.g. 50000 * ((1 + 0.10/12)**36 - 1) / (0.10/12) or fv(50000, 0.10/12, 36)"
                }
            },
            "required": ["expression"]
        }
    }
}


@app.route("/")
def index():
    return send_from_directory(os.path.dirname(os.path.abspath(__file__)), "index.html")


@app.route("/healthz")
def healthz():
    return jsonify({"status": "ok", "time": datetime.now(timezone.utc).isoformat()})


@app.route("/api/chat", methods=["POST"])
def chat():
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return jsonify({"error": "Missing Firebase ID token."}), 401
    try:
        uid = firebase_auth.verify_id_token(header[7:].strip())["uid"]
    except Exception as e:
        return jsonify({"error": f"Invalid or expired Firebase ID token: {e}"}), 401

    supabase = get_supabase()
    body = request.get_json(silent=True) or {}
    messages = body.get("messages") or []
    effort = MODE_TO_EFFORT.get(body.get("mode", "Medium"), "medium")

    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    usage = (supabase.table("vantux_usage_log").select("id")
             .eq("username", uid).gte("created_at", cutoff).execute())
    if len(usage.data or []) >= DAILY_MESSAGE_LIMIT:
        return jsonify({"error": f"You've reached your {DAILY_MESSAGE_LIMIT} messages for today.",
                        "code": "daily_limit"}), 429

    memories = (supabase.table("vantux_memory").select("fact")
                .eq("username", uid).order("created_at", desc=False).execute()).data or []
    prompt = SYSTEM_PROMPT
    if memories:
        prompt += "\n\nKnown context about this user (use only when relevant):\n"
        prompt += "\n".join(f"- {m['fact']}" for m in memories)

    try:
        if body.get("modelName") == "Omini":
            key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GEMINI_KEY")
            if not key:
                return jsonify({"error": "GEMINI_API_KEY missing in Render Environment Variables."}), 500
            reply = call_gemini(key, prompt, messages)
        else:
            key = os.environ.get("GROQ_API_KEY")
            if not key:
                return jsonify({"error": "GROQ_API_KEY missing in Render Environment Variables."}), 500
            reply = call_groq(key, prompt, messages, effort=effort)
    except UpstreamError as e:
        return jsonify({"error": e.message}), e.status_code

    reply = MULTI_SPACE_RE.sub(" ", CITATION_MARKER_RE.sub("", reply))
    supabase.table("vantux_usage_log").insert({"username": uid}).execute()
    return jsonify({"reply": reply})


def call_gemini(key, prompt, messages):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    headers = {"x-goog-api-key": key}
    contents = [{"role": "user" if m.get("role") == "user" else "model",
                 "parts": [{"text": m.get("content", "")}]} for m in messages]

    def _post(tools):
        payload = {
            "system_instruction": {"parts": [{"text": prompt}]},
            "contents": contents,
        }
        if tools:
            payload["tools"] = tools
        return requests.post(url, json=payload, headers=headers, timeout=90)

    note = ""
    # Tier 1: live Google Search + built-in Python Code Execution
    resp = _post([{"google_search": {}}, {"code_execution": {}}])
    if resp.status_code in (400, 413, 429):
        # Tier 2: keep exact Code Execution even if search hits a limit or conflict
        note = "\n\n*(Live search was temporarily unavailable, so check any current figures.)*"
        resp = _post([{"code_execution": {}}])
    if resp.status_code in (400, 413, 429):
        # Tier 3: plain fallback
        note = "\n\n*(Live search and Python verification were temporarily unavailable — double-check figures.)*"
        resp = _post(None)

    data = resp.json()
    if not resp.ok:
        raise UpstreamError(data.get("error", {}).get("message", "Gemini request failed."), resp.status_code)
    try:
        parts = data["candidates"][0]["content"]["parts"]
    except (IndexError, KeyError):
        return "No response generated."
    text = "".join(p.get("text", "") for p in parts if p.get("text") and not p.get("thought"))
    return (text or "No response generated.") + note


def _run_groq_local_calc(headers, base_messages, effort):
    """Tier 3 backup: Groq function calling against our safe local AST calculator."""
    convo = list(base_messages)
    for _ in range(5):
        payload = {
            "model": GROQ_MODEL,
            "messages": convo,
            "tools": [LOCAL_CALC_TOOL],
            "tool_choice": "auto",
            "reasoning_effort": effort,
        }
        resp = requests.post(GROQ_URL, headers=headers, json=payload, timeout=45)
        if not resp.ok:
            return None, resp
        data = resp.json()
        msg = data["choices"][0]["message"]
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            return (msg.get("content") or ""), resp
        convo.append({
            "role": "assistant",
            "content": msg.get("content") or "",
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
    return None, resp


def call_groq(key, prompt, messages, effort="medium"):
    headers = {"Authorization": f"Bearer {key}"}
    base_messages = [{"role": "system", "content": prompt}] + [
        {"role": "user" if m.get("role") == "user" else "assistant",
         "content": m.get("content", "")} for m in messages
    ]

    def _post(tools):
        payload = {
            "model": GROQ_MODEL,
            "messages": base_messages,
            "reasoning_effort": effort,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        return requests.post(GROQ_URL, headers=headers, json=payload, timeout=90)

    note = ""
    # Tier 1: built-in Browser Search + built-in Python Code Interpreter
    resp = _post([{"type": "browser_search"}, {"type": "code_interpreter"}])

    # Tier 2: if search hits a limit or conflict, keep built-in Python Code Interpreter
    if resp.status_code in (400, 413, 429):
        note = "\n\n*(Live search hit its limit, so check any current figures.)*"
        resp = _post([{"type": "code_interpreter"}])

    # Tier 3: if built-in sandbox fails, fall back to our safe local Python AST calculator
    if resp.status_code in (400, 413, 429):
        local_reply, local_resp = _run_groq_local_calc(headers, base_messages, effort)
        if local_reply is not None:
            return local_reply + note
        resp = local_resp

    # Tier 4: last-resort plain response
    if resp.status_code in (400, 413, 429):
        note = "\n\n*(Live search and Python verification hit their limit — double-check any figures.)*"
        resp = _post(None)

    result = resp.json()
    if not resp.ok:
        raise UpstreamError((result.get("error") or {}).get("message", "Engine throttled"), resp.status_code)
    reply = result["choices"][0]["message"].get("content") or ""
    return reply + note


@app.errorhandler(Exception)
def handle_unexpected_error(e):
    if isinstance(e, HTTPException):
        return e
    app.logger.exception("Unhandled error")
    return jsonify({"error": f"Backend error: {type(e).__name__}: {e}"}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
