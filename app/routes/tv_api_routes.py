from datetime import datetime, timezone, timedelta
import re
from typing import Optional, Dict, Any, List
from urllib.parse import quote
from fastapi import APIRouter, Request, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from app.database import get_db, desc, Session
from app.models import Movie, Series, Episode, WatchProgress, User, TvLoginCode, SystemSetting
from app.auth import (
    verify_password,
    create_access_token,
    get_current_user,
    init_default_users,
    COOKIE_NAME,
)
from app.config import settings
from app.gdrive import get_gdrive_access_token
from app.routes.movie_routes import (
    deduplicate_movies,
    get_quality_versions,
    get_movie_credits_context,
    is_movie_authorized_for_shared_user,
    get_global_movie_sort_mode,
    sort_movies_list,
    filter_movies_by_query,
)

router = APIRouter(prefix="/api/tv", tags=["Native TV API"])


def _serialize_movie_summary(m: Movie) -> Dict[str, Any]:
    return {
        "id": m.id,
        "gdrive_file_id": m.gdrive_file_id,
        "title": m.title,
        "year": m.year,
        "rating": m.rating,
        "duration": m.duration,
        "resolution": m.resolution or "HD",
        "codec": m.codec or "",
        "original_language": m.original_language or "",
        "genres": m.genres or "",
        "poster": m.poster_path or "",
        "backdrop": m.backdrop_path or m.poster_path or "",
    }


def _serialize_series_summary(s: Series) -> Dict[str, Any]:
    return {
        "id": s.id,
        "title": s.title,
        "year": s.year,
        "rating": s.rating,
        "genres": s.genres or "",
        "original_language": s.original_language or "",
        "seasons_count": len(s.seasons) if s.seasons else 0,
        "episodes_count": len(s.episodes) if s.episodes else 0,
        "poster": s.poster_path or s.backdrop_path or "",
        "backdrop": s.backdrop_path or s.poster_path or "",
    }


def _build_direct_stream_url(
    file_id: str,
    file_name: str,
    db: Session,
) -> str:
    cf_row = db.query(SystemSetting).filter(SystemSetting.key == "cloudflare_worker_url").first()
    cf_url = cf_row.value.strip() if cf_row and cf_row.value else (settings.CLOUDFLARE_WORKER_URL or "")
    cf_url = cf_url.rstrip("/")
    if cf_url and not cf_url.startswith(("http://", "https://")):
        cf_url = "https://" + cf_url

    api_key_row = db.query(SystemSetting).filter(SystemSetting.key == "google_api_key").first()
    google_api_key = api_key_row.value.strip() if api_key_row and api_key_row.value else (settings.GOOGLE_API_KEY or "")
    gdrive_token = get_gdrive_access_token(db) or ""

    if cf_url:
        url = f"{cf_url}/?file_id={quote(file_id)}&name={quote(file_name)}"
        if gdrive_token:
            url += f"&token={quote(gdrive_token)}"
        elif google_api_key:
            url += f"&key={quote(google_api_key)}"
        return url
    if gdrive_token:
        return f"https://www.googleapis.com/drive/v3/files/{quote(file_id)}?alt=media&access_token={quote(gdrive_token)}"
    if google_api_key:
        return f"https://www.googleapis.com/drive/v3/files/{quote(file_id)}?alt=media&key={quote(google_api_key)}"
    return ""


async def _read_auth_payload(request: Request) -> Dict[str, Any]:
    ct = (request.headers.get("content-type") or "").lower()
    if "application/json" in ct:
        try:
            data = await request.json()
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    try:
        form = await request.form()
        return dict(form)
    except Exception:
        return {}


@router.post("/auth/code")
async def tv_auth_with_code(request: Request, db: Session = Depends(get_db)):
    """Authenticate LG webOS TV using a 5-digit one-time TV code."""
    payload = await _read_auth_payload(request)
    raw_code = str(payload.get("code") or "")
    clean_code = re.sub(r"\D", "", raw_code.strip())
    if len(clean_code) != 5:
        return JSONResponse(
            {"status": "error", "error": "Please enter a valid 5-digit numeric TV code."},
            status_code=400,
        )

    tv_code = db.query(TvLoginCode).filter(
        TvLoginCode.code == clean_code,
        TvLoginCode.is_used == False,
    ).first()
    if not tv_code:
        return JSONResponse(
            {"status": "error", "error": "Invalid or expired TV code. Generate a new code in SuperAdmin."},
            status_code=400,
        )

    tv_code.is_used = True
    tv_code.used_at = datetime.now(timezone.utc)
    db.commit()

    user = db.query(User).filter(User.email == "guest@filmsoverweb.com").first()
    if not user or not user.is_active:
        init_default_users(db)
        user = db.query(User).filter(User.email == "guest@filmsoverweb.com").first()

    token = create_access_token(
        {"sub": user.email, "role": user.role, "name": user.name},
        expires_delta=timedelta(hours=24),
    )
    resp = JSONResponse({
        "status": "success",
        "token": token,
        "access_token": token,
        "token_type": "bearer",
        "expires_in": 86400,
        "user": {"email": user.email, "role": user.role, "name": user.name},
    })
    resp.set_cookie(key=COOKIE_NAME, value=token, httponly=True, max_age=86400, samesite="lax", secure=False)
    return resp


@router.post("/auth/login")
async def tv_auth_with_password(request: Request, db: Session = Depends(get_db)):
    """Authenticate LG webOS TV using email and password (7-day persistent session)."""
    payload = await _read_auth_payload(request)
    email = str(payload.get("email") or "").strip().lower()
    password = str(payload.get("password") or "")
    if not email or not password:
        return JSONResponse({"status": "error", "error": "Email and password are required."}, status_code=400)

    user = db.query(User).filter(User.email == email).first()
    if not user or not verify_password(password, user.hashed_password):
        return JSONResponse({"status": "error", "error": "Invalid email address or password."}, status_code=400)
    if not user.is_active:
        return JSONResponse({"status": "error", "error": "Your account has been deactivated."}, status_code=403)

    token = create_access_token({"sub": user.email, "role": user.role, "name": user.name})
    max_age = 60 * 60 * 24 * 7
    resp = JSONResponse({
        "status": "success",
        "token": token,
        "access_token": token,
        "token_type": "bearer",
        "expires_in": max_age,
        "user": {"email": user.email, "role": user.role, "name": user.name},
    })
    resp.set_cookie(key=COOKIE_NAME, value=token, httponly=True, max_age=max_age, samesite="lax", secure=False)
    return resp


@router.get("/home")
async def tv_home(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Home catalog payload for webOS TV: Hero Carousel, Continue Watching, Recent Movies, Recent Series."""
    cw_records = db.query(WatchProgress).filter(
        WatchProgress.user_id == user.id,
        WatchProgress.completed == False,
        WatchProgress.position_seconds > 10,
    ).order_by(desc(WatchProgress.updated_at)).limit(12).all()

    continue_watching = []
    for cw in cw_records:
        if cw.is_episode and cw.episode:
            ep = cw.episode
            ser = ep.series
            series_title = ser.title if ser else "TV Series"
            pct = int((cw.position_seconds / cw.duration_seconds) * 100) if cw.duration_seconds > 0 else 0
            continue_watching.append({
                "id": ep.id,
                "is_episode": True,
                "series_id": ser.id if ser else None,
                "title": f"{series_title} - S{ep.season_number:02d}E{ep.episode_number:02d}",
                "subtitle": ep.title or f"Episode {ep.episode_number}",
                "poster": ep.still_path or (ser.poster_path if ser else "") or "",
                "progress_percent": min(pct, 100),
                "position_seconds": cw.position_seconds,
            })
        elif cw.movie:
            pct = int((cw.position_seconds / cw.duration_seconds) * 100) if cw.duration_seconds > 0 else 0
            continue_watching.append({
                "id": cw.movie.id,
                "is_episode": False,
                "series_id": None,
                "title": cw.movie.title,
                "subtitle": f"{cw.movie.year}" if cw.movie.year else "",
                "poster": cw.movie.poster_path or "",
                "progress_percent": min(pct, 100),
                "position_seconds": cw.position_seconds,
            })

    movie_sort_mode = get_global_movie_sort_mode(db)
    all_recent = deduplicate_movies(sort_movies_list(db.query(Movie).all(), movie_sort_mode))
    recently_added = all_recent[:20]
    all_series = db.query(Series).order_by(desc(Series.created_at)).all()
    recent_series = all_series[:20]

    hero_source = [m for m in all_recent if (m.backdrop_path or m.poster_path)][:10] or all_recent[:10]
    hero_movies = []
    for m in hero_source:
        q_vers = get_quality_versions(m, db)
        item = _serialize_movie_summary(m)
        item["overview"] = m.overview or ""
        item["default_playable_id"] = q_vers[-1]["id"] if q_vers else m.id
        hero_movies.append(item)

    return {
        "status": "success",
        "movie_sort_mode": movie_sort_mode,
        "hero_movies": hero_movies,
        "continue_watching": continue_watching,
        "recently_added": [_serialize_movie_summary(m) for m in recently_added],
        "recent_series": [_serialize_series_summary(s) for s in recent_series],
        "user": {"name": user.name, "email": user.email, "role": user.role},
    }


@router.get("/movies")
async def tv_movies(
    q: Optional[str] = Query(None),
    genre: Optional[str] = Query(None),
    codec: Optional[str] = Query(None),
    sort: Optional[str] = Query(None),
    limit: int = Query(120, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    movie_sort_mode = get_global_movie_sort_mode(db)
    default_sort = "release_date" if movie_sort_mode == "release_date" else "newest"
    effective_sort = sort.strip() if (sort and sort.strip()) else default_sort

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
    total = len(movies)
    paged = movies[offset:offset + limit]

    genres_set = set()
    for m in all_movies:
        if m.genres:
            for g in m.genres.split(","):
                g_clean = g.strip()
                if g_clean:
                    genres_set.add(g_clean)

    return {
        "status": "success",
        "movie_sort_mode": movie_sort_mode,
        "total": total,
        "genres": sorted(genres_set),
        "movies": [_serialize_movie_summary(m) for m in paged],
    }


@router.get("/series")
async def tv_series_list(
    q: Optional[str] = Query(None),
    genre: Optional[str] = Query(None),
    sort: Optional[str] = Query("newest"),
    limit: int = Query(120, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    query = db.query(Series)
    if q and q.strip():
        term = f"%{q.strip()}%"
        query = query.filter(
            (Series.title.ilike(term)) | (Series.cast.ilike(term)) | (Series.creator.ilike(term))
        )
    if genre and genre.strip():
        query = query.filter(Series.genres.ilike(f"%{genre.strip()}%"))

    if sort == "rating":
        query = query.order_by(desc(Series.rating))
    elif sort == "year":
        query = query.order_by(desc(Series.year))
    elif sort == "title":
        query = query.order_by(Series.title.asc())
    else:
        query = query.order_by(desc(Series.created_at))

    all_series = query.all()
    total = len(all_series)
    paged = all_series[offset:offset + limit]

    genres_set = set()
    for s in db.query(Series).all():
        if s.genres:
            for g in s.genres.split(","):
                g_clean = g.strip()
                if g_clean and g_clean != "TV Series":
                    genres_set.add(g_clean)

    return {
        "status": "success",
        "movie_sort_mode": movie_sort_mode,
        "total": total,
        "genres": sorted(genres_set),
        "series": [_serialize_series_summary(s) for s in paged],
    }


@router.get("/series/{series_id}")
async def tv_series_detail(
    series_id: int,
    season: Optional[int] = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    series = db.query(Series).filter(Series.id == series_id).first()
    if not series:
        raise HTTPException(status_code=404, detail="TV Series not found")

    all_episodes = series.episodes or []
    seasons = series.seasons or []
    active_season = season if (season is not None and season in seasons) else (seasons[0] if seasons else 1)

    resume_episode = None
    for ep in all_episodes:
        prog = db.query(WatchProgress).filter(
            WatchProgress.user_id == user.id,
            WatchProgress.episode_id == ep.id,
            WatchProgress.completed == False,
            WatchProgress.position_seconds > 10,
        ).first()
        if prog:
            resume_episode = ep
            break
    if not resume_episode and all_episodes:
        resume_episode = all_episodes[0]

    seasons_map: Dict[int, List[Dict[str, Any]]] = {}
    for ep in all_episodes:
        prog = db.query(WatchProgress).filter(
            WatchProgress.user_id == user.id,
            WatchProgress.episode_id == ep.id,
        ).first()
        pct = int((prog.position_seconds / prog.duration_seconds) * 100) if (prog and prog.duration_seconds > 0) else 0
        ep_dict = {
            "id": ep.id,
            "season_number": ep.season_number,
            "episode_number": ep.episode_number,
            "title": ep.title or f"Episode {ep.episode_number}",
            "overview": ep.overview or "",
            "duration": ep.duration or 0,
            "resolution": ep.resolution or "HD",
            "codec": ep.codec or "",
            "still_path": ep.still_path or series.backdrop_path or series.poster_path or "",
            "progress_percent": min(100, pct),
            "position_seconds": prog.position_seconds if prog else 0.0,
            "completed": prog.completed if prog else False,
        }
        seasons_map.setdefault(ep.season_number, []).append(ep_dict)

    return {
        "status": "success",
        "series": {
            **_serialize_series_summary(series),
            "overview": series.overview or "",
            "creator": series.creator or "",
            "cast": series.cast or "",
            "seasons": seasons,
            "active_season": active_season,
            "resume_episode_id": resume_episode.id if resume_episode else None,
        },
        "episodes_by_season": {str(k): v for k, v in seasons_map.items()},
    }


@router.get("/movie/{movie_id}")
async def tv_movie_detail(
    movie_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    movie = db.query(Movie).filter(Movie.gdrive_file_id == movie_id).first()
    if not movie and str(movie_id).isdigit():
        movie = db.query(Movie).filter(Movie.id == int(movie_id)).first()
    if not movie:
        raise HTTPException(status_code=404, detail="Movie not found")

    if getattr(user, "is_shared", False) and not is_movie_authorized_for_shared_user(movie, user, db):
        raise HTTPException(status_code=403, detail="Shared access denied")

    progress = db.query(WatchProgress).filter(
        WatchProgress.user_id == user.id,
        WatchProgress.movie_id == movie.id,
    ).first()
    quality_versions = get_quality_versions(movie, db)
    default_playable_id = quality_versions[-1]["id"] if quality_versions else movie.id

    related = []
    if movie.genres:
        first_genre = movie.genres.split(",")[0].strip()
        raw_related = db.query(Movie).filter(
            Movie.id != movie.id,
            Movie.genres.ilike(f"%{first_genre}%"),
        ).all()
        related = [_serialize_movie_summary(m) for m in deduplicate_movies(raw_related)[:10]]

    credits_data = await get_movie_credits_context(movie, db)

    return {
        "status": "success",
        "id": movie.id,
        "gdrive_file_id": movie.gdrive_file_id,
        "title": movie.title,
        "year": movie.year,
        "rating": movie.rating,
        "duration": movie.duration,
        "genres": movie.genres or "",
        "original_language": movie.original_language or "",
        "overview": movie.overview or "",
        "director": movie.director or "",
        "cast": movie.cast or "",
        "poster": movie.poster_path or "",
        "backdrop": movie.backdrop_path or movie.poster_path or "",
        "progress_seconds": progress.position_seconds if (progress and not progress.completed) else 0.0,
        "default_playable_id": default_playable_id,
        "quality_versions": quality_versions,
        "credits": credits_data,
        "related_movies": related,
    }


@router.get("/search")
async def tv_search(
    q: str = Query(..., min_length=1),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    term = f"%{q.strip()}%"
    movies_raw = db.query(Movie).filter(
        (Movie.title.ilike(term)) | (Movie.cast.ilike(term)) | (Movie.director.ilike(term))
    ).all()
    series_raw = db.query(Series).filter(
        (Series.title.ilike(term)) | (Series.cast.ilike(term)) | (Series.creator.ilike(term))
    ).all()

    return {
        "status": "success",
        "query": q.strip(),
        "movies": [_serialize_movie_summary(m) for m in deduplicate_movies(movies_raw)[:40]],
        "series": [_serialize_series_summary(s) for s in series_raw[:25]],
    }


@router.get("/stream/movie/{movie_id}")
async def tv_stream_movie(
    movie_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    movie = db.query(Movie).filter(Movie.gdrive_file_id == movie_id).first()
    if not movie and str(movie_id).isdigit():
        movie = db.query(Movie).filter(Movie.id == int(movie_id)).first()
    if not movie:
        raise HTTPException(status_code=404, detail="Movie not found")

    if getattr(user, "is_shared", False) and not is_movie_authorized_for_shared_user(movie, user, db):
        raise HTTPException(status_code=403, detail="Shared access denied")

    progress = db.query(WatchProgress).filter(
        WatchProgress.user_id == user.id,
        WatchProgress.movie_id == movie.id,
    ).first()
    initial_time = progress.position_seconds if (progress and not progress.completed) else 0.0

    token_data = {"sub": user.email, "role": user.role}
    user_token = create_access_token(token_data)
    base_url = str(request.base_url).rstrip("/")

    direct_url = _build_direct_stream_url(movie.gdrive_file_id, movie.file_name, db)
    raw_url = f"{base_url}/stream/raw/{movie.id}?token={quote(user_token)}"
    transmux_url = f"{base_url}/stream/transmux/{movie.id}?token={quote(user_token)}"
    compat_url = f"{base_url}/stream/transmux/{movie.id}?compat=1&token={quote(user_token)}"
    transmux_ac3_url = f"{base_url}/stream/transmux/{movie.id}?acodec=ac3&token={quote(user_token)}"

    quality_versions = get_quality_versions(movie, db)
    return {
        "status": "success",
        "media_type": "movie",
        "id": movie.id,
        "title": movie.title,
        "subtitle": f"{movie.year or ''} {movie.resolution or ''}".strip(),
        "original_language": movie.original_language or "",
        "resolution": movie.resolution or "HD",
        "codec": movie.codec or "",
        "file_name": movie.file_name,
        "gdrive_file_id": movie.gdrive_file_id,
        "initial_time": initial_time,
        "duration_seconds": (movie.duration or 0) * 60,
        "direct_url": direct_url or raw_url,
        "raw_url": raw_url,
        "transmux_url": transmux_url,
        "compat_url": compat_url,
        "transmux_ac3_url": transmux_ac3_url,
        "quality_versions": quality_versions,
    }


@router.get("/stream/episode/{episode_id}")
async def tv_stream_episode(
    episode_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    episode = db.query(Episode).filter(Episode.id == episode_id).first()
    if not episode:
        raise HTTPException(status_code=404, detail="Episode not found")
    series = episode.series
    if not series:
        raise HTTPException(status_code=404, detail="Series not found")

    progress = db.query(WatchProgress).filter(
        WatchProgress.user_id == user.id,
        WatchProgress.episode_id == episode.id,
    ).first()
    initial_time = progress.position_seconds if (progress and not progress.completed) else 0.0

    all_eps = series.episodes or []
    next_ep = None
    prev_ep = None
    for idx, ep in enumerate(all_eps):
        if ep.id == episode.id:
            if idx + 1 < len(all_eps):
                n = all_eps[idx + 1]
                next_ep = {
                    "id": n.id,
                    "title": f"S{n.season_number:02d}E{n.episode_number:02d} - {n.title or 'Episode ' + str(n.episode_number)}",
                }
            if idx - 1 >= 0:
                p = all_eps[idx - 1]
                prev_ep = {
                    "id": p.id,
                    "title": f"S{p.season_number:02d}E{p.episode_number:02d} - {p.title or 'Episode ' + str(p.episode_number)}",
                }
            break

    user_token = create_access_token({"sub": user.email, "role": user.role})
    base_url = str(request.base_url).rstrip("/")

    direct_url = _build_direct_stream_url(episode.gdrive_file_id, episode.file_name, db)
    raw_url = f"{base_url}/stream/episode/raw/{episode.id}?token={quote(user_token)}"
    transmux_url = f"{base_url}/stream/transmux/episode/{episode.id}?token={quote(user_token)}"
    compat_url = f"{base_url}/stream/transmux/episode/{episode.id}?compat=1&token={quote(user_token)}"
    transmux_ac3_url = f"{base_url}/stream/transmux/episode/{episode.id}?acodec=ac3&token={quote(user_token)}"

    return {
        "status": "success",
        "media_type": "episode",
        "id": episode.id,
        "series_id": series.id,
        "title": series.title,
        "subtitle": f"S{episode.season_number:02d}E{episode.episode_number:02d} · {episode.title or 'Episode ' + str(episode.episode_number)}",
        "original_language": series.original_language or "",
        "resolution": episode.resolution or "HD",
        "codec": episode.codec or "",
        "file_name": episode.file_name,
        "gdrive_file_id": episode.gdrive_file_id,
        "initial_time": initial_time,
        "duration_seconds": (episode.duration or 0) * 60,
        "direct_url": direct_url or raw_url,
        "raw_url": raw_url,
        "transmux_url": transmux_url,
        "compat_url": compat_url,
        "transmux_ac3_url": transmux_ac3_url,
        "next_episode": next_ep,
        "prev_episode": prev_ep,
    }
