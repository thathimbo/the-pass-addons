#!/usr/bin/env python3
"""
notif_sort.py - sorts phone notifications for the receipt printer (Logan's marks,
2026-10-07 8:24 PM). Grok sorts; whole-word rules are the fallback whenever Grok is
slow, down, or not allowed to read an app. Stdlib only. Never prints the API key.

    notif_sort.py --b64 <base64 JSON>
      {"mode": "route",  "item": {...}}                      one arriving notification
      {"mode": "digest", "items": [...], "context": "hourly|break|test"}

Sections (slip headings):  people  -> FROM PEOPLE
                           dated   -> HAS A DATE
                           money   -> MONEY AND ACCOUNTS
                           counts  -> IN OTHER APPS      (one summary line per app: Signal,
                                                          Telegram, Scruff by Grok; health
                                                          portals and authenticators vague)
                           other   -> EVERYTHING ELSE    (one compact tally)
                           off     -> never on paper     (only "Syncing new mail")
A slip prints only when something lands in people/dated/money/counts; otherwise the
items stay queued and roll into the next slip.

Everything is written to the audit DB (audit.py): the item, the rules answer, the Grok
request/response, the final decision, and the slip.
"""
import base64, datetime, hashlib, json, os, re, sys, time, threading, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import audit  # noqa: E402

SECRETS = os.environ.get("NOTIF_SECRETS", "/config/secrets.yaml")
LEDGER = os.environ.get("PRINT_LEDGER_PATH", "/config/print_ledger.json")
XAI_URL = "https://api.x.ai/v1/chat/completions"
MODEL = os.environ.get("NOTIF_MODEL", "grok-4.20-0309-non-reasoning")
ROUTE_TIMEOUT = float(os.environ.get("NOTIF_ROUTE_TIMEOUT", "5"))
DIGEST_TIMEOUT = float(os.environ.get("NOTIF_DIGEST_TIMEOUT", "20"))
CHUNK = 30
QR_PER_ITEM = True          # one small QR per item in people / dated / money
REAL = ("people", "dated", "money", "counts")
HEAD = {"people": "FROM PEOPLE", "dated": "HAS A DATE", "money": "MONEY AND ACCOUNTS",
        "counts": "IN OTHER APPS", "other": "EVERYTHING ELSE"}
KIND_BANNER = {"person": "MESSAGE", "call": "MISSED CALL", "timing": "TIME-SENSITIVE",
               "alert": "ALERT"}

APP_NAMES = {
    "com.google.android.gm": "Gmail", "com.geeksville.mesh": "Meshtastic",
    "ai.x.grok.bot": "Grok Bot", "com.appspot.scruffapp": "Scruff",
    "dev.imranr.obtainium": "Obtainium", "com.facebook.katana": "Facebook",
    "com.openbubbles.messaging": "OpenBubbles", "com.target.ui": "Target",
    "com.dd.doordash": "DoorDash", "io.unorderly.structured": "Structured",
    "com.instagram.android": "Instagram", "com.amazon.mShop.android.shopping": "Amazon",
    "com.ubercab.eats": "Uber Eats", "com.thetileapp.tile": "Tile",
    "com.substack.app": "Substack", "com.android.chrome": "Chrome",
    "com.google.android.apps.maps": "Maps", "com.wayfair.wayfair": "Wayfair",
    "com.stockx.stockx": "StockX", "com.google.android.googlequicksearchbox": "Google",
    "com.paypal.android.p2pmobile": "PayPal", "com.instacart.client": "Instacart",
    "com.beeper.android": "Beeper", "com.google.android.apps.weather": "Weather",
    "com.google.android.apps.messaging": "Messages", "com.android.mms": "Messages",
    "com.whatsapp": "WhatsApp", "org.thoughtcrime.securesms": "Signal",
    "org.telegram.messenger": "Telegram", "com.facebook.orca": "Messenger",
    "com.google.android.dialer": "Phone", "com.google.android.apps.googlevoice": "Voice",
    "android": "Android", "email": "Email", "rss": "RSS",
}
# Apps that get one summary line per app in IN OTHER APPS instead of item lines.
# Their items are never sorted by Grok. SECRET and HEALTH apps are never sent to Grok at all:
# authenticators show only a count, health portals only "N new message(s)".
SECRET = ("authenticator", "authy", "aegis", "duosecurity", "freeotp", "otpauth", "bitwarden",
          "1password", "lastpass", "2fa")
HEALTH = ("mychart", "doximity", "followmyhealth", "healow", "labcorp", "questdiagnostics", "epic.haiku")
OPAQUE = ("signal", "securesms", "telegram", "scruff") + SECRET + HEALTH
MESSAGING = ("sms", "mms", "messaging", "mobilesms", "imessage", "openbubbles", "beeper",
             "whatsapp", "messenger", "orca", "googlevoice", "gvoice", "discord", "slack",
             "signal", "securesms", "telegram")
SOCIAL = ("katana", "instagram", "twitter", "threads", "tiktok", "linkedin", "nextdoor", "reddit",
          "zhiliaoapp", "snapchat", "bsky", "mastodon")
DM_WORDS = re.compile(r"\b(?:sent you a (?:message|photo|video)|messaged you|new message|replied to your message|missed message)\b", re.I)
CALLS = ("dialer", "incallui", "telecom", "facetime", "com.android.phone")


def wre(words):
    return re.compile(r"\b(?:%s)\b" % "|".join(words), re.I)


POLITICAL = wre([r"for (?:senate|congress|governor|mayor|state rep\w*)", r"senator", r"congress(?:man|woman)",
                 r"campaign", r"actblue", r"winred", r"chip in", r"humbly asking", r"donat(?:e|ion|ions)",
                 r"fundrais\w*", r"\w+ HQ", r"numbers update", r"end of quarter", r"matching gift",
                 r"dccc", r"dscc", r"nrcc", r"nrsc", r"ballot", r"\bPAC\b"])
NEWSLETTER = wre([r"newsletter", r"digest", r"daily", r"weekly", r"recap", r"substack", r"medium",
                  r"posted a note", r"unsubscribe", r"edition", r"briefing"])
NOISE = wre([r"\d+% off", r"sale", r"sales", r"deal", r"deals", r"flash", r"promo\w*", r"coupon",
             r"limited[- ]time", r"last day", r"final (?:day|hours)", r"ends tonight", r"hurry",
             r"reward\w*", r"points", r"cash ?back", r"you earned", r"buy one", r"bogo", r"free",
             r"shop", r"new arrivals?", r"pre-?order", r"wish ?list", r"for you", r"recommended",
             r"might like", r"don't miss", r"missing out", r"special offer", r"save \$?\d+",
             r"started following", r"liked your", r"friend suggestion", r"new follower",
             r"app outage", r"scheduled maintenance"])
MONEY = wre([r"payment", r"payments", r"paid", r"invoice", r"bill", r"billing", r"refund\w*",
             r"charged?", r"declined", r"receipt", r"overdue", r"past due", r"subscription",
             r"renewal", r"renews?", r"balance", r"deposit\w*", r"transaction", r"expense",
             r"autopay", r"statement", r"withdrawal", r"transfer", r"fraud", r"suspicious",
             r"unusual activity", r"new sign-?in", r"security alert", r"password"])
DATED = wre([r"appointment", r"reservation", r"rescheduled", r"cancell?ed", r"scheduled",
             r"due", r"deadline", r"expires?", r"expiring", r"rsvp", r"tonight", r"tomorrow",
             r"today at", r"check-?in", r"flight", r"boarding", r"delivery", r"delivered",
             r"arriving", r"pickup", r"court date", r"hearing", r"jury", r"renewal"])
TIMING = wre([r"out for delivery", r"arriving (?:today|soon|in|now)", r"your (?:driver|dasher|shopper)",
              r"driver is", r"dasher", r"on (?:its|the) way", r"heading your way", r"here i am",
              r"starts in", r"starting (?:soon|now)", r"begins (?:in|at)", r"time to leave",
              r"leave (?:now|in)", r"joining now", r"is waiting", r"waiting for you", r"meeting in",
              r"appointment (?:today|tomorrow)", r"wants to book", r"booking request", r"new booking",
              r"interested in booking", r"requested a booking", r"new inquiry", r"at your door"])
ALERT = wre([r"fraud", r"suspicious", r"unusual activity", r"verification code", r"security code",
             r"one[- ]time (?:pass)?code", r"passcode", r"2fa", r"your code is", r"login code",
             r"power outage", r"service (?:interruption|outage)", r"outage in your area",
             r"delivery (?:exception|failed|attempted|problem|issue|delayed)", r"unable to deliver",
             r"card (?:locked|blocked|frozen)", r"account (?:locked|suspended)"])
PHONE = re.compile(r"^\+?[\d\s().-]{7,}$")
SHORTCODE = re.compile(r"^(?:\+?1\s?)?\d{4,6}$")


def clean(s):
    s = "" if s is None or str(s) in ("None", "null") else str(s)
    s = (s.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
          .replace("\u2014", "-").replace("\u2013", "-").replace("\u2026", "..."))
    return re.sub(r"\s+", " ", re.sub(r"[^\x20-\x7E\n]", "", s)).strip()


APP_WORDS = (("mychart", "MyChart"), ("doximity", "Doximity"), ("followmyhealth", "FollowMyHealth"),
             ("healow", "healow"), ("labcorp", "Labcorp"), ("questdiagnostics", "Quest"),
             ("authenticator", "Authenticator"), ("authy", "Authy"), ("aegis", "Aegis"),
             ("duosecurity", "Duo"), ("bitwarden", "Bitwarden"), ("1password", "1Password"),
             ("lastpass", "LastPass"), ("scruff", "Scruff"), ("telegram", "Telegram"),
             ("securesms", "Signal"), ("signal", "Signal"), ("onebikeapp", "Bosch eBike"),
             ("twitter", "X"))


def app_name(app):
    a = (app or "").strip()
    if a in APP_NAMES:
        return APP_NAMES[a]
    for w, nm in APP_WORDS:
        if w in a.lower():
            return nm
    if a.startswith("beeper-"):
        return "Beeper"
    last = a.split(".")[-1] if "." in a else a
    return (last[:1].upper() + last[1:])[:16] or "App"


def ikey_of(it):
    raw = "|".join(str(it.get(k) or "") for k in ("received", "app", "title", "message"))
    return hashlib.sha1(raw.encode()).hexdigest()[:12]


def sender_kind(title):
    t = (title or "").strip()
    digits = re.sub(r"\D", "", t)
    if SHORTCODE.match(t.replace(" ", "")) or (t.startswith("+1") and 4 <= len(digits) - 1 <= 6):
        return "shortcode"
    if PHONE.match(t) and len(digits) >= 7:
        return "number"
    return "name"


def norm(it):
    it = dict(it or {})
    out = {"title": clean(it.get("title")), "message": clean(it.get("message"))[:300],
           "app": (it.get("app") or "").strip(), "source": clean(it.get("source")) or "phone",
           "channel": (it.get("channel") or "").strip(), "received": str(it.get("received") or "")}
    out["ikey"] = it.get("ikey") or ikey_of(it)
    a = out["app"].lower()
    out["app_name"] = app_name(out["app"])
    out["is_msg"] = any(m in a for m in MESSAGING)
    out["is_call"] = any(m in a for m in CALLS) or out["title"] == "Incoming call" \
        or "missed call" in (out["title"] + " " + out["message"]).lower()
    out["opaque"] = any(m in a for m in OPAQUE)
    out["secret"] = any(m in a for m in SECRET)
    out["health"] = any(m in a for m in HEALTH)
    out["is_email"] = a in ("com.google.android.gm", "email") or out["channel"] == "email" \
        or any(m in a for m in ("outlook", "superhuman", "proton", "fastmail", "mail"))
    out["skind"] = sender_kind(out["title"]) if (out["is_msg"] or out["is_call"]) else "name"
    out["known"] = (out["is_msg"] or out["is_call"]) and out["skind"] == "name"
    return out


# ------------------------------------------------------------------ group chat vs direct message
# Logan's mark (2026-10-09): direct messages print right away; group chats go to the hourly
# slip (IN OTHER APPS), unless one is addressed to him directly (then From people).
# Structure first, Grok as tiebreaker; when unsure it counts as a direct message.
G_AT = re.compile(r"^(?P<who>[^@:]{1,40}) @ (?P<grp>.{2,60})$")
G_IN = re.compile(r"^(?P<who>[^:]{1,40}) (?:in|to) (?P<grp>.{2,60})$")
G_COLON = re.compile(r"^(?P<grp>[^:]{2,60}): (?P<who>.{1,40})$")
G_MANY = re.compile(r"(?:\s&\s|,\s.+(?:\s&\s|\sand\s)|\b\d+ others?\b|\band \d+ more\b)", re.I)
G_PREFIX = re.compile(r"^(?P<who>[^:\n]{1,30}): \S")
NOT_SENDER = re.compile(r"^(?:re|fw|fwd|note|ps|p\.s|update|reminder|fyi|important|subject|attachment|"
                        r"photo|image|video|link|https?|warning|alert|code|tip)$", re.I)
G_WORDS = re.compile(r"\b(?:group|chat|crew|squad|team|club|fam|family|friends|conference|community|"
                     r"channel|members?|gang|crowd|thread)\b", re.I)
LOGAN = re.compile(r"(?:^|\W)@?logan\b|\blogan[,:]", re.I)
GROUP_SYS = """You judge one phone message notification for Logan. Reply with JSON only.
is_group: true when it comes from a group conversation (several people in one thread), false for a one-to-one direct message.
to_logan: true only when the message is addressed to Logan directly: it names him, @-mentions him, replies to something he said, or asks him personally. General chatter to the group is false.
If unsure whether it is a group, answer is_group false.
Output: {"is_group":false,"to_logan":false,"why":"max 8 words"}"""


def group_structure(n):
    """'group' (clear from the notification's shape), 'maybe', or 'dm'."""
    t, m = n["title"], n["message"]
    if G_AT.match(t) or G_MANY.search(t.split(": ")[0]):
        return "group", "title names a group or several people"
    mc = G_COLON.match(t)
    if mc:
        if G_MANY.search(mc.group("grp")) or any(x in n["app"].lower() for x in ("telegram", "whatsapp")):
            return "group", "title is group: sender"
        return "maybe", "title has a colon"
    if G_IN.match(t) and G_WORDS.search(G_IN.match(t).group("grp")):
        return "group", "title is sender in group"
    mp = G_PREFIX.match(m)
    if mp and not NOT_SENDER.match(mp.group("who").strip()) and mp.group("who").strip().lower() != t.lower():
        return "maybe", "message starts with a sender name"
    if G_IN.match(t) or G_WORDS.search(t):
        return "maybe", "title reads like a group name"
    return "dm", "one sender"


def grok_group(n, timeout, batch_id):
    body = {"model": MODEL, "temperature": 0, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": GROUP_SYS},
                         {"role": "user", "content": json.dumps({"app": n["app_name"], "title": n["title"][:100],
                                                                 "text": scrub(n["message"])[:240]}, ensure_ascii=False)}]}
    t0, out, err, text = time.time(), None, "", ""
    key = api_key()
    try:
        if not key:
            raise RuntimeError("no xai_api_key in secrets.yaml")
        req = urllib.request.Request(XAI_URL, data=json.dumps(body).encode(), method="POST",
                                     headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8", "replace")
        d = json.loads(json.loads(text)["choices"][0]["message"]["content"])
        out = {"is_group": d.get("is_group") is True, "to_logan": d.get("to_logan") is True,
               "why": clean(d.get("why"))[:80]}
    except Exception as e:
        err = (type(e).__name__ + ": " + str(e))[:300]
    finally:
        key = None
    audit.safe_log_many([{"table": "grok_calls", "row": {
        "batch": batch_id, "stage": "group", "n_items": 1, "ms": int((time.time() - t0) * 1000),
        "ok": 0 if out is None else 1, "error": err or None,
        "request": {"model": MODEL, "app": n["app_name"], "title": n["title"][:100]},
        "response": text[:5000] or None}}])
    return out


def group_check(n, timeout=None, batch_id=""):
    """Returns {"group", "to_logan", "by", "why"}. timeout=None: structure only, no Grok."""
    shape, why = group_structure(n)
    if shape == "dm":
        return {"group": False, "to_logan": False, "by": "structure", "why": why}
    g = grok_group(n, timeout, batch_id) if timeout else None
    named = bool(LOGAN.search(n["message"]))
    if g is None:
        if shape == "group":
            return {"group": True, "to_logan": named, "by": "structure",
                    "why": why + ("; names Logan" if named else "")}
        return {"group": False, "to_logan": False, "by": "default", "why": why + "; unsure, so direct"}
    is_group = shape == "group" or g["is_group"]
    return {"group": is_group, "to_logan": is_group and (g["to_logan"] or named),
            "by": "grok" if shape == "maybe" or g["to_logan"] else "structure",
            "why": why + "; grok: " + g["why"]}


def group_cached(ikeys):
    out = {}
    if not ikeys:
        return out
    try:
        c = audit.connect(ro=True)
        q = ("SELECT ikey, kind, print_now, by, why FROM decisions WHERE stage='group' AND ikey IN (%s) "
             "ORDER BY id" % ",".join("?" * len(ikeys)))
        for k, kd, p, by, w in c.execute(q, list(ikeys)):
            out[k] = {"group": kd in ("group", "group-to-logan"), "to_logan": kd == "group-to-logan",
                      "by": by, "why": w or ""}
        c.close()
    except Exception:
        pass
    return out


def group_row(n, g, batch):
    kind = "group-to-logan" if g["to_logan"] else "group" if g["group"] else "direct"
    return {"table": "decisions", "row": {"ikey": n["ikey"], "stage": "group", "by": g["by"],
            "section": "people" if (not g["group"] or g["to_logan"]) else "counts",
            "print_now": int(not g["group"] or g["to_logan"]), "kind": kind, "why": g["why"], "batch": batch}}


def is_chat(n):
    return n["is_msg"] and n["skind"] != "shortcode" and not (n["secret"] or n["health"])


# ------------------------------------------------------------------ rules (fallback)
def rules(n):
    t, m = n["title"], n["message"]
    hay = (t + " " + m)
    low = hay.lower()
    r = {"section": "other", "print_now": False, "kind": "none", "why": "", "candidate": False}
    if t.lower().startswith("syncing new mail"):
        return {**r, "section": "off", "why": "Gmail housekeeping"}
    if not t and not m and not n["opaque"]:
        return {**r, "why": "no readable text"}
    grp = n.get("grp")
    if grp and grp["group"] and is_chat(n):
        if grp["to_logan"]:
            return {**r, "section": "people", "print_now": True, "kind": "person",
                    "why": "group message addressed to Logan"}
        return {**r, "section": "counts", "why": "group chat"}
    if n["opaque"]:
        pn = n["is_msg"]  # Signal/Telegram direct message: prints right away
        return {**r, "section": "counts", "print_now": pn, "kind": "person" if pn else "none",
                "why": "direct message" if pn else "app is summarised, not sorted"}
    political, noise, news = bool(POLITICAL.search(hay)), bool(NOISE.search(hay)), bool(NEWSLETTER.search(hay))
    timing, alert = bool(TIMING.search(hay)), bool(ALERT.search(hay))
    r["candidate"] = n["is_msg"] or n["is_call"] or timing or alert
    if political:
        return {**r, "why": "political / fundraising"}
    if n["is_call"] and "missed" in low:
        pn = n["known"]
        return {**r, "section": "people", "print_now": pn, "kind": "call" if pn else "none",
                "why": "missed call" + ("" if pn else ", number not in contacts")}
    if n["is_call"]:
        return {**r, "section": "people", "why": "call"}
    if alert and not noise:
        sec = "money" if MONEY.search(hay) else "dated" if DATED.search(hay) else "money"
        return {**r, "section": sec, "print_now": True, "kind": "alert", "why": "alert words"}
    if n["is_msg"] and n["skind"] != "shortcode" and not noise and not news:
        return {**r, "section": "people", "print_now": True, "kind": "person",
                "why": "text from " + ("a contact" if n["known"] else "a number")}
    if timing and not noise:
        return {**r, "section": "dated", "print_now": True, "kind": "timing", "why": "has a clock"}
    if noise or news:
        return {**r, "why": "marketing / newsletter"}
    if MONEY.search(hay):
        return {**r, "section": "money", "why": "money words"}
    if DATED.search(hay):
        return {**r, "section": "dated", "why": "date words"}
    return {**r, "why": "no rule matched"}


# ------------------------------------------------------------------ Grok
SYSTEM = """You sort phone notifications for Logan's desk receipt printer. Reply with JSON only.
For each item choose one section and a print_now flag.

Sections:
- people: a real human writing to Logan personally: a text, a direct message, a call, or an email that is clearly a personal note to him. A phone number with no contact name still counts when the message reads like a person. NEVER people: companies, brands, stores, newsletters, bulk email signed by a person ("Richard at Quo", "Julia at Macro", writers, founders), politicians or campaigns (any mass email from a politician's name is political), marketing, automated alerts, social-media activity (friends' posts, stories, updates, likes, follows, friend suggestions), broadcast channels, chatbots and AI assistants.
- dated: a specific date or time in Logan's own life: his appointments, reservations, scheduled deliveries or orders, events he is part of, real deadlines on his accounts, things of his starting soon. NOT webinars or events being promoted, marketing countdowns ("ends tonight", "last day", "72hrs"), or automated feeds (earthquake reports, news, weather).
- money: Logan's own money and accounts: payments, failed payments, bills, charges, refunds, receipts, expenses, bank or card alerts, fraud, subscriptions, sign-in or security alerts. NOT promos, rewards, points, deals, card offers.
- other: everything else: newsletters, news, automated feeds (USGS earthquake reports, weather), marketing, sales, political or fundraising, social media, app status and update errors, chatbot conversations (Grok Bot, Sweep), Meshtastic mesh chatter, shopping promos, weather.

print_now is true only when the item should interrupt Logan right now:
- a text or DM from a real person (contact or not) -> kind "person"
- a missed call from a named contact -> kind "call"
- something with a clock on it within the next couple of hours: delivery arriving or driver here, an event starting now or soon, time to leave, a booking request -> kind "timing"
- an automated alert that needs to be known right now: fraud or suspicious activity, a verification or 2FA code, an outage affecting him, a delivery problem -> kind "alert". Short-code senders (5-6 digit numbers) are usually companies; judge them only on this rule.
Marketing urgency is never print_now. Political or fundraising is never print_now and never people. Otherwise kind "none".

Examples:
- email "Doug Jones": "Three things I'm asking of you" -> other (a politician's mass email)
- email "Richard at Quo": "I almost missed an expensive deadline" -> other (marketing story)
- Facebook "Scott Ragle": "Last week, my job fired me..." -> other (a friend's post, not a message)
- text from a 10-digit number: "Hey u. U still coming to atl for pride" -> people, print_now, person
- text from a 5-digit short code: "Your delivery is scheduled for tonight" -> dated, not print_now
- email "Microsoft": "Your subscription payment failed" -> money, not print_now

Input: a JSON list of items with i, app, channel (text, email, call, app), sender, sender_type (name, number, shortcode), text.
Output: {"items":[{"i":0,"section":"people|dated|money|other","print_now":false,"kind":"person|call|timing|alert|none","why":"max 8 words"}]}"""


def api_key():
    try:
        for line in open(SECRETS, encoding="utf-8"):
            if line.startswith("xai_api_key:"):
                return line.split(":", 1)[1].strip().strip("'\"")
    except OSError:
        pass
    return ""


def grok(batch, timeout, stage, batch_id):
    """batch: list of (i, norm). Returns ({i: decision}, error)."""
    payload = [{"i": i, "app": n["app_name"],
                "channel": "text" if n["is_msg"] else "call" if n["is_call"] else "email" if n["is_email"] else "app",
                "sender": n["title"][:80], "sender_type": n["skind"],
                "text": n["message"][:240]} for i, n in batch]
    body = {"model": MODEL, "temperature": 0, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": SYSTEM},
                         {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]}
    t0, out, err, text = time.time(), {}, "", ""
    key = api_key()
    try:
        if not key:
            raise RuntimeError("no xai_api_key in secrets.yaml")
        req = urllib.request.Request(XAI_URL, data=json.dumps(body).encode(), method="POST",
                                     headers={"Authorization": "Bearer " + key,
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8", "replace")
        content = json.loads(text)["choices"][0]["message"]["content"]
        for d in json.loads(content).get("items", []):
            try:
                i = int(d.get("i"))
            except (TypeError, ValueError):
                continue
            sec = str(d.get("section", "")).lower()
            if sec not in ("people", "dated", "money", "other"):
                continue
            kind = str(d.get("kind", "none")).lower()
            out[i] = {"section": sec, "print_now": bool(d.get("print_now")),
                      "kind": kind if kind in KIND_BANNER else "none", "why": clean(d.get("why"))[:80]}
        if len(out) < len(batch):
            err = "grok answered %d of %d" % (len(out), len(batch))
    except Exception as e:
        err = (type(e).__name__ + ": " + str(e))[:300]
    finally:
        key = None
    ms = int((time.time() - t0) * 1000)
    audit.safe_log_many([{"table": "grok_calls", "row": {
        "batch": batch_id, "stage": stage, "n_items": len(batch), "ms": ms, "ok": 0 if err and not out else 1,
        "error": err or None, "request": {"model": MODEL, "items": payload}, "response": text[:20000] or None}}])
    return out, err


def decide(n, rule, g):
    """Combine: Grok's answer, with hard rules on top. Returns final decision dict."""
    if rule["section"] in ("off", "counts"):
        return {**rule, "by": "rules"}
    if g is None:
        return {**rule, "by": "rules"}
    d = {**g, "by": "grok", "candidate": rule["candidate"]}
    if POLITICAL.search(n["title"] + " " + n["message"]) and d["section"] == "people":
        d.update(section="other", print_now=False, kind="none", why=(d["why"] + "; political").strip("; "))
    if d["section"] == "people" and n["is_email"] and n["skind"] == "name" and NEWSLETTER.search(n["title"] + " " + n["message"]):
        d.update(section="other", print_now=False, why=(d["why"] + "; newsletter").strip("; "))
    if d["section"] == "people" and any(x in n["app"].lower() for x in SOCIAL) \
            and not DM_WORDS.search(n["title"] + " " + n["message"]):
        d.update(section="other", print_now=False, why=(d["why"] + "; social post, not a message").strip("; "))
    if not d["print_now"]:
        d["kind"] = "none"
    elif d["kind"] == "none":
        d["kind"] = "person" if d["section"] == "people" else "timing"
    return d


def event_of(n, d, stage):
    return {"audit_id": n["ikey"], "stage": stage, "section": d["section"],
            "section_name": HEAD.get(d["section"], "off paper"), "print_now": bool(d["print_now"]),
            "kind": d["kind"], "by": d["by"], "sender": n["title"][:60], "app": n["app_name"],
            "title": (n["message"] or n["title"])[:60], "person": d["section"] == "people" or d["kind"] in ("person", "call"),
            "known": bool(n["known"]), "why": d.get("why", "")}


def item_row(n):
    return {"table": "items", "row": {"ikey": n["ikey"], "source": n["channel"] or "phone",
            "device": n["source"], "app": n["app"], "channel": n["channel"], "sender": n["title"],
            "title": n["title"], "body": n["message"], "received": n["received"]}}


def dec_row(n, d, stage, batch):
    return {"table": "decisions", "row": {"ikey": n["ikey"], "stage": stage, "by": d["by"],
            "section": d["section"], "print_now": int(bool(d["print_now"])), "kind": d["kind"],
            "why": d.get("why", ""), "batch": batch}}


# ------------------------------------------------------------------ route (one arriving item)
def route(item):
    n = norm(item)
    batch = "r-" + n["ikey"]
    grow = []
    if is_chat(n):
        try:
            n["grp"] = group_check(n, ROUTE_TIMEOUT, batch)
            grow = [group_row(n, n["grp"], batch)]
        except Exception as e:
            grow = [{"table": "events", "row": {"source": "notif_sort", "kind": "group_error",
                     "ref": n["ikey"], "error": str(e)[:200]}}]
    rule = rules(n)
    g, err = None, ""
    if rule["candidate"] and not n["opaque"] and rule["section"] not in ("off", "counts") \
            and not (n.get("grp") or {}).get("group"):
        res, err = grok([(0, n)], ROUTE_TIMEOUT, "route", batch)
        g = res.get(0)
    d = decide(n, rule, g)
    rows = [item_row(n), {"table": "decisions", "row": {"ikey": n["ikey"], "stage": "route-rules", "by": "rules",
            "section": rule["section"], "print_now": int(rule["print_now"]), "kind": rule["kind"],
            "why": rule["why"], "batch": batch}}] + grow
    if d["by"] == "grok":
        rows.append(dec_row(n, d, "route", batch))
    if err and rule["candidate"]:
        rows.append({"table": "events", "row": {"source": "notif_sort", "kind": "fallback",
                     "ref": n["ikey"], "error": err}})
    ack = ""
    if d["print_now"]:
        try:
            c = audit.connect()
            ack = audit.new_ack(c, "i-" + n["ikey"], "item", [n["ikey"]], n["title"] + ": " + n["message"][:60])
            c.close()
        except Exception as e:
            rows.append({"table": "events", "row": {"source": "notif_sort", "kind": "ack_error", "error": str(e)[:200]}})
    audit.safe_log_many(rows)
    return {"ok": True, "ikey": n["ikey"], "section": d["section"], "print_now": bool(d["print_now"]),
            "kind": d["kind"], "banner": KIND_BANNER.get(d["kind"], "NOTIFICATION"), "by": d["by"],
            "why": d.get("why", ""), "ack": ack, "title": n["title"] or n["app_name"], "message": n["message"],
            "event": event_of(n, d, "route"), "fallback": bool(err)}


# ------------------------------------------------------------------ IN OTHER APPS summaries
SUMMARY = """You write one short, neutral summary line per app for the "In other apps" part of Logan's desk receipt slip. Reply with JSON only.
For each app, say how many arrived, who they are from, and the gist, in at most 60 characters. Do not repeat the app name.
Examples: "3 from Josh, dinner plans" / "4 in Book Club, meeting time and snacks" / "2 photos and a message from alex_r" / "1 woof from DJ".
Rules: describe what arrived; never instruct or suggest anything (no "reply", "check", "see", "don't miss"), no questions, no exclamation marks, no emoji, no judgement. Never include codes, links, phone numbers, email addresses, or street addresses. Use sender and group names as given; a phone number becomes "a number". With no text, give the count and sender only.
Input: {"apps":[{"app":"Telegram","n":3,"items":[{"sender":"...","text":"..."}]}]}
Output: {"lines":[{"app":"Telegram","summary":"..."}]}"""
CODE_WORDS = re.compile(r"\b(?:code|codes|verification|verify|otp|passcode|pin|2fa|login|sign[- ]?in|one[- ]time)\b", re.I)
CODEISH = re.compile(r"\b(?=[A-Z0-9-]*\d)[A-Z0-9]{3,4}-?[A-Z0-9]{3,4}\b|\b\d{4,8}\b")
LONGNUM = re.compile(r"\+?\d[\d\s().-]{4,}\d")
LINK = re.compile(r"https?://\S+|www\.\S+|\S+@\S+\.\w+")
INSTRUCT = re.compile(r"^(?:reply|respond|check|see|open|read|review|call|text|confirm|remember|don'?t|do not|"
                      r"please|go|make sure|be sure|tap|click|join|answer|look)\b", re.I)


def scrub(s):
    s = LINK.sub("[link]", s or "")
    if CODE_WORDS.search(s):
        s = CODEISH.sub("[code]", s)
    return LONGNUM.sub("a number", s)


def plural(k, word):
    return "%d %s%s" % (k, word, "" if k == 1 else "s")


def vague_line(app, ns_):
    """Health portals and authenticators: count only, never content."""
    if any(x["health"] for x in ns_):
        msg = any("message" in (x["title"] + " " + x["message"]).lower() for x in ns_)
        return plural(len(ns_), "new message" if msg else "notification")
    return plural(len(ns_), "notification")


GENERIC_TITLE = re.compile(r"^(?:woof|new (?:message|photo|messages|photos)|message|messages|notification|"
                           r"scruff|signal|telegram|someone)\W*$", re.I)


def sender_label(n):
    t = n["title"]
    if not t or GENERIC_TITLE.match(t) or t == n["app_name"]:
        return ""
    if sender_kind(t) in ("number", "shortcode"):
        return "a number"
    return short(scrub(t), 28)


def rules_line(app, ns_):
    names = []
    for x in ns_:
        nm = sender_label(x)
        if nm and nm not in names:
            names.append(nm)
    line = str(len(ns_)) + (" from " + ", ".join(names[:2]) + (" +%d" % (len(names) - 2) if len(names) > 2 else "")
                            if names else (" notification" + ("" if len(ns_) == 1 else "s")))
    last = next((x["message"] for x in reversed(ns_) if x["message"]), "")
    if last:
        words = scrub(last).split()
        line += " - " + " ".join(words[:6]) + ("..." if len(words) > 6 else "")
    return line


def ok_summary(s):
    s = re.sub(r"\s*[!?]+", "", clean(s)).strip().rstrip(".")
    if not s or INSTRUCT.match(s):
        return ""
    s = scrub(s)
    return short(s, 70)


def summarize(groups, timeout, batch_id):
    """groups: {app_name: [norm,...]} for Grok-readable apps. Returns ({app: line}, error)."""
    payload = {"apps": [{"app": app, "n": len(ns_),
                         "items": [{"sender": sender_label(x) or "", "text": scrub(x["message"])[:160]}
                                   for x in ns_[-12:]]} for app, ns_ in groups.items()]}
    body = {"model": MODEL, "temperature": 0, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": SUMMARY},
                         {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]}
    t0, out, err, text = time.time(), {}, "", ""
    key = api_key()
    try:
        if not key:
            raise RuntimeError("no xai_api_key in secrets.yaml")
        req = urllib.request.Request(XAI_URL, data=json.dumps(body).encode(), method="POST",
                                     headers={"Authorization": "Bearer " + key,
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8", "replace")
        content = json.loads(text)["choices"][0]["message"]["content"]
        for d in json.loads(content).get("lines", []):
            app = str(d.get("app", ""))
            line = ok_summary(d.get("summary", ""))
            if app in groups and line:
                out[app] = line
        if len(out) < len(groups):
            err = "summary for %d of %d apps" % (len(out), len(groups))
    except Exception as e:
        err = (type(e).__name__ + ": " + str(e))[:300]
    finally:
        key = None
    audit.safe_log_many([{"table": "grok_calls", "row": {
        "batch": batch_id, "stage": "summary", "n_items": sum(len(v) for v in groups.values()),
        "ms": int((time.time() - t0) * 1000), "ok": 0 if err and not out else 1, "error": err or None,
        "request": {"model": MODEL, "apps": payload["apps"]}, "response": text[:20000] or None}}])
    return out, err


def app_lines(cnt, timeout, batch_id):
    """cnt: [norm] in IN OTHER APPS. Returns ([(app, line, by)], error)."""
    groups = {}
    for n in cnt:
        groups.setdefault(n["app_name"], []).append(n)
    readable = {a: v for a, v in groups.items() if not any(x["secret"] or x["health"] for x in v)}
    got, err = summarize(readable, timeout, batch_id) if readable else ({}, "")
    out = []
    for app, ns_ in groups.items():
        if app not in readable:
            out.append((app, vague_line(app, ns_), "vague"))
        elif app in got:
            out.append((app, got[app], "grok"))
        else:
            out.append((app, short(rules_line(app, ns_), 70), "rules"))
    return out, err


# ------------------------------------------------------------------ digest
def cached(ikeys):
    """Latest Grok decision already made for these items (route stage or an earlier digest)."""
    out = {}
    if not ikeys:
        return out
    try:
        c = audit.connect(ro=True)
        q = ("SELECT ikey, section, print_now, kind, why FROM decisions WHERE by='grok' AND ikey IN (%s) "
             "ORDER BY id" % ",".join("?" * len(ikeys)))
        for k, s, p, kd, w in c.execute(q, list(ikeys)):
            out[k] = {"section": s, "print_now": bool(p), "kind": kd or "none", "why": w or ""}
        c.close()
    except Exception:
        pass
    return out


def ledger_load():
    try:
        d = json.load(open(LEDGER))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def ledger_claim(keys):
    import tempfile
    d = ledger_load()
    now = int(time.time())
    for k in keys:
        d.setdefault(k, now)
    if len(d) > 5000:
        for k, _ in sorted(d.items(), key=lambda kv: kv[1])[: len(d) - 5000]:
            d.pop(k, None)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(LEDGER) or ".", suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(d, f)
    os.replace(tmp, LEDGER)


def lkey(n, sec):
    # People and counts are keyed per arrival (two "ok"s from one person both print);
    # everything else by sender + content, so a repeated email prints once.
    if sec in ("people", "counts"):
        return "n|%s|%s|%s|%s" % (n["app"], n["title"], n["message"], n["received"])
    return "n|%s|%s|%s" % (n["app"], n["title"], n["message"])


def short(s, k=64):
    if len(s) <= k:
        return s
    cut = s[:k]
    sp = cut.rfind(" ")
    return (cut[:sp] if sp > 24 else cut) + "..."


def fmt_time(iso, fmt="%-I:%M %p"):
    try:
        return datetime.datetime.fromisoformat(iso).astimezone().strftime(fmt)
    except Exception:
        return ""


def digest(items, context="hourly", label=""):
    test = context == "test"
    batch = ("t-" if test else "d-") + datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    ns = [norm(x) for x in (items or [])]
    gc = group_cached([n["ikey"] for n in ns if is_chat(n)])
    grows = []
    for n in ns:
        if is_chat(n):
            n["grp"] = gc.get(n["ikey"]) or group_check(n)
            if n["ikey"] not in gc:
                grows.append(group_row(n, n["grp"], batch))
    rules_by = {n["ikey"]: rules(n) for n in ns}
    have = cached([n["ikey"] for n in ns])
    need = [(i, n) for i, n in enumerate(ns)
            if n["ikey"] not in have and rules_by[n["ikey"]]["section"] not in ("off", "counts")]
    got, errs = {}, []
    chunks = [need[k:k + CHUNK] for k in range(0, len(need), CHUNK)]
    lock = threading.Lock()

    def run(ch):
        res, err = grok(ch, DIGEST_TIMEOUT, "digest", batch)
        with lock:
            got.update(res)
            if err:
                errs.append(err)
    threads = [threading.Thread(target=run, args=(ch,)) for ch in chunks]
    seen = {} if test else ledger_load()   # a TEST slip shows everything it is given
    cnt_ns = [n for n in ns if rules_by[n["ikey"]]["section"] == "counts" and lkey(n, "counts") not in seen]
    summ = {"lines": [], "err": ""}

    def run_summary():
        try:
            summ["lines"], summ["err"] = app_lines(cnt_ns, DIGEST_TIMEOUT, batch)
        except Exception as e:
            summ["err"] = "summary: " + str(e)[:200]
    if cnt_ns:
        threads.append(threading.Thread(target=run_summary))
    [t.start() for t in threads]
    [t.join(DIGEST_TIMEOUT + 3) for t in threads]

    rows, events, final = [item_row(n) for n in ns] + grows, [], []
    for i, n in enumerate(ns):
        rule = rules_by[n["ikey"]]
        g = got.get(i)
        if g is None and n["ikey"] in have:
            d = {**decide(n, rule, have[n["ikey"]]), "by": "cache"}
        else:
            d = decide(n, rule, g)
            if d["by"] == "grok" or rule["section"] in ("off", "counts") or i in dict(need):
                rows.append(dec_row(n, d, "digest", batch))
                events.append(event_of(n, d, "digest"))
        final.append((n, d))
    if errs:
        rows.append({"table": "events", "row": {"source": "notif_sort", "kind": "fallback", "ref": batch,
                     "error": "; ".join(errs)[:500]}})

    shown = [(n, d) for n, d in final if d["section"] != "off" and lkey(n, d["section"]) not in seen]
    real = [(n, d) for n, d in shown if d["section"] in REAL]
    consumed = [n["received"] for n in ns]
    if not real and not test:
        rows.append({"table": "prints", "row": {"slip": batch, "kind": context, "status": "skipped",
                     "ikeys": [n["ikey"] for n in ns], "text": "nothing in a real section; %d items roll" % len(ns)}})
        audit.safe_log_many(rows)
        return {"ok": True, "print": False, "consumed": [], "slip": batch, "events": events,
                "n": len(ns), "fallback": bool(errs)}

    blocks, ack_rows = [], []
    try:
        conn = audit.connect()
    except Exception:
        conn = None

    def new_code(scope, keys, lbl):
        if conn is None:
            return ""
        try:
            return audit.new_ack(conn, batch, scope, keys, lbl)
        except Exception:
            return ""

    def T(text, **kw):
        blocks.append({"t": "text", "text": text, **kw})

    since = min((n["received"] for n in ns if n["received"]), default="")
    head = ("TEST - " if (test or label) else "") + ("Since " + fmt_time(since) if since else "Slip")
    T(head, bold=True, height="double", align="center")
    lines_for_log = [head]
    for sec in ("people", "dated", "money"):
        rows_s = [(n, d) for n, d in shown if d["section"] == sec]
        if not rows_s:
            continue
        T(HEAD[sec], bold=True)
        lines_for_log.append(HEAD[sec])
        groups = {}
        for n, d in rows_s:
            groups.setdefault((n["title"], n["message"]), []).append((n, d))
        for (t, m), g in groups.items():
            n = g[0][0]
            line = "* " + (t or n["app_name"]) + (" x%d" % len(g) if len(g) > 1 else "")
            sub = short(m) if m and m != t else ""
            T(line + ("\n    " + sub if sub else ""))
            lines_for_log.append(line + (" / " + sub if sub else ""))
            if QR_PER_ITEM:
                code = new_code("item", [x[0]["ikey"] for x in g], (t or "") + ": " + m[:60])
                if code:
                    blocks.append({"t": "qr", "data": code, "size": 4})
    cnt = [n for n, d in shown if d["section"] == "counts"]
    if cnt:
        T(HEAD["counts"], bold=True)
        al = summ["lines"]
        if {a for a, _, _ in al} != {n["app_name"] for n in cnt}:   # summary missing or stale: rules
            al = []
            groups = {}
            for n in cnt:
                groups.setdefault(n["app_name"], []).append(n)
            for app, ns_ in groups.items():
                vague = any(x["secret"] or x["health"] for x in ns_)
                al.append((app, vague_line(app, ns_) if vague else short(rules_line(app, ns_), 70),
                           "vague" if vague else "rules"))
        txt = "\n".join("* %s: %s" % (a, l) for a, l, _ in al)
        T(txt)
        lines_for_log += [HEAD["counts"], txt]
        rows.append({"table": "events", "row": {"source": "notif_sort", "kind": "apps_summary", "ref": batch,
                     "data": {"lines": [{"app": a, "line": l, "by": b} for a, l, b in al],
                              "ikeys": [n["ikey"] for n in cnt]}, "error": summ["err"] or None}})
    oth = [(n, d) for n, d in shown if d["section"] == "other"]
    if oth:
        T(HEAD["other"], bold=True)
        by_app = {}
        for n, _ in oth:
            by_app.setdefault(n["app_name"], []).append(n)
        parts = []
        for app, ns_ in by_app.items():
            if app in ("Gmail", "Email"):
                names = {}
                for x in ns_:
                    nm = short(x["title"] or "?", 18)
                    names[nm] = names.get(nm, 0) + 1
                parts.append(app + ": " + ", ".join(k + (" x%d" % v if v > 1 else "") for k, v in names.items()))
            else:
                parts.append(app + (" x%d" % len(ns_) if len(ns_) > 1 else ""))
        txt = "; ".join(parts)
        T(txt)
        lines_for_log += [HEAD["other"], txt]
    slip_code = new_code("slip", [n["ikey"] for n, _ in shown], "slip " + batch)
    T("-" * 32 + "\n" + datetime.datetime.now().strftime("%a %-I:%M %p") + " - %d item%s" %
      (len(ns), "" if len(ns) == 1 else "s"))
    if slip_code:
        T("Scanning this marks the slip seen.")
        blocks.append({"t": "qr", "data": slip_code, "size": 5})
    if conn is not None:
        conn.close()
    if not test:
        try:
            ledger_claim([lkey(n, d["section"]) for n, d in shown])
        except Exception as e:
            rows.append({"table": "events", "row": {"source": "notif_sort", "kind": "ledger_error", "error": str(e)[:200]}})
    rows.append({"table": "prints", "row": {"slip": batch, "kind": context, "status": "rendered",
                 "ikeys": [n["ikey"] for n, _ in shown], "text": "\n".join(lines_for_log)}})
    audit.safe_log_many(rows)
    return {"ok": True, "print": True, "blocks": blocks, "consumed": [] if test else consumed,
            "slip": batch, "events": events, "n": len(ns), "fallback": bool(errs)}


def main():
    try:
        args = sys.argv[1:]
        q = json.loads(base64.b64decode(args[args.index("--b64") + 1]).decode("utf-8", "replace"))
        if q.get("mode") == "route":
            out = route(q.get("item") or {})
        else:
            out = digest(q.get("items") or [], q.get("context", "hourly"), q.get("label", ""))
    except Exception as e:
        out = {"ok": False, "error": (type(e).__name__ + ": " + str(e))[:300]}
    print(json.dumps(out, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())

