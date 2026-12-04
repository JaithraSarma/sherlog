# Eval summary: sherlog arm

1 run(s) per scenario. Capability metrics cover scored runs only; framework errors are counted, not scored. 95% CI: percentile bootstrap, 10000 resamples, seed 7. Replayed tool fixtures check plumbing, not capability (ADR 0010).

| scenario | arm | scored/expected | mean overall [95% CI] | accuracy | near-miss | evidence P/R | tool calls | tokens | wildcard/misses | flags |
|---|---|---|---|---|---|---|---|---|---|---|
| bad-configmap-checkout | sherlog | 1/1 | 1.00 [n<2] | 1.00 | 0.00 | 1.00/0.50 | 13.0 | 20969 | 0/9 | synthetic, fixtures stale? |
| bad-image-tag-frontend | sherlog | 1/1 | 1.00 [n<2] | 1.00 | 0.00 | 1.00/1.00 | 12.0 | 20840 | 0/8 | synthetic, fixtures stale? |
| oomkill-cartservice | sherlog | 1/1 | 1.00 [n<2] | 1.00 | 0.00 | 1.00/0.50 | 13.0 | 21089 | 0/9 | synthetic, fixtures stale? |
| upstream-redis-down | sherlog | 1/1 | 1.00 [n<2] | 1.00 | 0.00 | 1.00/1.00 | 14.0 | 20571 | 0/10 | synthetic, fixtures stale? |
