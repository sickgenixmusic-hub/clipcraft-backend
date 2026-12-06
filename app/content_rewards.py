"""Content Rewards & Whop Clipping Hub: Indian-view eligibility, rule compliance parser, and earnings tracker."""

from __future__ import annotations

import html as html_lib
import json
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Literal
from urllib.parse import urlparse

import requests
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field


PAID_CLIPPING_PLATFORMS = [
    {
        "id": "whop_content_rewards",
        "name": "Whop / Content Rewards",
        "cpm_range": "$1.00 – $4.00 / 1K views",
        "min_payout": "$1 (via Stripe / Whop Balance)",
        "india_payout_note": "Supports Indian bank payouts in INR via Stripe KYC (PAN + Passport recommended). Filter campaigns marked Worldwide/Global.",
        "best_for": "Highest volume of daily podcast, streamer, and brand clipping campaigns",
        "url": "https://whop.com/content-rewards/",
    },
    {
        "id": "vyro",
        "name": "Vyro (by ViewStats / MrBeast ecosystem)",
        "cpm_range": "~$3.00 / 1K views on major launches",
        "min_payout": "Varies per campaign",
        "india_payout_note": "Supports global creators on approved campaigns; check each campaign's geo-eligibility and strict view-audit rules.",
        "best_for": "Big creator & consumer brand launches with high standardized CPM",
        "url": "https://vyro.com/",
    },
    {
        "id": "clipster",
        "name": "Clipster",
        "cpm_range": "$1.00 – $3.00 / 1K views",
        "min_payout": "$50 on campaign completion",
        "india_payout_note": "Aggregates earnings until campaign ends; verify payout method and country rules per campaign.",
        "best_for": "Longer-running brand and creator clip bounties",
        "url": "https://clipster.gg/",
    },
    {
        "id": "ssemble_rewards",
        "name": "Ssemble Clip Rewards",
        "cpm_range": "Campaign-based PPV / CPM",
        "min_payout": "Per platform cycle",
        "india_payout_note": "Marketplace + clipping rewards; check individual campaign geo rules before posting.",
        "best_for": "Creator clipping campaigns with built-in bounties",
        "url": "https://www.ssemble.com/",
    },
    {
        "id": "clipping_net",
        "name": "Clipping.net",
        "cpm_range": "Campaign-based PPV",
        "min_payout": "Per campaign rules",
        "india_payout_note": "Review campaign rules for India/Worldwide traffic eligibility before submitting.",
        "best_for": "Additional backup clipping campaigns when Whop/Vyro budgets fill up",
        "url": "https://clipping.net/",
    },
]

STARTER_CAMPAIGNS = [
    {
        "id": "cr_global_podcast_01",
        "platform_name": "Whop Content Rewards",
        "title": "Global Tech & AI Podcast Clips",
        "creator": "TechWave Media",
        "cpm_usd": 2.0,
        "region_eligible": "india_worldwide",
        "region_note": "Worldwide views accepted (India views count 100%)",
        "platforms": ["Instagram Reels", "YouTube Shorts"],
        "min_seconds": 15,
        "max_seconds": 45,
        "target_clip_seconds": 30,
        "aspect": "9:16",
        "require_captions": True,
        "require_hook_title": True,
        "require_watermark": True,
        "watermark_text": "@TechWaveClips",
        "hook_title": "WAIT FOR WHAT HE SAID ABOUT AI!",
        "required_hashtags": "#AI #TechShorts #PodcastClips",
        "required_mention": "@techwavemedia",
        "source_url": "https://www.youtube.com/watch?v=QdBZY2fkU-0",
        "campaign_url": "https://whop.com/content-rewards/",
        "rules_text": "Worldwide views accepted including India. Clips must be 15-45 seconds vertical 9:16 with bold captions, a top hook headline, and @TechWaveClips watermark visible.",
    },
    {
        "id": "cr_gaming_global_02",
        "platform_name": "Vyro",
        "title": "GTA & Viral Gaming Highlights",
        "creator": "ApexGaming Network",
        "cpm_usd": 1.5,
        "region_eligible": "india_worldwide",
        "region_note": "All countries allowed — IG Reels & YT Shorts",
        "platforms": ["Instagram Reels", "YouTube Shorts"],
        "min_seconds": 12,
        "max_seconds": 35,
        "target_clip_seconds": 25,
        "aspect": "9:16",
        "require_captions": True,
        "require_hook_title": True,
        "require_watermark": True,
        "watermark_text": "@ApexClips",
        "hook_title": "THIS CLUTCH BROKE THE LOBBY!",
        "required_hashtags": "#GamingShorts #GTAClips #ViralReels",
        "required_mention": "@apexgaming",
        "source_url": "https://www.youtube.com/watch?v=SQ4jZ-EAL88",
        "campaign_url": "https://whop.com/content-rewards/",
        "rules_text": "Global campaign — Indian and international views count. 12-35s vertical clips, high-energy captions, and @ApexClips watermark required.",
    },
    {
        "id": "cr_hindi_finance_03",
        "platform_name": "Whop Content Rewards",
        "title": "Business & Side-Hustle Hindi/Eng Clips",
        "creator": "WealthPulse India",
        "cpm_usd": 1.8,
        "region_eligible": "india_worldwide",
        "region_note": "India-focused campaign (Indian views pay full rate)",
        "platforms": ["Instagram Reels", "YouTube Shorts"],
        "min_seconds": 20,
        "max_seconds": 55,
        "target_clip_seconds": 35,
        "aspect": "9:16",
        "require_captions": True,
        "require_hook_title": True,
        "require_watermark": True,
        "watermark_text": "@WealthPulseIN",
        "hook_title": "99% PEOPLE MISS THIS RULE!",
        "required_hashtags": "#BusinessTips #SideHustleIndia #Shorts",
        "required_mention": "@wealthpulsein",
        "source_url": "https://www.youtube.com/watch?v=k3g_WjLCsXM",
        "campaign_url": "https://whop.com/content-rewards/",
        "rules_text": "India & Worldwide views eligible. 20-55s vertical clips with Karaoke subtitles, top hook banner, and @WealthPulseIN watermark.",
    },
    {
        "id": "cr_us_only_example_04",
        "platform_name": "Clipster",
        "title": "US Luxury Finance Show (Geo-Restricted)",
        "creator": "WallStreet Clips",
        "cpm_usd": 3.5,
        "region_eligible": "tier1_only",
        "region_note": "US/UK/CA/AU views ONLY — Indian views do NOT pay",
        "platforms": ["TikTok", "Instagram Reels"],
        "min_seconds": 20,
        "max_seconds": 60,
        "target_clip_seconds": 35,
        "aspect": "9:16",
        "require_captions": True,
        "require_hook_title": True,
        "require_watermark": True,
        "watermark_text": "@WallStreetClips",
        "hook_title": "HOW MILLIONAIRES THINK DIFFERENTLY",
        "required_hashtags": "#Finance #MoneyMindset",
        "required_mention": "@wallstreetclips",
        "source_url": "https://www.youtube.com/watch?v=QdBZY2fkU-0",
        "campaign_url": "https://whop.com/content-rewards/",
        "rules_text": "STRICTLY US, UK, Canada, and Australia views only. Views from India or Tier-3 countries will be disqualified during audit.",
    },
]


class CampaignCreate(BaseModel):
    platform_name: str = Field(default="Whop Content Rewards", max_length=60)
    title: str = Field(min_length=3, max_length=120)
    creator: str = Field(default="Creator", max_length=80)
    cpm_usd: float = Field(default=1.5, ge=0.1, le=50.0)
    region_eligible: Literal["india_worldwide", "tier1_only"] = "india_worldwide"
    region_note: str = Field(default="Worldwide & India views accepted", max_length=200)
    min_seconds: int = Field(default=15, ge=5, le=180)
    max_seconds: int = Field(default=45, ge=10, le=180)
    target_clip_seconds: int = Field(default=30, ge=10, le=180)
    require_captions: bool = True
    require_hook_title: bool = True
    require_watermark: bool = True
    watermark_text: str = Field(default="", max_length=48)
    logo_data_url: str = Field(default="", max_length=1_500_000)
    logo_position: Literal["top-right", "top-left", "top-center", "bottom-right", "bottom-left", "bottom-center"] = "top-right"
    hook_title: str = Field(default="", max_length=80)
    required_hashtags: str = Field(default="", max_length=200)
    required_mention: str = Field(default="", max_length=80)
    source_url: str = Field(default="", max_length=500)
    campaign_url: str = Field(default="https://whop.com/content-rewards/", max_length=500)
    rules_text: str = Field(default="", max_length=2000)


class RuleAnalyzeRequest(BaseModel):
    rules_text: str = Field(min_length=5, max_length=5000)
    campaign_title: str = Field(default="", max_length=120)
    source_url: str = Field(default="", max_length=500)


class CampaignImportRequest(BaseModel):
    campaign_url: str = Field(min_length=15, max_length=500)


class SubmissionCreate(BaseModel):
    campaign_title: str = Field(min_length=2, max_length=120)
    clip_url: str = Field(min_length=5, max_length=500)
    platform: Literal["Instagram Reels", "YouTube Shorts", "TikTok", "X"] = "Instagram Reels"
    views: int = Field(default=0, ge=0, le=100_000_000)
    cpm_usd: float = Field(default=1.5, ge=0.1, le=50.0)
    indian_eligible: bool = True


class SubmissionUpdate(BaseModel):
    views: int = Field(ge=0, le=100_000_000)
    status: Literal["submitted", "approved", "paid", "rejected"] | None = None


def ensure_content_rewards_tables(db) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS cr_campaigns (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            platform_name TEXT NOT NULL DEFAULT 'Whop Content Rewards',
            creator TEXT NOT NULL DEFAULT '',
            cpm_usd REAL NOT NULL DEFAULT 1.5,
            region_eligible TEXT NOT NULL DEFAULT 'india_worldwide',
            region_note TEXT NOT NULL DEFAULT '',
            platforms_json TEXT NOT NULL DEFAULT '["Instagram Reels","YouTube Shorts"]',
            min_seconds INTEGER NOT NULL DEFAULT 15,
            max_seconds INTEGER NOT NULL DEFAULT 45,
            target_clip_seconds INTEGER NOT NULL DEFAULT 30,
            aspect TEXT NOT NULL DEFAULT '9:16',
            require_captions INTEGER NOT NULL DEFAULT 1,
            require_hook_title INTEGER NOT NULL DEFAULT 1,
            require_watermark INTEGER NOT NULL DEFAULT 1,
            watermark_text TEXT NOT NULL DEFAULT '',
            logo_data_url TEXT NOT NULL DEFAULT '',
            logo_position TEXT NOT NULL DEFAULT 'top-right',
            hook_title TEXT NOT NULL DEFAULT '',
            required_hashtags TEXT NOT NULL DEFAULT '',
            required_mention TEXT NOT NULL DEFAULT '',
            source_url TEXT NOT NULL DEFAULT '',
            campaign_url TEXT NOT NULL DEFAULT '',
            rules_text TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT ''
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS cr_submissions (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            campaign_title TEXT NOT NULL,
            clip_url TEXT NOT NULL,
            platform TEXT NOT NULL DEFAULT 'Instagram Reels',
            views INTEGER NOT NULL DEFAULT 0,
            cpm_usd REAL NOT NULL DEFAULT 1.5,
            indian_eligible INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'submitted',
            created_at TEXT NOT NULL
        )
    """)

    existing_cols = {r[1] for r in db.execute("PRAGMA table_info(cr_campaigns)").fetchall()}
    if "platform_name" not in existing_cols:
        db.execute("ALTER TABLE cr_campaigns ADD COLUMN platform_name TEXT NOT NULL DEFAULT 'Whop Content Rewards'")
    if "logo_data_url" not in existing_cols:
        db.execute("ALTER TABLE cr_campaigns ADD COLUMN logo_data_url TEXT NOT NULL DEFAULT ''")
    if "logo_position" not in existing_cols:
        db.execute("ALTER TABLE cr_campaigns ADD COLUMN logo_position TEXT NOT NULL DEFAULT 'top-right'")

    count = db.execute("SELECT COUNT(*) FROM cr_campaigns").fetchone()[0]
    if count == 0:
        now = datetime.now(timezone.utc).isoformat()
        for item in STARTER_CAMPAIGNS:
            db.execute(
                """
                INSERT INTO cr_campaigns (
                    id, platform_name, title, creator, cpm_usd, region_eligible, region_note,
                    platforms_json, min_seconds, max_seconds, target_clip_seconds,
                    aspect, require_captions, require_hook_title, require_watermark,
                    watermark_text, hook_title, required_hashtags, required_mention,
                    source_url, campaign_url, rules_text, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item["id"], item.get("platform_name", "Whop Content Rewards"), item["title"], item["creator"], item["cpm_usd"],
                    item["region_eligible"], item["region_note"],
                    json.dumps(item["platforms"]),
                    item["min_seconds"], item["max_seconds"], item["target_clip_seconds"],
                    item["aspect"], int(item["require_captions"]),
                    int(item["require_hook_title"]), int(item["require_watermark"]),
                    item["watermark_text"], item["hook_title"],
                    item["required_hashtags"], item["required_mention"],
                    item["source_url"], item["campaign_url"], item["rules_text"], now,
                ),
            )


def _row_to_campaign(cols, row) -> dict:
    raw = dict(zip(cols, row))
    raw["platforms"] = json.loads(raw.pop("platforms_json", '["Instagram Reels","YouTube Shorts"]'))
    raw["require_captions"] = bool(raw.get("require_captions"))
    raw["require_hook_title"] = bool(raw.get("require_hook_title"))
    raw["require_watermark"] = bool(raw.get("require_watermark"))
    raw["cpm_inr"] = round(float(raw.get("cpm_usd", 1.5)) * 85.0)
    return raw


def parse_campaign_rules_smart(rules_text: str, campaign_title: str = "") -> dict:
    """Analyze pasted Whop/Content Rewards rules for Indian-view eligibility and clip settings."""
    text = " ".join((rules_text or "").split())
    low = text.lower()

    # 1. Indian / Geo eligibility check
    blocked_patterns = [
        r"\bus\s*(only|views only|traffic only)\b",
        r"\busa\s*only\b",
        r"\btier\s*1\s*only\b",
        r"\b(no|exclude|excluding|not accepting)\s+india\b",
        r"\bdisqualified.*india\b",
        r"\bonly\s+(us|usa|uk|canada|australia)\b",
        r"\bstrictly\s+(us|usa|uk)\b",
    ]
    allowed_patterns = [
        r"\bworldwide\b",
        r"\bglobal\b",
        r"\ball\s+countries\b",
        r"\bindia\s*(allowed|eligible|accepted|count|focus|only)\b",
        r"\bincluding\s+india\b",
        r"\bany\s+country\b",
    ]

    is_blocked = any(re.search(p, low) for p in blocked_patterns)
    is_allowed = any(re.search(p, low) for p in allowed_patterns)

    if is_blocked:
        indian_status = "blocked"
        indian_message = "Warning: Campaign restricts to US/Tier-1 views. Indian views likely will NOT pay!"
    elif is_allowed:
        indian_status = "allowed"
        indian_message = "Verified: Worldwide / India views are eligible for payout."
    else:
        indian_status = "check_needed"
        indian_message = "Geo-rule not explicitly stated — verify 'Worldwide/India allowed' on Whop before posting."

    # 2. Duration parsing (e.g. "15-45 sec", "min 20s", "at least 15 seconds", "under 60s")
    min_sec, max_sec = 15, 45
    range_match = re.search(r"(\d{1,3})\s*(?:-|to|–)\s*(\d{1,3})\s*(?:s|sec|secs|seconds)\b", low)
    if range_match:
        a, b = int(range_match.group(1)), int(range_match.group(2))
        if 5 <= a < b <= 180:
            min_sec, max_sec = a, b
    else:
        min_m = re.search(r"(?:min|minimum|at least)\s*(\d{1,3})\s*(?:s|sec|secs|seconds)\b", low)
        max_m = re.search(r"(?:max|maximum|under|up to)\s*(\d{1,3})\s*(?:s|sec|secs|seconds)\b", low)
        if min_m:
            min_sec = max(5, min(90, int(min_m.group(1))))
        if max_m:
            max_sec = max(min_sec + 5, min(180, int(max_m.group(1))))

    target_sec = max(15, min(60, round((min_sec + max_sec) / 2)))

    # 3. Watermark / Mention / Hashtags extraction
    mentions = re.findall(r"@[A-Za-z0-9_.]{2,30}", text)
    hashtags = re.findall(r"#[A-Za-z0-9_]{2,30}", text)
    require_watermark = any(k in low for k in ("watermark", "logo", "credit", "tag @", "handle")) or bool(mentions)
    watermark_text = mentions[0] if mentions else (f"@{re.sub(r'[^A-Za-z0-9]', '', campaign_title)[:16]}" if campaign_title else "")

    require_captions = not any(k in low for k in ("no captions", "without captions", "no subtitles"))
    require_hook = True
    aspect = "1:1" if "1:1" in low and "9:16" not in low else "9:16"

    # 4. CPM extraction if present
    cpm_match = re.search(r"\$\s*(\d+(?:\.\d+)?)\s*(?:/|per)?\s*(?:1k|1,000|1000)", low)
    cpm_usd = float(cpm_match.group(1)) if cpm_match else 1.5

    checklist = [
        {"label": "Indian Views Check", "ok": indian_status == "allowed", "detail": indian_message},
        {"label": f"Clip Duration ({min_sec}s - {max_sec}s)", "ok": True, "detail": f"Auto-set target length to {target_sec}s"},
        {"label": "Vertical 9:16 + Subtitles", "ok": True, "detail": "Auto-enabled Karaoke captions & face framing"},
        {
            "label": "Campaign Watermark / Tag",
            "ok": True,
            "detail": f"Auto-burn '{watermark_text}' safely in top-right corner" if watermark_text else "Optional watermark disabled",
        },
    ]

    return {
        "indian_views_status": indian_status,
        "indian_views_message": indian_message,
        "cpm_usd": cpm_usd,
        "cpm_inr": round(cpm_usd * 85.0),
        "min_seconds": min_sec,
        "max_seconds": max_sec,
        "checklist": checklist,
        "preset": {
            "target_clip_seconds": target_sec,
            "aspect": aspect,
            "caption_style": "Viral Shorts" if require_captions else "Minimal Style",
            "framing": "smart",
            "show_hook_title": require_hook,
            "hook_title": f"{campaign_title.upper()[:36]} — WATCH THIS!" if campaign_title else "WAIT FOR THE END!",
            "watermark_text": watermark_text if require_watermark else "",
            "required_hashtags": " ".join(hashtags[:6]) or "#Shorts #Reels #Viral",
            "required_mention": mentions[0] if mentions else "",
        },
    }


def fetch_content_rewards_campaign(campaign_url: str) -> dict:
    """Safely fetch public campaign metadata & rules from a contentrewards.com campaign URL."""
    parsed = urlparse((campaign_url or "").strip())
    if parsed.scheme != "https" or parsed.netloc.lower() not in ("contentrewards.com", "www.contentrewards.com"):
        raise HTTPException(400, "Please enter a valid https://contentrewards.com/c/campaigns/... URL")
    if not parsed.path.startswith("/c/campaigns/"):
        raise HTTPException(400, "URL must point to a /c/campaigns/... page")

    try:
        resp = requests.get(
            campaign_url.strip(),
            timeout=10,
            headers={"User-Agent": "Mozilla/5.0 (compatible; ClipCraftStudio/1.0)"},
        )
    except requests.RequestException as exc:
        raise HTTPException(502, f"Could not reach contentrewards.com: {exc}") from exc

    if resp.status_code != 200:
        raise HTTPException(502, f"Content Rewards returned HTTP {resp.status_code}")

    raw_html = resp.text
    # Extract plain readable text (strip scripts/styles)
    no_scripts = re.sub(r"<script[^>]*>.*?</script>|<style[^>]*>.*?</style>", " ", raw_html, flags=re.S | re.I)
    plain = html_lib.unescape(re.sub(r"<[^>]+>", " ", no_scripts))
    plain = " ".join(plain.split())

    title = ""
    m_og_title = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']', raw_html, re.I)
    if m_og_title:
        title = html_lib.unescape(m_og_title.group(1)).strip()
    elif re.search(r"<title>(.*?)</title>", raw_html, re.I | re.S):
        title = html_lib.unescape(re.search(r"<title>(.*?)</title>", raw_html, re.I | re.S).group(1)).strip()
    title = re.sub(r":\s*Earn\s+\$[\d.]+\s+per\s+1K\s+Views$", "", title, flags=re.I).strip()

    desc = ""
    m_og_desc = re.search(r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']+)["\']', raw_html, re.I)
    if m_og_desc:
        desc = html_lib.unescape(m_og_desc.group(1)).strip()

    # Extract organization name and rate from embedded JSON
    creator = "Content Rewards Brand"
    m_org = re.search(r'\\"organizationName\\":\\"([^\\"]+)\\"', raw_html)
    if m_org:
        creator = m_org.group(1).strip()

    cpm_usd = 1.0
    m_rate = re.search(r'\\"rate\\":(\d+)', raw_html)
    if m_rate:
        cpm_usd = round(int(m_rate.group(1)) / 100.0, 2)
    else:
        m_cpm_txt = re.search(r"\$\s*(\d+(?:\.\d+)?)\s*per\s*1,?000", desc + " " + plain, re.I)
        if m_cpm_txt:
            cpm_usd = float(m_cpm_txt.group(1))

    min_payout_usd = 10.0
    m_min_p = re.search(r'\\"minPayout\\":(\d+)', raw_html)
    if m_min_p:
        min_payout_usd = round(int(m_min_p.group(1)) / 100.0, 2)

    # Extract snippet of campaign brief between title and "Accepting clips" / "TikTok"
    brief = desc
    m_brief = re.search(r"Join Campaign\s+(?:Reach\s+)?(.{20,900}?)(?:Accepting clips|TikTok\s+Per 1K)", plain, re.I)
    if m_brief:
        brief = m_brief.group(1).strip()

    # Extract YouTube / Twitch links / channels and hashtags from page
    yt_links = re.findall(r"https?://(?:www\.|m\.|clips\.)?(?:youtube\.com|youtu\.be|twitch\.tv)/[^\s\"'<>\\]+", raw_html)
    yt_source = next(
        (u for u in yt_links if "watch?v=" in u or "youtu.be/" in u or "/videos/" in u or "/clip/" in u or "clips.twitch.tv/" in u),
        yt_links[0] if yt_links else "",
    )
    hashtags = list(dict.fromkeys(re.findall(r"#[A-Za-z0-9_]{2,25}", raw_html)))
    clean_tags = [t for t in hashtags if t.lower() not in ("#main", "#fff", "#000")]

    analysis = parse_campaign_rules_smart(f"{brief} {desc}", title)
    if clean_tags:
        analysis["preset"]["required_hashtags"] = " ".join(clean_tags[:5])

    return {
        "title": title or "Content Rewards Campaign",
        "creator": creator,
        "cpm_usd": cpm_usd,
        "cpm_inr": round(cpm_usd * 85.0),
        "min_payout_usd": min_payout_usd,
        "min_views_for_payout": int((min_payout_usd / max(0.01, cpm_usd)) * 1000),
        "brief": brief,
        "description": desc,
        "source_url": yt_source,
        "campaign_url": campaign_url.strip(),
        "analysis": analysis,
    }


def create_content_rewards_router(plan_connection, current_user_dep, require_admin_dep) -> APIRouter:
    router = APIRouter(prefix="/api/content-rewards", tags=["content-rewards"])

    @router.get("/platforms")
    def list_platforms():
        return {"platforms": PAID_CLIPPING_PLATFORMS}

    @router.get("/campaigns")
    def list_campaigns(indian_only: bool = True):
        with plan_connection() as db:
            ensure_content_rewards_tables(db)
            query = "SELECT * FROM cr_campaigns"
            params = ()
            if indian_only:
                query += " WHERE region_eligible = ?"
                params = ("india_worldwide",)
            query += " ORDER BY cpm_usd DESC, created_at DESC"
            cur = db.execute(query, params)
            cols = [d[0] for d in cur.description]
            campaigns = [_row_to_campaign(cols, r) for r in cur.fetchall()]
        return {"campaigns": campaigns, "indian_only": indian_only}

    @router.post("/campaigns")
    def create_campaign(payload: CampaignCreate, _admin: dict = Depends(require_admin_dep)):
        cid = f"cr_{uuid.uuid4().hex[:10]}"
        now = datetime.now(timezone.utc).isoformat()

        # Smart auto-import if a contentrewards.com campaign URL was pasted into title or source_url
        cr_link = ""
        for candidate in (payload.title.strip(), payload.source_url.strip(), payload.campaign_url.strip()):
            if "contentrewards.com/c/campaigns/" in candidate and (
                payload.title.strip().startswith("https://contentrewards.com/c/campaigns/") or not payload.rules_text.strip()
            ):
                cr_link = candidate
                break

        title = payload.title.strip()
        creator = payload.creator.strip()
        cpm_usd = payload.cpm_usd
        region_eligible = payload.region_eligible
        region_note = payload.region_note.strip()
        source_url = payload.source_url.strip()
        campaign_url = payload.campaign_url.strip()
        hook_title = payload.hook_title.strip()
        required_hashtags = payload.required_hashtags.strip()
        rules_text = payload.rules_text.strip()

        if cr_link:
            try:
                imported = fetch_content_rewards_campaign(cr_link)
                if title.startswith("http") or not title:
                    title = imported.get("title") or title
                if not creator or creator == "Creator":
                    creator = imported.get("creator") or creator
                if imported.get("cpm_usd"):
                    cpm_usd = float(imported["cpm_usd"])
                if imported.get("source_url") and (not source_url or "contentrewards.com" in source_url):
                    source_url = imported["source_url"]
                campaign_url = imported.get("campaign_url") or campaign_url
                if not rules_text:
                    rules_text = imported.get("brief") or imported.get("description") or rules_text
                analysis = imported.get("analysis") or {}
                if analysis.get("indian_views_status") == "blocked":
                    region_eligible = "tier1_only"
                    region_note = analysis.get("indian_views_message") or region_note
                if not hook_title:
                    hook_title = (analysis.get("preset") or {}).get("hook_title") or hook_title
                if not required_hashtags or required_hashtags == "#Shorts #Reels #Viral":
                    required_hashtags = (analysis.get("preset") or {}).get("required_hashtags") or required_hashtags
            except Exception:
                pass

        with plan_connection() as db:
            ensure_content_rewards_tables(db)
            db.execute(
                """
                INSERT INTO cr_campaigns (
                    id, platform_name, title, creator, cpm_usd, region_eligible, region_note,
                    platforms_json, min_seconds, max_seconds, target_clip_seconds,
                    aspect, require_captions, require_hook_title, require_watermark,
                    watermark_text, logo_data_url, logo_position, hook_title, required_hashtags, required_mention,
                    source_url, campaign_url, rules_text, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid, payload.platform_name.strip(), title, creator, cpm_usd,
                    region_eligible, region_note,
                    json.dumps(["Instagram Reels", "YouTube Shorts"]),
                    payload.min_seconds, payload.max_seconds, payload.target_clip_seconds,
                    "9:16", int(payload.require_captions),
                    int(payload.require_hook_title), int(payload.require_watermark),
                    payload.watermark_text.strip(), payload.logo_data_url.strip(), payload.logo_position,
                    hook_title,
                    required_hashtags, payload.required_mention.strip(),
                    source_url, campaign_url,
                    rules_text, now,
                ),
            )
            db.commit()
        return {"status": "created", "id": cid, "title": title}

    @router.delete("/campaigns/{campaign_id}")
    def delete_campaign(campaign_id: str, _admin: dict = Depends(require_admin_dep)):
        with plan_connection() as db:
            ensure_content_rewards_tables(db)
            db.execute("DELETE FROM cr_campaigns WHERE id = ?", (campaign_id,))
            db.commit()
        return {"status": "deleted"}

    @router.post("/analyze-rules")
    def analyze_rules(payload: RuleAnalyzeRequest):
        analysis = parse_campaign_rules_smart(payload.rules_text, payload.campaign_title)
        analysis["source_url"] = payload.source_url.strip()
        return analysis

    @router.post("/import-url")
    def import_campaign_from_url(payload: CampaignImportRequest):
        return fetch_content_rewards_campaign(payload.campaign_url)

    @router.get("/submissions")
    def list_submissions(user: dict = Depends(current_user_dep)):
        with plan_connection() as db:
            ensure_content_rewards_tables(db)
            cur = db.execute(
                "SELECT * FROM cr_submissions WHERE user_id = ? ORDER BY created_at DESC LIMIT 100",
                (user["sub"],),
            )
            cols = [d[0] for d in cur.description]
            items = []
            total_views = 0
            total_usd = 0.0
            for r in cur.fetchall():
                item = dict(zip(cols, r))
                item["indian_eligible"] = bool(item.get("indian_eligible", 1))
                est_usd = round((int(item["views"]) / 1000.0) * float(item["cpm_usd"]), 2)
                item["est_usd"] = est_usd
                item["est_inr"] = round(est_usd * 85.0)
                total_views += int(item["views"])
                total_usd += est_usd
                items.append(item)

        return {
            "submissions": items,
            "summary": {
                "total_clips": len(items),
                "total_views": total_views,
                "est_usd": round(total_usd, 2),
                "est_inr": round(total_usd * 85.0),
            },
        }

    @router.post("/submissions")
    def create_submission(payload: SubmissionCreate, user: dict = Depends(current_user_dep)):
        sid = uuid.uuid4().hex[:12]
        now = datetime.now(timezone.utc).isoformat()
        with plan_connection() as db:
            ensure_content_rewards_tables(db)
            db.execute(
                """
                INSERT INTO cr_submissions (
                    id, user_id, campaign_title, clip_url, platform,
                    views, cpm_usd, indian_eligible, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'submitted', ?)
                """,
                (
                    sid, user["sub"], payload.campaign_title.strip(),
                    payload.clip_url.strip(), payload.platform,
                    payload.views, payload.cpm_usd, int(payload.indian_eligible), now,
                ),
            )
            db.commit()
        return {"status": "created", "id": sid}

    @router.patch("/submissions/{submission_id}")
    def update_submission(submission_id: str, payload: SubmissionUpdate, user: dict = Depends(current_user_dep)):
        with plan_connection() as db:
            ensure_content_rewards_tables(db)
            row = db.execute(
                "SELECT user_id FROM cr_submissions WHERE id = ?", (submission_id,)
            ).fetchone()
            if not row or row[0] != user["sub"]:
                raise HTTPException(404, "Submission not found")
            if payload.status:
                db.execute(
                    "UPDATE cr_submissions SET views = ?, status = ? WHERE id = ?",
                    (payload.views, payload.status, submission_id),
                )
            else:
                db.execute(
                    "UPDATE cr_submissions SET views = ? WHERE id = ?",
                    (payload.views, submission_id),
                )
            db.commit()
        return {"status": "updated"}

    @router.delete("/submissions/{submission_id}")
    def delete_submission(submission_id: str, user: dict = Depends(current_user_dep)):
        with plan_connection() as db:
            ensure_content_rewards_tables(db)
            db.execute(
                "DELETE FROM cr_submissions WHERE id = ? AND user_id = ?",
                (submission_id, user["sub"]),
            )
            db.commit()
        return {"status": "deleted"}

    return router
