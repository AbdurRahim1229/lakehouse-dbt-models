"""Slowly changing dimensions, type 2.

The requirement, in one sentence: when a customer moves country, a report over
last year must still show the country they were in *then*.

Type 1 overwrites and loses that. Type 2 closes the old row and opens a new
one, so every fact joins to the version of the dimension that was current when
the fact happened. The join therefore needs the date, not just the key - which
is the part teams forget, leaving a correct SCD2 table joined incorrectly.

Three invariants this module enforces, each of which is a real production bug
when it fails:

  1. exactly one current row per natural key;
  2. no overlapping validity intervals;
  3. no gaps - the intervals tile the timeline from first sight onward.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

FAR_FUTURE = date(9999, 12, 31)


@dataclass
class Version:
    natural_key: object
    attributes: dict
    valid_from: date
    valid_to: date = FAR_FUTURE
    is_current: bool = True
    version: int = 1

    def covers(self, as_of: date) -> bool:
        return self.valid_from <= as_of < self.valid_to


class SCD2Dimension:
    """In-memory type 2 dimension.

    Kept in Python rather than SQL so the invariants can be unit tested
    directly; `to_rows()` produces exactly the table a MERGE would leave behind,
    and `MERGE_SQL` is the equivalent statement for a real warehouse.
    """

    #: The equivalent warehouse statement, for reference.
    MERGE_SQL = """
-- Close rows whose tracked attributes changed, then insert the new versions.
UPDATE dim_customers AS d
SET valid_to = s.effective_date, is_current = FALSE
FROM stg_customers AS s
WHERE d.natural_key = s.customer_id
  AND d.is_current
  AND (d.country_code, d.customer_name) IS DISTINCT FROM
      (s.country_code, s.customer_name);

INSERT INTO dim_customers (natural_key, country_code, customer_name,
                           valid_from, valid_to, is_current)
SELECT s.customer_id, s.country_code, s.customer_name,
       s.effective_date, DATE '9999-12-31', TRUE
FROM stg_customers AS s
LEFT JOIN dim_customers AS d
  ON d.natural_key = s.customer_id AND d.is_current
WHERE d.natural_key IS NULL
   OR (d.country_code, d.customer_name) IS DISTINCT FROM
      (s.country_code, s.customer_name);
"""

    def __init__(self, tracked_attributes):
        tracked = tuple(tracked_attributes)
        if not tracked:
            raise ValueError("track at least one attribute, or use type 1")
        self.tracked = tracked
        self._versions = {}

    def _tracked_values(self, attributes):
        missing = set(self.tracked) - set(attributes)
        if missing:
            raise ValueError("record is missing tracked attributes: %s"
                             % sorted(missing))
        return tuple(attributes[name] for name in self.tracked)

    def upsert(self, natural_key, attributes, effective_date: date) -> str:
        """Apply one record. Returns 'insert', 'version' or 'unchanged'."""
        if not isinstance(effective_date, date):
            raise TypeError("effective_date must be a date")
        history = self._versions.setdefault(natural_key, [])

        if not history:
            history.append(Version(natural_key, dict(attributes),
                                   valid_from=effective_date))
            return "insert"

        current = history[-1]
        if effective_date < current.valid_from:
            raise ValueError(
                "record dated %s arrives before the current version began "
                "(%s); out-of-order loads must be replayed in order"
                % (effective_date, current.valid_from)
            )

        if self._tracked_values(current.attributes) == self._tracked_values(attributes):
            # Untracked attributes are still refreshed - that is type 1
            # behaviour within a type 2 row, and it is deliberate.
            current.attributes.update(attributes)
            return "unchanged"

        if effective_date == current.valid_from:
            # Two changes on the same day: replace rather than create a
            # zero-length interval, which would break the no-gaps invariant.
            history[-1] = Version(natural_key, dict(attributes),
                                  valid_from=effective_date,
                                  version=current.version)
            return "version"

        current.valid_to = effective_date
        current.is_current = False
        history.append(Version(natural_key, dict(attributes),
                               valid_from=effective_date,
                               version=current.version + 1))
        return "version"

    def as_of(self, natural_key, when: date):
        """The version that was current on `when`, or None."""
        for version in self._versions.get(natural_key, []):
            if version.covers(when):
                return version
        return None

    def current(self, natural_key):
        history = self._versions.get(natural_key, [])
        return history[-1] if history else None

    def to_rows(self):
        rows = []
        for history in self._versions.values():
            rows.extend(history)
        return sorted(rows, key=lambda v: (str(v.natural_key), v.valid_from))

    # ------------------------------------------------------- invariants ---

    def validate(self):
        """Raise on any broken invariant. Returns True when the table is sound."""
        for key, history in self._versions.items():
            current = [v for v in history if v.is_current]
            if len(current) != 1:
                raise ValueError("key %r has %d current rows, expected 1"
                                 % (key, len(current)))
            ordered = sorted(history, key=lambda v: v.valid_from)
            for earlier, later in zip(ordered, ordered[1:]):
                if earlier.valid_to > later.valid_from:
                    raise ValueError("key %r has overlapping versions at %s"
                                     % (key, later.valid_from))
                if earlier.valid_to < later.valid_from:
                    raise ValueError("key %r has a gap before %s"
                                     % (key, later.valid_from))
            if ordered[-1].valid_to != FAR_FUTURE:
                raise ValueError("key %r has no open-ended current row" % key)
        return True
