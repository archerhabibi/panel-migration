# panel-migration

انتقال کاربران 3x-ui (سنایی) به PasarGuard، با حفظ لینک اشتراک قدیمی.

## فایل‌ها

- `xui2pg.py`: انتقال کلاینت‌ها (`plan`، `apply`، `verify`، `rollback`).
- `sub_bridge.py`: لینک‌های قدیمی `/subs/<subId>` و `/sub/<subId>` را از PasarGuard جواب می‌دهد.

## اجرا

روی سرور PasarGuard و با کاربر root (نیازمند `python3`، `docker` و `pg_restore`).

```bash
mkdir -p -m 700 /root/migration        # state.json, pg.env و بکاپ‌ها اینجا می‌مانند
S=/path/to/xui-backup.dump             # یا x-ui.db
python3 xui2pg.py plan   --source $S   # فقط گزارش
python3 xui2pg.py apply  --source $S --only user1,user2
python3 xui2pg.py verify --source $S
python3 xui2pg.py apply  --source $S
python3 xui2pg.py rollback             # حذف کاربران منتقل‌شده
```

ورود: `PG_API_KEY` یا `PG_ADMIN_USER` و `PG_ADMIN_PASSWORD` در `/root/migration/pg.env` (با دسترسی `600`)، وگرنه پرسیده می‌شود.

تنظیمات قابل تغییر: `--owner` (پیش‌فرض `ml_main`)، `--group-prefix` (پیش‌فرض `VIP`)، `--api`.

واسط لینک‌ها:

```bash
python3 sub_bridge.py --port 1010 --cert fullchain.pem --key privkey.pem
```

## رفتار

- UUID، Subscription ID، حجم، انقضا، مصرف و توضیحات حفظ می‌شوند.
- مصرف مستقیم در دیتابیس PasarGuard نوشته می‌شود، چون API فیلدی برای آن ندارد.
- کاربران فعال، حجم‌تمام و تازه‌منقضی (تا 10 روز) هر کدام به ترتیب یک گروه می‌گیرند. بقیه بدون گروه می‌مانند.
- کلاینت‌های فقط WireGuard یا Shadowsocks و محدودیت IP منتقل نمی‌شوند.
- نام تکراری یا ناسازگار عدد می‌گیرد و کاربر موجود بازنویسی نمی‌شود.
- پیش از `apply` از دیتابیس PasarGuard بکاپ گرفته می‌شود.

## وضعیت

- تست‌شده: بکاپ `pg_dump` از 3x-ui 3.7.0 (`verify` بدون اختلاف).
- تست‌نشده: بکاپ SQLite، ساختار 3x-ui 2.x، `rollback`، اجرای واسط با SSL.
- هنوز نوشته نشده: اسکریپت میرزا ← ملورین و اسکریپت ترکیبی.

## هشدار

`pg.env`، `state.json`، بکاپ‌ها و لاگ‌ها داده‌ی محرمانه دارند و هرگز نباید commit شوند.
