#!/usr/bin/env python3
"""Migrate 3x-ui (Sanaei) clients into PasarGuard.

  xui2pg.py plan     --source BACKUP                     dry run, writes nothing
  xui2pg.py apply    --source BACKUP [--only a,b] [--limit N]
  xui2pg.py verify   --source BACKUP
  xui2pg.py rollback                                     deletes only users this script migrated

BACKUP: a 3x-ui pg_dump file (.dump) or a SQLite x-ui.db.
Login (apply/rollback): PG_API_KEY, or PG_ADMIN_USER + PG_ADMIN_PASSWORD, from the
environment or /root/migration/pg.env; otherwise you are asked.
"""
import argparse, collections, datetime as dt, getpass, json, os, re, sqlite3, ssl, subprocess, sys, time
import urllib.error, urllib.parse, urllib.request

HOME = "/root/migration"
STATE = f"{HOME}/state.json"
COMPOSE = "/opt/pasarguard/docker-compose.yml"
DB = ["docker", "compose", "-f", COMPOSE, "exec", "-T", "timescaledb"]
GIB, DAY, GRACE_DAYS = 2**30, 86400, 10          # 10 days = Melorin's renewal window
SKIP_PROTOCOLS = {"wireguard", "shadowsocks"}
KEEP_GROUP = {"active", "on_hold", "finished", "expired_recent"}
UUID_RE = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def die(msg):
    sys.exit("ERROR: " + msg)


def num(v):
    return int(v or 0)


# ---------------------------------------------------------------- source
def pg_copy(path, table):
    out = subprocess.run(["pg_restore", "--data-only", "-t", table, "-f", "-", path],
                         capture_output=True, encoding="utf-8", check=True).stdout
    esc = {"t": "\t", "n": "\n", "r": "\r", "b": "\b", "f": "\f", "v": "\v"}
    un = lambda v: None if v == "\\N" else re.sub(r"\\(.)", lambda m: esc.get(m[1], m[1]), v)
    rows, cols = [], None
    for line in out.split("\n"):
        if cols is None:
            m = re.match(r"COPY \S+ \((.*)\) FROM stdin;", line)
            if m:
                cols = [c.strip(' "') for c in m[1].split(",")]
        elif line == "\\.":
            break
        else:
            rows.append(dict(zip(cols, map(un, line.split("\t")))))
    return rows


def sqlite_rows(con, table):
    try:
        cur = con.execute(f'select * from "{table}"')
    except sqlite3.OperationalError:
        return []
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r)) for r in cur]


def load_source(path):
    with open(path, "rb") as f:
        head = f.read(16)
    if head.startswith(b"PGDMP"):
        get = lambda t: pg_copy(path, t)
    elif head.startswith(b"SQLite format 3"):
        con = sqlite3.connect(f"file:{os.path.abspath(path)}?mode=ro", uri=True)
        get = lambda t: sqlite_rows(con, t)
    else:
        die("unknown backup format")
    inbounds = {num(i["id"]): i for i in get("inbounds")}
    usage = collections.defaultdict(int)     # highest of local and master-pushed usage
    for table in ("client_traffics", "client_global_traffics"):
        for r in get(table):
            e = r["email"].lower()
            usage[e] = max(usage[e], num(r["up"]) + num(r["down"]))

    clients, raw = [], get("clients")
    if raw:                                   # 3x-ui 3.x
        protos = collections.defaultdict(set)
        for r in get("client_inbounds"):
            protos[num(r["client_id"])].add(inbounds.get(num(r["inbound_id"]), {}).get("protocol"))
        for c in raw:
            clients.append(dict(
                id=num(c["id"]), email=c["email"], sub_id=c.get("sub_id") or "", uuid=c.get("uuid") or "",
                enable=str(c["enable"]).lower() in ("t", "true", "1"), expiry=num(c["expiry_time"]),
                total=num(c["total_gb"]), note=c.get("comment") or "", created=num(c.get("created_at")),
                reset=c.get("traffic_reset") or "", protocols=protos[num(c["id"])]))
    else:                                     # 3x-ui 2.x: clients live inside inbound settings
        merged = {}
        for i in inbounds.values():
            for c in json.loads(i.get("settings") or "{}").get("clients", []):
                if not c.get("email"):
                    continue
                m = merged.setdefault(c["email"].lower(), dict(
                    id=len(merged) + 1, email=c["email"], sub_id=c.get("subId") or "", uuid="",
                    enable=bool(c.get("enable", True)), expiry=num(c.get("expiryTime")),
                    total=num(c.get("totalGB")), note=c.get("comment") or "",
                    created=num(c.get("created_at")), reset="", protocols=set()))
                m["protocols"].add(i["protocol"])
                m["uuid"] = m["uuid"] or c.get("id") or ""
        clients = list(merged.values())
    for c in clients:
        c["used"] = usage[c["email"].lower()]
    return sorted(clients, key=lambda c: (c["created"], c["id"]))


# ---------------------------------------------------------------- PasarGuard
def psql(sql):
    r = subprocess.run(DB + ["psql", "-v", "ON_ERROR_STOP=1", "-U", "pasarguard", "-d", "pasarguard",
                             "-At", "-F", "\t", "-c", sql], capture_output=True, encoding="utf-8")
    if r.returncode:
        die("psql: " + r.stderr.strip())
    return [line.split("\t") for line in r.stdout.splitlines() if line]


class ApiError(Exception):
    def __init__(self, code, text):
        super().__init__(f"HTTP {code}: {text[:300]}")
        self.code = code


class Api:
    def __init__(self, base):
        self.base, self.headers = base.rstrip("/"), {}
        local = urllib.parse.urlsplit(base).hostname in ("127.0.0.1", "localhost")
        self.ctx = ssl._create_unverified_context() if local else None
        cfg = {}
        if os.path.exists(f"{HOME}/pg.env"):
            for line in open(f"{HOME}/pg.env"):
                if "=" in line and not line.startswith("#"):
                    k, v = line.strip().split("=", 1)
                    cfg[k.strip()] = v.strip().strip("\"'")
        get = lambda k: os.environ.get(k) or cfg.get(k)
        if get("PG_API_KEY"):
            self.headers = {"X-Api-Key": get("PG_API_KEY")}
            return
        user = get("PG_ADMIN_USER") or input("PasarGuard admin username: ")
        password = get("PG_ADMIN_PASSWORD") or getpass.getpass("PasarGuard admin password: ")
        tok = self.call("POST", "/api/admin/token", form={"username": user, "password": password})
        self.headers = {"Authorization": "Bearer " + tok["access_token"]}

    def call(self, method, path, body=None, form=None):
        data, headers = None, dict(self.headers)
        if body is not None:
            data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
        if form:
            data = urllib.parse.urlencode(form).encode()
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, context=self.ctx, timeout=60) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            raise ApiError(e.code, e.read().decode(errors="replace")) from None
        return json.loads(raw) if raw else {}


# ---------------------------------------------------------------- plan
def category(c, now):
    if c["expiry"] > 0 and c["expiry"] / 1000 <= now:
        return "expired_recent" if now - c["expiry"] / 1000 <= GRACE_DAYS * DAY else "expired_old"
    if c["total"] and c["used"] >= c["total"]:
        return "finished"
    if not c["enable"]:
        return "disabled"
    return "on_hold" if c["expiry"] < 0 else "active"


def pg_username(email):
    u = re.sub(r"[^A-Za-z0-9_@.-]", "_", email)
    u = re.sub(r"([-_@.])[-_@.]+", r"\1", u)[:128]
    while len(u) < 3:
        u += "1"
    return u


def load_state():
    return json.load(open(STATE)) if os.path.exists(STATE) else {}


def save_state(state):
    os.makedirs(HOME, 0o700, exist_ok=True)
    with open(os.open(STATE + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(state, f, indent=1)
    os.replace(STATE + ".tmp", STATE)


def build_plan(args, state):
    now = time.time()
    existing = {r[0]: r[1].lower() for r in psql(
        "select lower(username), coalesce(proxy_settings::jsonb->'vless'->>'id','') from users")}
    groups = []
    for gid, name in psql("select id, name from groups where not is_disabled"):
        m = re.fullmatch(re.escape(args.group_prefix) + r"(\d+)", name)
        if m:
            groups.append((int(m[1]), int(gid), name))
    groups.sort()
    if not groups:
        die(f"no enabled groups named {args.group_prefix}<number>")

    plan, skipped, taken, turn = [], [], set(), 0
    for c in load_source(args.source):
        if c["protocols"] and c["protocols"] <= SKIP_PROTOCOLS:
            skipped.append((c["email"], "only WireGuard/Shadowsocks"))
            continue
        if not UUID_RE.fullmatch(c["uuid"]):
            skipped.append((c["email"], "no valid UUID"))
            continue
        base = name = pg_username(c["email"])
        n = 1
        key = c["email"].lower()
        # never overwrite: a name held by another PasarGuard user (different UUID) gets a number
        while name.lower() in taken or (key not in state and existing.get(name.lower(), c["uuid"].lower()) != c["uuid"].lower()):
            n += 1
            name = f"{base}{n}"
        taken.add(name.lower())
        cat = category(c, now)
        keep = cat in KEEP_GROUP
        group = groups[turn % len(groups)][1] if keep else groups[0][1]
        turn += keep
        plan.append(dict(c, key=key, name=name, cat=cat, keep=keep, group=group,
                         exists=name.lower() in existing))
    return plan, skipped, groups


def show_plan(plan, skipped, groups, state):
    cats = collections.Counter(p["cat"] for p in plan)
    per = collections.Counter(p["group"] for p in plan if p["keep"])
    print(f"to migrate: {len(plan)}   with a group: {sum(per.values())}   without: {len(plan) - sum(per.values())}")
    print("by state:", dict(cats))
    print(f"groups: {groups[0][2]}..{groups[-1][2]} ({len(groups)}), users per group: "
          f"{min(per.values(), default=0)}-{max(per.values(), default=0)}")
    print("used traffic carried over: %.1f GiB" % (sum(p["used"] for p in plan) / GIB))
    for p in plan:
        if p["name"] != p["email"]:
            print(f"renamed: {p['email']} -> {p['name']}")
    for email, why in skipped:
        print(f"skipped: {email} ({why})")
    subs = collections.Counter(p["sub_id"] for p in plan if p["sub_id"])
    print("shared subscription ids:", sum(v > 1 for v in subs.values()),
          "  missing:", sum(not p["sub_id"] for p in plan))
    print("already migrated:", sum(state.get(p["key"], {}).get("step") == "done" for p in plan))


# ---------------------------------------------------------------- apply / verify / rollback
def iso(ms):
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).isoformat()


def user_url(name, tail=""):
    return "/api/user/" + urllib.parse.quote(name, safe="@") + tail


def migrate_one(api, p, state, owner):
    st = state.get(p["key"])
    if not st:
        if p["exists"]:                       # created earlier, state lost: same UUID, so adopt
            user = api.call("GET", user_url(p["name"]))
        else:
            body = dict(username=p["name"], group_ids=[p["group"]], data_limit=p["total"],
                        note=p["note"][:500] or None, proxy_settings={"vless": {"id": p["uuid"]}},
                        data_limit_reset_strategy={"daily": "day", "weekly": "week", "monthly": "month",
                                                   "yearly": "year"}.get(p["reset"], "no_reset"))
            if p["cat"] == "on_hold":
                body.update(status="on_hold", on_hold_expire_duration=-p["expiry"] // 1000)
            else:
                body.update(status="active", expire=iso(p["expiry"]) if p["expiry"] > 0 else None)
            user = api.call("POST", "/api/user", body)
        st = state[p["key"]] = dict(sub_id=p["sub_id"], username=user["username"], pg_id=user["id"],
                                    token=user["subscription_url"].rstrip("/").rsplit("/", 1)[-1],
                                    step="created")
        save_state(state)
    if p["used"]:                             # the API has no field for used traffic
        psql(f"update users set used_traffic={int(p['used'])} where id={int(st['pg_id'])}")
    # this modify makes PasarGuard recompute limited/expired and resync its nodes
    mod = dict(data_limit=p["total"], group_ids=[p["group"]] if p["keep"] else [])
    if p["cat"] != "on_hold":
        mod["expire"] = iso(p["expiry"]) if p["expiry"] > 0 else 0
    if p["cat"] == "disabled":
        mod["status"] = "disabled"
    user = api.call("PUT", user_url(st["username"]), mod)
    if (user.get("admin") or {}).get("username") != owner:
        api.call("PUT", user_url(st["username"], "/set_owner?admin_username=" + urllib.parse.quote(owner)))
    st["step"] = "done"
    save_state(state)


def backup():
    os.makedirs(f"{HOME}/backups", 0o700, exist_ok=True)
    path = f"{HOME}/backups/pasarguard_{time.strftime('%Y%m%d_%H%M%S')}.dump"
    with open(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600), "wb") as out:
        subprocess.run(DB + ["pg_dump", "-U", "pasarguard", "-Fc", "pasarguard"], stdout=out, check=True)
    print("PasarGuard backup:", path)


def apply(args):
    state = load_state()
    plan, skipped, groups = build_plan(args, state)
    show_plan(plan, skipped, groups, state)
    todo = [p for p in plan if state.get(p["key"], {}).get("step") != "done"]
    if args.only:
        wanted = {x.strip().lower() for x in args.only.split(",")}
        todo = [p for p in todo if p["key"] in wanted]
    if args.limit:
        todo = todo[: args.limit]
    if not todo:
        return print("nothing to do")
    if args.owner not in {r[0] for r in psql("select username from admins")}:
        die(f"owner admin '{args.owner}' does not exist in PasarGuard")
    api = Api(args.api)
    backup()
    ok = failed = 0
    for p in todo:
        try:
            migrate_one(api, p, state, args.owner)
            ok += 1
            print(f"ok   {p['name']}  [{p['cat']}]")
        except (ApiError, OSError, KeyError) as e:
            failed += 1
            print(f"FAIL {p['name']}: {e}")
            if failed >= 3 and not ok:
                die("first users all failed, stopping")
    print(f"done: {ok} ok, {failed} failed")
    if failed:
        sys.exit(1)


def verify(args):
    state = load_state()
    plan, _, _ = build_plan(args, state)
    rows = {int(r[0]): r[1:] for r in psql(
        "select u.id, u.used_traffic, coalesce(u.data_limit,0), coalesce(extract(epoch from u.expire)::bigint,0), "
        "u.status, coalesce(u.proxy_settings::jsonb->'vless'->>'id',''), a.username, "
        "(select count(*) from users_groups_association g where g.user_id=u.id) "
        "from users u join admins a on a.id=u.admin_id")}
    status = dict(active="active", on_hold="on_hold", finished="limited", disabled="disabled",
                  expired_recent="expired", expired_old="expired")
    bad = checked = missing = 0
    for p in plan:
        st = state.get(p["key"])
        row = st and rows.get(st["pg_id"])
        if not row:
            missing += 1
            continue
        used, limit, expire, stat, uuid, owner, ngroups = row
        checked += 1
        wrong = [n for n, ok in (
            ("used", int(used) >= p["used"]), ("limit", int(limit) == p["total"]),
            ("expire", abs(int(expire) - max(p["expiry"], 0) // 1000) <= 1),
            ("status", stat == status[p["cat"]]
             # ran out of data first and expired later: PasarGuard keeps it "limited"
             or (stat == "limited" and p["total"] > 0 and p["used"] >= p["total"])), ("uuid", uuid.lower() == p["uuid"].lower()),
            ("owner", owner == args.owner or owner.startswith("rs_")),  # rs_: a Melorin reseller
            ("groups", int(ngroups) == 1 if p["keep"] else int(ngroups) <= 1)) if not ok]
        if wrong:
            bad += 1
            print(f"DIFF {p['name']}: {', '.join(wrong)} (panel status={stat})")
    print(f"checked {checked}, different {bad}, not migrated {missing}")


def rollback(args):
    state = load_state()
    if not state:
        return print("nothing to roll back")
    if input(f"Delete {len(state)} migrated users from PasarGuard? type yes: ") != "yes":
        return
    api = Api(args.api)
    for key in list(state):
        try:
            api.call("DELETE", user_url(state[key]["username"]))
        except ApiError as e:
            if e.code != 404:
                print(f"FAIL {key}: {e}")
                continue
        del state[key]
        save_state(state)
    print("remaining:", len(state))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["plan", "apply", "verify", "rollback"])
    ap.add_argument("--source")
    ap.add_argument("--api", default="https://127.0.0.1:8000")
    ap.add_argument("--owner", default="ml_main", help="PasarGuard admin that owns the users")
    ap.add_argument("--group-prefix", default="VIP")
    ap.add_argument("--only")
    ap.add_argument("--limit", type=int)
    args = ap.parse_args()
    if args.command == "rollback":
        return rollback(args)
    if not args.source:
        die("--source is required")
    if args.command == "apply":
        return apply(args)
    if args.command == "verify":
        return verify(args)
    state = load_state()
    show_plan(*build_plan(args, state), state)


if __name__ == "__main__":
    main()
