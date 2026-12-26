"""
FastAPI ASGI web portal, Telegram webhook engine, self-healing Vercel Cron endpoint,
interactive browser exam, live leaderboard, and secured Web Admin Console.
Keeps backward-compatible exports (app, fetch_quiz_record, render_page, run_web, keep_alive).
"""

import base64
import contextlib
import hashlib
import hmac
import html
import json
import logging
import os
import sqlite3
from threading import Lock, Thread
import time
from typing import Any, Dict, List, Optional

try:
    from fastapi import FastAPI, HTTPException, Query, Request
    from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
except ImportError:
    FastAPI = None
    HTTPException = Exception
    Query = None
    Request = None
    HTMLResponse = None
    JSONResponse = None
    RedirectResponse = None

from bot.config import (
    ADMIN_SECRET,
    BOT_MODE,
    BOT_VERSION,
    CRON_SECRET,
    DB_PATH,
    IS_VERCEL,
    PORT,
    TELEGRAM_BOT_USERNAME,
    resolve_public_base_url,
    resolve_webhook_secret,
)
from bot.core.runtime import runtime
from bot.database import (
    DB,
    delete_quiz,
    fetch_audit_logs,
    fetch_leaderboard,
    fetch_quiz,
    fetch_quizzes_paginated,
    fetch_random_quiz,
    fetch_random_quizzes,
    get_admin_overview,
    init_db,
    list_known_channels,
    list_users,
    log_audit_event,
    run_maintenance_cleanup,
    set_bot_config,
    set_user_ban,
    set_user_vip,
)
from bot.utils.helpers import has_arabic, quote_plus

logger = logging.getLogger(__name__)

_server_started = False
_server_lock = Lock()
_ADMIN_COOKIE_NAME = "mcq_admin_session"


def _make_admin_cookie(secret: str) -> str:
    mac = hmac.new(secret.encode("utf-8"), b"mcq-bot35-admin-session-v3", hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode("ascii").rstrip("=")


def _current_admin_secret() -> str:
    return (os.getenv("ADMIN_SECRET", "") or ADMIN_SECRET).strip()


def _current_cron_secret() -> str:
    return (os.getenv("CRON_SECRET", "") or CRON_SECRET).strip()


def _extract_bearer(request: Any) -> str:
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _is_admin_authenticated(request: Any) -> bool:
    secret = _current_admin_secret()
    if not secret:
        return False
    expected_cookie = _make_admin_cookie(secret)
    candidates = [
        _extract_bearer(request),
        (request.headers.get("x-admin-secret") or "").strip(),
    ]
    for tok in candidates:
        if tok and hmac.compare_digest(tok, secret):
            return True
    cookie_val = (request.cookies.get(_ADMIN_COOKIE_NAME) or "").strip()
    if cookie_val and hmac.compare_digest(cookie_val, expected_cookie):
        return True
    return False


def _is_setup_authorized(request: Any) -> bool:
    """Authorize webhook setup/status calls via ADMIN_SECRET, CRON_SECRET, or WEBHOOK_SECRET."""
    allowed = [
        _current_admin_secret(),
        _current_cron_secret(),
        os.getenv("WEBHOOK_SECRET", "").strip(),
        resolve_webhook_secret(),
    ]
    allowed = [s for s in allowed if s]
    if not allowed:
        return not IS_VERCEL
    provided = (
        _extract_bearer(request)
        or (request.headers.get("x-admin-secret") or "").strip()
        or (request.query_params.get("secret") or "").strip()
    )
    if not provided:
        return False
    return any(hmac.compare_digest(provided, valid) for valid in allowed)


def _is_cron_authorized(request: Any) -> bool:
    secret = _current_cron_secret()
    if not secret:
        return not IS_VERCEL
    bearer = _extract_bearer(request)
    if bearer and hmac.compare_digest(bearer, secret):
        return True
    query_secret = (request.query_params.get("secret") or "").strip()
    if query_secret and hmac.compare_digest(query_secret, secret):
        return True
    return False


def fetch_quiz_record(quiz_id: str) -> Optional[dict]:
    """Fetch quiz from sqlite synchronously for legacy callers."""
    db_file = DB_PATH
    if not os.path.exists(db_file):
        return None
    conn = sqlite3.connect(db_file)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT question, options, correct_option, explanation FROM quizzes WHERE quiz_id=?",
            (quiz_id,),
        ).fetchone()
        if row is None:
            return None
        try:
            options = json.loads(row["options"] or "[]")
        except Exception:
            options = [part for part in (row["options"] or "").split(":::") if part]
        return {
            "question": row["question"] or "",
            "options": options,
            "correct_option": int(row["correct_option"] or 0),
            "explanation": row["explanation"] or "",
        }
    except Exception as exc:
        logger.warning("Error fetching quiz for web preview %s: %s", quiz_id, exc)
        return None
    finally:
        conn.close()


def render_page(title: str, body: str, description: str = "", is_rtl: bool = False, max_width: int = 760) -> str:
    safe_title = html.escape(title)
    safe_description = html.escape(description or title)
    direction = "rtl" if is_rtl else "ltr"
    lang_code = "ar" if is_rtl else "en"

    return f"""<!doctype html>
<html lang="{lang_code}" dir="{direction}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{safe_title} - MCQ Bot</title>
  <meta name="description" content="{safe_description}">
  <meta property="og:title" content="{safe_title}">
  <meta property="og:description" content="{safe_description}">
  <meta property="og:type" content="website">
  <meta property="twitter:card" content="summary_large_image">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Cairo:wght@400;600;700;800&family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
  <style>
    :root {{
      --bg: #080d1a;
      --card-bg: rgba(18, 28, 48, 0.92);
      --border: #263554;
      --text: #f8fafc;
      --text-muted: #94a3b8;
      --primary: #3b82f6;
      --primary-hover: #2563eb;
      --success: #10b981;
      --success-bg: rgba(16, 185, 129, 0.14);
      --danger: #ef4444;
      --danger-bg: rgba(239, 68, 68, 0.14);
      --warn: #f59e0b;
      --font-family: {'"Cairo", sans-serif' if is_rtl else '"Inter", sans-serif'};
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      font-family: var(--font-family);
      background-color: var(--bg);
      background-image: radial-gradient(at 0% 0%, rgba(59, 130, 246, 0.14) 0px, transparent 50%),
                        radial-gradient(at 100% 100%, rgba(16, 185, 129, 0.1) 0px, transparent 50%);
      color: var(--text);
      min-height: 100vh;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      padding: 24px 16px;
    }}
    .wrap {{ width: 100%; max-width: {max_width}px; margin: 0 auto; position: relative; z-index: 10; }}
    .card {{
      background: var(--card-bg);
      border: 1px solid var(--border);
      border-radius: 22px;
      box-shadow: 0 25px 50px -12px rgba(0, 0, 0, 0.65);
      padding: 32px 28px;
      backdrop-filter: blur(12px);
      margin-bottom: 18px;
    }}
    .top-meta {{ display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 18px; flex-wrap: wrap; }}
    .eyebrow {{
      display: inline-flex; align-items: center; gap: 6px; padding: 6px 14px; border-radius: 999px;
      background: rgba(59, 130, 246, 0.15); color: #60a5fa; font-size: 13px; font-weight: 700;
    }}
    .sound-btn {{
      background: rgba(255,255,255,0.05); border: 1px solid var(--border); color: var(--text-muted);
      border-radius: 999px; padding: 6px 12px; font-size: 12px; cursor: pointer; font-family: inherit;
    }}
    h1 {{ font-size: clamp(20px, 3.8vw, 27px); line-height: 1.45; margin-bottom: 18px; font-weight: 800; }}
    h2 {{ font-size: 18px; margin-bottom: 12px; font-weight: 700; }}
    .stats-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 12px; margin-bottom: 22px; }}
    .stat-tile {{
      background: rgba(255,255,255,0.03); border: 1px solid var(--border); padding: 16px;
      border-radius: 16px; text-align: center;
    }}
    .stat-num {{ font-size: 28px; font-weight: 800; color: #60a5fa; }}
    .stat-lbl {{ font-size: 12px; color: var(--text-muted); margin-top: 4px; }}
    .options {{ display: flex; flex-direction: column; gap: 11px; margin-bottom: 20px; }}
    .option-btn {{
      display: flex; align-items: center; gap: 14px; padding: 14px 18px; border-radius: 14px;
      border: 1.5px solid var(--border); background: #10192b; color: var(--text); font-family: inherit;
      font-size: 15px; cursor: pointer; text-align: {'right' if is_rtl else 'left'}; transition: all 0.2s; width: 100%;
    }}
    .option-btn:hover:not(:disabled) {{ border-color: var(--primary); background: #17243d; transform: translateY(-1px); }}
    .option-btn.selected-correct {{ border-color: var(--success); background: var(--success-bg); color: #34d399; font-weight: 700; }}
    .option-btn.selected-wrong {{ border-color: var(--danger); background: var(--danger-bg); color: #f87171; }}
    .badge {{
      width: 32px; height: 32px; border-radius: 50%; background: rgba(255,255,255,0.08);
      display: inline-flex; align-items: center; justify-content: center; font-weight: 700; flex-shrink: 0;
    }}
    .explain-box {{
      display: none; margin-top: 16px; padding: 16px 20px; border-radius: 14px;
      background: rgba(16, 185, 129, 0.1); border: 1px dashed var(--success); color: #a7f3d0; line-height: 1.6;
    }}
    .explain-box.show {{ display: block; }}
    .actions {{ display: flex; flex-wrap: wrap; gap: 10px; margin-top: 20px; padding-top: 18px; border-top: 1px solid var(--border); }}
    .btn {{
      display: inline-flex; align-items: center; justify-content: center; gap: 6px; padding: 10px 18px;
      border-radius: 999px; text-decoration: none; font-weight: 600; font-size: 14px; cursor: pointer;
      font-family: inherit; border: 1px solid transparent; transition: all 0.2s;
    }}
    .btn-primary {{ background: var(--primary); color: #fff; }}
    .btn-primary:hover {{ background: var(--primary-hover); }}
    .btn-success {{ background: var(--success); color: #fff; }}
    .btn-danger {{ background: var(--danger); color: #fff; }}
    .btn-outline {{ background: transparent; color: var(--text-muted); border-color: var(--border); }}
    .btn-outline:hover {{ color: var(--text); border-color: var(--text-muted); }}
    input[type=text], input[type=password], input[type=number] {{
      background: #0d1526; border: 1px solid var(--border); color: var(--text); border-radius: 12px;
      padding: 10px 14px; font-family: inherit; font-size: 14px; outline: none;
    }}
    input:focus {{ border-color: var(--primary); }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th, td {{ padding: 10px 8px; border-bottom: 1px solid var(--border); text-align: {'right' if is_rtl else 'left'}; vertical-align: top; }}
    th {{ color: var(--text-muted); font-weight: 600; }}
    .pill {{ display: inline-block; padding: 3px 10px; border-radius: 999px; font-size: 11px; font-weight: 700; }}
    .pill-on {{ background: rgba(16,185,129,0.2); color: #34d399; }}
    .pill-off {{ background: rgba(239,68,68,0.2); color: #f87171; }}
    .footer-note {{ text-align: center; margin-top: 12px; color: var(--text-muted); font-size: 12px; }}
    #toast {{
      position: fixed; bottom: 24px; left: 50%; transform: translateX(-50%) translateY(100px);
      background: #10b981; color: white; padding: 10px 22px; border-radius: 999px; font-weight: 600;
      font-size: 14px; transition: transform 0.25s ease; z-index: 9999; pointer-events: none;
    }}
    #toast.show {{ transform: translateX(-50%) translateY(0); }}
    #confetti-canvas {{ position: fixed; top: 0; left: 0; width: 100%; height: 100%; pointer-events: none; z-index: 9998; }}
  </style>
</head>
<body>
  <div class="wrap">
    {body}
    <div class="footer-note">⚡ MCQ Bot 35 v{BOT_VERSION} • Vercel Serverless Ready</div>
  </div>
  <div id="toast">✅ {"تم!" if is_rtl else "Done!"}</div>
  <canvas id="confetti-canvas"></canvas>
</body>
</html>"""


def create_app() -> Any:
    if FastAPI is None:
        return None

    fastapi_app = FastAPI(title="MCQ Bot 35", version=BOT_VERSION)

    @fastapi_app.get("/healthz")
    @fastapi_app.get("/api/health")
    async def healthz():
        await init_db()
        return JSONResponse({
            "status": "healthy",
            "service": "mcq-bot-35",
            "version": BOT_VERSION,
            "mode": BOT_MODE,
            "is_vercel": IS_VERCEL,
            "db_backend": DB.backend_name(),
            "db_persistent": DB.is_persistent(),
            "db_warning": DB.storage_warning(),
            "uptime_seconds": runtime.uptime_seconds,
            "public_base_url": resolve_public_base_url(),
        })

    # ---------------- Telegram Webhook & Cron ---------------- #

    @fastapi_app.post("/api/webhook")
    @fastapi_app.post("/webhook")
    async def telegram_webhook(request: Request):
        expected_secret = resolve_webhook_secret()
        if expected_secret:
            received = (request.headers.get("x-telegram-bot-api-secret-token") or "").strip()
            if not hmac.compare_digest(received, expected_secret):
                return JSONResponse({"ok": False, "error": "invalid_secret"}, status_code=403)
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"ok": False, "error": "invalid_payload"}, status_code=400)

        result = await runtime.process_webhook_payload(payload)
        # Always return HTTP 200 to Telegram for processed/deduped updates to prevent storm retries
        return JSONResponse(result, status_code=200)

    @fastapi_app.get("/api/webhook/setup")
    @fastapi_app.post("/api/webhook/setup")
    async def webhook_setup(request: Request):
        if not _is_setup_authorized(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        drop_pending = (request.query_params.get("drop_pending") or "").lower() in {"1", "true", "yes"}
        base_override = (request.query_params.get("url") or "").strip()
        base_url = resolve_public_base_url(base_override or str(request.base_url))
        try:
            res = await runtime.register_webhook(base_url, drop_pending=drop_pending)
            return JSONResponse(res)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    @fastapi_app.get("/api/webhook/status")
    async def webhook_status(request: Request):
        if not _is_setup_authorized(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        st = await runtime.get_webhook_status(str(request.base_url))
        return JSONResponse(st)

    @fastapi_app.get("/api/cron/maintenance")
    async def cron_maintenance(request: Request):
        if not _is_cron_authorized(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        await init_db()
        cleanup_res = await run_maintenance_cleanup()
        webhook_res: Dict[str, Any] = {"action": "skipped"}
        base = resolve_public_base_url(str(request.base_url))
        if base and os.getenv("TELEGRAM_BOT_TOKEN"):
            webhook_res = await runtime.ensure_webhook_healthy(base)
        return JSONResponse({"ok": True, "cleanup": cleanup_res, "webhook": webhook_res})

    # ---------------- Public Web Portal ---------------- #

    @fastapi_app.get("/", response_class=HTMLResponse)
    async def home(q: str = ""):
        await init_db()
        ov = await get_admin_overview()
        search_html = ""
        if q.strip():
            found, _ = await fetch_quizzes_paginated(query=q.strip(), page=1, per_page=8)
            if found:
                items = "".join(
                    f'<div style="padding:10px 0;border-bottom:1px solid var(--border);">'
                    f'<a href="/quiz/{html.escape(item["quiz_id"])}" style="color:#60a5fa;text-decoration:none;font-weight:700;">'
                    f'{html.escape(item["question"][:110])}</a></div>'
                    for item in found
                )
                search_html = f'<div class="card"><h2>نتائج البحث ({len(found)})</h2>{items}</div>'
            else:
                search_html = f'<div class="card"><p style="color:var(--text-muted);">لا توجد أسئلة مطابقة لـ "{html.escape(q)}"</p></div>'

        bot_username = TELEGRAM_BOT_USERNAME or await runtime.get_bot_username()
        bot_url = f"https://t.me/{bot_username}" if bot_username else "#"
        body = f"""
        <div class="card">
          <div class="top-meta">
            <span class="eyebrow">🚀 MCQ Bot 35 • v{BOT_VERSION}</span>
            <a class="btn btn-outline" href="/admin" style="padding:6px 12px;font-size:12px;">🛡 الإدارة</a>
          </div>
          <h1>منصة الاختبارات التفاعلية وبنك الأسئلة</h1>
          <p style="color:var(--text-muted);line-height:1.7;margin-bottom:20px;">
            اختبر معلوماتك مباشرة عبر المتصفح مع مؤثرات صوتية وتصحيح فوري، أو تصفح بنك الأسئلة وشارك الاختبارات مع تيليجرام وواتساب.
          </p>
          <div class="stats-grid">
            <div class="stat-tile"><div class="stat-num">{ov['total_quizzes']}</div><div class="stat-lbl">سؤال في البنك</div></div>
            <div class="stat-tile"><div class="stat-num" style="color:#34d399;">{ov['total_exams']}</div><div class="stat-lbl">اختبار مكتمل</div></div>
            <div class="stat-tile"><div class="stat-num" style="color:#f59e0b;">{ov['total_users']}</div><div class="stat-lbl">مستخدم مسجل</div></div>
          </div>
          <form method="get" action="/" style="display:flex;gap:8px;margin-bottom:16px;">
            <input type="text" name="q" value="{html.escape(q)}" placeholder="ابحث في بنك الأسئلة..." style="flex:1;">
            <button type="submit" class="btn btn-primary">🔍 بحث</button>
          </form>
          <div class="actions">
            <a class="btn btn-primary" href="/exam">🎯 اختبار تفاعلي</a>
            <a class="btn btn-outline" href="/quiz/random">🎲 سؤال عشوائي</a>
            <a class="btn btn-outline" href="/leaderboard">🏆 لوحة المتصدرين</a>
            <a class="btn btn-outline" href="{html.escape(bot_url)}" target="_blank">✈️ فتح البوت</a>
          </div>
        </div>
        {search_html}
        """
        return HTMLResponse(render_page("MCQ Bot • Web Portal", body, "Interactive MCQ Quiz Platform", is_rtl=True))

    @fastapi_app.get("/quiz/random")
    async def random_quiz():
        await init_db()
        item = await fetch_random_quiz()
        if item:
            return RedirectResponse(url=f"/quiz/{item['quiz_id']}", status_code=302)
        return RedirectResponse(url="/", status_code=302)

    @fastapi_app.get("/quiz/{quiz_id}", response_class=HTMLResponse)
    async def quiz_preview(quiz_id: str, request: Request):
        await init_db()
        quiz_tuple = await fetch_quiz(quiz_id)
        if quiz_tuple is None:
            body = """
            <div class="card">
              <span class="eyebrow" style="color:#ef4444;background:rgba(239,68,68,0.15);">⚠️ Not Found</span>
              <h1>Quiz Not Found</h1>
              <p style="color:var(--text-muted);">This quiz question may have expired or the link is invalid.</p>
              <div class="actions"><a class="btn btn-primary" href="/">🏠 Home Portal</a></div>
            </div>
            """
            return HTMLResponse(render_page("Quiz Not Found", body, "Quiz Not Found"), status_code=404)

        question_raw, options_list, correct_idx, explanation_raw, _ = quiz_tuple
        is_rtl = has_arabic(question_raw)
        question = html.escape(question_raw)
        explanation = html.escape(explanation_raw)

        options_html = []
        for idx, opt in enumerate(options_list):
            label = chr(65 + idx)
            options_html.append(
                f'<button class="option-btn" data-idx="{idx}" onclick="selectOption({idx})">'
                f'<span class="badge">{label}</span><span>{html.escape(str(opt))}</span></button>'
            )

        base_url = resolve_public_base_url(str(request.base_url))
        preview_url = f"{base_url}/quiz/{quiz_id}" if base_url else ""
        telegram_share = f"https://t.me/share/url?url={quote_plus(preview_url)}&text={quote_plus(question_raw[:120])}" if preview_url else ""
        wa_text = f"{question_raw[:100]}... {preview_url}" if preview_url else question_raw
        whatsapp_share = f"https://wa.me/?text={quote_plus(wa_text)}"
        bot_username = TELEGRAM_BOT_USERNAME or await runtime.get_bot_username()
        deep_link = f"https://t.me/{bot_username}?start=quiz_{quiz_id}" if bot_username else ""

        buttons = []
        if deep_link:
            buttons.append(f'<a class="btn btn-primary" href="{html.escape(deep_link)}">✈️ {"فتح في تيليجرام" if is_rtl else "Open in Telegram"}</a>')
        buttons.append(f'<a class="btn btn-outline" href="/quiz/random">🎲 {"التالي عشوائي" if is_rtl else "Next Random"}</a>')
        buttons.append(f'<button class="btn btn-outline" onclick="copyQuestion()">📋 {"نسخ" if is_rtl else "Copy"}</button>')
        if telegram_share:
            buttons.append(f'<a class="btn btn-outline" href="{html.escape(telegram_share)}">Telegram</a>')
        buttons.append(f'<a class="btn btn-outline" href="{html.escape(whatsapp_share)}">WhatsApp</a>')

        script = f"""
        <script>
          const correctIdx = {correct_idx};
          let answered = false;
          let soundEnabled = true;
          function toggleSound() {{
            soundEnabled = !soundEnabled;
            const btn = document.getElementById('soundToggleBtn');
            if (btn) btn.innerText = soundEnabled ? '🔊 Sound On' : '🔇 Muted';
          }}
          function playTone(freqs, type='sine', dur=0.18) {{
            if (!soundEnabled) return;
            try {{
              const AudioCtx = window.AudioContext || window.webkitAudioContext;
              if (!AudioCtx) return;
              const ctx = new AudioCtx();
              freqs.forEach((f, i) => {{
                const osc = ctx.createOscillator();
                const gain = ctx.createGain();
                osc.type = type;
                osc.frequency.setValueAtTime(f, ctx.currentTime + i * 0.07);
                gain.gain.setValueAtTime(0.14, ctx.currentTime + i * 0.07);
                gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + i * 0.07 + dur);
                osc.connect(gain); gain.connect(ctx.destination);
                osc.start(ctx.currentTime + i * 0.07); osc.stop(ctx.currentTime + i * 0.07 + dur);
              }});
            }} catch(e) {{}}
          }}
          function launchConfetti() {{
            const canvas = document.getElementById('confetti-canvas');
            if (!canvas) return;
            const ctx = canvas.getContext('2d');
            canvas.width = window.innerWidth; canvas.height = window.innerHeight;
            const pieces = []; const colors = ['#3b82f6','#10b981','#f59e0b','#ec4899','#8b5cf6'];
            for (let i=0;i<55;i++) pieces.push({{x:canvas.width/2,y:canvas.height/2,vx:(Math.random()-0.5)*14,vy:(Math.random()-0.7)*16,size:Math.random()*7+4,color:colors[i%colors.length],alpha:1}});
            let f=0;
            function draw(){{
              ctx.clearRect(0,0,canvas.width,canvas.height);
              let active=false;
              pieces.forEach(p=>{{p.x+=p.vx;p.y+=p.vy;p.vy+=0.5;p.alpha-=0.016;if(p.alpha>0){{active=true;ctx.fillStyle=p.color;ctx.globalAlpha=p.alpha;ctx.fillRect(p.x,p.y,p.size,p.size);}}}});
              if(active && ++f<75) requestAnimationFrame(draw); else ctx.clearRect(0,0,canvas.width,canvas.height);
            }}
            draw();
          }}
          function selectOption(chosenIdx) {{
            if (answered) return;
            answered = true;
            document.querySelectorAll('.option-btn').forEach((btn, idx) => {{
              btn.disabled = true;
              if (idx === correctIdx) btn.classList.add('selected-correct');
              else if (idx === chosenIdx) btn.classList.add('selected-wrong');
            }});
            if (chosenIdx === correctIdx) {{ playTone([523.25,659.25,783.99],'sine',0.22); launchConfetti(); }}
            else {{ playTone([311.13,293.66],'triangle',0.24); }}
            const expBox = document.getElementById('explanationBox');
            if (expBox) expBox.classList.add('show');
          }}
          document.addEventListener('keydown', e => {{
            if (answered) return;
            const k = e.key.toUpperCase();
            let idx = -1;
            if (k >= '1' && k <= '9') idx = parseInt(k, 10) - 1;
            else if (k >= 'A' && k <= 'J') idx = k.charCodeAt(0) - 65;
            if (idx >= 0) {{
              const btn = document.querySelector(`.option-btn[data-idx="${{idx}}"]`);
              if (btn) btn.click();
            }}
          }});
          function copyQuestion() {{
            const q = document.getElementById('questionText').innerText;
            navigator.clipboard.writeText(q).then(() => {{
              const toast = document.getElementById('toast');
              if (toast) {{ toast.classList.add('show'); setTimeout(() => toast.classList.remove('show'), 2000); }}
            }});
          }}
        </script>
        """
        exp_html = (
            f'<div id="explanationBox" class="explain-box"><strong>{"💡 التفسير التعليمي:" if is_rtl else "💡 Explanation:"}</strong><p style="margin-top:6px;">{explanation}</p></div>'
            if explanation else ""
        )
        body = f"""
        <div class="card">
          <div class="top-meta">
            <span class="eyebrow">{"🎯 اختبار تفاعلي" if is_rtl else "🎯 Interactive Quiz"}</span>
            <button id="soundToggleBtn" class="sound-btn" onclick="toggleSound()">🔊 Sound On</button>
          </div>
          <h1 id="questionText">{question}</h1>
          <div class="options">{''.join(options_html)}</div>
          {exp_html}
          <div class="actions">{''.join(buttons)}</div>
        </div>
        {script}
        """
        description = " | ".join(str(opt) for opt in options_list[:4])
        return HTMLResponse(render_page(question_raw, body, description, is_rtl=is_rtl))

    @fastapi_app.get("/api/public/exam")
    async def public_exam_api(count: int = Query(default=10, ge=1, le=30), category: str = ""):
        await init_db()
        quizzes = await fetch_random_quizzes(limit=count, category=category)
        return JSONResponse({"count": len(quizzes), "quizzes": quizzes})

    @fastapi_app.get("/exam", response_class=HTMLResponse)
    async def web_exam_page():
        body = """
        <div class="card">
          <div class="top-meta">
            <span class="eyebrow">🎯 اختبار تفاعلي عبر المتصفح</span>
            <span id="timerBadge" class="pill pill-on">00:00</span>
          </div>
          <div id="examArea">
            <h1>اختبر معلوماتك الآن!</h1>
            <p style="color:var(--text-muted);margin-bottom:16px;">اختر عدد الأسئلة للبدء:</p>
            <div style="display:flex;gap:10px;flex-wrap:wrap;">
              <button class="btn btn-primary" onclick="startExam(5)">5 أسئلة</button>
              <button class="btn btn-primary" onclick="startExam(10)">10 أسئلة</button>
              <button class="btn btn-outline" onclick="startExam(20)">20 سؤالاً</button>
              <a class="btn btn-outline" href="/">« الرئيسية</a>
            </div>
          </div>
        </div>
        <script>
          let qs=[], idx=0, score=0, wrong=[], startAt=0, timerId=null;
          function fmtTime(s){ return String(Math.floor(s/60)).padStart(2,'0')+':'+String(s%60).padStart(2,'0'); }
          function escHtml(t){ const d=document.createElement('div'); d.textContent=t||''; return d.innerHTML; }
          async function startExam(n){
            const area=document.getElementById('examArea');
            area.innerHTML='<p style="color:var(--text-muted);">جاري تحميل الأسئلة...</p>';
            const r=await fetch('/api/public/exam?count='+n);
            const data=await r.json();
            qs=data.quizzes||[];
            if(!qs.length){ area.innerHTML='<p>لا توجد أسئلة متوفرة في البنك حالياً.</p><div class="actions"><a class="btn btn-primary" href="/">« الرئيسية</a></div>'; return; }
            idx=0; score=0; wrong=[]; startAt=Date.now();
            clearInterval(timerId);
            timerId=setInterval(()=>{ document.getElementById('timerBadge').innerText=fmtTime(Math.floor((Date.now()-startAt)/1000)); }, 1000);
            renderQ();
          }
          function renderQ(){
            const q=qs[idx]; const area=document.getElementById('examArea');
            const pct=Math.round((idx/qs.length)*100);
            let opts='';
            (q.options||[]).forEach((o,i)=>{
              opts += `<button class="option-btn" onclick="pick(${i})"><span class="badge">${String.fromCharCode(65+i)}</span><span>${escHtml(o)}</span></button>`;
            });
            area.innerHTML = `<div style="font-size:13px;color:var(--text-muted);margin-bottom:8px;">السؤال ${idx+1} من ${qs.length} (${pct}%)</div>`+
              `<div style="height:6px;background:#1e293b;border-radius:999px;margin-bottom:16px;overflow:hidden;"><div style="height:100%;width:${pct}%;background:var(--primary);"></div></div>`+
              `<h1>${escHtml(q.question)}</h1><div class="options">${opts}</div>`;
          }
          function pick(i){
            const q=qs[idx]; const ok=(i===Number(q.correct_option));
            if(ok) score++;
            else wrong.push({q:q.question, ans:(q.options||[])[q.correct_option]||'', exp:q.explanation||''});
            idx++;
            if(idx>=qs.length) finish(); else renderQ();
          }
          function finish(){
            clearInterval(timerId);
            const secs=Math.floor((Date.now()-startAt)/1000);
            const pct=Math.round((score/qs.length)*100);
            let rev='';
            if(wrong.length){
              rev='<div style="margin-top:20px;"><h2>📝 مراجعة الأخطاء</h2>'+wrong.map((w,i)=>`<div style="padding:10px;border:1px solid var(--border);border-radius:12px;margin-bottom:8px;"><strong>${i+1}. ${escHtml(w.q)}</strong><div style="color:#34d399;">✅ ${escHtml(w.ans)}</div><div style="color:var(--text-muted);font-size:13px;">${escHtml(w.exp)}</div></div>`).join('')+'</div>';
            }
            document.getElementById('examArea').innerHTML=`<h1>🎉 النتيجة: ${pct}%</h1><div class="stats-grid"><div class="stat-tile"><div class="stat-num" style="color:#34d399;">${score}/${qs.length}</div><div class="stat-lbl">الإجابات الصحيحة</div></div><div class="stat-tile"><div class="stat-num">${fmtTime(secs)}</div><div class="stat-lbl">الوقت</div></div></div>${rev}<div class="actions"><button class="btn btn-primary" onclick="startExam(${qs.length})">🔄 إعادة</button><a class="btn btn-outline" href="/">« الرئيسية</a></div>`;
          }
        </script>
        """
        return HTMLResponse(render_page("Interactive Exam", body, "Take an interactive MCQ exam", is_rtl=True))

    @fastapi_app.get("/leaderboard", response_class=HTMLResponse)
    async def leaderboard_page():
        await init_db()
        rows = await fetch_leaderboard(None, limit=20)
        medals = ["🥇", "🥈", "🥉"]
        table_rows = "".join(
            f"<tr><td>{medals[i] if i < 3 else i + 1}</td>"
            f"<td><b>{html.escape(str(r.get('user_name', 'Anonymous')))}</b></td>"
            f"<td>{r.get('percentage', 0)}%</td>"
            f"<td>{r.get('score', 0)}/{r.get('total', 0)}</td>"
            f"<td>{r.get('duration', 0)}s</td></tr>"
            for i, r in enumerate(rows)
        )
        content = (
            f"<table><thead><tr><th>#</th><th>المتدرب</th><th>النسبة</th><th>الدرجة</th><th>الزمن</th></tr></thead><tbody>{table_rows}</tbody></table>"
            if rows else '<p style="color:var(--text-muted);">لا توجد نتائج مسجلة حتى الآن.</p>'
        )
        body = f"""
        <div class="card">
          <div class="top-meta"><span class="eyebrow">🏆 لوحة الشرف</span></div>
          <h1>أعلى النتائج المسجلة</h1>
          {content}
          <div class="actions"><a class="btn btn-primary" href="/exam">🎯 شارك الآن</a><a class="btn btn-outline" href="/">« الرئيسية</a></div>
        </div>
        """
        return HTMLResponse(render_page("Leaderboard", body, "Top MCQ Exam Performers", is_rtl=True))

    # ---------------- Secured Web Admin Console ---------------- #

    @fastapi_app.post("/api/admin/login")
    async def admin_login(request: Request):
        secret = _current_admin_secret()
        if not secret:
            return JSONResponse({"ok": False, "error": "ADMIN_SECRET env variable is not configured"}, status_code=503)
        try:
            body = await request.json()
        except Exception:
            body = {}
        candidate = str(body.get("secret", "")).strip()
        if not candidate or not hmac.compare_digest(candidate, secret):
            return JSONResponse({"ok": False, "error": "invalid_credentials"}, status_code=401)
        resp = JSONResponse({"ok": True})
        resp.set_cookie(
            key=_ADMIN_COOKIE_NAME,
            value=_make_admin_cookie(secret),
            httponly=True,
            samesite="lax",
            secure=IS_VERCEL,
            max_age=86400 * 7,
        )
        return resp

    @fastapi_app.post("/api/admin/logout")
    async def admin_logout():
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(_ADMIN_COOKIE_NAME)
        return resp

    @fastapi_app.get("/admin", response_class=HTMLResponse)
    async def admin_console(request: Request):
        if not _current_admin_secret():
            body = """
            <div class="card">
              <span class="eyebrow" style="color:#f59e0b;">⚠️ Setup Required</span>
              <h1>لوحة الإدارة غير مفعّلة بعد</h1>
              <p style="color:var(--text-muted);line-height:1.7;">
                لأسباب أمنية، أضف متغير البيئة <code>ADMIN_SECRET</code> في Vercel أو ملف <code>.env</code> ثم أعد المحاولة.
              </p>
              <div class="actions"><a class="btn btn-outline" href="/">« الرئيسية</a></div>
            </div>
            """
            return HTMLResponse(render_page("Admin Setup Required", body, is_rtl=True), status_code=503)

        if not _is_admin_authenticated(request):
            login_body = """
            <div class="card" style="max-width:440px;margin:0 auto;">
              <span class="eyebrow">🛡 Admin Console</span>
              <h1 style="margin-top:12px;">تسجيل دخول الإدارة</h1>
              <form id="loginForm" style="display:flex;flex-direction:column;gap:12px;">
                <input type="password" id="secretInput" placeholder="أدخل ADMIN_SECRET..." required>
                <button type="submit" class="btn btn-primary">دخول</button>
                <p id="errMsg" style="color:#f87171;font-size:13px;"></p>
              </form>
            </div>
            <script>
              document.getElementById('loginForm').addEventListener('submit', async (e) => {
                e.preventDefault();
                const secret = document.getElementById('secretInput').value;
                const r = await fetch('/api/admin/login', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({secret})});
                if (r.ok) location.reload();
                else document.getElementById('errMsg').innerText = 'كلمة المرور غير صحيحة.';
              });
            </script>
            """
            return HTMLResponse(render_page("Admin Login", login_body, is_rtl=True, max_width=520))

        dashboard_body = """
        <div class="card">
          <div class="top-meta">
            <span class="eyebrow">🛡 لوحة التحكم الشاملة — MCQ Bot 35</span>
            <div style="display:flex;gap:8px;">
              <a class="btn btn-outline" href="/">🌐 الموقع</a>
              <button class="btn btn-danger" onclick="logout()">خروج</button>
            </div>
          </div>
          <div id="dbWarnBanner" style="display:none;background:rgba(245,158,11,0.14);border:1px solid #f59e0b;color:#fde68a;border-radius:14px;padding:12px 16px;margin-bottom:16px;font-size:13px;line-height:1.7;"></div>
          <div id="statsGrid" class="stats-grid"></div>
          <div style="display:flex;flex-wrap:wrap;gap:10px;margin-bottom:14px;">
            <button class="btn btn-primary" onclick="syncWebhook()">🔄 مزامنة الويبهوك</button>
            <button class="btn btn-outline" onclick="toggleCfg('maintenance_mode')">🚧 تبديل الصيانة</button>
            <button class="btn btn-outline" onclick="toggleCfg('global_ai_enabled')">🤖 تبديل الذكاء العام</button>
            <button class="btn btn-outline" onclick="toggleCfg('global_group_auto_parse')">👥 تبديل التحليل التلقائي</button>
            <button class="btn btn-outline" onclick="runCleanup()">🧹 تنظيف القاعدة</button>
          </div>
          <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
            <label style="font-size:13px;color:var(--text-muted);">الحصة اليومية للذكاء:</label>
            <input type="number" id="quotaInput" min="0" max="10000" style="width:110px;">
            <button class="btn btn-success" onclick="saveQuota()">حفظ</button>
          </div>
          <div id="webhookBox" style="margin-top:14px;font-size:13px;color:var(--text-muted);"></div>
        </div>
        <div class="card">
          <h2>📚 إدارة بنك الأسئلة</h2>
          <div style="display:flex;gap:8px;margin-bottom:12px;">
            <input type="text" id="quizSearch" placeholder="بحث..." style="flex:1;">
            <button class="btn btn-primary" onclick="loadQuizzes()">بحث</button>
          </div>
          <div id="quizTable"></div>
        </div>
        <div class="card">
          <h2>👥 المستخدمون وآخر السجلات</h2>
          <div id="usersTable" style="margin-bottom:16px;"></div>
          <div id="logsBox"></div>
        </div>
        <script>
          let currentCfg = {};
          function esc(t){ const d=document.createElement('div'); d.textContent=String(t??''); return d.innerHTML; }
          function toast(m){ const el=document.getElementById('toast'); el.innerText=m; el.classList.add('show'); setTimeout(()=>el.classList.remove('show'),2200); }
          async function loadOverview(){
            const r = await fetch('/api/admin/overview');
            const d = await r.json();
            currentCfg = d.config || {};
            document.getElementById('quotaInput').value = currentCfg.ai_daily_quota || 30;
            const wb = document.getElementById('dbWarnBanner');
            if (!d.db_persistent && d.is_vercel) {
              wb.style.display = 'block';
              wb.innerHTML = '⚠️ <b>تحذير عاجل: قاعدة البيانات مؤقتة (/tmp)!</b> إعدادات المستخدمين وإحصائيات الإدارة قد تختفي عند إعادة تشغيل الحاوية أو تبدّل الـ Instance.<br>الحل (60 ثانية مجاناً): 1) <b>Vercel → Storage → Create Database → Neon</b> &nbsp;|&nbsp; 2) اضغط <b>Connect</b> لربطها بالمشروع &nbsp;|&nbsp; 3) اضغط <b>Redeploy</b>.';
            } else {
              wb.style.display = 'none';
            }
            const p = d.db_persistent ? 'دائمة ✅' : 'مؤقتة ⚠️';
            document.getElementById('statsGrid').innerHTML =
              `<div class="stat-tile"><div class="stat-num">${d.total_users}</div><div class="stat-lbl">المستخدمون (24س: ${d.active_24h})</div></div>`+
              `<div class="stat-tile"><div class="stat-num" style="color:#34d399;">${d.total_quizzes}</div><div class="stat-lbl">الأسئلة</div></div>`+
              `<div class="stat-tile"><div class="stat-num" style="color:#60a5fa;">${d.total_groups||0} / ${d.total_channels_only||0}</div><div class="stat-lbl">مجموعات / قنوات</div></div>`+
              `<div class="stat-tile"><div class="stat-num" style="color:#a78bfa;">${d.total_poll_answers||0}</div><div class="stat-lbl">إجابات الاستفتاءات</div></div>`+
              `<div class="stat-tile"><div class="stat-num" style="color:#f59e0b;">${d.total_exams}</div><div class="stat-lbl">الاختبارات</div></div>`+
              `<div class="stat-tile"><div class="stat-num" style="font-size:18px;">${esc(d.db_backend)}</div><div class="stat-lbl">${p}</div></div>`;
            const wh = d.webhook || {};
            document.getElementById('webhookBox').innerHTML =
              `<b>الويبهوك:</b> ${esc(wh.url||'غير مضبوط')} | مطابقة: ${wh.url_matches?'✅':'⚠️'} | الصيانة: <b>${esc(currentCfg.maintenance_mode)}</b> | الذكاء العام: <b>${esc(currentCfg.global_ai_enabled)}</b>`;
          }
          async function toggleCfg(key){
            const on = !['1','true','yes','on'].includes(String(currentCfg[key]||'false').toLowerCase());
            await fetch('/api/admin/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({key,value:on})});
            toast('تم التحديث ✅'); loadOverview();
          }
          async function saveQuota(){
            const v = Number(document.getElementById('quotaInput').value||0);
            await fetch('/api/admin/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({key:'ai_daily_quota',value:v})});
            toast('تم حفظ الحصة ✅'); loadOverview();
          }
          async function syncWebhook(){
            const r = await fetch('/api/admin/webhook/sync',{method:'POST'});
            const d = await r.json();
            toast(d.ok ? 'تمت المزامنة ✅' : 'فشل: '+(d.error||'')); loadOverview();
          }
          async function runCleanup(){
            await fetch('/api/admin/cleanup',{method:'POST'});
            toast('تم تنظيف القاعدة 🧹'); loadOverview(); loadLogs();
          }
          async function loadQuizzes(){
            const q = document.getElementById('quizSearch').value;
            const r = await fetch('/api/admin/quizzes?q='+encodeURIComponent(q));
            const d = await r.json();
            const rows = (d.items||[]).map(i=>`<tr><td>${esc(i.question.slice(0,70))}</td><td>${esc(i.category||'-')}</td><td><button class="btn btn-danger" style="padding:4px 10px;font-size:12px;" onclick="delQuiz('${esc(i.quiz_id)}')">حذف</button></td></tr>`).join('');
            document.getElementById('quizTable').innerHTML = `<table><thead><tr><th>السؤال</th><th>التصنيف</th><th>إجراء</th></tr></thead><tbody>${rows||'<tr><td colspan=3>لا يوجد</td></tr>'}</tbody></table>`;
          }
          async function delQuiz(id){ await fetch('/api/admin/quizzes/'+encodeURIComponent(id),{method:'DELETE'}); toast('تم الحذف'); loadQuizzes(); loadOverview(); }
          async function loadUsers(){
            const r = await fetch('/api/admin/users'); const d = await r.json();
            const rows = (d.users||[]).map(u=>`<tr><td>${u.user_id}</td><td>${esc(u.display_name||u.username||'-')}</td><td>${u.sent}</td><td>${u.is_vip?'⭐':'-'} ${u.is_banned?'🚫':''}</td><td><button class="btn btn-outline" style="padding:3px 8px;font-size:11px;" onclick="actUser(${u.user_id},'ban',${!u.is_banned})">${u.is_banned?'رفع الحظر':'حظر'}</button> <button class="btn btn-outline" style="padding:3px 8px;font-size:11px;" onclick="actUser(${u.user_id},'vip',${!u.is_vip})">VIP</button></td></tr>`).join('');
            document.getElementById('usersTable').innerHTML = `<table><thead><tr><th>ID</th><th>الاسم</th><th>المنشور</th><th>الحالة</th><th>إجراءات</th></tr></thead><tbody>${rows}</tbody></table>`;
          }
          async function actUser(id,act,val){ await fetch(`/api/admin/users/${id}/${act}`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:val})}); loadUsers(); loadOverview(); }
          async function loadLogs(){
            const r = await fetch('/api/admin/logs'); const d = await r.json();
            document.getElementById('logsBox').innerHTML = (d.logs||[]).slice(0,10).map(l=>`<div style="font-size:12px;color:var(--text-muted);padding:4px 0;border-bottom:1px solid var(--border);">[${esc(l.level)}] <b>${esc(l.event)}</b> — ${esc(l.details)}</div>`).join('') || 'لا توجد سجلات';
          }
          async function logout(){ await fetch('/api/admin/logout',{method:'POST'}); location.reload(); }
          loadOverview(); loadQuizzes(); loadUsers(); loadLogs();
        </script>
        """
        return HTMLResponse(render_page("Admin Console", dashboard_body, "MCQ Bot Admin Dashboard", is_rtl=True, max_width=1020))

    @fastapi_app.get("/api/admin/overview")
    async def api_admin_overview(request: Request):
        if not _is_admin_authenticated(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        await init_db()
        ov = await get_admin_overview()
        ov["is_vercel"] = IS_VERCEL
        if os.getenv("TELEGRAM_BOT_TOKEN"):
            ov["webhook"] = await runtime.get_webhook_status(str(request.base_url))
        else:
            ov["webhook"] = {"url": "", "url_matches": False, "error": "TELEGRAM_BOT_TOKEN missing"}
        return JSONResponse(ov)

    @fastapi_app.post("/api/admin/config")
    async def api_admin_config(request: Request):
        if not _is_admin_authenticated(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        body = await request.json()
        key = str(body.get("key", "")).strip()
        allowed_keys = {
            "maintenance_mode",
            "maintenance_reason",
            "global_ai_enabled",
            "global_group_auto_parse",
            "global_channel_auto_parse",
            "global_protect_content",
            "force_sub_channel",
            "notify_owner_new_chat",
            "ai_daily_quota",
        }
        if key not in allowed_keys:
            return JSONResponse({"ok": False, "error": "disallowed_key"}, status_code=400)
        await init_db()
        await set_bot_config(key, body.get("value"))
        await log_audit_event("INFO", "web_admin_config", details=f"{key}={body.get('value')}")
        return JSONResponse({"ok": True, "key": key, "value": body.get("value")})

    @fastapi_app.get("/api/admin/quizzes")
    async def api_admin_quizzes(request: Request, q: str = "", page: int = 1):
        if not _is_admin_authenticated(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        await init_db()
        items, total = await fetch_quizzes_paginated(query=q, page=page, per_page=20)
        return JSONResponse({"ok": True, "total": total, "items": items})

    @fastapi_app.delete("/api/admin/quizzes/{quiz_id}")
    async def api_admin_delete_quiz(quiz_id: str, request: Request):
        if not _is_admin_authenticated(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        await init_db()
        deleted = await delete_quiz(quiz_id, is_admin=True)
        await log_audit_event("WARN", "web_admin_delete_quiz", details=f"quiz_id={quiz_id} deleted={deleted}")
        return JSONResponse({"ok": deleted})

    @fastapi_app.get("/api/admin/users")
    async def api_admin_users(request: Request):
        if not _is_admin_authenticated(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        await init_db()
        return JSONResponse({
            "ok": True,
            "users": await list_users(limit=50),
            "channels": await list_known_channels(limit=30),
        })

    @fastapi_app.post("/api/admin/users/{user_id}/ban")
    async def api_admin_ban_user(user_id: int, request: Request):
        if not _is_admin_authenticated(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        body = await request.json()
        enabled = bool(body.get("enabled", True))
        await init_db()
        await set_user_ban(user_id, enabled)
        await log_audit_event("WARN", "web_admin_ban", details=f"user_id={user_id} banned={enabled}")
        return JSONResponse({"ok": True, "user_id": user_id, "is_banned": enabled})

    @fastapi_app.post("/api/admin/users/{user_id}/vip")
    async def api_admin_vip_user(user_id: int, request: Request):
        if not _is_admin_authenticated(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        body = await request.json()
        enabled = bool(body.get("enabled", True))
        await init_db()
        await set_user_vip(user_id, enabled)
        await log_audit_event("INFO", "web_admin_vip", details=f"user_id={user_id} vip={enabled}")
        return JSONResponse({"ok": True, "user_id": user_id, "is_vip": enabled})

    @fastapi_app.get("/api/admin/logs")
    async def api_admin_logs(request: Request):
        if not _is_admin_authenticated(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        await init_db()
        return JSONResponse({"ok": True, "logs": await fetch_audit_logs(limit=40)})

    @fastapi_app.post("/api/admin/webhook/sync")
    async def api_admin_webhook_sync(request: Request):
        if not _is_admin_authenticated(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        base = resolve_public_base_url(str(request.base_url))
        try:
            res = await runtime.register_webhook(base, drop_pending=False)
            return JSONResponse(res)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    @fastapi_app.post("/api/admin/cleanup")
    async def api_admin_cleanup(request: Request):
        if not _is_admin_authenticated(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        await init_db()
        return JSONResponse(await run_maintenance_cleanup())

    return fastapi_app


app = create_app()


def run_web(host: str = "0.0.0.0", port: Optional[int] = None) -> None:
    """Run FastAPI ASGI app via uvicorn."""
    if app is None:
        logger.warning("FastAPI is not installed. Web portal is disabled.")
        return
    try:
        import uvicorn
    except ImportError:
        logger.warning("uvicorn is not installed. Web portal is disabled.")
        return
    uvicorn.run(app, host=host, port=port or PORT, log_level="info")


def keep_alive() -> None:
    """Idempotently start the FastAPI preview server in a background daemon thread."""
    global _server_started
    if app is None:
        logger.info("Web preview disabled: FastAPI is not installed.")
        return
    with _server_lock:
        if _server_started:
            return
        _server_started = True
    thread = Thread(target=run_web, daemon=True)
    thread.start()
    logger.info("FastAPI web portal thread started on port %s", PORT)
