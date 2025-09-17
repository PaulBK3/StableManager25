"""
CK3 Horse Racing Discord Bot - Phase 1
Handles: Stable registration, Horse registration (stat-pool assignment), Training (2x/week), Dice roller.

Usage:
- Set environment variable DISCORD_TOKEN with your bot token.
- Run: python ck3_horseracing_bot.py

Commands (prefix `!`):
- !registerstable <stable_name>
- !registerhorse <horse_name>
- !assign <horse_name> Speed=15 Stamina=12 Temperament=9
- !mystable
- !roll 3d6+2
- !train <horse_name> <stat>

Notes on mechanics (configurable near top):
- Stat pool: 3 rolls of 3d6 by default.
- Training: roll 1d20. If roll >= 11: +1 to stat. If natural 20: +2. If natural 1: -1 (failure).
- Each stable can perform at most 2 training sessions per 7-day window.

This is a single-file reference implementation. You can expand, secure, or refactor as needed.
"""

import os
import re
import asyncio
from datetime import datetime, timedelta
import secrets
from typing import List, Tuple, Optional

from sqlalchemy import (create_engine, Column, Integer, String, DateTime, ForeignKey, JSON, Boolean)
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker, relationship

import discord
from discord.ext import commands
from dotenv import load_dotenv
import os

load_dotenv()  # take environment variables from .env

# -------------------------------
# Configuration
# -------------------------------
DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///ck3_horseracing.db")
BOT_PREFIX = "!"
STAT_NAMES = ["Speed", "Stamina", "Temperament"]  # adjust or extend as you like
POOLS_COUNT = 3  # number of values in pool
POOLS_DICE = "3d6"  # how each pool value is generated
TRAINING_ROLL = "1d20"
TRAINING_LIMIT_PER_WEEK = 2
TRAINING_WINDOW_DAYS = 7
# -------------------------------

# -------------------------------
# Database setup
# -------------------------------
Base = declarative_base()
engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {})
SessionLocal = sessionmaker(bind=engine)

class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, index=True)  # Discord ID
    discord_id = Column(String, unique=True, index=True, nullable=False)
    stables = relationship("Stable", back_populates="owner")

class Stable(Base):
    __tablename__ = "stables"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    owner_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    level = Column(Integer, default=1)
    training_count = Column(Integer, default=0)
    training_window_start = Column(DateTime, default=datetime.utcnow)

    owner = relationship("User", back_populates="stables")
    horses = relationship("Horse", back_populates="stable")

class Horse(Base):
    __tablename__ = "horses"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    stable_id = Column(Integer, ForeignKey("stables.id"), nullable=False)
    stats = Column(JSON, default={})
    created_at = Column(DateTime, default=datetime.utcnow)
    assign_pending = Column(Boolean, default=False)  # true if pool generated but not yet assigned

    stable = relationship("Stable", back_populates="horses")
    trainings = relationship("TrainingLog", back_populates="horse")

class TrainingLog(Base):
    __tablename__ = "training_logs"
    id = Column(Integer, primary_key=True)
    horse_id = Column(Integer, ForeignKey("horses.id"), nullable=False)
    stat = Column(String, nullable=False)
    roll = Column(Integer, nullable=False)
    delta = Column(Integer, nullable=False)
    created_by = Column(String, nullable=False)  # discord id
    created_at = Column(DateTime, default=datetime.utcnow)

    horse = relationship("Horse", back_populates="trainings")

class PendingPool(Base):
    __tablename__ = "pending_pools"
    id = Column(Integer, primary_key=True)
    horse_name = Column(String, nullable=False)
    owner_discord_id = Column(String, nullable=False)
    pool = Column(JSON, nullable=False)  # list of ints
    created_at = Column(DateTime, default=datetime.utcnow)

Base.metadata.create_all(bind=engine)

# -------------------------------
# Utilities: dice parser & roller
# -------------------------------
DICE_RE = re.compile(r"^(\d*)d(\d+)([+-]\d+)?$")

def parse_dice(expr: str) -> Optional[Tuple[int,int,int]]:
    # returns (num, sides, modifier)
    m = DICE_RE.match(expr.replace(' ', ''))
    if not m:
        return None
    num = int(m.group(1)) if m.group(1) else 1
    sides = int(m.group(2))
    mod = int(m.group(3)) if m.group(3) else 0
    return num, sides, mod


def roll_dice(expr: str) -> Tuple[int, List[int]]:
    parsed = parse_dice(expr)
    if not parsed:
        raise ValueError(f"Invalid dice expression: {expr}")
    num, sides, mod = parsed
    rolls = [secrets.randbelow(sides) + 1 for _ in range(num)]
    total = sum(rolls) + mod
    return total, rolls

# -------------------------------
# Bot setup
# -------------------------------
intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix=BOT_PREFIX, intents=intents)

# -------------------------------
# Helper DB functions
# -------------------------------

def get_or_create_user(db, discord_id: str) -> User:
    user = db.query(User).filter_by(discord_id=discord_id).first()
    if not user:
        user = User(discord_id=discord_id)
        db.add(user)
        db.commit()
        db.refresh(user)
    return user

# -------------------------------
# Commands
# -------------------------------
@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} (id: {bot.user.id})")

@bot.command(name="registerstable")
async def register_stable(ctx, *, stable_name: str):
    db = SessionLocal()
    try:
        user = get_or_create_user(db, str(ctx.author.id))
        # Check if user already has a stable with this name
        existing = db.query(Stable).filter_by(name=stable_name, owner_id=user.id).first()
        if existing:
            await ctx.send(f"You already have a stable named '{stable_name}'.")
            return
        stable = Stable(name=stable_name, owner_id=user.id, level=1, training_count=0, training_window_start=datetime.utcnow())
        db.add(stable)
        db.commit()
        await ctx.send(f"Stable **{stable_name}** created for {ctx.author.mention} at Level 1.")
    finally:
        db.close()

@bot.command(name="mystable")
async def my_stable(ctx):
    db = SessionLocal()
    try:
        user = db.query(User).filter_by(discord_id=str(ctx.author.id)).first()
        if not user:
            await ctx.send("You have no stables. Create one with `!registerstable <name>`.")
            return
        stables = db.query(Stable).filter_by(owner_id=user.id).all()
        if not stables:
            await ctx.send("You have no stables. Create one with `!registerstable <name>`.")
            return
        lines = []
        for s in stables:
            lines.append(f"**{s.name}** (Level {s.level}) — Training used: {s.training_count}/{TRAINING_LIMIT_PER_WEEK} (window start: {s.training_window_start.date()})")
            for h in s.horses:
                stats = ", ".join([f"{k}: {v}" for k,v in (h.stats or {}).items()])
                lines.append(f"  • {h.name} — {stats}")
        await ctx.send("\n".join(lines))
    finally:
        db.close()

@bot.command(name="roll")
async def roll(ctx, *, expr: str):
    try:
        total, rolls = roll_dice(expr)
    except ValueError:
        await ctx.send("Invalid dice expression. Use NdM+K format, e.g. 3d6+2 or 1d20.")
        return
    await ctx.send(f"{ctx.author.mention} rolled **{total}** ({'+'.join(str(r) for r in rolls)})")

@bot.command(name="registerhorse")
async def register_horse(ctx, *, horse_name: str):
    db = SessionLocal()
    try:
        # Ensure user has a stable (use first stable if multiple)
        user = get_or_create_user(db, str(ctx.author.id))
        stable = db.query(Stable).filter_by(owner_id=user.id).first()
        if not stable:
            await ctx.send("You need a stable first. Create one with `!registerstable <name>`.")
            return
        # Check name unique within stable
        existing = db.query(Horse).filter_by(name=horse_name, stable_id=stable.id).first()
        if existing:
            await ctx.send("You already have a horse with that name in your stable.")
            return
        # Generate pool
        pool_values = []
        num, sides, mod = parse_dice(POOLS_DICE)
        for _ in range(POOLS_COUNT):
            total, rolls = roll_dice(POOLS_DICE)
            pool_values.append(total)
        # Create horse placeholder with assign_pending=True
        horse = Horse(name=horse_name, stable_id=stable.id, stats={}, assign_pending=True)
        db.add(horse)
        db.commit()
        pending = PendingPool(horse_name=horse_name, owner_discord_id=str(ctx.author.id), pool=pool_values)
        db.add(pending)
        db.commit()
        await ctx.send(f"Rolled stat pool for **{horse_name}**: {', '.join(str(v) for v in pool_values)}\nAssign them to stats with: `!assign {horse_name} Speed=15 Stamina=12 Temperament=9`\nMake sure to use each value exactly once.")
    finally:
        db.close()

@bot.command(name="assign")
async def assign(ctx, *, args: str):
    """Usage: !assign <horse_name> Speed=15 Stamina=12 Temperament=9"""
    db = SessionLocal()
    try:
        # parse
        parts = args.split()
        if len(parts) < 2:
            await ctx.send("Invalid assign syntax. Example: `!assign Storm Speed=15 Stamina=12 Temperament=9`")
            return
        horse_name = parts[0]
        kv_pairs = parts[1:]
        mapping = {}
        for kv in kv_pairs:
            if '=' not in kv:
                await ctx.send(f"Invalid pair '{kv}'. Use Stat=Value format.")
                return
            k,v = kv.split('=',1)
            k = k.strip().capitalize()
            try:
                v = int(v)
            except ValueError:
                await ctx.send(f"Invalid value for {k}: {v}")
                return
            mapping[k] = v
        # validate stat names
        for req in STAT_NAMES:
            if req not in mapping:
                await ctx.send(f"You must assign a value to {req}.")
                return
        # fetch pending pool
        pending = db.query(PendingPool).filter_by(horse_name=horse_name, owner_discord_id=str(ctx.author.id)).first()
        if not pending:
            await ctx.send("No pending stat pool found for that horse & you. Generate a pool with `!registerhorse <name>`.")
            return
        pool = list(pending.pool)
        assigned_values = list(mapping.values())
        # check multiset equality: assigned values must be permutation of pool
        if sorted(assigned_values) != sorted(pool):
            await ctx.send(f"Assigned values do not match the rolled pool. Rolled pool: {pool}")
            return
        # store stats
        horse = db.query(Horse).filter_by(name=horse_name, stable_id=db.query(Stable).filter_by(owner_id=get_or_create_user(db,str(ctx.author.id)).id).first().id).first()
        if not horse:
            await ctx.send("Horse not found in your stable. Something went wrong.")
            return
        horse.stats = {k: mapping[k] for k in STAT_NAMES}
        horse.assign_pending = False
        db.delete(pending)
        db.commit()
        await ctx.send(f"Horse **{horse_name}** registered with stats: {', '.join(f'{k}: {v}' for k,v in horse.stats.items())}")
    finally:
        db.close()

def reset_training_window_if_needed(stable: Stable):
    now = datetime.utcnow()
    if not stable.training_window_start:
        stable.training_window_start = now
        stable.training_count = 0
        return
    if now - stable.training_window_start >= timedelta(days=TRAINING_WINDOW_DAYS):
        stable.training_window_start = now
        stable.training_count = 0

@bot.command(name="train")
async def train(ctx, horse_name: str, stat: str):
    db = SessionLocal()
    try:
        stat_cap = stat.capitalize()
        if stat_cap not in STAT_NAMES:
            await ctx.send(f"Unknown stat '{stat}'. Known stats: {', '.join(STAT_NAMES)}")
            return
        user = db.query(User).filter_by(discord_id=str(ctx.author.id)).first()
        if not user:
            await ctx.send("You have no stable. Create one first.")
            return
        stable = db.query(Stable).filter_by(owner_id=user.id).first()
        if not stable:
            await ctx.send("You have no stable. Create one first.")
            return
        # reset window if needed
        reset_training_window_if_needed(stable)
        if stable.training_count >= TRAINING_LIMIT_PER_WEEK:
            await ctx.send(f"Your stable has used all {TRAINING_LIMIT_PER_WEEK} training sessions for the current window (started {stable.training_window_start.date()}).")
            return
        horse = db.query(Horse).filter_by(name=horse_name, stable_id=stable.id).first()
        if not horse:
            await ctx.send("Horse not found in your stable.")
            return
        if horse.assign_pending:
            await ctx.send("This horse still has an unassigned stat pool. Assign it first with `!assign`.")
            return
        # perform training roll
        total, rolls = roll_dice(TRAINING_ROLL)
        nat = rolls[0] if len(rolls) == 1 else None
        # determine delta: simple rule: nat20 => +2, nat1 => -1, >=11 => +1, else 0
        delta = 0
        if nat == 20:
            delta = 2
        elif nat == 1:
            delta = -1
        elif total >= 11:
            delta = 1
        # apply change
        old = horse.stats.get(stat_cap, 0)
        new = max(0, old + delta)
        horse.stats[stat_cap] = new
        # update stable training count
        stable.training_count += 1
        # log
        log = TrainingLog(horse_id=horse.id, stat=stat_cap, roll=total, delta=delta, created_by=str(ctx.author.id))
        db.add(log)
        db.commit()
        await ctx.send(f"Training result for **{horse.name}** — rolled {total} ({'+'.join(str(r) for r in rolls)}) -> {stat_cap} {old} -> {new} (delta {delta}). Stable training used: {stable.training_count}/{TRAINING_LIMIT_PER_WEEK}")
    finally:
        db.close()

# -------------------------------
# Run
# -------------------------------
if __name__ == '__main__':
    TOKEN = os.getenv("DISCORD_TOKEN")
    if not TOKEN:
        if not TOKEN:
            print("Please set DISCORD_TOKEN in your environment or .env file.")
            exit(1)
    else:
        bot.run(TOKEN)
