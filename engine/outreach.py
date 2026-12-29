"""AI outreach message generation, safe WhatsApp helpers, and paced Gmail SMTP delivery.

Standard library only. Never writes API keys or App Passwords to disk or logs.
"""
import base64
from email.message import EmailMessage
import json
import mimetypes
import os
import random
import re
import shutil
import smtplib
import ssl
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    import browser, jobs
    from cdp import CDPError, Page
except ImportError:
    from . import browser, jobs
    from .cdp import CDPError, Page

EMAIL_RE = re.compile(r"^[^@\s<>\"';]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
HOSTNAME_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}$")
MAX_BATCH_SEND = 100
MAX_ATTACHMENTS = 5
MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024
MAX_TOTAL_ATTACHMENT_BYTES = 18 * 1024 * 1024
ALLOWED_IMAGE_MIMES = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}
AI_CHUNK_SIZE = 10

PROVIDERS = {
    "template": {"label": "قالب ذكي بدون مفتاح", "default_model": ""},
    "gemini": {"label": "Google Gemini", "default_model": "gemini-2.5-flash"},
    "openai": {"label": "OpenAI / متوافق", "default_model": "gpt-4o-mini"},
    "ollama": {"label": "Ollama (محلي مجاني)", "default_model": "llama3.2"},
}

LANG_NAMES = {
    "ar": "العربية الفصحى المهذبة والمختصرة",
    "dz": "الدارجة الجزائرية المهذبة والمحترفة",
    "fr": "الفرنسية المهذبة والمختصرة",
    "en": "الإنجليزية المهذبة والمختصرة",
}


def clean_header(value):
    """Strip CR/LF from header fields to prevent SMTP header injection."""
    return re.sub(r"[\r\n]+", " ", "" if value is None else str(value)).strip()


def is_valid_email(addr):
    """Return normalized email if syntactically valid and header-safe, else empty string."""
    s = clean_header(addr).lower()
    if not s or len(s) > 254 or not EMAIL_RE.match(s):
        return ""
    return s


def primary_email(raw_emails):
    """Pick the first valid, non-junk email from a comma-separated emails field."""
    for part in str(raw_emails or "").split(","):
        addr = is_valid_email(part)
        if addr and jobs.real_email(addr):
            return addr
    return ""


def prepare_leads(csv_bytes, sent_keys=None):
    """Parse stored job CSV into ranked lead dicts ready for AI Outreach preview."""
    sent = sent_keys or {}
    _, rows = jobs._lead_rows(csv_bytes)
    leads = []
    for i, r in enumerate(rows):
        email = primary_email(r.get("emails"))
        wa_url = jobs._whatsapp_url(r.get("phone"))
        email_rec = sent.get(("email", email)) if email else None
        wa_rec = sent.get(("whatsapp", wa_url.lower())) if wa_url else None
        leads.append({
            "index": i,
            "title": (r.get("title") or "").strip(),
            "category": (r.get("category") or "").strip(),
            "address": (r.get("address") or "").strip(),
            "phone": (r.get("phone") or "").strip(),
            "whatsapp_url": wa_url,
            "email": email,
            "website": (r.get("website") or "").strip(),
            "review_rating": (r.get("review_rating") or "").strip(),
            "review_count": (r.get("review_count") or "").strip(),
            "intent_score": (r.get("intent_score") or "").strip(),
            "cms": (r.get("cms") or "").strip(),
            "fb_pixel": (r.get("fb_pixel") or "").strip(),
            "google_ads_tag": (r.get("google_ads_tag") or "").strip(),
            "sent_email": (email_rec or {}).get("status") == "sent",
            "sent_whatsapp": (wa_rec or {}).get("status") == "sent",
            "opened_whatsapp": (wa_rec or {}).get("status") == "opened",
        })
    return leads


def _smart_hook(lead, language="ar"):
    """Return a concise observation tailored to the lead's website/ads/rating state."""
    has_site = bool(lead.get("website"))
    has_ads = lead.get("fb_pixel") == "yes" or lead.get("google_ads_tag") == "yes"
    rating = lead.get("review_rating")
    if language == "fr":
        if not has_site:
            return "nous avons remarqué que votre établissement n'a pas encore de site web sur Google Maps"
        if not has_ads and lead.get("intent_score") != "":
            return "nous avons remarqué votre belle présence sans campagnes publicitaires actives"
        return "nous avons apprécié votre excellente visibilité sur Google Maps"
    if language == "en":
        if not has_site:
            return "we noticed your business on Google Maps does not have a website listed yet"
        if not has_ads and lead.get("intent_score") != "":
            return "we saw your Google Maps profile and noticed growth potential with targeted ads"
        return f"we noticed your strong {rating or ''} Google Maps presence".strip()
    if language == "dz":
        if not has_site:
            return "شفنا النشاط تاعكم في Google Maps ولاحظنا بلي مازال ما عندكمش موقع إلكتروني"
        if not has_ads and lead.get("intent_score") != "":
            return "شفنا صفحتكم في خرائط جوجل ولاحظنا بلي تقدروا تجيبوا زبائن أكثر بالإعلانات الممولة"
        return "عجبتنا سمعتكم وتقييمكم الممتاز في خرائط جوجل"
    if not has_site:
        return "لاحظنا أثناء مراجعة نشاطكم على خرائط جوجل عدم وجود موقع إلكتروني مرتبط بالملف"
    if not has_ads and lead.get("intent_score") != "":
        return "لاحظنا تميز حضوركم على خرائط جوجل مع فرصة كبيرة لمضاعفة العملاء عبر الإعلانات"
    return "لفت انتباهنا تقييمكم وحضوركم الجيد على خرائط جوجل"


def render_template(offer, lead, template="", subject_template="", language="ar"):
    """Render a safe personalized (subject, body) without exposing str.format hazards."""
    name = lead.get("title") or ("فريق العمل" if language in ("ar", "dz") else "Team")
    category = lead.get("category") or ""
    address = lead.get("address") or ""
    rating = lead.get("review_rating") or ""
    website = lead.get("website") or ""
    hook = _smart_hook(lead, language)
    offer_line = (offer or "").strip()

    if not subject_template.strip():
        if language == "fr":
            subject_template = "Proposition pour {name}"
        elif language == "en":
            subject_template = "Quick idea for {name}"
        else:
            subject_template = "فكرة سريعة لنشاط {name}"

    if not template.strip():
        if language == "fr":
            template = (
                "Bonjour {name},\n\n"
                "En consultant votre fiche ({category}), {hook}.\n"
                "{offer}\n\n"
                "Seriez-vous disponible pour un court échange cette semaine ?"
            )
        elif language == "en":
            template = (
                "Hello {name} team,\n\n"
                "While looking at your {category} listing, {hook}.\n"
                "{offer}\n\n"
                "Would you be open to a brief 5-minute chat this week?"
            )
        elif language == "dz":
            template = (
                "السلام عليكم فريق {name}،\n\n"
                "{hook}.\n"
                "{offer}\n\n"
                "إذا مهتمين نبعثلكم تفاصيل أكثر أو نديروا مكالمة قصيرة هذا الأسبوع، مرحبا بكم."
            )
        else:
            template = (
                "السلام عليكم فريق {name}،\n\n"
                "{hook}.\n"
                "{offer}\n\n"
                "يسعدنا تواصلكم إذا كنتم ترغبون في الاطلاع على تفاصيل أكثر."
            )

    tokens = {
        "name": name,
        "category": category,
        "address": address,
        "rating": rating,
        "website": website,
        "phone": lead.get("phone") or "",
        "hook": hook,
    }
    def _sub_base(text):
        return re.sub(r"\{([a-z_]+)\}", lambda m: tokens.get(m.group(1), m.group(0)), text)

    tokens["offer"] = _sub_base(offer_line)

    def _sub(text):
        return re.sub(r"\{([a-z_]+)\}", lambda m: tokens.get(m.group(1), m.group(0)), text)

    subject = clean_header(_sub(subject_template))[:160]
    body = re.sub(r"\n{3,}", "\n\n", _sub(template)).strip()
    return subject, body


def _default_requester(url, headers, payload, timeout=45):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _validate_ai_url(url, allow_local_only=False):
    parsed = urllib.parse.urlparse((url or "").strip())
    host = (parsed.hostname or "").lower()
    is_local = host in ("127.0.0.1", "localhost", "::1")
    if allow_local_only:
        if parsed.scheme not in ("http", "https") or not is_local:
            raise ValueError("Ollama URL must target localhost or 127.0.0.1")
        return url.strip()
    if parsed.scheme == "https" and host:
        return url.strip()
    if parsed.scheme == "http" and is_local:
        return url.strip()
    raise ValueError("AI endpoint URL must use https:// (or http://localhost)")


def _extract_json_array(text):
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.S).strip()
    m = re.search(r"\[.*\]", cleaned, re.S)
    if not m:
        raise ValueError("AI response did not contain a JSON array")
    data = json.loads(m.group(0))
    if not isinstance(data, list):
        raise ValueError("AI response JSON was not a list")
    return data


def _build_ai_prompt(chunk, offer, template, language):
    lang_desc = LANG_NAMES.get(language, LANG_NAMES["ar"])
    compact_leads = [{
        "index": item["index"],
        "name": item["title"],
        "category": item["category"],
        "address": item["address"],
        "rating": item["review_rating"],
        "has_website": bool(item["website"]),
        "website": item["website"],
        "runs_ads": item["fb_pixel"] == "yes" or item["google_ads_tag"] == "yes",
    } for item in chunk]
    guide = (
        f"Write a short, respectful, natural personalized outreach message for each business below in {lang_desc}.\n"
        f"User's offer/goal: {offer.strip() or 'تقديم خدمة تسويق وتطوير حضور رقمي للشركات'}\n"
    )
    if (template or "").strip():
        guide += f"Reference style/template to adapt: {template.strip()}\n"
    guide += (
        "Rules:\n"
        "- Personalize each message based on the business name, category, whether it has a website, and whether it runs ads.\n"
        "- Keep body concise (3-5 lines max), ready for WhatsApp or Email, no placeholders like [Name].\n"
        "- Return ONLY a valid JSON array with objects: "
        '[{"index": <int>, "subject": "<short email subject>", "body": "<message text>"}].\n'
        f"Leads:\n{json.dumps(compact_leads, ensure_ascii=False)}"
    )
    return guide


def _call_ai_chunk(provider, chunk, offer, template, language, api_key, model, base_url, requester):
    prompt = _build_ai_prompt(chunk, offer, template, language)
    if provider == "gemini":
        key = (api_key or os.environ.get("GEMINI_API_KEY") or "").strip()
        if not key:
            raise ValueError("يرجى إدخال مفتاح Google Gemini API أولاً")
        mdl = re.sub(r"[^A-Za-z0-9._-]", "", (model or PROVIDERS["gemini"]["default_model"]).strip())
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{mdl}:generateContent"
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.6, "responseMimeType": "application/json"},
        }
        data = requester(url, {"x-goog-api-key": key}, payload)
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        return _extract_json_array(text)

    if provider == "openai":
        key = (api_key or os.environ.get("OPENAI_API_KEY") or "").strip()
        if not key:
            raise ValueError("يرجى إدخال مفتاح OpenAI API أولاً")
        url = _validate_ai_url(base_url or "https://api.openai.com/v1/chat/completions")
        mdl = (model or PROVIDERS["openai"]["default_model"]).strip()
        payload = {
            "model": mdl,
            "temperature": 0.6,
            "messages": [
                {"role": "system", "content": "You output only valid JSON arrays for personalized B2B outreach."},
                {"role": "user", "content": prompt},
            ],
        }
        data = requester(url, {"Authorization": f"Bearer {key}"}, payload)
        text = data["choices"][0]["message"]["content"]
        return _extract_json_array(text)

    if provider == "ollama":
        url = _validate_ai_url(base_url or "http://127.0.0.1:11434/api/chat", allow_local_only=True)
        mdl = (model or PROVIDERS["ollama"]["default_model"]).strip()
        payload = {
            "model": mdl,
            "stream": False,
            "messages": [{"role": "user", "content": prompt}],
        }
        data = requester(url, {}, payload)
        text = (data.get("message") or {}).get("content") or data.get("response") or ""
        return _extract_json_array(text)

    raise ValueError(f"unsupported provider: {provider}")


def generate_messages(leads, provider="template", offer="", template="", subject_template="",
                      language="ar", api_key="", model="", base_url="", requester=None):
    """Generate personalized (subject, body) drafts for the provided leads."""
    provider = (provider or "template").strip().lower()
    if provider not in PROVIDERS:
        raise ValueError(f"مزود غير مدعوم: {provider}")
    if not leads:
        return {"messages": [], "warnings": []}

    req_fn = requester or _default_requester
    by_idx = {}
    warnings = []

    if provider != "template":
        for start in range(0, len(leads), AI_CHUNK_SIZE):
            chunk = leads[start:start + AI_CHUNK_SIZE]
            try:
                generated = _call_ai_chunk(
                    provider, chunk, offer, template, language, api_key, model, base_url, req_fn
                )
                for row in generated:
                    if isinstance(row, dict) and "index" in row:
                        idx = int(row["index"])
                        subj = clean_header(row.get("subject"))[:160]
                        body = str(row.get("body") or "").strip()
                        if body:
                            by_idx[idx] = (subj, body)
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", "replace")[:200]
                raise ValueError(f"خطأ من مزود الذكاء الاصطناعي (HTTP {e.code}): {detail}") from e
            except urllib.error.URLError as e:
                raise ValueError(f"تعذر الاتصال بمزود الذكاء الاصطناعي: {e.reason}") from e
            except (KeyError, IndexError, TypeError, ValueError) as e:
                if "مفتاح" in str(e):
                    raise
                warnings.append(f"تم استخدام القالب الذكي لجزء من القائمة بسبب استجابة غير مكتملة: {e}")

    messages = []
    for lead in leads:
        idx = lead["index"]
        fb_subj, fb_body = render_template(offer, lead, template, subject_template, language)
        subj, body = by_idx.get(idx, (fb_subj, fb_body))
        if not subj:
            subj = fb_subj
        messages.append({"index": idx, "subject": subj, "body": body})
    return {"messages": messages, "warnings": warnings}


def prepare_attachments(raw_list):
    """Validate and decode up to 5 uploaded image attachments (data URLs or base64)."""
    if not raw_list:
        return []
    if not isinstance(raw_list, list):
        raise ValueError("قائمة الصور المرفقة غير صالحة")
    if len(raw_list) > MAX_ATTACHMENTS:
        raise ValueError(f"الحد الأقصى للصور المرفقة هو {MAX_ATTACHMENTS} صور")

    out = []
    total = 0
    for idx, item in enumerate(raw_list, 1):
        if not isinstance(item, dict):
            raise ValueError("بيانات الصورة المرفقة غير صالحة")
        data_str = str(item.get("data_b64") or item.get("data") or "").strip()
        if not data_str:
            continue
        mime = str(item.get("mime") or "").strip().lower()
        if mime and mime not in ALLOWED_IMAGE_MIMES:
            raise ValueError("يُسمح فقط بإرفاق صور بصيغة PNG أو JPG أو WEBP أو GIF")
        if data_str.startswith("data:"):
            head, _, b64 = data_str.partition(",")
            m = re.match(r"^data:([^;]+);base64$", head, re.I)
            if not m or not b64:
                raise ValueError("صيغة data URL للصورة غير صالحة")
            mime = m.group(1).strip().lower()
            data_str = b64
        if not mime:
            guess, _ = mimetypes.guess_type(str(item.get("name") or ""))
            mime = (guess or "").lower()
        if mime not in ALLOWED_IMAGE_MIMES:
            raise ValueError("يُسمح فقط بإرفاق صور بصيغة PNG أو JPG أو WEBP أو GIF")
        ext = ALLOWED_IMAGE_MIMES[mime]
        norm_mime = "image/jpeg" if mime == "image/jpg" else mime
        try:
            raw = base64.b64decode(data_str, validate=True)
        except Exception as e:
            raise ValueError("تعذر فك ترميز الصورة المرفقة") from e
        if not raw:
            raise ValueError("الصورة المرفقة فارغة")
        if len(raw) > MAX_ATTACHMENT_BYTES:
            raise ValueError("حجم كل صورة يجب ألا يتجاوز 8 ميجابايت")
        total += len(raw)
        if total > MAX_TOTAL_ATTACHMENT_BYTES:
            raise ValueError("الحجم الإجمالي للصور يجب ألا يتجاوز 18 ميجابايت")

        raw_name = os.path.basename(str(item.get("name") or f"image_{idx}.{ext}"))
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", raw_name).strip("._") or f"image_{idx}.{ext}"
        if "." not in safe_name:
            safe_name = f"{safe_name}.{ext}"
        out.append({"name": safe_name[:80], "mime": norm_mime, "ext": ext, "bytes": raw})
    return out


def send_gmail_message(sender_email, app_password, to_email, subject, body,
                       smtp_host="smtp.gmail.com", smtp_port=465, smtp_factory=None, attachments=None):
    """Send a single UTF-8 email (with optional image attachments) over SSL/STARTTLS SMTP."""
    sender = is_valid_email(sender_email)
    recipient = is_valid_email(to_email)
    if not sender:
        raise ValueError("البريد المرسل غير صالح")
    if not recipient:
        raise ValueError("بريد المستلم غير صالح")
    secret = re.sub(r"\s+", "", str(app_password or ""))
    if not secret:
        raise ValueError("يرجى إدخال كلمة مرور التطبيقات (App Password)")
    host = (smtp_host or "smtp.gmail.com").strip()
    if not HOSTNAME_RE.match(host):
        raise ValueError("عنوان خادم SMTP غير صالح")
    port = int(smtp_port or 465)

    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = recipient
    msg["Subject"] = clean_header(subject) or "رسالة تواصل"
    msg.set_content(str(body or "").strip(), subtype="plain", charset="utf-8")
    for att in attachments or []:
        _, subtype = att["mime"].split("/", 1)
        msg.add_attachment(att["bytes"], maintype="image", subtype=subtype, filename=att["name"])

    ctx = ssl.create_default_context()
    if smtp_factory is not None:
        with smtp_factory(host, port, ctx) as srv:
            srv.login(sender, secret)
            srv.send_message(msg)
        return
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=25, context=ctx) as srv:
            srv.login(sender, secret)
            srv.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=25) as srv:
            srv.ehlo()
            srv.starttls(context=ctx)
            srv.ehlo()
            srv.login(sender, secret)
            srv.send_message(msg)


class OutreachRunner:
    """Single-campaign background sender with pacing, daily cap, duplicate skip, and clean stop."""

    def __init__(self, log=print):
        self.log = log
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None
        self.state = self._empty_state()

    @staticmethod
    def _empty_state():
        return {
            "running": False,
            "total": 0,
            "done": 0,
            "sent": 0,
            "failed": 0,
            "skipped": 0,
            "current": "",
            "error": "",
            "items": [],
        }

    def status(self):
        with self.lock:
            return {
                **self.state,
                "items": [dict(it) for it in self.state["items"]],
            }

    def stop(self):
        self.stop_event.set()
        with self.lock:
            return bool(self.state["running"])

    def start(self, store, job_id, items, sender_email, app_password,
              delay_sec=15, max_count=25, skip_sent=True,
              smtp_host="smtp.gmail.com", smtp_port=465, smtp_factory=None, attachments=None):
        sender = is_valid_email(sender_email)
        if not sender:
            raise ValueError("يرجى إدخال بريد Gmail المرسل بشكل صحيح")
        secret = re.sub(r"\s+", "", str(app_password or ""))
        if not secret:
            raise ValueError("يرجى إدخال كلمة مرور التطبيقات (App Password)")
        if not isinstance(items, list) or not items:
            raise ValueError("لم يتم تحديد أي مستلمين للإرسال")
        atts = prepare_attachments(attachments)

        try:
            delay = max(0.0, min(float(delay_sec), 300.0))
        except (TypeError, ValueError) as e:
            raise ValueError("الفاصل الزمني غير صالح") from e
        try:
            cap = max(1, min(int(max_count), MAX_BATCH_SEND))
        except (TypeError, ValueError) as e:
            raise ValueError("الحد الأقصى للرسائل غير صالح") from e

        prepared = []
        for it in items[:cap]:
            if not isinstance(it, dict):
                continue
            rec = is_valid_email(it.get("email"))
            subj = clean_header(it.get("subject"))
            body = str(it.get("body") or "").strip()
            if not rec or (not body and not atts):
                continue
            prepared.append({
                "index": it.get("index", 0),
                "email": rec,
                "title": clean_header(it.get("title"))[:160] or rec,
                "subject": subj or "رسالة تواصل",
                "body": body,
            })
        if not prepared:
            raise ValueError("لا توجد رسائل صالحة ببريد إلكتروني ونص أو صورة مرفقة")

        with self.lock:
            if self.state["running"]:
                raise RuntimeError("توجد حملة إرسال قيد التشغيل حالياً")
            self.stop_event.clear()
            self.state = {
                "running": True,
                "total": len(prepared),
                "done": 0,
                "sent": 0,
                "failed": 0,
                "skipped": 0,
                "current": prepared[0]["title"],
                "error": "",
                "items": [],
            }
            self.thread = threading.Thread(
                target=self._run,
                args=(store, job_id, prepared, sender, secret, delay, bool(skip_sent),
                      smtp_host, smtp_port, smtp_factory, atts),
                daemon=True,
            )
            self.thread.start()
        return self.status()

    def _run(self, store, job_id, prepared, sender, secret, delay, skip_sent,
             smtp_host, smtp_port, smtp_factory, atts):
        history = store.outreach_history() if skip_sent else {}
        seen_batch = set()
        try:
            for pos, it in enumerate(prepared):
                if self.stop_event.is_set():
                    break
                rec = it["email"]
                with self.lock:
                    self.state["current"] = it["title"]

                already_sent = skip_sent and (history.get(("email", rec)) or {}).get("status") == "sent"
                if rec in seen_batch or already_sent:
                    reason = "بريد مكرر في القائمة" if rec in seen_batch else "تمت مراسلته مسبقاً"
                    with self.lock:
                        self.state["done"] += 1
                        self.state["skipped"] += 1
                        self.state["items"].append({
                            "index": it["index"], "recipient": rec, "title": it["title"],
                            "status": "skipped", "error": reason,
                        })
                    continue

                seen_batch.add(rec)
                try:
                    send_gmail_message(
                        sender, secret, rec, it["subject"], it["body"],
                        smtp_host=smtp_host, smtp_port=smtp_port, smtp_factory=smtp_factory,
                        attachments=atts,
                    )
                    store.log_outreach("email", rec, job_id, it["title"], "sent")
                    with self.lock:
                        self.state["done"] += 1
                        self.state["sent"] += 1
                        self.state["items"].append({
                            "index": it["index"], "recipient": rec, "title": it["title"],
                            "status": "sent", "error": "",
                        })
                except Exception as e:
                    err = clean_header(f"{type(e).__name__}: {e}")[:180]
                    with self.lock:
                        self.state["done"] += 1
                        self.state["failed"] += 1
                        self.state["error"] = err
                        self.state["items"].append({
                            "index": it["index"], "recipient": rec, "title": it["title"],
                            "status": "failed", "error": err,
                        })
                    if isinstance(e, smtplib.SMTPAuthenticationError):
                        with self.lock:
                            self.state["error"] = "فشل تسجيل الدخول في Gmail: تأكد من البريد وكلمة مرور التطبيقات (App Password)"
                        break

                if delay > 0 and pos + 1 < len(prepared) and not self.stop_event.is_set():
                    self.stop_event.wait(delay)
        finally:
            with self.lock:
                self.state["running"] = False
                self.state["current"] = ""

    def wait(self, timeout=5):
        t = self.thread
        if t and t.is_alive():
            t.join(timeout=timeout)

    def shutdown(self, wait=3):
        self.stop_event.set()
        self.wait(timeout=wait)


MAX_WA_BATCH = 50


def _wa_digits(item):
    """Extract numeric phone digits for web.whatsapp.com/send?phone=..."""
    wa = (item.get("whatsapp_url") or "").strip()
    if wa.startswith("https://wa.me/"):
        digits = re.sub(r"\D", "", wa.split("https://wa.me/", 1)[1].split("?", 1)[0])
        if 8 <= len(digits) <= 15:
            return digits
    url = jobs._whatsapp_url(item.get("phone") or "")
    if url.startswith("https://wa.me/"):
        return url.split("https://wa.me/", 1)[1]
    return ""


class WhatsAppAuthError(RuntimeError):
    pass


class WhatsAppRunner:
    """Persistent Chrome profile + paced WhatsApp Web automation with jitter, limits, and safe stop."""

    def __init__(self, log=print, profile=None, browser_factory=None):
        self.log = log
        self.profile = profile or os.path.join(browser.HOME, "wa-profile")
        self.browser_factory = browser_factory
        self.lock = threading.Lock()
        self.browser_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None
        self.browser = None
        self.page = None
        self.state = self._empty_state()

    @staticmethod
    def _empty_state():
        return {
            "running": False,
            "total": 0,
            "done": 0,
            "sent": 0,
            "failed": 0,
            "skipped": 0,
            "current": "",
            "error": "",
            "items": [],
        }

    def status(self):
        with self.lock:
            return {
                **self.state,
                "items": [dict(it) for it in self.state["items"]],
            }

    def _ensure_page(self, navigate_home=True):
        with self.browser_lock:
            alive = False
            if self.browser and self.page and not self.browser.cdp.closed:
                try:
                    self.page.eval("1")
                    alive = True
                except Exception:
                    alive = False
            if not alive:
                self._close_browser_locked()
                if self.browser_factory is not None:
                    self.browser = self.browser_factory(self.profile)
                else:
                    self.browser = browser.Browser(headless=False, visible=True, profile=self.profile, lang="ar")
                self.page = Page(self.browser.cdp, "https://web.whatsapp.com" if navigate_home else "about:blank")
            elif navigate_home:
                cur = ""
                try:
                    cur = self.page.url() or ""
                except Exception:
                    pass
                if "web.whatsapp.com" not in cur:
                    self.page.navigate("https://web.whatsapp.com")
            return self.page

    def _close_browser_locked(self):
        if self.page:
            try:
                self.page.close()
            except Exception:
                pass
            self.page = None
        if self.browser:
            try:
                self.browser.close()
            except Exception:
                pass
            self.browser = None

    def connect(self):
        """Open a visible WhatsApp Web Chrome window so the user can scan QR once."""
        page = self._ensure_page(navigate_home=True)
        return self._inspect_page(page)

    def _inspect_page(self, page):
        try:
            st = page.eval("""(() => {
                if (document.querySelector('#pane-side, [data-testid="chat-list"], div[aria-label*="Chat list"], div[aria-label*="قائمة الدردشات"]'))
                    return 'connected';
                if (document.querySelector('canvas[aria-label], div[data-ref] canvas, [data-testid="qrcode"]'))
                    return 'waiting_qr';
                return 'loading';
            })()""")
        except Exception as e:
            return {"open": True, "logged_in": False, "state": "error", "error": str(e)}
        if st == "connected":
            return {"open": True, "logged_in": True, "state": "connected", "error": ""}
        if st == "waiting_qr":
            return {"open": True, "logged_in": False, "state": "waiting_qr", "error": ""}
        return {"open": True, "logged_in": False, "state": "loading", "error": ""}

    def connection_status(self):
        with self.browser_lock:
            if not self.browser or not self.page or self.browser.cdp.closed:
                return {"open": False, "logged_in": False, "state": "disconnected", "error": ""}
            return self._inspect_page(self.page)

    def close_browser(self):
        with self.lock:
            if self.state["running"]:
                raise RuntimeError("أوقف حملة الإرسال أولاً قبل إغلاق نافذة واتساب")
        with self.browser_lock:
            self._close_browser_locked()

    def _send_via_cdp(self, page, digits, body, attachments=None):
        if attachments:
            self._send_media_via_cdp(page, digits, body, attachments)
            return

        url = f"https://web.whatsapp.com/send?phone={digits}&text={urllib.parse.quote(body)}"
        page.navigate(url, timeout=45)
        outcome = page.wait_for("""(() => {
            const btn = document.querySelector(
                'button[data-testid="compose-btn-send"], button[aria-label="Send"], button[aria-label="إرسال"], span[data-icon="send"], span[data-icon="wds-ic-send-filled"]'
            );
            if (btn) {
                const target = btn.closest('button') || btn;
                if (!target.disabled) return 'send_ready';
            }
            const pop = document.querySelector('[data-testid="popup-contents"], [role="dialog"]');
            if (pop) {
                const txt = (pop.innerText || '').toLowerCase();
                if (txt.includes('invalid') || txt.includes('not on whatsapp') || txt.includes('غير صالح') || txt.includes('غير مسجل'))
                    return 'invalid';
            }
            if (document.querySelector('canvas[aria-label], div[data-ref] canvas, [data-testid="qrcode"]'))
                return 'qr';
            return '';
        })()""", timeout=35, every=0.5)

        if outcome == "qr":
            raise WhatsAppAuthError("انتهت جلسة واتساب أو لم يتم مسح رمز QR بعد")
        if outcome == "invalid":
            try:
                page.eval("""(() => {
                    const ok = document.querySelector('[data-testid="popup-controls-ok"], [role="dialog"] button');
                    if (ok) ok.click();
                })()""")
            except Exception:
                pass
            raise ValueError("الرقم غير مسجل على واتساب")
        if outcome != "send_ready":
            raise RuntimeError("لم يظهر زر الإرسال في واتساب (انتهت المهلة)")

        clicked = page.eval("""(() => {
            const btn = document.querySelector(
                'button[data-testid="compose-btn-send"], button[aria-label="Send"], button[aria-label="إرسال"], span[data-icon="send"], span[data-icon="wds-ic-send-filled"]'
            );
            const target = btn ? (btn.closest('button') || btn) : null;
            if (!target) return false;
            target.click();
            return true;
        })()""")
        if not clicked:
            raise RuntimeError("تعذر الضغط على زر الإرسال")
        time.sleep(2.5)

    def _send_media_via_cdp(self, page, digits, body, attachments):
        url = f"https://web.whatsapp.com/send?phone={digits}"
        page.navigate(url, timeout=45)
        outcome = page.wait_for("""(() => {
            if (document.querySelector('footer div[contenteditable="true"], button[title="Attach"], button[aria-label="Attach"], button[aria-label="إرفاق"], span[data-icon="plus"], span[data-icon="plus-rounded"], span[data-icon="clip"]'))
                return 'chat_ready';
            const pop = document.querySelector('[data-testid="popup-contents"], [role="dialog"]');
            if (pop) {
                const txt = (pop.innerText || '').toLowerCase();
                if (txt.includes('invalid') || txt.includes('not on whatsapp') || txt.includes('غير صالح') || txt.includes('غير مسجل'))
                    return 'invalid';
            }
            if (document.querySelector('canvas[aria-label], div[data-ref] canvas, [data-testid="qrcode"]'))
                return 'qr';
            return '';
        })()""", timeout=35, every=0.5)

        if outcome == "qr":
            raise WhatsAppAuthError("انتهت جلسة واتساب أو لم يتم مسح رمز QR بعد")
        if outcome == "invalid":
            try:
                page.eval("""(() => {
                    const ok = document.querySelector('[data-testid="popup-controls-ok"], [role="dialog"] button');
                    if (ok) ok.click();
                })()""")
            except Exception:
                pass
            raise ValueError("الرقم غير مسجل على واتساب")
        if outcome != "chat_ready":
            raise RuntimeError("تعذر فتح محادثة واتساب لإرسال الصورة")

        tmp = tempfile.mkdtemp(prefix="wa-media-")
        try:
            paths = []
            for i, att in enumerate(attachments, 1):
                fp = os.path.join(tmp, f"{i}_{att['name']}")
                with open(fp, "wb") as f:
                    f.write(att["bytes"])
                paths.append(fp)

            has_input = page.eval("Boolean(document.querySelector('input[type=\"file\"][accept*=\"image\"]'))")
            if not has_input:
                page.eval("""(() => {
                    const attachBtn = document.querySelector(
                        'button[title="Attach"], button[aria-label="Attach"], button[aria-label="إرفاق"], span[data-icon="plus"], span[data-icon="plus-rounded"], span[data-icon="clip"]'
                    );
                    const target = attachBtn ? (attachBtn.closest('button') || attachBtn) : null;
                    if (target) target.click();
                })()""")
                page.wait_for("Boolean(document.querySelector('input[type=\"file\"][accept*=\"image\"], input[type=\"file\"]'))",
                              timeout=6, every=0.25)

            page.send("DOM.enable")
            res = page.send("Runtime.evaluate", {
                "expression": "document.querySelector('input[type=\"file\"][accept*=\"image\"]') || document.querySelector('input[type=\"file\"]')",
                "returnByValue": False,
            })
            obj_id = (res.get("result") or {}).get("objectId")
            if not obj_id:
                raise RuntimeError("تعذر العثور على حقل رفع الصور في WhatsApp Web")
            page.send("DOM.setFileInputFiles", {"files": paths, "objectId": obj_id})

            ready = page.wait_for("""(() => {
                const btn = document.querySelector(
                    'div[role="button"][aria-label="Send"], button[aria-label="Send"], button[aria-label="إرسال"], div[role="button"][aria-label="إرسال"], span[data-icon="send"], span[data-icon="wds-ic-send-filled"]'
                );
                if (btn && !btn.closest('footer')) return true;
                const all = document.querySelectorAll('span[data-icon="send"], span[data-icon="wds-ic-send-filled"]');
                return all.length > 0;
            })()""", timeout=20, every=0.4)
            if not ready:
                raise RuntimeError("لم تظهر معاينة الصورة في WhatsApp Web")

            if body:
                focused = page.eval("""(() => {
                    const el = document.querySelector('[data-testid="media-caption-input-container"] div[contenteditable="true"]')
                        || [...document.querySelectorAll('div[contenteditable="true"]')].find(x => !x.closest('footer'));
                    if (!el) return false;
                    el.focus();
                    return true;
                })()""")
                if focused:
                    page.send("Input.insertText", {"text": body})
                    time.sleep(0.4)

            sent = page.eval("""(() => {
                const candidates = [...document.querySelectorAll(
                    'div[role="button"][aria-label="Send"], button[aria-label="Send"], button[aria-label="إرسال"], div[role="button"][aria-label="إرسال"], span[data-icon="send"], span[data-icon="wds-ic-send-filled"]'
                )];
                const preferred = candidates.find(el => !el.closest('footer')) || candidates[0];
                const target = preferred ? (preferred.closest('button, [role="button"]') || preferred) : null;
                if (!target) return false;
                target.click();
                return true;
            })()""")
            if not sent:
                raise RuntimeError("تعذر الضغط على زر إرسال الصورة")
            time.sleep(3.5)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def stop(self):
        self.stop_event.set()
        with self.lock:
            return bool(self.state["running"])

    def start(self, store, job_id, items, delay_sec=45, max_count=20, skip_sent=True, sender_fn=None, attachments=None):
        if not isinstance(items, list) or not items:
            raise ValueError("لم يتم تحديد أي عملاء لإرسال رسائل واتساب")
        atts = prepare_attachments(attachments)
        try:
            delay = max(0.0, min(float(delay_sec), 600.0))
        except (TypeError, ValueError) as e:
            raise ValueError("الفاصل الزمني غير صالح") from e
        try:
            cap = max(1, min(int(max_count), MAX_WA_BATCH))
        except (TypeError, ValueError) as e:
            raise ValueError("الحد الأقصى للرسائل غير صالح") from e

        prepared = []
        for it in items[:cap]:
            if not isinstance(it, dict):
                continue
            digits = _wa_digits(it)
            body = str(it.get("body") or "").strip()
            if not digits or (not body and not atts):
                continue
            wa_url = f"https://wa.me/{digits}"
            prepared.append({
                "index": it.get("index", 0),
                "digits": digits,
                "wa_url": wa_url,
                "title": clean_header(it.get("title"))[:160] or wa_url,
                "body": body,
            })
        if not prepared:
            raise ValueError("لا توجد أرقام واتساب صالحة ونصوص أو صور جاهزة بين العملاء المحددين")

        with self.lock:
            if self.state["running"]:
                raise RuntimeError("توجد حملة إرسال واتساب قيد التشغيل حالياً")
            self.stop_event.clear()
            self.state = {
                "running": True,
                "total": len(prepared),
                "done": 0,
                "sent": 0,
                "failed": 0,
                "skipped": 0,
                "current": prepared[0]["title"],
                "error": "",
                "items": [],
            }
            self.thread = threading.Thread(
                target=self._run,
                args=(store, job_id, prepared, delay, bool(skip_sent), sender_fn, atts),
                daemon=True,
            )
            self.thread.start()
        return self.status()

    def _run(self, store, job_id, prepared, delay, skip_sent, sender_fn, atts):
        history = store.outreach_history() if skip_sent else {}
        seen_batch = set()
        page = None
        try:
            if sender_fn is None:
                page = self._ensure_page(navigate_home=True)
            for pos, it in enumerate(prepared):
                if self.stop_event.is_set():
                    break
                rec = it["wa_url"].lower()
                with self.lock:
                    self.state["current"] = it["title"]

                already_sent = skip_sent and (history.get(("whatsapp", rec)) or {}).get("status") == "sent"
                if rec in seen_batch or already_sent:
                    reason = "رقم مكرر في القائمة" if rec in seen_batch else "تمت مراسلته مسبقاً"
                    with self.lock:
                        self.state["done"] += 1
                        self.state["skipped"] += 1
                        self.state["items"].append({
                            "index": it["index"], "recipient": it["wa_url"], "title": it["title"],
                            "status": "skipped", "error": reason,
                        })
                    continue

                seen_batch.add(rec)
                try:
                    if sender_fn is not None:
                        sender_fn(it["digits"], it["body"], atts) if atts else sender_fn(it["digits"], it["body"])
                    else:
                        self._send_via_cdp(page, it["digits"], it["body"], attachments=atts)
                    store.log_outreach("whatsapp", rec, job_id, it["title"], "sent")
                    with self.lock:
                        self.state["done"] += 1
                        self.state["sent"] += 1
                        self.state["items"].append({
                            "index": it["index"], "recipient": it["wa_url"], "title": it["title"],
                            "status": "sent", "error": "",
                        })
                except WhatsAppAuthError as e:
                    err = clean_header(str(e))[:180]
                    with self.lock:
                        self.state["done"] += 1
                        self.state["failed"] += 1
                        self.state["error"] = err
                        self.state["items"].append({
                            "index": it["index"], "recipient": it["wa_url"], "title": it["title"],
                            "status": "failed", "error": err,
                        })
                    break
                except Exception as e:
                    err = clean_header(f"{e}")[:180]
                    with self.lock:
                        self.state["done"] += 1
                        self.state["failed"] += 1
                        self.state["error"] = err
                        self.state["items"].append({
                            "index": it["index"], "recipient": it["wa_url"], "title": it["title"],
                            "status": "failed", "error": err,
                        })

                if delay > 0 and pos + 1 < len(prepared) and not self.stop_event.is_set():
                    jitter = random.uniform(2.0, 12.0)
                    self.stop_event.wait(delay + jitter)
        except Exception as e:
            with self.lock:
                self.state["error"] = clean_header(str(e))[:180]
        finally:
            with self.lock:
                self.state["running"] = False
                self.state["current"] = ""

    def wait(self, timeout=5):
        t = self.thread
        if t and t.is_alive():
            t.join(timeout=timeout)

    def shutdown(self, wait=3):
        self.stop_event.set()
        self.wait(timeout=wait)
        with self.browser_lock:
            self._close_browser_locked()
