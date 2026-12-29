from __future__ import annotations
from fastapi import APIRouter, Request, Depends, HTTPException, Query, Form, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from typing import Optional, Dict, Any, List, Tuple
from datetime import datetime, timezone, timedelta
import re
import secrets
from app.database import get_db, desc, Session, utc_now, get_json_db
from app.models import Movie, Series, Episode, WatchProgress, User, MovieSharePin, SystemSetting
from app.auth import get_current_user, require_role, decode_access_token, create_access_token

router = APIRouter(tags=["Movies & Library"])
templates = Jinja2Templates(directory="app/templates")

def parse_res_num(r_str: Optional[str]) -> int:
    r = (r_str or "").lower()
    if "4k" in r or "2160" in r or "uhd" in r:
        return 2160
    elif "1080" in r or "fhd" in r:
        return 1080
    elif "720" in r or "hd" in r:
        return 720
    elif "480" in r or "sd" in r:
        return 480
    return 1080

def get_quality_versions(movie: Movie, db: Session):
    """
    Finds all available quality/resolution versions of the same movie in Google Drive library.
    Matches primarily by tmdb_id, or by normalized title and year.
    Returns list of dicts ordered from highest quality (4K/2160p) down to 1080p, 720p, etc.
    """
    if movie.tmdb_id:
        matches = db.query(Movie).filter(Movie.tmdb_id == movie.tmdb_id).all()
    elif movie.title and movie.year:
        matches = db.query(Movie).filter(
            Movie.title.ilike(movie.title.strip()),
            Movie.year == movie.year
        ).all()
    else:
        matches = db.query(Movie).filter(
            Movie.title.ilike(movie.title.strip())
        ).all()

    # Sort descending by resolution number, then by file size
    matches = sorted(
        matches,
        key=lambda m: (parse_res_num(m.resolution), m.file_size or 0),
        reverse=True
    )

    versions = []
    for m in matches:
        res_num = parse_res_num(m.resolution)
        size_gb = round(m.file_size / (1024 * 1024 * 1024), 2) if m.file_size else None
        size_str = f"{size_gb} GB" if size_gb else ""
        res_label = m.resolution or "HD"

        versions.append({
            "id": m.id,
            "resolution": res_label,
            "quality_val": res_num,
            "file_size": size_str,
            "codec": m.codec or "",
            "file_name": m.file_name,
            "gdrive_file_id": m.gdrive_file_id,
            "is_active": (m.id == movie.id)
        })

    return versions

def deduplicate_movies(movies_list):
    """
    Deduplicates multiple resolution files of the same movie for clean catalog views,
    keeping the highest quality version as primary while preserving relative order.
    """
    seen = {}
    order = []
    for m in movies_list:
        key = m.tmdb_id if m.tmdb_id else ((m.title or "").lower().strip(), m.year)
        if key not in seen:
            seen[key] = m
            order.append(key)
        else:
            prev = seen[key]
            if (parse_res_num(m.resolution), m.file_size or 0) > (parse_res_num(prev.resolution), prev.file_size or 0):
                seen[key] = m
    return [seen[k] for k in order]


def get_global_movie_sort_mode(db: Session) -> str:
    row = db.query(SystemSetting).filter(SystemSetting.key == "movie_sort_mode").first()
    if row and (row.value or "").strip() == "release_date":
        return "release_date"
    return "recently_added"


def _dt_ts(dt_val: Any) -> float:
    if isinstance(dt_val, datetime):
        if dt_val.tzinfo is not None:
            return dt_val.astimezone(timezone.utc).timestamp()
        return dt_val.timestamp()
    return 0.0


def movie_release_sort_key(m: Movie):
    rel = str(getattr(m, "release_date", "") or "").strip()
    year_val = int(m.year or 0)
    if not year_val and len(rel) >= 4 and rel[:4].isdigit():
        year_val = int(rel[:4])
    return (year_val, rel, _dt_ts(getattr(m, "created_at", None)), int(m.id or 0))


def sort_movies_list(movies_list: List[Movie], sort_mode: Optional[str]) -> List[Movie]:
    mode = (sort_mode or "recently_added").strip().lower()
    items = list(movies_list)
    if mode == "rating":
        items.sort(key=lambda m: (float(m.rating or 0.0), movie_release_sort_key(m)), reverse=True)
    elif mode in ("release_date", "year"):
        items.sort(key=movie_release_sort_key, reverse=True)
    elif mode == "title":
        items.sort(key=lambda m: ((m.title or "").lower().strip(), int(m.id or 0)))
    else:
        items.sort(key=lambda m: (_dt_ts(getattr(m, "created_at", None)), int(m.id or 0)), reverse=True)
    return items


def filter_movies_by_query(movies_list: List[Movie], q: Optional[str]) -> List[Movie]:
    if not q or not q.strip():
        return list(movies_list)
    raw_q = q.strip().lower()
    tokens = [t for t in re.split(r"\s+", raw_q) if t]
    if not tokens:
        return list(movies_list)

    matched = []
    for m in movies_list:
        fields = [
            getattr(m, "title", "") or "",
            getattr(m, "original_title", "") or "",
            getattr(m, "cast", "") or "",
            getattr(m, "director", "") or "",
            getattr(m, "genres", "") or "",
            getattr(m, "tagline", "") or "",
            getattr(m, "overview", "") or "",
            getattr(m, "file_name", "") or "",
            str(getattr(m, "year", "") or ""),
            getattr(m, "original_language", "") or "",
        ]
        haystack_raw = " ".join(fields).lower()
        haystack_norm = re.sub(r"[^a-z0-9\s]", "", haystack_raw)
        ok = True
        for tok in tokens:
            tok_norm = re.sub(r"[^a-z0-9]", "", tok)
            if tok in haystack_raw:
                continue
            if tok_norm and tok_norm in haystack_norm:
                continue
            ok = False
            break
        if ok:
            matched.append(m)
    return matched


def apply_global_movie_sort_to_db(db: Session, mode: str) -> str:
    clean_mode = "release_date" if (mode or "").strip() == "release_date" else "recently_added"
    setting = db.query(SystemSetting).filter(SystemSetting.key == "movie_sort_mode").first()
    if not setting:
        setting = SystemSetting(key="movie_sort_mode", value=clean_mode)
        db.add(setting)
    else:
        setting.value = clean_mode
        setting.updated_at = utc_now()

    jdb = get_json_db()
    with jdb.lock:
        current_movies = jdb.get_collection(Movie)
        jdb.collections["movies"] = sort_movies_list(current_movies, clean_mode)
    db.commit()
    return clean_mode

def is_crawler_or_bot(request: Request) -> bool:
    """
    Detects if the request is from a social media crawler/bot (WhatsApp,
    Facebook, Twitter, Telegram, Discord, Slack, etc.) requesting link previews.
    Crawlers scrape Open Graph metadata and must NOT consume or expire
    single-use PIN codes.
    """
    ua = request.headers.get("user-agent", "").lower()
    if not ua:
        return False
    crawler_keywords = (
        "whatsapp",
        "facebookexternalhit",
        "facebot",
        "twitterbot",
        "telegrambot",
        "slackbot",
        "discordbot",
        "linkedinbot",
        "applebot",
        "googlebot",
        "bingbot",
        "duckduckbot",
        "skypeuripreview",
        "vkshare",
        "w3c_validator",
        "meta-externalagent",
        "embedly",
        "quora link preview",
        "pinterest",
        "outbrain",
        "yahoo! slurp",
    )
    return any(bot in ua for bot in crawler_keywords)

def get_movie_og_data(movie: Movie, request: Request) -> dict:
    """
    Generates rich Open Graph and Twitter Card metadata for social media scrapers
    (specifically tailored for WhatsApp, Telegram, and social sharing).
    Ensures high-resolution, lightweight 16:9 images (<300KB) for instant preview cards.
    """
    base_url = str(request.base_url).rstrip("/")
    # Force https if forwarded proto or request is https
    if request.headers.get("x-forwarded-proto") == "https" and base_url.startswith("http://"):
        base_url = "https://" + base_url[7:]

    # Pick image: prefer backdrop (16:9) over poster for landscape social preview cards
    image_url = movie.backdrop_path or movie.poster_path or ""
    if image_url:
        if "image.tmdb.org/t/p/original/" in image_url:
            # WhatsApp prefers images under 300KB. w780 delivers a ~100KB sharp 16:9 JPEG
            image_url = image_url.replace("/original/", "/w780/")
        elif image_url.startswith("/"):
            image_url = f"https://image.tmdb.org/t/p/w780{image_url}"
        elif not image_url.startswith("http"):
            image_url = f"{base_url}/{image_url.lstrip('/')}"
    else:
        image_url = f"{base_url}/static/img/poster-placeholder.png"

    year_str = f" ({movie.year})" if movie.year else ""
    title = f"{movie.title}{year_str}"

    desc_parts = []
    if movie.genres:
        desc_parts.append(movie.genres)
    if movie.resolution:
        desc_parts.append(movie.resolution)
    if movie.duration:
        desc_parts.append(f"{movie.duration} min")
    specs = " • ".join(desc_parts)

    overview = (movie.overview or movie.tagline or "").strip()
    if overview:
        description = f"{specs} | {overview}" if specs else overview
    else:
        description = f"{specs} | Watch {title} on FilmsOverWeb with lossless Google Drive cloud cinema." if specs else f"Watch {title} on FilmsOverWeb with lossless Google Drive cloud cinema."

    if len(description) > 250:
        description = description[:247] + "..."

    return {
        "og_title": f"{title} - FilmsOverWeb",
        "og_description": description,
        "og_image": image_url,
        "og_url": str(request.url),
    }

@router.get("/", response_class=HTMLResponse)
async def home_library(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    # Continue Watching (supports both movies and TV episodes)
    continue_watching_records = db.query(WatchProgress).filter(
        WatchProgress.user_id == user.id,
        WatchProgress.completed == False,
        WatchProgress.position_seconds > 10
    ).order_by(desc(WatchProgress.updated_at)).limit(10).all()

    continue_watching = []
    for cw in continue_watching_records:
        if cw.is_episode and cw.episode:
            ep = cw.episode
            ser = ep.series
            series_title = ser.title if ser else "TV Series"
            percent = int((cw.position_seconds / cw.duration_seconds) * 100) if cw.duration_seconds > 0 else 0
            continue_watching.append({
                "is_episode": True,
                "episode": ep,
                "series": ser,
                "title": f"{series_title} - S{ep.season_number:02d}E{ep.episode_number:02d}",
                "subtitle": ep.title or f"Episode {ep.episode_number}",
                "watch_url": f"/watch/episode/{ep.id}",
                "poster_path": ep.still_path or (ser.poster_path if ser else None),
                "progress_percent": min(percent, 100),
                "position_seconds": cw.position_seconds
            })
        elif cw.movie:
            percent = int((cw.position_seconds / cw.duration_seconds) * 100) if cw.duration_seconds > 0 else 0
            continue_watching.append({
                "is_episode": False,
                "movie": cw.movie,
                "title": cw.movie.title,
                "subtitle": f"{cw.movie.year}" if cw.movie.year else "",
                "watch_url": f"/watch/{cw.movie.id}?select=explicit",
                "poster_path": cw.movie.poster_path,
                "progress_percent": min(percent, 100),
                "position_seconds": cw.position_seconds
            })

    # Home Movie Rail (user personal view cookie if set, otherwise global DB movie_sort_mode)
    movie_sort_mode = get_global_movie_sort_mode(db)
    cookie_sort = request.cookies.get("fow_movie_sort", "").strip()
    view_sort_mode = cookie_sort if cookie_sort in ("release_date", "recently_added") else movie_sort_mode
    ordered_movies = sort_movies_list(db.query(Movie).all(), view_sort_mode)
    all_recent = deduplicate_movies(ordered_movies)
    recently_added = all_recent[:15]

    # Recently Added TV Series
    all_series = db.query(Series).order_by(desc(Series.created_at)).all()
    recent_series = all_series[:15]

    # Top 10 recently added movies for rotating Hero Billboard (prefer movies with backdrop/poster)
    hero_movies = [m for m in all_recent if (m.backdrop_path or m.poster_path)][:10]
    if not hero_movies and all_recent:
        hero_movies = all_recent[:10]
    for m in hero_movies:
        q_vers = get_quality_versions(m, db)
        setattr(m, "default_playable_id", q_vers[-1]["id"] if q_vers else m.id)
    hero_movie = hero_movies[0] if hero_movies else None

    if request.headers.get("x-client") == "webos" or "application/json" in request.headers.get("accept", ""):
        return JSONResponse({
            "status": "success",
            "hero_movies": [
                {
                    "id": m.id,
                    "title": m.title,
                    "year": m.year,
                    "rating": m.rating,
                    "resolution": m.resolution,
                    "codec": m.codec,
                    "overview": m.overview,
                    "backdrop": m.backdrop_path or m.poster_path,
                    "poster": m.poster_path,
                    "default_playable_id": getattr(m, "default_playable_id", m.id)
                } for m in hero_movies
            ],
            "continue_watching": [
                {
                    "id": cw["episode"].id if cw["is_episode"] else cw["movie"].id,
                    "is_episode": cw["is_episode"],
                    "title": cw["title"],
                    "subtitle": cw["subtitle"],
                    "watch_url": cw["watch_url"],
                    "poster": cw["poster_path"],
                    "progress_percent": cw["progress_percent"]
                } for cw in continue_watching
            ],
            "recently_added": [
                {
                    "id": m.id,
                    "title": m.title,
                    "year": m.year,
                    "poster": m.poster_path,
                    "resolution": m.resolution,
                    "codec": m.codec
                } for m in recently_added
            ],
            "recent_series": [
                {
                    "id": s.id,
                    "title": s.title,
                    "year": s.year,
                    "poster": s.poster_path
                } for s in recent_series
            ],
            "user": {
                "name": user.name,
                "role": user.role,
                "email": user.email
            }
        })

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "user": user,
            "hero_movie": hero_movie,
            "hero_movies": hero_movies,
            "continue_watching": continue_watching,
            "recently_added": recently_added,
            "recent_series": recent_series,
            "movie_sort_mode": movie_sort_mode,
            "view_sort_mode": view_sort_mode
        }
    )

@router.post("/movies/view-sort")
async def set_personal_movie_view_sort(
    mode: str = Form(...),
    redirect_to: str = Form("/"),
    user: User = Depends(get_current_user)
):
    """
    Allows any logged-in user (guest, admin, superadmin) to switch their own
    browser view between 'recently_added' and 'release_date' without modifying
    the database or affecting other users.
    """
    if getattr(user, "is_shared", False):
        raise HTTPException(status_code=403, detail="Not available for shared links.")

    clean_mode = "release_date" if (mode or "").strip() == "release_date" else "recently_added"
    safe_target = "/"
    if redirect_to and redirect_to.startswith("/") and not redirect_to.startswith("//"):
        safe_target = redirect_to

    resp = RedirectResponse(url=safe_target, status_code=status.HTTP_302_FOUND)
    resp.set_cookie(
        key="fow_movie_sort",
        value=clean_mode,
        max_age=30 * 24 * 3600,
        httponly=False,
        samesite="lax",
    )
    return resp

@router.get("/movies", response_class=HTMLResponse)
async def browse_movies(
    request: Request,
    q: Optional[str] = Query(None),
    genre: Optional[str] = Query(None),
    codec: Optional[str] = Query(None),
    sort: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    movie_sort_mode = get_global_movie_sort_mode(db)
    cookie_sort = request.cookies.get("fow_movie_sort", "").strip()
    user_default_mode = cookie_sort if cookie_sort in ("release_date", "recently_added") else movie_sort_mode
    default_sort = "release_date" if user_default_mode == "release_date" else "newest"
    effective_sort = sort.strip() if (sort and sort.strip()) else default_sort
    view_sort_mode = "release_date" if effective_sort in ("release_date", "year") else (
        "recently_added" if effective_sort == "newest" else user_default_mode
    )

    all_movies = db.query(Movie).all()
    filtered = list(all_movies)

    if q and q.strip():
        filtered = filter_movies_by_query(filtered, q)

    if genre and genre.strip():
        g_clean_filter = genre.strip().lower()
        filtered = [
            m for m in filtered
            if m.genres and any(g.strip().lower() == g_clean_filter for g in m.genres.split(","))
        ]

    if codec and codec.strip():
        c_clean = codec.strip()
        filtered = [m for m in filtered if (m.codec or "") == c_clean]

    filtered = sort_movies_list(filtered, effective_sort)
    movies = deduplicate_movies(filtered)

    # Collect all available genres for filter bar
    genres_set = set()
    for m in all_movies:
        if m.genres:
            for g in m.genres.split(","):
                g_clean = g.strip()
                if g_clean:
                    genres_set.add(g_clean)

    if request.headers.get("x-client") == "webos" or "application/json" in request.headers.get("accept", ""):
        return JSONResponse({
            "status": "success",
            "movie_sort_mode": movie_sort_mode,
            "movies": [
                {
                    "id": m.id,
                    "title": m.title,
                    "year": m.year,
                    "release_date": getattr(m, "release_date", "") or "",
                    "poster": m.poster_path,
                    "resolution": m.resolution,
                    "codec": m.codec,
                    "rating": m.rating
                } for m in movies
            ]
        })

    return templates.TemplateResponse(
        request=request,
        name="movies.html",
        context={
            "user": user,
            "movies": movies,
            "q": q or "",
            "selected_genre": genre or "",
            "selected_codec": codec or "",
            "selected_sort": effective_sort,
            "movie_sort_mode": movie_sort_mode,
            "view_sort_mode": view_sort_mode,
            "all_genres": sorted(list(genres_set))
        }
    )

def is_movie_authorized_for_shared_user(movie: Movie, user: User, db: Session) -> bool:
    """
    Checks if the requested movie belongs to the movie authorized by the shared 72-hour guest pass.
    Allows exact file match, or any other quality version of the same movie (matched by tmdb_id or title+year).
    """
    if not getattr(user, "is_shared", False):
        return True
    shared_gid = getattr(user, "shared_gdrive_file_id", None)
    shared_mid = getattr(user, "shared_movie_id", None)
    shared_fname = getattr(user, "shared_file_name", None)

    # 1. Direct match
    if shared_gid and movie.gdrive_file_id == shared_gid:
        return True
    if shared_mid is not None and str(movie.id) == str(shared_mid):
        return True
    if shared_fname and movie.file_name == shared_fname:
        return True

    # 2. Match against shared movie's other quality versions
    shared_movie = None
    if shared_gid:
        shared_movie = db.query(Movie).filter(Movie.gdrive_file_id == shared_gid).first()
    if not shared_movie and shared_mid is not None:
        shared_movie = db.query(Movie).filter(Movie.id == int(shared_mid)).first()

    if shared_movie:
        if shared_movie.tmdb_id and movie.tmdb_id and shared_movie.tmdb_id == movie.tmdb_id:
            return True
        if (shared_movie.title and movie.title and
            shared_movie.title.strip().lower() == movie.title.strip().lower() and
            shared_movie.year == movie.year):
            return True

    return False

async def get_movie_credits_context(movie: Movie, db: Session) -> Dict[str, Any]:
    from app.tmdb import get_active_tmdb_key, fetch_movie_credits
    api_key = get_active_tmdb_key(db)
    credits_data = {"directors": [], "cast": []}
    if movie.tmdb_id and api_key:
        credits_data = await fetch_movie_credits(movie.tmdb_id, api_key)

    # Fallback for director if TMDB returned none or is offline
    if not credits_data.get("directors") and movie.director:
        credits_data["directors"] = [{
            "id": None,
            "name": movie.director.strip(),
            "job": "Director",
            "profile_path": None
        }]

    # Fallback for cast if TMDB returned none or is offline
    if not credits_data.get("cast") and movie.cast:
        cast_list = []
        for name in movie.cast.split(","):
            c_name = name.strip()
            if c_name:
                cast_list.append({
                    "id": None,
                    "name": c_name,
                    "character": "",
                    "profile_path": None
                })
        credits_data["cast"] = cast_list

    return credits_data

@router.get("/movie/{movie_id}", response_class=HTMLResponse)
async def movie_detail(
    movie_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    if getattr(user, "is_shared", False):
        # A shared guest pass is strictly for the restricted /share/{token} page,
        # never the full internal webapp page where navbar links would prompt login!
        token = getattr(user, "share_token", None) or getattr(user, "shared_gdrive_file_id", None)
        if token:
            return RedirectResponse(url=f"/share/{token}", status_code=302)

    movie = db.query(Movie).filter(Movie.gdrive_file_id == movie_id).first()
    if not movie and str(movie_id).isdigit():
        movie = db.query(Movie).filter(Movie.id == int(movie_id)).first()

    if not movie:
        raise HTTPException(status_code=404, detail="Movie not found")

    # Check user watch progress
    progress = db.query(WatchProgress).filter(
        WatchProgress.user_id == user.id,
        WatchProgress.movie_id == movie.id
    ).first()

    # Available quality versions in Google Drive
    quality_versions = get_quality_versions(movie, db)
    default_playable = quality_versions[-1] if quality_versions else None
    default_playable_target = str(default_playable["id"]) if default_playable else str(movie.id)

    # Related movies (same genre)
    related = []
    if movie.genres:
        first_genre = movie.genres.split(",")[0].strip()
        raw_related = db.query(Movie).filter(
            Movie.id != movie.id,
            Movie.genres.ilike(f"%{first_genre}%")
        ).all()
        related = deduplicate_movies(raw_related)[:7]

    og_data = get_movie_og_data(movie, request)
    credits_data = await get_movie_credits_context(movie, db)

    if request.headers.get("x-client") == "webos" or "application/json" in request.headers.get("accept", ""):
        return JSONResponse({
            "status": "success",
            "id": movie.id,
            "title": movie.title,
            "year": movie.year,
            "rating": movie.rating,
            "duration": movie.duration,
            "genres": movie.genres,
            "overview": movie.overview,
            "director": movie.director,
            "cast": movie.cast,
            "poster": movie.poster_path,
            "backdrop": movie.backdrop_path or movie.poster_path,
            "default_playable_target": default_playable_target,
            "quality_versions": quality_versions
        })

    return templates.TemplateResponse(
        request=request,
        name="movie_detail.html",
        context={
            "user": user,
            "movie": movie,
            "credits_data": credits_data,
            "progress": progress,
            "quality_versions": quality_versions,
            "default_playable": default_playable,
            "default_playable_target": default_playable_target,
            "related_movies": related,
            "og_data": og_data
        }
    )

@router.get("/watch/{movie_id}", response_class=HTMLResponse)
async def watch_player(
    movie_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    movie = db.query(Movie).filter(Movie.gdrive_file_id == movie_id).first()
    if not movie and str(movie_id).isdigit():
        movie = db.query(Movie).filter(Movie.id == int(movie_id)).first()

    if not movie:
        if getattr(user, "is_shared", False):
            shared_gid = getattr(user, "shared_gdrive_file_id", None)
            if shared_gid:
                real_movie = db.query(Movie).filter(Movie.gdrive_file_id == shared_gid).first()
                if real_movie:
                    return RedirectResponse(url=f"/watch/{real_movie.gdrive_file_id}", status_code=302)

            return templates.TemplateResponse(
                request=request,
                name="share_source_missing.html",
                context={
                    "request": request,
                    "movie_title": getattr(user, "movie_title", ""),
                    "file_name": getattr(user, "shared_file_name", "")
                },
                status_code=404
            )
        raise HTTPException(status_code=404, detail="Movie not found")

    # If user is shared, ensure this movie actually belongs to their authorized shared movie
    if getattr(user, "is_shared", False):
        if not is_movie_authorized_for_shared_user(movie, user, db):
            raise HTTPException(status_code=403, detail="Shared access denied for this movie")

    # All available quality/resolution versions of this movie in Google Drive
    quality_versions = get_quality_versions(movie, db)

    # When a movie has multiple sources, default to the lowest size/resolution source
    # unless a specific source was explicitly selected (via ?select=explicit)
    select_param = request.query_params.get("select")
    if not select_param and quality_versions and len(quality_versions) > 1:
        lowest_version = quality_versions[-1]
        if lowest_version["id"] != movie.id:
            lowest_movie = db.query(Movie).filter(Movie.id == lowest_version["id"]).first()
            if lowest_movie:
                movie = lowest_movie
                for q in quality_versions:
                    q["is_active"] = (q["id"] == movie.id)

    progress = db.query(WatchProgress).filter(
        WatchProgress.user_id == user.id,
        WatchProgress.movie_id == movie.id
    ).first()

    initial_time = progress.position_seconds if progress and not progress.completed else 0.0

    from app.auth import create_access_token
    from datetime import timedelta
    token_data = {"sub": user.email, "role": user.role}
    if getattr(user, "is_shared", False):
        token_data["is_shared"] = True
        token_data["shared_movie_id"] = movie.id
        token_data["shared_gdrive_file_id"] = movie.gdrive_file_id
        token_data["shared_file_name"] = movie.file_name
        token_data["movie_title"] = movie.title
        token_data["share_token"] = getattr(user, "share_token", "")
    user_token = create_access_token(
        token_data,
        expires_delta=timedelta(hours=72) if getattr(user, "is_shared", False) else None
    )

    # Check if movie container or audio needs universal transmuxing
    filename_upper = movie.file_name.upper()
    is_mkv = movie.file_name.lower().endswith(".mkv")
    has_multichannel_audio = any(x in filename_upper for x in ["DD+", "DDP", "DTS", "TRUEHD", "ATMOS", "AC3", "EAC3"])
    needs_transmux = is_mkv or has_multichannel_audio

    from app.models import SystemSetting
    from app.config import settings
    cf_worker_row = db.query(SystemSetting).filter(SystemSetting.key == "cloudflare_worker_url").first()
    cloudflare_worker_url = cf_worker_row.value.strip() if cf_worker_row and cf_worker_row.value else settings.CLOUDFLARE_WORKER_URL

    google_api_key_row = db.query(SystemSetting).filter(SystemSetting.key == "google_api_key").first()
    google_api_key = google_api_key_row.value.strip() if google_api_key_row and google_api_key_row.value else settings.GOOGLE_API_KEY

    from app.gdrive import get_gdrive_access_token
    gdrive_access_token = get_gdrive_access_token(db)

    is_shared = getattr(user, "is_shared", False)
    share_token = getattr(user, "share_token", "") or getattr(user, "shared_gdrive_file_id", "") or movie.gdrive_file_id

    if request.headers.get("x-client") == "webos" or "application/json" in request.headers.get("accept", ""):
        return JSONResponse({
            "status": "success",
            "movie_id": movie.id,
            "gdrive_file_id": movie.gdrive_file_id,
            "file_name": movie.file_name,
            "cloudflare_worker_url": cloudflare_worker_url,
            "google_api_key": google_api_key,
            "gdrive_access_token": gdrive_access_token or "",
            "initial_time": initial_time,
            "duration": (movie.duration or 0) * 60,
            "quality_versions": quality_versions
        })

    resp = templates.TemplateResponse(
        request=request,
        name="watch.html",
        context={
            "user": user,
            "movie": movie,
            "initial_time": initial_time,
            "user_token": user_token,
            "needs_transmux": needs_transmux,
            "quality_versions": quality_versions,
            "cloudflare_worker_url": cloudflare_worker_url,
            "google_api_key": google_api_key,
            "gdrive_access_token": gdrive_access_token or "",
            "is_shared": is_shared,
            "share_token": share_token
        }
    )
    if is_shared:
        max_age_72h = 72 * 3600
        resp.set_cookie(key=f"fow_share_{movie.gdrive_file_id}", value=user_token, max_age=max_age_72h, httponly=True, samesite="lax")
        resp.set_cookie(key="fow_share_token", value=user_token, max_age=max_age_72h, httponly=True, samesite="lax")
    return resp


# --- SuperAdmin Movie Share & 4-Digit PIN Access ---

def cleanup_expired_share_pins(db: Session):
    """Purge any share pin entries older than 72 hours."""
    now = utc_now()
    pins = db.query(MovieSharePin).all()
    changed = False
    for p in pins:
        if p.expires_at and p.expires_at < now:
            db.delete(p)
            changed = True
    if changed:
        db.commit()

def resolve_shared_movie(share: MovieSharePin, db: Session, fallback_file_name: Optional[str] = None) -> Optional[Movie]:
    """
    Finds the active Movie object in the database using immutable Google Drive identifiers.
    Guarantees that even if autoincrement database IDs are re-assigned upon Render redeployments,
    the shared link will NEVER play the wrong movie, and will detect if the file was deleted from Google Drive.
    """
    # 1. Primary lookup: Unique immutable Google Drive file ID
    if getattr(share, "gdrive_file_id", None):
        movie = db.query(Movie).filter(Movie.gdrive_file_id == share.gdrive_file_id).first()
        if movie:
            return movie

    # 2. Secondary lookup: Exact file_name from Google Drive
    fname = getattr(share, "file_name", None) or fallback_file_name
    if fname:
        movie = db.query(Movie).filter(Movie.file_name == fname).first()
        if movie:
            return movie

    # 3. Tertiary fallback: movie_id, but only if its file_name or gdrive_file_id matches or share has neither
    if share.movie_id:
        cand = db.query(Movie).filter(Movie.id == share.movie_id).first()
        if cand:
            if getattr(share, "gdrive_file_id", None) and cand.gdrive_file_id != share.gdrive_file_id:
                return None
            if fname and cand.file_name != fname:
                return None
            return cand

    return None

@router.post("/api/superadmin/movies/{movie_id}/share")
async def generate_movie_share(
    movie_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_role(["superadmin"]))
):
    """
    SuperAdmin generates a single-use shareable link with embedded PIN for this movie using only gdrive_file_id.
    The link stays active until hit by a recipient, which automatically unlocks 72-hour access on their browser,
    and immediately deletes the PIN backend-wide.
    """
    movie = None
    if str(movie_id).isdigit():
        movie = db.query(Movie).filter(Movie.id == int(movie_id)).first()
    if not movie:
        movie = db.query(Movie).filter(Movie.gdrive_file_id == movie_id).first()
    if not movie:
        raise HTTPException(status_code=404, detail="Movie not found")

    cleanup_expired_share_pins(db)

    # 4-digit numeric PIN: "0000" to "9999"
    pin_code = f"{secrets.randbelow(10000):04d}"
    gdrive_id = movie.gdrive_file_id

    share_record = MovieSharePin(
        share_token=gdrive_id,
        movie_id=movie.id,
        gdrive_file_id=gdrive_id,
        file_name=movie.file_name,
        movie_title=movie.title,
        pin_code=pin_code,
        created_by_id=user.id,
        created_at=utc_now(),
        expires_at=None
    )
    db.add(share_record)
    db.commit()

    base_url = str(request.base_url).rstrip("/")
    relative_url = f"/share/{gdrive_id}?pin={pin_code}"
    share_url = f"{base_url}{relative_url}"

    return JSONResponse({
        "success": True,
        "share_token": gdrive_id,
        "gdrive_file_id": gdrive_id,
        "share_url": share_url,
        "relative_url": relative_url,
        "pin_code": pin_code,
        "movie_title": movie.title,
        "movie_year": movie.year,
        "file_name": movie.file_name
    })

@router.get("/share/{token}", response_class=HTMLResponse)
async def view_shared_movie(
    token: str,
    request: Request,
    pin: Optional[str] = Query(None),
    file: Optional[str] = Query(None),
    db: Session = Depends(get_db)
):
    """
    Public entry point for a shared movie link using gdrive_file_id.
    If the URL includes the 4-digit PIN (?pin=...), on first hit it:
    1. Unlocks lossless streaming on this browser for 72 hours (sets cookies).
    2. Immediately expires and deletes the PIN/link from the backend database.
    If already unlocked on this browser, renders with an active 72-hour pass.
    If the source file was deleted from Google Drive, shows share_source_missing.html.
    If not in DB and no active cookie, shows share_expired.html.
    """
    cleanup_expired_share_pins(db)

    # 1. Primary lookup of Movie by gdrive_file_id
    movie = db.query(Movie).filter(Movie.gdrive_file_id == token).first()
    old_share = None
    if not movie:
        old_share = db.query(MovieSharePin).filter(
            (MovieSharePin.share_token == token) | (MovieSharePin.gdrive_file_id == token)
        ).first()
        if old_share and old_share.gdrive_file_id:
            movie = db.query(Movie).filter(Movie.gdrive_file_id == old_share.gdrive_file_id).first()
    if not movie:
        missing_name = (old_share.file_name if old_share else "") or ""
        return templates.TemplateResponse(
            request=request,
            name="share_source_missing.html",
            context={
                "request": request,
                "movie_title": missing_name,
                "file_name": missing_name
            },
            status_code=404
        )

    gdrive_id = movie.gdrive_file_id
    og_data = get_movie_og_data(movie, request)
    credits_data = await get_movie_credits_context(movie, db)

    # Scrapers (WhatsApp, Facebook, Twitter, Telegram, Discord, etc.) visit links to fetch OpenGraph preview images.
    # We MUST return the rich page with og_data, but NEVER consume or expire the single-use PIN!
    if is_crawler_or_bot(request):
        shared_user = User(
            id=0,
            name="Shared Guest",
            email="shared_viewer@guest",
            role="guest",
            is_active=True,
            must_change_password=False
        )
        setattr(shared_user, "is_shared", True)
        setattr(shared_user, "shared_movie_id", movie.id)
        setattr(shared_user, "shared_gdrive_file_id", movie.gdrive_file_id)
        setattr(shared_user, "shared_file_name", movie.file_name)
        setattr(shared_user, "movie_title", movie.title)
        setattr(shared_user, "share_token", gdrive_id)

        quality_versions = get_quality_versions(movie, db)
        default_playable = quality_versions[-1] if quality_versions else None
        default_playable_target = default_playable["gdrive_file_id"] if default_playable else movie.gdrive_file_id

        return templates.TemplateResponse(
            request=request,
            name="movie_detail.html",
            context={
                "user": shared_user,
                "movie": movie,
                "credits_data": credits_data,
                "progress": None,
                "quality_versions": quality_versions,
                "default_playable": default_playable,
                "default_playable_target": default_playable_target,
                "related_movies": [],
                "is_share_page": True,
                "is_unlocked": False,
                "share_token": gdrive_id,
                "og_data": og_data
            }
        )

    # 2. Check if this browser already has a valid 72-hour share cookie for THIS specific movie
    cookie_token = (
        request.cookies.get(f"fow_share_{gdrive_id}") or
        request.cookies.get(f"fow_share_{token}") or
        request.query_params.get("share_token")
    )
    unlocked_payload = None
    if cookie_token:
        payload = decode_access_token(cookie_token)
        if payload and payload.get("is_shared") and (payload.get("shared_gdrive_file_id") == gdrive_id or payload.get("share_token") == token):
            unlocked_payload = payload

    # If this browser already redeemed the PIN and has an active 72h cookie
    if unlocked_payload:
        shared_user = User(
            id=0,
            name="Shared Guest",
            email=unlocked_payload.get("sub", "shared_viewer@guest"),
            role="guest",
            is_active=True,
            must_change_password=False
        )
        setattr(shared_user, "is_shared", True)
        setattr(shared_user, "shared_movie_id", movie.id)
        setattr(shared_user, "shared_gdrive_file_id", movie.gdrive_file_id)
        setattr(shared_user, "shared_file_name", movie.file_name)
        setattr(shared_user, "movie_title", movie.title)
        setattr(shared_user, "share_token", gdrive_id)

        quality_versions = get_quality_versions(movie, db)
        default_playable = quality_versions[-1] if quality_versions else None
        default_playable_target = default_playable["gdrive_file_id"] if default_playable else movie.gdrive_file_id

        return templates.TemplateResponse(
            request=request,
            name="movie_detail.html",
            context={
                "user": shared_user,
                "movie": movie,
                "credits_data": credits_data,
                "progress": None,
                "quality_versions": quality_versions,
                "default_playable": default_playable,
                "default_playable_target": default_playable_target,
                "related_movies": [],
                "is_share_page": True,
                "is_unlocked": True,
                "share_token": gdrive_id,
                "og_data": og_data
            }
        )

    # 3. If not yet unlocked on this browser, look up active share PIN in DB
    share = None
    if pin:
        share = db.query(MovieSharePin).filter(
            MovieSharePin.gdrive_file_id == gdrive_id,
            MovieSharePin.pin_code == str(pin).strip()
        ).first()
        if not share:
            share = db.query(MovieSharePin).filter(
                MovieSharePin.share_token == token,
                MovieSharePin.pin_code == str(pin).strip()
            ).first()
    else:
        share = db.query(MovieSharePin).filter(MovieSharePin.gdrive_file_id == gdrive_id).first()
        if not share:
            share = db.query(MovieSharePin).filter(MovieSharePin.share_token == token).first()

    # If not found in DB and no cookie, the link either was already used on another browser or manually deleted
    if not share:
        return templates.TemplateResponse(
            request=request,
            name="share_expired.html",
            context={"request": request, "og_data": og_data},
            status_code=404
        )

    if share.expires_at and share.expires_at < utc_now():
        db.delete(share)
        db.commit()
        return templates.TemplateResponse(
            request=request,
            name="share_expired.html",
            context={"request": request, "og_data": og_data},
            status_code=410
        )

    # 4. If URL contains the PIN and matches, immediately auto-unlock and consume/delete PIN!
    if pin and str(pin).strip() == str(share.pin_code).strip():
        movie_id = movie.id
        # Consume and delete immediately from backend DB upon first hit
        db.delete(share)
        db.commit()

        # Create 72-hour access token for this browser
        share_payload = {
            "sub": f"shared_viewer_{gdrive_id[:10]}",
            "role": "guest",
            "is_shared": True,
            "shared_movie_id": movie_id,
            "shared_gdrive_file_id": movie.gdrive_file_id,
            "shared_file_name": movie.file_name,
            "movie_title": movie.title,
            "share_token": gdrive_id
        }
        access_token = create_access_token(share_payload, expires_delta=timedelta(hours=72))
        max_age_72h = 72 * 3600

        shared_user = User(
            id=0,
            name="Shared Guest",
            email=f"shared_viewer_{gdrive_id[:10]}",
            role="guest",
            is_active=True,
            must_change_password=False
        )
        setattr(shared_user, "is_shared", True)
        setattr(shared_user, "shared_movie_id", movie.id)
        setattr(shared_user, "shared_gdrive_file_id", movie.gdrive_file_id)
        setattr(shared_user, "shared_file_name", movie.file_name)
        setattr(shared_user, "movie_title", movie.title)
        setattr(shared_user, "share_token", gdrive_id)

        quality_versions = get_quality_versions(movie, db)
        default_playable = quality_versions[-1] if quality_versions else None
        default_playable_target = default_playable["gdrive_file_id"] if default_playable else movie.gdrive_file_id

        resp = templates.TemplateResponse(
            request=request,
            name="movie_detail.html",
            context={
                "user": shared_user,
                "movie": movie,
                "credits_data": credits_data,
                "progress": None,
                "quality_versions": quality_versions,
                "default_playable": default_playable,
                "default_playable_target": default_playable_target,
                "related_movies": [],
                "is_share_page": True,
                "is_unlocked": True,
                "share_token": gdrive_id,
                "og_data": og_data
            }
        )
        resp.set_cookie(key=f"fow_share_{gdrive_id}", value=access_token, max_age=max_age_72h, httponly=True, samesite="lax")
        resp.set_cookie(key=f"fow_share_movie_{movie_id}", value=access_token, max_age=max_age_72h, httponly=True, samesite="lax")
        if default_playable_target:
            resp.set_cookie(key=f"fow_share_{default_playable_target}", value=access_token, max_age=max_age_72h, httponly=True, samesite="lax")
        resp.set_cookie(key="fow_share_token", value=access_token, max_age=max_age_72h, httponly=True, samesite="lax")
        return resp

    # 5. PIN not in URL (or incorrect): Render locked details page where user can enter PIN manually
    shared_user = User(
        id=0,
        name="Shared Guest",
        email="guest@shared.link",
        role="guest",
        is_active=True,
        must_change_password=False
    )
    setattr(shared_user, "is_shared", True)
    setattr(shared_user, "shared_movie_id", movie.id)
    setattr(shared_user, "shared_gdrive_file_id", movie.gdrive_file_id)
    setattr(shared_user, "shared_file_name", movie.file_name)
    setattr(shared_user, "movie_title", movie.title)
    setattr(shared_user, "share_token", gdrive_id)

    quality_versions = get_quality_versions(movie, db)
    default_playable = quality_versions[-1] if quality_versions else None
    default_playable_target = default_playable["gdrive_file_id"] if default_playable else movie.gdrive_file_id

    return templates.TemplateResponse(
        request=request,
        name="movie_detail.html",
        context={
            "user": shared_user,
            "movie": movie,
            "credits_data": credits_data,
            "progress": None,
            "quality_versions": quality_versions,
            "default_playable": default_playable,
            "default_playable_target": default_playable_target,
            "related_movies": [],
            "is_share_page": True,
            "is_unlocked": False,
            "share_token": gdrive_id,
            "og_data": og_data
        }
    )

@router.get("/share/{token}/{pin}", response_class=HTMLResponse)
async def view_shared_movie_path(
    token: str,
    pin: str,
    request: Request,
    db: Session = Depends(get_db)
):
    return await view_shared_movie(token=token, request=request, pin=pin, db=db)

@router.post("/api/share/{token}/verify")
async def verify_share_pin(
    token: str,
    request: Request,
    db: Session = Depends(get_db)
):
    """
    Validates the 4-digit PIN for a shared movie using gdrive_file_id.
    Upon first correct entry:
    1. The PIN and share record are immediately EXPIRED & DELETED from database.
    2. A 72-hour secure authorization cookie is set for this browser.
    3. No other device or browser can ever reuse the PIN.
    """
    data = await request.json()
    entered_pin = str(data.get("pin", "")).strip()

    cleanup_expired_share_pins(db)

    movie = db.query(Movie).filter(Movie.gdrive_file_id == token).first()
    if not movie:
        old_pin = db.query(MovieSharePin).filter(
            (MovieSharePin.share_token == token) | (MovieSharePin.gdrive_file_id == token)
        ).first()
        if old_pin and old_pin.gdrive_file_id:
            movie = db.query(Movie).filter(Movie.gdrive_file_id == old_pin.gdrive_file_id).first()
    if not movie:
        return JSONResponse(
            status_code=404,
            content={
                "success": False,
                "detail": "The source movie file for this share link was removed from Google Drive and is no longer available to play."
            }
        )

    gdrive_id = movie.gdrive_file_id
    share = db.query(MovieSharePin).filter(
        MovieSharePin.gdrive_file_id == gdrive_id,
        MovieSharePin.pin_code == entered_pin
    ).first()
    if not share:
        share = db.query(MovieSharePin).filter(
            MovieSharePin.share_token == token,
            MovieSharePin.pin_code == entered_pin
        ).first()

    if not share:
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "detail": "Incorrect 4-digit PIN code, link has expired or has already been redeemed."
            }
        )

    if share.expires_at and share.expires_at < utc_now():
        db.delete(share)
        db.commit()
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "detail": "This share PIN has expired (72-hour validity limit)."
            }
        )

    # PIN matches! Immediately delete from backend database so it can never be used again.
    movie_id = movie.id
    db.delete(share)
    db.commit()

    # Determine lowest size/resolution version if multiple sources exist
    quality_versions = get_quality_versions(movie, db)
    lowest_version = quality_versions[-1] if quality_versions else None
    playable_gid = lowest_version["gdrive_file_id"] if lowest_version else movie.gdrive_file_id
    playable_id = lowest_version["id"] if lowest_version else movie_id

    # Create 72-hour browser access token
    share_payload = {
        "sub": f"shared_viewer_{gdrive_id[:10]}",
        "role": "guest",
        "is_shared": True,
        "shared_movie_id": movie_id,
        "shared_gdrive_file_id": movie.gdrive_file_id,
        "shared_file_name": movie.file_name,
        "movie_title": movie.title,
        "share_token": gdrive_id
    }
    access_token = create_access_token(share_payload, expires_delta=timedelta(hours=72))
    max_age_72h = 72 * 3600

    resp = JSONResponse({
        "success": True,
        "message": "PIN verified successfully! 72-hour access enabled on this browser.",
        "token": access_token,
        "movie_id": playable_id,
        "gdrive_file_id": playable_gid,
        "watch_url": f"/watch/{playable_gid}?share_token={access_token}"
    })
    resp.set_cookie(key=f"fow_share_{gdrive_id}", value=access_token, max_age=max_age_72h, httponly=True, samesite="lax")
    if playable_gid != gdrive_id:
        resp.set_cookie(key=f"fow_share_{playable_gid}", value=access_token, max_age=max_age_72h, httponly=True, samesite="lax")
    resp.set_cookie(key=f"fow_share_movie_{movie_id}", value=access_token, max_age=max_age_72h, httponly=True, samesite="lax")
    resp.set_cookie(key="fow_share_token", value=access_token, max_age=max_age_72h, httponly=True, samesite="lax")
    return resp


