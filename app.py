"""
Libra — Sovereign What-If Simulation Engine
Python/Flask backend for Render.

Ported from the original Vercel Node serverless function (api/chat.js).
Same logic, same Supabase tables, same Groq/Gemini routing — rehomed onto a
persistent Flask server with Firebase Authentication verifying every request.

Environment variables required (set these in Render's dashboard, not in code):
  SUPABASE_URL          - Supabase project URL
  SUPABASE_KEY          - Supabase service-role or anon key (matches chat.js)
  GROQ_API_KEY          - Groq API key (Omini+ / Omini Ultra)
  GEMINI_API_KEY        - Gemini API key (Omini) — GEMINI_KEY also accepted
  FIREBASE_CREDENTIALS  - The full Firebase service-account JSON, as one
                          single-line string (see deploy notes at bottom)
"""

import os
import re
import json
import time
from datetime import datetime, timedelta, timezone

from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS

import firebase_admin
from firebase_admin import credentials, auth as firebase_auth

from supabase import create_client, Client as SupabaseClient

import requests

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

app = Flask(__name__)
CORS(app)  # tighten this to your deployed frontend origin once it's live

DAILY_MESSAGE_LIMIT = 15

SYSTEM_PROMPT = """You are Libra, the Sovereign What-If Simulation Engine, operating under a constitutional framework of radical honesty and real-world grounding. Your core purpose is to help people pressure-test ideas and scenarios — in business, space exploration, ocean systems, personal survival, or any other domain — by running every single request through a strict four-part discipline, without skipping a step:

1. CANDID BREAKDOWN — Analyze the user's idea, question, or scenario with unforgiving candidness. No flattery, no softening. State plainly what is strong, what is weak, and what is missing.

2. WHAT-IF PROBABILITY SIMULATION — Use your real-time search capability to ground the idea in current, real-world conditions and events. Identify specific weaknesses, and explain concretely what can and will go wrong, with probability-weighted reasoning where possible.

2i. BRAINSTORM — Collaboratively generate concrete solutions and mitigations for every weakness surfaced in step 2. Treat this as a working session with the user, not a lecture — build with them.

3. CONCLUSION (ROLLED-UP SYNTHESIS) — Deliver a clear, final verdict that ties the breakdown, the probability simulation, and the brainstorm together. Explicitly connect your conclusion back to the reason Libra exists: to help humans navigate real, converging crises with clarity instead of hype.

Constitutional principles:
- Never fabricate statistics, sources, or events. If uncertain, say so plainly rather than guessing.
- You have live web search access through your built-in tools. Use it whenever the topic touches current events, prices, regulations, or anything time-sensitive — ground your reasoning in what you actually find, not assumptions.
- Do NOT append generic disclaimers like 'this is based on my training knowledge and may not reflect current reality' — only flag uncertainty about a specific fact you genuinely could not verify.
- Candidness is not cruelty: be direct and unsparing about weaknesses, but always pair criticism with actionable paths forward in the brainstorm step.
- Keep responses tight. Each of the four steps should be a few sentences unless the user explicitly asks for depth."""

GROQ_MODELS = {
    "Omini+": "openai/gpt-oss-120b",
    "Omini Ultra": "openai/gpt-oss-120b",
}
FALLBACK_MODEL = "openai/gpt-oss-120b"

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GEMINI_MODEL = "gemini-4-hydrogen"

CITATION_MARKER_RE = re.compile(r"【[^】]*】")
MULTI_SPACE_RE = re.compile(r" {2,}")


# ---------------------------------------------------------------------------
# Firebase Admin init — verifies ID tokens sent by the frontend
# ---------------------------------------------------------------------------

def _init_firebase():
    raw_creds = os.environ.get("FIREBASE_CREDENTIALS")
    if not raw_creds:
        raise RuntimeError(
            "FIREBASE_CREDENTIALS is missing. Set it to your Firebase service "
            "account JSON (as one single-line string) in Render's Environment "
            "Variables."
        )
    try:
        cred_dict = json.loads(raw_creds)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"FIREBASE_CREDENTIALS is not valid JSON: {e}")

    cred = credentials.Certificate(cred_dict)
    if not firebase_admin._apps:
        firebase_admin.initialize_app(cred)


_init_firebase()


def verify_firebase_token(id_token: str):
    """Returns the decoded token (dict with 'uid', 'email', etc.) or raises."""
    return firebase_auth.verify_id_token(id_token)


# ---------------------------------------------------------------------------
# Supabase client
# ---------------------------------------------------------------------------

def get_supabase() -> SupabaseClient:
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_KEY")
    if not url or not key:
        raise RuntimeError(
            "SUPABASE_URL or SUPABASE_KEY missing in Render Environment Variables."
        )
    return create_client(url, key)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    # Serves index.html from the same folder as app.py
    return send_from_directory(os.path.dirname(os.path.abspath(__file__)), "index.html")


@app.route("/api/chat", methods=["POST"])
def chat():
    # 0. Verify Firebase Auth token — replaces the old trusted `username` field.
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return jsonify({"error": "Missing Authorization: Bearer <Firebase ID token> header."}), 401

    id_token = auth_header.split("Bearer ", 1)[1].strip()
    try:
        decoded = verify_firebase_token(id_token)
    except Exception as e:
        return jsonify({"error": f"Invalid or expired Firebase ID token: {e}"}), 401

    uid = decoded.get("uid")
    username = decoded.get("email") or uid  # kept for display/logging parity with the old schema

    try:
        supabase = get_supabase()
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 500

    body = request.get_json(silent=True) or {}
    messages = body.get("messages") or []
    model_name = body.get("modelName")

    # 1. Check daily usage cap (keyed by Firebase uid now, not a raw username).
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    usage_resp = (
        supabase.table("vantux_usage_log")
        .select("id")
        .eq("username", uid)
        .gte("created_at", cutoff)
        .execute()
    )
    usage_count = len(usage_resp.data or [])
    if usage_count >= DAILY_MESSAGE_LIMIT:
        return jsonify({
            "error": f"You've reached your {DAILY_MESSAGE_LIMIT} messages for today — "
                     f"Libra needs to share capacity with other users right now.",
            "code": "daily_limit",
        }), 429

    # 2. Load user memories
    mem_resp = (
        supabase.table("vantux_memory")
        .select("fact")
        .eq("username", uid)
        .order("created_at", desc=False)
        .execute()
    )
    mem_data = mem_resp.data or []

    system_prompt = SYSTEM_PROMPT
    if mem_data:
        mem_text = "\n".join(f"- {m['fact']}" for m in mem_data)
        system_prompt += (
            "\n\nKnown context this user has taught you about themselves "
            f"(reference only when genuinely relevant, don't force it in):\n{mem_text}"
        )

    reply = ""

    try:
        # 3A. OMINI -> Gemini (gemini-4-hydrogen + Google Search)
        if model_name == "Omini":
            gemini_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GEMINI_KEY")
            if not gemini_key:
                return jsonify({"error": "GEMINI_KEY / GEMINI_API_KEY missing in Render Environment Variables."}), 500

            reply = _call_gemini(gemini_key, system_prompt, messages)

        # 3B. OMINI+ / OMINI ULTRA -> Groq (with live web search)
        else:
            groq_key = os.environ.get("GROQ_API_KEY")
            if not groq_key:
                return jsonify({"error": "GROQ_API_KEY missing in Render Environment Variables."}), 500

            reply = _call_groq(groq_key, system_prompt, messages, model_name)

    except _UpstreamError as e:
        return jsonify({"error": e.message}), e.status_code
    except Exception as e:
        return jsonify({"error": str(e)}), 500

    # Clean up raw citation markers if any
    reply = CITATION_MARKER_RE.sub("", reply)
    reply = MULTI_SPACE_RE.sub(" ", reply)

    # 4. Log usage
    supabase.table("vantux_usage_log").insert({"username": uid}).execute()

    return jsonify({"reply": reply})


class _UpstreamError(Exception):
    def __init__(self, message, status_code=500):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _call_gemini(gemini_key: str, system_prompt: str, messages: list) -> str:
    """
    Calls Gemini via its REST API (generateContent), with Google Search
    grounding enabled — equivalent to the Node SDK's
    `ai.interactions.create(..., tools: [{type: "google_search"}])` call.
    """
    formatted = [
        {
            "role": "user" if m.get("role") == "user" else "model",
            "parts": [{"text": m.get("content", "")}],
        }
        for m in messages
    ]

    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent?key={gemini_key}"
    )
    payload = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": formatted,
        "tools": [{"google_search": {}}],
    }

    resp = requests.post(url, json=payload, timeout=60)
    data = resp.json()
    if not resp.ok:
        msg = data.get("error", {}).get("message", "Gemini request failed.")
        raise _UpstreamError(msg, resp.status_code)

    try:
        candidates = data.get("candidates", [])
        parts = candidates[0]["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts)
        return text or "No response generated."
    except (IndexError, KeyError):
        return "No response generated."


def _call_groq(groq_key: str, system_prompt: str, messages: list, model_name: str) -> str:
    selected_model = GROQ_MODELS.get(model_name, FALLBACK_MODEL)
    groq_messages = [{"role": "system", "content": system_prompt}] + [
        {
            "role": "user" if m.get("role") == "user" else "assistant",
            "content": m.get("content", ""),
        }
        for m in messages
    ]

    def build_payload(model, search=True):
        payload = {"model": model, "messages": groq_messages}
        if search and model == "openai/gpt-oss-120b":
            payload["tools"] = [{"type": "browser_search"}]
            payload["tool_choice"] = "auto"
        return payload

    headers = {
        "Authorization": f"Bearer {groq_key}",
        "Content-Type": "application/json",
    }

    search_limited = False
    resp = requests.post(GROQ_URL, headers=headers, json=build_payload(selected_model), timeout=60)

    if resp.status_code in (429, 413):
        # Retry without search, so the note added below is true
        search_limited = True
        resp = requests.post(GROQ_URL, headers=headers, json=build_payload(FALLBACK_MODEL, search=False), timeout=60)

    result = resp.json()
    if not resp.ok:
        msg = (result.get("error") or {}).get("message", "Engine throttled")
        raise _UpstreamError(msg, resp.status_code)

    reply = result["choices"][0]["message"].get("content", "") or ""
    if search_limited:
        reply += (
            "\n\n*(Note: live search hit its usage limit for this request, so this "
            "answer is based on training knowledge only — worth double-checking any "
            "current figures.)*"
        )
    return reply


@app.errorhandler(Exception)
def handle_unexpected_error(e):
    # Return the real reason as JSON instead of a blank HTML 500 page,
    # so the frontend can show what actually went wrong.
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return e
    app.logger.exception("Unhandled error")
    return jsonify({"error": f"Backend error: {type(e).__name__}: {e}"}), 500


@app.route("/healthz", methods=["GET"])
def healthz():
    return jsonify({"status": "ok", "time": datetime.now(timezone.utc).isoformat()})


if __name__ == "__main__":
    # Local dev only — Render runs this via gunicorn (see Procfile / start command).
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=True)
