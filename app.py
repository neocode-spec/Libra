"""
Libra - Flask backend for Render.

Environment variables (set in Render, never in code):
  SUPABASE_URL, SUPABASE_KEY, GROQ_API_KEY,
  GEMINI_API_KEY (or GEMINI_KEY), FIREBASE_CREDENTIALS (service-account JSON)
"""
import os
import re
import json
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

Principles:
- Never fabricate statistics, sources or events. If uncertain, say so.
- Use live search for anything time-sensitive, including prices and exchange rates, and give the date of any rate you use.
- No generic disclaimers; only flag specific facts you could not verify.
- Be direct, and pair criticism with a way forward.
- Keep responses tight unless the user asks for depth.

Formatting:
- Use Markdown tables for comparisons and tabular data.
- Write calculations in LaTeX between $$ and $$, step by step, and check the arithmetic.
- Inside LaTeX write a dollar sign as \\$ and naira as \\text{₦}. In normal sentences write prices plainly, like $500."""

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODEL = "openai/gpt-oss-120b"
GEMINI_MODEL = "gemini-4-hydrogen"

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
            reply = call_groq(key, prompt, messages)
    except UpstreamError as e:
        return jsonify({"error": e.message}), e.status_code

    reply = MULTI_SPACE_RE.sub(" ", CITATION_MARKER_RE.sub("", reply))
    supabase.table("vantux_usage_log").insert({"username": uid}).execute()
    return jsonify({"reply": reply})


def call_gemini(key, prompt, messages):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    payload = {
        "system_instruction": {"parts": [{"text": prompt}]},
        "contents": [{"role": "user" if m.get("role") == "user" else "model",
                      "parts": [{"text": m.get("content", "")}]} for m in messages],
        "tools": [{"google_search": {}}],
    }
    resp = requests.post(url, json=payload, headers={"x-goog-api-key": key}, timeout=90)
    data = resp.json()
    if not resp.ok:
        raise UpstreamError(data.get("error", {}).get("message", "Gemini request failed."), resp.status_code)
    try:
        parts = data["candidates"][0]["content"]["parts"]
    except (IndexError, KeyError):
        return "No response generated."
    return "".join(p.get("text", "") for p in parts if not p.get("thought")) or "No response generated."


def call_groq(key, prompt, messages):
    payload = {
        "model": GROQ_MODEL,
        "messages": [{"role": "system", "content": prompt}] + [
            {"role": "user" if m.get("role") == "user" else "assistant",
             "content": m.get("content", "")} for m in messages],
        "tools": [{"type": "browser_search"}],
        "tool_choice": "auto",
    }
    headers = {"Authorization": f"Bearer {key}"}
    limited = False
    resp = requests.post(GROQ_URL, headers=headers, json=payload, timeout=90)
    if resp.status_code in (429, 413):  # retry without search
        limited = True
        del payload["tools"], payload["tool_choice"]
        resp = requests.post(GROQ_URL, headers=headers, json=payload, timeout=90)
    result = resp.json()
    if not resp.ok:
        raise UpstreamError((result.get("error") or {}).get("message", "Engine throttled"), resp.status_code)
    reply = result["choices"][0]["message"].get("content") or ""
    if limited:
        reply += "\n\n*(Live search hit its limit, so check any current figures.)*"
    return reply


@app.errorhandler(Exception)
def handle_unexpected_error(e):
    if isinstance(e, HTTPException):
        return e
    app.logger.exception("Unhandled error")
    return jsonify({"error": f"Backend error: {type(e).__name__}: {e}"}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
