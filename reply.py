#!/usr/bin/env python3
"""Dubai Bazaar: Instagram kommentlariga avtomatik javob.

Oddiy postlar + reklama (target) postlaridagi yangi kommentlarni topadi va
shablon bilan javob beradi. Har bir kommentga faqat bir marta javob beriladi:
  1) Instagram'dan jonli o'qiladi - akkauntimiz allaqachon javob yozgan bo'lsa, o'tkazib yuboriladi;
  2) state/replied.json - javob berilgan kommentlar ro'yxati.

Sozlamalar (GitHub Secrets / Variables orqali):
  PAGE_TOKEN    - Facebook sahifa tokeni (kommentlar uchun, muddati tugamaydi)
  USER_TOKEN    - foydalanuvchi tokeni (reklama postlarini topish uchun, ~60 kun)
  DRY_RUN       - "1" bo'lsa hech narsa yubormaydi, faqat ko'rsatadi (standart: 1)
  TG_BOT_TOKEN, TG_CHAT_ID - (ixtiyoriy) menejerga Telegram xabar
"""
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

API = "https://graph.facebook.com/v21.0"
PAGE_TOKEN = os.environ.get("PAGE_TOKEN", "").strip()
USER_TOKEN = os.environ.get("USER_TOKEN", "").strip()
AD_ACCOUNTS = [a.strip() for a in os.environ.get("AD_ACCOUNTS", "").split(",") if a.strip()]
DRY_RUN = os.environ.get("DRY_RUN", "1").strip() != "0"
LOOKBACK_HOURS = float(os.environ.get("LOOKBACK_HOURS") or 48)
MAX_REPLIES = int(os.environ.get("MAX_REPLIES") or 40)
MEDIA_LIMIT = int(os.environ.get("MEDIA_LIMIT") or 30)
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()
PHONE = os.environ.get("PHONE") or "+998 33 009 8383"
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state", "replied.json")

NOW = datetime.now(timezone.utc)


# ---------------------------------------------------------------- Graph API
class ApiError(Exception):
    def __init__(self, status, body):
        self.status = status
        try:
            self.error = json.loads(body).get("error", {})
        except ValueError:
            self.error = {}
        super().__init__(f"HTTP {status}: {self.error.get('message') or body[:200]}")

    @property
    def code(self):
        return self.error.get("code")


def call(method, path, token, params=None):
    if path.startswith("http"):  # paging "next" havolasi - token ichida bor
        url, data = path, None
    else:
        params = dict(params or {})
        params["access_token"] = token
        url = f"{API}/{path}"
        data = None
        if method == "GET":
            url += "?" + urllib.parse.urlencode(params)
        else:
            data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(url, data=data, method=method)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            if e.code >= 500 and attempt < 2:
                time.sleep(3 * (attempt + 1))
                continue
            raise ApiError(e.code, body) from None
        except urllib.error.URLError:
            if attempt < 2:
                time.sleep(3 * (attempt + 1))
                continue
            raise


def get_all(path, token, params, max_pages=3):
    out, page = [], call("GET", path, token, params)
    for _ in range(max_pages):
        out.extend(page.get("data", []))
        nxt = page.get("paging", {}).get("next")
        if not nxt:
            break
        page = call("GET", nxt, token)
    return out


def parse_ts(ts):
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S%z")


# ---------------------------------------------------------------- Telegram
def telegram(text, reply_to=None):
    """Guruhga xabar yuboradi, Telegram message_id ni qaytaradi (yoki None)."""
    if not (TG_BOT_TOKEN and TG_CHAT_ID):
        return None
    try:
        params = {"chat_id": TG_CHAT_ID, "text": text[:4000]}
        if reply_to:
            params["reply_to_message_id"] = reply_to
            params["allow_sending_without_reply"] = "true"
        data = urllib.parse.urlencode(params).encode()
        with urllib.request.urlopen(f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage", data=data, timeout=20) as r:
            return json.loads(r.read().decode()).get("result", {}).get("message_id")
    except Exception as e:  # Telegram ishlamasa ham bot to'xtamasin
        print(f"Telegram xato: {e}")
        return None


REPLY_HINT = "↩️ Javob yozish uchun shu xabarga Reply (Ответить) qiling - bot uni Instagramga yuboradi."


def tg_comment(state, cid, links, text):
    """Komment haqida alohida xabar; menejer unga Reply qilsa, javob Instagramga ketadi."""
    msg_id = telegram(f"{text}\n\n{links}\n\n{REPLY_HINT}" if links else f"{text}\n\n{REPLY_HINT}")
    if msg_id:
        m = state.setdefault("tg_map", {})
        m[str(msg_id)] = cid
        if len(m) > 500:  # eng eski xabarlarni unutamiz
            for k in sorted(m, key=int)[:-500]:
                del m[k]


def process_tg_replies(state, page_token):
    """Menejer guruhda komment xabariga Reply qilsa - o'sha matnni Instagram kommentiga javob qilib yozadi."""
    if DRY_RUN or not (TG_BOT_TOKEN and TG_CHAT_ID):
        return
    params = {"timeout": 0}
    if state.get("tg_offset"):
        params["offset"] = state["tg_offset"]
    try:
        url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/getUpdates?" + urllib.parse.urlencode(params)
        with urllib.request.urlopen(url, timeout=20) as r:
            updates = json.loads(r.read().decode()).get("result", [])
    except Exception as e:
        print(f"Telegram javoblarini o'qib bo'lmadi: {e}")
        return
    tg_map = state.setdefault("tg_map", {})
    done = 0
    for upd in updates:
        state["tg_offset"] = upd["update_id"] + 1
        msg = upd.get("message") or {}
        if str((msg.get("chat") or {}).get("id")) != str(TG_CHAT_ID):
            continue
        cid = tg_map.get(str((msg.get("reply_to_message") or {}).get("message_id")))
        if not cid:
            continue
        text = (msg.get("text") or "").strip()
        if not text:
            telegram("⚠️ Faqat matnli javobni Instagramga yubora olaman (rasm/ovoz emas).", reply_to=msg.get("message_id"))
            continue
        who = (msg.get("from") or {}).get("first_name") or "menejer"
        try:
            call("POST", f"{cid}/replies", page_token, {"message": text})
        except Exception as e:
            print(f"{cid}: menejer javobi yuborilmadi: {e}")
            reason = (getattr(e, "error", None) or {}).get("message") or str(e)
            telegram(f"❌ Instagramga yuborilmadi: {reason}", reply_to=msg.get("message_id"))
            continue
        state["replied"].setdefault(cid, NOW.isoformat())
        done += 1
        print(f"Menejer ({who}) javobi Instagramga yuborildi: {cid}")
        telegram("✅ Instagramga yuborildi.", reply_to=msg.get("message_id"))
        time.sleep(1)
    if done:
        print(f"Telegramdan kelgan javoblar: {done}")


def find_tg_chat(state):
    """TG_CHAT_ID berilmagan bo'lsa, bot qo'shilgan guruhni o'zi topadi."""
    global TG_CHAT_ID
    if TG_CHAT_ID or not TG_BOT_TOKEN:
        return
    if state.get("tg_chat"):
        TG_CHAT_ID = state["tg_chat"]
        return
    try:
        url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/getUpdates"
        with urllib.request.urlopen(url, timeout=20) as r:
            updates = json.loads(r.read().decode()).get("result", [])
    except Exception as e:
        print(f"Telegram guruhni topib bo'lmadi: {e}")
        return
    for upd in reversed(updates):
        src = upd.get("message") or upd.get("channel_post") or upd.get("my_chat_member") or {}
        chat = src.get("chat") or {}
        if chat.get("type") in ("group", "supergroup", "channel"):
            TG_CHAT_ID = state["tg_chat"] = str(chat["id"])
            print(f"Telegram guruh topildi: {chat.get('title')}")
            telegram("✅ Dubai Bazaar Instagram bot ulandi. Yangi kommentlar va salbiy izohlar shu guruhga keladi.")
            return
    print("Telegram guruh topilmadi: botni guruhga (yoki kanalga admin qilib) qo'shib, /start yozing.")


# ---------------------------------------------------------------- matn tahlili
CYR = re.compile(r"[Ѐ-ӿ]")
LAT = re.compile(r"[A-Za-z]")
LETTER = re.compile(r"[^\W\d_]")
MENTION = re.compile(r"@[\w.]+")
INTEREST = re.compile(r"^[\s+?!.,\d]*[+?][\s+?!.,\d]*$")
UZ_CYR_LETTERS = re.compile(r"[ўқғҳЎҚҒҲ]")
UZ_CYR_WORDS = re.compile(r"(нарх|канча|кача|салом|ассалом|асалом|борми|бормы|керак|неча|сотасиз|сумм?|сўм|qancha)", re.I)
RU_WORDS = re.compile(r"(сколько|цена|цены|стоимост|здравствуй|привет|доставк|можно|почем|почём|интересу|хочу|нужн|размер|какая|какой|есть ли|где|магазин|наход|адрес|спасибо|пожалуйста|подскаж)", re.I)
GREETING = re.compile(r"(assalom|asalom|assalam|salom|ассалом|асалом|салом|салам|здравствуй|привет|добрый)", re.I)
NEGATIVE = re.compile(
    r"(aldad|aldov|aldash|yolg'?on|yolgon|firib|sifatsiz|yomon|pulimni|qaytaring|"
    r"алдад|алдаш|ёлғон|ёлгон|фириб|сифатсиз|ёмон|пулимни|"
    r"обман|мошен|развод|ужас|плох|некачеств|верните)",
    re.I,
)

HOT = re.compile(
    r"(narx|narh|qancha|necha|pul|so'?m\b|olaman|olmoqchi|sotib|kerak|buyurtma|zakaz|dostavka|yetkaz|manzil|qayerda|qayerdan|bormi|razmer|o'lcham|telefon|nomer|raqam|aloqa|"
    r"нарх|канча|неча|оламан|керак|буюртма|заказ|етказ|манзил|қаерда|қаердан|борми|ўлчам|"
    r"цен|сколько|стоим|куп|достав|адрес|где|есть ли|размер|номер|позвон)",
    re.I,
)
PHONE_RE = re.compile(r"(\+?998[\s-]?\d{2}|\b\d{2})[\s-]?\d{3}[\s-]?\d{2}[\s-]?\d{2}\b")


def lead_label(text):
    """Telegram uchun belgi: olmoqchi yoki oddiy."""
    t = text or ""
    if NEGATIVE.search(t):
        return "🙂 Oddiy"
    if PHONE_RE.search(t):
        return "🔥 OLMOQCHI - telefon qoldirdi, qo'ng'iroq qiling!"
    if INTEREST.match(MENTION.sub(" ", t)) or HOT.search(t):
        return "🔥 OLMOQCHI"
    return "🙂 Oddiy"

_PERMALINKS = {}


def ig_links(c, token):
    """Telegramda bosiladigan havolalar: mijoz profili va komment yozilgan post."""
    user = c.get("username") or ""
    lines = [f"👤 Profil: https://instagram.com/{user}"] if user else []
    mid = c.get("_mid")
    if mid and mid not in _PERMALINKS:
        try:
            _PERMALINKS[mid] = call("GET", mid, token, {"fields": "permalink"}).get("permalink")
        except Exception:
            _PERMALINKS[mid] = None
    if mid and _PERMALINKS.get(mid):
        lines.append(f"📍 Post (komment shu yerda): {_PERMALINKS[mid]}")
    return "\n".join(lines)

TEMPLATES = {
    "uz_lat": {
        "hello": "Assalomu alaykum! 😊",
        "hello_back": "Vaalaykum assalom! 😊",
        "bodies": [
            "Qiziqishingiz uchun rahmat! Narxi va to'liq ma'lumot uchun Direktga yozing yoki 📞 +998 33 009 83 83 ga qo'ng'iroq qiling.",
            "Bu mahsulot hozir sotuvda ✅ O'zbekiston bo'ylab yetkazib beramiz 🚚 Narxini bilish uchun Direktga \"narx\" deb yozing yoki 📞 +998 33 009 83 83 ga qo'ng'iroq qiling.",
            "Narx va o'lchamlarni Direktda aytib beramiz 📩 Telefon raqamingizni qoldiring yoki o'zingiz qo'ng'iroq qiling: 📞 +998 33 009 83 83",
        ],
    },
    "uz_cyr": {
        "hello": "Ассалому алайкум! 😊",
        "hello_back": "Ваалайкум ассалом! 😊",
        "bodies": [
            "Қизиқишингиз учун раҳмат! Нархи ва тўлиқ маълумот учун Директга ёзинг ёки 📞 +998 33 009 83 83 га қўнғироқ қилинг.",
            "Бу маҳсулот ҳозир сотувда ✅ Ўзбекистон бўйлаб етказиб берамиз 🚚 Нархини билиш учун Директга \"нархи\" деб ёзинг ёки 📞 +998 33 009 83 83 га қўнғироқ қилинг.",
            "Нарх ва ўлчамларни Директда айтиб берамиз 📩 Телефон рақамингизни қолдиринг ёки ўзингиз қўнғироқ қилинг: 📞 +998 33 009 83 83",
        ],
    },
    "ru": {
        "hello": "Здравствуйте! 😊",
        "hello_back": "Здравствуйте! 😊",
        "bodies": [
            "Спасибо за интерес! Цену и подробности напишем в Директе или звоните 📞 +998 33 009 83 83.",
            "Этот товар сейчас в продаже ✅ Доставка по всему Узбекистану 🚚 Чтобы узнать цену, напишите в Директ «цена» или звоните 📞 +998 33 009 83 83.",
            "Цены и размеры подскажем в Директе 📩 Оставьте номер телефона или звоните сами: 📞 +998 33 009 83 83",
        ],
    },
}


def classify(text):
    """('skip'|'flag'|'reply', til)"""
    clean = MENTION.sub(" ", text or "")
    if INTEREST.match(clean):
        return "reply", "uz_lat"  # "+" / "?" - reklamada "narxini yuboring" degani
    if not LETTER.search(clean):
        return "notify", None  # faqat emoji - javob yozmaymiz, lekin guruhga xabar beramiz
    if NEGATIVE.search(clean):
        return "flag", None  # shikoyat - menejer o'zi javob bersin
    cyr, lat = len(CYR.findall(clean)), len(LAT.findall(clean))
    if cyr > lat:
        if UZ_CYR_LETTERS.search(clean) or UZ_CYR_WORDS.search(clean):
            lang = "uz_cyr"
        elif RU_WORDS.search(clean):
            lang = "ru"
        else:
            lang = "uz_cyr"
    else:
        lang = "uz_lat"
    return "reply", lang


ADDRESS = re.compile(
    r"(manzil|qayerda|qayerdan|qatta|joylash|adres|do'?kon|dokon|mo'ljal|orientir|"
    r"манзил|қаерда|каерда|қаердан|жойлаш|дўкон|дукон|мўлжал|"
    r"адрес|где\b|магазин|ориентир|находит)",
    re.I,
)

ADDRESS_REPLY = {
    "uz_lat": "Do'konimiz manzili: Xalqaro Ark Buloq bozori, F3-18 📍 (Ipodrom va Solnechniy kanstovar bozori oralig'ida). O'zbekiston bo'ylab yetkazib berish ham bor 🚚 Batafsil ma'lumot: 📞 +998 33 009 83 83",
    "uz_cyr": "Дўконимиз манзили: Халқаро Арк Булоқ бозори, F3-18 📍 (Ипподром ва Солнечный канцтовар бозори оралиғида). Ўзбекистон бўйлаб етказиб бериш ҳам бор 🚚 Батафсил маълумот: 📞 +998 33 009 83 83",
    "ru": "Наш магазин: рынок «Халқаро Арк Булоқ», F3-18 📍 (между Ипподромом и рынком «Солнечный»). Есть доставка по всему Узбекистану 🚚 Подробности: 📞 +998 33 009 83 83",
}


# ---------------------------------------------------------------- narxlar
# NARX O'ZGARSA, FAQAT SHU JOYNI TAHRIRLANG. Tasdiqlangan: 2026-12-19.
# Mahsulot narxini umuman aytmaslik uchun uning qatorini o'chiring.
PRICES = {
    "tyubing": {
        "uz_lat": "Tyubing chegirma narxlari: 80 sm - 400 000, 90 sm - 500 000, 120 sm - 880 000 so'm 🛷 Qaysi o'lcham kerak?",
        "uz_cyr": "Тюбинг чегирма нархлари: 80 см - 400 000, 90 см - 500 000, 120 см - 880 000 сўм 🛷 Қайси ўлчам керак?",
        "ru": "Цены на тюбинг со скидкой: 80 см - 400 000, 90 см - 500 000, 120 см - 880 000 сум 🛷 Какой размер нужен?",
    },
    "koptok": {
        "uz_lat": "Quruq basseyn koptogi (75 mm): 1-sort 1 000 so'm, 2-sort 800 so'm. Bir qopda 500 ta 🔵 Nechta kerak?",
        "uz_cyr": "Қуруқ бассейн коптоги (75 мм): 1-сорт 1 000 сўм, 2-сорт 800 сўм. Бир қопда 500 та 🔵 Нечта керак?",
        "ru": "Шарики для сухого бассейна (75 мм): 1 сорт 1 000 сум, 2 сорт 800 сум. В мешке 500 шт 🔵 Сколько нужно?",
    },
    "lego": {
        "uz_lat": "Lego narxlari: 282 donalik to'plam 340 000 so'm, 36 donalik katta bloklar 690 000 so'm 🧱 Bolangiz necha yoshda?",
        "uz_cyr": "Лего нархлари: 282 доналик тўплам 340 000 сўм, 36 доналик катта блоклар 690 000 сўм 🧱 Болангиз неча ёшда?",
        "ru": "Цены на лего: набор 282 шт 340 000 сум, крупные блоки 36 шт 690 000 сум 🧱 Сколько лет ребёнку?",
    },
    "stul": {
        "uz_lat": "Stullar chegirma bilan: kichik 60 000, o'rta 75 000, katta 100 000 so'm 🪑 Nechta kerak?",
        "uz_cyr": "Стуллар чегирма билан: кичик 60 000, ўрта 75 000, катта 100 000 сўм 🪑 Нечта керак?",
        "ru": "Стульчики со скидкой: маленький 60 000, средний 75 000, большой 100 000 сум 🪑 Сколько нужно?",
    },
    "maydoncha": {
        "uz_lat": "Maydoncha narxi o'lchamiga bog'liq. Masalan, 490×200×310 sm li maydoncha chegirma bilan 19 900 000 so'm 🛝 Joyingiz necha metr?",
        "uz_cyr": "Майдонча нархи ўлчамига боғлиқ. Масалан, 490×200×310 см ли майдонча чегирма билан 19 900 000 сўм 🛝 Жойингиз неча метр?",
        "ru": "Цена площадки зависит от размера. Например, площадка 490×200×310 см со скидкой 19 900 000 сум 🛝 Какого размера ваше место?",
    },
}
PRICE_TAIL = {
    "uz_lat": "Buyurtma: Direkt yoki 📞 +998 33 009 83 83",
    "uz_cyr": "Буюртма: Директ ёки 📞 +998 33 009 83 83",
    "ru": "Заказ: Директ или 📞 +998 33 009 83 83",
}
PRODUCT_RE = {
    "tyubing": re.compile(r"(\bt(yu|iu|u)b\w*|vatrushk|тюб\w*|тубин\w*|ватрушк)", re.I),
    "koptok": re.compile(r"(\bk[oa]pto[kg]|копто[кг]|\bшарик)", re.I),
    "lego": re.compile(r"(\blego|\bлего)", re.I),
    "stul": re.compile(r"(\bstul|\bстул)", re.I),
    "maydoncha": re.compile(r"(maydoncha|o.?yingoh|playground|майдонча|ўйингоҳ|площадк)", re.I),
}
# Bu so'zlar bo'lsa, gap boshqa mahsulot haqida - narx aytmaymiz
OTHER_PRODUCT = re.compile(
    r"(batut|trampolin|gorka|sirpan|karusel|kachel|balans|labirint|manej|mashina|stol\b|gazon|tatami|piramida|basseyn qancha|"
    r"батут|трамплин|горка|сирпан|карусел|качел|баланс|лабиринт|манеж|машина|стол\b|газон|татами|пирамида)", re.I)
# Post matnida shular bo'lsa, post bo'yicha narx aytmaymiz (boshqa model yoki umumiy post)
POST_SKIP = {
    "tyubing": re.compile(r"(gorka|горка)", re.I),
    "koptok": re.compile(r"(labirint|manej|bomber|лабиринт|манеж)", re.I),
    "maydoncha": re.compile(r"(workout|turnik|trampolin|batut|byd|zavod|premium|soft ?play|skameyka|artikul|brend|batut)", re.I),
}
TEXT_SKIP = {
    "stul": re.compile(r"(luxury|pilsan|lift|hashamatli)", re.I),
    "lego": re.compile(r"(xxxl|study table|stol \+)", re.I),
}
WHOLESALE = re.compile(r"(optom|ulgurji|оптом|улгуржи)", re.I)
ASKS_PRICE = re.compile(
    r"(nar|nax|barx|nec|nech|neç|nich|nych|qan[c\s]|qanc|kanc|\bsum|\bso'?m|pul|sena|"
    r"нар|нах|неч|канч|канш|қанч|пул|сўм|сум|цен|сколько|стоит|стоим|бахо|баҳо)", re.I)
SIZE_ONLY = re.compile(r"^\s*(80|90|100|120)\s*(sm|cm|см)?\s*\??\s*$", re.I)

_CAPTIONS = {}


def post_caption(mid, token):
    """Post matni (hashtag va @akkauntlarsiz). O'qib bo'lmasa - bo'sh matn."""
    if not mid:
        return ""
    if mid not in _CAPTIONS:
        try:
            cap = call("GET", mid, token, {"fields": "caption"}).get("caption") or ""
        except Exception:
            cap = ""
        _CAPTIONS[mid] = re.sub(r"[#@]\S+", " ", cap)
    return _CAPTIONS[mid]


def find_product(text, caption):
    """Qaysi mahsulot so'ralyapti: avval komment matni, keyin post matni. Aniq bo'lmasa None."""
    clean = MENTION.sub(" ", text or "")
    if WHOLESALE.search(clean):
        return None
    in_text = [p for p, rx in PRODUCT_RE.items() if rx.search(clean)]
    if in_text:
        p = in_text[0]
        if len(in_text) > 1 or OTHER_PRODUCT.search(clean) or (p in TEXT_SKIP and TEXT_SKIP[p].search(caption)):
            return None
        return p
    if OTHER_PRODUCT.search(clean):
        return None
    if not (INTEREST.match(clean) or ASKS_PRICE.search(clean) or SIZE_ONLY.match(clean)):
        return None
    in_post = [p for p in POST_SKIP if PRODUCT_RE[p].search(caption)]
    if len(in_post) != 1 or POST_SKIP[in_post[0]].search(caption):
        return None
    return in_post[0]


def build_reply(comment_id, text, lang, caption=""):
    t = TEMPLATES[lang]
    hello = t["hello_back"] if GREETING.search(text or "") else t["hello"]
    product = find_product(text, caption)
    price = PRICES.get(product, {}).get(lang) if product else None
    if ADDRESS.search(text or ""):  # manzil so'ragan - manzilni aytamiz
        if price and ASKS_PRICE.search(text or ""):  # narxni ham so'ragan
            return f"{hello} {price} {ADDRESS_REPLY[lang]}"
        return f"{hello} {ADDRESS_REPLY[lang]}"
    if price:
        return f"{hello} {price} {PRICE_TAIL[lang]}"
    variant = int(hashlib.sha1(comment_id.encode()).hexdigest(), 16) % len(t["bodies"])
    return f"{hello} {t['bodies'][variant]}"


# ---------------------------------------------------------------- holat
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            s = json.load(f)
    except (FileNotFoundError, ValueError):
        s = {}
    s.setdefault("replied", {})
    s.setdefault("flagged", {})
    s.setdefault("alerts", {})
    return s


def save_state(s):
    keep_after = (NOW - timedelta(hours=LOOKBACK_HOURS) - timedelta(days=7)).isoformat()
    for key in ("replied", "flagged"):
        s[key] = {k: v for k, v in s[key].items() if v >= keep_after}
    # GitHub 60 kun faoliyatsiz qolsa jadvalni o'chiradi - har 20 kunda bir marta fayl yangilanadi
    hb = s.get("heartbeat")
    if not hb or hb < (NOW - timedelta(days=20)).isoformat():
        s["heartbeat"] = NOW.isoformat()
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=1, sort_keys=True)


def alert_once(state, key, text, hours=12):
    last = state["alerts"].get(key)
    if last and last > (NOW - timedelta(hours=hours)).isoformat():
        return
    state["alerts"][key] = NOW.isoformat()
    print(f"OGOHLANTIRISH: {text}")
    telegram(f"⚠️ Instagram bot: {text}")


# ---------------------------------------------------------------- asosiy
def main():
    if not PAGE_TOKEN and not USER_TOKEN:
        print("PAGE_TOKEN yoki USER_TOKEN secret qo'yilmagan.")
        return 1
    state = load_state()
    if not DRY_RUN:
        find_tg_chat(state)
    print(f"Rejim: {'SINOV (hech narsa yuborilmaydi)' if DRY_RUN else 'JONLI'}")

    # 1. Token va Instagram akkaunt
    page_token = PAGE_TOKEN
    if not page_token:
        pages = call("GET", "me/accounts", USER_TOKEN, {"fields": "id,access_token,instagram_business_account"})["data"]
        page = next((p for p in pages if p.get("instagram_business_account")), None)
        if not page:
            print("Instagram ulangan sahifa topilmadi.")
            return 1
        page_token = page["access_token"]
    try:
        me = call("GET", "me", page_token, {"fields": "id,name,instagram_business_account{id,username}"})
    except ApiError as e:
        alert_once(state, "page_token", f"sahifa tokeni ishlamayapti ({e}). Yangi token kerak.")
        if not DRY_RUN:
            save_state(state)
        return 1
    ig = me.get("instagram_business_account") or {}
    ig_id, ig_user = ig.get("id"), (ig.get("username") or "").lower()
    if not ig_id:
        print("Sahifaga Instagram akkaunt ulanmagan.")
        return 1
    print(f"Akkaunt: @{ig_user}")

    # 1b. Menejerlarning Telegramdagi javoblari -> Instagram
    if not DRY_RUN and TG_BOT_TOKEN and TG_CHAT_ID:
        process_tg_replies(state, page_token)
        save_state(state)  # keyin xato bo'lsa ham bir javob ikki marta ketmasin

    # 2. Postlar: oddiy + reklama
    media, post_counts = {}, {}
    for m in get_all(f"{ig_id}/media", page_token, {"fields": "id,comments_count", "limit": MEDIA_LIMIT}, max_pages=1):
        post_counts[m["id"]] = m.get("comments_count")
        if m.get("comments_count"):
            media[m["id"]] = "post"
    if USER_TOKEN:
        try:
            accounts = AD_ACCOUNTS or [a["id"] for a in get_all("me/adaccounts", USER_TOKEN, {"fields": "id", "limit": 50})]
            for act in accounts:
                ads = get_all(
                    f"{act}/ads", USER_TOKEN,
                    {"fields": "creative{effective_instagram_media_id}",
                     "effective_status": json.dumps(["ACTIVE"]), "limit": 100},
                    max_pages=5,
                )
                for ad in ads:
                    mid = (ad.get("creative") or {}).get("effective_instagram_media_id")
                    if mid:
                        media.setdefault(mid, "reklama")
        except ApiError as e:
            if e.code == 190:
                alert_once(state, "user_token", "reklama tokeni (USER_TOKEN) muddati tugagan - reklama kommentlari ko'rilmayapti. Yangi token kerak.")
            else:
                print(f"Reklamalarni o'qishda xato: {e}")
    print(f"Tekshiriladigan postlar: {len(media)} (reklama: {sum(1 for v in media.values() if v == 'reklama')})")

    # 2b. Komment soni o'zgarmagan postlarni qayta o'qimaymiz (API limitini tejash)
    counts = dict(post_counts)
    for mid in media:
        if mid in counts:
            continue
        try:
            counts[mid] = call("GET", mid, page_token, {"fields": "comments_count"}).get("comments_count")
        except ApiError as e:
            print(f"{mid}: komment sonini o'qib bo'lmadi: {e}")
    if state.get("ver") != 2:  # "+" kommentlar endi javob oladi - barcha postlarni bir marta qayta o'qiymiz
        state["counts"] = {}
        if not DRY_RUN:
            state["ver"] = 2
    old_counts = state.get("counts", {})
    changed = [m for m in media if counts.get(m) is None or old_counts.get(m) != counts.get(m)]
    print(f"Yangi komment bo'lishi mumkin bo'lgan postlar: {len(changed)}")
    done_media = {m for m in media if m not in changed}

    # 3. Javobsiz kommentlarni yig'ish
    cutoff = NOW - timedelta(hours=LOOKBACK_HOURS)
    todo, flagged, notify = [], [], []
    seen = set()  # reklama va oddiy post bir xil kommentlarni qaytaradi - har biriga bir marta
    for mid in changed:
        source = media[mid]
        try:
            comments = get_all(
                f"{mid}/comments", page_token,
                {"fields": "id,text,username,timestamp,hidden,replies.limit(50){username}", "limit": 50},
                max_pages=4,
            )
        except ApiError as e:
            print(f"{source} {mid}: kommentlarni o'qib bo'lmadi: {e}")
            continue
        done_media.add(mid)
        for c in comments:
            cid = c["id"]
            if cid in seen:
                continue
            seen.add(cid)
            c["_mid"] = mid
            if cid in state["replied"] or cid in state["flagged"]:
                continue
            if (c.get("username") or "").lower() == ig_user or c.get("hidden"):
                continue
            ts = parse_ts(c["timestamp"])
            if ts < cutoff:
                continue
            replies = (c.get("replies") or {}).get("data", [])
            if any((r.get("username") or "").lower() == ig_user for r in replies):
                state["replied"][cid] = ts.isoformat()  # allaqachon javob berilgan
                continue
            action, lang = classify(c.get("text"))
            if action == "reply":
                todo.append((ts, cid, c, lang, source, mid))
            elif action == "flag":
                flagged.append((ts, cid, c, source))
            elif action == "notify":
                notify.append((ts, cid, c, source))

    # 4. Javob yozish
    todo.sort(key=lambda x: x[0])
    sent = []
    for ts, cid, c, lang, source, _mid in todo[:MAX_REPLIES]:
        message = build_reply(cid, c.get("text"), lang, post_caption(_mid, page_token))
        if DRY_RUN:
            print(f"[SINOV] {source} {cid} ({lang}) @{c.get('username')}: {(c.get('text') or '')[:80]!r}\n        -> {message}")
            continue
        try:
            call("POST", f"{cid}/replies", page_token, {"message": message})
        except ApiError as e:
            print(f"{cid}: javob yuborilmadi: {e}")
            if e.code in (4, 17, 32, 613) or e.status == 429:
                print("Limitga yetdik, keyingi safar davom etamiz.")
                break
            continue
        state["replied"][cid] = ts.isoformat()
        sent.append((cid, c, source, message))
        print(f"Javob berildi: {source} {cid} ({lang})")
        time.sleep(2)
    if len(todo) > MAX_REPLIES:
        print(f"Yana {len(todo) - MAX_REPLIES} ta komment keyingi safarga qoldi.")
    # javob berilmay qolgan kommentli postlar keyingi safar qayta o'qiladi
    pending = {t[5] for t in todo if t[1] not in state["replied"]}
    if not DRY_RUN:
        state["counts"] = {m: counts[m] for m in done_media if m not in pending and counts.get(m) is not None}

    # 5. Shikoyatlar - menejerga
    for ts, cid, c, source in flagged:
        if DRY_RUN:
            print(f"[SINOV] SHIKOYAT ({source}) @{c.get('username')}: {(c.get('text') or '')[:80]!r}")
            continue
        state["flagged"][cid] = ts.isoformat()
        tg_comment(state, cid, ig_links(c, page_token), f"🙂 Oddiy ({source}) {c.get('username')}:\n{c.get('text')}\n\n❗ Salbiy komment - bot javob bermadi, o'zingiz javob bering.")

    for ts, cid, c, source in notify[:15]:
        if DRY_RUN:
            print(f"[SINOV] EMOJI ({source}) @{c.get('username')}: {(c.get('text') or '')[:80]!r}")
            continue
        state["replied"][cid] = ts.isoformat()  # bir marta xabar beramiz
        tg_comment(state, cid, ig_links(c, page_token), f"{lead_label(c.get('text'))} ({source}) {c.get('username')}:\n{c.get('text')}\n\nBot javob bermadi (faqat emoji).")

    for cid, c, src, message in sent[:15]:
        tg_comment(state, cid, ig_links(c, page_token), f"{lead_label(c.get('text'))} ({src}) {c.get('username')}:\n{(c.get('text') or '')[:500]}\n\n🤖 Bot javobi: {message}")
    if len(sent) > 15:
        lines = [f"• @{c.get('username')} ({src}): {(c.get('text') or '')[:100]}" for _cid, c, src, _m in sent[15:]]
        telegram(f"💬 Yana {len(sent) - 15} ta kommentga javob berildi:\n" + "\n".join(lines))
    print(f"Natija: javob {len(sent) if not DRY_RUN else 0}, sinovda ko'rsatildi {len(todo[:MAX_REPLIES]) if DRY_RUN else 0}, shikoyat {len(flagged)}")

    if not DRY_RUN:
        save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
