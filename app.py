#!/usr/bin/env python3
"""SaaS group approval web app.

Amaranth approval intake → operator review → user email confirmation → accept →
Microsoft Entra group add/remove with immutable audit. No Entra writes happen
before approval; SAAS_GROUP_APPLY=0 keeps approvals in dry-run mode.
"""
from __future__ import annotations
import html, hmac, json, os, sqlite3, threading, time, urllib.parse, base64
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

import graph_client as gc
import core

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "data" / "saas-group-approval.sqlite3"
CFG = gc.load_config()
APPLY = CFG.get("SAAS_GROUP_APPLY", "0").strip() == "1"
DASH_USER = CFG.get("DASHBOARD_USER", "admin")
DASH_PASS = CFG.get("DASHBOARD_PASS", "")


def _load_dash_users(cfg):
    """Map of {user: pass}. DASHBOARD_USER/PASS plus optional DASHBOARD_USERS=u1:p1,u2:p2."""
    users = {}
    u, p = cfg.get("DASHBOARD_USER", "").strip(), cfg.get("DASHBOARD_PASS", "")
    if u and p:
        users[u] = p
    for pair in cfg.get("DASHBOARD_USERS", "").split(","):
        if ":" in pair:
            k, v = pair.split(":", 1)
            if k.strip():
                users[k.strip()] = v.strip()
    return users


DASH_USERS = _load_dash_users(CFG)
AUTH_MODE = CFG.get("DASHBOARD_AUTH", "basic").strip().lower()        # 'ms' (browser SSO) | 'basic'
ALLOWED_UPNS = set(x.strip().lower() for x in CFG.get("DASHBOARD_ALLOWED_UPNS", "").split(",") if x.strip())
SESSION_TTL = int(CFG.get("DASHBOARD_SESSION_TTL", "28800"))          # 8h
_SESSIONS = {}                                                        # sid -> {upn, name, exp}
SYNC_INTERVAL = int(CFG.get("AMARANTH_SYNC_INTERVAL", "0"))            # 0=수동만, >0=초마다 자동수집
CSRF = base64.urlsafe_b64encode(os.urandom(18)).decode()
PRODUCT_LABEL = {"claude_standard": "Claude Standard", "claude_premium": "Claude Premium", "claude": "Claude(티어미정)", "notion": "Notion", "mcp": "MCP"}
CLASS_LABEL = {"new": "신규 추가", "duplicate": "이미 멤버(변경없음)", "upgrade": "업그레이드(기존 제거+신규 추가)", "downgrade": "다운그레이드(기존 제거+신규 추가)", "cleanup": "정리(중복 그룹 제거)", "": "로그인/확인 후 판정"}

# Reverse-proxy URL prefix (e.g. /saas) from X-Forwarded-Prefix, per request (thread-local).
_ctx = threading.local()


def pfx():
    return getattr(_ctx, "prefix", "")


def connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with connect() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS requests (
          doc_id TEXT PRIMARY KEY, doc_no TEXT, doc_title TEXT, form_name TEXT,
          applicant_name TEXT, dept_name TEXT, applicant_email TEXT,
          product TEXT, tier TEXT, ambiguous INTEGER DEFAULT 0,
          target_group_id TEXT, other_group_id TEXT,
          entra_user_id TEXT, entra_upn TEXT, entra_display TEXT,
          resolved_status TEXT DEFAULT 'pending', classification TEXT DEFAULT '',
          planned_actions TEXT DEFAULT '[]',
          status TEXT NOT NULL DEFAULT 'PENDING_REVIEW',
          confirmed_by TEXT, confirmed_at TEXT, approved_by TEXT, approved_at TEXT,
          executed_at TEXT, last_result TEXT,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL );
        CREATE TABLE IF NOT EXISTS audit (
          id INTEGER PRIMARY KEY AUTOINCREMENT, doc_id TEXT NOT NULL,
          event TEXT NOT NULL, actor TEXT NOT NULL, message TEXT NOT NULL, created_at TEXT NOT NULL );
        """)


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def audit(c, doc_id, event, actor, message):
    c.execute("INSERT INTO audit (doc_id,event,actor,message,created_at) VALUES (?,?,?,?,?)", (doc_id, event, actor, message, now()))


def upsert_request(fields: dict):
    """Create/refresh a PENDING_REVIEW request from an approval. Detects product+group."""
    det = core.detect_product(fields.get("form_name", ""), fields.get("doc_title", ""), fields.get("contents_text", ""), fields.get("checked_labels"))
    product = det["product"]
    target, other = core.resolve_group(product, CFG) if product else ("", "")
    resolved = "pending"
    if not product:
        resolved = "no_product"
    elif det["ambiguous"]:
        resolved = "tier_ambiguous"
    elif not target:
        resolved = "group_unconfigured"
    with connect() as c:
        ex = c.execute("SELECT status FROM requests WHERE doc_id=?", (fields["doc_id"],)).fetchone()
        if ex and ex["status"] not in ("PENDING_REVIEW",):
            return  # don't clobber in-flight/done
        c.execute("""INSERT INTO requests
          (doc_id,doc_no,doc_title,form_name,applicant_name,dept_name,product,tier,ambiguous,target_group_id,other_group_id,resolved_status,status,created_at,updated_at)
          VALUES (?,?,?,?,?,?,?,?,?,?,?,?, 'PENDING_REVIEW', ?, ?)
          ON CONFLICT(doc_id) DO UPDATE SET doc_title=excluded.doc_title, form_name=excluded.form_name,
            applicant_name=excluded.applicant_name, dept_name=excluded.dept_name, product=excluded.product,
            tier=excluded.tier, ambiguous=excluded.ambiguous, target_group_id=excluded.target_group_id,
            other_group_id=excluded.other_group_id, resolved_status=excluded.resolved_status, updated_at=excluded.updated_at""",
          (fields["doc_id"], fields.get("doc_no", ""), fields.get("doc_title", ""), fields.get("form_name", ""),
           fields.get("applicant_name", ""), fields.get("dept_name", ""), product or "", det["tier"] or "",
           1 if det["ambiguous"] else 0, target, other, resolved, now(), now()))
        audit(c, fields["doc_id"], "INGESTED", "system", "수집: product=%s resolved=%s" % (product, resolved))


def confirm_user(doc_id, email, actor):
    g = gc.cached_graph(CFG)
    if not g:
        return False, "MS 로그인 필요"
    email = (email or "").strip()
    if not email:
        return False, "이메일을 입력하세요"
    try:
        u = g.find_user_by_email(email)
    except Exception as e:
        return False, "Graph 조회 실패: %s" % (str(e) or type(e).__name__)
    if not u:
        return False, "Entra에서 해당 이메일 사용자를 찾지 못함: %s" % email
    with connect() as c:
        r = c.execute("SELECT * FROM requests WHERE doc_id=?", (doc_id,)).fetchone()
        if not r or r["status"] not in ("PENDING_REVIEW", "USER_CONFIRMED"):
            return False, "상태 오류"
        if not r["target_group_id"]:
            return False, "대상 그룹 미설정 — Notion/MCP는 그룹 ID 설정 후, Claude는 티어 확정 후 처리"
        cls, actions = _classify(g, r, u["id"])
        c.execute("""UPDATE requests SET applicant_email=?, entra_user_id=?, entra_upn=?, entra_display=?,
                     resolved_status='resolved', classification=?, planned_actions=?, status='USER_CONFIRMED',
                     confirmed_by=?, confirmed_at=?, updated_at=? WHERE doc_id=?""",
                  (u.get("mail") or u.get("userPrincipalName"), u["id"], u.get("userPrincipalName"), u.get("displayName"),
                   cls, json.dumps(actions), actor, now(), now(), doc_id))
        audit(c, doc_id, "USER_CONFIRMED", actor, "사용자 확정: %s (%s) → %s" % (u.get("displayName"), email, CLASS_LABEL.get(cls, cls)))
    return True, "확정"


def _classify(g, r, user_id):
    target = r["target_group_id"]; other = r["other_group_id"]
    in_target = g.is_member(target, user_id) if target else False
    in_other = g.is_member(other, user_id) if other else False
    return core.classify_and_plan(r["product"], target, other, in_target, in_other)


def approve(doc_id, actor):
    g = gc.cached_graph(CFG)
    if not g:
        return False, "MS 로그인 필요"
    with connect() as c:
        r = c.execute("SELECT * FROM requests WHERE doc_id=?", (doc_id,)).fetchone()
        if not r:
            return False, "없는 요청"
        if r["status"] not in ("USER_CONFIRMED", "RETRY"):
            return False, "사용자 확정(USER_CONFIRMED) 후에만 수락 가능"
        if not r["entra_user_id"]:
            return False, "사용자 미확정"
        if not r["target_group_id"]:
            return False, "대상 그룹 미설정 — 수락 불가"
        audit(c, doc_id, "APPROVED", actor, "운영자 수락")
        c.execute("UPDATE requests SET status='EXECUTING', approved_by=?, approved_at=?, updated_at=? WHERE doc_id=?", (actor, now(), now(), doc_id))
    # re-compute plan from LIVE membership (idempotent / self-heal)
    with connect() as c:
        r = c.execute("SELECT * FROM requests WHERE doc_id=?", (doc_id,)).fetchone()
    cls, actions = _classify(g, r, r["entra_user_id"])
    results = []
    try:
        for op, gid in actions:
            if APPLY:
                (g.add_group_member if op == "add" else g.remove_group_member)(gid, r["entra_user_id"])
                results.append("%s %s OK" % (op, gid))
            else:
                results.append("DRY_RUN %s %s" % (op, gid))
        msg = (("적용" if APPLY else "DRY_RUN") + " | " + CLASS_LABEL.get(cls, cls) + " | " + ("; ".join(results) if results else "변경없음"))
        with connect() as c:
            c.execute("UPDATE requests SET status='DONE', classification=?, planned_actions=?, executed_at=?, last_result=?, updated_at=? WHERE doc_id=?",
                      (cls, json.dumps(actions), now(), msg, now(), doc_id))
            for line in results:
                audit(c, doc_id, "GRAPH_DRYRUN" if not APPLY else "GRAPH_APPLY", actor, line)
            audit(c, doc_id, "DONE", actor, msg)
        return True, msg
    except Exception as e:
        detail = (str(e) or type(e).__name__)[:200]
        with connect() as c:
            c.execute("UPDATE requests SET status='RETRY', last_result=?, updated_at=? WHERE doc_id=?", ("실패: " + detail, now(), doc_id))
            audit(c, doc_id, "GRAPH_FAILED", actor, "실패: %s | %s" % (type(e).__name__, detail))
        return False, "실행 실패(RETRY): " + detail


def reject(doc_id, actor):
    with connect() as c:
        c.execute("UPDATE requests SET status='REJECTED', updated_at=? WHERE doc_id=? AND status IN ('PENDING_REVIEW','USER_CONFIRMED','RETRY')", (now(), doc_id))
        audit(c, doc_id, "REJECTED", actor, "운영자 반려")
    return True, "반려"


# ---------- web ----------
def esc(s):
    return html.escape(str(s if s is not None else ""))


def page(body):
    return ("<!doctype html><meta charset=utf-8><title>SaaS 그룹 승인</title>"
            "<style>body{font-family:system-ui,Apple SD Gothic Neo,sans-serif;margin:24px;color:#111}"
            "table{border-collapse:collapse;width:100%}td,th{border:1px solid #ddd;padding:8px;font-size:14px;text-align:left;vertical-align:top}"
            "th{background:#f4f6f8}.b{display:inline-block;padding:2px 8px;border-radius:10px;font-size:12px}"
            ".up{background:#fde68a}.down{background:#fbcfe8}.new{background:#bbf7d0}.dup{background:#e5e7eb}.cl{background:#c7d2fe}"
            "button{padding:6px 12px;border:1px solid #999;border-radius:6px;background:#fff;cursor:pointer}"
            ".banner{padding:10px;border-radius:8px;margin-bottom:14px}.ok{background:#dcfce7}.warn{background:#fef9c3}.err{background:#fee2e2}"
            "code{background:#f1f5f9;padding:1px 5px;border-radius:4px}</style>" + body)


def render(msg=""):
    st = gc.auth_status(CFG)
    if st.get("logged_in"):
        login = "<div class=banner ok>MS 로그인됨: <b>%s</b> (%s) · <form style=display:inline method=post action=/ms-logout>%s<button>로그아웃</button></form></div>" % (esc(st.get("name")), esc(st.get("upn")), csrf_field())
    else:
        login = "<div class=banner warn>MS 미로그인 — 위임 권한으로 그룹 반영하려면 로그인 필요. <form style=display:inline method=post action=/ms-login>%s<button>MS 로그인 코드 받기</button></form></div>" % csrf_field()
        dc = _devicecode_pending()
        if dc:
            login += "<div class=banner warn>① <a href=%s target=_blank>%s</a> 열기 ② 코드 <code>%s</code> 입력·로그인 ③ <form style=display:inline method=post action=/ms-login/poll>%s<button>로그인 확인</button></form></div>" % (esc(dc["verification_uri"]), esc(dc["verification_uri"]), esc(dc["user_code"]), csrf_field())
    apply_b = "<div class=banner %s>적용 모드: <b>%s</b></div>" % ("err" if APPLY else "ok", "실반영(APPLY=1)" if APPLY else "DRY-RUN (무변경)")
    sync_b = "<div class=banner><form method=post action=/sync style=display:inline>%s<button>🔄 Amaranth에서 신청 가져오기</button></form> <small>자동 동기화: %s</small></div>" % (csrf_field(), ("%d초마다" % SYNC_INTERVAL if SYNC_INTERVAL else "꺼짐(수동)"))
    rows = ""
    with connect() as c:
        for r in c.execute("SELECT * FROM requests ORDER BY (status!='PENDING_REVIEW'), updated_at DESC").fetchall():
            cls = r["classification"] or ""
            klass = {"upgrade": "up", "downgrade": "down", "new": "new", "duplicate": "dup", "cleanup": "cl"}.get(cls, "dup")
            actions = json.loads(r["planned_actions"] or "[]")
            plan = "<br>".join("%s → %s" % ("추가" if a[0] == "add" else "제거", esc(a[1])) for a in actions) or "—"
            grp = group_name(r["target_group_id"])
            btns = request_buttons(r)
            rows += ("<tr><td>%s<br><small>%s</small></td><td><b>%s</b><br><small>%s</small></td>"
                     "<td>%s</td><td>%s</td><td><span class='b %s'>%s</span></td><td>%s</td><td>%s</td><td>%s</td></tr>") % (
                esc(r["doc_title"]), esc(r["doc_id"]), esc(r["applicant_name"]), esc(r["dept_name"]),
                esc(PRODUCT_LABEL.get(r["product"], r["product"] or "?")), esc(grp),
                klass, esc(CLASS_LABEL.get(cls, cls)), plan, esc(r["status"]) + ("<br><small>%s</small>" % esc(r["last_result"]) if r["last_result"] else ""), btns)
    table = ("<table><tr><th>문서</th><th>신청자</th><th>제품</th><th>추가될 그룹</th><th>분류</th><th>반영 예정</th><th>상태</th><th>처리</th></tr>" + (rows or "<tr><td colspan=8>요청 없음 — 아래 시드로 테스트</td></tr>") + "</table>")
    seed = ("<details style=margin-top:20px><summary>테스트 요청 추가(시드)</summary><form method=post action=/seed>%s"
            "doc_id <input name=doc_id value=TEST-1> 신청자 <input name=applicant_name value=Sample User> 부서 <input name=dept_name value=Sample Team><br>"
            "제목/내용 <input name=doc_title size=50 value='[계정] Claude Premium 사용 신청'> <button>추가</button></form></details>") % csrf_field()
    banner = ("<div class=banner %s>%s</div>" % ("ok", esc(msg))) if msg else ""
    return page("<h2>SaaS 그룹 승인 (Amaranth → Entra)</h2><p><a href=/audit>📋 감사 로그</a></p>" + login + apply_b + sync_b + banner + table + seed)


def group_name(gid):
    if not gid:
        return "(미설정)"
    if gid == CFG.get("CLAUDE_STANDARD_MS_GROUP_ID"):
        return "Claude Standard"
    if gid == CFG.get("CLAUDE_PREMIUM_MS_GROUP_ID"):
        return "Claude Premium"
    return gid[:8] + "…"


def request_buttons(r):
    s = r["status"]; d = esc(r["doc_id"])
    al = " <a href=/audit?doc=%s>감사</a>" % urllib.parse.quote(r["doc_id"])
    if s == "PENDING_REVIEW":
        return ("<form method=post action=/requests/%s/confirm>%s 이메일 <input name=email size=18 placeholder=operator@example.com>"
                "<button>사용자 확인</button></form>"
                "<form method=post action=/requests/%s/reject>%s<button>반려</button></form>") % (d, csrf_field(), d, csrf_field()) + al
    if s in ("USER_CONFIRMED", "RETRY"):
        return ("<form method=post action=/requests/%s/approve>%s<button>수락(반영)</button></form>"
                "<form method=post action=/requests/%s/reject>%s<button>반려</button></form>") % (d, csrf_field(), d, csrf_field()) + al
    return "—" + al


def csrf_field():
    return "<input type=hidden name=_csrf value=%s>" % CSRF


def render_audit(doc_filter=""):
    with connect() as c:
        if doc_filter:
            rows = c.execute("SELECT * FROM audit WHERE doc_id=? ORDER BY id DESC LIMIT 500", (doc_filter,)).fetchall()
        else:
            rows = c.execute("SELECT * FROM audit ORDER BY id DESC LIMIT 500").fetchall()
    body = "<h2>📋 감사 로그%s</h2><p><a href=/>← 대시보드</a></p><table><tr><th>시각</th><th>문서</th><th>이벤트</th><th>행위자</th><th>내용</th></tr>" % ((" — " + esc(doc_filter)) if doc_filter else "")
    for r in rows:
        body += "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (esc(r["created_at"]), esc(r["doc_id"]), esc(r["event"]), esc(r["actor"]), esc(r["message"]))
    body += "</table>" + ("" if rows else "<p>기록 없음</p>")
    return page(body)


_DEVICE = {}
def _devicecode_pending():
    return _DEVICE if _DEVICE.get("user_code") and _DEVICE.get("expires_at", 0) > time.time() else None


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        return

    def _auth(self):
        h = self.headers.get("Authorization", "")
        if not DASH_USERS:
            self.user = "dev"
            return True  # dev: no dashboard auth set
        if h.startswith("Basic "):
            try:
                u, _, p = base64.b64decode(h[6:]).decode().partition(":")
                exp = DASH_USERS.get(u)
                if exp is not None and hmac.compare_digest(p, exp):
                    self.user = u
                    return True
            except Exception:
                pass
        self.send_response(401); self.send_header("WWW-Authenticate", 'Basic realm="saas"'); self.end_headers()
        return False

    def _form(self):
        n = int(self.headers.get("content-length", "0") or "0")
        return urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8")) if n else {}

    def _redirect(self, msg=""):
        self.send_response(303); self.send_header("Location", pfx() + "/?m=" + urllib.parse.quote(msg)); self.end_headers()

    def _cookie(self, name):
        for part in self.headers.get("Cookie", "").split(";"):
            part = part.strip()
            if part.startswith(name + "="):
                return part[len(name) + 1:]
        return ""

    def _session_user(self):
        sess = _SESSIONS.get(self._cookie("saas_sid"))
        if sess and sess["exp"] > time.time():
            return sess["upn"]
        return None

    def _ext_base(self):
        proto = self.headers.get("X-Forwarded-Proto", "https")
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host", "")
        return proto + "://" + host + pfx()

    def _callback_uri(self):
        return CFG.get("ENTRA_REDIRECT_URI", "").strip() or (self._ext_base() + "/auth/callback")

    def _redirect_login(self):
        state = base64.urlsafe_b64encode(os.urandom(18)).decode()
        url = gc.authorize_url(CFG, self._callback_uri(), state)
        self.send_response(302)
        self.send_header("Set-Cookie", "saas_state=%s; Path=%s/; HttpOnly; Secure; SameSite=Lax" % (state, pfx()))
        self.send_header("Location", url); self.end_headers()

    def _oauth_callback(self, query):
        q = urllib.parse.parse_qs(query)
        if q.get("error"):
            return self._html(page("<div class=banner err>로그인 오류: %s</div>" % esc(q.get("error_description", [""])[0])), 400)
        code = q.get("code", [""])[0]; state = q.get("state", [""])[0]
        if not code or not state or state != self._cookie("saas_state"):
            return self._html(page("<div class=banner err>state 불일치 — <a href=" + pfx() + "/>다시 시도</a></div>"), 400)
        res = gc.exchange_code(CFG, code, self._callback_uri())
        if not res.get("ok"):
            return self._html(page("<div class=banner err>토큰 교환 실패: %s</div>" % esc(res.get("desc") or res.get("error"))), 400)
        upn = (res.get("upn") or "").lower()
        if ALLOWED_UPNS and upn not in ALLOWED_UPNS:
            return self._html(page("<div class=banner err>접근 권한 없음: %s<br>관리자에게 DASHBOARD_ALLOWED_UPNS 등록 요청</div>" % esc(res.get("upn") or "")), 403)
        sid = base64.urlsafe_b64encode(os.urandom(24)).decode()
        _SESSIONS[sid] = {"upn": res.get("upn"), "name": res.get("name"), "exp": time.time() + SESSION_TTL}
        self.send_response(303)
        self.send_header("Set-Cookie", "saas_sid=%s; Path=%s/; HttpOnly; Secure; SameSite=Lax" % (sid, pfx()))
        self.send_header("Location", pfx() + "/?m=" + urllib.parse.quote("로그인됨: " + (res.get("name") or upn)))
        self.end_headers()

    def _logout_session(self):
        _SESSIONS.pop(self._cookie("saas_sid"), None)
        gc.logout()
        self.send_response(303)
        self.send_header("Set-Cookie", "saas_sid=; Path=%s/; Max-Age=0" % pfx())
        self.send_header("Location", pfx() + "/?m=" + urllib.parse.quote("로그아웃"))
        self.end_headers()

    def _html(self, body, code=200):
        pre = pfx()
        if pre:
            body = body.replace("action=/", "action=" + pre + "/").replace("href=/", "href=" + pre + "/")
        b = body.encode("utf-8")
        self.send_response(code); self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def _stripped(self):
        pre = self.headers.get("X-Forwarded-Prefix", "").rstrip("/")
        _ctx.prefix = pre
        u = urllib.parse.urlparse(self.path)
        path = u.path
        if pre and path.startswith(pre):
            path = path[len(pre):] or "/"
        return path, u.query

    def do_GET(self):
        path, query = self._stripped()
        if AUTH_MODE == "ms":
            if path == "/auth/callback":
                return self._oauth_callback(query)
            if path == "/auth/login":
                return self._redirect_login()
            if path == "/auth/logout":
                return self._logout_session()
            u = self._session_user()
            if not u:
                return self._redirect_login()
            self.user = u
        elif not self._auth():
            return
        if path == "/":
            m = urllib.parse.parse_qs(query).get("m", [""])[0]
            return self._html(render(m))
        if path == "/audit":
            doc = urllib.parse.parse_qs(query).get("doc", [""])[0]
            return self._html(render_audit(doc))
        self.send_response(404); self.end_headers()

    def do_POST(self):
        path, _q = self._stripped()
        if AUTH_MODE == "ms":
            u = self._session_user()
            if not u:
                return self._redirect_login()
            self.user = u
        elif not self._auth():
            return
        form = self._form()
        if (form.get("_csrf", [""])[0]) != CSRF:
            return self._redirect("CSRF 오류 — 새로고침 후 재시도")
        actor = getattr(self, "user", DASH_USER)
        if path == "/ms-login":
            try:
                d = gc.device_code_initiate(CFG)
                _DEVICE.clear(); _DEVICE.update({"device_code": d["device_code"], "user_code": d["user_code"], "verification_uri": d["verification_uri"], "expires_at": time.time() + int(d.get("expires_in", 900))})
                return self._redirect("로그인 코드 발급: %s" % d["user_code"])
            except Exception as e:
                return self._redirect("코드 발급 실패: %s" % type(e).__name__)
        if path == "/ms-login/poll":
            if not _DEVICE.get("device_code"):
                return self._redirect("먼저 코드 받기")
            res = gc.device_code_poll_once(CFG, _DEVICE["device_code"])
            if res["status"] == "ok":
                _DEVICE.clear(); return self._redirect("MS 로그인 완료")
            if res["status"] == "pending":
                return self._redirect("아직 로그인 대기중 — 브라우저에서 코드 입력 후 다시 확인")
            return self._redirect("로그인 오류: %s" % res.get("error"))
        if path == "/ms-logout":
            if AUTH_MODE == "ms":
                return self._logout_session()
            gc.logout(); return self._redirect("로그아웃")
        if path == "/sync":
            try:
                import amaranth_live
                r = amaranth_live.collect()
                return self._redirect("Amaranth 동기화: 생성/갱신 %d, 범위내 문서 %d, 건너뜀 %d" % (r["created"], r["docs_in_scope"], r["skipped"]))
            except Exception as e:
                return self._redirect("Amaranth 동기화 실패: %s" % ((str(e) or type(e).__name__))[:160])
        if path == "/seed":
            doc_id = form.get("doc_id", ["TEST-1"])[0]
            upsert_request({"doc_id": doc_id, "doc_title": form.get("doc_title", [""])[0], "form_name": form.get("doc_title", [""])[0], "applicant_name": form.get("applicant_name", [""])[0], "dept_name": form.get("dept_name", [""])[0], "contents_text": form.get("doc_title", [""])[0]})
            return self._redirect("시드 추가: %s" % doc_id)
        parts = path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "requests":
            doc_id, action = parts[1], parts[2]
            if action == "confirm":
                ok, m = confirm_user(doc_id, form.get("email", [""])[0], actor)
            elif action == "approve":
                ok, m = approve(doc_id, actor)
            elif action == "reject":
                ok, m = reject(doc_id, actor)
            else:
                ok, m = False, "알수없는 액션"
            return self._redirect(m)
        self.send_response(404); self.end_headers()


def _sync_loop():
    import amaranth_live
    time.sleep(5)
    while True:
        try:
            print("[saas-group-approval] amaranth sync:", amaranth_live.collect())
        except Exception as e:
            print("[saas-group-approval] amaranth sync error:", repr(e))
        time.sleep(SYNC_INTERVAL)


def main():
    init_db()
    if SYNC_INTERVAL > 0:
        threading.Thread(target=_sync_loop, daemon=True).start()
        print("[saas-group-approval] amaranth auto-sync every %ds" % SYNC_INTERVAL)
    if not DASH_USERS:
        print("[saas-group-approval] WARNING: 대시보드 자격 미설정 — 인증 비활성(개발용). config/entra.env 의 DASHBOARD_USER/PASS 또는 DASHBOARD_USERS 설정.")
    port = int(CFG.get("DASHBOARD_PORT", "8082"))
    print("[saas-group-approval] listening on http://127.0.0.1:%d  (APPLY=%s)" % (port, APPLY))
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()


if __name__ == "__main__":
    main()
