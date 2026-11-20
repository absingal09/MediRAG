# scripts/test_hnsw.py
import time

from app.search import vector_search, filtered_vector_search  # change app.search to your file's module name

QUERY = "first line treatment for uncomplicated malaria"  # use something your guidelines cover

for fn in (vector_search, filtered_vector_search):
    start = time.perf_counter()
    results = fn(QUERY, k=20)
    ms = (time.perf_counter() - start) * 1000

    print(f"{fn.__name__}: {len(results)} results in {ms:.0f} ms")
    for r in results[:3]:
        print(f"  {r['doc_name']} p{r['page_no']} score={r['score']:.3f}")