"""Which season a dated record belongs to: see gemini.workers.season_dates.

The code lives under gemini/workers because cluster workers mount only that
folder over their image (hpc/remote/worker.sbatch); a module beside it here
would be missing there.
"""

from gemini.workers.season_dates import season_for_date, season_span  # noqa: F401
