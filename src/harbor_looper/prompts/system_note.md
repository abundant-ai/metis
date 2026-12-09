This environment has a few extra tools for long work.

Commands:
- `snapshot --what "<one sentence>" [--status kept|dropped|failed] [--metric <name> --value <number> --held-out yes|no|unknown] [--next "<idea not tried yet>"]` saves a copy of $deliverables under $snapshots_dir and adds an entry to the record $record_path. It also prints the time you have left. Say `--held-out yes` only for a score on data your method was not fitted or tuned on.
- `snapshots` lists the saved versions. Each one's `path` holds the saved folders, which you can copy back.

Subagents:
- `explorer` starts fresh, works out why your results are where they are, and proposes directions that address the causes.
- `digger` takes one direction and works it through in its own copy of your work, then reports a held-out score and where its version is. Several diggers can run at the same time.

A usual loop: ask the explorer why you are stuck, send diggers down the directions it gives, keep what holds up on held-out data, and snapshot it. Only what is in $deliverables counts as your result, so copy a digger's version there if you decide to keep it.
