import os
import time
import json
import html
from datetime import datetime, timedelta
from typing import List, Optional
from zoneinfo import ZoneInfo
from pydantic import BaseModel, Field as PydanticField
from google import genai
from google.genai import types
from playwright.sync_api import sync_playwright
from bs4 import BeautifulSoup
from dotenv import load_dotenv
import requests

load_dotenv()

# ==========================================
# 0. הגדרות כלליות
# ==========================================

HISTORY_FILE = os.getenv("DB_PATH", "processed/processed_reports.json")
OFFSET_FILE = os.getenv("OFFSET_PATH", "processed/telegram_offset.json")

MAX_REPORT_CHARS = 20000      # קיצוץ טקסט דוח ארוך לפני שליחה ל-AI
MAX_NEW_REPORTS_PER_RUN = 20  # הדוחות שנשארים יטופלו בריצה הבאה
MAX_ATTEMPTS = 3              # כמה פעמים מנסים שוב דוח שנכשל


# ==========================================
# 1. הגדרות סכמת ה-Pydantic לפלט מובנה מה-AI
# ==========================================

class ReportAnalysis(BaseModel):
    report_id: str
    is_regulatory_noise: bool = PydanticField(
        description="האם הדוח טכני/בירוקרטי לחלוטין וצריך להיחסם מהטלגרם"
    )
    importance_score: int = PydanticField(
        description="ציון מ-1 עד 5 לפי חוקי הברזל המוגדרים"
    )
    one_sentence_summary: str = PydanticField(
        description="תקציר ברור בשורה אחת של *מה קרה בפועל*. חל איסור על כותרות כלליות כמו 'דיווח על עסקה'. דוגמה: 'החברה רוכשת 50% מקרקע באשדוד מחברת האם בסך 40 מיליון ש''ח'"
    )

    involved_actor: Optional[str] = PydanticField(
        None, description="שם הגוף או בעל העניין הספציפי שביצע את הפעולה"
    )
    specific_action: Optional[str] = PydanticField(
        None,
        description="הפעולה המדויקת שבוצעה (למשל: מכירת מניות, אישור הסכם ניהול, רכישת פעילות קבלנית)"
    )
    financial_volume: Optional[str] = PydanticField(
        None,
        description="היקף כספי מדויק, תמורה, או אחוזי החזקה/שינוי (למשל: 12.5 מיליון ש''ח, 5.4% מההון)"
    )

    transaction_details: Optional[str] = PydanticField(
        None,
        description="חילוץ עובדתי קשיח של פרטי העסקה מתוך הטקסט: מה כוללת העסקה? מהם התנאים המסחריים העיקריים? (למשל: 'מתן שירותי ניהול לתקופה של 3 שנים בעלות שנתית של X, או רכישת מניות לפי שער Y')"
    )
    actionable_insight: Optional[str] = PydanticField(
        None,
        description="השורה התחתונה והמשמעות הכלכלית למשקיעים. אסור להמליץ לבדוק או לעקוב. נתח את המשמעות: האם זה מעלה את המינוף? האם העסקה נעשתה בפרמיה או דיסקאונט על שווי השוק? האם מדובר בהזרמת מזומן נחוצה לחברה? האם זה גורם לחברה להיות אטרקטיבית יותר או פחות למשקיע?"
    )
    categories: List[str]


class BatchMayaReportTriage(BaseModel):
    reports_analysis: List[ReportAnalysis]


# ==========================================
# 2. רשימת הבלקליסט הקשיחה (Rule-based Filter)
# ==========================================

BLACKLIST_KEYWORDS = [
    # --- הנהלה ובעלי עניין (טכני ובירוקרטי) ---
    "מועד פרסום דוחות", "תיקון טעות סופר במסמכי אסיפה", "ארכה להגשת דוחות",
    "תנאי כהונה", "הסכמי ניהול", "שיפוי פטור וביטוח", "מרשם בעלי מניות",
    "חוק היעוץ-החזקה מעל 5%", "חוק היעוץ-ירידה מ-5%", "דוח נאמן לאגרות החוב",
    "רישום מיזוג ברשם החברות", "אשראי בר דיווח",
    "מניות רדומות-שינוי במספר המניות",
    "מינוי רו\"ח", "חדל לכהן כרו\"ח", "מינוי מבקר פנימי",
    "חדל לכהן כמבקר פנימי",

    # --- מוצרים מורכבים (תעודות סל ומדדים) ---
    "מחיר יח' ערב הנפקה", "הודעה משלימה", "שיעור נכיון", "מקדם/מרווח ריבית",
    "מקדם גלגול", "דמי ניהול (תעודת סל)", "עמלת המרה", "מקדם איזון חדשי",
    "מקדם/משקל בתע' מורכבות", "נתונים לשווי הוגן יומי", "שערוך שווי נאות חדשי",
    "השוואת תשואות מ.מדדים",

    # --- מנגנוני מסחר ופרטי תאגיד שוטפים ---
    "פתיחת מסחר", "עילת 1 אגורה", "טעות מסחר", "עושה שוק",
    "מתכונת דיווח באנגלית", "מסמכי התאגדות", "שינוי מדד/משקל במדד",
    "זיקה לישראל"
]


# ==========================================
# 3. פונקציות עזר (היסטוריה ושעות)
# ==========================================

def get_israel_time() -> datetime:
    """מחזירה את השעה הנוכחית בשעון ישראל, כולל מעבר אוטומטי בין שעון קיץ לחורף"""
    return datetime.now(ZoneInfo("Asia/Jerusalem"))


def is_active_hours() -> bool:
    current_hour = get_israel_time().hour
    return not (1 <= current_hour < 7)


def load_reports_db() -> dict:
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            try:
                return json.load(f)
            except Exception:
                return {}
    return {}


def save_whole_db(db: dict):
    folder = os.path.dirname(HISTORY_FILE)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(db, f, ensure_ascii=False, indent=2)


def init_or_update_report_in_db(db: dict, report_id: str, company: str,
                                title: str, status: str,
                                analysis: Optional[ReportAnalysis] = None):
    """רושם או מעדכן דיווח ב-DB. שומר סימונים וספירת ניסיונות קיימים."""
    prev = db.get(report_id, {})
    db[report_id] = {
        "company_name": company,
        "title": title,
        "status": status,
        "processed_at": get_israel_time().strftime("%Y-%m-%d %H:%M:%S"),
        "report_text": prev.get("report_text"),
        "analysis": analysis.model_dump() if analysis else prev.get("analysis"),
        "feedback": prev.get("feedback"),
        "feedback_at": prev.get("feedback_at"),
        "attempts": prev.get("attempts", 0),
    }


def cleanup_old_history():
    """מנקה רשומות ישנות מ-14 יום. שומר סימונים שלך ודוחות שעוד ינסו שוב."""
    db = load_reports_db()
    if not db:
        return
    try:
        cutoff = get_israel_time().replace(tzinfo=None) - timedelta(days=14)
        new_db = {}
        for r_id, info in db.items():
            if info.get("feedback"):
                new_db[r_id] = info
                continue
            if info.get("status") == "failed" and info.get("attempts", 0) < MAX_ATTEMPTS:
                new_db[r_id] = info
                continue
            try:
                processed_at = datetime.strptime(info.get("processed_at", ""),
                                                 "%Y-%m-%d %H:%M:%S")
                if processed_at > cutoff:
                    new_db[r_id] = info
            except Exception:
                new_db[r_id] = info
        save_whole_db(new_db)
        print(f"🧹 ניקוי היסטוריה: נשארו {len(new_db)} רשומות מתוך {len(db)}.")
    except Exception as e:
        print(f"⚠️ שגיאה בניקוי ההיסטוריה: {e}")


def extract_text_from_html(html_content: str) -> str:
    soup = BeautifulSoup(html_content, "html.parser")
    for script in soup(["script", "style"]):
        script.extract()
    return " ".join(soup.get_text().split())


# ==========================================
# 4. טלגרם: שליחה, כפתורים ואיסוף סימונים
# ==========================================

def esc(text) -> str:
    return html.escape(text or "")


def tg_call(method: str, payload: dict):
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    res = requests.post(f"https://api.telegram.org/bot{token}/{method}",
                        json=payload, timeout=30)
    res.raise_for_status()
    return res.json()["result"]


def send_telegram_notification(company: str, analysis: ReportAnalysis,
                               html_link: str):
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not os.getenv("TELEGRAM_BOT_TOKEN") or not chat_id:
        print("⚠️ חסרים נתוני TELEGRAM בתהליך הסביבה (ENV)")
        return

    msg = (
        f"🚨 <b>דיווח מהותי: {esc(company)}</b>\n"
        f"📋 <b>נושא:</b> {esc(analysis.one_sentence_summary)}\n"
        f"🔥 <b>חשיבות:</b> {analysis.importance_score}/5\n\n"
    )
    if analysis.involved_actor:
        msg += f"👤 <b>הגורם הפועל:</b> {esc(analysis.involved_actor)}\n"
    if analysis.specific_action:
        msg += f"⚙️ <b>הפעולה:</b> {esc(analysis.specific_action)}\n"
    if analysis.financial_volume:
        msg += f"💰 <b>היקף/אחוז:</b> {esc(analysis.financial_volume)}\n"
    msg += (
        f"\n💡 <b>תובנת אנליסט:</b> {esc(analysis.actionable_insight)}\n\n"
        f"🏷️ <b>תגיות:</b> {esc(', '.join(analysis.categories))}\n"
        f'🔗 <a href="{html.escape(html_link, quote=True)}">לדיווח המלא במאיה</a>'
    )

    keyboard = {"inline_keyboard": [[
        {"text": "✅ מעניין", "callback_data": f"v:{analysis.report_id}"},
        {"text": "❌ לא מעניין", "callback_data": f"x:{analysis.report_id}"},
    ]]}

    try:
        tg_call("sendMessage", {
            "chat_id": chat_id, "text": msg[:4000], "parse_mode": "HTML",
            "reply_markup": keyboard, "disable_web_page_preview": True})
        print("🚀 התראה נשלחה לטלגרם.")
    except Exception as e:
        print(f"❌ שגיאה במשלוח לטלגרם: {e}")


def send_error_message(message: str):
    """הודעת מערכת. משמשת רק לשגיאות."""
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not os.getenv("TELEGRAM_BOT_TOKEN") or not chat_id:
        return
    try:
        tg_call("sendMessage", {"chat_id": chat_id, "text": message})
    except Exception as e:
        print(f"❌ נכשלה שליחת הודעת מערכת לטלגרם: {e}")


def collect_feedback(db: dict):
    """אוסף לחיצות ✅/❌ מאז הריצה הקודמת ושומר אותן ב-DB"""
    chat_id = str(os.getenv("TELEGRAM_CHAT_ID"))
    if not os.getenv("TELEGRAM_BOT_TOKEN"):
        return

    offset = 0
    if os.path.exists(OFFSET_FILE):
        try:
            with open(OFFSET_FILE, "r") as f:
                offset = json.load(f).get("offset", 0)
        except Exception:
            pass

    try:
        updates = tg_call("getUpdates", {
            "offset": offset, "timeout": 0,
            "allowed_updates": ["callback_query"]})
    except Exception as e:
        print(f"⚠️ לא הצלחתי לאסוף סימונים: {e}")
        return

    last_id = None
    collected = 0
    for upd in updates:
        last_id = upd["update_id"]
        cq = upd.get("callback_query")
        if not cq:
            continue
        msg = cq.get("message") or {}
        if str(msg.get("chat", {}).get("id")) != chat_id:
            continue
        action, _, report_id = cq.get("data", "").partition(":")
        if action not in ("v", "x") or report_id not in db:
            continue

        liked = action == "v"
        db[report_id]["feedback"] = "like" if liked else "dislike"
        db[report_id]["feedback_at"] = get_israel_time().strftime("%Y-%m-%d %H:%M:%S")
        db[report_id]["report_text"] = None
        collected += 1

        try:
            tg_call("answerCallbackQuery", {"callback_query_id": cq["id"]})
            tg_call("editMessageReplyMarkup", {
                "chat_id": chat_id, "message_id": msg["message_id"],
                "reply_markup": {"inline_keyboard": [[{
                    "text": "✅ סומן כמעניין" if liked else "❌ סומן כלא מעניין",
                    "callback_data": "noop"}]]}})
        except Exception:
            pass  # לחיצה ישנה מדי, לא קריטי

    if last_id is not None:
        folder = os.path.dirname(OFFSET_FILE)
        if folder:
            os.makedirs(folder, exist_ok=True)
        with open(OFFSET_FILE, "w") as f:
            json.dump({"offset": last_id + 1}, f)
    print(f"📥 נאספו {collected} סימונים חדשים.")


def build_preferences_block(db: dict, per_side: int = 8) -> str:
    rows = sorted(
        (i for i in db.values() if i.get("feedback") and i.get("analysis")),
        key=lambda i: i.get("feedback_at", ""), reverse=True)
    if len(rows) < 10:  # מעט מדי סימונים = רעש
        return ""
    liked = [f"- {i['company_name']}: {i['analysis']['one_sentence_summary']}"
             for i in rows if i["feedback"] == "like"][:per_side]
    disliked = [f"- {i['company_name']}: {i['analysis']['one_sentence_summary']}"
                for i in rows if i["feedback"] == "dislike"][:per_side]
    return ("העדפות המשתמשת (רק לכיול importance_score, לא לחילוץ עובדות):\n"
            "דיווחים שסומנו כמעניינים:\n" + "\n".join(liked) +
            "\nדיווחים שסומנו כלא מעניינים:\n" + "\n".join(disliked) + "\n\n")


# ==========================================
# 5. מנוע ניתוח ה-AI המרכזי
# ==========================================

def analyze_batch_with_ai(batch_input_text, preferences: str = "",
                          max_retries: int = 3,
                          backoff_factor: int = 10) -> Optional[BatchMayaReportTriage]:
    client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

    prompt = (
        f"אתה אנליסט פיננסי בכיר, חד, ממוקד-נתונים ומנהל קרן השקעות אגרסיבית בשוק ההון הישראלי.\n"
        f"תפקידך הבלעדי הוא לנתח את הדיווחים הבאים מבורסת תל אביב, לחלץ נתונים קריטיים, ולסנן רעש רגולטורי/בירוקרטי.\n\n"
        f"🚨 --- חוקי ברזל קשיחים לניתוח וחילוץ --- 🚨\n"
        f"1. אל תמציא נתונים! אם פרט מסוים אינו מופיע במפורש בטקסט הדוח, החזר ערך ריק (null או None) בשדה המתאים.\n"
        f"2. חל איסור מוחלט על משפטים גנריים, עצות למשקיע או קלישאות יועצים בשדות transaction_details ו-actionable_insight!\n"
        f"--- חוקי ברזל קשיחים לקביעת importance_score ו-is_regulatory_noise ---\n"
        f"1. ציון 5 (קריטי / סיכון או הזדמנות קצה): דוחות כספיים מלאים, אזהרות רווח, פיטורי מנכ\"ל/יו\"ר פתאומיים, השעיית מסחר.\n"
        f"2. ציון 4 (מהותי / משנה כיוון אסטרטגי): עסקאות מיזוגים ורכישות (M&A), העברת שליטה, דיווחים מסוג 'החל/חדל להיות בעל עניין', גיוסי הון/חוב ענקיים.\n"
        f"3. ציון 3 (למעקב בלבד - לא מעניין לטלגרם): מצגות שוק, שינויי החזקות קטנים ללא שינוי סטטוס חציית סף.\n"
        f"4. ציון 1-2 (רעש רגולטורי מובהק - הגדר is_regulatory_noise = true): דיווחים טכניים ובירוקרטיים. בשדות הפירוט כתוב בקצר: 'דיווח טכני שגרתי'.\n\n"
        f"דגש על טקסט: אל תשתמש בתווי עיצוב מיוחדים כגון כוכביות (*) או קווים תחתונים (_) בתוך ערכי השדות ב-JSON.\n\n"
        f"{preferences}"
        f"הנה הדיווחים לניתוח. החזר את התשובה במבנה ה-JSON הנדרש והתאם במדויק בין ה-report_id לניתוח שלו:\n\n"
        f"{batch_input_text}"
    )

    for attempt in range(1, max_retries + 1):
        try:
            response = client.models.generate_content(
                model='gemini-2.5-flash',
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=BatchMayaReportTriage,
                    temperature=0.1
                ),
            )
            return BatchMayaReportTriage.model_validate_json(response.text)

        except Exception as e:
            error_str = str(e)
            if "503" in error_str or "UNAVAILABLE" in error_str:
                sleep_time = attempt * backoff_factor
                print(f"⚠️ שגיאה 503 (עומס) בניסיון {attempt}/{max_retries}. ממתין {sleep_time} שניות...")
                time.sleep(sleep_time)
            else:
                print(f"❌ שגיאה בלתי צפויה ב-AI, עוצר ניסיונות: {e}")
                break

    return None


# ==========================================
# 6. לולאת הסריקה והאיסוף (Playwright + Rules)
# ==========================================

def scan_maya_and_process_batch():
    db = load_reports_db()
    try:
        # סימונים נאספים תמיד, גם בשעות השינה
        collect_feedback(db)

        if not is_active_hours():
            print("😴 שעות שינה (01:00-07:00). הסוכן נח.")
            return

        user_agent = os.getenv("USER_AGENT")
        print(f"\n🔄 [{get_israel_time().strftime('%H:%M:%S')}] מתחיל סבב איסוף מפיד הבורסה...")
        sent_to_telegram_count = 0

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(user_agent=user_agent)
            page = context.new_page()
            page.set_default_timeout(20000)

            with page.expect_response("**/api/v1/reports/companies**",
                                      timeout=30000) as response_info:
                page.goto("https://maya.tase.co.il/reports/company",
                          wait_until="networkidle")

            raw_reports = response_info.value.json()
            new_reports_found = []

            for report in raw_reports:
                report_id = str(report.get("id"))
                title = report.get("title", "")

                if not report_id:
                    continue

                if report_id in db and db[report_id].get("status") in ["success", "skipped"]:
                    continue

                if any(keyword in title for keyword in BLACKLIST_KEYWORDS):
                    print(f"🗑️ [סינון אוטומטי] דילוג על דוח {report_id} (רעש ידוע מראש)")
                    fake_analysis = ReportAnalysis(
                        report_id=report_id,
                        is_regulatory_noise=True,
                        importance_score=1,
                        one_sentence_summary=f"סינון אוטומטי במערכת: {title}",
                        actionable_insight="אין, רעש רגולטורי מסונן קשיח.",
                        categories=["רעש מסונן"]
                    )
                    init_or_update_report_in_db(db, report_id, "מסונן", title,
                                                "skipped", fake_analysis)
                    continue

                if report_id in db and db[report_id].get("status") == "failed":
                    continue

                new_reports_found.append(report)

            new_reports_found.reverse()
            new_reports_found = new_reports_found[:MAX_NEW_REPORTS_PER_RUN]

            failed_past_ids = [r_id for r_id, data in db.items()
                               if data.get("status") == "failed"
                               and data.get("attempts", 0) < MAX_ATTEMPTS
                               and data.get("report_text")]
            if failed_past_ids:
                print(f"🔄 {len(failed_past_ids)} דוחות שנכשלו בעבר יצורפו לסבב.")

            if not new_reports_found and not failed_past_ids:
                print("😴 אין דיווחים חדשים לעיבוד בסבב הנוכחי.")
                browser.close()
                return

            print(f"🔔 {len(new_reports_found)} דיווחים חדשים ל-AI. מתחיל באיסוף HTML...")

            batch_data_map = {}

            for r_id in failed_past_ids:
                batch_data_map[r_id] = {
                    "company_name": db[r_id]["company_name"],
                    "title": db[r_id]["title"],
                    "html_link": f"https://maya.tase.co.il/he/reports/companies/{r_id}?attachmentType=htm",
                    "report_text": db[r_id].get("report_text", "")
                }

            for report in new_reports_found:
                report_id = str(report.get("id"))
                title = report.get("title", "ללא כותרת")
                companies_list = report.get("companies", [])
                company_name = companies_list[0].get("name", "לא ידוע") if companies_list else "כללי"
                html_link = f"https://maya.tase.co.il/he/reports/companies/{report_id}?attachmentType=htm"

                try:
                    page.goto(html_link, wait_until="domcontentloaded", timeout=15000)
                    report_text = extract_text_from_html(page.content())[:MAX_REPORT_CHARS]

                    init_or_update_report_in_db(db, report_id, company_name, title, "failed")
                    db[report_id]["report_text"] = report_text

                    batch_data_map[report_id] = {
                        "company_name": company_name,
                        "title": title,
                        "html_link": html_link,
                        "report_text": report_text
                    }
                except Exception as page_err:
                    print(f"⚠️ דילוג על דוח {report_id} עקב בעיית טעינה: {page_err}")
                    continue

                time.sleep(0.5)

            browser.close()
            save_whole_db(db)

            prompt_builder = ""
            for r_id, r_info in batch_data_map.items():
                if not r_info["report_text"]:
                    continue
                prompt_builder += "--- תחילת דוח ---\n"
                prompt_builder += f"REPORT_ID: {r_id}\n"
                prompt_builder += f"חברה: {r_info['company_name']}\n"
                prompt_builder += f"כותרת: {r_info['title']}\n"
                prompt_builder += f"תוכן הדוח:\n{r_info['report_text']}\n"
                prompt_builder += "--- סיום דוח ---\n\n"

            if not prompt_builder:
                print("⚠️ לא נאסף מידע טקסטואלי מאף דוח בסבב הנוכחי.")
                return

            batch_response = analyze_batch_with_ai(
                prompt_builder, preferences=build_preferences_block(db))

            handled_ids = set()
            if batch_response and batch_response.reports_analysis:
                print("✅ התקבל ניתוח מרוכז. מעבד ומסנן לטלגרם...")

                for analysis_item in batch_response.reports_analysis:
                    r_id = str(analysis_item.report_id)
                    if r_id not in batch_data_map:
                        continue
                    meta = batch_data_map[r_id]

                    # שומרים קודם ב-DB, כדי שהסימון בטלגרם יימצא בריצה הבאה
                    init_or_update_report_in_db(db, r_id, meta['company_name'],
                                                meta['title'], "success",
                                                analysis_item)
                    db[r_id]["report_text"] = None
                    handled_ids.add(r_id)

                    if analysis_item.importance_score >= 4 and not analysis_item.is_regulatory_noise:
                        send_telegram_notification(meta['company_name'],
                                                   analysis_item,
                                                   meta['html_link'])
                        sent_to_telegram_count += 1
                    else:
                        print(f"📊 נשמר בהיסטוריה בלבד (חשיבות {analysis_item.importance_score})")

                print(f"📬 נשלחו {sent_to_telegram_count} התראות.")
            else:
                print("❌ ניתוח ה-Batch נכשל. הדיווחים יישארו failed לסבב הבא.")
                send_error_message("❌ שגיאה: ניתוח ה-AI נכשל. הדוחות ינוסו שוב בסבב הבא.")

            # דוחות שלא קיבלו ניתוח: סופרים ניסיון
            for r_id in batch_data_map:
                if r_id not in handled_ids and r_id in db:
                    db[r_id]["attempts"] = db[r_id].get("attempts", 0) + 1

    except Exception as e:
        print(f"❌ שגיאה כללית במהלך הסבב: {e}")
        send_error_message(f"❌ שגיאת מערכת בסוכן: {str(e)[:100]}")

    finally:
        save_whole_db(db)



# ==========================================
# 7. נקודת הכניסה הראשית
# ==========================================

if __name__ == "__main__":
    print("🚀 סוכן מאיה הופעל.")
    cleanup_old_history()
    scan_maya_and_process_batch()
    print("✅ הריצה הסתיימה.")

