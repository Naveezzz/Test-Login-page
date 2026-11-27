
import os
import re
import logging
from datetime import datetime, timezone

from flask import Flask, flash, redirect, render_template, request, url_for
from flask_login import (
    LoginManager,
    UserMixin,
    current_user,
    login_required,
    login_user,
    logout_user
)
from flask_sqlalchemy import SQLAlchemy
from flask_wtf.csrf import CSRFProtect
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

from redis.cluster import RedisCluster


app = Flask(__name__)

logging.basicConfig(level=logging.INFO)

# Cloud Run proxy configuration
app.wsgi_app = ProxyFix(
    app.wsgi_app,
    x_for=1,
    x_proto=1,
    x_host=1
)

# Security configuration
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY")

if not app.config["SECRET_KEY"]:
    raise RuntimeError(
        "SECRET_KEY must be configured before starting the application."
    )

# Database configuration
app.config["SQLALCHEMY_DATABASE_URI"] = os.environ.get(
    "DATABASE_URL",
    "sqlite:////tmp/app.db"
)

app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = (
    os.environ.get("COOKIE_SECURE", "0") == "1"
)

db = SQLAlchemy(app)

csrf = CSRFProtect(app)

login_manager = LoginManager(app)
login_manager.login_view = "login"
login_manager.login_message = "Log in to see your dashboard."


# -----------------------------------
# Memorystore for Valkey configuration
# -----------------------------------

VALKEY_HOST = os.environ.get("VALKEY_HOST", "10.10.17.2")
VALKEY_PORT = int(os.environ.get("VALKEY_PORT", "6379"))

VALKEY_CA_PATH = os.environ.get(
    "VALKEY_CA_PATH",
    "/app/certs/valkey-ca.pem"
)

valkey_client = None


def get_valkey_client():
    global valkey_client

    if valkey_client is None:
        valkey_client = RedisCluster(
            host=VALKEY_HOST,
            port=VALKEY_PORT,
            ssl=True,
            ssl_ca_certs=VALKEY_CA_PATH,
            ssl_cert_reqs="required",
            decode_responses=True,
            socket_connect_timeout=5,
            socket_timeout=5
        )

    return valkey_client


# -----------------------------------
# Database models
# -----------------------------------

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False)
    email = db.Column(
        db.String(255),
        unique=True,
        nullable=False,
        index=True
    )
    password_hash = db.Column(db.String(255), nullable=False)
    created_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        nullable=False
    )


class Note(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id"),
        nullable=False
    )
    body = db.Column(db.String(500), nullable=False)
    created_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        nullable=False
    )


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


# -----------------------------------
# Database initialization command
# -----------------------------------

@app.cli.command("init-db")
def init_db():
    with app.app_context():
        db.create_all()

    print("Database tables initialized successfully.")


# -----------------------------------
# Valkey health check
# -----------------------------------

@app.route("/valkey-health")
def valkey_health():
    try:
        client = get_valkey_client()

        response = client.ping()

        if response:
            return {
                "status": "connected",
                "valkey": "PONG"
            }, 200

        return {
            "status": "failed"
        }, 500

    except Exception:
        app.logger.exception("Valkey connection failed")

        return {
            "status": "disconnected",
            "message": "Unable to connect to Valkey"
        }, 503


# -----------------------------------
# Application routes
# -----------------------------------

@app.route("/")
def index():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))

    return redirect(url_for("login"))


@app.route("/signup", methods=["GET", "POST"])
def signup():

    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))

    if request.method == "POST":

        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm", "")

        error = None

        if not name:
            error = "Enter your name."

        elif not EMAIL_RE.match(email):
            error = "Enter a valid email address."

        elif len(password) < 8:
            error = "Use a password with at least 8 characters."

        elif password != confirm:
            error = "The two passwords don't match."

        elif User.query.filter_by(email=email).first():
            error = (
                "An account with this email already exists. "
                "Log in instead."
            )

        if error:
            flash(error, "error")

            return render_template(
                "signup.html",
                name=name,
                email=email
            ), 400

        user = User(
            name=name,
            email=email,
            password_hash=generate_password_hash(password)
        )

        db.session.add(user)
        db.session.commit()

        login_user(user)

        flash("Account created. Welcome!", "success")

        return redirect(url_for("dashboard"))

    return render_template("signup.html")


@app.route("/login", methods=["GET", "POST"])
def login():

    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))

    if request.method == "POST":

        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        user = User.query.filter_by(email=email).first()

        if user and check_password_hash(user.password_hash, password):

            login_user(
                user,
                remember=bool(request.form.get("remember"))
            )

            nxt = request.args.get("next", "")

            if nxt.startswith("/") and not nxt.startswith("//"):
                return redirect(nxt)

            return redirect(url_for("dashboard"))

        flash("Email or password is incorrect.", "error")

        return render_template(
            "login.html",
            email=email
        ), 401

    return render_template("login.html")


@app.route("/logout", methods=["POST"])
@login_required
def logout():

    logout_user()

    flash("You're logged out.", "success")

    return redirect(url_for("login"))


@app.route("/dashboard")
@login_required
def dashboard():

    notes = (
        Note.query
        .filter_by(user_id=current_user.id)
        .order_by(Note.created_at.desc())
        .all()
    )

    return render_template(
        "dashboard.html",
        notes=notes
    )


@app.route("/notes", methods=["POST"])
@login_required
def add_note():

    body = request.form.get("body", "").strip()

    if not body:
        flash("Write something before saving the note.", "error")

    else:

        db.session.add(
            Note(
                user_id=current_user.id,
                body=body[:500]
            )
        )

        db.session.commit()

        flash("Note saved.", "success")

    return redirect(url_for("dashboard"))


@app.route("/notes/<int:note_id>/delete", methods=["POST"])
@login_required
def delete_note(note_id):

    note = Note.query.filter_by(
        id=note_id,
        user_id=current_user.id
    ).first_or_404()

    db.session.delete(note)
    db.session.commit()

    flash("Note deleted.", "success")

    return redirect(url_for("dashboard"))


@app.route("/healthz")
def healthz():
    return {
        "status": "ok"
    }


if __name__ == "__main__":

    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 8080)),
        debug=False
    )
