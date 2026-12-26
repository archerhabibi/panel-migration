# panel-migration

انتقال کاربران 3x-ui (سنایی) به PasarGuard با حفظ لینک اشتراک قدیمی، و انتقال ربات میرزا به Melorin.

## فایل‌ها

- `xui2pg.py`: انتقال کلاینت‌ها (`plan`، `apply`، `verify`، `rollback`).
- `mirza2melorin.py`: کاربران، موجودی و سرویس‌های میرزا به Melorin (`plan`، `apply`، `verify`).
- `migrate_all.sh`: هر دو انتقال به ترتیب.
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

## میرزا ← Melorin

بعد از `xui2pg.py apply` اجرا می‌شود.

```bash
M=/path/to/mirza_backup.sql
python3 mirza2melorin.py plan   --mirza $M --resellers user1,user2
python3 mirza2melorin.py apply  --mirza $M --resellers user1,user2
python3 mirza2melorin.py verify --mirza $M --resellers user1,user2
./migrate_all.sh plan /path/to/xui.dump $M user1,user2
```

- موجودی به‌صورت یک تراکنش «موجودی اولیه» ثبت می‌شود و اجرای دوباره آن را تکرار نمی‌کند.
- سرویس‌ها سفارش `manual` با مبلغ صفر می‌شوند و در گزارش فروش نمی‌آیند.
- سرویس‌های نماینده تا ساخته شدن فروشگاهش وصل نمی‌شوند.
- `--reseller-bots bots.json` (در اسکریپت ترکیبی `RESELLER_BOTS=`) با قالب `{"username": "bot token"}` فروشگاه نماینده را می‌سازد؛ بدون دامنه و سقف بدهی صفر. فایل را بعد از اجرا پاک کنید.
- **حالت پیش‌فرض برای تست است:** سرویس کسی که ربات می‌تواند به او پیام بدهد (به‌جز مدیر کل) وصل نمی‌شود و یادآورها خاموش می‌شوند. برای انتقال واقعی `--live` (یا `LIVE=1`) بدهید.
- `rollback` ندارد. پیش از هر `apply` از دیتابیس Melorin بکاپ گرفته می‌شود.
- پیش از عوض کردن توکن ربات بعد از یک تست، بکاپ پیش از تست را برگردانید تا پیام‌های مانده در صف به کاربران نرسد.

## وضعیت

- تست‌شده: `xui2pg.py` (`apply` و `verify`) با بکاپ `pg_dump` از 3x-ui 3.7.0؛ `mirza2melorin.py` (`apply`، `verify`، اجرای دوباره) با Melorin 0.5.0؛ `migrate_all.sh verify`؛ ساخت فروشگاه سه نماینده با `--reseller-bots` و وصل کردن سرویس‌هایشان.
- تست‌نشده: `migrate_all.sh apply`، تمدید سرویس منتقل‌شده، `--live`، `rollback`، بکاپ SQLite، ساختار 3x-ui 2.x، واسط با SSL.

## هشدار

`pg.env`، `state.json`، بکاپ‌ها و لاگ‌ها داده‌ی محرمانه دارند و هرگز نباید commit شوند.
