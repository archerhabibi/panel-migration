#!/usr/bin/env python3
"""Migrate a Mirza bot backup (users, balances, services) into Melorin.

  mirza2melorin.py plan   --mirza DUMP.sql [--resellers a,b] [--only a,b]   writes nothing
  mirza2melorin.py apply  --mirza DUMP.sql [--resellers a,b] [--only a,b]
  mirza2melorin.py verify --mirza DUMP.sql [--resellers a,b] [--only a,b]

Run it after xui2pg.py: services are linked to the PasarGuard users that script created.
--resellers: Telegram usernames whose services belong to their own reseller store. Until such a
store exists in Melorin those services are left unassigned; run apply again afterwards.
--only: restrict to these Telegram usernames (for a test run).
--reseller-bots FILE: JSON {"telegram_username": "bot token"}; creates the missing reseller stores
(no domain and no debt limit; an admin can set both later). These usernames count as --resellers.

Test-safe by default: reminders only come from linked services, so the services of anyone Melorin's
bot can message (except super admins) are held back. Use --live for the real cut-over.

The script runs on the host and executes its second half inside Melorin's api container, using
Melorin's own services. Services become "manual" orders: total 0, not counted as sales.
"""
import argparse, asyncio, collections, json, os, re, subprocess, sys, time

HOME = "/root/migration"
MELORIN_DIR = "/opt/melorin"
PG = ["docker", "compose", "-f", "/opt/pasarguard/docker-compose.yml", "exec", "-T", "timescaledb"]
GIB = 2**30
ROW = r"\(((?:'(?:\\.|[^'\\])*'|[^()'])*)\)"
FIELD = r"(?:^|,)('(?:\\.|[^'\\])*'|[^,]*)"


# ================================================================ host side
def die(msg):
    sys.exit("ERROR: " + msg)


def unquote(f):
    if not f.startswith("'"):
        return None if f == "NULL" else f
    esc = {"n": "\n", "r": "\r", "t": "\t", "0": "\0"}
    return re.sub(r"\\(.)", lambda m: esc.get(m[1], m[1]), f[1:-1])


def mirza_reader(path):
    text = open(path, encoding="utf-8").read()

    def table(name):
        head = re.search(r"CREATE TABLE `%s` \((.*?)\n\) ENGINE" % name, text, re.S)
        if not head:
            die(f"table {name} not found in {path}")
        cols = re.findall(r"^\s+`([^`]+)`", head[1], re.M)
        return [dict(zip(cols, map(unquote, re.findall(FIELD, row))))
                for values in re.findall(r"^INSERT INTO `%s` VALUES (.*);$" % name, text, re.M)
                for row in re.findall(ROW, values)]
    return table


def number(v):
    try:
        return float(v or 0)
    except ValueError:
        return 0.0


def csv(v):
    return [x.strip().lstrip("@").lower() for x in (v or "").split(",") if x.strip()]


def build_payload(args):
    table = mirza_reader(args.mirza)
    users = [dict(tg=u["id"], balance=int(number(u["Balance"])),
                  username=u["username"] if re.fullmatch(r"[A-Za-z0-9_]{3,32}", u["username"] or "")
                  and u["username"].lower() != "none" else None)
             for u in table("user") if (u["id"] or "").isdigit()]
    state_file = f"{HOME}/state.json"
    state = json.load(open(state_file)) if os.path.exists(state_file) else {}
    if not state:
        print("note: no xui2pg state yet, so services are not planned")

    invoices = collections.defaultdict(list)
    for i in table("invoice"):
        invoices[i["username"].lower()].append(i)
    plan_gb = {p["code_product"]: number(p["Volume_constraint"]) for p in table("product")}
    renewed = {}
    for r in sorted(table("service_other"), key=lambda r: r["time"] or ""):
        m = re.search(r'code_product[\\"\s:]+([0-9A-Za-z]+)', r["value"] or "")
        if r["type"] == "extend_user" and r["status"] == "paid" and m:
            renewed[r["username"].lower()] = m[1]

    limits = {}
    if state:
        out = subprocess.run(PG + ["psql", "-U", "pasarguard", "-d", "pasarguard", "-At", "-F", "\t", "-c",
                                   "select username, coalesce(data_limit,0) from users"],
                             capture_output=True, encoding="utf-8", check=True).stdout
        limits = dict((name, int(v)) for name, v in (line.split("\t") for line in out.splitlines()))

    services, unowned = [], 0
    for key, st in state.items():
        rows = invoices.get(key)
        if not rows or st["username"] not in limits:
            unowned += not rows
            continue
        best = max(rows, key=lambda i: (i["Status"] == "active", i["Status"] != "unpaid", number(i["time_sell"])))
        size = limits[st["username"]]
        services.append(dict(account=st["username"], tg=best["id_user"], bytes=size,
                             gb_hint=plan_gb.get(renewed.get(key)) or number(best["Volume"]),
                             test="تست" in (best["name_product"] or "") and size < GIB))
    return dict(users=users, services=services, unowned=unowned,
                resellers=csv(args.resellers), only=csv(args.only))


def backup():
    os.makedirs(f"{HOME}/backups", 0o700, exist_ok=True)
    path = f"{HOME}/backups/melorin_{time.strftime('%Y%m%d_%H%M%S')}.dump"
    with open(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600), "wb") as out:
        subprocess.run(["docker", "compose", "exec", "-T", "postgres", "sh", "-c",
                        'pg_dump -U "$POSTGRES_USER" -Fc "$POSTGRES_DB"'], cwd=MELORIN_DIR, stdout=out, check=True)
    print("Melorin backup:", path, flush=True)


def host():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["plan", "apply", "verify"])
    ap.add_argument("--mirza", required=True)
    ap.add_argument("--resellers")
    ap.add_argument("--only")
    ap.add_argument("--reseller-bots")
    ap.add_argument("--live", action="store_true", help="link everything; users may get reminders")
    args = ap.parse_args()
    payload = build_payload(args)
    payload["live"] = args.live
    bots = json.load(open(args.reseller_bots)) if args.reseller_bots else {}
    payload["bots"] = {name.lstrip("@").lower(): token for name, token in bots.items()}
    payload["resellers"] = sorted(set(payload["resellers"]) | set(payload["bots"]))
    cid = subprocess.run(["docker", "compose", "ps", "-q", "api"], cwd=MELORIN_DIR, capture_output=True,
                         encoding="utf-8", check=True).stdout.strip()
    if not cid:
        die("Melorin api container is not running")
    if args.command == "apply":
        backup()
    source = open(os.path.abspath(__file__), encoding="utf-8").read()
    sys.exit(subprocess.run(["docker", "exec", "-i", "-e", "PYTHONPATH=/app", cid, "python", "-c", source,
                             "--inside", args.command], input=json.dumps(payload), encoding="utf-8").returncode)


# ================================================================ inside Melorin
async def inside(cmd, p):
    import urllib.error, urllib.request
    from sqlalchemy import func, select

    from melorin import models  # noqa: F401  (registers the mappers)
    from melorin.core import audit
    from melorin.core.brand import normalize_store_name
    from melorin.core.config import get_settings
    from melorin.core.crypto import decrypt, encrypt
    from melorin.core.db import session_factory
    from melorin.core.deps import main_store
    from melorin.core.errors import AppError
    from melorin.domain.timeutil import utcnow
    from melorin.modules.panelops import panel_admins
    from melorin.modules.reseller import identity
    from melorin.modules.reseller.provisioning import create_reseller_store
    from melorin.kernel.models.catalog import Product
    from melorin.kernel.models.identity import Identity, User
    from melorin.kernel.models.stores import ResellerApplication, Store, StoreMembership
    from melorin.kernel.models.vpn import Panel, PanelAdmin, PanelOrphan, Server, VpnAccount
    from melorin.kernel.models.wallet import LedgerEntry
    from melorin.modules.identity.service import find_identity, get_or_create_user_for_identity
    from melorin.modules.panel_integrations.adapters.lifecycle import close_adapter
    from melorin.modules.panel_integrations.adapters.registry import build_adapter
    from melorin.modules.vpn_accounts import manual_assign, reconcile
    from melorin.modules.wallet import service as wallet

    factory = session_factory()
    async with factory() as s:
        main = await main_store(s)
        admin_id = await s.scalar(select(User.id).where(User.is_super_admin.is_(True)).order_by(User.created_at).limit(1))
        panels = (await s.scalars(select(Panel.id).where(Panel.kind == "pasarguard", Panel.is_enabled.is_(True)))).all()
        if len(panels) != 1:
            sys.exit(f"ERROR: expected one enabled PasarGuard panel, found {len(panels)}")
        panel_id = panels[0]
        servers = (await s.scalars(select(Server.id).where(Server.panel_id == panel_id, Server.is_enabled.is_(True)))).all()
        if len(servers) != 1:
            sys.exit(f"ERROR: expected one enabled destination, found {len(servers)}")
        products = {x.traffic_gb: x for x in (await s.scalars(select(Product).where(
            Product.is_test.is_(False), Product.is_active.is_(True), Product.archived_at.is_(None),
            Product.duration_days == 30))).all()}
    if not products:
        sys.exit("ERROR: no active 30-day products in Melorin")

    users = [u for u in p["users"] if not p["only"] or (u["username"] or "").lower() in p["only"]]
    wanted = {u["tg"] for u in users}
    owners, stats, problems = {}, collections.Counter(), []

    # ---- users and opening balances
    for u in users:
        key = f"mirza-opening:{u['tg']}"
        async with factory() as s:
            ident = await find_identity(s, "telegram", u["tg"])
            stats["users new" if not ident else "users already in Melorin"] += 1
            if cmd == "apply":
                user, _ = await get_or_create_user_for_identity(
                    s, "telegram", u["tg"], display_name=u["username"] or u["tg"],
                    data=None if ident else {"username": u["username"]})
                if not await s.scalar(select(StoreMembership.id).where(
                        StoreMembership.store_id == main.id, StoreMembership.user_id == user.id)):
                    s.add(StoreMembership(store_id=main.id, user_id=user.id, role="customer"))
                if u["balance"] > 0 and not await wallet.find_tx(s, key):
                    w = await wallet.get_wallet(s, user.id, main.id, currency=main.currency)
                    await wallet.post(
                        s, kind="opening_balance", key=key, currency=main.currency, store_id=main.id,
                        actor_id=admin_id, memo="انتقال موجودی از ربات قبلی",
                        postings=[wallet.Posting(u["balance"], wallet=w, min_balance=0),
                                  wallet.Posting(-u["balance"], account=wallet.acc_store_topup(main.id, "mirza"))])
                await s.commit()
                owners[u["tg"]] = user.id
            elif ident:
                owners[u["tg"]] = ident.user_id
            if u["balance"] > 0:
                stats["balances"] += 1
                stats["balance total IRT"] += u["balance"]
                tx = await wallet.find_tx(s, key)
                if tx:
                    got = await s.scalar(select(func.sum(LedgerEntry.amount)).where(
                        LedgerEntry.transaction_id == tx.id, LedgerEntry.wallet_id.is_not(None)))
                    stats["balance imported IRT"] += int(got or 0)
                    if got != u["balance"]:
                        problems.append(f"balance of {u['tg']}: imported {got}, Mirza {u['balance']}")
                elif cmd == "verify":
                    problems.append(f"balance of {u['tg']} not imported")
            elif u["balance"] < 0:
                problems.append(f"negative balance not imported: {u['tg']}")

    # ---- reseller stores for the given bot tokens, through Melorin's own creation function
    for name, raw in p["bots"].items():
        u = next((x for x in p["users"] if (x["username"] or "").lower() == name), None)
        if not u or u["tg"] not in owners:
            problems.append(f"{name}: no Melorin user for this reseller yet")
            continue
        async with factory() as s:
            uid = owners[u["tg"]]
            if await s.scalar(select(Store.id).where(
                    Store.kind == "reseller", Store.parent_store_id == main.id, Store.owner_user_id == uid)):
                continue
            try:
                token, bot_key = identity.parse_bot_token(raw)
                username = await identity.verify_bot(token)
                if not username:
                    problems.append(f"{name}: Telegram did not confirm the bot, try again")
                    continue
                await identity.ensure_identity_free(s, domain="", bot_key=bot_key, bot_username=username)
            except AppError as e:
                problems.append(f"{name}: bot refused ({e.code})")
                continue
            if cmd != "apply":
                print(f"reseller {name}: a store with bot @{username} would be created")
                continue
            app = ResellerApplication(
                user_id=uid, target_store_id=main.id, store_name=normalize_store_name(u["username"]),
                message="Mirza migration", status="approved", reviewed_by=admin_id, reviewed_at=utcnow(),
                bot_key=bot_key, bot_username=username, bot_verified=True, approved_debt_limit=0)
            s.add(app)
            await s.flush()
            await create_reseller_store(s, app, await s.get(Store, main.id), token_enc=encrypt(token), debt_limit=0)
            audit.record(s, "reseller.application_reviewed", actor_id=admin_id, actor_type="admin",
                         entity_type="reseller_application", entity_id=app.id,
                         data={"approve": True, "status": "approved", "source": "mirza migration"})
            await s.commit()
            print(f"reseller {name}: store created with bot @{username}")
    if cmd == "apply" and p["bots"]:   # create their operator admins on the panel now, not at the next worker tick
        async with factory() as s:
            print("panel admins:", await panel_admins.sync_all(s, panel=await s.get(Panel, panel_id)))

    # ---- resellers
    resellers = {}  # tg -> (username, reseller store id or None)
    for name in p["resellers"]:
        u = next((x for x in p["users"] if (x["username"] or "").lower() == name), None)
        if not u:
            problems.append(f"reseller {name} is not in the Mirza users")
            continue
        async with factory() as s:
            sid = await s.scalar(select(Store.id).where(
                Store.kind == "reseller", Store.parent_store_id == main.id,
                Store.owner_user_id == owners.get(u["tg"]))) if u["tg"] in owners else None
        resellers[u["tg"]] = (name, sid)
        print(f"reseller {name}: store {'ready' if sid else 'NOT created yet'}")

    # ---- who could receive a reminder (getChat sends nothing to the user)
    async with factory() as s:
        operators = set((await s.scalars(select(Identity.subject).join(User, User.id == Identity.user_id).where(
            Identity.provider == "telegram", User.is_super_admin.is_(True)))).all())
        tokens = {main.id: get_settings().main_bot_token}
        for _, sid in resellers.values():
            if sid:
                enc = (await s.get(Store, sid)).bot_token_enc
                tokens[sid] = decrypt(enc) if enc else tokens[main.id]
    cache, held = {}, collections.Counter()

    def reachable(tg, store_id):
        token = tokens.get(store_id)
        if not token:
            sys.exit("ERROR: no bot token, cannot tell who could get reminders (--live skips this check)")
        if (token, tg) not in cache:
            try:
                urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getChat?chat_id={tg}", timeout=15)
                cache[token, tg] = True
            except urllib.error.HTTPError as e:
                if e.code not in (400, 403):
                    sys.exit(f"ERROR: Telegram answered {e.code}, cannot tell who could get reminders")
                cache[token, tg] = False
            except OSError:
                sys.exit("ERROR: Telegram unreachable, cannot tell who could get reminders")
            time.sleep(0.05)
        return cache[token, tg]

    # ---- services
    if cmd == "apply":
        async with factory() as s:
            await reconcile.reconcile_panel(s, await s.get(Panel, panel_id))  # records unknown panel users
    approximated = []
    for sv in p["services"]:
        tg = sv["tg"]
        if tg not in wanted:
            stats["services of users outside this run"] += 1
            continue
        name, store_id = resellers.get(tg, (None, main.id))
        async with factory() as s:
            acc = await s.scalar(select(VpnAccount).where(VpnAccount.username == sv["account"]))
            if acc:
                stats["services already linked"] += 1
                if acc.user_id != owners.get(tg) or (store_id and acc.store_id != store_id):
                    problems.append(f"{sv['account']}: linked to another user or store")
                elif cmd == "verify" and acc.sold_traffic_bytes != sv["bytes"]:
                    problems.append(f"{sv['account']}: volume differs from the panel")
                continue
            if sv["test"]:
                stats["test accounts left unlinked"] += 1
                continue
            if not store_id:
                stats[f"waiting for reseller store: {name}"] += 1
                continue
            if not p["live"] and tg not in operators and reachable(tg, store_id):
                held[tg] += 1
                continue
            orphan = await s.scalar(select(PanelOrphan).where(
                PanelOrphan.panel_id == panel_id, PanelOrphan.username == sv["account"],
                PanelOrphan.status.in_(manual_assign.ASSIGNABLE)))
            if cmd == "verify":
                problems.append(f"{sv['account']}: not linked")
                continue
            if not orphan and cmd == "apply":
                problems.append(f"{sv['account']}: Melorin does not list it as an unassigned panel user")
                continue
            gb = sv["bytes"] / GIB
            product = products.get(round(gb)) if abs(gb - round(gb)) < 0.01 else None
            if not product:
                hint = round(sv["gb_hint"])
                target = gb or max(products)
                product = products.get(hint) or products[min((v for v in products if v >= target), default=max(products))]
                approximated.append(f"{sv['account']}: {gb:g} GB on panel -> {product.traffic_gb} GB product")
            stats["services to link" if cmd == "plan" else "services linked now"] += 1
            stats[f"  plan {product.traffic_gb} GB"] += 1
            if cmd != "apply":
                continue
            try:
                await manual_assign.assign_orphan(
                    s, admin=await s.get(User, admin_id), orphan_id=orphan.id, store_id=store_id,
                    user_id=owners[tg], product_id=product.id, server_id=servers[0], note="Mirza migration")
            except AppError as e:
                await s.rollback()
                stats["services linked now"] -= 1
                problems.append(f"{sv['account']}: {e.code}")
            else:
                if not p["live"]:   # test run: mark "ending soon" and "low volume" reminders as already sent
                    linked = await s.scalar(select(VpnAccount).where(VpnAccount.username == sv["account"]))
                    linked.near_expiry_notified, linked.traffic_notified_level = True, 100
                    await s.commit()

    # ---- reseller accounts belong to the reseller's own panel admin
    if cmd == "apply":
        for name, sid in resellers.values():
            if not sid:
                continue
            async with factory() as s:
                row = await s.scalar(select(PanelAdmin).where(PanelAdmin.panel_id == panel_id, PanelAdmin.store_id == sid))
                refs = (await s.scalars(select(VpnAccount.panel_ref).where(
                    VpnAccount.store_id == sid, VpnAccount.panel_ref.is_not(None)))).all()
                if not row:
                    problems.append(f"{name}: no panel admin yet, run apply again later")
                elif refs:
                    adapter = build_adapter(await s.get(Panel, panel_id))
                    try:
                        await adapter.bulk_set_owner(list(refs), row.username)
                        print(f"{name}: {len(refs)} accounts owned by {row.username}")
                    except Exception as e:  # report and go on: a rerun repeats this step
                        problems.append(f"{name}: set owner failed ({type(e).__name__})")
                    finally:
                        await close_adapter(adapter)

    for k, v in stats.items():
        print(f"{k}: {v:,}")
    print("accounts without a Mirza owner (stay unassigned):", p["unowned"])
    for tg, n in held.items():
        name = next((u["username"] for u in p["users"] if u["tg"] == tg), None) or tg
        print(f"held back (bot can message the owner): {name}, {n} services")
    for line in approximated:
        print("approximate product:", line)
    for line in problems:
        print("PROBLEM:", line)
    print(f"{cmd} finished, problems: {len(problems)}")
    return 1 if problems else 0


if __name__ == "__main__":
    if "--inside" in sys.argv:
        sys.exit(asyncio.run(inside(sys.argv[-1], json.load(sys.stdin))))
    host()
