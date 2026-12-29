from datetime import datetime, timezone
from typing import Optional
from fastapi import APIRouter, Request, Depends, Form, HTTPException, BackgroundTasks, Query, status
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from app.database import get_db, Session, utc_now
from app.models import User, DriveFolder, Movie, Series, Episode
from app.auth import get_current_user, require_role, get_password_hash
from app.gdrive import extract_folder_id, list_files_in_drive_folder, fetch_folder_metadata
from app.parser import parse_filename, parse_episode_info
from app.tmdb import (
    enrich_movie_data,
    enrich_series_data,
    enrich_episode_data,
    get_active_tmdb_key,
    search_movies_tmdb,
    fetch_movie_metadata_by_tmdb_id,
    fetch_movie_images,
)
from app.mailer import generate_secure_password, send_guest_welcome_email

router = APIRouter(prefix="/admin", tags=["Admin Portal"])
templates = Jinja2Templates(directory="app/templates")

# Role dependency: Admin or SuperAdmin
admin_only = require_role(["admin", "superadmin"])

@router.get("/folders", response_class=HTMLResponse)
async def list_folders(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(admin_only)
):
    folders = db.query(DriveFolder).all()
    total_movies = db.query(Movie).count()
    return templates.TemplateResponse(
        request=request,
        name="admin/folders.html",
        context={
            "user": user,
            "folders": folders,
            "total_movies": total_movies,
            "message": None,
            "error": None
        }
    )

@router.post("/folders/add")
async def add_folder(
    request: Request,
    folder_input: str = Form(...),
    custom_name: str = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(admin_only)
):
    folder_id = extract_folder_id(folder_input)
    if not folder_id:
        folders = db.query(DriveFolder).all()
        return templates.TemplateResponse(
            request=request,
            name="admin/folders.html",
            context={
                "user": user,
                "folders": folders,
                "total_movies": db.query(Movie).count(),
                "error": "Invalid Google Drive folder URL or ID. Please provide a valid link."
            },
            status_code=400
        )

    # Check if already added
    existing = db.query(DriveFolder).filter(DriveFolder.folder_id == folder_id).first()
    if existing:
        folders = db.query(DriveFolder).all()
        return templates.TemplateResponse(
            request=request,
            name="admin/folders.html",
            context={
                "user": user,
                "folders": folders,
                "total_movies": db.query(Movie).count(),
                "error": f"Folder '{existing.folder_name or folder_id}' is already registered."
            },
            status_code=400
        )

    # Fetch folder title from Google Drive or use custom name
    meta = await fetch_folder_metadata(folder_id, db)
    folder_name = custom_name.strip() if custom_name and custom_name.strip() else meta.get("name", f"Drive Folder ({folder_id[:8]})")

    new_folder = DriveFolder(
        folder_id=folder_id,
        folder_name=folder_name,
        folder_url=folder_input.strip(),
        created_by_id=user.id
    )
    db.add(new_folder)
    db.commit()

    return RedirectResponse(url="/admin/folders", status_code=status.HTTP_302_FOUND)

@router.post("/folders/{folder_id}/delete")
async def delete_folder(
    folder_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(admin_only)
):
    folder = db.query(DriveFolder).filter(DriveFolder.id == folder_id).first()
    if folder:
        # Collect affected series before deleting episodes in this folder
        folder_episodes = db.query(Episode).filter(Episode.folder_id == folder.id).all()
        series_ids = {ep.series_id for ep in folder_episodes if ep.series_id}

        db.delete(folder)
        db.commit()

        # Clean up any series that no longer have any episodes
        for s_id in series_ids:
            remaining = db.query(Episode).filter(Episode.series_id == s_id).all()
            if not remaining:
                s_obj = db.query(Series).filter(Series.id == s_id).first()
                if s_obj:
                    db.delete(s_obj)
        db.commit()

    return RedirectResponse(url="/admin/folders", status_code=status.HTTP_302_FOUND)

_ACTIVE_SYNCS = set()

async def perform_sync_folder(folder_db_id: int, db_factory):
    """Background task to sync movies and TV series from Google Drive folder and enrich via TMDB."""
    if folder_db_id in _ACTIVE_SYNCS:
        print(f"[SYNC] Folder ID {folder_db_id} sync is already running in background. Skipping duplicate trigger.")
        return
    _ACTIVE_SYNCS.add(folder_db_id)

    db = db_factory()
    try:
        folder = db.query(DriveFolder).filter(DriveFolder.id == folder_db_id).first()
        if not folder:
            return

        print(f"[SYNC] Starting scan for Google Drive Folder '{folder.folder_name}' ({folder.folder_id})...")
        files = await list_files_in_drive_folder(folder.folder_id, db)
        print(f"[SYNC] Found {len(files)} video files in folder.")

        # Classify active files currently present in Google Drive
        active_movie_file_ids = set()
        active_episode_file_ids = set()

        for f in files:
            fid = f.get("id")
            if not fid:
                continue
            filename = f.get("name", "")
            folder_path = f.get("folder_path", [])
            if parse_episode_info(filename, folder_path):
                active_episode_file_ids.add(fid)
            else:
                active_movie_file_ids.add(fid)

        # 1. Detect and delete removed movies that were previously indexed under this folder
        existing_movies = db.query(Movie).filter(Movie.folder_id == folder.id).all()
        deleted_movies = 0
        for m in existing_movies:
            if m.gdrive_file_id not in active_movie_file_ids:
                print(f"[SYNC] Movie '{m.title}' (file: {m.file_name}, id: {m.id}) was removed from Google Drive folder '{folder.folder_name}'. Deleting from library.")
                db.delete(m)
                deleted_movies += 1

        # 2. Detect and delete removed TV episodes that were previously indexed under this folder
        existing_episodes = db.query(Episode).filter(Episode.folder_id == folder.id).all()
        deleted_episodes = 0
        affected_series_ids = set()
        for ep in existing_episodes:
            if ep.gdrive_file_id not in active_episode_file_ids:
                print(f"[SYNC] Episode '{ep.title}' (file: {ep.file_name}, id: {ep.id}) was removed from Google Drive folder '{folder.folder_name}'. Deleting from library.")
                if ep.series_id:
                    affected_series_ids.add(ep.series_id)
                db.delete(ep)
                deleted_episodes += 1

        # 3. Clean up any Series that now have no remaining episodes
        deleted_series = 0
        for s_id in affected_series_ids:
            remaining_eps = db.query(Episode).filter(Episode.series_id == s_id).all()
            if not remaining_eps:
                series_obj = db.query(Series).filter(Series.id == s_id).first()
                if series_obj:
                    print(f"[SYNC] Series '{series_obj.title}' (id: {series_obj.id}) has no remaining episodes. Deleting series.")
                    db.delete(series_obj)
                    deleted_series += 1
            else:
                series_obj = db.query(Series).filter(Series.id == s_id).first()
                if series_obj:
                    series_obj.total_episodes = len(remaining_eps)
                    distinct_seasons = {e.season_number for e in remaining_eps if e.season_number}
                    series_obj.total_seasons = len(distinct_seasons) if distinct_seasons else 1

        if deleted_movies > 0 or deleted_episodes > 0 or deleted_series > 0:
            db.commit()
            print(f"[SYNC] Purged removed items: {deleted_movies} movies, {deleted_episodes} TV episodes, and {deleted_series} empty series.")

        tmdb_key = get_active_tmdb_key(db)

        synced_movies = 0
        synced_episodes = 0
        for f in files:
            try:
                gdrive_file_id = f["id"]
                filename = f["name"]
                folder_path = f.get("folder_path", [])

                # Check if this video is an episode of a TV/Web Series
                ep_info = parse_episode_info(filename, folder_path)
                if ep_info:
                    # Check if episode already indexed
                    episode = db.query(Episode).filter(Episode.gdrive_file_id == gdrive_file_id).first()
                    if not episode:
                        # Find or create Series
                        series_title = ep_info["series_title"]
                        series = db.query(Series).filter(
                            (Series.title.ilike(series_title)) | 
                            (Series.original_title.ilike(series_title))
                        ).first()

                        if not series:
                            smeta = await enrich_series_data(series_title, ep_info["year"], tmdb_key)
                            series = Series(
                                folder_id=folder.id,
                                title=smeta["title"],
                                original_title=smeta["original_title"],
                                year=smeta["year"],
                                tmdb_id=smeta["tmdb_id"],
                                overview=smeta["overview"],
                                tagline=smeta["tagline"],
                                poster_path=smeta["poster_path"],
                                backdrop_path=smeta["backdrop_path"],
                                rating=smeta["rating"],
                                vote_count=smeta["vote_count"],
                                genres=smeta["genres"],
                                cast=smeta["cast"],
                                creator=smeta["creator"],
                                original_language=smeta["original_language"],
                                total_seasons=smeta["total_seasons"],
                                total_episodes=smeta["total_episodes"]
                            )
                            db.add(series)
                            db.commit()
                            db.refresh(series)

                        # Enrich episode metadata
                        ep_meta = await enrich_episode_data(
                            series.tmdb_id,
                            ep_info["season_number"],
                            ep_info["episode_number"],
                            ep_info["episode_title"],
                            tmdb_key
                        )

                        episode = Episode(
                            series_id=series.id,
                            folder_id=folder.id,
                            season_number=ep_info["season_number"],
                            episode_number=ep_info["episode_number"],
                            title=ep_meta["title"],
                            overview=ep_meta["overview"],
                            still_path=ep_meta["still_path"],
                            air_date=ep_meta["air_date"],
                            rating=ep_meta["rating"],
                            duration=ep_meta["duration"],
                            gdrive_file_id=gdrive_file_id,
                            file_name=filename,
                            file_size=f.get("size", 0),
                            mime_type=f.get("mimeType", "video/mp4"),
                            codec=ep_info["codec"],
                            resolution=ep_info["resolution"]
                        )
                        db.add(episode)
                        db.commit()
                        synced_episodes += 1
                    else:
                        if episode.folder_id != folder.id:
                            episode.folder_id = folder.id
                            db.commit()
                else:
                    # Standalone Movie
                    movie = db.query(Movie).filter(Movie.gdrive_file_id == gdrive_file_id).first()
                    if not movie:
                        parsed = parse_filename(filename)
                        meta = await enrich_movie_data(parsed["title"], parsed["year"], tmdb_key)

                        movie = Movie(
                            gdrive_file_id=gdrive_file_id,
                            folder_id=folder.id,
                            file_name=filename,
                            file_size=f.get("size", 0),
                            mime_type=f.get("mimeType", "video/mp4"),
                            codec=parsed["codec"],
                            resolution=parsed["resolution"],
                            tmdb_id=meta["tmdb_id"],
                            title=meta["title"],
                            original_title=meta["original_title"],
                            year=meta["year"],
                            release_date=meta.get("release_date", ""),
                            overview=meta["overview"],
                            tagline=meta["tagline"],
                            poster_path=meta["poster_path"],
                            backdrop_path=meta["backdrop_path"],
                            rating=meta["rating"],
                            vote_count=meta["vote_count"],
                            duration=meta["duration"],
                            genres=meta["genres"],
                            cast=meta["cast"],
                            director=meta["director"],
                            trailer_url=meta["trailer_url"],
                            original_language=meta.get("original_language", "English")
                        )
                        db.add(movie)
                        db.commit()
                        synced_movies += 1
                    else:
                        if movie.folder_id != folder.id:
                            movie.folder_id = folder.id
                            db.commit()
            except Exception as item_err:
                print(f"[SYNC] Error indexing file '{f.get('name')}': {item_err}")
                db.rollback()

        # Update folder counts & keep DB sort order if global release_date sort is active
        from app.routes.movie_routes import get_global_movie_sort_mode, sort_movies_list
        from app.database import get_json_db
        if synced_movies > 0 and get_global_movie_sort_mode(db) == "release_date":
            jdb = get_json_db()
            with jdb.lock:
                jdb.collections["movies"] = sort_movies_list(jdb.get_collection(Movie), "release_date")

        m_count = db.query(Movie).filter(Movie.folder_id == folder.id).count()
        ep_count = db.query(Episode).filter(Episode.folder_id == folder.id).count()
        folder.movie_count = m_count + ep_count
        folder.last_synced_at = datetime.now(timezone.utc)
        db.commit()
        print(f"[SYNC] Successfully synced folder '{folder.folder_name}'. Added: {synced_movies} movies, {synced_episodes} TV episodes. Deleted: {deleted_movies} movies, {deleted_episodes} episodes, {deleted_series} empty series.")
    except Exception as e:
        print(f"[SYNC] Error during folder sync: {e}")
        db.rollback()
    finally:
        _ACTIVE_SYNCS.discard(folder_db_id)
        db.close()

@router.post("/folders/{folder_id}/sync")
async def sync_folder(
    folder_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(admin_only)
):
    from app.database import SessionLocal
    folder = db.query(DriveFolder).filter(DriveFolder.id == folder_id).first()
    if not folder:
        raise HTTPException(status_code=404, detail="Folder not found")

    background_tasks.add_task(perform_sync_folder, folder.id, SessionLocal)
    return RedirectResponse(url="/admin/folders?synced=started", status_code=status.HTTP_302_FOUND)

# --- Guest Management with Gmail Automation ---

@router.get("/guests", response_class=HTMLResponse)
async def list_guests(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(admin_only)
):
    guests = db.query(User).filter(User.role == "guest").order_by(User.created_at.desc()).all()
    return templates.TemplateResponse(
        request=request,
        name="admin/guests.html",
        context={
            "user": user,
            "guests": guests,
            "new_credentials": None,
            "mail_status": None,
            "error": None
        }
    )

@router.post("/guests/create")
async def create_guest(
    request: Request,
    email: str = Form(...),
    name: str = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(admin_only)
):
    clean_email = email.strip().lower()
    
    # Check if user already exists
    existing = db.query(User).filter(User.email == clean_email).first()
    if existing:
        guests = db.query(User).filter(User.role == "guest").order_by(User.created_at.desc()).all()
        return templates.TemplateResponse(
            request=request,
            name="admin/guests.html",
            context={
                "user": user,
                "guests": guests,
                "error": f"A user with email '{clean_email}' already exists with role '{existing.role}'."
            },
            status_code=400
        )

    # Auto-generate secure password
    raw_password = generate_secure_password(length=12)
    hashed = get_password_hash(raw_password)

    new_guest = User(
        email=clean_email,
        name=name.strip() if name and name.strip() else "Guest User",
        hashed_password=hashed,
        role="guest",
        is_active=True,
        must_change_password=True
    )
    db.add(new_guest)
    db.commit()
    db.refresh(new_guest)

    # Determine login URL for the guest
    base_url = str(request.base_url).rstrip("/")
    login_url = f"{base_url}/login"

    # Send Welcome Email using Google Mail automation
    mail_ok, mail_msg = send_guest_welcome_email(
        guest_email=clean_email,
        guest_name=new_guest.name,
        password=raw_password,
        login_url=login_url,
        db=db
    )

    guests = db.query(User).filter(User.role == "guest").order_by(User.created_at.desc()).all()
    return templates.TemplateResponse(
        request=request,
        name="admin/guests.html",
        context={
            "user": user,
            "guests": guests,
            "new_credentials": {
                "email": clean_email,
                "password": raw_password,
                "name": new_guest.name,
                "login_url": login_url
            },
            "mail_status": {
                "success": mail_ok,
                "message": mail_msg
            },
            "error": None
        }
    )

@router.post("/guests/{guest_id}/delete")
async def delete_guest(
    guest_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(admin_only)
):
    guest = db.query(User).filter(User.id == guest_id, User.role == "guest").first()
    if guest:
        db.delete(guest)
        db.commit()
    return RedirectResponse(url="/admin/guests", status_code=status.HTTP_302_FOUND)


# --- Admin Movie Metadata Correction (TMDB Match & Manual Override) ---

def _resolve_movie_for_admin(movie_id: str, db: Session) -> Movie:
    movie = None
    if str(movie_id).isdigit():
        movie = db.query(Movie).filter(Movie.id == int(movie_id)).first()
    if not movie:
        movie = db.query(Movie).filter(Movie.gdrive_file_id == movie_id).first()
    if not movie:
        raise HTTPException(status_code=404, detail="Movie not found")
    return movie


def _validate_optional_url(raw_val: object, label: str) -> str:
    val = str(raw_val or "").strip()
    if not val:
        return ""
    lower = val.lower()
    if lower.startswith("http://") or lower.startswith("https://") or val.startswith("/"):
        return val
    raise HTTPException(
        status_code=400,
        detail=f"{label} must be a valid http://, https://, or / relative URL."
    )


def _collect_target_movies(movie: Movie, apply_to_versions: bool, db: Session) -> list[Movie]:
    if not apply_to_versions:
        return [movie]
    if movie.tmdb_id:
        matches = db.query(Movie).filter(Movie.tmdb_id == movie.tmdb_id).all()
    elif movie.title and movie.year:
        matches = db.query(Movie).filter(
            Movie.title.ilike(movie.title.strip()),
            Movie.year == movie.year
        ).all()
    elif movie.title:
        matches = db.query(Movie).filter(Movie.title.ilike(movie.title.strip())).all()
    else:
        matches = [movie]
    if all(m.id != movie.id for m in matches):
        matches.append(movie)
    return matches


@router.get("/api/movies/{movie_id}/tmdb-search")
async def admin_tmdb_search_movie(
    movie_id: str,
    q: str = Query(""),
    year: str = Query(""),
    db: Session = Depends(get_db),
    user: User = Depends(admin_only)
):
    movie = _resolve_movie_for_admin(movie_id, db)
    parsed = parse_filename(movie.file_name or "")
    search_title = q.strip() or parsed.get("title") or movie.title or ""

    search_year = None
    year_clean = (year or "").strip()
    if year_clean:
        if year_clean.isdigit() and 1888 <= int(year_clean) <= 2100:
            search_year = int(year_clean)
        else:
            raise HTTPException(status_code=400, detail="Year must be a valid 4-digit number.")

    api_key = get_active_tmdb_key(db)
    if not api_key:
        return JSONResponse({
            "success": True,
            "has_api_key": False,
            "query": search_title,
            "results": [],
            "message": "TMDB API key is not configured in SuperAdmin Settings. You can still use Manual Entry."
        })

    results = await search_movies_tmdb(search_title, search_year, api_key)
    return JSONResponse({
        "success": True,
        "has_api_key": True,
        "query": search_title,
        "results": results
    })


@router.get("/api/movies/{movie_id}/tmdb-preview")
async def admin_tmdb_preview_id(
    movie_id: str,
    tmdb_id: str = Query(...),
    db: Session = Depends(get_db),
    user: User = Depends(admin_only)
):
    movie = _resolve_movie_for_admin(movie_id, db)
    tid_str = (tmdb_id or "").strip()
    if not tid_str.isdigit() or int(tid_str) <= 0:
        raise HTTPException(status_code=400, detail="TMDB ID must be a positive integer.")

    api_key = get_active_tmdb_key(db)
    if not api_key:
        raise HTTPException(status_code=400, detail="TMDB API key is not configured in SuperAdmin Settings.")

    meta = await fetch_movie_metadata_by_tmdb_id(
        int(tid_str),
        api_key,
        fallback_title=movie.title,
        fallback_year=movie.year
    )
    if not meta:
        raise HTTPException(status_code=404, detail=f"TMDB movie ID {tid_str} was not found.")

    return JSONResponse({
        "success": True,
        "candidate": {
            "tmdb_id": meta["tmdb_id"],
            "title": meta["title"],
            "original_title": meta["original_title"],
            "year": meta["year"],
            "overview": meta["overview"],
            "poster_url": meta["poster_path"],
            "backdrop_url": meta["backdrop_path"],
            "rating": meta["rating"],
            "duration": meta["duration"],
            "genres": meta["genres"],
            "director": meta["director"],
            "cast": meta["cast"],
            "original_language": meta["original_language"]
        }
    })


@router.post("/api/movies/{movie_id}/tmdb-apply")
async def admin_tmdb_apply_movie(
    movie_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(admin_only)
):
    movie = _resolve_movie_for_admin(movie_id, db)
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON request body.")

    raw_tmdb_id = str(payload.get("tmdb_id", "")).strip()
    if not raw_tmdb_id.isdigit() or int(raw_tmdb_id) <= 0:
        raise HTTPException(status_code=400, detail="Please provide a valid positive TMDB Movie ID.")

    tid = int(raw_tmdb_id)
    apply_to_versions = bool(payload.get("apply_to_versions", False))

    api_key = get_active_tmdb_key(db)
    if not api_key:
        raise HTTPException(status_code=400, detail="TMDB API key is not configured in SuperAdmin Settings.")

    meta = await fetch_movie_metadata_by_tmdb_id(
        tid,
        api_key,
        fallback_title=movie.title,
        fallback_year=movie.year
    )
    if not meta:
        raise HTTPException(status_code=404, detail=f"TMDB movie ID {tid} was not found or TMDB API is unavailable.")

    targets = _collect_target_movies(movie, apply_to_versions, db)
    now = utc_now()
    for m in targets:
        m.tmdb_id = meta["tmdb_id"]
        m.title = meta["title"]
        m.original_title = meta["original_title"]
        m.year = meta["year"]
        m.release_date = meta.get("release_date", "")
        m.overview = meta["overview"]
        m.tagline = meta["tagline"]
        m.poster_path = meta["poster_path"]
        m.backdrop_path = meta["backdrop_path"]
        m.rating = meta["rating"]
        m.vote_count = meta["vote_count"]
        m.duration = meta["duration"]
        m.genres = meta["genres"]
        m.cast = meta["cast"]
        m.director = meta["director"]
        m.trailer_url = meta["trailer_url"]
        m.original_language = meta.get("original_language", "English")
        m.manual_override = False
        m.updated_at = now

    db.commit()
    return JSONResponse({
        "success": True,
        "updated_count": len(targets),
        "tmdb_id": movie.tmdb_id,
        "title": movie.title
    })


@router.post("/api/movies/{movie_id}/manual")
async def admin_manual_update_movie(
    movie_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(admin_only)
):
    movie = _resolve_movie_for_admin(movie_id, db)
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON request body.")

    title = str(payload.get("title") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="Movie title is required.")

    raw_year = str(payload.get("year") if payload.get("year") is not None else "").strip()
    year_val = None
    if raw_year:
        if raw_year.isdigit() and 1888 <= int(raw_year) <= 2100:
            year_val = int(raw_year)
        else:
            raise HTTPException(status_code=400, detail="Year must be a 4-digit year between 1888 and 2100.")

    poster_url = _validate_optional_url(payload.get("poster_path"), "Poster URL")
    if not poster_url:
        poster_url = "/static/img/poster-placeholder.png"

    backdrop_url = _validate_optional_url(payload.get("backdrop_path"), "Backdrop URL")
    trailer_url = _validate_optional_url(payload.get("trailer_url"), "Trailer URL") or None

    raw_duration = str(payload.get("duration") if payload.get("duration") is not None else "").strip()
    duration_val = 0
    if raw_duration:
        try:
            duration_val = max(0, int(float(raw_duration)))
        except ValueError:
            raise HTTPException(status_code=400, detail="Duration must be a valid number of minutes.")

    raw_rating = str(payload.get("rating") if payload.get("rating") is not None else "").strip()
    rating_val = 0.0
    if raw_rating:
        try:
            rating_val = round(min(10.0, max(0.0, float(raw_rating))), 1)
        except ValueError:
            raise HTTPException(status_code=400, detail="Rating must be a number between 0 and 10.")

    overview = str(payload.get("overview") or "").strip()
    tagline = str(payload.get("tagline") or "").strip()
    genres = str(payload.get("genres") or "").strip()
    director = str(payload.get("director") or "").strip()
    cast = str(payload.get("cast") or "").strip()
    original_language = str(payload.get("original_language") or "").strip() or "English"
    original_title = str(payload.get("original_title") or "").strip() or title
    clear_tmdb_id = bool(payload.get("clear_tmdb_id", True))
    apply_to_versions = bool(payload.get("apply_to_versions", False))

    targets = _collect_target_movies(movie, apply_to_versions, db)
    now = utc_now()
    for m in targets:
        if clear_tmdb_id:
            m.tmdb_id = None
        m.title = title
        m.original_title = original_title
        m.year = year_val
        if year_val and not (getattr(m, "release_date", "") or "").startswith(f"{year_val:04d}"):
            m.release_date = f"{year_val:04d}-01-01"
        elif not year_val:
            m.release_date = ""
        m.poster_path = poster_url
        m.backdrop_path = backdrop_url
        m.overview = overview
        m.tagline = tagline
        m.genres = genres
        m.director = director
        m.cast = cast
        m.original_language = original_language
        m.duration = duration_val
        m.rating = rating_val
        m.trailer_url = trailer_url
        m.manual_override = True
        m.updated_at = now

    db.commit()
    return JSONResponse({
        "success": True,
        "updated_count": len(targets),
        "title": movie.title
    })


@router.get("/api/movies/{movie_id}/tmdb-images")
async def admin_tmdb_movie_images(
    movie_id: str,
    tmdb_id: str = Query(""),
    db: Session = Depends(get_db),
    user: User = Depends(admin_only)
):
    movie = _resolve_movie_for_admin(movie_id, db)

    tid: Optional[int] = None
    tid_raw = (tmdb_id or "").strip()
    if tid_raw:
        if not tid_raw.isdigit() or int(tid_raw) <= 0:
            raise HTTPException(status_code=400, detail="TMDB ID must be a positive integer.")
        tid = int(tid_raw)
    elif movie.tmdb_id:
        tid = int(movie.tmdb_id)

    api_key = get_active_tmdb_key(db)
    if not tid:
        return JSONResponse({
            "success": True,
            "has_tmdb_id": False,
            "has_api_key": bool(api_key),
            "tmdb_id": None,
            "current_poster_path": movie.poster_path or "",
            "current_backdrop_path": movie.backdrop_path or "",
            "posters": [],
            "backdrops": [],
            "message": "No TMDB ID linked to this movie yet. Enter a TMDB Movie ID or pick a TMDB match first."
        })

    if not api_key:
        return JSONResponse({
            "success": True,
            "has_tmdb_id": True,
            "has_api_key": False,
            "tmdb_id": tid,
            "current_poster_path": movie.poster_path or "",
            "current_backdrop_path": movie.backdrop_path or "",
            "posters": [],
            "backdrops": [],
            "message": "TMDB API key is not configured in SuperAdmin Settings."
        })

    images = await fetch_movie_images(tid, api_key)
    return JSONResponse({
        "success": True,
        "has_tmdb_id": True,
        "has_api_key": True,
        "tmdb_id": tid,
        "current_poster_path": movie.poster_path or "",
        "current_backdrop_path": movie.backdrop_path or "",
        "posters": images.get("posters", []),
        "backdrops": images.get("backdrops", [])
    })


@router.post("/api/movies/{movie_id}/tmdb-artwork")
async def admin_tmdb_update_artwork(
    movie_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(admin_only)
):
    movie = _resolve_movie_for_admin(movie_id, db)
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON request body.")

    raw_poster = payload.get("poster_path")
    raw_backdrop = payload.get("backdrop_path")
    poster_url = _validate_optional_url(raw_poster, "Poster URL") if raw_poster is not None else ""
    backdrop_url = _validate_optional_url(raw_backdrop, "Backdrop URL") if raw_backdrop is not None else ""

    if not poster_url and not backdrop_url:
        raise HTTPException(status_code=400, detail="Select a main poster or a hero back poster to save.")

    raw_tmdb_id = str(payload.get("tmdb_id") if payload.get("tmdb_id") is not None else "").strip()
    new_tmdb_id: Optional[int] = None
    if raw_tmdb_id:
        if not raw_tmdb_id.isdigit() or int(raw_tmdb_id) <= 0:
            raise HTTPException(status_code=400, detail="TMDB ID must be a positive integer.")
        new_tmdb_id = int(raw_tmdb_id)

    apply_to_versions = bool(payload.get("apply_to_versions", False))
    targets = _collect_target_movies(movie, apply_to_versions, db)
    now = utc_now()
    for m in targets:
        if poster_url:
            m.poster_path = poster_url
        if backdrop_url:
            m.backdrop_path = backdrop_url
        if new_tmdb_id and not m.tmdb_id:
            m.tmdb_id = new_tmdb_id
        m.updated_at = now

    db.commit()
    return JSONResponse({
        "success": True,
        "updated_count": len(targets),
        "poster_path": movie.poster_path or "",
        "backdrop_path": movie.backdrop_path or "",
        "tmdb_id": movie.tmdb_id
    })
