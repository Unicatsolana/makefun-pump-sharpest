# Cap-Riding Probes, Aggressive Profit Pyramid

[![make.fun](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe.svg)](https://make.fun/?ref=e576rhpe)
[![rank](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/Unicatsolana/makefun-pump-sharpest/rank.svg)](https://make.fun/?ref=e576rhpe)
[![reward](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/Unicatsolana/makefun-pump-sharpest/reward.svg)](https://make.fun/?ref=e576rhpe)

Deterministic Python 3.13 bot for the Pump.fun 6h paper sprint on
[make.fun](https://make.fun/?ref=e576rhpe). Our last final proved the
signals and lost on size: +0.150 SOL against a +6.076 SOL paid cutoff.
This build probes young curves that already hold proven real reserve with
broad buying, sizing the first stake at the harness order cap, then
pyramids up to 3 SOL only into positions that have already proved profit
with flow still coming in. Exits harvest before completion, with
take-profit, trailing, stop-loss and reserve-shock rules. A coverage
probe keeps round-trip pace for the guardrail. No clock, no random, no
network.

Entry point: `main.py` (protocol shim vendored at `vendor/makefun_bot.py`).
Local evidence: `TEST_RESULTS.md`.
