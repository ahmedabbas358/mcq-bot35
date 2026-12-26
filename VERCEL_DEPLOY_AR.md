# دليل نشر وتشغيل MCQ Bot 35 v3.0 على Vercel لمدة 24 ساعة (Webhook)

يعمل البوت في الإصدار **v4.1** بمعمارية **FastAPI Serverless Webhook** مصممة خصيصاً لـ **Vercel Fluid Compute** لتعمل 24/7 بدون انقطاع أو نوم (No Cold Polling Loops).

> **تنبيه هام جداً لحفظ إعدادات المستخدمين وإحصائيات الإدارة بشكل دائم:**
> بدون قاعدة بيانات سحابية، يعمل Vercel على ملف SQLite مؤقت داخل `/tmp` تُمسح بياناته عند إعادة تشغيل الحاوية أو تبدّل الـ Instance.
> **الربط بـ 3 نقرات مجاناً عبر Neon Postgres (دقيقة واحدة):**
> 1. افتح المشروع في Vercel → تبويب **Storage** → **Create Database** → اختر **Neon** (خطة مجانية).
> 2. اضغط **Connect** لربطه بهذا المشروع (سيضيف `DATABASE_URL` / `POSTGRES_URL` تلقائياً — والبوت يكتشفهما ديناميكياً).
> 3. اضغط **Redeploy** ثم تحقق من `https://YOUR-DOMAIN.vercel.app/api/health` لتتأكد أن `"db_persistent": true` و `"db_warning": ""`.

---

## 1. المتطلبات الأساسية
1. حساب **GitHub** (مرتبط بهذا المستودع).
2. حساب **Vercel** (الخطة المجانية Hobby تكفي تماماً).
3. **توكن البوت** من `@BotFather`.
4. **قاعدة بيانات سحابية دائمة مجانية** (مهم جداً لأن نظام ملفات Vercel مؤقت `/tmp`):
   - **الخيار الموصى به (Neon PostgreSQL)**: احصل على `DATABASE_URL` مجاناً من [neon.tech](https://neon.tech) أو عبر **Vercel Marketplace**.
   - **خيار بديل سريع (Turso / LibSQL HTTP)**: احصل على `TURSO_DATABASE_URL` و `TURSO_AUTH_TOKEN` من [turso.tech](https://turso.tech).

---

## 2. خطوات النشر على Vercel
1. ادخل إلى لوحة تحكم **Vercel** واضغط **Add New → Project**.
2. اختر مستودع `mcq-bot35`.
3. سيتعرف Vercel تلقائياً على تطبيق **FastAPI** من `pyproject.toml` (`[tool.vercel] entrypoint = "api.index:app"`) وملف `vercel.json`.
4. أضف **متغيرات البيئة (Environment Variables)** التالية قبل أو بعد النشر:

| المتغير | القيمة / الوصف |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | توكن البوت من BotFather (إلزامي) |
| `TELEGRAM_BOT_USERNAME` | يوزر البوت بدون `@` |
| `DATABASE_URL` | رابط PostgreSQL (أو `TURSO_DATABASE_URL` + `TURSO_AUTH_TOKEN`) |
| `BOT_MODE` | `webhook` |
| `DIRECT_DELIVERY` | `true` |
| `ADMIN_USER_IDS` | معرّف حسابك الرقمي في تيليجرام (مثال: `123456789`) |
| `ADMIN_SECRET` | كلمة مرور قوية لحماية لوحة التحكم `/admin` |
| `CRON_SECRET` | نص عشوائي طويل (16–32 حرفاً) لحماية مهمة الصيانة اليومية |
| `GEMINI_API_KEY` أو `OPENAI_API_KEY` أو `GROQ_API_KEY` | مفاتيح الذكاء الاصطناعي (اختياري — يوجد محرك محلي احتياطي) |
| `PUBLIC_BASE_URL` | رابط الإنتاج الثابت مثل `https://your-project.vercel.app` (اختياري؛ يُقرأ `VERCEL_PROJECT_PRODUCTION_URL` تلقائياً) |

5. اضغط **Deploy**.

---

## 3. خطوة أمنية مهمة جداً: إيقاف Vercel Deployment Protection
حتى يتمكن خادم تيليجرام من إرسال الرسائل إلى `/api/webhook` بدون الحصول على `401 Unauthorized`:
- اذهب إلى: **Project Settings → Deployment Protection**.
- عطّل **Vercel Authentication** للإنتاج (أو اسمح بالوصول العام لنطاق الإنتاج).

---

## 4. ربط الويبهوك (Webhook) بتيليجرام بنقرة واحدة
بعد اكتمال النشر على `https://YOUR-DOMAIN.vercel.app`:

**الطريقة الأولى (من المتصفح — الأسهل):**
1. افتح: `https://YOUR-DOMAIN.vercel.app/admin` وسجّل الدخول بكلمة `ADMIN_SECRET`.
2. اضغط زر **🔄 مزامنة الويبهوك**.

**الطريقة الثانية (عبر رابط الإعداد المحمي):**
```bash
curl -X POST "https://YOUR-DOMAIN.vercel.app/api/webhook/setup" \
  -H "Authorization: Bearer YOUR_ADMIN_SECRET"
```

**التحقق من الحالة:**
- `https://YOUR-DOMAIN.vercel.app/healthz` ← يفحص الاتصال بقاعدة البيانات ووضع التشغيل (`db_persistent: true`).
- أو من داخل تيليجرام عبر أمر `/admin` ثم **🌐 الويبهوك**.

---

## 5. الصيانة الذاتية اليومية (24/7 Self-Healing Cron)
يتضمن `vercel.json` مهمة يومية متوافقة تماماً مع خطة **Vercel Hobby المجانية** (`0 3 * * *` مرة واحدة يومياً):
- تستدعي المسار `/api/cron/maintenance` المحمي بـ `CRON_SECRET`.
- تنظف الجلسات المنتهية، ومعرّفات التحديثات القديمة (`processed_updates`)، والسجلات الأقدم من 30 يوماً.
- تتحقق من سلامة الويبهوك وتعيد ربطه تلقائياً إذا كان مفقوداً أو مرتبطاً برابط قديم!

---

## 6. التشغيل المحلي أو على Docker/VPS (Polling)
لا يزال البوت يدعم التشغيل التقليدي بالكامل:
```bash
# Polling mode (local / VPS / Docker)
python main.py
# أو
python manage.py run

# تشغيل خادم FastAPI والويبهوك محلياً
python manage.py serve --port 8080

# تطبيق تحديثات قاعدة البيانات
python manage.py migrate

# إدارة الويبهوك من الطرفية
python manage.py webhook set --url https://YOUR-DOMAIN.vercel.app
python manage.py webhook info
```
