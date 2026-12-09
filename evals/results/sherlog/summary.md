# Eval summary: sherlog arm

2 run(s) per scenario. Capability metrics cover scored runs only; framework errors are counted, not scored. 95% CI: percentile bootstrap, 10000 resamples, seed 7. Replayed tool fixtures check plumbing, not capability (ADR 0010).

| scenario | arm | scored/expected | mean overall [95% CI] | accuracy | near-miss | evidence P/R | tool calls | tokens (cached) | wildcard/misses | flags |
|---|---|---|---|---|---|---|---|---|---|---|
| bad-configmap-checkout | sherlog | 2/2 | 1.00 [1.00, 1.00] | 1.00 | 0.00 | 1.00/0.75 | 4.5 | 10754 (1024) | 0/0 | synthetic |
| bad-image-tag-frontend | sherlog | 2/2 | 1.00 [1.00, 1.00] | 1.00 | 0.00 | 1.00/1.00 | 4.0 | 7770 (2048) | 0/0 | synthetic |
| oomkill-cartservice | sherlog | 2/2 | 1.00 [1.00, 1.00] | 1.00 | 0.00 | 0.88/1.00 | 5.0 | 11755 (2560) | 0/0 | synthetic |
| upstream-redis-down | sherlog | 2/2 | 0.62 [0.55, 0.70] | 0.00 | 0.00 | 0.12/0.50 | 7.0 | 13826 (3072) | 0/2 | synthetic, fixtures stale? |
