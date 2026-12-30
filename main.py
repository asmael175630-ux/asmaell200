import base64
import json
import logging
import math
import time
import threading
from datetime import datetime, timedelta
from pathlib import Path
import pytz
import requests
import telebot
from telebot import types

# ===== الإعدادات =====
logging.basicConfig(
    format='%(asctime)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

egypt_tz = pytz.timezone("Africa/Cairo")

# ===== إعدادات فودافون =====
AUTH_URL = 'https://mobile.vodafone.com.eg/auth/realms/vf-realm/protocol/openid-connect/token'

# ===== إعدادات تيليجرام =====
TELEGRAM_TOKEN = "9222271395:AAGSumcNqDmHkD1gHqAlYjzAxbQRttWZTMM"
ADMIN_CHAT_ID = "7199787302"
CHECK_INTERVAL_MINUTES = 6

# ===== إعدادات إضافية =====
MAX_RETRIES = 3
DELAY_BETWEEN_ACCOUNTS = 2
TOKEN_CACHE_SECONDS = 240

# ===== المسارات =====
BASE_DIR = Path(__file__).resolve().parent
ACCOUNTS_FILE = BASE_DIR / "accounts.json"
STATE_FILE = BASE_DIR / "state.json"

# ===== البوت =====
bot = telebot.TeleBot(TELEGRAM_TOKEN, parse_mode="HTML")

# ===== حالة عامة =====
bot_running = True
waiting_for = {}
TOKEN_CACHE = {}   # {number: {"token": "...", "expires_at": ts, "name": "..."}}
USER_NAMES = {}    # {number: "اسم المستخدم"}


# ===== تحميل / حفظ =====
def load_accounts():
    if ACCOUNTS_FILE.exists():
        try:
            with open(ACCOUNTS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    return data
        except Exception:
            pass
    return []


def save_accounts(accounts):
    with open(ACCOUNTS_FILE, "w", encoding="utf-8") as f:
        json.dump(accounts, f, ensure_ascii=False, indent=2)


def load_state():
    if STATE_FILE.exists():
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


# ===== التحقق من المشرف =====
def is_admin(chat_id):
    return str(chat_id) == str(ADMIN_CHAT_ID)


def admin_only(func):
    def wrapper(message, *args, **kwargs):
        if not is_admin(message.chat.id):
            bot.reply_to(message, "⛔ هذا البوت خاص بصاحبه فقط.")
            return
        return func(message, *args, **kwargs)
    return wrapper


# ===== استخراج اسم المستخدم من JWT =====
def get_user_name_from_token(token):
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        payload_b64 = parts[1]
        padding = 4 - len(payload_b64) % 4
        if padding != 4:
            payload_b64 += "=" * padding
        payload = json.loads(base64.urlsafe_b64decode(payload_b64).decode("utf-8"))
        user_info = payload.get("userInfo", {})
        first = user_info.get("firstName", "").strip()
        last = user_info.get("lastName", "").strip()
        name = f"{first} {last}".strip()
        return name if name else None
    except Exception:
        return None


# ===== 1) تسجيل الدخول (مع بديل AnaVF) =====
def login_owner(number, password, timeout=20):
    attempts = [
        (
            {
                "User-Agent": "okhttp/4.12.0",
                "Connection": "Keep-Alive",
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/x-www-form-urlencoded",
                "silentLogin": "true",
                "msisdn": number,
                "x-agent-operatingsystem": "16",
                "clientId": "AnaVodafoneAndroid",
                "Accept-Language": "ar",
                "x-agent-device": "OPPO CPH2825",
                "x-agent-version": "2026.4.1",
                "x-agent-build": "1139",
                "digitalId": "25D2ISER3X3N2",
                "device-id": "d00209dfc8130f9c",
            },
            {
                "username": number,
                "password": password,
                "grant_type": "password",
                "client_secret": "dca0pbLUWXVhXR266Gw1iT5rqwvvJQoN",
                "client_id": "AnaVF",
            },
        ),
        (
            {
                "User-Agent": "okhttp/4.12.0",
                "Connection": "Keep-Alive",
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/x-www-form-urlencoded",
                "silentLogin": "true",
                "msisdn": number,
                "x-agent-operatingsystem": "15",
                "clientId": "AnaVodafoneAndroid",
                "Accept-Language": "ar",
                "x-agent-device": "Realme RMX3871",
                "x-agent-version": "2025.10.3",
                "x-agent-build": "1050",
                "digitalId": "23ZYFNE2R7G1W",
                "device-id": "060372c24b51d07a",
            },
            {
                "username": number,
                "password": password,
                "grant_type": "password",
                "client_secret": "95fd95fb-7489-4958-8ae6-d31a525cd20a",
                "client_id": "ana-vodafone-app",
            },
        ),
    ]

    last_err = "فشل تسجيل الدخول"
    for headers, payload in attempts:
        try:
            with requests.Session() as s:
                res = s.post(AUTH_URL, data=payload, headers=headers, timeout=timeout)
            try:
                data = res.json()
            except Exception:
                if res.status_code == 403:
                    last_err = "تم حظر الطلب مؤقتاً (403)"
                else:
                    last_err = f"استجابة غير صالحة (كود {res.status_code})"
                continue
            if "access_token" in data:
                return data["access_token"], None
            err_code = str(data.get("error") or "")
            last_err = data.get("error_description") or err_code or "فشل تسجيل الدخول"
            if err_code == "invalid_grant":
                break
        except Exception as e:
            last_err = f"خطأ في الاتصال: {e}"
    return None, last_err


def login_owner_cached(number, password):
    """يستخدم توكن مخزن لو لسه صالح، ويستخرج الاسم"""
    cached = TOKEN_CACHE.get(number)
    if cached and cached["expires_at"] > time.time():
        return cached["token"], cached.get("name"), None

    token, err = login_owner(number, password)
    if token:
        name = get_user_name_from_token(token)
        TOKEN_CACHE[number] = {
            "token": token,
            "expires_at": time.time() + TOKEN_CACHE_SECONDS,
            "name": name
        }
        if name:
            USER_NAMES[number] = name
        return token, name, None
    return None, None, err


# ===== 2) جلب الرصيد الفعلي للخط =====
def get_usage_data_balance(token, number):
    """جلب usageConsumptionReport (الرصيد الفعلي)"""
    url = (
        f"https://web.vodafone.com.eg/services/dxl/usage/usageConsumptionReport"
        f"?bucket.product.publicIdentifier={number}&@type=aggregated"
    )
    headers = {
        "Accept": "application/json",
        "Accept-Language": "AR",
        "Authorization": f"Bearer {token}",
        "Connection": "keep-alive",
        "Content-Type": "application/json",
        "Referer": "https://web.vodafone.com.eg/spa/flexHome",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
        ),
        "clientId": "WebsiteConsumer",
        "msisdn": number,
    }
    try:
        r = requests.get(url, headers=headers, timeout=30)
        if r.status_code != 200:
            logger.error(f"Balance API error: {r.status_code}")
            return None
        return r.json()
    except Exception as e:
        logger.error(f"Error getting usage data: {e}")
        return None


def calculate_days_remaining(expiry_date_str):
    """حساب الأيام المتبقية"""
    try:
        if not expiry_date_str:
            return None
        s = str(expiry_date_str).replace("T", " ").replace("+0000", "").strip()
        try:
            expiry_naive = datetime.strptime(s, "%Y-%m-%d %H:%M:%S.%f")
        except ValueError:
            expiry_naive = datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
        utc_tz = pytz.timezone("UTC")
        expiry_utc = utc_tz.localize(expiry_naive)
        expiry_cairo = expiry_utc.astimezone(egypt_tz)
        now_cairo = datetime.now(egypt_tz)
        seconds_left = (expiry_cairo - now_cairo).total_seconds()
        if seconds_left <= 0:
            return 0
        hours_left = seconds_left / 3600
        return math.ceil(hours_left / 24)
    except Exception:
        return None


def parse_full_line_balance(usage_data):
    """استخراج الرصيد الفعلي الكامل من usageConsumptionReport"""
    result = {
        "cash_balance": 0.0,
        "flex_balance": 0.0,
        "money_balance": 0.0,
        "limit_balance": 0.0,
        "data_mb": 0.0,
        "voice_minutes": 0.0,
        "fakka_units": 0.0,
        "whatsapp_mb": 0.0,
        "facebook_mb": 0.0,
        "flex_expiry_date": None,
        "flex_days_remaining": None,
    }

    if not isinstance(usage_data, list):
        return result

    for item in usage_data:
        item_type = item.get("@type", "")
        buckets = item.get("bucket", [])
        if not isinstance(buckets, list):
            continue

        for bucket in buckets:
            if not isinstance(bucket, dict):
                continue
            usage_type = bucket.get("usageType", "").upper()
            bucket_balance = bucket.get("bucketBalance", [])

            for balance in bucket_balance:
                if not isinstance(balance, dict):
                    continue
                remaining = balance.get("remainingValue", {})
                if not isinstance(remaining, dict):
                    continue
                amount = remaining.get("amount", 0)
                units = remaining.get("units", "")
                if not amount:
                    continue
                try:
                    amt = float(amount)
                    if item_type == "FLEX" or usage_type == "FLEX":
                        if units in ("FLEX", "LE"):
                            result["flex_balance"] = amt
                        valid_for = balance.get("validFor", {}) or {}
                        end_date = valid_for.get("endDateTime")
                        if end_date:
                            result["flex_expiry_date"] = end_date
                            result["flex_days_remaining"] = calculate_days_remaining(end_date)
                    elif item_type == "Tariff" or usage_type == "":
                        if units == "LE":
                            result["cash_balance"] = amt
                    elif usage_type == "MONEY":
                        result["money_balance"] = amt
                    elif usage_type == "LIMIT":
                        result["limit_balance"] = amt
                    elif usage_type == "DATA" and units == "MB":
                        result["data_mb"] = amt
                    elif "WHATSAPP" in usage_type:
                        result["whatsapp_mb"] = amt
                    elif "FACEBOOK" in usage_type:
                        result["facebook_mb"] = amt
                    elif usage_type == "VOICE" and units == "MIN":
                        result["voice_minutes"] = amt
                    elif "FAKKA" in usage_type:
                        result["fakka_units"] = amt
                except Exception:
                    pass

    return result


def get_real_balance(token, number):
    """جلب الرصيد الفعلي للخط (كامل)"""
    usage_data = get_usage_data_balance(token, number)
    if not usage_data:
        return None
    return parse_full_line_balance(usage_data)


# ===== 3) جلب الباقات القابلة للاسترداد =====
def get_refundable_bundles(token, number):
    try:
        end_time = datetime.now()
        start_time = end_time - timedelta(days=7)
        end_timestamp = int(end_time.timestamp() * 1000)
        start_timestamp = int(start_time.timestamp() * 1000)

        url = "https://mobile.vodafone.com.eg/services/dxl/usagemng/usage"
        params = {
            'relatedParty.id': number,
            'validFor.startDateTime': str(start_timestamp),
            '@type': "BalanceDetails",
            'validFor.endDateTime': str(end_timestamp)
        }
        headers = {
            'User-Agent': "okhttp/4.12.0",
            'Connection': "Keep-Alive",
            'Accept': "application/json",
            'api-host': "UsageManagementHost",
            'Authorization': f"Bearer {token}",
            'api-version': "v2",
            'device-id': "b83aab2d8fa633da",
            'x-agent-operatingsystem': "13",
            'clientId': "AnaVodafoneAndroid",
            'x-agent-device': "Xiaomi M2102J20SG",
            'x-agent-version': "2026.2.3",
            'x-agent-build': "1117",
            'msisdn': number,
            'Content-Type': "application/json",
            'Accept-Language': "en"
        }
        response = requests.get(url, params=params, headers=headers, timeout=30)
        if response.status_code != 200:
            logger.error(f"Usage API error: {response.status_code}")
            return []

        usage_data = response.json()
        refundable_bundles = []

        for item in usage_data:
            characteristics = item.get('usageCharacteristic', [])
            refundable_flag = None
            enc_product_id = None
            for ch in characteristics:
                if ch.get('name') == 'RefundableFlag':
                    refundable_flag = ch.get('value')
                if ch.get('name') == 'EncProductID':
                    enc_product_id = ch.get('value')

            if refundable_flag == 'Y' and enc_product_id:
                amount = item.get('ratedProductUsage', [{}])[0].get('taxIncludedRatingAmount', 0)
                refundable_bundles.append({
                    "id": enc_product_id,
                    "name": item.get('description', 'باقة غير معروفة'),
                    "price": abs(amount) if amount else 0,  # نضمن إن السعر موجب
                    "date": item.get('date', ''),
                    "type": item.get('type', '')
                })

        return refundable_bundles
    except Exception as e:
        logger.error(f"Error getting refundable bundles: {e}")
        return []


# ===== 4) تنفيذ الاسترداد =====
def refund_bundle_api(number, token, enc_product_id, action_id="6"):
    try:
        url = "https://mobile.vodafone.com.eg/services/dxl/pom/productOrder"
        payload = {
            "channel": {"name": "internet"},
            "orderItem": [{
                "action": "add",
                "product": {
                    "characteristic": [
                        {"name": "WorkflowName", "value": "SelfRefund"},
                        {"name": "EncProductID", "value": enc_product_id},
                        {"name": "ActionID", "value": action_id}
                    ],
                    "relatedParty": [{"id": number, "name": "MSISDN", "role": "Subscriber"}]
                },
                "eCode": 0
            }],
            "@type": "MoneyBack"
        }
        headers = {
            'User-Agent': "okhttp/4.12.0",
            'Connection': "Keep-Alive",
            'Accept': "application/json",
            'api-host': "ProductOrderingManagement",
            'useCase': "MONEYBACK",
            'Authorization': f"Bearer {token}",
            'api-version': "v2",
            'device-id': "b83aab2d8fa633da",
            'x-agent-operatingsystem': "13",
            'clientId': "AnaVodafoneAndroid",
            'x-agent-device': "Xiaomi M2102J20SG",
            'x-agent-version': "2026.2.3",
            'x-agent-build': "1117",
            'msisdn': number,
            'Accept-Language': "en",
            'Content-Type': "application/json; charset=UTF-8"
        }
        response = requests.post(url, json=payload, headers=headers, timeout=30)

        if response.status_code in [200, 201, 202]:
            try:
                data = response.json()
                return True, data.get('reason', 'تم الاسترداد')
            except Exception:
                return True, "تم الاسترداد"
        elif response.status_code == 400:
            try:
                return False, response.json().get('reason', 'خطأ غير معروف')
            except Exception:
                return False, "فشل الاسترداد"
        else:
            return False, f"كود: {response.status_code}"
    except Exception as e:
        return False, str(e)[:100]


# ===== 5) تنسيق الرصيد للعرض =====
def format_balance(balance):
    """تنسيق الرصيد الفعلي للعرض"""
    if not balance:
        return "   ⚠️ غير متوفر"

    lines = []
    if balance.get("cash_balance", 0) > 0:
        lines.append(f"   💵 رصيد نقدي: {balance['cash_balance']:.2f} ج")
    if balance.get("flex_balance", 0) > 0:
        lines.append(f"   ⚡ فليكس: {balance['flex_balance']:.0f}")
    if balance.get("money_balance", 0) > 0:
        lines.append(f"   💎 ماني باك: {balance['money_balance']:.2f} ج")
    if balance.get("data_mb", 0) > 0:
        lines.append(f"   🌐 إنترنت: {balance['data_mb']:.0f} MB")
    if balance.get("whatsapp_mb", 0) > 0:
        lines.append(f"   💬 واتساب: {balance['whatsapp_mb']:.0f} MB")
    if balance.get("facebook_mb", 0) > 0:
        lines.append(f"   📘 فيسبوك: {balance['facebook_mb']:.0f} MB")
    if balance.get("voice_minutes", 0) > 0:
        lines.append(f"   📞 دقائق: {balance['voice_minutes']:.0f}")
    if balance.get("limit_balance", 0) > 0:
        lines.append(f"   👨‍👩‍👧 عيلة: {balance['limit_balance']:.0f} فليكس")

    if balance.get("flex_days_remaining") is not None:
        days = balance["flex_days_remaining"]
        day_text = "يوم" if days == 1 else "أيام"
        lines.append(f"   ⏳ الفليكس متبقي: {days} {day_text}")

    if not lines:
        return "   📭 لا يوجد رصيد"
    return "\n".join(lines)


def calculate_balance_diff(before, after):
    """حساب الفرق بين الرصيدين"""
    if not before or not after:
        return None

    cash_diff = after.get("cash_balance", 0) - before.get("cash_balance", 0)
    flex_diff = after.get("flex_balance", 0) - before.get("flex_balance", 0)
    money_diff = after.get("money_balance", 0) - before.get("money_balance", 0)

    return {
        "cash": cash_diff,
        "flex": flex_diff,
        "money": money_diff,
        "total": cash_diff + flex_diff + money_diff
    }


# ===== 6) معالجة حساب =====
def process_account(account, state):
    number = account["number"]
    password = account["password"]
    refunded_now = []
    name = USER_NAMES.get(number, "")

    logger.info(f"🔍 [{number}] بدء الفحص...")

    token, name, err = login_owner_cached(number, password)
    if not token:
        logger.error(f"❌ [{number}] فشل تسجيل الدخول: {err}")
        return refunded_now, None

    if name:
        USER_NAMES[number] = name

    # ===== جلب الرصيد الفعلي قبل الاسترداد =====
    balance_before = get_real_balance(token, number)
    if balance_before:
        logger.info(
            f"💰 [{number}] الرصيد قبل: نقدي={balance_before['cash_balance']:.2f}, "
            f"فليكس={balance_before['flex_balance']:.0f}"
        )
    else:
        logger.info(f"💰 [{number}] الرصيد قبل: غير متوفر")

    bundles = get_refundable_bundles(token, number)
    if not bundles:
        logger.info(f"✅ [{number}] لا توجد باقات قابلة للاسترداد")
        return refunded_now, {
            "before": balance_before,
            "after": None,
            "name": name
        }

    refunded_ids = set(state.get(number, {}).get("refunded_ids", []))
    failed_attempts = state.get(number, {}).get("failed_attempts", {})

    for bundle in bundles:
        bid = bundle["id"]
        if bid in refunded_ids:
            logger.info(f"⏭️  [{number}] تخطي باقة مستردة: {bundle['name']}")
            continue

        attempts = failed_attempts.get(bid, 0)
        if attempts >= MAX_RETRIES:
            logger.info(f"⏭️  [{number}] تخطي باقة فشلت {MAX_RETRIES} مرات: {bundle['name']}")
            continue

        logger.info(f"♻️  [{number}] محاولة استرداد: {bundle['name']}")
        success, msg = refund_bundle_api(number, token, bid)

        if success:
            logger.info(f"✅ [{number}] نجح: {bundle['name']} - {msg}")
            refunded_ids.add(bid)
            failed_attempts.pop(bid, None)
            refunded_now.append({
                "name": bundle["name"],
                "price": bundle["price"],
                "reason": msg
            })
        else:
            failed_attempts[bid] = attempts + 1
            logger.warning(f"❌ [{number}] فشل (محاولة {attempts+1}/{MAX_RETRIES}): {bundle['name']} - {msg}")

    # ===== جلب الرصيد الفعلي بعد الاسترداد =====
    balance_after = None
    if refunded_now:
        time.sleep(5)
        balance_after = get_real_balance(token, number)
        if balance_after:
            logger.info(
                f"💰 [{number}] الرصيد بعد: نقدي={balance_after['cash_balance']:.2f}, "
                f"فليكس={balance_after['flex_balance']:.0f}"
            )
        else:
            logger.info(f"💰 [{number}] الرصيد بعد: غير متوفر")

    state.setdefault(number, {})["refunded_ids"] = list(refunded_ids)
    state[number]["failed_attempts"] = failed_attempts
    state[number]["last_check"] = datetime.now(egypt_tz).isoformat()
    state[number]["name"] = name or ""

    return refunded_now, {
        "before": balance_before,
        "after": balance_after,
        "name": name
    }


# ===== 7) دورة كاملة =====
def run_cycle():
    accounts = load_accounts()
    if not accounts:
        logger.info("📭 لا توجد أرقام للمراقبة")
        return

    state = load_state()
    logger.info("=" * 55)
    logger.info(f"🔄 بدء دورة فحص - {datetime.now(egypt_tz).strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info("=" * 55)

    all_notifications = []
    errors = []

    for i, account in enumerate(accounts):
        try:
            refunded, balance_info = process_account(account, state)
            if refunded:
                all_notifications.append((account["number"], refunded, balance_info))
            if i < len(accounts) - 1:
                time.sleep(DELAY_BETWEEN_ACCOUNTS)
        except Exception as e:
            logger.error(f"❌ خطأ في {account['number']}: {e}", exc_info=True)
            errors.append((account["number"], str(e)[:100]))

    # ===== إشعار الاستردادات =====
    if all_notifications:
        lines = ["♻️ <b>تم استرداد باقات جديدة!</b>\n"]
        for number, refunded, balance_info in all_notifications:
            name = (balance_info or {}).get("name") or USER_NAMES.get(number, "")
            if name:
                lines.append(f"\n👤 <b>الاسم:</b> {name}")
            lines.append(f"📱 <b>الرقم:</b> <code>{number}</code>")

            # الرصيد الفعلي قبل
            before = (balance_info or {}).get("before")
            if before:
                lines.append(f"\n💰 <b>الرصيد قبل الاسترداد:</b>")
                lines.append(format_balance(before))

            # الباقات المستردة
            lines.append("\n♻️ <b>الباقات المستردة:</b>")
            for r in refunded:
                price = f" ({r['price']:.2f} ج)" if r.get("price") else ""
                lines.append(f"  ✅ {r['name']}{price}")
                lines.append(f"     📋 {r['reason']}")

            # الرصيد الفعلي بعد
            after = (balance_info or {}).get("after")
            if after:
                lines.append(f"\n💰 <b>الرصيد بعد الاسترداد:</b>")
                lines.append(format_balance(after))

                # الفرق
                diff = calculate_balance_diff(before, after)
                if diff and abs(diff["total"]) > 0.01:
                    lines.append(f"\n📈 <b>التغيير:</b>")
                    if abs(diff["cash"]) > 0.01:
                        sign = "+" if diff["cash"] > 0 else ""
                        lines.append(f"   💵 نقدي: {sign}{diff['cash']:.2f} ج")
                    if abs(diff["flex"]) > 0.01:
                        sign = "+" if diff["flex"] > 0 else ""
                        lines.append(f"   ⚡ فليكس: {sign}{diff['flex']:.0f}")
                    if abs(diff["money"]) > 0.01:
                        sign = "+" if diff["money"] > 0 else ""
                        lines.append(f"   💎 ماني باك: {sign}{diff['money']:.2f} ج")

        try:
            bot.send_message(ADMIN_CHAT_ID, "\n".join(lines))
        except Exception as e:
            logger.error(f"Telegram send error: {e}")

    # ===== إشعار الأخطاء =====
    if errors:
        lines = ["⚠️ <b>أخطاء في الفحص:</b>\n"]
        for number, err in errors:
            lines.append(f"  ❌ <code>{number}</code>: {err}")
        try:
            bot.send_message(ADMIN_CHAT_ID, "\n".join(lines))
        except Exception:
            pass

    save_state(state)
    logger.info("💾 تم حفظ الحالة")


# ===== 8) الخيط الخلفي =====
def scheduler_loop():
    global bot_running
    logger.info("🔄 Scheduler thread started")
    last_run = 0

    while True:
        try:
            now = time.time()
            elapsed = now - last_run

            if bot_running and elapsed >= CHECK_INTERVAL_MINUTES * 60:
                logger.info(f"⏰ Running scheduled cycle (elapsed: {int(elapsed)}s)")
                last_run = now
                try:
                    run_cycle()
                    logger.info("✅ Scheduled cycle completed")
                except Exception as e:
                    logger.error(f"❌ Cycle error: {e}", exc_info=True)

            time.sleep(5)

        except Exception as e:
            logger.error(f"❌ Scheduler error: {e}", exc_info=True)
            time.sleep(10)


# ===== 9) قائمة الأزرار =====
def main_keyboard():
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    kb.add(
        types.KeyboardButton("➕ إضافة رقم"),
        types.KeyboardButton("📋 قائمة الأرقام"),
        types.KeyboardButton("📊 الحالة"),
        types.KeyboardButton("🔄 فحص فوري"),
        types.KeyboardButton("🗑️ حذف رقم"),
        types.KeyboardButton("⏱️ الفترة"),
        types.KeyboardButton("⏸️ إيقاف" if bot_running else "▶️ استئناف"),
    )
    return kb


# ===== 10) الأوامر =====
@bot.message_handler(commands=['start'])
@admin_only
def cmd_start(message):
    text = (
        "🤖 <b>بوت الماني باك التلقائي</b>\n\n"
        f"⏱️ الفحص كل <b>{CHECK_INTERVAL_MINUTES}</b> دقيقة\n"
        f"🔁 أقصى محاولات: {MAX_RETRIES}\n\n"
        "<b>الأوامر:</b>\n"
        "/add - إضافة رقم\n"
        "/list - عرض الأرقام\n"
        "/remove - حذف رقم\n"
        "/status - الحالة\n"
        "/check - فحص فوري\n"
        "/balance - عرض رصيد رقم\n"
        "/interval - تغيير الفترة\n"
        "/debug - تشخيص\n"
        "/stop - إيقاف\n"
        "/resume - استئناف\n"
        "/cancel - إلغاء\n\n"
        "💡 استخدم الأزرار تحت 👇"
    )
    bot.send_message(message.chat.id, text, reply_markup=main_keyboard())


@bot.message_handler(commands=['add'])
@admin_only
def cmd_add(message):
    waiting_for[message.chat.id] = {"step": "number"}
    bot.reply_to(message, "📱 اكتب رقم الهاتف (مثال: 01012345678)\n\nأو /cancel للإلغاء")


@bot.message_handler(commands=['list'])
@admin_only
def cmd_list(message):
    accounts = load_accounts()
    if not accounts:
        bot.reply_to(message, "📭 لا توجد أرقام مضافة.\nاستخدم /add لإضافة رقم.")
        return
    state = load_state()
    lines = [f"📋 <b>الأرقام المضافة ({len(accounts)}):</b>\n"]
    for i, acc in enumerate(accounts, 1):
        num = acc["number"]
        name = state.get(num, {}).get("name") or USER_NAMES.get(num, "")
        name_text = f" - {name}" if name else ""
        lines.append(f"{i}. <code>{num}</code>{name_text}")
    bot.reply_to(message, "\n".join(lines))


@bot.message_handler(commands=['remove'])
@admin_only
def cmd_remove(message):
    accounts = load_accounts()
    if not accounts:
        bot.reply_to(message, "📭 لا توجد أرقام للحذف.")
        return
    kb = types.InlineKeyboardMarkup()
    for acc in accounts:
        kb.add(types.InlineKeyboardButton(
            f"🗑️ {acc['number']}",
            callback_data=f"del:{acc['number']}"
        ))
    bot.reply_to(message, "🗑️ <b>اختر الرقم للحذف:</b>", reply_markup=kb)


@bot.callback_query_handler(func=lambda c: c.data.startswith("del:"))
def handle_delete(call):
    if not is_admin(call.message.chat.id):
        bot.answer_callback_query(call.id, "⛔ غير مصرح")
        return
    number = call.data.split("del:", 1)[1]
    accounts = load_accounts()
    new_accounts = [a for a in accounts if a["number"] != number]
    if len(new_accounts) == len(accounts):
        bot.answer_callback_query(call.id, "❌ الرقم غير موجود")
        return
    save_accounts(new_accounts)
    TOKEN_CACHE.pop(number, None)
    USER_NAMES.pop(number, None)
    bot.answer_callback_query(call.id, "✅ تم الحذف")
    bot.edit_message_text(
        f"✅ <b>تم حذف الرقم:</b> <code>{number}</code>\n\n"
        f"📋 الأرقام المتبقية: {len(new_accounts)}",
        call.message.chat.id,
        call.message.message_id
    )


@bot.message_handler(commands=['balance'])
@admin_only
def cmd_balance(message):
    accounts = load_accounts()
    if not accounts:
        bot.reply_to(message, "📭 لا توجد أرقام. استخدم /add لإضافة رقم.")
        return
    kb = types.InlineKeyboardMarkup()
    for acc in accounts:
        kb.add(types.InlineKeyboardButton(
            f"💰 {acc['number']}",
            callback_data=f"bal:{acc['number']}"
        ))
    bot.reply_to(message, "💰 <b>اختر الرقم لعرض الرصيد:</b>", reply_markup=kb)


@bot.callback_query_handler(func=lambda c: c.data.startswith("bal:"))
def handle_balance(call):
    if not is_admin(call.message.chat.id):
        bot.answer_callback_query(call.id, "⛔ غير مصرح")
        return
    number = call.data.split("bal:", 1)[1]
    bot.answer_callback_query(call.id, "⏳ جاري جلب الرصيد...")

    accounts = load_accounts()
    account = next((a for a in accounts if a["number"] == number), None)
    if not account:
        bot.send_message(call.message.chat.id, "❌ الرقم غير موجود")
        return

    token, name, err = login_owner_cached(number, account["password"])
    if not token:
        bot.send_message(call.message.chat.id, f"❌ فشل تسجيل الدخول: {err}")
        return

    balance = get_real_balance(token, number)
    if not balance:
        bot.send_message(call.message.chat.id, "❌ فشل جلب الرصيد")
        return

    name_text = f"👤 <b>الاسم:</b> {name}\n" if name else ""
    text = (
        f"💰 <b>رصيد الخط</b>\n\n"
        f"{name_text}"
        f"📱 <b>الرقم:</b> <code>{number}</code>\n\n"
        f"💰 <b>الرصيد الفعلي:</b>\n"
        f"{format_balance(balance)}"
    )
    bot.send_message(call.message.chat.id, text)


@bot.message_handler(commands=['status'])
@admin_only
def cmd_status(message):
    accounts = load_accounts()
    state = load_state()
    status_icon = "🟢 شغال" if bot_running else "🔴 متوقف"

    scheduler = None
    for t in threading.enumerate():
        if t.name == "Scheduler":
            scheduler = t
            break
    thread_status = "✅ شغال" if scheduler and scheduler.is_alive() else "❌ مش شغال"

    lines = [
        "📊 <b>حالة البوت</b>\n",
        f"⚙️ الحالة: {status_icon}",
        f"🧵 الخيط الخلفي: {thread_status}",
        f"📱 عدد الأرقام: {len(accounts)}",
        f"⏱️ الفحص كل: <b>{CHECK_INTERVAL_MINUTES}</b> دقيقة",
        f"🔁 أقصى محاولات: {MAX_RETRIES}\n",
        "📋 <b>آخر فحص لكل رقم:</b>"
    ]

    if not accounts:
        lines.append("  📭 لا توجد أرقام")
    else:
        for acc in accounts:
            num = acc["number"]
            last = state.get(num, {}).get("last_check", "لم يُفحص بعد")
            if last != "لم يُفحص بعد":
                try:
                    last = datetime.fromisoformat(last).strftime("%Y-%m-%d %H:%M:%S")
                except Exception:
                    pass
            name = state.get(num, {}).get("name") or USER_NAMES.get(num, "")
            refunded_count = len(state.get(num, {}).get("refunded_ids", []))
            failed_count = len(state.get(num, {}).get("failed_attempts", {}))
            lines.append(f"  • <code>{num}</code>" + (f" - {name}" if name else ""))
            lines.append(f"     🕐 آخر فحص: {last}")
            lines.append(f"     ♻️ باقات مستردة: {refunded_count}")
            if failed_count:
                lines.append(f"     ❌ باقات فشلة: {failed_count}")

    bot.reply_to(message, "\n".join(lines))


@bot.message_handler(commands=['check'])
@admin_only
def cmd_check(message):
    bot.reply_to(message, "🔄 جاري الفحص الآن...")
    threading.Thread(target=run_cycle, daemon=True).start()


@bot.message_handler(commands=['interval'])
@admin_only
def cmd_interval(message):
    global CHECK_INTERVAL_MINUTES
    args = message.text.split()
    if len(args) < 2 or not args[1].isdigit():
        bot.reply_to(
            message,
            f"⏱️ <b>الفترة الحالية:</b> {CHECK_INTERVAL_MINUTES} دقيقة\n\n"
            f"للتغيير: <code>/interval 10</code>\n"
            f"المدى: 1 - 120 دقيقة"
        )
        return
    new_interval = int(args[1])
    if new_interval < 1 or new_interval > 120:
        bot.reply_to(message, "❌ الفترة لازم تكون بين 1 و 120 دقيقة")
        return
    CHECK_INTERVAL_MINUTES = new_interval
    bot.reply_to(
        message,
        f"✅ <b>تم تغيير الفترة لـ {new_interval} دقيقة</b>\n\n"
        f"⏱️ سيتم تطبيقها من الدورة القادمة",
        reply_markup=main_keyboard()
    )


@bot.message_handler(commands=['debug'])
@admin_only
def cmd_debug(message):
    scheduler = None
    for t in threading.enumerate():
        if t.name == "Scheduler":
            scheduler = t
            break

    accounts = load_accounts()

    text = (
        "🔍 <b>معلومات التشخيص</b>\n\n"
        f"⏱️ الفترة: {CHECK_INTERVAL_MINUTES} دقيقة\n"
        f"🟢 الحالة: {'شغال' if bot_running else 'متوقف'}\n"
        f"🧵 الخيط الخلفي: {'✅ شغال' if scheduler and scheduler.is_alive() else '❌ مش شغال'}\n"
        f"📱 عدد الأرقام: {len(accounts)}\n"
        f"🔑 توكنات مخزنة: {len(TOKEN_CACHE)}\n"
        f"👤 أسماء معروفة: {len(USER_NAMES)}\n"
        f"📨 Chat ID: <code>{ADMIN_CHAT_ID}</code>\n"
        f"🔁 أقصى محاولات: {MAX_RETRIES}\n"
    )
    bot.reply_to(message, text)


@bot.message_handler(commands=['stop'])
@admin_only
def cmd_stop(message):
    global bot_running
    bot_running = False
    bot.reply_to(
        message,
        "⏸️ <b>تم إيقاف الفحص التلقائي</b>\n\nاستخدم /resume للاستئناف",
        reply_markup=main_keyboard()
    )


@bot.message_handler(commands=['resume'])
@admin_only
def cmd_resume(message):
    global bot_running
    bot_running = True
    bot.reply_to(message, "▶️ <b>تم استئناف الفحص التلقائي</b>", reply_markup=main_keyboard())


@bot.message_handler(commands=['cancel'])
@admin_only
def cmd_cancel(message):
    waiting_for.pop(message.chat.id, None)
    bot.reply_to(message, "❌ تم إلغاء العملية", reply_markup=main_keyboard())


# ===== 11) استقبال النصوص =====
@bot.message_handler(func=lambda m: True)
@admin_only
def handle_text(message):
    chat_id = message.chat.id
    text = message.text.strip()

    if text == "➕ إضافة رقم":
        cmd_add(message)
        return
    if text == "📋 قائمة الأرقام":
        cmd_list(message)
        return
    if text == "📊 الحالة":
        cmd_status(message)
        return
    if text == "🔄 فحص فوري":
        cmd_check(message)
        return
    if text == "🗑️ حذف رقم":
        cmd_remove(message)
        return
    if text == "⏱️ الفترة":
        cmd_interval(message)
        return
    if text == "⏸️ إيقاف":
        cmd_stop(message)
        return
    if text == "▶️ استئناف":
        cmd_resume(message)
        return

    if chat_id in waiting_for:
        data = waiting_for[chat_id]

        if data["step"] == "number":
            if not text.isdigit() or len(text) < 10:
                bot.reply_to(message, "❌ الرقم غلط! لازم 10 أرقام على الأقل")
                return
            data["number"] = text
            data["step"] = "password"
            bot.reply_to(message, f"🔑 اكتب الباسورد للرقم <code>{text}</code>:")
            return

        if data["step"] == "password":
            password = text
            if not password:
                bot.reply_to(message, "❌ الباسورد مينفعش يكون فاضي!")
                return

            number = data["number"]
            accounts = load_accounts()

            if any(a["number"] == number for a in accounts):
                bot.reply_to(message, f"⚠️ الرقم <code>{number}</code> موجود بالفعل!")
                waiting_for.pop(chat_id, None)
                return

            # محاولة تسجيل الدخول لاستخراج الاسم
            token, name, err = login_owner_cached(number, password)
            if not token:
                bot.reply_to(
                    message,
                    f"❌ <b>فشل تسجيل الدخول!</b>\n\n"
                    f"📋 السبب: {err}\n\n"
                    f"تأكد من الرقم والباسورد وحاول تاني.",
                    reply_markup=main_keyboard()
                )
                waiting_for.pop(chat_id, None)
                return

            accounts.append({"number": number, "password": password})
            save_accounts(accounts)
            waiting_for.pop(chat_id, None)

            name_text = f"\n👤 الاسم: {name}" if name else ""
            bot.reply_to(
                message,
                f"✅ <b>تم إضافة الرقم بنجاح!</b>\n\n"
                f"📱 الرقم: <code>{number}</code>{name_text}\n"
                f"📋 إجمالي الأرقام: {len(accounts)}\n\n"
                f"⏱️ سيتم فحصه في الدورة القادمة",
                reply_markup=main_keyboard()
            )
            return

    bot.reply_to(message, "🤔 مش فاهم. استخدم الأزرار أو /start", reply_markup=main_keyboard())


# ===== 12) التشغيل =====
def main():
    print("=" * 55)
    print("♻️  بوت الماني باك التلقائي")
    print("=" * 55)

    try:
        me = bot.get_me()
        print(f"🤖 البوت: @{me.username}")
        print(f"📨 المشرف: {ADMIN_CHAT_ID}")
        print(f"⏱️  الفحص كل: {CHECK_INTERVAL_MINUTES} دقيقة")
    except Exception as e:
        print(f"❌ خطأ في التوكن: {e}")
        return

    scheduler_thread = threading.Thread(
        target=scheduler_loop,
        daemon=True,
        name="Scheduler"
    )
    scheduler_thread.start()
    print(f"🔄 الخيط الخلفي بدأ: {scheduler_thread.name}")
    print(f"⏱️  الفحص كل {CHECK_INTERVAL_MINUTES} دقيقة")
    print("=" * 55)

    try:
        accounts = load_accounts()
        bot.send_message(
            ADMIN_CHAT_ID,
            f"🚀 <b>تم تشغيل البوت!</b>\n\n"
            f"⏱️ الفحص كل <b>{CHECK_INTERVAL_MINUTES}</b> دقيقة\n"
            f"🔁 أقصى محاولات: {MAX_RETRIES}\n"
            f"📱 عدد الأرقام: {len(accounts)}\n\n"
            f"✅ الفحص التلقائي شغال في الخلفية",
            reply_markup=main_keyboard()
        )
    except Exception as e:
        print(f"⚠️ فشل إرسال رسالة البدء: {e}")

    print("✅ البوت جاهز - افتح تيليجرام وابعت /start\n")
    bot.infinity_polling(timeout=30, long_polling_timeout=30)


if __name__ == "__main__":
    main()
