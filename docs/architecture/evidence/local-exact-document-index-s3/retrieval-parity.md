# R7 and R8 retrieval parity

At b37c57f on Windows 11 with Python 3.14.3, both offline runs passed all 85 cases,
including all six retrieval cases. The commands were `python -m scripts.run_evaluations`
with `--index-backend chroma` and `--index-backend sqlite`. Neither command requested
a baseline update. The five scored cases had identical precision. The sixth tested
refusal and contributed no precision value on either backend.

| Metric | Chroma | SQLite |
|---|---:|---:|
| Recall at k | 1.0 | 1.0 |
| MRR | 0.8 | 0.8 |
| Reranked recall at k | 1.0 | 1.0 |
| Reranked MRR | 0.9 | 0.9 |
| Precision at k | 0.6 | 0.6 |

| Case | Chroma precision at k | SQLite precision at k |
|---|---:|---:|
| retrieval-exact-code-missed-by-dense | 1/3 | 1/3 |
| retrieval-rare-word-missed-by-dense | 1/3 | 1/3 |
| retrieval-simple-exact-term-still-found | 1/3 | 1/3 |
| retrieval-common-topic-unchanged | 1 | 1 |
| retrieval-off-topic-still-refused | Refused | Refused |
| retrieval-existing-policy-exact-term | 1 | 1 |
