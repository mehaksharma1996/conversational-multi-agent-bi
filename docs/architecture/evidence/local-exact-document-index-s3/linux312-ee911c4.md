# Linux standard matrix at ee911c4

The [GitHub Actions benchmark job](https://github.com/mehaksharma1996/conversational-multi-agent-bi/actions/runs/49198986660/job/151351747237)
completed in 7m03s. The job reports measurements without enforcing the thresholds.
All four P9 measurements and both 1,024-dimensional P13 measurements missed their limits.
P12 uses the measured P9 value, so its reported passes need rechecking if P9 changes.
P11 is a separate cache accounting test. This run does not establish S3 acceptance.

## Branch head ee911c4

Document index group (standard): python=3.12.16, platform=Linux-7.0.0-1020-azure-x86_64-with-glibc2.43, machine=x86_64, processor=unknown, logical_cpus=4, numpy=2.5.3, sqlite=3.46.1, sqlcipher=4.12.0 community, seed=20261213

| Check | Case | Value | Threshold | Verdict |
|---|---|---|---|---|
| P1 | sqlite/384/5000 | 0.35 | p95 <= 3.0 | pass |
| P2 | sqlite/384/5000 | 0.348 | p95 <= 5 | pass |
| P3 | sqlite/384/5000 | 0.48 | p95 <= 5 and <= Chroma S0 10.8 | pass |
| P4 | sqlite/384/5000 | 10.392 | p95 <= Chroma S0 36.9 | pass |
| P5 | sqlite/384/5000 | 88.015 | p95 <= 500 | pass |
| P6 | sqlite/384/5000 | 321.111 | p95 <= 3000 (gated keyed 1,024-d) | pass |
| P7 | sqlite/384/5000 | 189.334 / 3.211 | reset <= 2000; expiry <= 1000 | pass |
| P8 | sqlite/384/5000 | 2.994 ms; 2862.8 q/s | 0 errors; p95 <= 25; >= 266 q/s | pass |
| P9 | sqlite/384/5000 | 353.5 | <= Chroma S0 82.8 MB | MISS |
| P10 | sqlite/384/5000 | 88.015 | max(P4, P5) p95 <= 2000 | pass |
| P13 | sqlite/384/5000 | 12.211 ms; 0 errors; 0 mixed | 0 errors; 0 mixed; other-index p95 <= 25 | pass |
| P1 | sqlite-keyed/384/5000 | 0.463 | p95 <= 3.0 | pass |
| P2 | sqlite-keyed/384/5000 | 0.456 | p95 <= 5 | pass |
| P3 | sqlite-keyed/384/5000 | 0.61 | p95 <= 5 and <= Chroma S0 10.8 | pass |
| P4 | sqlite-keyed/384/5000 | 10.68 | p95 <= Chroma S0 36.9 | pass |
| P5 | sqlite-keyed/384/5000 | 205.35 | p95 <= 1000 | pass |
| P6 | sqlite-keyed/384/5000 | 531.745 | p95 <= 3000 (gated keyed 1,024-d) | pass |
| P7 | sqlite-keyed/384/5000 | 283.003 / 3.404 | reset <= 2000; expiry <= 1000 | pass |
| P8 | sqlite-keyed/384/5000 | 3.251 ms; 2678.5 q/s | 0 errors; p95 <= 25; >= 266 q/s | pass |
| P9 | sqlite-keyed/384/5000 | 353.4 | <= Chroma S0 82.8 MB | MISS |
| P10 | sqlite-keyed/384/5000 | 205.35 | max(P4, P5) p95 <= 2000 | pass |
| P13 | sqlite-keyed/384/5000 | 13.416 ms; 0 errors; 0 mixed | 0 errors; 0 mixed; other-index p95 <= 25 | pass |
| P12 | sqlite/384/1 indexes | 337.0 | <= ceiling 256 + P9 353.5 MB | pass |
| P12 | sqlite/384/8 indexes | 354.3 | <= ceiling 256 + P9 353.5 MB | pass |
| P12 | sqlite/384/32 indexes | 354.5 | <= ceiling 256 + P9 353.5 MB | pass |
| P1 | sqlite/1024/5000 | 0.635 | p95 <= 5.0 | pass |
| P2 | sqlite/1024/5000 | 0.61 | p95 <= 5 | pass |
| P3 | sqlite/1024/5000 | 1.553 | p95 <= 5 and <= Chroma S0 14.7 | pass |
| P4 | sqlite/1024/5000 | 12.542 | p95 <= Chroma S0 43.4 | pass |
| P5 | sqlite/1024/5000 | 118.571 | p95 <= 500 | pass |
| P6 | sqlite/1024/5000 | 491.609 | p95 <= 3000 (gated keyed 1,024-d) | pass |
| P7 | sqlite/1024/5000 | 242.73 / 4.202 | reset <= 2000; expiry <= 1000 | pass |
| P8 | sqlite/1024/5000 | 4.3 ms; 2253.5 q/s | 0 errors; p95 <= 25; >= 266 q/s | pass |
| P9 | sqlite/1024/5000 | 455.7 | <= Chroma S0 104.7 MB | MISS |
| P10 | sqlite/1024/5000 | 118.571 | max(P4, P5) p95 <= 2000 | pass |
| P13 | sqlite/1024/5000 | 38.441 ms; 0 errors; 0 mixed | 0 errors; 0 mixed; other-index p95 <= 25 | MISS |
| P1 | sqlite-keyed/1024/5000 | 0.73 | p95 <= 5.0 | pass |
| P2 | sqlite-keyed/1024/5000 | 0.845 | p95 <= 5 | pass |
| P3 | sqlite-keyed/1024/5000 | 1.806 | p95 <= 5 and <= Chroma S0 14.7 | pass |
| P4 | sqlite-keyed/1024/5000 | 13.866 | p95 <= Chroma S0 43.4 | pass |
| P5 | sqlite-keyed/1024/5000 | 286.731 | p95 <= 1000 | pass |
| P6 | sqlite-keyed/1024/5000 | 772.635 | p95 <= 3000 (gated keyed 1,024-d) | pass |
| P7 | sqlite-keyed/1024/5000 | 388.598 / 4.522 | reset <= 2000; expiry <= 1000 | pass |
| P8 | sqlite-keyed/1024/5000 | 5.003 ms; 1997.1 q/s | 0 errors; p95 <= 25; >= 266 q/s | pass |
| P9 | sqlite-keyed/1024/5000 | 455.8 | <= Chroma S0 104.7 MB | MISS |
| P10 | sqlite-keyed/1024/5000 | 286.731 | max(P4, P5) p95 <= 2000 | pass |
| P13 | sqlite-keyed/1024/5000 | 46.208 ms; 0 errors; 0 mixed | 0 errors; 0 mixed; other-index p95 <= 25 | MISS |
| P12 | sqlite/1024/1 indexes | 434.0 | <= ceiling 256 + P9 455.7 MB | pass |
| P12 | sqlite/1024/8 indexes | 456.9 | <= ceiling 256 + P9 455.7 MB | pass |
| P12 | sqlite/1024/32 indexes | 456.7 | <= ceiling 256 + P9 455.7 MB | pass |

## Pull request integration run b10107f

The [second benchmark job](https://github.com/mehaksharma1996/conversational-multi-agent-bi/actions/runs/49198992920/job/151351767999)
ran on a different Linux host. All four P13 cases passed here. P9 missed in all
four cases again. The differing hosts prevent attribution to the revision alone.

Document index group (standard): python=3.12.16, platform=Linux-7.0.0-1018-aws-x86_64-with-glibc2.43, machine=x86_64, processor=unknown, logical_cpus=4, numpy=2.5.3, sqlite=3.46.1, sqlcipher=4.12.0 community, seed=20261213

| Check | Case | Value | Threshold | Verdict |
|---|---|---|---|---|
| P1 | sqlite/384/5000 | 0.497 | p95 <= 3.0 | pass |
| P2 | sqlite/384/5000 | 0.509 | p95 <= 5 | pass |
| P3 | sqlite/384/5000 | 0.616 | p95 <= 5 and <= Chroma S0 10.8 | pass |
| P4 | sqlite/384/5000 | 6.823 | p95 <= Chroma S0 36.9 | pass |
| P5 | sqlite/384/5000 | 75.604 | p95 <= 500 | pass |
| P6 | sqlite/384/5000 | 144.117 | p95 <= 3000 (gated keyed 1,024-d) | pass |
| P7 | sqlite/384/5000 | 36.915 / 1.609 | reset <= 2000; expiry <= 1000 | pass |
| P8 | sqlite/384/5000 | 3.477 ms; 2810.8 q/s | 0 errors; p95 <= 25; >= 266 q/s | pass |
| P9 | sqlite/384/5000 | 348.4 | <= Chroma S0 82.8 MB | MISS |
| P10 | sqlite/384/5000 | 75.604 | max(P4, P5) p95 <= 2000 | pass |
| P13 | sqlite/384/5000 | 9.078 ms; 0 errors; 0 mixed | 0 errors; 0 mixed; other-index p95 <= 25 | pass |
| P1 | sqlite-keyed/384/5000 | 0.621 | p95 <= 3.0 | pass |
| P2 | sqlite-keyed/384/5000 | 0.64 | p95 <= 5 | pass |
| P3 | sqlite-keyed/384/5000 | 0.741 | p95 <= 5 and <= Chroma S0 10.8 | pass |
| P4 | sqlite-keyed/384/5000 | 6.922 | p95 <= Chroma S0 36.9 | pass |
| P5 | sqlite-keyed/384/5000 | 199.026 | p95 <= 1000 | pass |
| P6 | sqlite-keyed/384/5000 | 330.764 | p95 <= 3000 (gated keyed 1,024-d) | pass |
| P7 | sqlite-keyed/384/5000 | 128.211 / 1.682 | reset <= 2000; expiry <= 1000 | pass |
| P8 | sqlite-keyed/384/5000 | 3.761 ms; 2599.8 q/s | 0 errors; p95 <= 25; >= 266 q/s | pass |
| P9 | sqlite-keyed/384/5000 | 348.5 | <= Chroma S0 82.8 MB | MISS |
| P10 | sqlite-keyed/384/5000 | 199.026 | max(P4, P5) p95 <= 2000 | pass |
| P13 | sqlite-keyed/384/5000 | 9.932 ms; 0 errors; 0 mixed | 0 errors; 0 mixed; other-index p95 <= 25 | pass |
| P12 | sqlite/384/1 indexes | 332.0 | <= ceiling 256 + P9 348.4 MB | pass |
| P12 | sqlite/384/8 indexes | 349.3 | <= ceiling 256 + P9 348.4 MB | pass |
| P12 | sqlite/384/32 indexes | 349.5 | <= ceiling 256 + P9 348.4 MB | pass |
| P1 | sqlite/1024/5000 | 0.938 | p95 <= 5.0 | pass |
| P2 | sqlite/1024/5000 | 0.951 | p95 <= 5 | pass |
| P3 | sqlite/1024/5000 | 1.891 | p95 <= 5 and <= Chroma S0 14.7 | pass |
| P4 | sqlite/1024/5000 | 7.702 | p95 <= Chroma S0 43.4 | pass |
| P5 | sqlite/1024/5000 | 108.55 | p95 <= 500 | pass |
| P6 | sqlite/1024/5000 | 229.812 | p95 <= 3000 (gated keyed 1,024-d) | pass |
| P7 | sqlite/1024/5000 | 45.804 / 2.324 | reset <= 2000; expiry <= 1000 | pass |
| P8 | sqlite/1024/5000 | 5.571 ms; 1985.6 q/s | 0 errors; p95 <= 25; >= 266 q/s | pass |
| P9 | sqlite/1024/5000 | 447.1 | <= Chroma S0 104.7 MB | MISS |
| P10 | sqlite/1024/5000 | 108.55 | max(P4, P5) p95 <= 2000 | pass |
| P13 | sqlite/1024/5000 | 17.975 ms; 0 errors; 0 mixed | 0 errors; 0 mixed; other-index p95 <= 25 | pass |
| P1 | sqlite-keyed/1024/5000 | 1.07 | p95 <= 5.0 | pass |
| P2 | sqlite-keyed/1024/5000 | 1.08 | p95 <= 5 | pass |
| P3 | sqlite-keyed/1024/5000 | 2.033 | p95 <= 5 and <= Chroma S0 14.7 | pass |
| P4 | sqlite-keyed/1024/5000 | 8.116 | p95 <= Chroma S0 43.4 | pass |
| P5 | sqlite-keyed/1024/5000 | 273.727 | p95 <= 1000 | pass |
| P6 | sqlite-keyed/1024/5000 | 488.123 | p95 <= 3000 (gated keyed 1,024-d) | pass |
| P7 | sqlite-keyed/1024/5000 | 170.11 / 2.161 | reset <= 2000; expiry <= 1000 | pass |
| P8 | sqlite-keyed/1024/5000 | 6.33 ms; 1846.6 q/s | 0 errors; p95 <= 25; >= 266 q/s | pass |
| P9 | sqlite-keyed/1024/5000 | 447.2 | <= Chroma S0 104.7 MB | MISS |
| P10 | sqlite-keyed/1024/5000 | 273.727 | max(P4, P5) p95 <= 2000 | pass |
| P13 | sqlite-keyed/1024/5000 | 24.031 ms; 0 errors; 0 mixed | 0 errors; 0 mixed; other-index p95 <= 25 | pass |
| P12 | sqlite/1024/1 indexes | 425.2 | <= ceiling 256 + P9 447.1 MB | pass |
| P12 | sqlite/1024/8 indexes | 448.1 | <= ceiling 256 + P9 447.1 MB | pass |
| P12 | sqlite/1024/32 indexes | 448.3 | <= ceiling 256 + P9 447.1 MB | pass |
