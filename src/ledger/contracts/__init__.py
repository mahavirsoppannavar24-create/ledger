"""Cross-package contracts (protocols and records).

Implementations live in the packages named in each module docstring; consumers depend only on
these modules, never on an implementation, so an implementation can be replaced without
touching its callers. A change here changes every implementation and every caller.
"""
