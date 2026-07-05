import os
import time
import json
from datetime import datetime, timedelta
from typing import List, Optional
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
        None, description="הפעולה המדויקת שבוצעה (למשל: מכירת מניות, אישור הסכם ניהול, רכישת פעילות קבלנית)"
    )
    financial_volume: Optional[str] = PydanticField(
        None, description="היקף כספי מדויק, תמורה, או אחוזי החזקה/שינוי (למשל: 12.5 מיליון ש''ח, 5.4% מההון)"
    )

    # 🔥 אופציונליים עבור מקרי רעש רגולטורי
    transaction_details: Optional[str] = PydanticField(
        None, description="חילוץ עובדתי קשיח של פרטי העסקה מתוך הטקסט: מה כוללת העסקה? מהם התנאים המסחריים העיקריים? (למשל: 'מתן שירותי ניהול לתקופה של 3 שנים בעלות שנתית של X, או רכישת מניות לפי שער Y')"
    )
    actionable_insight: Optional[str] = PydanticField(
        None, description="השורה התחתונה והמשמעות הכלכלית למשקיעים. אסור להמליץ לבדוק או לעקוב. נתח את המשמעות: האם זה מעלה את המינוף? האם העסקה נעשתה בפרמיה או דיסקאונט על שווי השוק? האם מדובר בהזרמת מזומן נחוצה לחברה? האם זה גורם לחברה להיות אטרקטיבית יותר או פחות למשקיע?"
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
    "רישום מיזוג ברשם החברות", "אשראי בר דיווח", "מניות רדומות-שינוי במספר המניות",
    "מינוי רו\"ח", "חדל לכהן כרו\"ח", "מינוי מבקר פנימי", "חדל לכהן כמבקר פנימי",
    
    # --- מוצרים מורכבים (תעודות סל ומדדים) ---
    "מחיר יח' ערב הנפקה", "הודעה משלימה", "שיעור נכיון", "מקדם/מרווח ריבית", 
    "מקדם גלגול", "דמי ניהול (תעודת סל)", "עמלת המרה", "מקדם איזון חדשי", 
    "מקדם/משקל בתע' מורכבות", "נתונים לשווי הוגן יומי", "שערוך שווי נאות חדשי", 
    "השוואת תשואות מ.מדדים",
    
    # --- מנגנוני מסחר ופרטי תאגיד שוטפים ---
    "פתיחת מסחר", "עילת 1 אגורה", "טעות מסחר", "עושה שוק",
    "מתכונת דיווח באנגלית", "מסמכי התאגדות", "שינוי מדד/משקל במדד", "זיקה לישראל"
    # הסרנו את "הנפקה לעובדים" כדי שהסוכן יבחן אירועי אופציות חריגים של בכירים
]

# ==========================================
# 3. פונקציות עזר (לוגים, היסטוריה ושעות)
# ==========================================

HISTORY_FILE = "processed/processed_reports.json"

def load_processed_ids() -> set:
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            try:
                data = json.load(f)
                return set(data.keys())
            except:
                return set()
    return set()

def save_processed_report_history(report_id: str, company: str, title: str, analysis: ReportAnalysis):
    data = {}
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            try: data = json.load(f)
            except: pass
            
    data[report_id] = {
        "company_name": company,
        "title": title,
        "processed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "analysis": analysis.model_dump()
    }
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=4)

def cleanup_old_history():
    """ מנקה רשומות ישנות מעל 14 יום כדי למנוע קובץ ענק, אך שומר על זיכרון כפילויות לטווח קצר """
    if not os.path.exists(HISTORY_FILE):
        return
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        
        cutoff = datetime.now() - timedelta(days=14)
        new_data = {}
        
        for r_id, info in data.items():
            processed_at_str = info.get("processed_at", "")
            try:
                processed_at = datetime.strptime(processed_at_str, "%Y-%m-%d %H:%M:%S")
                if processed_at > cutoff:
                    new_data[r_id] = info
            except:
                new_data[r_id] = info # אם יש שגיאה בפורמט, נשמור לביטחון
                
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(new_data, f, ensure_ascii=False, indent=4)
        print("🧹 בוצע ניקוי אוטומטי להיסטוריה (נמחקו רשומות ישנות מ-14 יום).")
    except Exception as e:
        print(f"⚠️ שגיאה בניקוי ההיסטוריה: {e}")

def is_active_hours() -> bool:
    current_hour = datetime.now().hour
    if 1 <= current_hour < 7:
        return False
    return True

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

def send_telegram_notification(company: str, analysis: ReportAnalysis, html_link: str):
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not bot_token or not chat_id:
        print("⚠️ חסרים נתוני TELEGRAM בתהליך הסביבה (ENV)")
        return
    
    # שימוש במשתנים המנוקים מטקסטים חופשיים של ה-AI
    clean_company = escape_markdown(company)
    clean_summary = escape_markdown(analysis.one_sentence_summary)
    clean_insight = escape_markdown(analysis.actionable_insight)
    clean_actor = escape_markdown(analysis.involved_actor) if analysis.involved_actor else None
    clean_action = escape_markdown(analysis.specific_action) if analysis.specific_action else None
    clean_volume = escape_markdown(analysis.financial_volume) if analysis.financial_volume else None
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
        # מעורר שגיאה במקרה של קוד HTTP שאינו 200
        res.raise_for_status()
        print(f"🚀 [שליחה] ההודעה עבור {company} נשלחה בהצלחה לטלגרם!")
    except requests.exceptions.HTTPError as http_err:
        print(f"❌ שגיאת API של טלגרם עבור {company}: {http_err}")
        print(
            f"📄 תגובת השרת המלאה: {res.text}")  # יציף שגיאות כמו Bad Request (Markdown פגום) או Unauthorized
    except Exception as e:
        print(f"❌ שגיאה כללית במשלוח לטלגרם: {e}")

# ==========================================
# 5. מנוע ניתוח ה-AI המרכזי
# ==========================================

def analyze_batch_with_ai(batch_input_text) -> Optional[BatchMayaReportTriage]:
    client = genai.Client(
        api_key=os.getenv("GEMINI_API_KEY")
    )

    prompt = (
        f"אתה אנליסט פיננסי בכיר, חד, ממוקד-נתונים ומנהל קרן השקעות אגרסיבית בשוק ההון הישראלי.\n"
        f"תפקידך הבלעדי הוא לנתח את הדיווחים הבאים מבורסת תל אביב, לחלץ נתונים קריטיים, ולסנן רעש רגולטורי/בירוקרטי.\n\n"

        f"🚨 --- חוקי ברזל קשיחים לניתוח וחילוץ --- 🚨\n"
        f"1. אל תמציא נתונים! אם פרט מסוים (כמו סכום כספי, גורם פועל או אחוז) אינו מופיע במפורש בטקסט הדוח, החזר ערך ריק (null או None) בשדה המתאים.\n"
        f"2. חל איסור מוחלט על משפטים גנריים, עצות למשקיע או קלישאות יועצים בשדות transaction_details ו-actionable_insight!\n"
        f"   - אסור בהחלט לכתוב: 'יש לבחון את תנאי העסקה', 'עשוי להעיד על אמון', 'הדבר דורש בדיקה מדוקדקת', 'יש לעקוב אחר ההתפתחויות'.\n"
        f"   - חובה לכתוב עובדות ומשמעות מסחרית יבשה בלבד.\n"

        f"--- חוקי ברזל קשיחים לקביעת importance_score ו-is_regulatory_noise ---\n"
        f"קביעת הציון היא אובייקטיבית לחלוטין לפי סוג האירוע, ללא קשר למורכבות הדוח:\n"
        f"1. ציון 5 (קריטי / סיכון או הזדמנות קצה): \n"
        f"   - דוחות כספיים מלאים (רבעוני, שנתי) ואזהרות רווח/הערכות מקדמיות חריגות.\n"
        f"   - אירועי קצה: העמדה לפירעון מיידי של אג\"ח, השעיית מסחר, מחיקה, הפיכה לחברה פרטית.\n"
        f"   - אירועי הנהלה חריגים: עזיבה מיידית או פיטורין של מנכ\"ל או יו\"ר דירקטוריון בפתאומיות.\n\n"

        f"2. ציון 4 (מהותי / משנה כיוון אסטרטגי):\n"
        f"   - עסקאות מיזוגים ורכישות (M&A), העברת שליטה, או עסקאות מהותיות במיוחד עם בעלי שליטה.\n"
        f"   - שינויי בעלי עניין קריטיים: דיווחים מסוג 'החל להיות בעל עניין' או 'חדל להיות בעל עניין' (מעבר מעל/מתחת ל-5%).\n"
        f"   - גיוסי הון וחוב משמעותיים: הנפקה גדולה לציבור או למוסדיים, פדיון מוקדם מלא של סדרות אג\"ח.\n"
        f"   - אירועים משפטיים מהותיים: פשרות ענק או החלטות דרמטיות של בית משפט.\n\n"

        f"3. ציון 3 (למעקב בלבד - לא מעניין לטלגרם):\n"
        f"   - מצגות שוק, אירועי משקיעים שגרתיים, הערכות שווי שגרתיות.\n"
        f"   - שינויי החזקות קטנים של בעלי עניין בתוך הטווח הרגיל (ללא שינוי סטטוס ל'החל' או 'חדל').\n\n"

        f"4. ציון 1-2 (רעש רגולטורי מובהק - הגדר is_regulatory_noise = true):\n"
        f"   - כל דיווח טכני, בירוקרטי, חלוקת אופציות סטנדרטית, או הודעות זימון אסיפה שגרתיות.\n"
        f"   - עבור דוחות אלו (ציון 1-2), כתוב בשדות transaction_details ו-actionable_insight בקצר: 'דיווח טכני שגרתי'.\n\n"

        f"--- הנחיות ספציפיות לשדות הפלט (Entity Extraction) ---\n"
        f"- one_sentence_summary: תקציר ברור בשורה אחת של *מה קרה בפועל*. חל איסור על כותרות כלליות כמו 'דיווח על עסקה'.\n"
        f"- involved_actor: שם הגוף או בעל העניין הספציפי שביצע את הפעולה.\n"
        f"- specific_action: הפעולה המדויקת שבוצעה (למשל: רכישת מניות, העמדת הלוואה, הגשת תביעה).\n"
        f"- financial_volume: המספר הפיננסי או האחוז המרכזי בדיווח (למשל: '4.8%', '50 מיליון ש\"ח').\n"
        f"- transaction_details: חילוץ עובדתי קשיח של פרטי העסקה/האירוע: מה הם התנאים המסחריים העיקריים ומבנה העסקה?\n"
        f"- actionable_insight: השורה התחתונה והמשמעות הכלכלית למשקיעים (למשל: הזרמת הון המקטינה מינוף, דילול בעלי מניות, חסכון בריבית לפדיון חוב).\n\n"

        f"דגש על טקסט: אל תשתמש בתווי עיצוב מיוחדים כגון כוכביות (*) או קווים תחתונים (_) בתוך ערכי השדות ב-JSON.\n\n"
        f"הנה הדיווחים לניתוח. החזר את התשובה במבנה ה-JSON הנדרש והתאם במדויק בין ה-report_id לניתוח שלו:\n\n"
        f"{batch_input_text}"
    )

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
        print(f"❌ שגיאה בניתוח ה-AI הקהילתי (Batch): {e}")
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
    if not is_active_hours():
        print(f"😴 [{time.strftime('%H:%M:%S')}] שעות שינה (01:00-07:00). הסוכן נח.")
        send_raw_heartbeat(f"😴 [{time.strftime('%H:%M:%S')}] שעות שינה (01:00-07:00). הסוכן נח.")
        return

    user_agent = os.getenv("USER_AGENT")
    processed_ids = load_processed_ids()

    print(f"\n🔄 [{time.strftime('%H:%M:%S')}] מתחיל סבב איסוף מפיד הבורסה...")

    sent_to_telegram_count = 0
    
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(user_agent=user_agent)
            page = context.new_page()
            page.set_default_timeout(20000) 
            
            with page.expect_response("**/api/v1/reports/companies**", timeout=30000) as response_info:
                page.goto("https://maya.tase.co.il/reports/company", wait_until="networkidle")
            
            raw_reports = response_info.value.json()
            new_reports_found = []
            
            # 🔥 תיקון קריטי 1: משנים ל-continue כדי לסרוק את כל הדלתא בלי לפספס דוחות שנכנסו באיחור
            for report in raw_reports:  
                report_id = str(report.get("id"))
                title = report.get("title", "")
                
                if not report_id:
                    continue
                
                if report_id in processed_ids:
                    continue
                
                is_blacklist = any(keyword in title for keyword in BLACKLIST_KEYWORDS)
                if is_blacklist:
                    print(f"🗑️ [סינון אוטומטי] דילוג על דוח {report_id} - '{title}' (רעש ידוע מראש)")
                    fake_analysis = ReportAnalysis(
                        report_id=report_id,
                        is_regulatory_noise=True,
                        importance_score=1,
                        one_sentence_summary=f"סינון אוטומטי במערכת: {title}",
                        actionable_insight="אין, רעש רגולטורי מסונן קשיח.",
                        categories=["רעש מסונן"]
                    )
                    save_processed_report_history(report_id, "מסונן", title, fake_analysis)
                    continue
                
                new_reports_found.append(report)
            
            new_reports_found.reverse()
            
            if not new_reports_found:
                print("😴 לא נמצאו דיווחים מעניינים חדשים בסבב הנוכחי.")
                send_raw_heartbeat(
                    "🔄 סריקת מאיה הושלמה: אין דוחות חדשים בפיד.")
                browser.close()
                return # יוצא בצורה נקייה, הלולאה הראשית למטה תמתין שעה.
            
            print(f"🔔 נמצאו {len(new_reports_found)} דיווחים פוטנציאליים ל-AI. מתחיל באיסוף HTML...")
            
            batch_data_map = {}
            prompt_builder = ""
            
            for report in new_reports_found:
                report_id = str(report.get("id"))
                title = report.get("title", "ללא כותרת")
                companies_list = report.get("companies", [])
                company_name = companies_list[0].get("name", "לא ידוע") if companies_list else "כללי"
                html_link = f"https://maya.tase.co.il/he/reports/companies/{report_id}?attachmentType=htm"
                
                print(f"📥 מוריד תוכן: {company_name} - '{title}'")
                
                try:
                    page.goto(html_link, wait_until="domcontentloaded", timeout=15000)
                    report_text = extract_text_from_html(page.content())
                    
                    batch_data_map[report_id] = {
                        "company_name": company_name,
                        "title": title,
                        "html_link": html_link
                    }
                    
                    prompt_builder += f"--- תחילת דוח ---\n"
                    prompt_builder += f"REPORT_ID: {report_id}\n"
                    prompt_builder += f"חברה: {company_name}\n"
                    prompt_builder += f"כותרת: {title}\n"
                    prompt_builder += f"תוכן הדוח:\n{report_text}\n"
                    prompt_builder += f"--- סיום דוח ---\n\n"
                    
                except Exception as page_err:
                    print(f"⚠️ דילוג על דוח {report_id} עקב בעיית טעינה: {page_err}")
                    continue
                
                time.sleep(0.5)
                
            browser.close()
            
            if not batch_data_map:
                print("⚠️ לא נאסף מידע מאף דוח סלקטיבי בסבב הנוכחי.")
                send_raw_heartbeat(
                    "⚠️ סריקת מאיה: נמצאו דוחות, אך נכשלה שליפת התוכן שלהם (HTML טעינה).")
                return

            print(f"🧠 שולח בקשת Batch מרוכזת ל-Gemini עבור {len(batch_data_map)} דיווחים...")
            batch_response = analyze_batch_with_ai(prompt_builder)
            
            if batch_response and batch_response.reports_analysis:
                print(f"✅ התקבל ניתוח מרוכז. מעבד ומסנן לטלגרם...")
                
                for analysis_item in batch_response.reports_analysis:
                    r_id = str(analysis_item.report_id)
                    
                    if r_id in batch_data_map:
                        meta = batch_data_map[r_id]
                        
                        if analysis_item.importance_score >= 4 and not analysis_item.is_regulatory_noise:
                            print(f"🚀 [שליחה] {meta['company_name']} עלה לטלגרם!")
                            send_telegram_notification(meta['company_name'], analysis_item, meta['html_link'])
                            sent_to_telegram_count += 1
                        else:
                            print(f"📊 [JSON בלבד] {meta['company_name']} נשמר בהיסטוריה (חשיבות {analysis_item.importance_score})")
                        
                        save_processed_report_history(r_id, meta['company_name'], meta['title'], analysis_item)

                if sent_to_telegram_count == 0:
                    send_raw_heartbeat(
                        f"🔍 סבב הושלם: נותחו {len(batch_response.reports_analysis)} דוחות ב-AI, אך כולם קיבלו חשיבות נמוכה מ-4.")
            else:
                print("❌ סבב ה-Batch נכשל או החזיר פלט ריק מגוגל.")
                send_raw_heartbeat(
                    "❌ שגיאה: סבב הניתוח ב-Gemini נכשל או החזיר פלט ריק.")
                
    except Exception as e:
        print(f"❌ שגיאה כללית במהלך סבב ה-Batch: {e}")
        send_raw_heartbeat(f"❌ שגיאת מערכת כללית בסוכן: {str(e)[:100]}")

# ==========================================
# 7. נקודת הכניסה הראשית (לולאה אינסופית)
# ==========================================

if __name__ == "__main__":
    print("🚀 סוכן מאיה ההיברידי (V2-Production) הופעל בהצלחה!")
    print("המערכת תסרוק את הפיד ותבצע פניית AI מרוכזת פעם בשעה.")
    
    # ריצת ניקוי ראשונית להיסטוריה ישנה בהפעלה
    cleanup_old_history()
    last_cleanup_day = datetime.now().day
    
    # while True:
    #     # פעם ביום (כשהיום מתחלף) נבצע ניקוי של ההיסטוריה הישנה
    #     if datetime.now().day != last_cleanup_day:
    #         cleanup_old_history()
    #         last_cleanup_day = datetime.now().day
    #
    scan_maya_and_process_batch()
    print(f"😴 ממתין שעה אחת לסבב הבא... [{datetime.now().strftime('%H:%M:%S')}]")