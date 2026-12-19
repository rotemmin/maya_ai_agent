import os
import time
import json
from datetime import datetime, timedelta, \
    timezone  # 🔥 תיקון: הוספת timezone לייבוא הראשי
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
# 3. פונקציות עזר (לוגים, היסטוריה ושעות)
# ==========================================

HISTORY_FILE = "processed/processed_reports.json"


def get_israel_time() -> datetime:
    """מחזירה את השעה הנוכחית בשעון ישראל, כולל מעבר אוטומטי בין שעון קיץ לחורף"""
    return datetime.now(ZoneInfo("Asia/Jerusalem"))


def is_active_hours() -> bool:
    # 🔥 תיקון: שימוש בפונקציה המאוחדת get_israel_time כדי למנוע כפילויות לוגיקה ובאגים בשרת
    current_hour = get_israel_time().hour
    if 1 <= current_hour < 7:
        return False
    return True


def load_reports_db() -> dict:
    """טוען את מסד הנתונים המלא של הדיווחים"""
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            try:
                return json.load(f)
            except:
                return {}
    return {}


def save_whole_db(db: dict):
    """שומר את מסד הנתונים המלא לדיסק"""
    os.makedirs(os.path.dirname(HISTORY_FILE), exist_ok=True)
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(db, f, ensure_ascii=False, indent=4)


def init_or_update_report_in_db(db: dict, report_id: str, company: str,
                                title: str, status: str,
                                analysis: Optional[ReportAnalysis] = None):
    """רושם או מעדכן דיווח ב-DB עם סטטוס (success / failed / skipped)"""
    db[report_id] = {
        "company_name": company,
        "title": title,
        "status": status,
        "processed_at": get_israel_time().strftime("%Y-%m-%d %H:%M:%S"),
        # 🔥 שונה לזמן ישראל אחיד ב-DB
        "report_text": db.get(report_id, {}).get("report_text"),
        "analysis": analysis.model_dump() if analysis else db.get(report_id,
                                                                  {}).get(
            "analysis")
    }


def cleanup_old_history():
    """ מנקה רשומות ישנות מעל 14 יום כדי למנוע קובץ ענק, אך שומר על זיכרון כפילויות לטווח קצר """
    db = load_reports_db()
    if not db:
        return
    try:
        cutoff = get_israel_time() - timedelta(days=14)
        new_db = {}

        for r_id, info in db.items():
            if info.get("status") == "failed":
                new_db[r_id] = info
                continue

            processed_at_str = info.get("processed_at", "")
            try:
                processed_at = datetime.strptime(processed_at_str,
                                                 "%Y-%m-%d %H:%M:%S")
                # הפיכת ה-datetime הנקרא ל-Naive (בלי tz) לצורך השוואה תקינה
                if processed_at > cutoff.replace(tzinfo=None):
                    new_db[r_id] = info
            except:
                new_db[r_id] = info

        save_whole_db(new_db)
        print(
            "🧹 בוצע ניקוי אוטומטי להיסטוריה (נמחקו רשומות ישנות מ-14 יום, למעט תקלות).")
    except Exception as e:
        print(f"⚠️ שגיאה בניקוי ההיסטוריה: {e}")


def extract_text_from_html(html_content: str) -> str:
    soup = BeautifulSoup(html_content, "html.parser")
    for script in soup(["script", "style"]):
        script.extract()
    return " ".join(soup.get_text().split())


def escape_markdown(text: str) -> str:
    if not text:
        return ""
    return text.replace("_", "\\_").replace("*", "\\*").replace("`", "\\`")


# ==========================================
# 4. משלוח הודעה מעוצבת לטלגרם
# ==========================================

def send_telegram_notification(company: str, analysis: ReportAnalysis,
                               html_link: str):
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not bot_token or not chat_id:
        print("⚠️ חסרים נתוני TELEGRAM בתהליך הסביבה (ENV)")
        return

    clean_company = escape_markdown(company)
    clean_summary = escape_markdown(analysis.one_sentence_summary)
    clean_insight = escape_markdown(analysis.actionable_insight)
    clean_actor = escape_markdown(
        analysis.involved_actor) if analysis.involved_actor else None
    clean_action = escape_markdown(
        analysis.specific_action) if analysis.specific_action else None
    clean_volume = escape_markdown(
        analysis.financial_volume) if analysis.financial_volume else None
    clean_tags = escape_markdown(', '.join(analysis.categories))

    msg = (
        f"🚨 *דיווח מהותי: {clean_company}*\n"
        f"📋 *נושא:* {clean_summary}\n"
        f"🔥 *חשיבות:* {analysis.importance_score}/5\n\n"
    )

    if clean_actor:
        msg += f"👤 *הגורם הפועל:* {clean_actor}\n"
    if clean_action:
        msg += f"⚙️ *הפעולה:* {clean_action}\n"
    if clean_volume:
        msg += f"💰 *היקף/אחוז:* {clean_volume}\n"

    msg += (
        f"\n💡 *תובנת אנליסט:* {clean_insight}\n\n"
        f"🏷️ *תגיות:* {clean_tags}\n"
        f"🔗 [לדיווח המלא במאיה]({html_link})"
    )

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    try:
        res = requests.post(url, json={"chat_id": chat_id, "text": msg,
                                       "parse_mode": "Markdown"})
        res.raise_for_status()
        print(f"🚀 [שליחה] ההודעה עבור {company} נשלחה בהצלחה לטלגרם!")
    except requests.exceptions.HTTPError as http_err:
        print(f"❌ שגיאת API של טלגרם עבור {company}: {http_err}")
        print(f"📄 תגובת השרת המלאה: {res.text}")
    except Exception as e:
        print(f"❌ שגיאה כללית במשלוח לטלגרם: {e}")


# ==========================================
# 5. מנוע ניתוח ה-AI המרכזי
# ==========================================

def analyze_batch_with_ai(batch_input_text, max_retries: int = 3,
                          backoff_factor: int = 10) -> Optional[
    BatchMayaReportTriage]:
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
                print(
                    f"⚠️ שגיאה 503 (עומס) מזוהה בניסיון {attempt}/{max_retries}. ממתין {sleep_time} שניות לפני ניסיון חוזר...")
                time.sleep(sleep_time)
            else:
                print(
                    f"❌ שגיאה בלתי צפויה ב-AI (לא שגיאת שרת זמנית), עוצר ניסיונות: {e}")
                break

    return None


def send_raw_heartbeat(message: str):
    """פונקציית עזר לשליחת הודעות מערכת כלליות לטלגרם"""
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not bot_token or not chat_id:
        print(f" bot_token or chat_id is missing.")
        return
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    try:
        res = requests.post(url, json={"chat_id": chat_id, "text": message})
        res.raise_for_status()
    except Exception as e:
        print(f"❌ נכשלה שליחת הודעת מערכת לטלגרם: {e}")


# ==========================================
# 6. לולאת הסריקה והאיסוף (Playwright + Rules)
# ==========================================

def scan_maya_and_process_batch():
    israel_now_str = get_israel_time().strftime('%H:%M:%S')
    if not is_active_hours():
        print(f"😴 [{israel_now_str}] שעות שינה (01:00-07:00). הסוכן נח.")
        send_raw_heartbeat(
            f"😴 [{israel_now_str}] שעות שינה (01:00-07:00). הסוכן נח.")
        return

    user_agent = os.getenv("USER_AGENT")
    db = load_reports_db()

    print(
        f"\n🔄 [{get_israel_time().strftime('%H:%M:%S')}] מתחיל סבב איסוף מפיד הבורסה...")
    sent_to_telegram_count = 0

    try:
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

                if report_id in db and db[report_id].get("status") in [
                    "success", "skipped"]:
                    continue

                is_blacklist = any(
                    keyword in title for keyword in BLACKLIST_KEYWORDS)
                if is_blacklist:
                    print(
                        f"🗑️ [סינון אוטומטי] דילוג על דוח {report_id} - '{title}' (רעש ידוע מראש)")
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

            failed_past_ids = [r_id for r_id, data in db.items() if
                               data.get("status") == "failed"]
            if failed_past_ids:
                print(
                    f"🔄 נמצאו {len(failed_past_ids)} דוחות שנכשלו בסבבים קודמים ויצורפו ל-Batch הנוכחי.")

            if not new_reports_found and not failed_past_ids:
                print(
                    "😴 לא נמצאו דיווחים חדשים או תקלות עבר לעיבוד בסבב הנוכחי.")
                send_raw_heartbeat(
                    "🔄 סריקת מאיה הושלמה: אין דוחות חדשים בפיד.")
                save_whole_db(db)
                browser.close()
                return

            print(
                f"🔔 נמצאו {len(new_reports_found)} דיווחים פוטנציאליים ל-AI. מתחיל באיסוף HTML...")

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
                company_name = companies_list[0].get("name",
                                                     "לא ידוע") if companies_list else "כללי"
                html_link = f"https://maya.tase.co.il/he/reports/companies/{report_id}?attachmentType=htm"

                print(f"📥 מוריד תוכן: {company_name} - '{title}'")

                try:
                    page.goto(html_link, wait_until="domcontentloaded",
                              timeout=15000)
                    report_text = extract_text_from_html(page.content())

                    init_or_update_report_in_db(db, report_id, company_name,
                                                title, "failed")
                    db[report_id]["report_text"] = report_text

                    batch_data_map[report_id] = {
                        "company_name": company_name,
                        "title": title,
                        "html_link": html_link,
                        "report_text": report_text
                    }

                except Exception as page_err:
                    print(
                        f"⚠️ דילוג על דוח {report_id} עקב בעיית טעינה: {page_err}")
                    continue

                time.sleep(0.5)

            browser.close()
            save_whole_db(db)

            prompt_builder = ""
            for r_id, r_info in batch_data_map.items():
                if not r_info["report_text"]:
                    continue
                prompt_builder += f"--- תחילת דוח ---\n"
                prompt_builder += f"REPORT_ID: {r_id}\n"
                prompt_builder += f"חברה: {r_info['company_name']}\n"
                prompt_builder += f"כותרת: {r_info['title']}\n"
                prompt_builder += f"תוכן הדוח:\n{r_info['report_text']}\n"
                prompt_builder += f"--- סיום דוח ---\n\n"

            if not prompt_builder:
                print("⚠️ לא נאסף מידע טקסטואלי מאף דוח בסבב הנוכחי.")
                return

            batch_response = analyze_batch_with_ai(prompt_builder)

            if batch_response and batch_response.reports_analysis:
                print(f"✅ התקבל ניתוח מרוכז. מעבד ומסנן לטלגרם...")

                for analysis_item in batch_response.reports_analysis:
                    r_id = str(analysis_item.report_id)

                    if r_id in batch_data_map:
                        meta = batch_data_map[r_id]

                        if analysis_item.importance_score >= 4 and not analysis_item.is_regulatory_noise:
                            print(
                                f"🚀 [שליחה] {meta['company_name']} עלה לטלגרם!")
                            send_telegram_notification(meta['company_name'],
                                                       analysis_item,
                                                       meta['html_link'])
                            sent_to_telegram_count += 1
                        else:
                            print(
                                f"📊 [JSON בלבד] {meta['company_name']} נשמר בהיסטוריה (חשיבות {analysis_item.importance_score})")

                        init_or_update_report_in_db(db, r_id,
                                                    meta['company_name'],
                                                    meta['title'], "success",
                                                    analysis_item)

                if sent_to_telegram_count == 0:
                    send_raw_heartbeat(
                        f"🔍 סבב הושלם: נותחו {len(batch_response.reports_analysis)} דוחות ב-AI, אך כולם קיבלו חשיבות נמוכה מ-4.")
            else:
                print(
                    "❌ סבב ה-Batch נכשל סופית או החזיר פלט ריק מגוגל (גם לאחר Retry). הדיווחים יישארו בסטטוס failed לסבב הבא.")
                send_raw_heartbeat(
                    "❌ שגיאה: סבב הניתוח ב-Gemini נכשל סופית. הדוחות המושפעים יישמרו לסבב הבא.")

    except Exception as e:
        print(f"❌ שגיאה כללית במהלך סבב ה-Batch: {e}")
        send_raw_heartbeat(f"❌ שגיאת מערכת כללית בסוכן: {str(e)[:100]}")

#    finally:
#        save_whole_db(db)
#        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
#            print("📂 CURRENT DB STATUS IN CACHE:")
#            print(f.read())


# ==========================================
# 7. נקודת הכניסה הראשית
# ==========================================

if __name__ == "__main__":
    print("🚀 סוכן מאיה ההיברידי (V2-Production) הופעל בהצלחה!")
    print("המערכת תסרוק את הפיד ותבצע פניית AI מרוכזת פעם בשעה.")

    cleanup_old_history()

    scan_maya_and_process_batch()
    print(
        f"😴 ממתין שעה אחת לסבב הבא... [{get_israel_time().strftime('%H:%M:%S')}]")
