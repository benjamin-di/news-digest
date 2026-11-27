"""Editorial constants and portable pipeline options."""

from dataclasses import dataclass

SEARCH_LIMIT = 100  # fills the federated batch; ~limit/8 slots/provider
DATE_FLOOR_DAYS = 7  # local floor; also the outage-recovery window
DEDUP_WINDOW_DAYS = 30  # must exceed the floor; sized for undated recycling
REGISTRY_WINDOW_DAYS = 14  # story-repeat lookback over archive `stories:`
REGISTRY_MAX_PER_ISSUER = 25  # newest-first gist cap fed to triage
CLUSTER_GET_ATTEMPTS = 3  # max member-fallback gets per story cluster
TRIAGE_CHUNK = 40
SYNTH_CHUNK = 8
SCORE_THRESHOLD = 3
RETRIEVAL_DEADLINE_SECONDS = 1200
SEARCH_TIMEOUT_SECONDS = 120.0
GET_TIMEOUT_SECONDS = 300.0
STATUS_TIMEOUT_SECONDS = 30.0
BODY_CHARS_PER_ARTICLE = 8000  # synth prompt budget per article
# Providers whose retrieval needs a paid session; preflighted per fire.
SESSION_PROVIDERS = ("ft", "wsj", "bloomberg", "economist")


@dataclass(frozen=True)
class PipelineOptions:
    max_articles_per_fire: int = 20
    search_concurrency: int = 2
    timeout_synth_seconds: int = 300

    def __post_init__(self):
        if min(self.max_articles_per_fire, self.search_concurrency, self.timeout_synth_seconds) < 1:
            raise ValueError("pipeline limits must be positive")
