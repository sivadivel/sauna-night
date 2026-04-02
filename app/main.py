import os
import secrets
from dotenv import load_dotenv
from fastapi import FastAPI, Request, Depends, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from .database import engine, get_db
from .models import Base, User, Invite, Poll, PollOption, Vote, Message
from .auth import hash_password, verify_password, get_current_user, require_admin

load_dotenv()
Base.metadata.create_all(bind=engine)

app = FastAPI()
app.add_middleware(
    SessionMiddleware,
    secret_key=os.getenv("SECRET_KEY", "dev-secret-change-me"),
)

templates = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "templates"))


# ── Helpers ──────────────────────────────────────────────────────────────────

def redirect(path: str):
    return RedirectResponse(url=path, status_code=303)


def _poll_context(poll, user_id):
    """Return vote counts and whether the current user has already voted."""
    if poll is None:
        return None, set(), False, None
    user_vote = next((v for v in poll.votes if v.user_id == user_id), None)
    voted_option_id = user_vote.option_id if user_vote else None
    vote_counts = {opt.id: len(opt.votes) for opt in poll.options}
    total = sum(vote_counts.values())
    return vote_counts, total, bool(user_vote), voted_option_id


# ── Setup (first-run admin creation) ─────────────────────────────────────────

@app.get("/setup", response_class=HTMLResponse)
def setup_get(request: Request, db: Session = Depends(get_db)):
    if db.query(User).first():
        return redirect("/")
    return templates.TemplateResponse("setup.html", {"request": request, "error": None})


@app.post("/setup", response_class=HTMLResponse)
def setup_post(
    request: Request,
    username: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    if db.query(User).first():
        return redirect("/")
    if len(password) < 8:
        return templates.TemplateResponse(
            "setup.html", {"request": request, "error": "Password must be at least 8 characters."}
        )
    user = User(
        username=username,
        email=email.lower(),
        hashed_password=hash_password(password),
        is_admin=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    request.session["user_id"] = user.id
    return redirect("/")


# ── Auth ──────────────────────────────────────────────────────────────────────

@app.get("/login", response_class=HTMLResponse)
def login_get(request: Request, db: Session = Depends(get_db)):
    if not db.query(User).first():
        return redirect("/setup")
    return templates.TemplateResponse("login.html", {"request": request, "error": None})


@app.post("/login", response_class=HTMLResponse)
def login_post(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(User.email == email.lower()).first()
    if not user or not verify_password(password, user.hashed_password):
        return templates.TemplateResponse(
            "login.html", {"request": request, "error": "Invalid email or password."}
        )
    request.session["user_id"] = user.id
    return redirect("/")


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return redirect("/login")


@app.get("/register/{token}", response_class=HTMLResponse)
def register_get(token: str, request: Request, db: Session = Depends(get_db)):
    invite = db.query(Invite).filter(Invite.token == token, Invite.used == False).first()
    if not invite:
        return templates.TemplateResponse(
            "error.html", {"request": request, "message": "This invite link is invalid or has already been used."}
        )
    return templates.TemplateResponse("register.html", {"request": request, "token": token, "error": None})


@app.post("/register/{token}", response_class=HTMLResponse)
def register_post(
    token: str,
    request: Request,
    username: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    invite = db.query(Invite).filter(Invite.token == token, Invite.used == False).first()
    if not invite:
        return templates.TemplateResponse(
            "error.html", {"request": request, "message": "This invite link is invalid or has already been used."}
        )
    if len(password) < 8:
        return templates.TemplateResponse(
            "register.html", {"request": request, "token": token, "error": "Password must be at least 8 characters."}
        )
    if db.query(User).filter(User.email == email.lower()).first():
        return templates.TemplateResponse(
            "register.html", {"request": request, "token": token, "error": "Email already registered."}
        )
    if db.query(User).filter(User.username == username).first():
        return templates.TemplateResponse(
            "register.html", {"request": request, "token": token, "error": "Username already taken."}
        )
    user = User(
        username=username,
        email=email.lower(),
        hashed_password=hash_password(password),
    )
    db.add(user)
    invite.used = True
    invite.used_by = username
    db.commit()
    db.refresh(user)
    request.session["user_id"] = user.id
    return redirect("/")


# ── Dashboard ─────────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, db: Session = Depends(get_db)):
    try:
        user = get_current_user(request, db)
    except HTTPException:
        return redirect("/login")

    poll = (
        db.query(Poll)
        .order_by(Poll.created_at.desc())
        .first()
    )
    vote_counts, total_votes, has_voted, voted_option_id = _poll_context(poll, user.id)
    recent_messages = (
        db.query(Message).order_by(Message.created_at.desc()).limit(5).all()
    )
    return templates.TemplateResponse(
        "dashboard.html",
        {
            "request": request,
            "user": user,
            "poll": poll,
            "vote_counts": vote_counts,
            "total_votes": total_votes,
            "has_voted": has_voted,
            "voted_option_id": voted_option_id,
            "recent_messages": recent_messages,
        },
    )


# ── Voting ────────────────────────────────────────────────────────────────────

@app.post("/polls/{poll_id}/vote", response_class=HTMLResponse)
def cast_vote(
    poll_id: int,
    request: Request,
    option_id: int = Form(...),
    db: Session = Depends(get_db),
):
    try:
        user = get_current_user(request, db)
    except HTTPException:
        return redirect("/login")

    poll = db.get(Poll, poll_id)
    if not poll or poll.is_closed:
        raise HTTPException(status_code=400, detail="Poll not available.")

    existing = db.query(Vote).filter(Vote.poll_id == poll_id, Vote.user_id == user.id).first()
    if existing:
        existing.option_id = option_id
    else:
        db.add(Vote(poll_id=poll_id, option_id=option_id, user_id=user.id))
    db.commit()
    db.refresh(poll)

    vote_counts, total_votes, has_voted, voted_option_id = _poll_context(poll, user.id)
    return templates.TemplateResponse(
        "partials/poll_votes.html",
        {
            "request": request,
            "poll": poll,
            "vote_counts": vote_counts,
            "total_votes": total_votes,
            "has_voted": has_voted,
            "voted_option_id": voted_option_id,
            "user": user,
        },
    )


# ── Messages ──────────────────────────────────────────────────────────────────

@app.get("/messages", response_class=HTMLResponse)
def messages_page(request: Request, db: Session = Depends(get_db)):
    try:
        user = get_current_user(request, db)
    except HTTPException:
        return redirect("/login")

    messages = db.query(Message).order_by(Message.created_at.desc()).all()
    return templates.TemplateResponse(
        "messages.html", {"request": request, "user": user, "messages": messages}
    )


@app.post("/messages", response_class=HTMLResponse)
def post_message(
    request: Request,
    content: str = Form(...),
    db: Session = Depends(get_db),
):
    try:
        user = get_current_user(request, db)
    except HTTPException:
        return redirect("/login")

    content = content.strip()
    if not content:
        raise HTTPException(status_code=400)

    msg = Message(content=content, user_id=user.id)
    db.add(msg)
    db.commit()
    db.refresh(msg)
    return templates.TemplateResponse(
        "partials/message_item.html", {"request": request, "msg": msg, "user": user}
    )


@app.delete("/messages/{msg_id}", response_class=HTMLResponse)
def delete_message(msg_id: int, request: Request, db: Session = Depends(get_db)):
    try:
        user = get_current_user(request, db)
    except HTTPException:
        return redirect("/login")

    msg = db.get(Message, msg_id)
    if not msg:
        raise HTTPException(status_code=404)
    if msg.user_id != user.id and not user.is_admin:
        raise HTTPException(status_code=403)
    db.delete(msg)
    db.commit()
    return HTMLResponse("")


# ── Admin ─────────────────────────────────────────────────────────────────────

@app.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request, db: Session = Depends(get_db)):
    try:
        user = require_admin(request, db)
    except HTTPException:
        return redirect("/")

    invites = db.query(Invite).order_by(Invite.created_at.desc()).all()
    polls = db.query(Poll).order_by(Poll.created_at.desc()).all()
    base_url = str(request.base_url).rstrip("/")
    return templates.TemplateResponse(
        "admin.html",
        {"request": request, "user": user, "invites": invites, "polls": polls, "base_url": base_url},
    )


@app.post("/admin/invites", response_class=HTMLResponse)
def create_invite(
    request: Request,
    note: str = Form(""),
    db: Session = Depends(get_db),
):
    try:
        require_admin(request, db)
    except HTTPException:
        return redirect("/")

    token = secrets.token_urlsafe(24)
    invite = Invite(token=token, note=note or None)
    db.add(invite)
    db.commit()
    return redirect("/admin")


@app.post("/admin/polls", response_class=HTMLResponse)
def create_poll(
    request: Request,
    title: str = Form(...),
    options: str = Form(...),
    db: Session = Depends(get_db),
):
    try:
        require_admin(request, db)
    except HTTPException:
        return redirect("/")

    option_labels = [o.strip() for o in options.splitlines() if o.strip()]
    if len(option_labels) < 2:
        return redirect("/admin")

    poll = Poll(title=title)
    db.add(poll)
    db.flush()
    for label in option_labels:
        db.add(PollOption(poll_id=poll.id, label=label))
    db.commit()
    return redirect("/")


@app.post("/admin/polls/{poll_id}/close", response_class=HTMLResponse)
def close_poll(poll_id: int, request: Request, db: Session = Depends(get_db)):
    try:
        require_admin(request, db)
    except HTTPException:
        return redirect("/")

    poll = db.get(Poll, poll_id)
    if poll:
        poll.is_closed = True
        db.commit()
    return redirect("/admin")
