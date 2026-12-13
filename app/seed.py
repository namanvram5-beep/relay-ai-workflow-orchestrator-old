"""Load the provided seed workflows as Published (idempotent; never overwrites edits)."""

import json
import logging

from sqlalchemy.exc import IntegrityError

from app import config
from app.catalog import validate_definition
from app.db import session_scope
from app.models import Workflow, utcnow

log = logging.getLogger("relay.seed")


def load_seeds(session_factory=None) -> list[str]:
    seeds = json.loads((config.DATA_DIR / "seed_workflows.json").read_text(encoding="utf-8"))["workflows"]
    loaded = []
    for defn in seeds:
        validate_definition(defn)  # the provided seeds must pass our own publish validation
        try:
            with session_scope(session_factory) as s:
                if s.get(Workflow, defn["id"]) is not None:
                    continue
                now = utcnow()
                s.add(Workflow(id=defn["id"], name=defn.get("name", ""), description=defn.get("description", ""),
                               status="published", definition=defn, version=1,
                               created_at=now, updated_at=now, published_at=now))
                loaded.append(defn["id"])
        except IntegrityError:  # API and worker started at the same moment
            pass
    if loaded:
        log.info("seeded workflows: %s", ", ".join(loaded))
    return loaded
