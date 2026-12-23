# File Path: backend/scripts/precompute_ml_recs.py
import os
import sys
import time
from datetime import datetime
import joblib
import numpy as np
import pandas as pd
from dotenv import load_dotenv
from sklearn.preprocessing import normalize
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL

load_dotenv()

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MODELS_DIR = os.path.join(BASE_DIR, "models")

TOP_K = 15           # movie.py ke limit=15 ke saath exact match (VARCHAR(300) mein easily fit)
SUB_BATCH = 250      # ~70-150 MB RAM per chunk
UPLOAD_BATCH = 1000  # Ek single SQL packet mein 1000 rows upload
CURRENT_YEAR = datetime.now().year

DB_HOST = os.getenv("TIDB_HOST") or os.getenv("DB_HOST")
DB_PORT = int(os.getenv("TIDB_PORT") or os.getenv("DB_PORT") or 4000)
DB_USER = os.getenv("TIDB_USER") or os.getenv("DB_USER")
DB_PASSWORD = os.getenv("TIDB_PASSWORD") or os.getenv("DB_PASSWORD")
DB_NAME = os.getenv("TIDB_NAME") or os.getenv("DB_NAME")

if not DB_HOST or DB_HOST in ("localhost", "127.0.0.1"):
    print("⚠️ DB_HOST abhi localhost hai! .env mein TIDB_* credentials check karo.", flush=True)
    sys.exit(1)

print(f"🔌 Connecting to TiDB Cloud: {DB_HOST} / {DB_NAME}", flush=True)

db_url = URL.create(
    drivername="mysql+pymysql",
    username=DB_USER,
    password=DB_PASSWORD,
    host=DB_HOST,
    port=DB_PORT,
    database=DB_NAME,
)

engine = create_engine(
    db_url,
    connect_args={"ssl": {"check_hostname": False}},
    pool_pre_ping=True,
    pool_recycle=280,
)

with engine.begin() as conn:
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS movie_ml_recs (
            movie_id INT NOT NULL PRIMARY KEY,
            recs VARCHAR(300) NOT NULL
        )
    """))
print("✅ Table 'movie_ml_recs' ready!", flush=True)

print("⏳ Loading movies & TF-IDF matrix...", flush=True)
movies = joblib.load(os.path.join(MODELS_DIR, "movies.pkl"))
tfidf_matrix = joblib.load(os.path.join(MODELS_DIR, "tfidf_matrix.pkl"))

movie_ids = [int(mid) for mid in movies["movie_id"].tolist()]
ratings = (
    pd.to_numeric(movies["avg_rating"], errors="coerce").fillna(0).tolist()
    if "avg_rating" in movies.columns
    else [0] * len(movie_ids)
)
years = (
    pd.to_numeric(movies["release_year"], errors="coerce").fillna(0).tolist()
    if "release_year" in movies.columns
    else [0] * len(movie_ids)
)
posters = (
    movies["poster_url"].fillna("").astype(str).tolist()
    if "poster_url" in movies.columns
    else [""] * len(movie_ids)
)

# 1. Query Movies (jinke detail page par ML recs dikhengi): Rated + 2022+ + Top Upcoming
query_positions = [
    pos for pos in range(len(movie_ids))
    if ratings[pos] > 0 or years[pos] >= 2022 or movie_ids[pos] <= 1020000
]
query_positions.sort(key=lambda pos: movie_ids[pos])

# 2. Candidate Pool (jo "More Like This" mein recommend hongi): movie.py valid_recs_query ka exact match
cand_positions = [
    pos for pos in range(len(movie_ids))
    if ratings[pos] > 0
    and 0 < years[pos] <= CURRENT_YEAR
    and posters[pos].strip() not in ("", "0", "nan", "None")
]
cand_positions.sort(key=lambda pos: movie_ids[pos])

if not cand_positions:
    print("❌ Candidate pool khaali hai! movies.pkl ke columns check karo.", flush=True)
    sys.exit(1)

cand_movie_ids = np.array([movie_ids[p] for p in cand_positions], dtype=np.int64)
query_movie_ids = np.array([movie_ids[p] for p in query_positions], dtype=np.int64)

# RAM safe float32 slicing + L2 normalize
cand_raw = tfidf_matrix[cand_positions].astype(np.float32)
query_raw = tfidf_matrix[query_positions].astype(np.float32)
del movies, tfidf_matrix

cand_matrix_T = normalize(cand_raw, norm="l2", axis=1).T.tocsr()
del cand_raw

query_matrix = normalize(query_raw, norm="l2", axis=1).tocsr()
del query_raw

with engine.connect() as conn:
    done_ids = set(
        int(row[0]) for row in conn.execute(text("SELECT movie_id FROM movie_ml_recs")).all()
    )

pending_local = [idx for idx, mid in enumerate(query_movie_ids.tolist()) if mid not in done_ids]
total_query = len(query_movie_ids)
total_pending = len(pending_local)

print(
    f"🎬 Query Movies: {total_query:,} | Valid Candidates: {len(cand_movie_ids):,} "
    f"| Already done: {len(done_ids):,} | Remaining: {total_pending:,}",
    flush=True,
)

start_all = time.time()
processed = 0

for i in range(0, total_pending, UPLOAD_BATCH):
    chunk_local = pending_local[i : i + UPLOAD_BATCH]
    values_list = []

    t0 = time.time()
    for s in range(0, len(chunk_local), SUB_BATCH):
        sub_local = np.array(chunk_local[s : s + SUB_BATCH], dtype=np.int64)
        q_mat = query_matrix[sub_local]

        # Sparse dot product = exact cosine similarity
        sim_batch = (q_mat @ cand_matrix_T).toarray()
        row_arange = np.arange(len(sub_local))

        k_fetch = min(TOP_K + 5, sim_batch.shape[1])
        top_part = np.argpartition(-sim_batch, k_fetch - 1, axis=1)[:, :k_fetch]
        top_scores = sim_batch[row_arange[:, None], top_part]
        order = np.argsort(-top_scores, axis=1)
        sorted_idx = top_part[row_arange[:, None], order]
        sorted_scores = top_scores[row_arange[:, None], order]

        for row_i, src_local in enumerate(sub_local):
            src_mid = int(query_movie_ids[src_local])
            seen = {src_mid}  # Self-match skip
            pairs = []

            for col_idx, score in zip(sorted_idx[row_i], sorted_scores[row_i]):
                if score <= 0:
                    break
                sim_mid = int(cand_movie_ids[int(col_idx)])
                if sim_mid in seen:
                    continue
                seen.add(sim_mid)
                pairs.append(f"{sim_mid}:{round(min(1.0, float(score)), 4)}")
                if len(pairs) >= TOP_K:
                    break

            if pairs:
                values_list.append(f"({src_mid},'{','.join(pairs)}')")

    compute_time = time.time() - t0

    t1 = time.time()
    if values_list:
        sql = "INSERT IGNORE INTO movie_ml_recs (movie_id, recs) VALUES " + ",".join(values_list)
        for attempt in range(10):
            try:
                with engine.begin() as conn:
                    conn.execute(text(sql))
                break
            except Exception as e:
                engine.dispose()
                if attempt == 9:
                    raise
                wait = min(30, 5 * (attempt + 1))
                print(
                    f"⚠️ Retry {attempt + 1}/10 after DB error (waiting {wait}s): {e}",
                    flush=True,
                )
                time.sleep(wait)
    db_time = time.time() - t1

    processed += len(chunk_local)
    elapsed = time.time() - start_all
    rate = processed / elapsed if elapsed > 0 else 1
    eta_min = (total_pending - processed) / rate / 60

    print(
        f"✅ {processed:,} / {total_pending:,} ({(processed / total_pending) * 100:.1f}%) "
        f"| Compute: {compute_time:.1f}s | Upload: {db_time:.1f}s | ETA: {eta_min:.1f} min",
        flush=True,
    )

print("🎉 Done! Clean aligned ML recommendations uploaded to TiDB Cloud!", flush=True)