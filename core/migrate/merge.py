"""M7：多实例并库——账号归并与数据重映射。

两台机器各有一个实例，想把其中一台（或其中一个用户）并进另一台时，
最怕的不是「并不过去」，而是「并过去串了」：源库的 `runs.id=3` 与目标库
已有的 `runs.id=3` 是两个不同实验，直接 INSERT 会撞主键，改成忽略又会
把别人的指标挂到这个实验上。

这里的口径：
- **以 `users.username` 归并**：同名同密码 → 同一人，复用目标 uid；
  同名不同密码 → 默认跳过（同一账号两个口令，必须人来判断）；
  不同名 → 新建用户。
- **所有被引用表的 id 重新分配**，引用列按同一套映射改写；因此
  `experiment_id`、`run_id`、`project_id` 等不会串到别人的数据上。
- **单事务**：任何一步失败整体回滚，目标库保持原样。
- `user_sessions` 默认不迁（换机后重新登录更安全），`--with-sessions` 才迁。
- FTS / 日聚合等派生数据不迁，落地后由 `reindex` 重建。
"""
import json
import os
import re
import sqlite3

# 纯派生物或运行时状态：不随账号迁移
_SKIP_TABLES = {
    "schema_meta",
    "search_fts", "search_fts_config", "search_fts_content",
    "search_fts_data", "search_fts_docsize", "search_fts_idx",
    "admin_stats_daily", "gpu_samples_daily",
    "process_beats", "rate_hits", "run_leases",
    "terminal_tickets", "password_reset_tokens",
    "user_sessions",          # 单独处理，默认不迁
}

# 这些列里存的是 users.id（不是表名同名）
_USER_REF_COLS = {
    "user_id", "owner_id", "requester_id", "addressee_id",
    "sender_id", "recipient_id", "reviewer_id", "invitee_id",
}

# 其余引用列 → 目标表。刻意用白名单：`target_id`、`broadcast_id`、`pair_key`
# 这类泛型字段含义随表而变，猜错就是串数据。
_REF_TABLES = {
    "experiment_id": "experiments",
    "source_experiment_id": "experiments",
    "forked_from_experiment_id": "experiments",
    "run_id": "runs",
    "source_run_id": "runs",
    "forked_from_run_id": "runs",
    "project_id": "projects",
    "host_id": "hosts",
    "default_host_id": "hosts",
    "batch_id": "run_batches",
    "conclusion_id": "conclusions",
    "conversation_id": "kaka_conversations",
    "message_id": "kaka_messages",
    "task_id": "agent_tasks",
    "share_id": "share_links",
    "invite_id": "project_invites",
    "resource_id": "project_gpu_resources",
    "template_id": "project_templates",
    "supersedes_id": "review_requests",
    "review_request_id": "review_requests",
    "dataset_id": "project_datasets",
}

_PATH_COLS = {("runs", "remote_dir"), ("runs", "local_dir")}
_IN_CHUNK = 500


class MergeError(RuntimeError):
    """并库过程中的可预期失败：消息直接给用户看。"""


def _ref_target(col):
    if col in _USER_REF_COLS:
        return "users"
    return _REF_TABLES.get(col)


def _open(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    # 迁移是「先删后建」的顺序无关操作：关掉外键，避免子表先于父表插入时报错。
    conn.execute("PRAGMA foreign_keys=OFF")
    return conn


def _tables(conn):
    """{表名: {"cols": [...], "pk": "id"}}，只保留单一整数主键的表。"""
    out = {}
    names = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    for name in names:
        if name in _SKIP_TABLES:
            continue
        cols = list(conn.execute('PRAGMA table_info("%s")' % name))
        pks = [c for c in cols if c[5]]
        if len(pks) != 1 or (pks[0][2] or "").upper() != "INTEGER":
            continue
        if pks[0][1] != "id":
            continue
        out[name] = {"cols": [c[1] for c in cols]}
    return out


def _select_in(conn, table, col, values):
    """按 IN 查询，自动分片（SQLite 参数上限默认 999）。"""
    values = list(values)
    rows = []
    for i in range(0, len(values), _IN_CHUNK):
        chunk = values[i:i + _IN_CHUNK]
        q = 'SELECT * FROM "%s" WHERE "%s" IN (%s)' % (
            table, col, ",".join("?" * len(chunk)))
        rows.extend(conn.execute(q, chunk).fetchall())
    return rows


# ---------------- 账号决策 ----------------

def plan_users(src_conn, dst_conn, rename=None, skip=None):
    """按 username 给出每个源用户的去向。

    action:
      merge  同名同密码，复用目标 uid
      new    目标里没有这个名字，新建
      skip   同名不同密码 / 用户显式跳过 / 改名后仍撞名
    """
    rename = rename or {}
    skip = set(skip or ())
    dst = {r["username"]: r for r in dst_conn.execute("SELECT * FROM users")}
    out = []
    for u in src_conn.execute("SELECT * FROM users ORDER BY id"):
        name = u["username"]
        if name in skip:
            out.append({"src_id": u["id"], "username": name, "action": "skip",
                        "dst_id": None, "target_name": name, "reason": "按 --user-skip 跳过"})
            continue
        target_name = rename.get(name, name)
        hit = dst.get(target_name)
        if hit is None:
            out.append({"src_id": u["id"], "username": name, "action": "new",
                        "dst_id": None, "target_name": target_name,
                        "reason": "改名后新建" if target_name != name else "新建"})
        elif hit["password_hash"] == u["password_hash"]:
            out.append({"src_id": u["id"], "username": name, "action": "merge",
                        "dst_id": hit["id"], "target_name": target_name,
                        "reason": "同名同密码"})
        else:
            out.append({"src_id": u["id"], "username": name, "action": "skip",
                        "dst_id": None, "target_name": target_name,
                        "reason": "同名但密码不同"})
    return out


# ---------------- 行收集 ----------------

def _collect_rows(src_conn, tables, src_user_ids, with_sessions):
    """从「属于这些用户的行」出发，沿引用列收集从属行，直到不动点。

    例：hosts ← runs.host_id，experiments ← runs.experiment_id，
    runs ← metrics.run_id / artifacts.run_id；这样曲线、产物、
    排队记录都会跟着 run 一起走。
    """
    collected = {t: set() for t in tables}
    user_ids = set(src_user_ids)

    for _ in range(len(tables) + 2):
        changed = False
        for t, info in tables.items():
            for col in info["cols"]:
                tgt = _ref_target(col)
                if not tgt:
                    continue
                pool = user_ids if tgt == "users" else collected.get(tgt, set())
                if not pool:
                    continue
                try:
                    ids = {r[0] for r in _select_in(src_conn, t, col, pool)}
                except sqlite3.Error:
                    continue
                new = ids - collected[t]
                if new:
                    collected[t] |= new
                    changed = True
        if not changed:
            break
    return collected


# 共享资源：很多人引用同一行（团队主机、模板、数据集）。
# 向下扩散时不能从它们出发，否则「导出我的数据」会把同一台机器上别人的 run
# 一起装进包里。
_SHARED_REF_COLS = {"host_id", "default_host_id", "template_id", "dataset_id"}


def _chunks(values):
    values = list(values)
    for i in range(0, len(values), _IN_CHUNK):
        yield values[i:i + _IN_CHUNK]


def export_rows(conn, user_ids):
    """按用户裁剪出「可以单独带走」的行：{表: {id}}。

    与 `_collect_rows` 的方向不同：那里是并进已有实例，重复了也无所谓；
    这里产出的包会交给别人，多带一行就是多泄露一份数据。所以：
    - 从「user_id 属于这些用户」的行出发；
    - 只沿强从属边向下扩散（runs → metrics / artifacts / events）；
    - 共享资源（hosts / templates / datasets）不向下扩散；
    - 但被引用的父行要补进来，否则落地后 host_id 悬空。
    """
    tables = _tables(conn)
    owned = {t: set() for t in tables}
    if "users" in owned:
        owned["users"] |= set(user_ids)

    for t, info in tables.items():
        for col in info["cols"]:
            if col in _USER_REF_COLS:
                owned[t] |= {r["id"] for r in _select_in(conn, t, col, user_ids)}

    for _ in range(len(tables) + 2):
        changed = False
        for t, info in tables.items():
            for col in info["cols"]:
                tgt = _ref_target(col)
                if not tgt or tgt == "users" or col in _SHARED_REF_COLS:
                    continue
                pool = owned[tgt]
                if not pool:
                    continue
                ids = {r["id"] for r in _select_in(conn, t, col, pool)}
                new = ids - owned[t]
                if new:
                    owned[t] |= new
                    changed = True
        if not changed:
            break

    # 补父行：只补这一行本身，不再由它向下扩散
    extra = {t: set() for t in tables}
    frontier = {t: set(v) for t, v in owned.items() if v}
    for _ in range(len(tables) + 2):
        nxt = {}
        for t, ids in frontier.items():
            if not ids:
                continue
            for col in tables[t]["cols"]:
                tgt = _ref_target(col)
                if not tgt or tgt == "users":
                    continue
                vals = set()
                for chunk in _chunks(sorted(ids)):
                    q = 'SELECT DISTINCT "%s" FROM "%s" WHERE id IN (%s)' % (
                        col, t, ",".join("?" * len(chunk)))
                    vals |= {r[0] for r in conn.execute(q, chunk) if r[0]}
                new = vals - owned[tgt] - extra[tgt]
                if new:
                    extra[tgt] |= new
                    nxt[tgt] = new
        if not nxt:
            break
        frontier = nxt

    for t in tables:
        owned[t] |= extra[t]
    return owned


# ---------------- 值改写 ----------------

def _map_id_list(val, mapping):
    if not val or not mapping:
        return val
    try:
        arr = json.loads(val)
    except Exception:
        return val
    if not isinstance(arr, list):
        return val
    return json.dumps([mapping.get(x, x) if isinstance(x, int) else x for x in arr],
                      ensure_ascii=False)


def _rewrite_uid_path(val, user_map):
    """`local-runs/u1/demo-x` → `local-runs/u7/demo-x`。"""
    if not isinstance(val, str) or not val:
        return val
    for old, new in user_map.items():
        val = re.sub(r"(^|/)u%d/" % old, lambda m: "%su%d/" % (m.group(1), new), val)
    return val


def _map_row(table, row, user_map, id_map):
    """把源库一行改写成目标库一行；返回 (values, 跳过原因)。"""
    vals = {}
    for col in row.keys():
        val = row[col]
        if col == "id":
            vals[col] = id_map[table][row["id"]]
            continue
        tgt = _ref_target(col)
        if tgt and isinstance(val, int) and not isinstance(val, bool) and val:
            if tgt == "users":
                if val in user_map:
                    vals[col] = user_map[val]
                else:
                    return None, "引用了包外用户（%s=%s）" % (col, val)
            elif val in (id_map.get(tgt) or {}):
                vals[col] = id_map[tgt][val]
            else:
                vals[col] = val      # 共享行或未收集，保持原值
        elif col.endswith("_ids"):
            vals[col] = _map_id_list(val, id_map.get("project_datasets"))
        elif (table, col) in _PATH_COLS:
            vals[col] = _rewrite_uid_path(val, user_map)
        else:
            vals[col] = val
    return vals, None


# ---------------- 主流程 ----------------

def merge(src_db, dst_db, rename=None, skip=None, with_sessions=False, dry_run=False):
    """把 src_db 里各账号的数据并进 dst_db。

    返回报告：{plan, user_map, tables, conflicts, skipped, file_moves, totals}
    """
    if not os.path.exists(src_db):
        raise MergeError("找不到源数据库：%s" % src_db)
    if not os.path.exists(dst_db):
        raise MergeError("找不到目标数据库：%s" % dst_db)
    if os.path.abspath(src_db) == os.path.abspath(dst_db):
        raise MergeError("源库与目标库是同一个文件，无需归并")

    src = _open(src_db)
    dst = _open(dst_db)
    try:
        decisions = plan_users(src, dst, rename=rename, skip=skip)
        accepted = [d for d in decisions if d["action"] in ("merge", "new")]
        n_skip = len(decisions) - len(accepted)

        report = {
            "plan": decisions,
            "user_map": {},
            "tables": {},
            "conflicts": [],
            "skipped_tables": sorted(_SKIP_TABLES),
            "file_moves": {"workspace": {}, "local_runs": {}},
            "totals": {"users": len(accepted), "skipped_users": n_skip, "rows": 0},
            "dry_run": bool(dry_run),
        }
        if not accepted:
            report["totals"]["rows"] = 0
            return report

        src_user_ids = [d["src_id"] for d in accepted]
        tables = _tables(src)
        collected = _collect_rows(src, tables, src_user_ids, with_sessions)

        if dry_run:
            report["tables"] = {t: len(v) for t, v in collected.items() if v}
            report["totals"]["rows"] = sum(len(v) for v in collected.values())
            report["user_map"] = {
                d["src_id"]: (d["dst_id"] if d["dst_id"] else -d["src_id"])
                for d in accepted}
            return report

        dst.execute("BEGIN IMMEDIATE")
        try:
            user_map = _insert_users(src, dst, accepted)
            id_map = {"users": dict(user_map)}
            for t, ids in collected.items():
                if not ids:
                    continue
                mx = dst.execute('SELECT COALESCE(MAX(id),0) FROM "%s"' % t).fetchone()[0]
                id_map[t] = {old: mx + 1 + i for i, old in enumerate(sorted(ids))}

            for t in tables:
                rows = _select_in(src, t, "id", collected[t])
                for row in rows:
                    vals, why = _map_row(t, row, user_map, id_map)
                    if vals is None:
                        report["conflicts"].append(
                            {"table": t, "id": row["id"], "reason": why})
                        continue
                    cols = list(vals.keys())
                    sql = 'INSERT INTO "%s" (%s) VALUES (%s)' % (
                        t, ",".join('"%s"' % c for c in cols), ",".join("?" * len(cols)))
                    try:
                        dst.execute(sql, [vals[c] for c in cols])
                        report["tables"][t] = report["tables"].get(t, 0) + 1
                    except sqlite3.IntegrityError as e:
                        report["conflicts"].append(
                            {"table": t, "id": row["id"], "reason": str(e)})

            if with_sessions:
                report["tables"]["user_sessions"] = _insert_sessions(src, dst, user_map)

            dst.commit()
        except Exception:
            dst.rollback()
            raise

        report["user_map"] = user_map
        report["totals"]["rows"] = sum(report["tables"].values())
        report["file_moves"]["workspace"] = dict(id_map.get("experiments") or {})
        report["file_moves"]["local_runs"] = dict(user_map)
        return report
    finally:
        src.close()
        dst.close()


def _insert_users(src, dst, accepted):
    """新建用户并返回 {源 uid: 目标 uid}；同名同密码直接复用目标 uid。"""
    user_map = {}
    cols = [r[1] for r in src.execute("PRAGMA table_info(users)") if r[1] != "id"]
    for d in accepted:
        if d["action"] == "merge":
            user_map[d["src_id"]] = d["dst_id"]
            continue
        row = src.execute("SELECT * FROM users WHERE id=?", (d["src_id"],)).fetchone()
        vals = []
        for c in cols:
            vals.append(d["target_name"] if c == "username" else row[c])
        cur = dst.execute(
            'INSERT INTO users (%s) VALUES (%s)' % (
                ",".join('"%s"' % c for c in cols), ",".join("?" * len(cols))), vals)
        user_map[d["src_id"]] = cur.lastrowid
    return user_map


def _insert_sessions(src, dst, user_map):
    n = 0
    rows = _select_in(src, "user_sessions", "user_id", list(user_map))
    for row in rows:
        new_uid = user_map.get(row["user_id"])
        if not new_uid:
            continue
        vals = {k: row[k] for k in row.keys()}
        vals["user_id"] = new_uid
        cols = list(vals.keys())
        sql = 'INSERT OR IGNORE INTO user_sessions (%s) VALUES (%s)' % (
            ",".join('"%s"' % c for c in cols), ",".join("?" * len(cols)))
        try:
            dst.execute(sql, [vals[c] for c in cols])
            n += 1
        except sqlite3.Error:
            continue
    return n


# ---------------- 文件目录跟随重命名 ----------------

def move_files(stage_dir, target_dir, report):
    """按 id 映射搬运 workspace/ 与 local-runs/，返回实际重命名条数。

    `experiments.id` 改了名，`workspace/exp_<旧id>` 必须跟着改，
    否则实验页能打开、代码目录却是空的。
    """
    moved = {"workspace": 0, "local_runs": 0}
    exp_map = (report.get("file_moves") or {}).get("workspace") or {}
    src_ws = os.path.join(stage_dir, "workspace")
    dst_ws = os.path.join(target_dir, "workspace")
    if os.path.isdir(src_ws):
        os.makedirs(dst_ws, exist_ok=True)
        for name in sorted(os.listdir(src_ws)):
            m = re.match(r"^exp_(\d+)$", name)
            new_name = ("exp_%d" % exp_map[int(m.group(1))]) if (m and int(m.group(1)) in exp_map) else name
            src = os.path.join(src_ws, name)
            dst = os.path.join(dst_ws, new_name)
            if os.path.exists(dst):
                # 目标已有同名目录：保留两边，加后缀而不是覆盖
                dst = "%s-merged-%s" % (dst, os.path.basename(src))
            _move(src, dst)
            moved["workspace"] += 1

    uid_map = (report.get("file_moves") or {}).get("local_runs") or {}
    src_lr = os.path.join(stage_dir, "local-runs")
    dst_lr = os.path.join(target_dir, "local-runs")
    if os.path.isdir(src_lr):
        os.makedirs(dst_lr, exist_ok=True)
        for name in sorted(os.listdir(src_lr)):
            m = re.match(r"^u(\d+)$", name)
            new_name = ("u%d" % uid_map[int(m.group(1))]) if (m and int(m.group(1)) in uid_map) else name
            src = os.path.join(src_lr, name)
            dst = os.path.join(dst_lr, new_name)
            if os.path.isdir(src) and os.path.isdir(dst):
                _merge_tree(src, dst)
            else:
                _move(src, dst)
            moved["local_runs"] += 1
    return moved


def _move(src, dst):
    import shutil
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    shutil.move(src, dst)


def _merge_tree(src, dst):
    """把 src 合并进 dst（同名文件保留 dst，避免覆盖已有产物）。"""
    import shutil
    for name in os.listdir(src):
        s = os.path.join(src, name)
        d = os.path.join(dst, name)
        if os.path.isdir(s) and os.path.isdir(d):
            _merge_tree(s, d)
        elif not os.path.exists(d):
            shutil.move(s, d)
    shutil.rmtree(src, ignore_errors=True)


def parse_rename(pairs):
    """`["alice:bob", ...]` → {"alice": "bob"}，格式错误直接报。"""
    out = {}
    for item in pairs or ():
        if ":" not in item:
            raise MergeError("--user-rename 需要 旧名:新名，收到：%s" % item)
        old, new = item.split(":", 1)
        old, new = old.strip(), new.strip()
        if not old or not new:
            raise MergeError("--user-rename 需要 旧名:新名，收到：%s" % item)
        out[old] = new
    return out
