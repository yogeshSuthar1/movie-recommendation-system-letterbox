# File Path: backend/services/recommender.py
import os
import joblib
import threading
import pandas as pd
from sqlalchemy import text, bindparam

from backend.database import engine

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
MODELS_DIR = os.path.join(BASE_DIR, "models")

movies = None
movie_index = None
movie_id_to_idx = None
tfidf_matrix = None
knn = None
models_available = True

model_lock = threading.Lock()


def load_recommender_models():
    global movies, movie_index, movie_id_to_idx, tfidf_matrix, knn, models_available

    if not models_available:
        return False

    if movies is None:
        with model_lock:
            if movies is None:
                try:
                    required_files = [
                        "movies.pkl",
                        "movie_index.pkl",
                        "tfidf_matrix.pkl",
                        "recommendation_model.pkl"
                    ]
                    for fname in required_files:
                        if not os.path.exists(os.path.join(MODELS_DIR, fname)):
                            print(f"ℹ️ Local ML file missing ({fname}). Using TiDB precomputed ML recommendations.")
                            models_available = False
                            return False

                    print("⏳ Loading Local ML Recommendation Models...")
                    movies = joblib.load(os.path.join(MODELS_DIR, "movies.pkl"))
                    movie_index = joblib.load(os.path.join(MODELS_DIR, "movie_index.pkl"))
                    tfidf_matrix = joblib.load(os.path.join(MODELS_DIR, "tfidf_matrix.pkl"))
                    knn = joblib.load(os.path.join(MODELS_DIR, "recommendation_model.pkl"))

                    if isinstance(movies, pd.DataFrame) and "movie_id" in movies.columns:
                        movie_id_to_idx = {
                            int(mid): pos for pos, mid in enumerate(movies["movie_id"].tolist())
                        }
                    else:
                        movie_id_to_idx = {}

                    print("✅ Local ML Recommendation Models Loaded!")
                except Exception as e:
                    print(f"⚠️ Failed to load local ML models ({e}). Using TiDB precomputed ML table.")
                    models_available = False
                    return False
    return True


def _recommend_from_tidb_ml(movie_name, start=0, limit=20, movie_id=None):
    """Fetch precomputed TF-IDF + KNN ML recommendations from compact TiDB table."""
    try:
        with engine.connect() as conn:
            target_id = int(movie_id) if movie_id is not None else None

            if target_id is None and movie_name:
                row = conn.execute(
                    text("""
                        SELECT movie_id
                        FROM movies
                        WHERE LOWER(title) = :clean_name
                        ORDER BY avg_rating DESC
                        LIMIT 1
                    """),
                    {"clean_name": movie_name.lower().strip()}
                ).first()
                if row:
                    target_id = int(row[0])

            if target_id is None:
                return None

            rec_row = conn.execute(
                text("SELECT recs FROM movie_ml_recs WHERE movie_id = :mid"),
                {"mid": target_id}
            ).first()

            if not rec_row or not rec_row[0]:
                return None

            parsed = []
            for item in rec_row[0].split(","):
                if ":" in item:
                    mid_str, sim_str = item.split(":", 1)
                    parsed.append((int(mid_str), float(sim_str)))

            page_pairs = parsed[start : start + limit]
            if not page_pairs:
                return None

            page_ids = [mid for mid, _ in page_pairs]
            sim_map = {mid: sim for mid, sim in page_pairs}

            details_query = text("""
                SELECT
                    m.movie_id,
                    m.title,
                    COALESCE(m.release_year, 0) AS release_year,
                    COALESCE(m.avg_rating, 0) AS avg_rating,
                    COALESCE(GROUP_CONCAT(DISTINCT g.genre_name SEPARATOR ' | '), '') AS genres,
                    COALESCE(m.poster_url, '') AS poster_url
                FROM movies m
                LEFT JOIN movie_genres mg ON mg.movie_id = m.movie_id
                LEFT JOIN genres g ON g.genre_id = mg.genre_id
                WHERE m.movie_id IN :mids
                GROUP BY
                    m.movie_id,
                    m.title,
                    m.release_year,
                    m.avg_rating,
                    m.poster_url
            """).bindparams(bindparam("mids", expanding=True))

            rows = conn.execute(details_query, {"mids": page_ids}).mappings().all()
            row_map = {int(r["movie_id"]): dict(r) for r in rows}

            ordered_results = []
            for mid in page_ids:
                if mid in row_map:
                    entry = row_map[mid]
                    entry["similarity"] = sim_map[mid]
                    ordered_results.append(entry)

            if not ordered_results:
                return None

            return pd.DataFrame(ordered_results)[
                [
                    "movie_id",
                    "title",
                    "release_year",
                    "avg_rating",
                    "genres",
                    "similarity",
                    "poster_url",
                ]
            ].fillna(0)
    except Exception as e:
        print(f"⚠️ TiDB ML Recommendation Error: {e}")
        return None


def recommend(movie_name, start=0, limit=20, movie_id=None):
    global movies, movie_index, movie_id_to_idx, tfidf_matrix, knn

    if not load_recommender_models():
        return _recommend_from_tidb_ml(movie_name, start=start, limit=limit, movie_id=movie_id)

    idx = None

    if movie_id is not None and movie_id_to_idx:
        idx = movie_id_to_idx.get(int(movie_id))

    if idx is None:
        if not movie_name:
            return None
        clean_name = movie_name.lower().strip()
        if clean_name not in movie_index:
            return None
        idx = movie_index[clean_name]
        if isinstance(idx, pd.Series):
            idx = int(idx.iloc[0])

    distances, indices = knn.kneighbors(
        tfidf_matrix[idx],
        n_neighbors=start + limit + 1
    )

    indices = indices[0][1:]
    distances = distances[0][1:]

    recommendations = movies.iloc[indices].copy()
    recommendations["similarity"] = 1 - distances

    return recommendations.iloc[start:start + limit][
        [
            "movie_id",
            "title",
            "release_year",
            "avg_rating",
            "genres",
            "similarity",
            "poster_url"
        ]
    ].fillna(0)