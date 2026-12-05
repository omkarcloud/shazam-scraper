"""Worker-wide knobs. Per-recipe values on the recipe class override these."""
import os

BOX = os.environ.get("BOX", "")                      # "windows" | "ubuntu"; empty = all recipes (dev)
PORT = int(os.environ.get("BROWSER_WORKER_PORT", "6010"))
THREADS = int(os.environ.get("BROWSER_WORKER_THREADS", "16"))
# Request threads kept for /health, /status and /metrics: the calls that run a
# browser never take more than THREADS minus these, the rest is answered 503
# busy at once (server.browser_call). Without it every call of a burst held a
# thread for its whole wait and the box looked down (2026-10-26).
HEALTH_THREADS = max(1, min(8, THREADS // 4))

IDLE_SECONDS = 300          # token/fetch browser closes after this long unused
MAX_USES = 200              # recycle after this many requests
MAX_AGE_SECONDS = 1800      # recycle after this long alive
MAX_RSS_MB = 1500           # recycle when the browser tree passes this
MAX_BROWSERS_PER_RECIPE = 2
# Box cap = a floor that is always allowed plus a ceiling the box may use
# only while it has headroom (browser_worker/headroom.py measures it). With
# no burst configured the ceiling equals the floor: a fixed cap, as before
# 2026-11-03.
MAX_BROWSERS_PER_BOX = int(os.environ.get("BROWSER_WORKER_MAX_BROWSERS", "12"))       # floor
MAX_BROWSERS_BURST = max(MAX_BROWSERS_PER_BOX,
                         int(os.environ.get("BROWSER_WORKER_MAX_BROWSERS_BURST",
                                            str(MAX_BROWSERS_PER_BOX))))               # ceiling
# Slots under the ceiling that a burst (a site above its share) never takes, so a
# site under its share still finds one when every open browser is busy. Without it
# the guaranteed share was one only until the ceiling: 2026-11-30 temu-pages held 17
# browsers on a share of 2, and Home Depot (share 2) failed 34 of 34 calls in six
# hours - of the 21 in the pod's log, 20 "none of 2 browser slots free", 16 of them
# with "at the ceiling 32".
BURST_RESERVE = min(6, MAX_BROWSERS_BURST - MAX_BROWSERS_PER_BOX)
CPU_HEADROOM_PCT = float(os.environ.get("BROWSER_WORKER_CPU_HEADROOM_PCT", "65"))     # admit above the floor below this
CPU_SHRINK_PCT = float(os.environ.get("BROWSER_WORKER_CPU_SHRINK_PCT", "80"))         # reaper closes idle above the floor at/over this
MEMORY_RESERVE_MB = int(os.environ.get("BROWSER_WORKER_MEMORY_RESERVE_MB", "2048"))   # free memory kept for the OS + the worker
LAUNCH_CPU_PCT = 100.0 / (os.cpu_count() or 4)   # a launching/settling browser is assumed to cost one core
LAUNCH_SETTLE_SECONDS = 15                       # a browser counts as unmeasured load this long after its launch BEGAN
HOST_SAMPLE_INTERVAL = 1.0                       # seconds between host CPU/memory samples
HOST_SAMPLE_WINDOW = 10                          # samples averaged (~10 s of CPU)
HOST_SAMPLE_MAX_AGE = 5.0                        # an older sample means the sampler died: floor only
QUEUE_SECONDS = 20          # wait this long for a slot, then 503 busy
REAP_INTERVAL = 15
DRAIN_SECONDS = 30          # graceful restart: finish in-flight work up to this long

# Mint defaults (cookie_mint recipes override per site)
MINT_TIMEOUT = 60
MINT_POLL = 1.0
