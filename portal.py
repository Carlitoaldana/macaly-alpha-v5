"""Portal de JC Alpha Edge. Ejecutar con streamlit run portal.py."""
import hashlib
import hmac
import http.client
import json
import logging
import threading
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from html import escape
from zoneinfo import ZoneInfo
from pathlib import Path
import re
import secrets
import sqlite3
import time
import tempfile

import streamlit as st
from streamlit.components.v1 import declare_component

ADMIN_EMAIL = os.getenv("PORTAL_ADMIN_EMAIL", "juancarlosaldana88@gmail.com").strip().casefold()
DB_PATH = Path(os.getenv("PORTAL_DB", "data/portal.sqlite3").strip())
PLAN_SECONDS = 30 * 24 * 60 * 60
MIAMI = ZoneInfo("America/New_York")
EMAIL_PATTERN = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")


@contextmanager
def database():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH)
    try:
        with connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS accounts (
                email TEXT PRIMARY KEY, salt BLOB NOT NULL, password_hash BLOB NOT NULL
            )""")
            connection.execute("""CREATE TABLE IF NOT EXISTS memberships (
                email TEXT PRIMARY KEY, expires_at INTEGER NOT NULL
            )""")
            connection.execute("""CREATE TABLE IF NOT EXISTS portal_sessions (
                digest TEXT PRIMARY KEY, email TEXT NOT NULL,
                expires_at INTEGER NOT NULL, admin_tag TEXT
            )""")
            connection.execute("""CREATE TABLE IF NOT EXISTS password_resets (
                digest TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, expires_at INTEGER NOT NULL
            )""")
            connection.execute("""CREATE TABLE IF NOT EXISTS password_reset_requests (
                email_digest TEXT NOT NULL, requested_at INTEGER NOT NULL
            )""")
            yield connection
    finally:
        connection.close()


SESSION_SECONDS = 30 * 86400
SESSION_BRIDGE = """<!doctype html><meta charset="utf-8"><script>
const key = "jc-alpha-edge-session-v1";
function send(type, data) {
  parent.postMessage({isStreamlitMessage:true,type,...data}, location.origin);
}
window.addEventListener("message", event => {
  if (event.source !== parent || event.origin !== location.origin ||
      event.data.type !== "streamlit:render") return;
  const {request, token} = event.data.args;
  let saved = null;
  try {
    if (token === "") localStorage.removeItem(key);
    else if (typeof token === "string") localStorage.setItem(key, token);
    saved = localStorage.getItem(key);
  } catch (_) {}
  send("streamlit:setComponentValue", {
    dataType:"json",value:{request,token:saved}
  });
});
send("streamlit:componentReady", {apiVersion:1});
send("streamlit:setFrameHeight", {height:0});
</script>"""


def browser_session(token=None):
    directory = Path(tempfile.gettempdir()) / (
        "jc-portal-session-" + hashlib.sha256(SESSION_BRIDGE.encode()).hexdigest()[:16]
    )
    directory.mkdir(exist_ok=True)
    page = directory / "index.html"
    if not page.exists():
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as output:
            output.write(SESSION_BRIDGE.encode())
        os.replace(output.name, page)
    component = declare_component("jc_portal_session", path=str(directory))
    request = st.session_state.get("portal_browser_request", "read")
    result = component(request=request, token=token, key="portal_browser_session", default=None)
    if isinstance(result, dict) and result.get("request") == request:
        return result
    return None


def session_digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def admin_session_tag(token):
    password = os.getenv("PORTAL_ADMIN_PASSWORD", "")
    return hmac.new(password.encode(), token.encode(), hashlib.sha256).hexdigest()


def create_session(email):
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    with database() as db:
        db.execute("DELETE FROM portal_sessions WHERE expires_at <= ?", (now,))
        db.execute("INSERT INTO portal_sessions VALUES (?, ?, ?, ?)", (
            session_digest(token), email, now + SESSION_SECONDS,
            admin_session_tag(token) if email == ADMIN_EMAIL else None,
        ))
    return token


def session_email(token):
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        return None
    with database() as db:
        row = db.execute("""SELECT s.email, s.admin_tag FROM portal_sessions s
            WHERE s.digest = ? AND s.expires_at > ?
            AND (s.email = ? OR EXISTS (SELECT 1 FROM accounts WHERE email = s.email))""",
            (session_digest(token), int(time.time()), ADMIN_EMAIL),
        ).fetchone()
    if row is None:
        return None
    email, tag = row
    if email == ADMIN_EMAIL and (not tag or not hmac.compare_digest(tag, admin_session_tag(token))):
        return None
    return email


def login(email):
    token = create_session(email)
    st.session_state["portal_token"] = token
    st.session_state["portal_cookie_write"] = token
    st.session_state["portal_browser_request"] = secrets.token_hex(12)
    st.rerun()


def logout():
    token = st.session_state.pop("portal_token", None)
    if token:
        with database() as db:
            db.execute("DELETE FROM portal_sessions WHERE digest = ?", (session_digest(token),))
    clear_bot_view()
    st.session_state.pop("admin_view", None)
    st.session_state["portal_cookie_write"] = ""
    st.session_state["portal_browser_request"] = secrets.token_hex(12)
    st.rerun()


def password_hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=64 * 1024**2)


def register(email, password):
    if email == ADMIN_EMAIL or not EMAIL_PATTERN.fullmatch(email) or len(email) > 254:
        return False
    if not 12 <= len(password) <= 256:
        return False
    salt = secrets.token_bytes(16)
    with database() as db:
        result = db.execute(
            'INSERT OR IGNORE INTO accounts VALUES (?, ?, ?)',
            (email, salt, password_hash(password, salt)),
        )
    return result.rowcount == 1


def authenticate(email, password):
    if not 1 <= len(password) <= 256 or len(email) > 254:
        return False
    if email == ADMIN_EMAIL:
        configured = os.getenv("PORTAL_ADMIN_PASSWORD", "")
        return len(configured) >= 24 and hmac.compare_digest(password.encode(), configured.encode())
    with database() as db:
        account = db.execute(
            "SELECT salt, password_hash FROM accounts WHERE email = ?", (email,)
        ).fetchone()
    salt = account[0] if account else bytes(16)
    candidate = password_hash(password, salt)
    return account is not None and hmac.compare_digest(candidate, account[1])


def membership_status(expires_at, now):
    if expires_at is None:
        return "Pendiente"
    if expires_at == 0:
        return "Revocado"
    return "Activo" if expires_at > now else "Vencido"


def change_membership(email, *, activate, now):
    with database() as db:
        db.execute(
            """INSERT INTO memberships (email, expires_at)
               SELECT email, :expiry FROM accounts WHERE email = :email
               ON CONFLICT(email) DO UPDATE SET expires_at =
                   CASE WHEN :activate THEN MAX(memberships.expires_at, :now) + :duration
                        ELSE 0 END""",
            {"email": email, "expiry": now + PLAN_SECONDS if activate else 0,
             "activate": activate, "now": now, "duration": PLAN_SECONDS},
        )


def expiration_label(expires_at):
    return datetime.fromtimestamp(expires_at, timezone.utc).astimezone(MIAMI).strftime("%d/%m/%Y · %I:%M %p")


STYLE = """
<style>
.stApp {background: radial-gradient(ellipse at 50% 9%, #103344 0%, #061225 34%, #030c1b 80%);color:#fff3d5}
header, footer {visibility:hidden}
.block-container {max-width:460px;padding:1.65rem 1.1rem 2.5rem}
.alpha-logo {display:block;width:145px;height:145px;object-fit:contain;margin:0 auto 1rem}
div[data-testid="stForm"] {background:#091a2e;border:1px solid #d7a94e;
 border-radius:20px;padding:1.35rem}
div[data-testid="stForm"] h2 {text-align:center;color:#fff3d5;padding-top:0}
/* Explicit colors override Streamlit's light theme and Safari autofill. */
.stApp [data-testid="stWidgetLabel"],
.stApp [data-testid="stWidgetLabel"] * {
 color:#fff3d5 !important;
}
.stApp [data-testid="stTextInput"] [data-baseweb="input"],
.stApp [data-testid="stTextInput"] [data-baseweb="base-input"],
.stApp [data-testid="stTextInput"] input {
 background-color:#071529 !important;
 color:#fff3d5 !important;
}
.stApp [data-testid="stTextInput"] [data-baseweb="input"] {
 border:1px solid #6a83a3;
}
.stApp [data-testid="stTextInput"] input {
 -webkit-text-fill-color:#fff3d5 !important;
 caret-color:#fff3d5;
}
.stApp [data-testid="stTextInput"] input:-webkit-autofill {
 -webkit-box-shadow:0 0 0 100px #071529 inset;
}
.stApp [data-testid="stTextInput"] button {
 background-color:#071529 !important;
 color:#fff3d5 !important;
}
button[kind="primaryFormSubmit"] {background:#e8b952;color:#071124;border:0;font-weight:750}
div[data-testid="stButton"] button {color:#fff3d5;background:#091a2e;border:1px solid #d7a94e}
.alpha-plan {display:flex;justify-content:space-between;align-items:center;gap:.6rem;
 border:1px solid #d7a94e;border-radius:13px;padding:.8rem 1rem;
 color:#fff3d5;background:#091a2e;font-size:1rem}
.alpha-plan strong {color:#ffda83}
.alpha-payment {background:#091a2e;border:1px solid #d7a94e;border-radius:18px;
 padding:1.15rem;color:#fff3d5}
.alpha-payment h2 {color:#ffda83;font-size:1.2rem;margin:0 0 .85rem;padding:0}
.alpha-payment p {color:#fff3d5;margin:.8rem 0 0;line-height:1.55}
.alpha-payment p strong {color:#ffda83}
.alpha-payment .alpha-plan {border-color:#8e713e}
.alpha-payment .alpha-payment-footer {border-top:1px solid #8e713e;
 padding-top:.75rem;text-align:center;color:#dfd3ba;font-size:.88rem}
 .stApp [data-testid="stExpander"] details {background:#091a2e;border:1px solid #425674;border-radius:14px}
.stApp [data-testid="stExpander"] summary,
.stApp [data-testid="stExpander"] summary * {color:#fff3d5 !important}
.stApp [data-testid="stExpander"] summary {background:#10243b;overflow-wrap:anywhere}
.stApp [data-testid="stExpander"] summary:hover {background:#19334d}
.alpha-member {color:#fff3d5;line-height:1.65;overflow-wrap:anywhere;margin:.25rem 0 .75rem}
.alpha-member strong {color:#ffda83}
.stApp [data-testid="stTextInput"] input::placeholder {
 color:#b1c1d6 !important;-webkit-text-fill-color:#b1c1d6 !important
}

.stApp :is(.st-key-login, .st-key-signup) {
 max-width:390px;margin-inline:auto;width:100%;box-sizing:border-box;
 padding:clamp(12px,4vw,18px);border-radius:15px;border-color:#e5b95f;
}
.stApp :is(.st-key-login, .st-key-signup) [data-testid="stVerticalBlock"] {gap:.55rem}
.stApp :is(.st-key-login, .st-key-signup) h3 {font-size:1.35rem;text-align:center;padding:0 0 .3rem}
.stApp :is(.st-key-login, .st-key-signup) input {font-size:16px;min-height:44px}
.stApp :is(.st-key-login, .st-key-signup) [data-testid="stFormSubmitButton"] button {
 min-height:44px;background:linear-gradient(105deg,#e3ac3d,#ffdb81,#d9a136);
 color:#071124;font-weight:750;
}
.stApp .st-key-portal_account_switch button {min-height:44px;font-weight:700;border-radius:12px}
.alpha-payment h2 {text-align:center}
.alpha-payment .alpha-plan {padding:.55rem 0;border:0;border-top:1px solid #8e713e;
 border-bottom:1px solid #8e713e;border-radius:0;background:transparent;flex-wrap:wrap}
.alpha-payment .alpha-zelle {text-align:center;font-size:.9rem;line-height:1.4}
.alpha-zelle strong {display:block;font-size:1.25rem;letter-spacing:.02em}
.stApp .st-key-admin_navigation {
 box-sizing:border-box;width:min(100%,760px);margin:0 auto .35rem;
 padding:.35rem clamp(.4rem,2vw,.8rem);background:#091426;
 border-bottom:1px solid #33435d;
}
.st-key-admin_navigation [data-testid="stHorizontalBlock"] {
 display:flex;flex-wrap:nowrap;align-items:center;gap:.25rem;
}
.st-key-admin_navigation [data-testid="stColumn"] {flex:1 1 0;min-width:0!important;width:auto!important}
.st-key-admin_navigation [data-testid="stColumn"]:nth-child(2) {flex:1.7 1 0}
.st-key-admin_navigation [data-testid="stColumn"]:last-child {flex:1.25 1 0}
.stApp .st-key-admin_navigation :is([data-testid="stButton"], [data-testid="stElementContainer"]:has(button)) {
 width:100%!important;
}
.stApp .st-key-admin_navigation button {
 width:100%;min-height:44px;padding:.3rem .25rem;
 background:linear-gradient(#294c94,#142958);
 border:1px solid #7790c8;border-radius:5px;color:#edf3ff;
}
.stApp .st-key-admin_navigation button p {
 font:700 clamp(.625rem,2.6vw,.6875rem)/1.2 Arial,sans-serif;
 text-transform:uppercase;color:inherit;text-align:center;
}
.stApp .st-key-admin_navigation button[kind="primary"] {
 color:#efc864;border-color:#efc864;background:linear-gradient(100deg,#5a492a,#1e2540);
}
.stApp .st-key-admin_navigation button:hover {filter:brightness(1.25)}
.stApp .st-key-admin_navigation button:focus-visible {outline:2px solid #efc864;outline-offset:2px}

.st-key-member_account {max-width:410px;margin-inline:auto}
.st-key-member_account h1 {font-size:clamp(1.6rem,6vw,2rem);padding:0}
.jc-membership {background:#0c1b30;border:1px solid #594b34;border-radius:16px;
 padding:1rem 1.05rem;color:#f6eedc}
.jc-membership-status {display:flex;align-items:center;gap:.5rem;margin-bottom:.8rem;
 font-size:.85rem;font-weight:700;color:#8ee2c1}
.jc-membership-status::before {content:"";width:.48rem;height:.48rem;border-radius:50%;background:currentColor}
.jc-membership-inactive .jc-membership-status {color:#efca85;margin:0}
.jc-membership small {display:block;color:#b7c5d9;margin-bottom:.2rem}
.jc-membership strong {font-size:1rem;font-variant-numeric:tabular-nums}
.stApp .st-key-member_open_bot button {min-height:48px;border:1px solid #edc572;
 border-radius:11px;background:linear-gradient(105deg,#dfab43,#f6d17c);color:#091426;font-weight:750}
.stApp .st-key-member_open_bot button:hover {background:#f8d987;color:#091426}
.stApp .st-key-member_logout button {min-height:44px;border:1px solid #465873;border-radius:10px;
 color:#d1dbeb;background:#0b192a}

.stApp .st-key-admin_members [data-testid="stFormSubmitButton"] button {
 background:#e9ba5a!important;color:#081426!important;border:1px solid #e9ba5a;
 font-weight:700;min-height:44px;
}
.stApp .st-key-admin_members [class*="st-key-revoke_"] [data-testid="stFormSubmitButton"] button {
 background:#461e29!important;color:#ffe2e6!important;border-color:#cd808d;
}
.stApp .st-key-admin_members [data-testid="stFormSubmitButton"] button :is(p,span) {color:inherit!important}
.stApp .st-key-admin_members [data-testid="stFormSubmitButton"] button:focus-visible {
 outline:2px solid #f7d991;outline-offset:2px;
}
.jc-admin-confirmation {background:#102c29;color:#d3f8e9;border:1px solid #427564;
 border-radius:10px;padding:.75rem 1rem}
</style>
"""

def show_payment_details():
    st.markdown(
        """
        <section class="alpha-payment" aria-labelledby="alpha-payment-heading">
          <h2 id="alpha-payment-heading">Plan y activación</h2>
          <div class="alpha-plan"><span>Plan mensual</span><strong>$35 USD al mes</strong></div>
          <p class="alpha-zelle">Pago únicamente por Zelle<strong>786-488-5206</strong></p>
          <p class="alpha-payment-footer">Activación manual tras confirmar el pago</p>
        </section>
        """,
        unsafe_allow_html=True,
    )


def show_admin():
    st.title("Administración")
    query = st.text_input("Buscar por correo", placeholder="Escribe parte del correo").strip().casefold()
    with database() as db:
        members = db.execute(
            """SELECT a.email, m.expires_at FROM accounts a
               LEFT JOIN memberships m ON a.email = m.email ORDER BY a.email"""
        ).fetchall()
    st.write(f"Cuentas registradas: {len(members)}")
    if message := st.session_state.pop("membership_feedback", None):
        st.markdown(f'<div class="jc-admin-confirmation" role="status">{escape(message)}</div>',
                    unsafe_allow_html=True)

    matches = [(email, expiry) for email, expiry in members if query in email]
    if not matches:
        st.write("No hay cuentas que coincidan." if query else "Todavía no hay clientes registrados.")

    now = int(time.time())
    for email, expiry in matches:
        status = membership_status(expiry, now)
        label = f"{email} · {status}"
        with st.expander(escape(label)):
            dates = ""
            if expiry:
                days = max(0, (expiry - now + 86399) // 86400)
                dates = f"<br><strong>Vencimiento:</strong> {expiration_label(expiry)} (Miami)<br><strong>Días restantes:</strong> {days}"
            st.markdown(f'<div class="alpha-member"><strong>Estado:</strong> {status}{dates}</div>',
                        unsafe_allow_html=True)
            with st.form(f"renew_{email}"):
                paid = st.checkbox("Confirmé el pago de $35 USD por Zelle")
                renew = st.form_submit_button("Activar / renovar 30 días", use_container_width=True)
            if renew:
                if not paid:
                    st.error("Confirma el pago para activar o renovar el acceso.")
                else:
                    change_membership(email, activate=True, now=int(time.time()))
                    st.session_state["membership_feedback"] = "Se agregaron 30 días de acceso."
                    st.rerun()
            if status == "Activo":
                with st.form(f"revoke_{email}"):
                    confirmed = st.checkbox("Confirmo que deseo revocar el acceso")
                    revoke = st.form_submit_button("Revocar acceso", use_container_width=True)
                if revoke:
                    if not confirmed:
                        st.error("Marca la confirmación para revocar el acceso.")
                    else:
                        change_membership(email, activate=False, now=int(time.time()))
                        st.session_state["membership_feedback"] = "Acceso revocado."
                        st.rerun()


def membership_expiry(email):
    with database() as db:
        row = db.execute("SELECT expires_at FROM memberships WHERE email = ?", (email,)).fetchone()
    return row[0] if row else None


def member_has_access(email):
    try:
        return membership_status(membership_expiry(email), int(time.time())) == "Activo"
    except (OSError, sqlite3.Error):
        return False


def member_bot_path(email):
    member_id = hashlib.sha256(email.encode()).hexdigest()
    return DB_PATH.resolve().parent / "bots" / member_id / "alpha.sqlite3"


@st.fragment(run_every="5s")
def show_member(email):
    expiry = membership_expiry(email)
    status = membership_status(expiry, int(time.time()))
    if status == "Activo":
        st.markdown(
            f'<section class="jc-membership" aria-label="Estado de la membresía">'
            f'<div class="jc-membership-status">Plan activo</div>'
            f'<small>Vence · hora de Miami</small><strong>{expiration_label(expiry)}</strong></section>',
            unsafe_allow_html=True,
        )
        if st.button("Abrir mi bot", type="primary", key="member_open_bot", use_container_width=True):
            st.session_state["portal_bot_open"] = True
            st.rerun()
    else:
        st.markdown(
            f'<section class="jc-membership jc-membership-inactive" aria-label="Estado de la membresía">'
            f'<div class="jc-membership-status">Acceso {status.lower()}</div></section>',
            unsafe_allow_html=True,
        )
        show_payment_details()


def clear_bot_view():
    for key in ("portal_bot_open", "alpha_controller", "alpha_reply"):
        st.session_state.pop(key, None)


def render_member_bot(email):
    if not st.session_state.get("portal_bot_open") or not member_has_access(email):
        clear_bot_view()
        return False
    if st.button("Volver a mi cuenta"):
        clear_bot_view()
        st.rerun()
    import alpha_bot
    alpha_bot.streamlit_main(
        db_path=member_bot_path(email),
        access_allowed=lambda: member_has_access(email),
        session_allowed=lambda: session_email(st.session_state.get("portal_token")) == email,
    )
    return True


def select_admin_view(view):
    st.session_state["admin_view"] = view


def show_admin_portal(email):
    view = st.session_state.get("admin_view", "Mi bot")
    with st.container(key="admin_navigation"):
        bot_column, users_column, logout_column = st.columns((1, 1.7, 1.25))
        with bot_column:
            st.button("Mi bot", key="admin_bot_button", use_container_width=True,
                      type="primary" if view == "Mi bot" else "secondary",
                      on_click=select_admin_view, args=("Mi bot",))
        with users_column:
            st.button("Administrar usuarios", key="admin_users_button", use_container_width=True,
                      type="primary" if view == "Administrar usuarios" else "secondary",
                      on_click=select_admin_view, args=("Administrar usuarios",))
        with logout_column:
            if st.button("Cerrar sesión", key="admin_logout", use_container_width=True):
                logout()
    if view == "Mi bot":
        try:
            import alpha_bot
        except ModuleNotFoundError as exc:
            if exc.name != "alpha_bot":
                raise
            st.error("Falta el archivo alpha_bot.py en el despliegue.")
            return
        alpha_bot.streamlit_main(
            db_path=member_bot_path(email),
            session_allowed=lambda: session_email(st.session_state.get("portal_token")) == email,
        )
    else:
        with st.container(key="admin_members"):
            show_admin()



RESET_SECONDS = 30 * 60
RESET_ORIGIN = "https://cooperative-empathy-production-05ce6431.up.railway.app"
RESET_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


def send_reset_email(email, token, api_key, sender):
    link = f"{RESET_ORIGIN}/?recuperar={token}"
    body = json.dumps({
        "from": sender, "to": [email], "subject": "Recupera tu contraseña de JC Alpha Edge",
        "text": f"Abre este enlace en los próximos 30 minutos para cambiar tu contraseña:\n\n{link}\n\n"
                "Si no solicitaste este cambio, puedes ignorar el mensaje.",
    }).encode()
    connection = http.client.HTTPSConnection("api.resend.com", timeout=10)
    try:
        connection.request("POST", "/emails", body, {
            "Authorization": f"Bearer {api_key}", "Content-Type": "application/json",
        })
        if not 200 <= connection.getresponse().status < 300:
            raise OSError("El proveedor rechazó el envío de recuperación.")
    finally:
        connection.close()


def deliver_reset_email(email, token, api_key, sender):
    try:
        send_reset_email(email, token, api_key, sender)
    except (OSError, ValueError, http.client.HTTPException):
        logging.getLogger(__name__).warning("Falló el envío de un correo de recuperación.")


def request_password_reset(email, api_key, sender):
    if len(email) > 254 or not EMAIL_PATTERN.fullmatch(email):
        return
    now = int(time.time())
    email_digest = session_digest(email)
    token = secrets.token_urlsafe(32)
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM password_reset_requests WHERE requested_at <= ?", (now - 3600,))
        db.execute("DELETE FROM password_resets WHERE expires_at <= ?", (now,))
        count, last = db.execute(
            "SELECT COUNT(*), MAX(requested_at) FROM password_reset_requests WHERE email_digest = ?",
            (email_digest,),
        ).fetchone()
        if count >= 3 or (last is not None and last > now - 60):
            return
        db.execute("INSERT INTO password_reset_requests VALUES (?, ?)", (email_digest, now))
        account = db.execute("SELECT email FROM accounts WHERE email = ?", (email,)).fetchone()
        if account is None or email == ADMIN_EMAIL:
            return
        db.execute("DELETE FROM password_resets WHERE email = ?", (email,))
        db.execute("INSERT INTO password_resets VALUES (?, ?, ?)",
                   (session_digest(token), email, now + RESET_SECONDS))
    threading.Thread(target=deliver_reset_email, args=(email, token, api_key, sender), daemon=True).start()


def reset_password(token, password):
    if not RESET_TOKEN.fullmatch(token) or not 12 <= len(password) <= 256:
        return False
    digest = session_digest(token)
    with database() as db:
        reset = db.execute("SELECT email FROM password_resets WHERE digest = ? AND expires_at > ?",
                           (digest, int(time.time()))).fetchone()
    if reset is None or reset[0] == ADMIN_EMAIL:
        return False
    email = reset[0]
    salt = secrets.token_bytes(16)
    hashed = password_hash(password, salt)
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        consumed = db.execute("DELETE FROM password_resets WHERE digest = ? AND expires_at > ?",
                              (digest, int(time.time())))
        if consumed.rowcount != 1:
            return False
        changed = db.execute("UPDATE accounts SET salt = ?, password_hash = ? WHERE email = ?",
                             (salt, hashed, email))
        if changed.rowcount != 1:
            return False
        db.execute("DELETE FROM portal_sessions WHERE email = ?", (email,))
    return True


def show_password_recovery():
    if "recuperar" in st.query_params:
        st.session_state["portal_reset_token"] = st.query_params["recuperar"]
        del st.query_params["recuperar"]
    token = st.session_state.get("portal_reset_token")
    if token is None and not st.session_state.get("portal_forgot"):
        return False
    if token is not None:
        with st.form("password_reset", clear_on_submit=True):
            st.subheader("Crear nueva contraseña")
            password = st.text_input("Nueva contraseña", type="password", max_chars=256)
            confirmation = st.text_input("Repite la contraseña", type="password", max_chars=256)
            st.caption("Usa al menos 12 caracteres.")
            submitted = st.form_submit_button("Guardar contraseña", type="primary", use_container_width=True)
        if submitted:
            if password != confirmation or len(password) < 12:
                st.error("Las contraseñas deben coincidir y tener al menos 12 caracteres.")
            elif reset_password(token, password):
                st.session_state.pop("portal_reset_token", None)
                st.session_state.pop("portal_forgot", None)
                st.session_state["portal_reset_done"] = True
                logout()
            else:
                st.error("El enlace venció o ya se usó. Solicita otro.")
        if st.button("Solicitar otro enlace"):
            st.session_state.pop("portal_reset_token", None)
            st.session_state["portal_forgot"] = True
            st.rerun()
    else:
        api_key = os.getenv("RESEND_API_KEY", "").strip()
        sender = os.getenv("PORTAL_RESET_FROM", "").strip()
        if api_key and sender:
            with st.form("password_recovery", clear_on_submit=True):
                st.subheader("Recuperar contraseña")
                address = st.text_input("Correo electrónico", max_chars=254).strip().casefold()
                submitted = st.form_submit_button("Enviar enlace", type="primary", use_container_width=True)
            if submitted:
                request_password_reset(address, api_key, sender)
                st.info("Si el correo corresponde a una cuenta, recibirás un enlace. Revisa también el correo no deseado.")
        else:
            st.info("El envío de correos de recuperación aún no está configurado.")
    if st.button("Volver al inicio de sesión"):
        st.session_state.pop("portal_reset_token", None)
        st.session_state.pop("portal_forgot", None)
        st.rerun()
    return True


def show_portal():
    st.set_page_config(page_title="JC Alpha Edge", layout="centered")
    st.markdown(STYLE, unsafe_allow_html=True)
    secret = st.session_state.get("portal_cookie_write")
    browser = browser_session(secret)
    if browser is not None:
        if secret is None and "portal_token" not in st.session_state:
            st.session_state["portal_token"] = browser.get("token")
        st.session_state.pop("portal_cookie_write", None)
    if show_password_recovery():
        return
    email = session_email(st.session_state.get("portal_token"))
    if email == ADMIN_EMAIL:
        show_admin_portal(email)
        return
    if email and render_member_bot(email):
        return
    st.markdown(f'<img class="alpha-logo" src="data:image/webp;base64,{EMBLEM}" alt="JC Alpha Edge">', unsafe_allow_html=True)
    if email:
        with st.container(key="member_account"):
            st.title("Mi cuenta")
            show_member(email)
            if st.button("Cerrar sesión", key="member_logout", use_container_width=True):
                logout()
        return

    if st.session_state.pop("portal_reset_done", False):
        st.success("Contraseña guardada correctamente. Ya puedes iniciar sesión.")
    signing_up = st.session_state.get("portal_signup", False)
    with st.form("signup" if signing_up else "login", clear_on_submit=True):
        st.subheader("Crear cuenta" if signing_up else "Iniciar sesión")
        address = st.text_input("Correo electrónico", max_chars=254).strip().casefold()
        password = st.text_input("Contraseña", type="password", max_chars=256)
        if signing_up:
            st.caption("Usa al menos 12 caracteres.")
        submitted = st.form_submit_button(
            "Crear cuenta" if signing_up else "Entrar", type="primary", use_container_width=True
        )
        if submitted:
            if signing_up:
                if register(address, password):
                    login(address)
                st.error("No se pudo crear la cuenta. Revisa el correo y la contraseña.")
            elif authenticate(address, password):
                login(address)
            else:
                st.error("Correo o contraseña incorrectos.")
    if not signing_up and st.button("Olvidé mi contraseña", use_container_width=True):
        st.session_state["portal_forgot"] = True
        st.rerun()
    if st.button("Volver a iniciar sesión" if signing_up else "Crear cuenta",
                 key="portal_account_switch", use_container_width=True):
        st.session_state["portal_signup"] = not signing_up
        st.rerun()
    show_payment_details()


EMBLEM = (
    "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"
    "rSrByGkb7H/hdR/7/t8XPxJZ4NL7b/7Jp1534SEbTcdI0UoDJmxFgqoGLHuFWWtvd9BJz7r8LR/89Nd//Os//+uORYsXL7zrzjvv"
    "vOXvf/r1j77+6fe9/qXnHb3vlquujGUHrTQIJoIlqKoKRi/VlKmz582bM3P69OkrTVbBqEVVNQgmnEUk6DJDECy3SNBlBhFMiMsy"
    "Q5BnxP+0KyL/xe///f8lAVZQOCDGggAAEDkBnQEqgAGAAT4xFIhCoiEhFjqV4CADBLM3fhksNOAMgBsPRr/ifyx7e7jnhP7/+2v+"
    "A92Otf2L+w/5X/Sf3H9zPkh/t++3qj/r+fL5j+y/8n+9f5P9p/mv/ev9j/f/8d8G/z//yP8T+8/0BfqT/zv7f/ifaz/YD3OfuN/y"
    "P7L/u/gJ/YP8l/6v9b+//zG/5v/1/4T3Xf3b/Yf+L/Nf7v5CP6R/ff+t+eHxtf//3J/3F//HuG/1f/I/9z1z//p/tP+F///o//rX"
    "+1/+X/D/4H/3+hj+g/2//u/th///+n9AH/j9QD/pf//3R/4B+93dY/1D8Xf2J+Vfxf+M/vn9//Yv+7emv4r9F/df7r/mf9H/b//n"
    "/wfkk0X9d3+5/ofVH+Rfb/8b/cf8x/uf8B+4fy3/uP8n+5X+S9Tfzb+A/3v+Q/d3/D/IL+P/zP/Df2P9sP75+4P1WfR/8H8xvMB1"
    "7/Yf9L/W+wd7W/Rv8h/g/81/xP8F+83uE/5fo19n/9J91n2A/z/+of5z+7/ud/gf/5/1vwz/M/7bxdvwv/U9gL+U/1r/Qf4L/Uf+"
    "P/G////7fi5/I/8n/H/7X/6f6v//++j8z/un/E/xH+W/+v+f///4FfyX+k/5/+6f5D/v/43////H7if+X+ev0W/cH/oe57+tf++/"
    "OVIPUSHbRDz3qbAQqNpDdHqJDtojwrufQ90wipvwmwfmFjhyN+JRiZqZB+40CZRwoIqOzy/ucfDJSipvBw/zyEUUmzwXhd9AXNTa"
    "9wIXSG6PUSHbOon4OG8Dvw5WnA57/C3HcI///8vLJW/hyfitN2PnoM/bJI2DAo72vAw4X6l+GurwGJQg6P9pmIeMEqqnEL/yccBn"
    "UAdIbo9RHFPB99Vqak4RFyXpr+xfAqBF/5Oozn5yuZwXpGzNrVfTex5SPptxsdkGYMPVH/NWkaJMuba0o1Ykb/GPkeSmZfWvvmEQ"
    "BOcVyzI8K7nkA21yUIcLBJnnZv0yDac9+DL5Ftlg1MTy3Zj3OZ093/88+a4VGDc2y+HarPHidsQytQabU0AomgIJ3u1hM6rw1qKK"
    "c6AG4CeOVIJx6ab1NnqS8QlA3E/xXaR+pjxBOFkrpGl4ib7sQSZTgXL7qjrR1aeIVx8vJPKmszgYiEbsb/X1l2kVFp2avEEJU7SA"
    "9urYGxtEbw620Oxr6TUCA+3gbk7Ydnprv2Oz87rekX28Xf5256zzfTLBIQOkLiYUa9Smj8MmDVE3apsx4HRsxGFanoYYylPuRHaB"
    "WYvToou17SEEn5X3dWNo5dH2NttWYNGwiOtTZ8QvoP2rDhF3hTopanXjIi6ieS2o1GMcQWdR8CpWMU0p8Nx6xvsFmeLmQV6rjjZr"
    "DClfhoDPB5ogfmY8WJHgw6csacPYq2YoV/spI48WQTM9/gOwxVxUZBjwYxXgo+dEyw62+87gbvtmCThZ4AzI8SYzockVQlJ1+qQK"
    "ahJsVqNK6eYMU8Pu8MeUtHGnimWuXz4gZjGPt6G21fQADIDfWM8sqDjhWSf5sCFfMIIGa4UOObuCxvAprU3HuMlNT64B6Jue5Z3E"
    "snTlmrCYIGGtF82XEsLxFjl3mvd3gvy0Gtrdzx0JfkUiIGPSSyef478I1ZDVQuvcp2ZRL/S8YAoe1Vzc3i5Zk7+CwQq+IMJtRrnb"
    "TJC7SVoVde05ukkWFlCOXSnaEfgALTmykuW1E+21O952DXxSJsKtyLbpbLI1J/djpTYr42T/J2bH3VNhk9oFlWT6z+88socKoJXe"
    "cCVhPH4UVYuB8OuB9QXFjvsah7uA22Yi6zLTX7r4BFGbxZe+4D9q55tWfj3YxHz3nMfY+IbxJq4oYVgTeOZXud/YhoWDPdK0Zz/T"
    "cLiNZAx8pCqacr30uXbDY3YDWrxjHb93ArNNYEGkASO9h2YSXghBBB3mwf3hDOqprP8wSBmf1pfGhqSjNZ/ubZg1rXxlUToPQL/m"
    "ONtyOtBf0woxqlQRrPn0YMeUSson626B3C6s+p2Tz3+XmsNHyFJSaN+t8wQgBMiI1DtJ5MzFgbOvqcoy6jH3aNujdhKQ8///8u20"
    "X0ijmBbSm1R3kY3YTxqocVUb+/FVUKC8B5TMFvcOMuvK7mphrOFuegQBYuEw02LCWpeAeIgKh2HMaSvAx0a6bVmN8G3YEQDCavjI"
    "cQS+Hs6HlRg27nY+zad70BBzXIB3O7rgYNkJo/zkHtY6ATI1i5HRsixmnJ4/tRv76+7gjxGN4LbC6UMWI73LrCf+cuoXtsvgZqP4"
    "rHb55UYa4UZ3viRTeCHwRbDgZmAmpsdkuLHqVKVncbCFjeytcABV/mlM+RA8RbJmbQdtjPXbhYDlkRZUj9Lh7UbTmAKSIRg+1gaH"
    "hUsztZxU3JZrZvAD/3yWTq1wmb392+HVT7rY0U1DNB7lAhE+iZmVIhlZg5pevHyPHxumLS1Waxn04KpxBlM1jVpCqrQnJ4x6lB8B"
    "9DBfzz1ZU8doqYlWpbfzyCgiXYzux//gEfWFpo2RqwQBIF4qgp7+g0uwERSVvZhUNB6Vs4Rh3HKw+zesxuUPzt2Tv7hmY7i9edLa"
    "Ve4XBm5cP/McK48OFIhNh8Q8eE2R5lhE5eafDoGaamXma8qNVf6A9G6+082S8csnQnuLhxjGSrMfRxPiCpgK3e+Pqtow11mkjeeJ"
    "sS053Za9mt9S8T1enEbSgF0kLxYufxjHVmwkKUXgx77NZhcmeDo6T+WH9xxtJ2+f580ev2oiohkenRuu0Q9nLi9fV4r0sIpEsPRK"
    "42FpEVfcz276QSc2SMQOrCQvV6ez1A8BoHyQJ7xbRsKMCegmCyVsNKChjcbOL22+LnP5D2TCZp3aV2OxN3ZWdiyEW0mLTkSUrYq5"
    "wARUgs9MXVOgJ/9lxTn6u3+GMhZ0LCmBl6JlyO7V8avt8LUuQTWWAgv33ohSio6l0dNnxPMMkn7ryS1kFks2Ru1hq/SIJDtnmfU3"
    "TAQ6fGSSLwja+UErbQCPi75S/kS2fKgzwi8D55zbbEI+0WL+K79l+njQu9FmuSWi4WlNMnNx7SRvOGl+f5+TiSDvW/fBwp46m4Ls"
    "luHNiq+LIBQNhHCkUr30A94K1d2NQPgV9cWrvkV7M2v//9IVrVvto/96K+wVRwbXdyw3ady0jtwiNP8woblukRSk49c2LZRiG02/"
    "IQkdPc6QwxnnD3W1uA+1ew0nsFtcxCpZjHcwKR3Pvp48gOA7k6jYkbH17GDsE7/uohXXDnN2UPUSHbRHhaJUv8D33rzXR6/o4RPN"
    "F9PFy04Bf8bXYQvF+xXkiYQXqWiMFS+2NOdh/qyb338Ul9XUTR8HX0H+f5hQ3R6iQ7Utvp+ozG/zChujyQAA/vxxoFc6BDQ1ILcZ"
    "ZnOK5oc+llP/9nmNx6Uh953///nXxa2g87XgTaAOj7U5y7bFBRtV1GFdtr/TCK5UQAAAAr4iLhGUWiBTc/Z0yC4kdFIRbKMJdVg7"
    "1tVVsnxIeG4Dr/5VVeS+qRj7zHsPn/U37eShFfaL6ayU4Wa1N1HJTz5QitIKoe1PkjHA0XU7CjIKCP/4X+fTxYFBFSa/PWJ73Wnn"
    "FQFy658fZEiUTc1Pc3vCIfp+47qcbuk9qNxNFFge1aTxT38hi5j6MEbIvIQRwUU+6DmYQzCHymZYhjwpDpAI2Qem3hC0LR8FweJc"
    "u8eAq3mpTpex4D7qb6Va29wtIlccZ8sJxU4YdMtkU313GVzbXxhqYISR9+6c+ojMmoF1Ydx21mJpr3DObUulBJHRJb6hwkvSn6eN"
    "aLAKjvOIj9F80QcAiGit3gMJPqJhqJtCrYlps2tdVlaqVf8XZhlNNi1RP2w/hhfS/NYf7be4DQGna/+58ErrubB2V0VaNWp2w94d"
    "hVPg+01SjY3f+YN+NrafxeiE0DXX7lPmOduvbGGfEFh4fpak0u0EzT7cWaLjmyhPrCNo8ItqWVkOpHkAyFLso01RzO3h+iRj5a29"
    "deExMe98tGaMYqDr/0uHn276+yj7b3wcLeDUYGqCkwmYaqwXK2opNI0kXLfQBM1xbED9GpHPsH9IjvfpJsyEZEELYwbpjikzNOwA"
    "K+HFswoPfb8U9IWArF66/wf07Pn6mOW6ulY45lhWcl9gFN7MKseLZ6Y3TTnSrMze9iOH3/E+5uZvh7keoNkXaI5+JBNO4JBcCbBM"
    "0yNRjXDJ5J8VjPCSxqVF0jb2epFYc+MfVTj8i/HZmKp0wY9VjywzFaV/u2dSjTzOkq+WOZwY2lkDlWDvBr8OWE76D/3xK20Zd80t"
    "Zv1o81dqgQFfqq0kgvi7RStENTrTUSKDp4KR7hlopLuJSHf0vLTFgh1Kt/AqX6dFoeYXVjKYynhE1vC1vu1UVw6LjJjfD9kOfsjc"
    "lFmjYYqNCcVEXvxb716xdkhSV3j5U7DICASxFX92ALVzeyJQsRocjgmUUeT44iD1wUXrT0iLVZjKmB0lXdcMWrSmdwajgpO0U4Cq"
    "hmzH5ijeN9xql85EGbuBi2CmVjKvXTYlKYUIPawuTVkiu2bNWD+hc6uy7LAkIq5lLJCX3IDZ9H0M2m0PKHd5XCkr4AxzliT4eqcw"
    "ZCQiUJ6ktTVB4OEPUEBhNlvkQVwWNoF5HM6HCCBoR4hBI7Qwvk0OTn4OoIjk6DyINlCahUSwgzNOcBgRyQO8T2vR9DwIrW6jqhfj"
    "zBSqTFCjFNz3HDrWwSDLuFkws6llwmqC+z1FcgMx33upRrGFcTQAAQ6eFUIlIXwKKmfjoNsEhKdP4n+0bKQV92NR0z2U6zCU425+"
    "7S02ItTlX68zMv9aDJRtz/icNRnmcT+FpkJfGOpbxt29nWBFyTFWCE48KPYUgU4Vsmehbz+oGD0e20STj+qDuz4RyLsQjdjZCm1s"
    "m9XTHNOtjqwc+OBwfwsb+4zhQyG2IUoptyeP+rBps+Eg3CAJ/bm0XuxrQCS5Y2juC4AJDAAq+obvOoXCv3vajKgAg7g4V7e0Z1mB"
    "2/Q/L7IHlX4AiKV8fOtJEeyRMtfC1Jbv+S3QTv5NcuqI30HQuUYzSDWtctfO2zIAJDouzdlJBNvqkFVNpuzQcAVFpajbqouVlwxu"
    "HsaCe/PSw15JWcX1Y+MxtIAllh+XhQDmbQS6tO8H2Pc48O479uyxd5vvDFKxC6C6IlSFgCPSIcNR/kUuoDziHezen55j0WUMVE6G"
    "4X4XzNSEkrKy8IDL7qrSbRKUpyydN61FxqbvYgQu8G56h6ako42FSy26Mz7LiLQpDLuHmp/DvSMJ9RXKr+tzeLDWLZhaBgLVwEzp"
    "2gRBwLBfWaWo7l7/K6CQXSve8wiPebVcDS9rFi//jjdUQIFSQ61LXy0vwiohDXg1q9KVmTBetVuVYca7AgVAV3j/OQj2q+ZhALNY"
    "qxkDbAcirA8B2MjmTD1DLFIkQSBOqMkJiJIbAMXHEgrQrqEcYP+UouDNIaz0NGcZhrr3FcL1qYx5/4ZQfHmiJu9CtMjJk5CBm90T"
    "hq5QbjUn46b4b1qW/gTnWVbrxRrvyIOg8DdaDh8jytBnSNLMHSJhf9WaEmrTFPGGa4dkFqyJRNjYkJd4VEqEgebiHVcd++iWNU/b"
    "92c2LRTNrPSPtHGk673bUpeMuBa69/cUttCbqcpKoe07ovA4Lr9FAXosJHr8nzXIpKCXQ2/W9Z3R9g4QDzgj3pmLUtNU+um7dSKy"
    "yxhSJV/JETACX5iIH2Hq683BHtUv647q8Dvb/QRMT+2T20SzyH89Rn1aFRwqd7MJqZ3rN9Z3+tZf35NtioTuJBP6RZbzHIca29oo"
    "FHIcbfKx8pjvkqe3wCpbBhOGmcuNH/wYeudcxirCL34jq9ha1oFynBA/tQ60u80yyxeWcTPHmjVKwBD7ltX9i37Z2mSVzSkL3JqQ"
    "XIEJAyMcDvjlRDS1RsjFyJ5/hzzDmQDKlLRNVD5ZnNIZYw7uFxxaso7zEhR1HNj3TtSxh2Fqppk8Y0O2snA1JAe1q7eJL5DQi29J"
    "EnvqrmNPJHtf6cb+VPMU4FntlywIzZE7BuYOU851KGxa0+VeGlPwZs7qHrDgk1Q42vX1ZRiILd8JJ27yn/EtHMJHhwnqbeieU2Sl"
    "7LVkhymtI3CHBVff+hnc8P27RJAyf7zwsBBGzaCdIqNWBapzQd3y8ZgrLf86QRARaH14HJoASr+DIB+x/MyfBAhCn8EXnr2agXuh"
    "TSO9MyPcWWZOKTEI8Tsvhz9+D5NC9BWEnVFVXYW7m84vtNGI8zIqiwBqxPBj4/4gDQ9Et6zFd1BHhId77b8yJRvgt/Gjdpd5LfGy"
    "4ETs6udoyYNrwAUkCMf6qYGAiTfPGJK2xZ/Uo0qtPzni/5mC0imITXOuuYPlVIk4Dpvzctnw4w24XZd0cqizzk14bjFvKfjF67VL"
    "ONBZp/CH4AI+GUUx6iDfI8Q8ZbLw5Ot7Aol8kND9mNQEqugPjH9NaNcs1c4TeXKijNLjWWRHD7pogPPS6WLs4GzzEzITIK7dZY0s"
    "7rPvWKsre3PeBFQeVkqJ1TEO4zekaU+WPDT6JF/N4RFrczi4kC34+bTT2Sl58K/nNSGzK3AAObjbg5Aw1bR88uzZ8+JSHAo2yab5"
    "bWWgj4QgROjyFS+PXXF8d3Ij5WCfONMOSEZ9B2X9p053WWg3V4dvKQG/OANI5V/XJoIEh5XfXWiSv8xEP8Jd+iJV62hfIcZ9q6ed"
    "73z3jhLDe76i2OLjMGsDdLHeFxUTthAt+juGg1WqXjSdN6UwdsVDRl88P83tssUQNMmVtWXNv/daTvix7A43kdqQzYiZJzNEUWSX"
    "H/WILOgJWe0aYqvCP/VjWaQEkDvBSjk/IEdv8D4cvN4NoF1KOgRdVGrf0kYIJOuV/UHnE1V71Qc5zLdf35+yqBLSCV2TaV+irRBc"
    "6BfFmip0azrCJFO88t1n9r4avxZMBZYiQvE4AjaJzySaKDO7fuD+OwkblRo+O2geRC9vbZjV6VRNrwBMJ5VxUTPqLLS1mS549Ax2"
    "2kAfmcYc/xjkwoIZVtec8TuiCO3AB4fUY8MTPveEWtsACKWXpsP74nKCuRoe2GuUBt7PRvBExDNzkYl2hjvcBrAJo39DvgkzPZir"
    "V96Hz5OuXLkXynSDVMO4jW5rnh+W+Cdgr8Wg/SHFSvWGoCuyPX9OBBxnORIOn8MHsMHjXoojsnG5QZCCW/IgJYOI3a0U+yEiscgX"
    "fidW74yyvVeaplsaa+BBSljH8MYiV9nDZTCR0axlrXRfVRBzFmaA4xQEHQyJo0ldqQEIsgw1f9c+mkZoOQSWLHDVb8vtloq5qPNb"
    "Mky7o/F4AZVv9+eLzuJgKn7d2Xnny878i1TBAuRcwQipoShH+fV39/uGKP+5BEoxfx9PHESEGlm6qQojbEepaWpiiVvdkrcoLN2P"
    "eM1NdwX5uF+e13/2UONxu7yM65fWctd5mFEGLDlWStCUMPthFKSaQlky5ZQ4jEGfTw/Mt7WQy7WIO+Yur2i+Pwc42OOokXbD0Xld"
    "isszPG2gEgdetg05KVI1QPn+4Dl+LeeiCvBPGoM5hQZqALZ6WHMD8VuEvK6+XQg6/KY3tIWam+FZUgAHF5Ge+YnFFGAF8xPmOZjH"
    "Mhvo2si9yszrwEgucZnaqOPkf9ZjANizkKuf53B/5Foe2/GIb00KwwmPameIh+IXPQ15GEL2FAuYtuupm0euU/prqk+UFyF9sxjJ"
    "I/6y980tOukr7E3VPymgzsRhxxDfJpSy6y1+iRFUbFJqiBvQepZY+TRlUA7Htnhq0co+i4mROVglet9vd+VjY2t16pj16zEKtW4F"
    "ZxpnN4djFKs/DqAF6W1JbS/ve7I0dQbhljNGuOB3ECBfa0rWcFJ4DT9e/6NSppMoPdRtWfFEUtsILK7U168MeHiV4icFPqEL2e0k"
    "K6TPaOmj401t7IAyab4AQy/j4KufNmrT6qmjgm6g96E93/MTtXenQSiaiPF7kUFbtkpJrAr2aOtCjRte5mxHkf9WgxY56vutA3tL"
    "uJ+x8oQfH8in1BOM3GgbSFcXFjTD2noJSBpZaTUKJAjq8XiGE4vFRVs19CmfTKWjD+W1YEJqeiqDkO9/IS5V9TPp5/SKM6xTUSaW"
    "4OkdzWnExIkCk9W8/tbfVwjbKKkcCzAa/sS3/R7/HC/TsRcuCdQj9yjvSiBsZ20FepL+w2/JK1REbnqEuZrzUs8nu9qeZftIlwEe"
    "XvRKhbw5fy8Y/YErx0I4ubTyEUmV1hCMcHtXW/IJ/CvfqBoQhr3aU+VqhGs4diMudKqYi3Eb0U26Cw4CVrcWXg2iKZjOXlk8oZyz"
    "RxCiVLl/vTFsnheNMwYekOAU2u6phUAi4TnUhDwQViLBGi8xDjNJgp+IFsYI6oYetMpUW0lRRuVM0hwhmyIjZCp5WIIhPLYfEgH9"
    "iDt1dtHtz+EsqtQubh5DIP246SAsGbGgo7ciw4zfxxdVTTaJcA87LD4btnJckbsFXt88EL/Y2yjX6Lzk6ujMXRI+xLil2TLTu0Jw"
    "W2koWKmB5w1uKu5EqOasYGX2B5zxT5H0e6iE56R4UX24KuchsvKGTtZERmMBJsHP2IoUCMB5ryKG0oeG4ozkj9uCv5aKje5n45//"
    "TRTRzDfBLo+gyvjSUzD6yN5jJwlVvGYYPOrLLOTzfKYaRsKtGOetlml7zyqbyAaj6WJPYIXsOXi/j34wK00qzbxpm3wYp7XsJrta"
    "T22VjXKU+2yFNuwtJ+NO09fAtA76KaaeDWOGEiBNoDsy7TPL5kW/WmR1j/47Pwp/PA6bRRdTjreKCzc3nviBi5ORMKgO0wvRZ28V"
    "GpLHBz1Kq0oDYrg9m4S6HUWo4d2bNqcKnjj0TOAr7hUkgJ8rwARAcp0t9XODH1sojaZunZBwVYguMkPeFfx4AiwpC+KX9mbONO1E"
    "9Oe27a9sCjjGG+ad7gN2addmD8PWevhTmGxyPeTXuyEpmuvt9NLl4AOKMzVPnesGKLsaXnTbGGQ85jfjY+juB/wiWJY8nkMrVd4P"
    "1EgyVpPdIdrAabLhuJwlYhspP4DSS4m1T94NaBrXZWJyxb/eVMUBJ1suyG3alcccBgF8eaR5l9XhUKL3EF5JUO8014Df0YW1bKfm"
    "1Rey1hAi1/Z3EfbspBUrTtQ7rMaUhZAkFwXKYvc93D7zueWn7yN2+4U84K2X9o/J/wvZCC7zMTL2Ng0n3Sxgcq7wKMkyUuO4mC+M"
    "3A0TQ1hfRLguRaH9muiVUi8189leHZhiu/pKqXU/yOkP81+RpQBfY8I3L/1GnBfCaUqoaCM9tyeN2k+vlgiqsczL/p0V5GDof2E1"
    "a7credGF9JDeonY5s5vYDnbjc4ea7nhPjb6zYll+PcR6Nl7nsjqJW7dIZH85T2g15xFfvVj6ZsO4HtSftSast3ttzowvzPZuULMj"
    "S36TA99Z3/X4J2GR7J3N88NyWZsKyT/vaezZBGQNggf65nLSzLN+BSGT4JlgSE8lDbPIJ39ljYiVCxhSHIaiEvDyKblj+PsAxMGB"
    "fyuEXsgflcyWTZBUOe8nl2HXcscSDCZjRgQtafv27PhNfYrCp5i2U69rZBKFdPtD0cvWUNrfdD6Thdbc8F5OCGnGVnWZ11SCFV/l"
    "e2DnspjpyJnLu43+UvbNqzZEhCoyXgYrMh2JpN2FSvVtU2vfMEQPHvYiYGOaaCRr52oimTIimqY/otxf26VkCoWbtQOpREkGVBaG"
    "KryvkCXXwHj9cqbzclMdYCb0ouMUj1yfY23BJ9ZTJDqTd23HrW+lquw1y1hgsaMdG4MBChK+VdhuWAoMfbkeSVKrXqJCYqD25zEf"
    "I86CCrvH3PuJHkmQtSFbfzm7lMwGWFRVnzsGVu4XWQphDGp+YEI31E2wP7SMwIdiykeOWelK9VO5bl+osYRYlXdWSmv7B+cPg9+V"
    "vux4/cWzX8YuxfwGKkQF/vuCZg1kYBGBJJ2T0Ymxa+CeA2hWgLRjsx9UYpDdfvkKoqZ9MKadzmIarzNq3jM25no1Ii4zyWvCCiTf"
    "Ncw+fFXE4qgH/qyeyR5TFmWF7PAFKcUyQJzFc9r/JV8oM2Z7bch3O7D+UrIQX5BRmQ6UYVKMrkIpWFniW4o39gT46XR3EMsicxy+"
    "CqsCBFzX/qwftaMVQNzHQoMlPF1mdTjfQQWxY5EtQoKE5rcCc8Vc5P7q18D5yFIysBjYcYHxoyvwM2uFNjBI4pIi2fCEQ8iYMKnu"
    "ZbF1Q7FQLsKdHi5jk8rhv3cz0bM1kEnecb0/wn0V/xDBJxhyXf4x9AYuQwxCmjgKzHPcJPyZknLcnGfexdVNexU0hR/ge5aui7bB"
    "ZNmW9EqW9F2dgBIY1fMXbM1tOky3RVJ+SLK9OUKyIIM0OwpU8jerNoUE0Tt9TBhXWgTYrv+NblA3J4oavk03TMaeU4/mJxy0d4kM"
    "oSJV5raj338Z+xPEyDUz9FZcgqU7gBQhtZ0uhNK21rKr3Wfia5eyvci9t+EyExVm9VSp0bO/qjfk896z4aoL6pw1/inLhmIk9BAe"
    "NkxBgBrQ58+UXMUgxNAlpVPtN/SEtboQbiTY/04c3zaFNzwuZVx7tQEWdGZj0XzRQzzE5BODEsygD++FO+Lbke0hU5252iBPpmpb"
    "wkfKsu6p3LwBGScqVxaaQlY3Fs9fzPRYZqXwPTbTlaODqoRCYOi4oIogh9RG7qVLACnxXFWZLZ9Qm5RTiw1BxUlivxii96Tpzh8y"
    "TNdaRIQSgBnXCv6oWtd+9yXtfZklvExJlFlTGxFgipKsZ5o8o9F5040ze1oekGly8I0xkuKPUC08u/UXc9fFKDaaDL8+sIe4pF7i"
    "qkWIAMdNZZfGgyTBs5UE4AoyFgxcc5HI4+4S6HUW5EU6brWYkK84J8alqm17WrzmpFIm6q5etbucHtooR0Qo5ZJHRhTotGj6J78u"
    "nn0dzFXFxnMnMRvIvidR6r3R4JfIFr18DBu83oJtGyuRR00O9to72U8BAomzJP8ZYsIo3dOAnsHotoIiW2Zy2ZKbEGsbW/9dGm4i"
    "vuxXArP6+fNfSgUMzYZGqjQhT58nkaBP8nv2qdaTR8h0c7fy+nN/ORmqxqywWmLk6E21eZztu8yrCJSNEql4bz/ForFdMc8jEh3d"
    "RlOqAORB5p9S+hj72Ybvl893TK/ZtrWeZQhtRaGcjYYC5/4545k/fiBmVnqKGIoKL0jqEeDGq2b6FX7+S1OJyDv1Uzg2SXhGMayf"
    "mn8swFCegWFtexth/kZgr0yZrVfoBKQRjJJ9OZHq1WFUsguKN+u//1MaQu9tborfF19P2czFQ1mhbZtuC9N1N6f4MPkV3SaSHB4/"
    "BO+oWYVdMWvOYFwdJq5MK/NAYkN1uVDFcSp2i4fsbb3+Kxec/DQvgfhGp6Vc4IeQOz5qqnb5rScncqmIaC7SLx0pdSHBDjW+RLNj"
    "PHmVx2VFf09CeK1CP0J0y5Vq4KFWlIR0/zYQ4TpAA86wgbaE2z8C+daSo4c/0yCKtWbiSDnZ2Ks/MqTVCPrS1cM68w2o+OnUUlpB"
    "Mqzt20wdwEdpFyYYK835zYZtsOCHP+YLwdu51yzpMEzFCGb03xnBH+yDp8o6MK/gd1CovaKct22TyijD61PUSlQmLOhxnd23MJX+"
    "o0by4gN7+qKxRAobBXa6ToCUAizr6L3X6jmkZqc/ThzBToUXRC+b+DH9g/qxBo1Zh8jCdrSCGa00lvsi56d1eSiJiDvcbndilvsx"
    "Xk5njy1kvBVV+AunZqbw7xZKFTWGTBb/foCHvsvqkth3aMcU9K1N3Nl4RX02QxpDjgOATc5L26fv7T+IS+yNlZuCzunRwgOLGrZU"
    "kmoN3+2V1X01bpZh28wxovVUlUEvpxak3sorbWyg5rSb/PnMKY9NUHBTFwcwtDPGNn02tICn+pC5H/HM+edJT9mjIi/Y+4UTzjgY"
    "uaXsSzYCIuSa2d6tgl1uPb6c6QEX7wDLakVXwkrgT6nL8+EDj+YkmHEldJedKRbMLOTgXLQ5t+QIbS+IgIKToqYLMO0HTh4PRTCe"
    "nrACqayIebT9ykH9X+SQ0bVhXcqmlQaBpFTzwxdCwIK1t6HI6d68hIqIXjyqUCefdEQl8p6KYg7heUDVfZMcp2PKyM2gtdyDsv19"
    "0tPFwCKr7L/SSUu/SLpTYpWL3Et3GMdxecfr0e/nE+kM1p4HQIANfG+/Nxh+L/CYGGh+GzATtVYnrvlzFqbZkf0/n0TTvqD/KblB"
    "IDo2Hbzi40sbd+SXV7uKPSHNQh+Sjb5/4xwz+MIRTaGVF1sJGS7vqt4WVgsI/q4gfcYVPM2r+2NEx7LkAktEuHqM5N96W+5KHGr1"
    "5DQYkg+6X7BA3ubtRoZgcn7gGXcMaqIFi+w9bXOzkPX8/CjVr56nW9N1QAtok/RjW0YbA7IP1x0E6j0uMKhxUhWsf8yg8jrm3lxN"
    "fFwEqdz+SywY2AH709AAVxf8t9iCHH1NUg7o9JuBM/GGCAjabUDxo16FQLJJhOFzTx9wQWrdosegC1EFiurNm5gKcbPVZj1tL/Rc"
    "aDe9ahBdrkIL0UyNmphyoh7tlz6xGvaS5z4x80R4QjSiTq5myDDJNgNUaO/KCxqjHWUDEmwxDuBfWwyTWdC51OBjXliDULjOeqUo"
    "/Y2AXsGMnIWvWRkybzwZHzbhWsBVb9lncCMImxaCzwUM8eq7y6oHGMYFRRwfLrYlvxHXsNCftxG7ds3xGSqCx3MloQLz4r/7xRXU"
    "nnKpt+XohG4c7v1TpDq0/puPMWWdKtiJhY36rkqhTc8Cc9ryhOtEm2gVN7gAIR5+57pnfvSWF+AGqkGLTIykGaEmuhdvSulmHfKh"
    "cCiwlnsC68TzqS1bpG3qLLCy0pPzbm2toGtKVn/qKIm14RmHqnhWq7B0OVjLkglAgU6U4UD9fRDRa5mp9+DOa3HbszoQsJE25Mt7"
    "5uhfrCRv90MOZjg9LDwNLuS7zuFTyvhPc4abafpdZ/xGbqvrzSb7DlGCDG1f9o35P7pTDX1tJaYlBrpGPJuKbxk1+uMvruyCk0XR"
    "jvbwks1dWw1KxX9Zahiszm7DXRk3I24gPCt8oeZf8gX6kRbuFC9MHLzrmFSLHxqAUe3zNDmDwpAVECOvwxVH02A0MldU/hlALZTD"
    "ASPZbNrvYdY1c57h2aXeMnQJ2hoZkV00yyanpg9HMx1RizUkleHESbPtDRN0/8Ws7VB2pg1hj6TKC6DreG3RoAWUj4fGywIVpiZf"
    "UEriEybkRkU+7563FxvTgvfNIHP86yH1y/v9H78R3IwwT0e/djKZSlVqcswIlC+cGBQlHFTNVsBWBth5+IPaN/FQ1ep3zntdDkAc"
    "W+9ZnkPz+OZfgpFk4fidVna/AqemQdL8MZQKmbBH2QY1AKBKU7k9QWZiJH9ni/aYUJolx1Aj2BT+NZGQT99eKewopRp3k5bpblGv"
    "TQO7+PbUOdPbFTyB6NWjHI84ZGjbhoTpdNPH4+B+uab3BC0uf6j5darkrFPjJuvBEG5rofDN1GA3d1NJOAC2akxfhIXaYluLx1NX"
    "Ut/aZVLAtQd5E/dsTQ9EpfvYCKAzwK/TXhnUPdfmBYIf/dIgH+NODvYU6YoR11wTD+12PU5eXGYJ/e9qaIUn1bFE/c1WnjzdEZ4U"
    "fz9yMejPkj3iU6i1zFaYFyNpX38o74T1EfSQFebDABikpJd7gW5rGelKchMO9swHgt5j7OCYqhj7Vyk6aUbpHqNZRZw81Y1Tsm9X"
    "RiLWZ2BZxeFRXiNNpx4pum2KueTbkfvFEQBNmSAFXt7GCSmPxbYnzKHDnR1eBPP0kJMkmp+foiVXG9IToBcTdWWsDvDm8cZF72XQ"
    "MacZXngZka72M8xa5W7bvcOn6XFnHtgUp0ZUcx4oiDJirLiwITm8xr5powSB9p6WI34sQLoSjJVcRuo18Z3Z4EvrzMfTxz/KxvJ+"
    "raHzGnYG66vuIiVXRxWmKG2mBlMVvHo1NhB6hXztiiODdJhcq/Je1fgIUSZ9vMws0L61zq4EHA9D64S8cZUHRq1iEPDYKy3KMTSJ"
    "YOY/SBhIKfO8sa84a/Y2EXD53I0uSpVy7L9sAg0pNzJ6s48lp1v8vhrChYXNM4wCemTiOnDetEl7hEGYOEtvyKLmbB5ASxgs1Ae2"
    "npPBCeuX24MlFmYqc3HaQDBqagNi8cDI9Le+cl9EOAhYAtFb1ERTWiajQN7bkgqG3opWZQDtD5ZFVnbj/AcrxKugix+mAfAmjkyi"
    "46fyHt/GWzdCBTURZ7EcltN5P5lj7FVpJTunGbsxK3dDZ5cTi5TneC7hFwfN9FxL+w2yvXOYPcovDgTGqij7m0HhEAINWIKQDAdS"
    "/eDeIDwjYUR3WWu45URfk22mzmYxPSk5Vmn6qLmpTVK9U55J0xGx6D81PqtO42RAhWw9ZQA5WS6UgL8aIgFEKcp61ulX5i7PadDz"
    "vO1S1czpolAoHC/MUFJN+ccqmHJiDInGRJKon/hTm1QI+WPOPuaX9IxB4jEZ4Fp0a1VvLdxToOc68C59T+EWuWmxS5TVUaE9Hj5Y"
    "JXe+7c7EYZci+dN9uV7buHcy7YqDCGpOh+TXm5JSGwdHO+BIdi/DSiQHJLsOLZBIFPspiGp1hDIU3wke/rjHxf1ldZ5UL/+nRokI"
    "6qdsa9jzgO/t10o+8DAW3P2KvvTOvRpRqRRmPe6WF63TQynN3jmxZXRG2IWZfgNtW7E792ZpE0OdwMq7g7Drj9GjdFpOSGiApyz4"
    "Motc3y6diLLat7tkgdmPBcgL0sW1isx7n7wSO34F4QG07dhze7pExzrXQWsRMxDPg1ytJyIGx8oNhEauOy8VHiHAAZ6cxaxp9IYo"
    "i3xKitAf40WDcnVD5tWHC5DMclBh4rI4N1KRrsKQBJuua0NO5AGx5fS7SK38YoldxDbSBuM0KwDCd8zksA+1CtnzsZ83FGvCgisz"
    "19yV5xu4KgTRStulBPJy/VhuJnunI+2gLUGtUd9ISteNqjQW/hRx1vlDmjapR9zOrJ3gUvhum/XvdNKIrbLtodWeUdjtanTY4q7s"
    "Ay4kPHGue/p+pYO+HL2fK2QCQ3WTb/C3KscGZeOypA2zOOXQ+Cz1zz4QrFbT9+z2aV4IY+dvzi26kRk23ZFYtGReIMLWB2Xx8GXD"
    "HsFNG3DVtHdeChtv6HdbrXCQS4BXY/mR+dJ/5xGyz9JTm33yo/kaVbdPhIF0TxwDT0GLNK/A+/0B60+W6QZJhOkTs1Lg5ZiB8QML"
    "Pcx3uFOChWK0+6Od9H/IdjwJTMEE1neL7JNQqqYft7KZyQY8wBa6T4AxPAJOhGqVtOzvaHpVrhkud9byH6QNdhyQU63CsPXOMGQt"
    "kGKveBTjFgetAjq577VeuOtFJgHU9Slfxo1s/SRTvQYxTTIlkV7I2+/0pLDFg2p/c8cYVdLq7+7/5ThYHNZ4QjG3MXPmqwR6gJYK"
    "0tUyfup1vt0IgiJJvMx4tDEV4MTaIMHcPgWGzXE4Pys2wOnuVKr//KxlApq4n223skUbKRifor5pFxUGVpIrbIbPVkezX5UUW4lQ"
    "6Lti1GXqKSLc/vQMtSnHv+x4ll9L2dFisjonQEud4paPBJSVXwXaQfsBKMD4DtzdbEZYg6saPEGmsNC3nFPgL1stLSKZ2uMjKXIE"
    "rPJR7r/6hzBSH8o4y4G9RnevD+N8TPpSbWcZMGSuICQ1ofEXbBOwE3Zj/FvqUmbUCQjRNSg3dYnWO75+3Xy1ysj0ZLFf47Ktjy5v"
    "hceZVb8bkK165U8zOEtyKRizFig9UTPyCjscF7Gsf9ct4Db3KJuEOtpE4YEkKRKJCUNhQ2cS7PhRVKFcio0JSZmnMg6+hzSCgUo1"
    "83z/1Zx3033Qe5gkaWL416Hz2Ch32iBaCGklox4erlLYjp4LCOVEnIkd+EkkN5dy6GNRXZP8z0Nhfi1sLZjbjfZSQusVs4AwThrF"
    "CM8roBw1PF00s02maeaww9dVKumB15dHs4jFcx+N1v4aVFftIXPX8wMzmSH3b/9pOFuix98vQDRXOAEPD5Hy+hNmYugC1hXUgdq4"
    "KnSj3gES4HSLhnq07xX2D9z7VhuXRurYGHIvT8dWjI1JYa00CcJf26SHxxwtPYyW8jIA1bLbFPOCYHUgiFvdDdJOmG6e3sz5KXyk"
    "65dah+4iAR/ULkZnp4E2kVaRV+lLB/7II7N8la/YawnnRB9PdxXbDBbDt2uUqkfXgruDQ944bfOw8NXHPgIafPDdYIXOnY6y6SYO"
    "ASavPWmSWnYUCWTwce3aFfqX9C1D3G7LR5LEl9pwZ1n96xWETZl09bayYa9YiVSKpzewgbYWecBJaiCRBBXi0PM2WXNOefWfAgb7"
    "N10rAKUBkGoPgnczZSgmnjxByXSKqjn7Iy1KCvbZRRdTHo0OTn/n+u8u1Q9yoqg4yZrYawzO9mYnlRBHibk/I/AO9BFRdXzXWzGZ"
    "3vSFeMfvJnVeWmqXJsfPKfqPaYvgYoNvcFnkVfxG9hNjmY1rYFzVK4OUuJ4U2R/dVGRRilQInulOb/4jPG9DgY5hhX8v32AOxm/M"
    "R4ahqDkFFXPTqmRXxWURVkuOamLJjGWZGt9yR2sox/yFEkUt+A9+pWjFMySTRxUbXRXlpaOuPn+e4c+72VCHRAdqSIx0Nz1jillF"
    "7A8wiNZnKbqyZkN9ZCnLX3Ezm3Ud3YBlsM0vz6gKlfoATyd6fReHboMcaZc8byr/Ka6mlZRQVGX6iGWC43vdZBd9+q5KE8ONoHvS"
    "fU2IxLUVPih0PTVoe457/E6FKOVIiOqHnfabEWcJDzxhsf3ukQGYqm33rPB7i0UxRdjfXtW4XtU+vARiZLiyyML/fNAQcyl59Ypa"
    "q6h3rUuP81Q7DvgsAHkQayO2zKHcBj/W8ErgOMuZ5PsMkGz+n0SaACb9Iaigf9z1KG67An/o12ivhawtg1MhcrOyGoRc7y6fFZA4"
    "aeLgNOWaGUXnfxmOWFrbRlUfIz0no4o3ZX1ShFlBjtXevSRut/TT4Fg+UE5gQzl3K63mnpfOdp9WqJ69fnk6IUMJ9lq+8JUAn5IN"
    "KK1ArHxlb4tY/A6L1ZrTi3ChHcZN0jNBnix7C0GdYTl80lBycgTp6uItJUxQfA30S3+28o3oZlJXEO3wYk546bK5mmayfF7IpwjB"
    "wIrBGwFtwGCYaGFuOVFW8uPj4TwXnh4Cjfpx2/OSOSSE96VeuDaCaatM4FQJT+20TS4x/e1X1vBiZHgDUFMiQiM9kqUrmtUhdmXJ"
    "caEFtV/khrRR6/dQqYCU0UIUA4NT1BmCbdKXABDuhJyFbXThEeqGCmwxZs6T1d0JQf96yI+LSRrbSGCw1MBoFMPqpeecj7i2pJ2U"
    "hpbNM9e/Ba3Nr4VwU503lIWkwZaylvDMO+Yn8Y+RG62z3z2oUlbeNrd4czrsN36fron8EadeHwWwPZTrcTYU0ggtjOaKpFm3BPt1"
    "irbif7KbGKI6Zd4AU1TaEKAGnL8v7KP5BYMMUpC+4LNOAlPV9glJLhtK2zZGTK/bvNrR4vyw4Jzkc83nSoGY4IWGJemHhtc/y4rp"
    "4bwqt9W53MWib/P49NfSza5KBD4xJMnHtODwqLQGGGlnCfS/ZXV3K+ijU+NxMB0SaVoDAcZqpJyEFgdGAUPHOWgFBugflk2OVm1Y"
    "gO2bH6EibKAyQ9UEdvL49npsQPiAzhCMMF4P8xnUEenyWYmaRzkIB8ytQZcb6+kvqZgVO7Hw8oT1qV0UK6fjY3InaZ/MzqnBjFBz"
    "RkpQO2tI9arMVxewJJDWrC3ckKO1cOOSSbproAtWITbVys1KEc7Ql2C+2zsGhNET+nM5tLVUtE/ZgJ9PmSiSpASrk/VKIzXBDR8t"
    "ZraPYqF/+mZtP7WUZdmH2AJRX24/5zsReJXxFxDpgRiPWiDYQimP6t6dea/qTLYCelerpjmTsIl9B7PsrCXJXkvcYycElOVzV/5B"
    "hL33XefBfVJz9gXkJDgWbE26x0leV0Aqc6ZdVyoPymB/vqTb0UovJefX5VgbmxmPqVYzXaF8rkTzcFb3ZqK8Vvk/Bt2TqrPVviSb"
    "6cD79renrw/KfrK4U7VdAAPb/QpHLswB16I9D4AqrnvWGMYe4QXu+NzW8wQH5cxdvPM0EnFBGFnY12OiNIPNPL/mplSvuIV1kIC9"
    "XdaYeew2nVgnoXjMyubXRkgpdce7puYOLs1uelm5R7Yt939R+KQ30nJEpmm1aTwQyp2mtkfHyIkuHD9B3wC3OMiZygVu+Mc8PQVp"
    "vaVoBLDbPF1VT9h1SNKbKGuYUkeYWLGZvRTwxDPQ+i+CUStwy7CT4Mk7BqKriKrTYVFZPJ1Qv3IAuAzUcm4vug/FiUAftYSRTP30"
    "Gnw8uFdfx0A21ojazdNpLPr8gWXAbKjBVGpxYiBs/jJB08g9caFAwmkV5+RR4C8rwCMYWUFbnOhekKWw3ihBW/FIOfNCO5GbdP2r"
    "9j/FaKv2UAW8zdQlhL20tMHOkULsUKclFOvdji/C0wh1w8FX0OFlUjojuPGnvNFbp/I1djmsJq2vjXNBqCoBt8cbCzPM8YQ7cdCz"
    "Rns3/BNso/t5UmZXv8H1VD3nhuldLyjljZqO4/H2ItUFK/I3dheanLJSFGjRusyZTHZhqqzyjrnd+hwElpZCF8WMJhCr0/FMx8ll"
    "xFQ1lpnSngW2pajlyyBHyx4nqiLQ5kqcI3pW1PwqxZgz4FDDUS8lSqkAepfKLJGzcJgOI9UERrUt+EWZI8STBntLr5acSF4042RA"
    "/vi2Z6TlECBovYkpmWS5+w6cheqF9PffeW5ZMi6mI/nxC2VjIhxUtTOlVmuEAxQ4K3hjWPeVVBgyANDZDFYMTwE5PFEaP7SMty6D"
    "WII7Aocf9Vwi3+83Coq6hwOg2SMHhIRleOzrVM4Mj5n6OM5cCKOW8snJp40JkpqxYwox5SFH9t3byou4ZrfREbfB4+K9SQIf/b5R"
    "6fVYtWilgHuSD4J1ViGTjidvdnqUPFxZeOYk+Gd7NECdaMuPet3ctURquv+eM3Bqxlg8qu+95SL8sdAa8YU2trSYgQ4hmv1C9PdX"
    "ung6y7X8UK4sl2wdymu/3YH0AHNP8Xif1HSwmDnrv3tu/P3Rhm024KWF7gXtCoYh9x2+Gbtq4dmk8xxDz9KLaq4TPJSlHXXCfi6G"
    "WgVJZeJU3JXEbogF7k5nbEieR0whhn5Kg7GUbda5MG4oLkTNQ2GO+Pey6ZUdmaUwj8k3FKR6gA6WALHMfF6EJz7hm+YRcu47C1eK"
    "RlaMbKnrowdis9ZGjPQbQ7jyr2SdE4ToX0DuCu8jeYspoZPUixN1jusLJXuX7y/jL5NJP/+Chwd4N31XxeQo7txFwIjg+LjLdpg/"
    "3oKco0+a7xVTlLRFTpDvOneg9n1tWx7YFgDds27xBor8Rh7+xr5rsgCfNi+QaLh6nu93wLXd2/Sk4C7hgGoYaa6CPQvzfnIJVLDV"
    "5q0y3thayu1OeLdDetUoyO9h2Iux9tXToqvWB8Q79XpRIZnojx4tiK67nQgeESPWbF8Wlfxp+qPgTd29ItBKiL8X45D+TGVVT+Xg"
    "hZ9RfAVI3a5Pl3y7pjjfsqBnFpseamJiAW2gOWt8VaADFKmiyWeoNM4VGX7Dx3gyzhFNciLSFlMGoZcghhgBnVVHH7bispWspUiV"
    "6jAPqsdi9M0rn5yg+/eV9RgNAzk8i07pASkwPa5NudTkenGOphrb+miCcBq0XhqdrFR0Kqsww1ExtgHSpVzu8oBrsGIYza3KC0gT"
    "vk6FZEbhhOfGqRSldP9i5/haKG8XZnXLxotlvljaFkQC2OAjeaT3/eCwJY+W1O1VwX16r3n6xhc9dStPIccqKGCH/m8I2ZpfPAFJ"
    "m4RV8WYm03dgTgAZqpcvJyPtsgY/AmBeGuPtzW/N2vBySMisnHfBWoAr0mpxXf5YVt8ngA9x70lNAhrKE7pL6j2pKSAskm2/0TkQ"
    "cOTFy6HFrK+AJqFqBBb0GhUdMbQHSyfvorPsRPCc2eUoU9GM2ScXlnZxwTCGWG5QFiVSitrFPW9atv0gkYr9jHqoh+keRptlcDB6"
    "Tq6qs8qmQA1DF1NBFlZ0vhGz/opf6vMramr3N4H9m8pfvmFJ6E/1UMym3NiFGhCdAdO4ASdNFGBEW2QnQDeekuIZQ/D8gUK0Lh2y"
    "MzJ8D22vi72Wzfj6JZjEPdgSpQuVjkiU4XNB7bf0EXO6mJv38uz08UAaneec5RFX3DVYKbFEPRFMfEYqVPnayvXPZjerN/EbK3Kn"
    "Q0RDaddnQRFrYPPo+nVOcF5SgEpBknBqo03+2h6XDiP0EjrkWYEefGhNU/xIVg0oat3t9ESX03SFEmsfy/D65O9cckFcjGuWHffi"
    "qJQogentj1xbEmIUEJOJRgGHio44Ajsx3RPRqBZhc4Re23eirw6u20rpUqyj8FlwFgapkyBJagxQmYf3TbUPW/KbbXi9GMJvwTj4"
    "yFvyAdcogqQsUN/9RVVhKMH5ODPzLxCG4LkMmFlRUD42bCeKQwQoyApVJ6nCmCfg4jbk+XEXK+6LDBrTv+oiTA/C1PBzcXlh6L3Q"
    "CRIF2sgVQN60r3Si2LqL3lfZw34fznbe1l696irl+LM7iFmYI+0N2fh+seuh0uzf2Z0TXY4g9FkKoPSqtTwl/EaA3S3AF2NoQO5x"
    "Rr7UtTvkMWS+BxmuNBUtlosXrZa29P75/sahj68I033jM3Am3B+kZ2Ggfbk8Y1MwoKjqiKvjmD8bjTM7ZjbtKaO72WP9bpC0baaG"
    "+jLd1XCCIgKLxWf/vtaO/31wp1cj6o1KxcrbfTh5dehYiBWAiAC8i5OxKRKnq4Ao/SXw8kEf1QED/lx0U0mGMB5eRXVbQ3xw9jTE"
    "jI/RsoddaswVZxQjBMfZTnjzSKTQM2rM0MsXgPenXKqVFuYMS9kF26PAxD0kuHKGO1ImmDt3+ePchrbxtTOGByKie7ubtoxlgbP4"
    "go0RgcWBke/KMQgOB4ec6vMxb0wApUvc0NLm/FW7zVWAH7nPqoA51S690vs8e4+62VMCMR8w2NX3NUpB9LP7kCdbccw1gTw/TRqh"
    "Va4d6TKmkWbdrpLSYRMs0jU6xF++nI0VRA4jc87t7o+Ma4ga15Cph7gyaBX0ZpoWfNYRCITpYZ9zcG6UQCHBTD9pFYxHGTOd7757"
    "f+JUhZ0AreKWDs1VHUjNLPoQjiN2l8pRJYc5quMNt6/3+QTq7Qqi95Q/uCNR/EorK4Y1QY0sddP5m7tRJ22v/0iyITW1zhWy0Qc2"
    "oySOVzepM2PY7Cb3zAdXMonp3Qvh/Za2KcfL15Qc2R2/TM7Q80YO2PBeQ/gwuWQPMbs7dmej8oHzjITWUabZBB5fXb1B2L/GThZA"
    "blAuRCNSOD4q/z7VfgB9s6h38kDDAXBWQDlpo54ut43EeX/BPyCSEGNe4Hswgy3COcdJ7ReFe6Ug3iA9hbnBSgHobd5mYXS3G7yO"
    "/IVfwBdoWJaTkxBRycCvyAe/sUP4t+XpngbN/KroOTX6k3u76WmouMBUrdgCpWx+m0fYJQfs36UWhD6ynJp2U17i4lWXE048aDA8"
    "NaZ9977dbkQVgY+et268gbWPzgKLoKp7a5+7qfFDskWw73FTcsy3EYAyb6mFx2m44V9437iqOfZlxukoCahVja/+zIaiL87GRSiw"
    "teiZFtjcZVcN/0GuqzPaZZwPQSfnXPWkvytYAraQqk73wolOrXp49S7Na3JuKJzTzHC9H2YdEZKSppGWfhPL8ym3Hm7ntDlBR+9Y"
    "SWTBxE7iqO6173RV/ii2rD/CfBGATDAKIgsN+NtSkWuw0Zg8RwJ98yam9zEu7ryvcAbX28AjdGvehZ2V/JUerMuHMuYYmGiCyumx"
    "NERQh0fGS6Qw4CE3TuHuLNtvgBc7XVytKilAns/HtheQ0LmF36G7rSbJcrxg/Mddp7QNssoZSYGKCM7npJ7/lS+m5SHZJdJuXeWx"
    "EOyxPrKwhy4ftiVRpmIcDVhF+abRuPvABKkmIBZ3GZ3Un91NmTAuD/cQkX29H6W+t9XLD+N8PwHNhcaSpbkVj2ysMXC4LaRWYv3T"
    "gCgEvbdkvQVsSNuDacsYpAKRRMLkAxj02F5CfaMczcw2l84a1Ekr0PH3pWpTMOIEHp2hLuAEJJrHxOdaZVZCCU1381f4NvAsYiP3"
    "7S1qruHsPK2JJpnbjGhCCkdmWbzeIpu0H92rE/CNGezG8hI3lk2bBu09g/7jcL5TlHu8CvBisIq9cXmXg93Zgxdg39x6R17UGCO/"
    "9gXWXhcE+NFzI9jcuttuKmw3gJzEVNu1FmyV9d0rGhQO06LXPpgNFGPAfz4QrWDkUW4CghFYQxIiLjr2RArQjs9OjdyiWpUqS81D"
    "t2WUvCY1tb/cNRT8E1FlQ5umWL9j3fUqfp7sgKJwV35AuBE24KfaIfFRuOirYxSBqaTfeMkHxYMyk/lnEDNRTtcL3GwnFUCqxEHl"
    "U54kdAWGmUhgIohp8YHXwGxuWba8avFoIPVA27GVIV2iHMiPkLoYNIbAQwlUtErHQNU5rpYfjVolV9mTfAL32WjvRnZGfsvYwZWD"
    "1S039Sq4p6NRbqzz/iYCl9dqt9ZfLjRwBtL5LquuOx7J43/3YtY5FgigrMCC+m7zP5ExnbsCqk1/2mdg77yAV/V58+tPMMy+TTaL"
    "WFtyDJ1UvhTX/wI+w/f0wWp/xMUAcEqH20/of4TVWKaV57drd1uJljOzl/UtGTvl4yo40QfPPfBdqRvRTrJ2lWesN788rWUhDuje"
    "l4EHpHAmturi1bRSiXRGdrUxjJLtaEwKUUyHPgiPpP5qWvyLFA129KbbB4faI7lbmEhWvLoHGZtYWU2LYXq0EMn/Ieug6hRlav1Q"
    "1ueDimtRNANHivld50PCbKlfAKZOBGK9/9XRD0iPEIMFv/xBONm1kFxzm1mIF3RsiiRjIrXY4A6qWQDsMA1ssINt4J0G/rZTZHFn"
    "1053q4CI01eYUVuJqnll/bGAMbxOzXbJh+sVslZ6cM1kUWk8tMZNDn/5lZYw70NscsF7Rz3MQsmQd3TlFYEcr5n/c7+inugN3Z2O"
    "dR0aWWqTDuYrIbIdzbIPaEobNoF3Cm7U/AaE/INnpLBPaXXN/+xsH14zJ2wR70Bez3y/YHS27mHe2g+XBJJjhqTPZJioVg2v44+B"
    "7fW+0dpendTsq4LXv9VwLAuVqedkUmV4+CsiRoXAxecwLD+px96C5/edfJW05EKolCDVT6rp+9W3v0Q37Y3dHTeWQ/JJk+7Pz8A6"
    "BTY5lYhGtyiCkwAvRQSsaCZvWNvvcw3sZ0Wbf0tVCgbdZ/QCwVTR/BXcB7wubIUfwxUlrWaQzIdN8Nxf5iP4eCHLb+VcDvudNEGD"
    "v3k9kxMjPVu1DgAfJhgj+3QwnIUW0o2Qoxtg3lDph2+cygA/2i75L4ukO2NLr8hXJ5DF9n1edfei/KJKgW6YFW4IMEfYfRIEmsO4"
    "H35LXcQIO5w9jApuIOnZ+B4lJhpUIBeSFV86HCbcPP65vkhSche/wM8Jy7ysvSFHV01OKiQ7FzTgy9/cidMAcCm5gzW45IVtsr1d"
    "RHQ+/wKwfkyRbxDBDOc7/IyNNRmBAsex5V0OSRGurgBU/jzhxlGUDhYY7l5SHhbmyEhrle/v9uxYAuwQ++QhXjYuRrEXQTSFoDwA"
    "id2/EIYMydgpBkStfMDBuWsmSeX6vlLZyC9d4B1qzVBhQWSF022NYYJh/Lk6WOZ2yzzf4PnKeJXOJDlmUvjGpPSCQ2UxplNokqfh"
    "Q8/FeBxIsp2sLp1xOpNkpAeWw6XyV/RocvuWwYcOa/y3nJ5+NT1PIp2Q26GZ8Dy5LvzPy/wzDJO4103jB2Newb1H4/KSwTXgRcKL"
    "Ta8YvX6zxJdZ8S8Rw2W1eAkIYlPJIT1dPLGJwY/aGGvfscIMe+6A1IDANeGMl0oH/qlq0JkJ9dYBniOJD6nYlqOAHW+e+uqRyxLl"
    "ipt8Xqc+aX2982/8zrpTmBl58GCnwiYrkfoOPA0L/LJN32EFG1GlmZTmQE+UKvgEDUUCH1oAG+16VhuMCgGwh0hgBPfFlhHBOVt+"
    "LBoiKZoQ3CZTPp8xbINh47WIcTISHJeVShscnIzHyl6LnP7dKdpJQzuRJuSWC5GpBI/itCl9SX5xFnvf4ZR6IDURfDpV22PBQH2e"
    "8KjmQB/ruP3vSMDEJ9LkCsUle+Wo7zGv1l+j+7uYX+iVQ/KHkgJsn88uOwlTcbhG0nAtMNW9scjOeJQppykzpDXmPEpxSXh7LPUs"
    "sgUF3M9loaBLIk83aIvzwPNJJ9z5vNhciu+ZINIwlSSKCLoGqaF3unjVZ60dqFHm6GLroMhyD6FDeohTzz13G3D/rEThC285i+NA"
    "FTo3wKiVW9AGIAfTtO5+aIFuOIOmm+lvFMQhf3D5pywWXKEna72dtMWC1c2QDfz0MsdkVF9Ppu0AZ2ragKCA4cs2Kv+i7L9XxWiu"
    "WEZYaigyYtscVNDW3ZMwT+6Ry6vWZMXmuDqOiaCy0aqjGY1tSoVUMY3B5YKAmt8l27R7yetlD6Rr5GbS7WQ5/R2VSaIT6FJujrS4"
    "UdegyIuYdMVDQNO/+TR2sKYWfH0/CDB9hVUpg3gnxpCfmyFMEgzElh1Y0ASVLCHfS7JBnNUGhXvjK6ikA+uwDclazFFhJ8NjZOPC"
    "+PcPyx1MXvHv4eBBD+8d2JdMoOsVAbi11VmP3VDTrmhS81Wdd2NhBQsr3mYelRG7vQHjtI2IysmMogzrP11BCT15uZ2AzAcJSBUu"
    "lKzk/P91ks39HthcnA0Y5dc2RtFtpYDNuWg8dMqudAM1w+0gblus0Ns8JjNVZ8ppV63qP/2AEU4C8G1yQ2A+0sSqhjsOH71X8gXQ"
    "zHW2ahRnT9MSsnQm+hWDSaYhvFRvalOH1JhO8VTvgIwifsyJJjBTZzMjIFcSqv/71VMRkEVeKvbF+AkekZlPG34zQGC3ePzYq4d5"
    "gH9XZ38G9TqZ15YovMFHUQo4PJ33jjtvzEC7BIxAwClbbvjy1VJDHRzEsjsurFps6Nw/gV6/4U3zJafyJBM/VlFvfyCPFoh7xmHp"
    "7wBM78gdLGwEPQLIVzyW/2WVcU+yD8pf38nVOM0fayNTjgtBL/yaAOzurnCKB567rCigVVvjGQWSEnRH9vTiCL0q2KHzx8LWyQI2"
    "+TMxGJXrvyWycGs04o+JucqGutP7itcnCgCCEEq9U39qpFluQGUSqSlyMWm+zCmIZ2zL7R+e5JDX5FijRTnEIJkaNrHyAy5O6bOU"
    "4QwHUvOgc4nR6Q1TXmBv7IiQjy5LUNsoYsozLSyiudKR9d+4dcFLuP69JX2iNnn4sJyvhQz0Krbfg6AGReFdxdbgPykWs5ThnbyM"
    "xMN+qb5xcUpm6tJSYX+4oARIbRgL7E7Ps2NU2rFS4hJFvSyJZBVQLMWv7m++vPgzgYjxpuZscw888pj2uCZGFqlMd6nLPNHTagrK"
    "dDlI/GWs6LqVMkkf9yKrD3i7RAaB1etFprJ9RXVcemF/DfsI+IPupZDy8yYYqqrnfu8pkJf2OW7mIEyfFrzDeYy3xXe1X+qTAfbt"
    "dqEdYhj9QkdCf2qq4Sr3Dj3REJIQ6bVuEsoJGfFIWNCeNnHISgNchErEcrpsbCNgpqfn3vDqdE+hxlJlG4Kp9VjdI3Fwn5HcChv+"
    "hkFajo6YUzTQLxx3UGwYAHOW7QTy2MyMtQz/MzC+541Z79X+d/clF8BHOU7Bee14cyXSxpAkFnPCfJv6GHAX8QKXS6v/iqtc0ndL"
    "MvLx4ctBH3Q+0VIKiDwsCdRKAdORxNnBSoxvURjUFbuKJYizm0wnHyW9/wbEQTp7Ta/EspjtJ9F3e9k7Zd61mM8mQ2GjQGxC1/Vm"
    "+p2oVvTRdOD63P5dlRdenRhExp0ad/00OzzzdqLPlVMPlgNWCQ1uGoQatgbg9u4IDjC53u+8ACMfVGgKrkyNMdXafPufOGhhoHxO"
    "B/onygaYM6ngIxz6vhhlWUuN/3aWPpED3qqf06m25uKfHhKO15NGnzjX+1jtSF9KlxbPMChKu7c6eROLZg1B5wpW8tY41QwS2Idr"
    "Zu35O++smXmpavqzIlC9fSsh8h3cqIWpM7zY2gV3vqZwCAPuKi1QnV0xTSA4jI7EIJKV3h5t5pCzD2YvExYTxjfvwUBcZXiFeZ/k"
    "feLLZgT9UmfZu5pdrEjhjQP2kV3FxPEn7UTTeO/oYts1HMbhfXFJ19wBRu4ZbZDKDs3AxyggFHq2N9aQERsI21CyMDWHmQHzDbeq"
    "dHQzzYsCrTldTH0WFgSxrwb2vUs5FLwstew6JqydI9NmE2pBgwF2bu+IvyWHJV4/g2Ay0+Q8+XDkRvCbcdUkimfOVG1VJiYUreUH"
    "9Ray61xMagx0Uwl/cLAtrS95DVSNaZLbiFEJ0h20jYRhy4klpWyLgs7+ZTnQnY9Xd3qDSqMs0RHgaiN2X0dihGVFL4e2jbBHtiRK"
    "JiW8LasGGVs81nu3e/OHk7B6ATh4bqUeljOyonTP+9qDkG+XzGrwunqsCForO9OjXq4DZs0F9FG7QbN+lrA5kURrWtxC1G2On2cK"
    "5zCftHuvBeoj48xF7v/YZiOAP7AgdLZWWM+Ju5QN7KyhMw/35rUL67cEh3SMBXZW8BsgswCWJhUZofQCOJwXrbnH419mMDlfPcRJ"
    "AWSKXkW2+zCra04FDzzLBzAUnXriLmCBFxJoN9d3j+lL0jD1y0eHBbNqKgF/i7DRMZnCg2NLmaojYmo1GzQ8J0XDEjQqgv+1hOrA"
    "KtSrBdrZh5X+5SsMo1YNLohJmqxldEmP6eIcsNB8b/4AxfMmWgeEl5zwcqd6KSd4FwHAUh/6ECH8YlE14WhjUIvx6nWb5i00XXad"
    "MsnC8vQAYLBH6lRBNgSQeNpG9NxER89z2HOsLv2KyytHt98dp2jZPkD01nzhHP+aGf2zyRynqkJcV/1ZGsdhF/4mgsN/GOK7ZghT"
    "xm5FPGvlKFRRpflOD5MDiblbc8uRlurqryJwaLx7ycSg+vgotgWIz73730a8YRM++hpGTIEP/o0oxlIZQ9Hm/NYMkJwjwKPCIlWV"
    "KIwtkzyortbbqHnsOtZws23NjG+WYky6F4HyBlqCZoRLx+2ycIf1yDKEldgTnyok9N93YefVEhviBsPbxl7CzNWbYvdJ1SiJce0N"
    "HGOvajhA93GeCv/5/11tqmnGOpNahAueRoGbXRSkH2eNrdk+FIUYCGXwdiJ/KLgQ9+J9jXrg51NW/KcvlYAHwJCrVhnZX27Rt8/G"
    "pRzcnf0cMYpDWYvEVL+TPRqa3md7ZPXyY5paPzPF1spz0gzJI+dyGdkBV97Iln4qc51CIGSE3EyCTxJeeO93ho/NJgFdTM7/U6zy"
    "lKbHx9d+MdKeuA8cqnboeFffnQMFqLcSBVTcolIxir6gP/q5lUdmDGYJB6tInnppQcyd/prN8gc+1mYKWT1bm7gaiuH1bwHLR3om"
    "XkOr15IySFywqnSZUwqER6+Chz2w1KDQ0pPpucGX0n3VKjoTFBZ6nBRcdK+KJs5VdfRFYrGk9TIN6QhtWKRQ17Mw9sHZ9LUxneCX"
    "i4KhsVCim7Td1Q8gafoIpndntUUXG548t/dLcm54KUxcRu/4O2ylU6vt5nfn1fyE/ADVB2cPBo7uEtuysYdlLyc3tM8jJOlTryJ/"
    "VDp0A5uUaZpyX4BVibYJHgd1WjLwBRGVCHIjg2e7iJcB+dVdw0S2lsl81EJeATzqoe9zCWx4FMKrjqMSvRnKCedxgKsU7qVqa1Aa"
    "PKfp5nRIR6e+dpOcddzV5DXISGKckOhvZLz8mba24aYxjDqJUOVpZyADdV1XgcRL5IAx3jvv2LntrhIKgWBs0tm1OJ6UiljcPuNr"
    "H6zV1M97XQDT/BPvJC+sC2DVYIKlWoFPghVuvwyUmlMsErS5TPlhZUiidCnjaHTVtC50k0ngCjCKW0Zqt3e7QmgzkwmheU5zwHXF"
    "69IkvqKIIiHrAZDPmhVnm4cHW4LjWBqTpIqmvN1Yj1UBrFpcUxY0OuKX1ij7OyLqSqOrN/4NS+YgAKuT298sJTpzepshh643olcx"
    "YSOG3J4L0VQzLTXhc6+KHJTCuHp0U+agG1Ckvk4c+6yqUakOAQkEHVySWqXztMWiPyAF3iglZ+1j/eiGBRmkb5D8XYDtupcUsktN"
    "qlLuYOdBd4kuhT8f2zYLDSPqLvkapTs4YAoE0FeHGpxMgbEKJ0XZ0arw5APRUERsJR6fybObKOyoENaS0UKdXCpJq2t1SjGlgqT9"
    "eVS+WDgrlui0nOyQ3lbIAkD8PPsofYGy04D+cDI4Bo5mH5OCQnxcMGT3yxNzhooXrJO9OrU4QEqYqbXpgXmftbB8BvJlqX76RbNV"
    "NggYaWw+4WTpyLujXqW60IK3dDnwMQbVRqj6r5WmmLNGdQYiqU68BCl+KI5MYpjZstx30Y9uLiHiflgI6SCp+D8rfxmrWtrci6f2"
    "OEk4YRu5NtffqrlmRV0YUj3ma40RC9bVGO2AM41GJdD0Ffa1JacVnVlbN2SW6qPKVnZc2Wj/E5qLvNKF9GfMQDjm+Px+to4u1zUv"
    "H0TgZvPj9qlbOeD1+mSsMY7tcsYfuTH1l18iXCAyScnsApyXVNzMJGuLj8XUMqEMbZdRiVFqOLJ/eY4XQN3IqKiB0vbC+7nz1NsM"
    "Lo4ZnY8ExsREF6i4KGECVIIiNmMBk2AKPK0mWBEcQ5ZiGHGcY3jkXyHVDZ2vdTfvwt4upgd1hnacxO9FClPRFeg3d5DuSVWsTJIP"
    "bo5yPQaRzrlI+f86bVduJzAd3ngbdMrPrUhTuUdrx/sdLKXZRKQXofPGWMG6EABlsO+fOwNcngduRYhy1sRUhW2SoM+8hosG6mbK"
    "lwBDsMwI5WOHi7KEBR/Q6FogesmJYnt4H8znwHvXFN80T5T42CKBfjWUhLWVkENNY4hO4B7fu/npSLJ8E1ronpCqMER3rFOrM+Gj"
    "CZxWo1oKAONq6xfhIBEEKUJX3yV7nSnWIrPNBIufqKl+YK7HWRbUDf6SyzK/wUTXqq2Mqwv56a5kW3pui4k15dDjvKLGtCUyIUIe"
    "3Fnpwy68OhhR7jCHklMrrEgXQ2ToyiL3kIWTDoTvSLzttyxMngN/E986ElheA5fmqK2hcwOG/z2QFMIOtqeGTwJeDAtpCNxMHQGf"
    "qXMxDD92l2GCYrgnnYZDHkrngzQvTfUh9v2UY/lw4rb0eVTVM/BZvrGTntOrJV4QWQ4t0stUTMxT5PMGAOuBtCJJYbW6evIJaz0e"
    "9RBRix5dTKfrmGz4SojqZk7r6sEi/kX6twaSyuyRsn2RI5HdwIxxdJ+S98bvLGoc3ry2XjvFFvQ0qTYUrOBtvkD74Na+aCwZnu6E"
    "o5P9gI95PxS9mZcI4viGRNmjoUTaodJHSireOn56rYvQuf1PpIIt5Oql01RxVONVmfhlMbIda/jADrWukXEKa3KezPwZevfQGHJ+"
    "SOlRIus+bHOtXsKIvJg30XWKaes2Qy1Bj5UG21zjq/C5omgzIBQrK9COWs6eebFTpg3ZhAUej3s7BJ3DEkdgYH9k18PcTOfmgG53"
    "qjCq/4DErip4rmZqsiRnPY053G5gifE8VVS5orkN0eqR5HrwSOhx8ZfQJwoO9riMHsnae74Ts6TFnVAfDFrBmDKM0cfsD+M8p7al"
    "EMgk9nrz3GfNhGWD1h6cUOYpLPL1TZCdTyH9kRSfuKhRSAmRY6Nl2TsSzOMg5SsLZKbnKgtKeAYWIcmTakCnSceF1J+xXXHugHaB"
    "fWLKWk8TN+SxcEqi2L1oQ+CmbR6ArDjK8SnekR6ypjKA35KpAxTH+IEK8mm4opwsteU/GWt6BuZMFlO/+zaS5qwU6+rqDyI/SXC8"
    "5SPR3fJA5KP5S20ZZ5G2yTdIRGlYpfPhv2IMHWo6zd55J5q6LzTAwJeG8O96fAUo4MchLCqnEWDqFdUEtLGeaemwV8lM/gH4U3nD"
    "qPeC5HuAePi9yD5EuedsEkR9XcwT2Bq8cFu60EPKsdjNUddrkK1MzqbmU7KYkv4GEHVePAlOSLBhDLfRcvLjGCde27YXfwblYsOE"
    "Fv7Zj+yahhdLGbsZUajY3HSibnlxeeayja04XaJ62+rnuRZTW3mTO47X4L47ndLQeZmJaMTlR6niUbPDCk3usfgAfKtz0hx+wLAH"
    "3ndC1+ITx9/WQ5+9dESJEN7GiZo3EUsbHeLoiGrLVgtROUx4239efVEEMCkoQK4FcBo2/adx64AP8LnNWShpKwvsMc7IOl5PMwlB"
    "hmQd/4m+YtWRxGGmF429y67c4xmYqqRLyfCwRgBVd8kk714AjDGIi2xnFx1gXZmY8yFuBHA7iclymFW/INOyWz3GQrPi9vRndeeY"
    "E14kwIaNJwZWbPmj36Htb6b4zUd/8oZ5Qm4+fGGraIRXPJIjjP/T6hiVrocjjqTwZlSXpZ1ed+4oN3dhwDrIIpm3JaJH5/6t4DgB"
    "ZfV6aFNhM2Jo3ZyMZQQJI1meZeERa1uzpMLyRmFFrKsG9ObelljoGk6ha/umZRza8+XJvWKypblsTAn3Kw3X24PNyEdMqjxMxjLr"
    "k0JXAAZiDBBFsheuDFpx+MNq4jTyM2EudaLWhuF30qAcPFaiZm5INao0RRRU4We9wcZ0ldB0UYyZ5Em1wPSKjvJsRrvoy2A19yf9"
    "S1WOzJY8GOwhAkdCP4blVYDkioRz8NGTXsp6vNny+sckhNXBk9mxpQTfYyJ6SHS+CYTtxjQFEcqzIbyX8kM9pUhkRyUC24PQzSuW"
    "lYqItQBaFcrBBXweB6vC6FkEw93NbdKqGGuOYGDh2w0eNtLgWjeG3eeNZXO7gzE/YIYBSnWbvl42TgWNII/82Shz58jXk/27jKDv"
    "nXs2ulRhIX38rIZJz3Dqj/R10bp6IJmr5wDGYcQgTgbHaNDfgLgchQOU3Yiafi9tMlzicJt+8m3OeRurU7skFVa3DrIVDLK3XA1x"
    "jevZtgWfkXsF3Jew7lNSAjLjkSzeKDjadZLC+D1zyWWwKNxlereR5R8KyaG9FJ7XfpeRPtxpxjUwVGR0H8lTOQKP88zfhxXk1nfC"
    "kmkUaqXELfgtbWW4HNyx7EsiGldf8HNDpxIB2hLWQQ1E6j4xPY+IVUudHQ+FKS98hsMSSNbpSXX7hQnWpjGKDXBr+jQiXEM4scu+"
    "i18+7PVo6UCWRiNFjA1gDx39woBjd7tRcgjndmNF70ktABwn5mo8zRIxzN8GlQg863WdzT9Eu87c94MjOgDjQnlB3/LSDujCzSb+"
    "lm+HPWF8Le+xkR8p+drX+79tQHBpKhBYD6PhiJpbTMiN9Ii764oi18ws4UpRdSErnz30VhFKmyz6JsNtDHBVkpjBsYSwgq7jD89k"
    "8J39bR+76hpVl4CGHp8vTyLEFDA7ihibDVjO+JtXuoYbIsV3wGJgojr9PGp/ZLg722OuqNVfy0Fc3X09yQhEYvLECNgfHb4rwxMC"
    "msqD6ijUimGb9QC2k5rulL8nYlNz45OSmLpjkIDMxvYN/7WQDkbKUr/slBU49WAPuucKFySOQ1+ZLho6MqGdQIXKZl6bEvXrmmht"
    "Tw4vwPVck5L1xYFDx8W2w+ycoQ5OalQ3EuWOpNUmZFrTcwV5R/OGyVFrPBCJKkgTsxeKsd/5XYW66kwljf9VHiHtbTA1n+J18W3n"
    "Pr5HWbIHt91ZjuLB/DjICJR7QGG/rmEvsVqzISscJyrJgNBuelPVWL2CJSmA02oHTpzFCnqsrSmx3OQBklk6rqckHhvdXL1akga5"
    "Qz4x1lbF2KjxjW+BE0MpKpC5jJcTxjIM54wMnnH1N2inrk0trFtvsMu9piFgOav4SggXKaehma8gqMYXnWB+MtWcGS/auH/Wb+YA"
    "3tdE8Mt4ZsZOmbo45cgoGCxASmJKd2h/vx2yBcHbTL4yEy10MsrgjsvJgzZvwDA1XWjubOxR1n5DPVxFvJLCuwo78Czc4ZHWi9I8"
    "ALXUbq2alDwyyCm7klJW6xhkJBerAG83D7htEXCIIUQahcxV6xG3RMLSPIppzsDRUoMRcLUo4hdFsO3vX9MsazGlkm3MtQgSSt3a"
    "y6trlet7Qr8IKxZzo/o+KS3UFIMC72AnkJxym+7isl0G9tWKDB9/Yf7+cSs/2I/29tbz1m0BOlRA8zyqo+DCN/+nXblIYzX600XX"
    "OAWiCfJAAa9sr/m2xCbP2sqc0QtNGzdzpUbbDDgaEcWIp6/pKFJDKs39xR0+0uF9OYbB1fGQc3M9ZfHE7yLa1+BYrQjqN44BD4T7"
    "2rlLzoHPPcknS3qLZ3Z89YfmGWEXPrrAZbGKO+wqWUpgIJmhlK7dOcHSkVhLDQyE3rUe2emiX3EeYz/zfoodTUUgaB3Xb+smSRDx"
    "KAUL85HuAqsa64GzgwAkD84CCnWQhds1QWB9YD9uOL0ex4p6WhS4V3awEna9n2P00KgnlK08nCbfpLwrc5SpDyQ7NUxwzWPCwvwc"
    "wob9+61N+5tlsvD1PocNHMTd+TdkWMOEE9k8mXRMQ3YAfwO5MnQ1z7ZkWLZYQQlfibIydtyNKUYxP14nx5G76NUfSPTt71i1PEAl"
    "VeMcfUrxkNpiJeUuRHJpSTWkSCjNofx8HDureZ7vxwpF9hpuZ1vcp08nwF/419zujApAO4qbsvQNKp3Du961A7qq8GsbOA/f/YWI"
    "xr1zBLgAipdFUmSq3KzTYaQK1eeO+teRsivf1tk/qTX6t/9AizKzSOpQHqD1dcqIpUEKA9ElgqmvU6g9SZJsEa08CEbf6zFFFVaT"
    "f94y+N0BM0zDWHONuqfNqw5Tg0uGontsjQNHu46hkQJUu+ts/5sgwNRfuG6p0A0gTtOkpOSNIPcWYMLz+EEd/Fr6hchu/6ByC1iL"
    "nZlSeKPg+W4QpNm95wlby3hm5AoOUvfpz2OKyVPjjkSQdfvxdvz1ntjANO1U3oNgStiZtMXHv9OqFUB/lkKKyk0j9PP1r95EcLXR"
    "1urgklgsY1U+NYYDM1ELGLNcPdCVUxF6li2JRy2B8TkjbAVrO2+ZOC42jMYrh4mhoaN/v87RbSg8/Y42NriUye/zphaTdAYMaXaV"
    "7A5gRyUG0u7Oa6BivsfMI6kGBS2THGEf99Ju9SEqT+hqDG6dLMHhWJ24P24vkGeKoOFuix6/le3zaHqTpD8oVRdTdu33OXrMHbX5"
    "TBanALBmWqxSlJlaWKmUww0DlUOKq0FwSGwMIiIlhGFMqUU3Mz7sPIfkG2no6SoL/+CxL+GPw0Bb6STKBnkGbQhiaKtRBq0qV2Q3"
    "SPa/cv83SXUGGmwnUn161U6e2HH3NAlpgA4geoFR1Ol8qVkUvwzjBnSKGS7JkLm49m8h+AYIpE7PK4fGwZKr32KU64NknGT6PQm4"
    "3oZA9jNwpHNdFteEr8D9sDFpMCuiuL7WDmT54U0ANCLSi6sADvJ47kLClgqOmR6EGx8ahz+YkiYD6l5qW4l7L/g8skFPufP71nis"
    "Dy+3hIPTFF22JVJTgF/+S5yLyF4jEyrTA1F6jIYhYgYi3/9QH8y+LSp2lVUlfThNBvLnK58bm3Nlj372J+ViKr2DQ74F06gkp/ra"
    "dAnc6qrqc8J4Xf4yiF78TI+YAvr+lHk2wcQGZRmr5VSeY1zF4NtdNse543Fe4zCHf+A+yZ/YuBN1sub7lwfL3GfltKBOwiqQQoj5"
    "fgkfzEfq4+KWOI8a1o0h+TbiNC+FfNiG5B+Zrayw7u0grpjribBHo8kxV1e4DAwObCkpyyRnN3imtSo+9SoMauH+YLLmBi1tpKvL"
    "gVC0AMB8SeLqIls8piGB0LjckNbrrFx0Tme0Ncv4Rr5E1QezgpbKzFI4yI8MwWimxCtAv7CyvPJPiL87N+UTGgtPKVmM1vVNifP7"
    "rMkfPy8Ut9Gr6Z7e+rET70Km3d2n6eKyM5WyI56F4N7dCZj3Hfqb9w8ceQl77K/FzMRj2kRaDHKnbfmqlK+YlgCFy5SBmtQPVbJ+"
    "6d+C99ebYXJd2xIkZhecCy84yUIXtRYQ+HjHSRenlly+sDWv4BLk0m79M8y06T/gB23Pt6miov+LMpC1F7qScx9j9sMGhGgfhbSD"
    "4VBgSVpU7Z7U6msr9tbbzUqQBAlMC8hHLLJkbhNTc95sOYLaIp38eNxH+w+gRq1nh2yKyFePhWplP3ooZp1Zskzv3ZI8oTMH2u+K"
    "AlVAWrg2LT57hPvGakRHsT4f5o8Mtc3XugKJim37Yg2xaf2/B02qCTKeXwUDCRT15N9nEcUtJXDWeYeleQT88pL+ovA4VwAdu8BE"
    "EI0T62LjmhFznTjc/hCTu6gvEaU7FIhEZQF9g7ZJSXESVIdV7706vb+DhaCCRQqfD8rhKpgYzGlLALbTn+9qlXk7zLuh8OrNAu6D"
    "zumWUUQd+csQYnuDGHHSGyNq3J4EtJWlOpWUKjLnwBSAEOAdpFXSGDaVnGb70PvmF4XVxsFe1ZfHrB5EEOD8hsZvRigPZwP/RQ7U"
    "8xmMTBHZ3vmHb2LBz085ADJ1327OY5yKy8Ir/9DIDILzrd1s7XTkQv2mKixs1t/DdOneFbAF3nc8WnHRe6m0DGps7xy5SxgWy8IN"
    "k+UEwdLZGDscE/8R87OnIU1q1Rv98DNT++TLXXL21MirhFoe+s6Jy+2usVKGUfwa8dtySETx4lsJ7tLP/cEDfJGP1egwMor0/tPw"
    "Tq1d9A1ZY9UCW6YZGUKGz3tKsWRGlUJg4oE8Q5flIoyqRZF8SiMtWxjTlvQB5rju5yT9xSdTPg93E+Cd1DrINH6931pF91hVPvOF"
    "RLU6cq2AJCJOgvoT16H6jW6KliB693KtbLZ9Zh3cZ4Lv+0IFIPp8t4jVbiBP62ng3SWDwUqe4b/blyjHuI7QxxLRdquW83brSX5h"
    "WgZKWtxyfvkg1yhvQYwUPzk1/+4VMOXohsmdyr5NYssLwLso2QYak48k2g3Q+ps6Zx43qjH+39aR48Jd5V16Fp/9R2MoRL1SHydl"
    "8flj+i4SlTaGxJk3ePv3iB9SLnckfZBtN5juMeSsp/0Dbq8QQmddMrJpRmn3Yo4LBXHkKcwK4PipKWoAQP7DkxqRgNVhC92C+43e"
    "kTKsM+3ISSmVsx+VrCs7Z/mCFfIyMvecYVpcogW0xDy42a9AX+zNDApPEUWqW320NDxDv8COQ8FO97juPyB2eiQOPt/j1AzJkqgw"
    "+lpEBUbuXwMaJYpipy3BMMpmqCmgHcPUR/3+XVSw9rNBS77u1bZxcsKzSetr+zRwYn/OyF61XUXf1+M6e5/Bswktmb2ehdV+xGCW"
    "vNyjKoScwOM8F2/91Pz36JV5SezADAhcDQfy8dGeFfw+27lYiX/++sOlBEKYVUF0nvobCQU5FoLdtzCfooUVMnD2At3m7SnWJ22x"
    "vVQkIe61/s3Rt/HQ7n11YiLYfcahLmzPFjfnJXZVvoFIG+0t0Xy85uUy8rlFUrF2yPC4p6uW5kXavDpb/OgM3lXtPiBfplnnLPYg"
    "Q/N6zWrVC0Hy1EZt1xjnoXDqIJ25SboYGR/vjMGLSziKhYZEUAxmPnbd80LI/F+KkBes8xBJvlS/oqDRh0Wh7MZ1YIgUNiTyK19H"
    "puHqSajX8AJ9rx6I/kKQxrxDP3gsiHLtAywZVljU+UN/Y3iB3NDui2FWslYpBbVZYKtrYAgqYqaV9kq/TUs6jQYaXwPLeAKlETm0"
    "SVup8F4Y1Bsd2v4h+zpZtM4sKC277OigPXbrcBkIZKihzaXj/sIqfLUfmPkvhUsarhXxgWFoFKKzazOTzzCorKWlEOoUk8SJh2L6"
    "D0ZAeOlHcZdO8W2IAfO3xwt+tVUogvyg4IeaC1BfEtJ4bBQ6V7SyHg/78Y7yUHKo2KdveVYTtT1dsQUPMsnDLcEDdbul+psMTshq"
    "KWGNF9KvKyrTG8y9eidN9aARWVz/324CyR1t4Uq21vFAKYDGPS308b1ss717hxtQ+6woIYU2hFMRCecq7oYV2dNdkRw1FAYzJbWM"
    "0f703spAq8kP1WsgZfhkEIQLNuNCQVbT6ms/O9k5ty+RE0OzHSCTNH9TT5ELEE22wFvsgZYYTV6LPUEVp8WivTA+2oqviGlZXHX3"
    "Wb2JF4x0xuFADJ8Oawt1FULYQApcDmPZeJLq0Z1eqbquEyOPDQx4hRmajA1tyjrZD2m/ANotVVZeSQhrxF8BVSiQ4QUIBBqNoMlm"
    "PoqspXIkYyqJd4XhmYZpglKi0Xjj9aHQhHJE1anB3nKYxtzHY83MShGymUx2i8UNif/XL/0lkUsgvUOUs0UjeK3dKJIqjtIT9dxJ"
    "FcCXillA0NUpk3NcwV2fapmSfhGBaRJ+UK4O3aojAf1puxFKu978X1pE6AYYNKwoA/2yQhJZLjRf3J8qQ6HibpKQ8qEvlYXSkJPa"
    "l5Vx972RA8Q6lgUxjxgV+0PAyeczOPkAj54sRRHqLufqC4RvSCL4fJaooF1u4uoC7oc9Da3Z2DtCnssd884jYmRCm2FuT1rPKZV8"
    "vb7XmJn36t2ALaNJUD2zMQhQ3E77FmdHTSiKgH9deA0943p15/PTgl1VlHKILDabffwgxzotFLZDArO8SKU5UGPIuCYOfjO0MXrJ"
    "3WLhRv44Q13vDijhZF0Ji8uYTRcyTU1rDzF/s8eGlcA5GIh61V+74aJl//HoA8w4+TWSMTvsAEnQXmWUbjzYZXLmuMRZCnvmXCPD"
    "ymaOBI1YxQedEQt4GGwm0FMfbzMAfLS6GnP5t8u3YzJM9qGUZxXgoz1uOgqxryzk1zuMpDd7aNgLZi6nQhqk7jUfXRKJGHATa/Dl"
    "5JZim30Tyk3kxIvEDu1ieBoRPJ4P8J4SftZJI/PLMVL5kvwHxMtRh4JhZzX81vl+nv0oDj0UrTR1aEvhVRtxUpqKLEN2P2yT38cz"
    "4bKW9Nm+o/78Vhq311J4J4K2NRRIYXO7BpnKfvbODy15qHmuXW/664mQCR+z4SiLd7zdO1/PkwAPtA3ingyFsxSG+HXO6p/i8oAz"
    "YFJo7eNS8bGQcnwMXZFA+KLtcRB7Ew9omclXnLBIWXsIihgQqkulKur7Zs6hukPGfNVzWMYn1x13ch4CaRL34Apn3570a2Iz9iuJ"
    "0bTCbOfR60mmr5IwH+7rEIQMYPvopNJ8bY23HqhORVnLMKKV6A4wZbCGh93FI48L7L9VbECUmHx2StDrGS1r2Bq30Hi4p43ly5td"
    "xhm2Lib6Qbt9QdM7EDQEVZsQ1GKQs46b085UniGboQM5UinXYEuVL0sT6aCIQNWfAo6XRmtKDur3Ge5E2VuoPloCa0CkvkQ+qyaA"
    "Ynxxr9igR89H/SidZi7oQ5luXTseVYO2JR+t99SpZaFPMtPlCl8nSswMFtD5hocuiP/P95/kETo+Nd3V/t7tYuPBcsQrcQh/pYn7"
    "WXyfXhffT4F5OJmYZLg10mIRW+KKJ/kzeHQMzXbMnFGWd8VU/zeK6wwU8QOGmXgeA3LgkJZpxQZoEjcqC2HbFQGrHMRsc3UQGN8e"
    "ZAY5wvcpdv1NkntrpH3zBBFzPQEFh+SL8F8TjbSKxdKsahdluGVKHfEUCmTIT1qYZDOm7I8TwF6fk3HeZm0ybelbUTTc1sM64pEW"
    "CXD4Um9O5m9E8q7/w2nEA6pl60KFlIbpObI742+peOr/qjnjVl0vrvuNc1pPOZahgGG22vxEGSycXB4kHnludoUZwV3DjRtJyPxY"
    "MULmP42UFFvT+gWeNsa9t8vpoIiVdDG0nT7Ktn9UtpMe/mpp6f1mfQfGr10Ls30NxsQVhGxRv6Un/fNhWwMfxjOGat+zb3biqBrg"
    "C7kJdQUiy+YMFqke30HEzsvhyimjN7ERzw+4AvqzqiUNhuvA7XkLh1dkKXMQzfTQwJHB40t4RHKllC/h0lOroUk2V1JY44vaP0IE"
    "dYDG1uIw/Ml0DjqVha4OfhuPnADaYX2+2Gpb2pPZMfOCnsEkfKtmdiwvfXODy5rbQ4T4NYOZnN1ViRmfD8C0a0zdx+PknoqkMUKg"
    "Tv/NBm1vkZ2BUuEZYhcRGx/QVzGU/b9rwkAXq2MGPoJxUkY7+3B94yQcdsb7enpYZUINuY2s2FdFLhc9bInzQW0AI0hLxV4rzbSb"
    "bkawSVtYMAI9blff9MgEFrkqyDvRbXLr+n0cJC9h75hgHDtsty4bX+WJ+80LdLxxKGKwmYP1yIY7IJwRGJ7KTlDVBw1mp6Tb3m+F"
    "rGV+F1OyWXBpwtIDByMIt/aQ/hxC2GjgICjSyfVnq53+jAKi3vT6+NvKfY0U8rDX03LeBIupq4zo8XGNQhvfK5D3jwuW9jlqeCEY"
    "UYUFxY/LCMQL7tEve8Z3MBSmCKfMpkn1cyt0FBlydl3UZYdcv7mIrHswvdGdVJM8RP39dZKinZufVkXpreFyA61RMGR8g/NskfYZ"
    "fGK1Hu+oE4AN4JhVagmEQH93Iy51iJsI+NT7yxJLkTZnlNOJ/Q8F+CtZHP2mHTx0DGyHBhNuCxDpqqEmoDPCTC4OUuzVhnkNFsAO"
    "ckeNLjRIR3XM3qGtkQQYpHeZqW7mnOQdXoHmHaXwmPyob2N+lkOHan6lO1Nw8+1Hes50eN56LmS0sCCz61RjQnMQAlwpH+xGDD1v"
    "xdJgMEF0V1ffbGuUcg1FjCZvmOUrSn4x26Rh6G33GDS/j0EmqpaO3UN1045AwKvTVSIihzhKxahWfzlRre+hXWb182XKW9ND8kzh"
    "bBqNIxXzV4vSPLqI6lBWHzkooDm67lp77r/dJSUTjwuaKkWcKZUiAYEM+PQuXW40Xz8zgi/O80RLEgW+qLyvkGVenqRpFjKDAc9f"
    "KvH3bMZfFWBsKUnLADvId9psaPezUJmQg/AJET575hhi1l7hTLBhwHYqYwQAtomnrKf6p6OyNG8ZHygrmLdieEAahkJzZ866td7A"
    "EpEVw79/C1wVk4/6Wp1u69w3H8OzIf4mx2fT8XstQ+yt1+ofr1z9kA0ZsVURv/gCgL/vel3xBYorqRGRvE+zBI4G1A+DDN+okPSp"
    "BWSMIb92ZrGW6quw0yyBIg7mizABblIuWikPlUElLnJtMo8ybtwTeM9c0cJqviWXnpwGln+DvM2fP1dI36npbFxmZL+JjvyeOZJO"
    "0JQKemcrtKX4OxZJ1cpHadoRf509uenpjNa1S1YHkqnICeqm/geGeUIxHAqJnSfKD+krgErykd2blw/wIEuxv9PoDra+R9goMc4i"
    "aWuLeefWNTLfSW6IYeiBy7RotvsCulQkPEMBVEInNZ9XSNFq1GyXtXBL1YSXJ4IkKWXTtrNrPuw6rC+AtSfeVbo41Il2hidBslI6"
    "v/Zx2OrvYS9p8Yl3CNv9PlcrL/c6qT0yQoo6d1319I6RCNMRzgvq4eeMxN1FV2waVy2WPSXUXvRvWAiD8R5K+jLywqv1M7n33ffk"
    "5C+l62KQW4sZpyk+0Naj0iSCP11eZWuJ8tmYCNcYlDtaDfsHYLdNNdShu+9yL700E8lQ3he3mVc+ZXZQHNvHc4oh3t3FKNVQPb/g"
    "L4ayzgAUnKa6H6XI2413SX+ghahdgsIh1INP3wA+RgMuy0Q6VhZHk/CbPsXVPUgr4ZPRNLUsLaGttzlc+QwG1+5HgT/l5UK92Q8J"
    "23aloOH3FIvzWAORyyNcWBWoZ/OZsycQ+v64wfz2TtGYBSgIobxeuHUVoVJn6ZS+glW5oIzi6Van6nPWDcquRmV9GpxUKx2ND4ht"
    "3KCVROHDRIs+IypcZ4Lp1Ymz24xkdK0jycTG9cnMqj3/pwJKMzJkIO1K7BPjHIhtVlnErbcP77hw4DY6aPxFIJDnw6rC4r2XOJNI"
    "ojQwn7nmZLWMJ48jV87X6Mkywuk3hYYWolzcof5j8XFpEyLRX3GSZVrYeO34hwpTMcpJNd0fI2kdeG/eM92YlmJkZRcydkb58k7P"
    "qSFIihXaRx/N+cwrfNwZG2C3WsvHwWQ/uHKH5zZONzjtV/QxSZ6jdbLyzVTrfCRF3C6USDjQrLNAiQgBaBfWNmhJ5pW1FhAtXJA/"
    "tmaHjda/WGl+c2e0/MRwu1Tl52SqmBZVtyRsOWTKg1Yc8ImZzS5y0ToMjGYds2aBvqvba6iXiqjmNcHyiKfdrjrdXyh3NwEtn6P/"
    "6LBV+Xibn2jM46rvORzzSWUJlMtKp9AM4rCnOYX7AWXcXKzLbBt6pwed2CZOp/o+HhHnp+0o0ilDfBFskTI2jx5/ZGFXS1WCdMsZ"
    "h9dmobiyMcn8M3IaEz6H1w7oObx+FpolaGxbHN0bToQrU1jEkIoIcoYLaEusHovoJeDBbKPmww+l1rHH2WDkl+bG2SGFwdB0HNle"
    "YvAjmRY/pCVQRhUdGCnro4HgMi6UwhemnhczkBjYBjl7taTABWHihMGAM26ajQzlh1mvZlkkqJ/wjYd4TFHaV0lltYK9TPHKr3Xk"
    "NbVnJzi3kqwB6B7AiM/MXG8JJJHkFya0A2CkFWNt9iueHxYdJKyS39R2IiynLciMZYRceqKC5XlwDEtoBniDxdJW7pPWTWwV9jnz"
    "ASjftn+rxOLt7hr99vk+VIjkVtmhaqX41Q+SzjBSspz/uyejG7+URUfcQYWZn7DZjP6LD8i1sUtRXj6jis+Ww15Omomu+RyaoahA"
    "J6IRjagf3qato2afFRMnVp026Lrh3f+UYoD02YpOBWNHI3K3/7Pfb4r8Mxi0ya9zsFPJgxtQpUznS3CUGxDF7TZ6v74b2gqPtXhJ"
    "IRSrPI47KfLJSotf4PasywFZJpYqoRh6JmJ7awmbB50l1/S10TLPMsBzwom1zhVgSrmm75TBANj+gtGcMgEeDOyYd72hFzaiLLTF"
    "tEvAKYQm1XE0iSgZ/PXJFA+0cAkNUIXt5pLqmlBwXpy0rw95IyKMiIJPHEorkCLWG3kKKSoFSL5HRvHTnd/Iyh2v/WgF8Soq3Gk2"
    "xIKesQS1defPVwOEpvODAbeks49lCiS5vAS2b07ld41L/kG0jtbUNkuBlH5qpWI1kDHD1pd4Eiu4xCXNHTC6uttaoFX1395ejUuc"
    "1V830q86WG8F8MNjIGWJTrKjX6U4xVK0ZpzHtn4rKtvXL9dgfxKv3Ty7MpXGHMbwcFaDhjtyFgPbwt2AamcMXgU44itf/cK88wik"
    "McYizD27LzTwp2XQPKuNN7xbcy+n9w5MAvlTMIEmsAzc7S6QKubS/wTiK6ej7Anp5+iH7q5MLhJ35JglGLdy/K0JjGJVpQS5ULUQ"
    "brAUs5C0IGpatn/Z3ryDsKQDCJLtyczjYH0W9zrIi+1WzBoyuKnmvHRFDT/r4DxKZIl68X0LDwTjHVMSdlP/SQg24D0E4INsNcYL"
    "RmwLtmWsH7doHjVAttE1JNG/ApQCQpFyvxZ4NtxDllT56eiXSbXwemW3c5P92LZexD85ar414PhSpYmWoyYZynqzYFZOhYeB/CuN"
    "czuQdca5eJRPZ3kiPJx+tjcDWse7fiVN0CUyXYe1S9HmtqC4Ui+F4bKNQZoFlANXzZ5FUaZpAWxDa9hwhTKkqa2BxnHOHRZRonms"
    "ko7iR/lBCUsZFzrYBSkcJ6aq2M6J9tffwy9SkQjZPVgCzO29OTHhU/x7mKd3B+tzRomQYZ77ypZpXAytM6VLBDJzdZBmAn0HV2VT"
    "os4PxBqGXMVSJziyKnVH5QQq7FXUj9I0gnHtxJjOPcTiYQbtc4UhcE1/ODGMAk6kVc7/Q24RtbVMyDkg7HO1BfvaIq/noYfN3BWp"
    "S3juncmgviJqTHTr35Mk0qTgpZqf1K9fDwjFDVCXUQ52SApF5NgRTkaD1SLy1Sftxxx8h99wrQ2tYff0Ne0yld+jQNMtVp1dfQ5n"
    "veBXrPDmLxLybzi7IEhUqfJ07WWvA5y/+oPfNkaHLPg9ruJKauT8478Z7t18Bdna8rRSYr8xMg8L1z8vUIh2KftGrIs9PPi4+Pxl"
    "SVn/FhT6o9MrPXnIVUXy33sxksdGUuX04VeIH+xX+MtLLqc54DnonC0XrqAq4tP58SN4E9KRXFWajcCVofbiT9zUUjz0/3u5WArJ"
    "dwD9GTU5Ya4dN58G8t1LLR6CCCb1e2xMitevVgTT1mFXDBFG+r8vLCI/UGCCz3d5V9gatKRuVtXxi7rTNNuo0dUi6+UZ+GRfBf0y"
    "WsdKU8+9yko4/3hws+W44aTlw/EKvY6FDXmdkPZ7RTCO8iXtQ5HJaME9QPy9XeL77rq1Dyk9XXJ0jHqbIsrdWrtMDM2OVGCsl25f"
    "1f5EALi0M3TmqbZzjl+RljMuzTBPCtSQk4uPmQwpzx2XjkgZDvKApOiBwT+cBc7c+TKnJ4K47bz6DuMDZiarrmiq69ekg+mYaPSh"
    "HmuVZadvPIkKn5/8rjoLtlbsz4rgjb9EFC7sFmx3GSdxvQ8JrBCH6TZwiCAT8BXOMBJngJWac5Q+Byb6CuYZHJ3fh4gKhgCQgWoL"
    "QTm72YvEhb05X+dHfpmL5Aa6DpYV82qHBMpd/wzOi0ccdiJfAsdriRBWxwRMI1ybhCA4N1i/TgIz0y1gq5lPw0NF3sKfnmCvN6Yo"
    "uhM4HR84HUOc0DUur9PprPbd6rOWVs7g0YkbOlMalLaknxTmX+95vZBBuDaCaz96FFStROwigD5b1toli5ECvgNudQVFAaKtxRda"
    "Qs14Y5Ms1TItyIOKk7u4rKynL5UPYERzl5MFCWJA4qSy5rqgsx4jy12XlzAPbBtcqn60ke325clfKOTVtRMSHybi+wMyVZ2B92ch"
    "U/k0+arFOfJrQHHlgBBy9ZSRvwzq3/tCtkZi12Q08PHfZeuigVmlcnPnnQVF4jXvrD51E+rBofRIS4JusIBNF7/ts3pDZc4SQfxe"
    "gNKa8/YKfu+6NmjOIlih2ydWnYMRYVqJBM6sSuoZyfCCnpidTGvbvZJb+3QPWlh/2rzQKeJgaPHWBoDYOaA614IR98gxDslW/2/A"
    "wjknqnGoJSoAh38HGitWwUeoLGJ1usqw53Zc8mXwv1vEgL33Zv3ikUGYpibA6UHgNfuoiI3nhaxqF8B/3Uj7WUw1pJTDhyaSu2LU"
    "EMpNCEUWxdasaI0RYfyHhYY1tVaWLeu6Ou0GjrRzutYE7OJVd5Rrr8Cd+LqEe6CwI2V4mdu9seRoyKii01qHSLBBtiUBz6rNYIMa"
    "sfOOgDZbP+md90Kyf3Ic9h1ysaHj2xfhi8WU2Rok+OwEuOAPUUIwAvhFTPApbBbBnXR5IZ3D/N6kTZgFdrID9bHz4HI3XlsOM6cl"
    "2cnOq7M+xs6T0tuPbgIoNfxnurLG4Crrq6Y0ra3hcio60Kda1cCybP4rOgMXUWvnxahebCUGnCUqtblZMxW7X5ANQhOF97IsgmRH"
    "x3gantY0iyfu4JzH5Bh11TImVf+dqDVpbNu96Pc0MeEask3UchChnqNJsN1u1f9FuRs63vWbANG4kH4WY9H5OLFH1T0yY2FNwhyK"
    "7577X53YSfCLQ90bZZLskMm3oU1Q7X6h2rGhiri3+4rcN003ZaGvSV46QJTSpH9WR4tHrosdQv10pxIlAHlzRapd58Sb/i8/1/xg"
    "uXoVoKTU2pc1kZ3d2V5wGfDuD7Ry5F74upSTbsCHItA9g6wR4uZJfGg02BwZ9RqYAAXrVu5zcMz4U1VvtHSIx7fyAMZE2cCwfAxa"
    "N/qZluJCYafEUD8EfJWAQnHtjQmRppYwiF7ocqSPdnM7OfA7a0b4x5u/VJWtBNSEQvkYCy4BypadGCahe1S6gad8SWfmAu+aYe1w"
    "0/esQTygJAHbCNd8ZNH6Eo5sSTWMdaQ7N4jXzxHTNEf6vXbEHDJ+HBKbSwykVX4qIAejMrLU8+l1vvMehNiKtAS/x3feY4cwmPup"
    "NzZf41/MHw6weI+OPT5h6X8KQnfIQtyOj6oO/4udUEC3ApySorm8TsOcfCT/gJAQWwAAAAG8mjRUhgDniiIE7auT6AAApWrCrbNC"
    "F9xnnFaML1QiWZjmHK/RDDYXWPj51J1IurtvSN9CP+aizaWy3sp/qQ+UB2/2pRXb6MWQi9xcfNXBoqcJMlIiPxtKHURFRvmACUdc"
    "InePDmbIjp8HPusoGJIZlxUVaYAt9IEWOMZqK7HJv4mBw45/fbYnPSM8H7Rb4xK+rbhnOq1OS4Sf1XVqsc1M5E6TiPRYgikJt/ta"
    "tyLGSm3MWwfK1HmkdYW2n1pfPqM6hC99Z5LDvjMx/JhMdD+QqsvFr/VopFTIVG3r9N9Z/iTBzaivcmgbo+HTYsl46tV2KWkfZSzo"
    "xN4mb4/O1LKfagxm6suSW1S3oG60XlhXuxHn0DwvvCRamiMZ0EOjZASk5PLXollZgkS7qMy++o6eNwcCVdpCNb3dRetCleoOpOE/"
    "wwO/Cr9jOiYN0XZcE0RhGh2dbetuZ+s5kjP3RIHX4akGS0kJYXYS7klZJofquxi1BPhs4qqpinUEoDPI0HqJAVvwNg00chjWOVIP"
    "RRMOynZqWXC71aBsyobAAhwsSfzCe8JRiwkr/JQbRYbKYGuBITFfy2JH6h34SLOWnQWdNkjwL2y47RMaO/Qv57lwaWuH1FVD6UkN"
    "0Ab1s3m6XLET0IPqfiusBI6s+SqOIqOjIytCMwJp3sqWQv3Q5CL9sp2FMoal3gaXTKHFjgelhR+BzAHcgjndFtC+dyMPq5QHvvNd"
    "F3MnEnFsWAs7wZodn3T61lOMCk5JbdxK4xv8WZRtqL5NF7mdCqlznir+q3mYXJKNBbTU4TdhMeEGEOk7iEkv5kWQ0MdGisn2WrIY"
    "OiEU3DBVhHBD61NZtd9I3XG1JrF1fwASlpHFoxDGcZI5CANAANwwHhAAAAAAAAZE1kAAAA=="
)


if __name__ == "__main__":
    show_portal()
